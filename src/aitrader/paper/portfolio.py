"""Paper portfolio: current capital + open positions.

Capital starts at the configured ceiling. Realized paper PnL adjusts capital so the
risk manager's percentage limits track the live equity curve.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .engine import TradeResult


@dataclass
class OpenPosition:
    config_name: str
    address: str
    size_usd: float
    entry_fill_price: float
    stop_price: float
    opened_ts: float


@dataclass
class Portfolio:
    capital_usd: float
    realized_pnl_usd: float = 0.0
    open_positions: list[OpenPosition] = field(default_factory=list)

    @property
    def concurrent(self) -> int:
        return len(self.open_positions)

    def open(self, pos: OpenPosition) -> None:
        self.open_positions.append(pos)

    def close(self, address: str, result: TradeResult) -> None:
        self.open_positions = [p for p in self.open_positions if p.address != address]
        self.realized_pnl_usd += result.net_pnl_usd
        self.capital_usd += result.net_pnl_usd
