"""Paper fill simulation against forward OHLCV with the realistic cost model.

Key realism choices:
- LATENCY: the fill uses the price ``latency_seconds`` AFTER the signal, not the
  signal price (GMGN copy-trade latency, default 2-5s).
- SLIPPAGE: worse fills on thin liquidity, scaled by position/liquidity.
- FEES: 1% per side + a priority fee per transaction (entry + every partial exit).
- Each position is tracked to a REAL exit via the exit rules over forward candles.

Both a realistic ``net_pnl_usd`` (after all costs) and an idealized
``gross_pnl_usd`` (mid prices, zero costs) are returned so the expectancy tracker
can flag configs that look good raw but lose after costs.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..strategy import exits as exits_mod
from ..strategy.config import StrategyConfig
from .costs import CostModel


@dataclass
class TradeResult:
    config_name: str
    address: str
    signal_ts: float
    fill_ts: float
    entry_mid: float
    entry_fill_price: float
    size_usd: float
    exit_reason: str
    exit_ts: float
    net_pnl_usd: float
    gross_pnl_usd: float
    fees_usd: float
    hold_seconds: float
    exits: list[exits_mod.ExitEvent] = field(default_factory=list)

    @property
    def net_return_pct(self) -> float:
        return self.net_pnl_usd / self.size_usd if self.size_usd else 0.0


def _price_at(candles: list[exits_mod.Candle], t: float) -> tuple[float, int]:
    """Mid price the trader would actually arrive into at/after time ``t``."""
    for c in candles:
        if c.time >= t:
            return c.open, candles.index(c)
    return candles[-1].close, len(candles) - 1


def simulate_trade(
    config: StrategyConfig,
    *,
    address: str,
    signal_ts: float,
    candles: list[exits_mod.Candle],
    liquidity_usd: float,
    cost: CostModel,
    size_usd: float,
    latency_seconds: float,
    smart_money_exit_ts: int | None = None,
) -> TradeResult | None:
    if not candles or size_usd <= 0:
        return None

    fill_ts = signal_ts + latency_seconds
    entry_mid, start_idx = _price_at(candles, fill_ts)
    if entry_mid <= 0:
        return None

    entry_fill_price = cost.buy_fill_price(entry_mid, size_usd, liquidity_usd)
    tokens = size_usd / entry_fill_price            # tokens actually acquired (slippage-adjusted)
    tokens_mid = size_usd / entry_mid               # idealized tokens (no slippage) for gross

    buy_fee = cost.side_fee_usd(size_usd)
    priority_entry = cost.priority_fee_usd()
    capital_out = size_usd + buy_fee + priority_entry

    forward = candles[start_idx:]
    events = exits_mod.evaluate(
        config.exit, entry_ts=int(fill_ts), entry_ref_price=entry_mid,
        candles=forward, smart_money_exit_ts=smart_money_exit_ts,
    )

    net_proceeds = 0.0
    gross_proceeds = 0.0
    sell_costs = 0.0
    for ev in events:
        tokens_sold = tokens * ev.fraction
        notional_at_mid = tokens_sold * ev.price
        sell_fill = cost.sell_fill_price(ev.price, notional_at_mid, liquidity_usd)
        proceeds = tokens_sold * sell_fill
        sell_fee = cost.side_fee_usd(proceeds)
        priority_exit = cost.priority_fee_usd()
        net_proceeds += proceeds - sell_fee - priority_exit
        sell_costs += sell_fee + priority_exit
        gross_proceeds += (tokens_mid * ev.fraction) * ev.price

    net_pnl = net_proceeds - capital_out
    gross_pnl = gross_proceeds - size_usd
    fees_usd = buy_fee + priority_entry + sell_costs

    last = events[-1] if events else None
    exit_ts = float(last.ts) if last else fill_ts
    exit_reason = last.reason if last else "none"

    return TradeResult(
        config_name=config.name,
        address=address,
        signal_ts=signal_ts,
        fill_ts=fill_ts,
        entry_mid=entry_mid,
        entry_fill_price=entry_fill_price,
        size_usd=size_usd,
        exit_reason=exit_reason,
        exit_ts=exit_ts,
        net_pnl_usd=net_pnl,
        gross_pnl_usd=gross_pnl,
        fees_usd=fees_usd,
        hold_seconds=max(0.0, exit_ts - fill_ts),
        exits=events,
    )
