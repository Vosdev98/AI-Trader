"""Exit-rule evaluation against forward OHLCV.

Produces a sequence of exit events (each selling a fraction of the ORIGINAL
position) using mid prices — the paper engine then applies slippage and fees. Rules,
in priority order per candle:
  1. Hard stop-loss (risk first: if the bar's low pierces the stop, assume filled)
  2. Take-profit ladder rungs (each rung fires once when the bar's high reaches it)
  3. Smart-money-exit signal (dump remainder at the bar close once signalled)
  4. Time-based exit (dump remainder at the bar close once elapsed)
Any residue is closed at the last available close ("end").
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import Exit


@dataclass
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float


@dataclass
class ExitEvent:
    ts: int
    price: float          # mid price (pre-slippage)
    fraction: float       # fraction of the ORIGINAL position sold here
    reason: str           # 'stop' | 'tp' | 'sm_exit' | 'time' | 'end'


def evaluate(
    exit_cfg: Exit,
    entry_ts: int,
    entry_ref_price: float,
    candles: list[Candle],
    smart_money_exit_ts: int | None = None,
) -> list[ExitEvent]:
    if entry_ref_price <= 0:
        return []
    stop_price = entry_ref_price * (1 - exit_cfg.stop_loss_pct)
    rungs = sorted(exit_cfg.take_profit_ladder, key=lambda r: r.gain_pct)
    rung_filled = [False] * len(rungs)
    time_limit = entry_ts + exit_cfg.time_exit_minutes * 60.0 if exit_cfg.time_exit_minutes else None

    events: list[ExitEvent] = []
    remaining = 1.0

    for c in candles:
        if remaining <= 1e-9:
            break

        # 1. Stop-loss (worst case: assume the low fills the stop).
        if c.low <= stop_price:
            events.append(ExitEvent(c.time, stop_price, remaining, "stop"))
            remaining = 0.0
            break

        # 2. Take-profit ladder.
        for idx, rung in enumerate(rungs):
            if rung_filled[idx]:
                continue
            target = entry_ref_price * (1 + rung.gain_pct)
            if c.high >= target:
                sell = min(rung.sell_pct, remaining)
                if sell > 0:
                    events.append(ExitEvent(c.time, target, sell, "tp"))
                    remaining -= sell
                rung_filled[idx] = True
        if remaining <= 1e-9:
            break

        # 3. Smart-money exit signal.
        if exit_cfg.smart_money_exit and smart_money_exit_ts is not None and c.time >= smart_money_exit_ts:
            events.append(ExitEvent(c.time, c.close, remaining, "sm_exit"))
            remaining = 0.0
            break

        # 4. Time-based exit.
        if time_limit is not None and c.time >= time_limit:
            events.append(ExitEvent(c.time, c.close, remaining, "time"))
            remaining = 0.0
            break

    if remaining > 1e-9 and candles:
        events.append(ExitEvent(candles[-1].time, candles[-1].close, remaining, "end"))

    return events
