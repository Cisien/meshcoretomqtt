"""Tests for [DEVICE] stats interval calculation, including device reboots."""
from __future__ import annotations

import logging

from bridge.background import _log_device_stats
from tests.fakes import make_test_state


def _device_line(prev: dict | None, current: dict, caplog, elapsed: float = 300.0) -> str:
    state = make_test_state()
    state.stats['device_prev'] = prev or {}
    state.stats['device'] = current
    with caplog.at_level(logging.INFO, logger="bridge.background"):
        _log_device_stats(state, elapsed)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[DEVICE]")]
    assert len(lines) == 1
    return lines[0]


def _stats(tx: float, rx: float, errors: int, uptime: int) -> dict:
    return {'tx_air_secs': tx, 'rx_air_secs': rx, 'recv_errors': errors, 'uptime_secs': uptime}


class TestDeviceIntervalStats:
    def test_normal_interval(self, caplog):
        prev = _stats(100, 1000, 10, 10000)
        cur = _stats(130, 1060, 40, 10300)
        line = _device_line(prev, cur, caplog)
        assert "Air (5m): Tx 30.0s (10.00%), Rx 60.0s (20.00%)" in line
        assert "Err/min (5m): 6.0" in line

    def test_first_sample(self, caplog):
        line = _device_line(None, _stats(100, 1000, 10, 10000), caplog)
        assert "Air (5m): Tx 100s, Rx 1000s" in line
        assert "-" not in line.split("Uptime")[0].replace("[DEVICE]", "")

    def test_reset_via_decreased_counter_short_uptime(self, caplog):
        prev = _stats(45703, 119605, 6000, 10000)
        cur = _stats(5, 20, 30, 250)  # counter dropped, uptime within interval
        line = _device_line(prev, cur, caplog)
        assert "Air (5m): Tx 5.0s (2.00%), Rx 20.0s (8.00%)" in line
        assert "Err/min (5m): 6.0" in line
        assert "-" not in line

    def test_reset_via_smaller_uptime_only(self, caplog):
        # Counters all higher than before but uptime went down
        prev = _stats(10, 10, 1, 10000)
        cur = _stats(50, 60, 5, 200)
        line = _device_line(prev, cur, caplog)
        assert "Air (5m): Tx 50.0s (25.00%), Rx 60.0s (30.00%)" in line
        assert "Err/min (5m): 1.0" in line

    def test_reset_with_long_uptime_is_unknown(self, caplog):
        prev = _stats(45703, 119605, 6000, 90000)
        cur = _stats(5, 20, 30, 5000)  # rebooted earlier than one interval ago
        line = _device_line(prev, cur, caplog)
        assert "Air (5m): Tx n/a, Rx n/a" in line
        assert "Err/min (5m): n/a" in line
        assert "Uptime: 1h 23m" in line
