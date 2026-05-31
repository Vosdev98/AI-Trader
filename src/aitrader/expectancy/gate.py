"""The expectancy gate: decide whether a config is trustworthy enough to risk capital.

Status values:
- ``INSUFFICIENT``: fewer than ``min_sample`` trades — not enough evidence yet.
- ``FAILING``: enough trades but expectancy is NOT strictly above the bar after
  costs. This includes the "positive raw, negative net" trap — flagged ruthlessly.
- ``TRUSTED``: enough trades AND expectancy clears the bar net of all costs.

Only ``TRUSTED`` configs may ever trade live (enforced again server-side in M6).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import GateConfig
from .tracker import ExpectancyMetrics

INSUFFICIENT = "INSUFFICIENT"
FAILING = "FAILING"
TRUSTED = "TRUSTED"


@dataclass
class GateResult:
    status: str
    reason: str

    @property
    def is_trusted(self) -> bool:
        return self.status == TRUSTED


def classify(metrics: ExpectancyMetrics, gate: GateConfig) -> GateResult:
    if metrics.trade_count < gate.min_sample:
        return GateResult(
            INSUFFICIENT,
            f"{metrics.trade_count}/{gate.min_sample} trades — need more evidence",
        )
    if metrics.expectancy_usd <= gate.min_expectancy_usd:
        if metrics.raw_positive_net_negative:
            return GateResult(
                FAILING,
                f"positive raw (${metrics.gross_expectancy_usd:.4f}) but NEGATIVE "
                f"after costs (${metrics.expectancy_usd:.4f})",
            )
        return GateResult(
            FAILING,
            f"expectancy ${metrics.expectancy_usd:.4f} <= bar ${gate.min_expectancy_usd:.4f}",
        )
    return GateResult(
        TRUSTED,
        f"expectancy ${metrics.expectancy_usd:.4f} over {metrics.trade_count} trades",
    )
