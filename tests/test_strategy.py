"""Tests for strategy config loading, filters, cluster detection, and exit rules."""

from __future__ import annotations

import pytest

from aitrader.config import REPO_ROOT
from aitrader.strategy import exits as exits_mod
from aitrader.strategy import filters as filters_mod
from aitrader.strategy import signals as signals_mod
from aitrader.strategy.config import Entry, Exit, Filters, StrategyConfig, load_strategies


def test_load_example_strategies():
    configs = load_strategies(REPO_ROOT / "strategies")
    names = {c.name for c in configs}
    assert {"near_grad_smartmoney", "migrated_strict"} <= names


def test_stop_loss_is_mandatory():
    with pytest.raises(ValueError):
        Exit(stop_loss_pct=0.0)


def test_filters_pass_clean_token():
    f = Filters(lp_burned=True, mint_renounced=True, freeze_renounced=True, not_honeypot=True,
                max_top_10_holder_pct=0.25, max_dev_prior_rugs=0, min_liquidity_usd=15000,
                stage_in=["near_graduation"])
    snap = {"lp_burned": 1, "mint_renounced": 1, "freeze_renounced": 1, "is_honeypot": 0,
            "top_10_holder_pct": 0.18, "dev_prior_rugs": 0, "liquidity_usd": 42000, "stage": "near_graduation"}
    res = filters_mod.evaluate(f, snap)
    assert res.passed, res.reasons


def test_filters_reject_and_report_reasons():
    f = Filters(lp_burned=True, max_top_10_holder_pct=0.25, min_liquidity_usd=15000, not_honeypot=True)
    snap = {"lp_burned": 0, "is_honeypot": 1, "top_10_holder_pct": 0.40, "liquidity_usd": 5000}
    res = filters_mod.evaluate(f, snap)
    assert not res.passed
    assert any("lp_burned" in r for r in res.reasons)
    assert any("is_honeypot" in r for r in res.reasons)
    assert any("top_10_holder_pct" in r for r in res.reasons)
    assert any("liquidity_usd" in r for r in res.reasons)


def test_filters_unknown_value_fails_safety_constraint():
    f = Filters(lp_burned=True)
    res = filters_mod.evaluate(f, {"lp_burned": None})
    assert not res.passed
    assert "unknown" in res.reasons[0]


def test_cluster_detection_fires_on_distinct_wallets():
    entry = Entry(min_wallets=2, window_minutes=10)
    buys = [
        signals_mod.BuyEvent("T", "W1", ts=0, price_usd=1.0),
        signals_mod.BuyEvent("T", "W1", ts=60, price_usd=1.1),   # same wallet, no cluster
        signals_mod.BuyEvent("T", "W2", ts=120, price_usd=1.2),  # 2nd distinct -> fire
    ]
    res = signals_mod.detect_cluster(entry, buys)
    assert res is not None
    assert res.wallet_count == 2
    assert res.fire_ts == 120
    assert res.price_usd == pytest.approx(1.2)


def test_cluster_respects_window():
    entry = Entry(min_wallets=2, window_minutes=1)  # 60s window
    buys = [
        signals_mod.BuyEvent("T", "W1", ts=0),
        signals_mod.BuyEvent("T", "W2", ts=600),  # 10 min later, outside window
    ]
    assert signals_mod.detect_cluster(entry, buys) is None


def _candles(seq):
    return [exits_mod.Candle(time=t, open=o, high=h, low=lo, close=c) for t, o, h, lo, c in seq]


def test_exit_stop_loss_triggers_first():
    cfg = Exit(stop_loss_pct=0.25, take_profit_ladder=[])
    candles = _candles([(10, 1.0, 1.0, 0.70, 0.72)])  # low 0.70 < stop 0.75
    events = exits_mod.evaluate(cfg, entry_ts=0, entry_ref_price=1.0, candles=candles)
    assert len(events) == 1
    assert events[0].reason == "stop"
    assert events[0].price == pytest.approx(0.75)


def test_exit_take_profit_ladder_partial_then_end():
    from aitrader.strategy.config import TakeProfitRung
    cfg = Exit(stop_loss_pct=0.50, smart_money_exit=False,
               take_profit_ladder=[TakeProfitRung(gain_pct=0.5, sell_pct=0.5)])
    candles = _candles([
        (10, 1.0, 1.6, 0.9, 1.5),   # high 1.6 >= 1.5 target -> sell half
        (20, 1.5, 1.55, 1.4, 1.45),
    ])
    events = exits_mod.evaluate(cfg, entry_ts=0, entry_ref_price=1.0, candles=candles)
    assert events[0].reason == "tp"
    assert events[0].fraction == pytest.approx(0.5)
    assert events[-1].reason == "end"
    assert events[-1].fraction == pytest.approx(0.5)


def test_exit_smart_money_signal_dumps_remainder():
    cfg = Exit(stop_loss_pct=0.9, smart_money_exit=True, take_profit_ladder=[])
    candles = _candles([(10, 1.0, 1.1, 0.95, 1.05), (20, 1.05, 1.1, 1.0, 1.08)])
    events = exits_mod.evaluate(cfg, entry_ts=0, entry_ref_price=1.0, candles=candles, smart_money_exit_ts=20)
    assert events[0].reason == "sm_exit"
    assert events[0].fraction == pytest.approx(1.0)


def test_exit_time_based():
    cfg = Exit(stop_loss_pct=0.9, smart_money_exit=False, time_exit_minutes=1, take_profit_ladder=[])
    candles = _candles([(10, 1.0, 1.05, 0.98, 1.02), (70, 1.02, 1.05, 1.0, 1.03)])
    events = exits_mod.evaluate(cfg, entry_ts=0, entry_ref_price=1.0, candles=candles)
    assert events[-1].reason == "time"
