"""Strategy = data. Each ``strategies/*.yaml`` loads into a :class:`StrategyConfig`.

Adding or editing a strategy is a single-file change; no code edits required.
Percentages that mirror GMGN's ``*_rate`` fields are expressed as FRACTIONS
(0.25 == 25%) so they compare directly to snapshot values.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

from ..config import REPO_ROOT

STRATEGIES_DIR = REPO_ROOT / "strategies"


class Filters(BaseModel):
    """Eligibility gate applied to a token snapshot before any entry."""

    lp_burned: bool | None = None
    mint_renounced: bool | None = None
    freeze_renounced: bool | None = None
    not_honeypot: bool | None = None
    max_top_10_holder_pct: float | None = None       # fraction, e.g. 0.25
    max_dev_prior_rugs: int | None = None
    min_liquidity_usd: float | None = None
    max_buy_tax: float | None = None
    max_sell_tax: float | None = None
    stage_in: list[str] | None = None


class Entry(BaseModel):
    """Entry trigger. Only ``smart_money_cluster`` is implemented today."""

    trigger: str = "smart_money_cluster"
    min_wallets: int = 2
    window_minutes: float = 10.0


class TakeProfitRung(BaseModel):
    gain_pct: float                                   # fraction, 0.5 == +50%
    sell_pct: float                                   # fraction of ORIGINAL size

    @field_validator("sell_pct")
    @classmethod
    def _frac(cls, v: float) -> float:
        if not 0 < v <= 1:
            raise ValueError("sell_pct must be in (0, 1]")
        return v


class Exit(BaseModel):
    take_profit_ladder: list[TakeProfitRung] = Field(default_factory=list)
    stop_loss_pct: float = 0.25                        # MANDATORY (>0)
    time_exit_minutes: float | None = None
    smart_money_exit: bool = False

    @field_validator("stop_loss_pct")
    @classmethod
    def _positive_stop(cls, v: float) -> float:
        if not v > 0:
            raise ValueError("stop_loss_pct must be > 0 (a stop-loss is mandatory)")
        return v


class Position(BaseModel):
    size_pct: float = 0.10                              # requested; risk manager caps it


class StrategyConfig(BaseModel):
    name: str
    description: str = ""
    filters: Filters = Field(default_factory=Filters)
    entry: Entry = Field(default_factory=Entry)
    exit: Exit = Field(default_factory=Exit)
    position: Position = Field(default_factory=Position)

    @classmethod
    def from_yaml(cls, path: Path | str) -> "StrategyConfig":
        data = yaml.safe_load(Path(path).read_text()) or {}
        return cls.model_validate(data)


def load_strategies(directory: Path | str | None = None) -> list[StrategyConfig]:
    d = Path(directory) if directory else STRATEGIES_DIR
    out: list[StrategyConfig] = []
    for path in sorted(d.glob("*.yaml")):
        out.append(StrategyConfig.from_yaml(path))
    names = [c.name for c in out]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ValueError(f"Duplicate strategy names: {sorted(dupes)}")
    return out
