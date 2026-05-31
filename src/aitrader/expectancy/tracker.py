"""Per-config expectancy metrics, computed net of ALL modeled costs.

Inputs are closed trades (each exposing ``net_pnl_usd``, ``gross_pnl_usd`` and
``hold_seconds``). Expectancy is the mean net PnL per trade — the single number that
decides whether a configuration is worth trading.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Any, Protocol, Sequence


class TradeLike(Protocol):
    net_pnl_usd: float
    gross_pnl_usd: float
    hold_seconds: float


def _net(t: Any) -> float:
    return float(t["net_pnl_usd"] if isinstance(t, dict) else t.net_pnl_usd)


def _gross(t: Any) -> float:
    v = t["gross_pnl_usd"] if isinstance(t, dict) else getattr(t, "gross_pnl_usd", None)
    return float(v) if v is not None else 0.0


def _hold(t: Any) -> float:
    v = t["hold_seconds"] if isinstance(t, dict) else getattr(t, "hold_seconds", None)
    return float(v) if v is not None else 0.0


@dataclass
class ExpectancyMetrics:
    trade_count: int
    win_rate: float
    avg_win_usd: float
    avg_loss_usd: float                  # reported as a positive magnitude
    expectancy_usd: float                # mean NET pnl per trade
    gross_expectancy_usd: float          # mean GROSS pnl per trade (pre-cost)
    profit_factor: float                 # math.inf if no losing trades
    max_drawdown_usd: float              # positive magnitude of worst peak-to-trough
    median_hold_seconds: float

    @property
    def raw_positive_net_negative(self) -> bool:
        """The trap: looks good before costs, loses after."""
        return self.gross_expectancy_usd > 0 >= self.expectancy_usd


def compute_metrics(trades: Sequence[Any]) -> ExpectancyMetrics:
    n = len(trades)
    if n == 0:
        return ExpectancyMetrics(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    nets = [_net(t) for t in trades]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]

    win_rate = len(wins) / n
    avg_win = statistics.mean(wins) if wins else 0.0
    avg_loss = abs(statistics.mean(losses)) if losses else 0.0
    expectancy = statistics.mean(nets)
    gross_expectancy = statistics.mean(_gross(t) for t in trades)

    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = math.inf if gross_loss == 0 else gross_win / gross_loss

    # Max drawdown over the equity curve in trade order.
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

    median_hold = statistics.median(_hold(t) for t in trades)

    return ExpectancyMetrics(
        trade_count=n,
        win_rate=win_rate,
        avg_win_usd=avg_win,
        avg_loss_usd=avg_loss,
        expectancy_usd=expectancy,
        gross_expectancy_usd=gross_expectancy,
        profit_factor=profit_factor,
        max_drawdown_usd=max_dd,
        median_hold_seconds=median_hold,
    )
