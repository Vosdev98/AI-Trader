"""Heavy coverage of the realistic cost model + paper engine fill math."""

from __future__ import annotations

import pytest

from aitrader.config import CostsConfig
from aitrader.paper.costs import CostModel
from aitrader.paper.engine import simulate_trade
from aitrader.strategy import exits as exits_mod
from aitrader.strategy.config import Exit, StrategyConfig, TakeProfitRung


def make_cost(sol_price=150.0, **over) -> CostModel:
    cfg = CostsConfig(**over)
    return CostModel.from_config(cfg, sol_price)


def test_fee_is_one_percent_per_side():
    c = make_cost()
    assert c.side_fee_usd(100.0) == pytest.approx(1.0)       # 1%
    assert c.side_fee_usd(-100.0) == pytest.approx(1.0)      # abs


def test_priority_fee_converts_sol_to_usd():
    c = make_cost(sol_price=150.0, priority_fee_sol=0.006)
    assert c.priority_fee_usd() == pytest.approx(0.9)


def test_slippage_scales_with_size_over_liquidity_and_caps():
    c = make_cost(slippage_k=0.5, slippage_cap_pct=0.30)
    # 5 / 10000 * 0.5 = 0.00025
    assert c.slippage_pct(5.0, 10000.0) == pytest.approx(0.00025)
    # thin liquidity -> capped at 0.30
    assert c.slippage_pct(5000.0, 1000.0) == pytest.approx(0.30)
    # zero liquidity -> cap
    assert c.slippage_pct(5.0, 0.0) == pytest.approx(0.30)


def test_buy_fills_higher_sell_fills_lower():
    c = make_cost(slippage_k=0.5, slippage_cap_pct=0.30)
    buy = c.buy_fill_price(1.0, 5000.0, 1000.0)   # capped 30%
    sell = c.sell_fill_price(1.0, 5000.0, 1000.0)
    assert buy == pytest.approx(1.30)
    assert sell == pytest.approx(0.70)


def _flat_strategy(stop=0.9) -> StrategyConfig:
    # No TP, no SM exit, generous stop -> position runs to time/end exit.
    return StrategyConfig(name="t", exit=Exit(stop_loss_pct=stop, take_profit_ladder=[]))


def test_engine_fills_after_latency_not_at_signal():
    # Signal at t=0 price 1.0; price jumps to 2.0 in the candle at t=10.
    # With latency 5s, the fill should land in the t=10 candle (open 2.0), NOT 1.0.
    candles = [
        exits_mod.Candle(time=0, open=1.0, high=1.0, low=1.0, close=1.0),
        exits_mod.Candle(time=10, open=2.0, high=2.1, low=1.9, close=2.0),
        exits_mod.Candle(time=20, open=2.0, high=2.0, low=1.95, close=1.98),
    ]
    c = make_cost(slippage_k=0.0)  # isolate latency effect
    res = simulate_trade(_flat_strategy(), address="A", signal_ts=0, candles=candles,
                         liquidity_usd=1e9, cost=c, size_usd=5.0, latency_seconds=5.0)
    assert res is not None
    assert res.entry_mid == pytest.approx(2.0)   # arrived into the t=10 candle


def test_engine_round_trip_costs_make_flat_price_a_loss():
    # Price never moves; round-trip fees (2%) + priority fees must yield a net loss.
    candles = [exits_mod.Candle(time=t, open=1.0, high=1.0, low=1.0, close=1.0) for t in (0, 10, 20)]
    c = make_cost(sol_price=150.0, priority_fee_sol=0.006, slippage_k=0.0)
    res = simulate_trade(_flat_strategy(), address="A", signal_ts=0, candles=candles,
                         liquidity_usd=1e9, cost=c, size_usd=5.0, latency_seconds=2.0)
    assert res is not None
    assert res.gross_pnl_usd == pytest.approx(0.0, abs=1e-9)   # raw: flat
    assert res.net_pnl_usd < 0                                  # after costs: loss
    # fees: buy 1% of 5 = 0.05, sell ~0.05, two priority fees of 0.9 = 1.8
    assert res.fees_usd == pytest.approx(0.05 + 0.05 + 1.8, abs=0.02)


def test_engine_winner_net_positive_after_costs():
    # A genuine 2x with a single exit should clear costs.
    cfg = StrategyConfig(name="t", exit=Exit(stop_loss_pct=0.5, smart_money_exit=False,
                         take_profit_ladder=[TakeProfitRung(gain_pct=1.0, sell_pct=1.0)]))
    candles = [
        exits_mod.Candle(time=0, open=1.0, high=1.0, low=1.0, close=1.0),
        exits_mod.Candle(time=10, open=1.0, high=2.2, low=1.0, close=2.1),  # high hits +100%
    ]
    c = make_cost(sol_price=150.0, priority_fee_sol=0.001, slippage_k=0.01, slippage_cap_pct=0.3)
    res = simulate_trade(cfg, address="A", signal_ts=0, candles=candles,
                         liquidity_usd=50000.0, cost=c, size_usd=5.0, latency_seconds=2.0)
    assert res is not None
    assert res.exit_reason == "tp"
    assert res.gross_pnl_usd > 0
    assert res.net_pnl_usd > 0
    assert res.net_pnl_usd < res.gross_pnl_usd   # costs always drag


def test_engine_stop_loss_caps_downside():
    cfg = _flat_strategy(stop=0.25)
    candles = [
        exits_mod.Candle(time=0, open=1.0, high=1.0, low=1.0, close=1.0),
        exits_mod.Candle(time=10, open=1.0, high=1.0, low=0.5, close=0.6),  # crashes through stop
    ]
    c = make_cost(slippage_k=0.0, priority_fee_sol=0.0)
    res = simulate_trade(cfg, address="A", signal_ts=0, candles=candles,
                         liquidity_usd=1e9, cost=c, size_usd=5.0, latency_seconds=2.0)
    assert res is not None
    assert res.exit_reason == "stop"
    # ~ -25% minus fees on $5
    assert res.net_pnl_usd == pytest.approx(-1.25 - 0.05 - 5 * 0.75 * 0.01, abs=0.05)


def test_engine_returns_none_on_empty_candles():
    assert simulate_trade(_flat_strategy(), address="A", signal_ts=0, candles=[],
                          liquidity_usd=1.0, cost=make_cost(), size_usd=5.0, latency_seconds=2.0) is None
