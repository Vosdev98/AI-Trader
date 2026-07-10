"""Realistic cost model — the part most bots fake. Do not make it optimistic.

Components (all configurable in ``config.yaml``):
- GMGN fee: 1% per side (2% round trip), charged on notional.
- Priority fee + Jito tip: a flat SOL amount paid on EVERY transaction (entry and
  each partial exit), converted to USD via SOL price.
- Slippage: scales with position size relative to pool liquidity, capped. Buys fill
  HIGHER, sells fill LOWER.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import CostsConfig


@dataclass
class CostModel:
    fee_pct_per_side: float
    priority_fee_sol: float
    slippage_k: float
    slippage_cap_pct: float
    sol_price_usd: float
    jito_tip_sol: float = 0.0

    @classmethod
    def from_config(cls, costs: CostsConfig, sol_price_usd: float) -> "CostModel":
        return cls(
            fee_pct_per_side=costs.gmgn_fee_pct_per_side,
            priority_fee_sol=costs.priority_fee_sol,
            slippage_k=costs.slippage_k,
            slippage_cap_pct=costs.slippage_cap_pct,
            sol_price_usd=sol_price_usd,
            jito_tip_sol=costs.jito_tip_sol,
        )

    def slippage_pct(self, position_usd: float, liquidity_usd: float) -> float:
        if liquidity_usd <= 0:
            return self.slippage_cap_pct
        raw = self.slippage_k * position_usd / liquidity_usd
        return min(self.slippage_cap_pct, max(0.0, raw))

    def buy_fill_price(self, mid: float, position_usd: float, liquidity_usd: float) -> float:
        return mid * (1.0 + self.slippage_pct(position_usd, liquidity_usd))

    def sell_fill_price(self, mid: float, position_usd: float, liquidity_usd: float) -> float:
        return mid * (1.0 - self.slippage_pct(position_usd, liquidity_usd))

    def side_fee_usd(self, notional_usd: float) -> float:
        return abs(notional_usd) * self.fee_pct_per_side

    def priority_fee_usd(self) -> float:
        # Flat SOL cost paid on EVERY transaction: priority fee + Jito bundle tip.
        return (self.priority_fee_sol + self.jito_tip_sol) * self.sol_price_usd
