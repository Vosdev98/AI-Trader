"""Gated live mode: every gate is OFF by default and enforced server-side."""

from __future__ import annotations

import pytest

from aitrader.config import AppConfig, Secrets
from aitrader.db.store import Store
from aitrader.live.drift import DriftMonitor
from aitrader.live.executor import LiveExecutionBlocked, LiveExecutor
from aitrader.risk.manager import RiskManager


def _store_with_status(config_name="cfg", status="TRUSTED") -> Store:
    s = Store.memory()

    class _M:
        trade_count = 60
        win_rate = 0.6
        avg_win_usd = 1.0
        avg_loss_usd = 0.5
        expectancy_usd = 0.3
        profit_factor = 2.0
        max_drawdown_usd = 1.0
        median_hold_seconds = 60.0

    s.upsert_expectancy(config_name, _M(), status)
    return s


def _executor(*, live=True, status="TRUSTED", burner="BURNERKEY", swap=None, alerts=None) -> LiveExecutor:
    cfg = AppConfig()
    store = _store_with_status("cfg", status)
    secrets = Secrets(live=live, burner_wallet_private_key=burner)
    return LiveExecutor(cfg, store, RiskManager(cfg), secrets,
                        swap_backend=swap, alert_fn=(alerts.append if alerts is not None else None))


def _entry(ex: LiveExecutor, **over):
    kwargs = dict(config_name="cfg", address="A", size_usd=5.0, predicted_fill_price=1.0,
                  stop_price=0.75, capital_usd=50.0, concurrent=0)
    kwargs.update(over)
    return ex.execute_entry(**kwargs)


# --- default-off gates --------------------------------------------------------

def test_blocked_when_live_off():
    ex = _executor(live=False, swap=lambda *a: 1.0)
    d = ex.gate("cfg")
    assert not d.allowed
    assert any("LIVE is off" in r for r in d.reasons)
    with pytest.raises(LiveExecutionBlocked):
        _entry(ex)


def test_blocked_when_config_not_trusted():
    ex = _executor(live=True, status="FAILING", swap=lambda *a: 1.0)
    d = ex.gate("cfg")
    assert not d.allowed
    assert any("not TRUSTED" in r for r in d.reasons)


def test_blocked_when_no_burner_wallet():
    ex = _executor(live=True, burner="", swap=lambda *a: 1.0)
    assert any("burner wallet" in r for r in ex.gate("cfg").reasons)


def test_blocked_when_no_swap_backend_even_if_gates_pass():
    ex = _executor(live=True, swap=None)
    assert ex.gate("cfg").allowed            # all gates pass...
    with pytest.raises(LiveExecutionBlocked, match="safe default"):
        _entry(ex)                            # ...but execution is still refused


# --- server-side risk re-check ------------------------------------------------

def test_risk_recheck_blocks_oversized_live_entry():
    ex = _executor(live=True, swap=lambda *a: 1.0)
    with pytest.raises(LiveExecutionBlocked, match="max"):
        _entry(ex, size_usd=10.0)             # > 10% of $50


def test_risk_recheck_blocks_missing_stop():
    ex = _executor(live=True, swap=lambda *a: 1.0)
    with pytest.raises(LiveExecutionBlocked, match="stop-loss"):
        _entry(ex, stop_price=None)


# --- happy path + drift logging ----------------------------------------------

def test_successful_live_fill_records_drift():
    ex = _executor(live=True, swap=lambda addr, size, pred: pred * 1.01)  # 1% drift
    fill = _entry(ex)
    assert fill.actual_fill_price == pytest.approx(1.01)
    assert fill.drift_pct == pytest.approx(0.01)
    assert ex.live_enabled is True            # within threshold, stays live


def test_drift_beyond_threshold_auto_disables_and_alerts():
    alerts: list[str] = []
    ex = _executor(live=True, swap=lambda addr, size, pred: pred * 1.40, alerts=alerts)  # 40% drift
    fill = _entry(ex)
    assert fill.drift_pct == pytest.approx(0.40)
    assert ex.live_enabled is False           # auto-disabled
    assert ex.risk.breaker.is_open            # breaker tripped
    assert alerts and "auto-disabled" in alerts[0]
    # subsequent entries now blocked
    with pytest.raises(LiveExecutionBlocked):
        _entry(ex)


# --- drift monitor unit -------------------------------------------------------

def test_drift_monitor_mean_and_breach():
    mon = DriftMonitor(threshold_pct=0.25, window=3)
    assert mon.record(1.0, 1.1).drift_pct == pytest.approx(0.10)
    assert not mon.breached(mon.samples[-1])
    big = mon.record(1.0, 1.5)                 # 50% single sample
    assert mon.breached(big)


def test_drift_monitor_zero_predicted_is_infinite():
    mon = DriftMonitor(threshold_pct=0.25)
    assert mon.drift_pct(0.0, 1.0) == float("inf")
