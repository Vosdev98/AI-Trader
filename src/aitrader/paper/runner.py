"""Drive strategies over stored data: filter -> cluster entry -> simulated exit.

This is the integration seam between ingested GMGN data (snapshots, signals,
klines) and the paper engine. It records each simulated trade and lets the
expectancy service recompute verdicts.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import AppConfig
from ..db.store import Store
from ..risk.manager import RiskManager
from ..strategy import filters as filters_mod
from ..strategy import signals as signals_mod
from ..strategy.config import StrategyConfig
from ..strategy.exits import Candle
from .costs import CostModel
from .engine import TradeResult, simulate_trade


@dataclass
class RunReport:
    strategy: str
    eligible: int
    entries: int
    trades: list[TradeResult]


class PaperRunner:
    def __init__(self, store: Store, config: AppConfig, risk: RiskManager | None = None) -> None:
        self.store = store
        self.config = config
        self.risk = risk or RiskManager(config)

    def _candles_after(self, address: str, after_ts: int) -> list[Candle]:
        return [
            Candle(time=r["time"], open=r["open"], high=r["high"], low=r["low"], close=r["close"])
            for r in self.store.klines_after(address, after_ts)
        ]

    def _buys(self, address: str) -> list[signals_mod.BuyEvent]:
        return [
            signals_mod.BuyEvent(address, r["wallet_address"], r["signal_ts"], r["price_usd"])
            for r in self.store.signals_for_token(address, "smart_money_buy")
            if r["signal_ts"] is not None
        ]

    def _first_sm_exit_after(self, address: str, ts: int) -> int | None:
        for r in self.store.signals_for_token(address, "smart_money_exit"):
            if r["signal_ts"] is not None and r["signal_ts"] >= ts:
                return int(r["signal_ts"])
        return None

    def position_size_usd(self, strategy: StrategyConfig) -> float:
        # Requested size, capped by the hardcoded risk ceiling (non-bypassable).
        requested = self.config.capital.ceiling_usd * strategy.position.size_pct
        return min(requested, self.risk.max_position_usd(self.config.capital.ceiling_usd))

    def run_strategy(self, strategy: StrategyConfig, cost: CostModel) -> RunReport:
        latency = (self.config.costs.latency_seconds_min + self.config.costs.latency_seconds_max) / 2.0
        size_usd = self.position_size_usd(strategy)
        eligible = entries = 0
        trades: list[TradeResult] = []

        for token in self.store.conn.execute("SELECT address FROM tokens").fetchall():
            address = token["address"]
            snap = self.store.latest_snapshot(address)
            if snap is None or not filters_mod.evaluate(strategy.filters, snap).passed:
                continue
            eligible += 1
            cluster = signals_mod.detect_cluster(strategy.entry, self._buys(address))
            if cluster is None:
                continue
            candles = self._candles_after(address, cluster.fire_ts)
            if not candles:
                continue
            entries += 1
            result = simulate_trade(
                strategy, address=address, signal_ts=cluster.fire_ts, candles=candles,
                liquidity_usd=snap["liquidity_usd"] or 0.0, cost=cost, size_usd=size_usd,
                latency_seconds=latency,
                smart_money_exit_ts=self._first_sm_exit_after(address, cluster.fire_ts),
            )
            if result is None:
                continue
            self.store.insert_trade(result, mode="paper")
            trades.append(result)

        return RunReport(strategy=strategy.name, eligible=eligible, entries=entries, trades=trades)
