"""Tests for remote serial command handling."""
from __future__ import annotations

import threading
import time

import pytest

from bridge.remote_serial import (
    handle_serial_command,
    cleanup_old_nonces,
    is_command_allowed,
    subscribe_serial_commands,
)
from bridge.state import parse_allowed_companions
from tests.fakes import (
    FakeAuthProvider,
    FakeBrokerClient,
    FakeSerialConnection,
    make_test_state,
    make_config,
)


def _make_command_token(auth, *, pubkey="CC" * 32, command="ver", target="AA" * 32, nonce="testnonce123"):
    """Create a fake JWT command token."""
    return auth.create_token(
        pubkey, "DD" * 64,
        expiry_seconds=60,
        publicKey=pubkey,
        command=command,
        target=target,
        nonce=nonce,
    )


def _make_remote_state(**kwargs):
    """Create a state configured for remote serial testing."""
    config = make_config(remote_serial={
        'enabled': True,
        'allowed_companions': ["CC" * 32],
        'disallowed_commands': ['get prv.key', 'erase'],
        'nonce_ttl': 120,
        'command_timeout': 10,
    })
    auth = FakeAuthProvider(valid_keys={"CC" * 32})
    device = FakeSerialConnection()
    return make_test_state(
        config=config,
        device=device,
        auth=auth,
        repeater_pub_key="AA" * 32,
        repeater_priv_key="BB" * 64,
        **kwargs,
    )


class TestHandleSerialCommand:
    def test_valid_command(self):
        state = _make_remote_state()
        broker = FakeBrokerClient()
        broker._connected = True
        state.mqtt_clients = [{"client": broker, "broker_idx": 0, "connected": True}]
        state.mqtt_connected = True

        token = _make_command_token(state.auth)
        handle_serial_command(state, token, broker_idx=0)

        # Command should have been executed
        assert "ver" in state.device.commands_executed

    def test_rejects_unknown_companion(self):
        state = _make_remote_state()
        broker = FakeBrokerClient()
        broker._connected = True
        state.mqtt_clients = [{"client": broker, "broker_idx": 0, "connected": True}]
        state.mqtt_connected = True

        # Use a different companion key that's not in the allowlist
        token = _make_command_token(state.auth, pubkey="DD" * 32)
        handle_serial_command(state, token, broker_idx=0)

        # Command should NOT have been executed
        assert len(state.device.commands_executed) == 0

    def test_rejects_wrong_target(self):
        state = _make_remote_state()
        # Token targets a different node
        token = _make_command_token(state.auth, target="FF" * 32)
        handle_serial_command(state, token, broker_idx=0)
        assert len(state.device.commands_executed) == 0

    def test_rejects_expired_token(self):
        state = _make_remote_state()
        broker = FakeBrokerClient()
        broker._connected = True
        state.mqtt_clients = [{"client": broker, "broker_idx": 0, "connected": True}]
        state.mqtt_connected = True

        # Create a token with expired time
        auth = state.auth
        token = auth.create_token(
            "CC" * 32, "DD" * 64,
            expiry_seconds=-10,  # already expired
            publicKey="CC" * 32,
            command="ver",
            target="AA" * 32,
            nonce="expired_nonce",
        )
        handle_serial_command(state, token, broker_idx=0)
        assert len(state.device.commands_executed) == 0

    def test_rejects_replay_nonce(self):
        state = _make_remote_state()
        broker = FakeBrokerClient()
        broker._connected = True
        state.mqtt_clients = [{"client": broker, "broker_idx": 0, "connected": True}]
        state.mqtt_connected = True

        # Pre-record the nonce
        state.remote_serial_nonces["testnonce123"] = int(time.time())

        token = _make_command_token(state.auth)
        handle_serial_command(state, token, broker_idx=0)
        assert len(state.device.commands_executed) == 0

    def test_copies_from_two_brokers_run_once(self):
        """Copies handled concurrently on two broker threads execute the command once."""
        for i in range(30):
            state = _make_remote_state()
            both_checked = threading.Barrier(2, timeout=0.2)
            verify = state.auth.verify_token

            def slow_verify(*args, _verify=verify, _barrier=both_checked):
                result = _verify(*args)
                try:
                    _barrier.wait()  # hold both threads here until each has verified its copy
                except threading.BrokenBarrierError:
                    pass
                return result

            state.auth.verify_token = slow_verify
            token = _make_command_token(state.auth, command="advert", nonce=f"copy_{i}_nonce")
            threads = [threading.Thread(target=handle_serial_command, args=(state, token, 0)) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert state.device.commands_executed == ["advert"]

    @pytest.mark.parametrize("clock_behind", [0, 60, 600])
    def test_late_copies_never_run(self, monkeypatch, clock_behind):
        """A copy is ignored however late it arrives, even if the local clock is behind the sender's."""
        now = 1_800_000_000
        monkeypatch.setattr(time, "time", lambda: now)
        state = _make_remote_state()
        expires = now + clock_behind + 30
        token = state.auth.create_token("CC" * 32, "DD" * 64, publicKey="CC" * 32, command="advert",
                                        target="AA" * 32, nonce="late_copy_nonce", exp=expires)
        ttl = state.remote_serial_nonce_ttl
        start = now
        for later in sorted({0, 1, 29, 30, 31, ttl - 1, ttl, ttl + 1, 600, *range(expires - start - 2, expires - start + ttl + 3)}):
            now = start + later
            handle_serial_command(state, token, broker_idx=0)
            assert state.device.commands_executed == ["advert"], f"executed again after {later} s"

    def test_drops_nonce_after_command_expired(self, monkeypatch):
        now = 1_800_000_000
        monkeypatch.setattr(time, "time", lambda: now)
        state = _make_remote_state()
        handle_serial_command(state, _make_command_token(state.auth, nonce="first_nonce"), broker_idx=0)
        now += 60 + state.remote_serial_nonce_ttl + 1
        handle_serial_command(state, _make_command_token(state.auth, nonce="second_nonce"), broker_idx=0)
        assert list(state.remote_serial_nonces) == ["second_nonce"]

    @pytest.mark.parametrize("exp", [None, "soon", float("nan")])
    def test_rejects_command_without_a_usable_expiry(self, exp):
        """A command that never expires could be replayed once its nonce is dropped."""
        state = _make_remote_state()
        token = state.auth.create_token("CC" * 32, "DD" * 64, publicKey="CC" * 32, command="advert",
                                        target="AA" * 32, nonce="no_expiry_nonce", exp=exp)
        handle_serial_command(state, token, broker_idx=0)
        assert state.device.commands_executed == []

    def test_same_command_sent_twice_runs_twice(self):
        """Commands are identified by nonce, not by text."""
        state = _make_remote_state()
        for nonce in ("first_nonce", "second_nonce"):
            handle_serial_command(state, _make_command_token(state.auth, command="advert", nonce=nonce), broker_idx=0)
        assert state.device.commands_executed == ["advert", "advert"]

    def test_rejects_disallowed_command(self):
        state = _make_remote_state()
        broker = FakeBrokerClient()
        broker._connected = True
        state.mqtt_clients = [{"client": broker, "broker_idx": 0, "connected": True}]
        state.mqtt_connected = True

        token = _make_command_token(state.auth, command="get prv.key", nonce="disallowed_nonce")
        handle_serial_command(state, token, broker_idx=0)
        assert len(state.device.commands_executed) == 0

    def test_rejects_invalid_signature(self):
        state = _make_remote_state()
        # Make verify fail
        state.auth = FakeAuthProvider(should_fail_verify=True)

        broker = FakeBrokerClient()
        broker._connected = True
        state.mqtt_clients = [{"client": broker, "broker_idx": 0, "connected": True}]
        state.mqtt_connected = True

        token = _make_command_token(FakeAuthProvider(valid_keys={"CC" * 32}), nonce="sig_nonce")
        handle_serial_command(state, token, broker_idx=0)
        assert len(state.device.commands_executed) == 0


class TestCleanupNonces:
    def test_removes_expired(self):
        state = _make_remote_state()
        old_time = int(time.time()) - 200
        state.remote_serial_nonces = {"old_nonce": old_time}
        cleanup_old_nonces(state)
        assert "old_nonce" not in state.remote_serial_nonces

    def test_keeps_fresh(self):
        state = _make_remote_state()
        fresh_time = int(time.time())
        state.remote_serial_nonces = {"fresh_nonce": fresh_time}
        cleanup_old_nonces(state)
        assert "fresh_nonce" in state.remote_serial_nonces


class TestParseAllowedCompanions:
    def test_valid_keys(self):
        config = {'allowed_companions': ["AA" * 32, "bb" * 32]}
        result = parse_allowed_companions(config)
        assert len(result) == 2
        assert "AA" * 32 in result
        assert ("bb" * 32).upper() in result

    def test_rejects_invalid(self):
        config = {'allowed_companions': ["too_short", "ZZ" * 32]}
        result = parse_allowed_companions(config)
        assert len(result) == 0

    def test_empty_list(self):
        config = {'allowed_companions': []}
        result = parse_allowed_companions(config)
        assert len(result) == 0


class TestIsCommandAllowed:
    def test_allowed(self):
        state = _make_remote_state()
        allowed, reason = is_command_allowed(state, "ver")
        assert allowed is True
        assert reason is None

    def test_disallowed(self):
        state = _make_remote_state()
        allowed, reason = is_command_allowed(state, "get prv.key")
        assert allowed is False
        assert reason == "get prv.key"

    def test_disallowed_prefix_match(self):
        state = _make_remote_state()
        allowed, reason = is_command_allowed(state, "erase all")
        assert allowed is False
        assert reason == "erase"


class TestSubscribeSerialCommands:
    def test_subscribes_to_correct_topic(self):
        state = _make_remote_state()
        client = FakeBrokerClient()
        subscribe_serial_commands(state, client, broker_idx=0)
        assert len(client.subscribed) == 1
        expected = f"meshcore/TST/{'AA' * 32}/serial/commands"
        assert client.subscribed[0] == expected

    def test_skips_when_disabled(self):
        state = _make_remote_state()
        state.remote_serial_enabled = False
        client = FakeBrokerClient()
        subscribe_serial_commands(state, client, broker_idx=0)
        assert len(client.subscribed) == 0
