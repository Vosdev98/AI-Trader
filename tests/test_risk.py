"""Exhaustive, non-bypassable risk tests: limits, kill switch, circuit breaker."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from aitrader.config import AppConfig, RiskConfig
from aitrader.risk.manager import (
    HARD_DAILY_LOSS_KILL_PCT,
    HARD_MAX_CONCURRENT,
    HARD_MAX_POSITION_PCT,
    CircuitBreaker,
    DailyLossKillSwitch,
    RiskManager,
)


def mgr(**risk_over) -> RiskManager:
    cfg = AppConfig(risk=RiskConfig(**risk_over)) if risk_over else AppConfig()
    return RiskManager(cfg)


def _day_ts(day: str) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


# --- effective limits: config may only tighten, never loosen ------------------

def test_config_cannot_loosen_hardcoded_limits():
    m = mgr(max_position_pct=0.50, max_concurrent_positions=10, daily_loss_kill_pct=0.90)
    assert m.max_position_pct == HARD_MAX_POSITION_PCT
    assert m.max_concurrent == HARD_MAX_CONCURRENT
    assert m.daily_kill_pct == HARD_DAILY_LOSS_KILL_PCT


def test_config_can_tighten_limits():
    m = mgr(max_position_pct=0.05, max_concurrent_positions=1, daily_loss_kill_pct=0.10)
    assert m.max_position_pct == 0.05
    assert m.max_concurrent == 1
    assert m.daily_kill_pct == 0.10


# --- position size ceiling ----------------------------------------------------

def test_position_within_limit_allowed():
    m = mgr()
    d = m.approve_entry(size_usd=5.0, capital_usd=50.0, concurrent=0,
                        stop_price=0.75, entry_price=1.0)
    assert d.allowed, d.reasons


def test_position_over_10pct_rejected():
    m = mgr()
    d = m.approve_entry(size_usd=5.01, capital_usd=50.0, concurrent=0,
                        stop_price=0.75, entry_price=1.0)
    assert not d.allowed
    assert any("max" in r for r in d.reasons)


def test_zero_or_negative_size_rejected():
    m = mgr()
    assert not m.approve_entry(size_usd=0.0, capital_usd=50.0, concurrent=0,
                               stop_price=0.75, entry_price=1.0).allowed


# --- mandatory stop-loss ------------------------------------------------------

def test_missing_stop_rejected():
    m = mgr()
    d = m.approve_entry(size_usd=5.0, capital_usd=50.0, concurrent=0, stop_price=None)
    assert not d.allowed
    assert any("stop-loss" in r for r in d.reasons)


def test_stop_not_below_entry_rejected():
    m = mgr()
    d = m.approve_entry(size_usd=5.0, capital_usd=50.0, concurrent=0,
                        stop_price=1.2, entry_price=1.0)
    assert not d.allowed
    assert any("below entry" in r for r in d.reasons)


# --- concurrency --------------------------------------------------------------

def test_fourth_concurrent_position_rejected():
    m = mgr()
    d = m.approve_entry(size_usd=5.0, capital_usd=50.0, concurrent=3,
                        stop_price=0.75, entry_price=1.0)
    assert not d.allowed
    assert any("concurrent" in r for r in d.reasons)


def test_third_concurrent_allowed():
    m = mgr()
    d = m.approve_entry(size_usd=5.0, capital_usd=50.0, concurrent=2,
                        stop_price=0.75, entry_price=1.0)
    assert d.allowed


# --- daily loss kill switch ---------------------------------------------------

def test_daily_kill_triggers_at_threshold():
    ks = DailyLossKillSwitch(kill_pct=0.20)
    t = _day_ts("2026-01-01")
    ks.observe(50.0, now=t)                      # day starts at $50
    assert ks.is_halted(45.0, now=t) is False    # -10%
    assert ks.is_halted(40.0, now=t) is True     # -20% -> halt


def test_daily_kill_resets_next_day():
    ks = DailyLossKillSwitch(kill_pct=0.20)
    d1 = _day_ts("2026-01-01")
    ks.observe(50.0, now=d1)
    assert ks.is_halted(40.0, now=d1) is True
    d2 = _day_ts("2026-01-02")
    # new day re-baselines at the (lower) equity; not immediately halted
    assert ks.is_halted(40.0, now=d2) is False


def test_approve_entry_blocked_when_daily_halted():
    m = mgr()
    t = _day_ts("2026-01-01")
    m.daily_kill.observe(50.0, now=t)
    d = m.approve_entry(size_usd=1.0, capital_usd=40.0, concurrent=0,
                        stop_price=0.75, entry_price=1.0, now=t)  # -20%
    assert not d.allowed
    assert any("kill switch" in r for r in d.reasons)


# --- circuit breaker ----------------------------------------------------------

def test_circuit_breaker_trips_and_blocks():
    m = mgr()
    m.breaker.trip("api errors")
    assert m.breaker.is_open
    d = m.approve_entry(size_usd=5.0, capital_usd=50.0, concurrent=0,
                        stop_price=0.75, entry_price=1.0)
    assert not d.allowed
    assert any("circuit breaker" in r for r in d.reasons)


def test_circuit_breaker_reset_reenables():
    b = CircuitBreaker()
    b.trip("x")
    b.reset()
    assert not b.is_open and b.reason is None


def test_breaker_stale_data_detector():
    b = CircuitBreaker()
    assert b.check_data_freshness(last_update_ts=0.0, now=10.0, max_age_seconds=30.0) is False
    assert b.check_data_freshness(last_update_ts=0.0, now=100.0, max_age_seconds=30.0) is True
    assert b.is_open


def test_breaker_wallet_mismatch_detector():
    b = CircuitBreaker()
    assert b.check_wallet_balance(50.0, 49.9, tolerance_usd=0.5) is False
    assert b.check_wallet_balance(50.0, 40.0, tolerance_usd=0.5) is True


def test_breaker_only_records_first_reason():
    b = CircuitBreaker()
    b.trip("first")
    b.trip("second")
    assert b.reason == "first"
