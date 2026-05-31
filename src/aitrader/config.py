"""Typed configuration: ``config.yaml`` for behaviour + ``.env`` for secrets.

Nothing in ``config.yaml`` is a secret. All secrets come from environment
variables (loaded from a gitignored ``.env``) via :class:`Secrets`.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config.yaml"


class RetryConfig(BaseModel):
    max_attempts: int = 4
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 16.0


class GmgnConfig(BaseModel):
    base_url: str = "https://gmgn.ai"
    timeout_seconds: float = 15.0
    max_requests_per_minute: int = 60
    retry: RetryConfig = Field(default_factory=RetryConfig)
    cache_ttl_seconds: dict[str, int] = Field(default_factory=dict)

    def ttl_for(self, key: str, default: int = 30) -> int:
        return int(self.cache_ttl_seconds.get(key, default))


class CostsConfig(BaseModel):
    gmgn_fee_pct_per_side: float = 0.01
    priority_fee_sol: float = 0.006
    slippage_k: float = 0.5
    slippage_cap_pct: float = 0.30
    latency_seconds_min: float = 2.0
    latency_seconds_max: float = 5.0


class SolConfig(BaseModel):
    mint: str = "So11111111111111111111111111111111111111112"
    fallback_usd: float = 150.0


class CapitalConfig(BaseModel):
    ceiling_usd: float = 50.0


class RiskConfig(BaseModel):
    max_position_pct: float = 0.10
    max_concurrent_positions: int = 3
    mandatory_stop_loss: bool = True
    daily_loss_kill_pct: float = 0.20
    live_drift_disable_pct: float = 0.25


class GateConfig(BaseModel):
    min_sample: int = 50
    min_expectancy_usd: float = 0.0


class PollingConfig(BaseModel):
    trending_seconds: int = 60
    new_tokens_seconds: int = 30
    signals_seconds: int = 15
    forward_track_seconds: int = 30


class StorageConfig(BaseModel):
    db_path: str = "data/aitrader.db"


class WebConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8000


class AppConfig(BaseModel):
    """Behavioural configuration loaded from ``config.yaml``."""

    chain: str = "sol"
    gmgn: GmgnConfig = Field(default_factory=GmgnConfig)
    costs: CostsConfig = Field(default_factory=CostsConfig)
    sol: SolConfig = Field(default_factory=SolConfig)
    capital: CapitalConfig = Field(default_factory=CapitalConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    gate: GateConfig = Field(default_factory=GateConfig)
    polling: PollingConfig = Field(default_factory=PollingConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    web: WebConfig = Field(default_factory=WebConfig)

    @classmethod
    def load(cls, path: Path | str | None = None) -> "AppConfig":
        cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
        data: dict[str, Any] = {}
        if cfg_path.exists():
            data = yaml.safe_load(cfg_path.read_text()) or {}
        return cls.model_validate(data)

    def db_path(self) -> Path:
        p = Path(self.storage.db_path)
        return p if p.is_absolute() else REPO_ROOT / p


class Secrets(BaseSettings):
    """Secrets from environment / ``.env``. Never logged, never serialized."""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    gmgn_api_key: str = Field(default="gmgn_solbscbaseethmonadtron")
    gmgn_private_key: str = Field(default="")
    burner_wallet_private_key: str = Field(default="")
    live: bool = Field(default=False)

    def redacted(self) -> dict[str, str]:
        """Safe-to-log view: presence only, never the value."""

        def mask(v: str) -> str:
            return "set" if v else "unset"

        return {
            "gmgn_api_key": mask(self.gmgn_api_key),
            "gmgn_private_key": mask(self.gmgn_private_key),
            "burner_wallet_private_key": mask(self.burner_wallet_private_key),
            "live": str(self.live).lower(),
        }


@lru_cache(maxsize=1)
def get_config() -> AppConfig:
    return AppConfig.load(os.environ.get("AITRADER_CONFIG"))


@lru_cache(maxsize=1)
def get_secrets() -> Secrets:
    return Secrets()
