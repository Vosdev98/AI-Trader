"""End-to-end: ingested-style data -> filter -> cluster -> simulated trade -> gate."""

from __future__ import annotations

from aitrader.config import AppConfig
from aitrader.db.store import Store
from aitrader.expectancy.service import refresh_config
from aitrader.gmgn import models as m
from aitrader.paper.costs import CostModel
from aitrader.paper.runner import PaperRunner
from aitrader.strategy.config import Entry, Exit, Filters, Position, StrategyConfig, TakeProfitRung


def _strategy() -> StrategyConfig:
    return StrategyConfig(
        name="t",
        filters=Filters(lp_burned=True, mint_renounced=True, freeze_renounced=True,
                        not_honeypot=True, min_liquidity_usd=15000, stage_in=["near_graduation"]),
        entry=Entry(min_wallets=2, window_minutes=10),
        exit=Exit(stop_loss_pct=0.5, smart_money_exit=True,
                  take_profit_ladder=[TakeProfitRung(gain_pct=1.0, sell_pct=1.0)]),
        position=Position(size_pct=0.10),
    )


def _seed_winner(store: Store, address="WIN") -> None:
    store.upsert_token(address, now=1.0)
    store.insert_snapshot(
        {"address": address, "price_usd": 1.0, "liquidity_usd": 50000.0, "lp_burned": True,
         "mint_renounced": True, "freeze_renounced": True, "is_honeypot": False,
         "stage": "near_graduation"}, now=1.0)
    store.insert_signals([
        m.Signal(signal_type="smart_money_buy", token_address=address, wallet_address="W1", timestamp=100),
        m.Signal(signal_type="smart_money_buy", token_address=address, wallet_address="W2", timestamp=160),
    ])
    store.upsert_klines(m.Kline(address=address, candles=[
        m.Candle(time=160, open=1.0, high=1.0, low=1.0, close=1.0),
        m.Candle(time=170, open=1.0, high=2.5, low=1.0, close=2.4),  # +100%+ hit -> TP
    ]))


def test_runner_produces_trade_and_gate_verdict():
    store = Store.memory()
    _seed_winner(store)
    cfg = AppConfig()
    runner = PaperRunner(store, cfg)
    cost = CostModel.from_config(cfg.costs, sol_price_usd=150.0)

    report = runner.run_strategy(_strategy(), cost)
    assert report.eligible == 1
    assert report.entries == 1
    assert len(report.trades) == 1
    assert report.trades[0].exit_reason == "tp"

    closed = store.closed_trades("t")
    assert len(closed) == 1

    metrics, result = refresh_config(store, "t", cfg.gate)
    assert metrics.trade_count == 1
    # one winner -> INSUFFICIENT (below min_sample) but expectancy positive
    assert result.status == "INSUFFICIENT"
    assert metrics.expectancy_usd > 0


def test_runner_skips_ineligible_token():
    store = Store.memory()
    store.upsert_token("BAD", now=1.0)
    store.insert_snapshot({"address": "BAD", "lp_burned": False, "stage": "near_graduation",
                           "liquidity_usd": 50000.0}, now=1.0)
    cfg = AppConfig()
    runner = PaperRunner(store, cfg)
    cost = CostModel.from_config(cfg.costs, 150.0)
    report = runner.run_strategy(_strategy(), cost)
    assert report.eligible == 0
    assert report.entries == 0


def test_runner_position_size_capped_by_risk():
    cfg = AppConfig()
    runner = PaperRunner(Store.memory(), cfg)
    greedy = _strategy()
    greedy.position.size_pct = 0.90  # absurd request
    # capped to risk.max_position_pct (10%) of $50 ceiling = $5
    assert runner.position_size_usd(greedy) == 5.0
