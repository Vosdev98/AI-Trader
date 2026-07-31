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
    jito_tip_sol: float = 0.0        # Jito bundle tip per tx (SOL); real value set in config.yaml
    slippage_k: float = 0.5
    slippage_cap_pct: float = 0.30
    latency_seconds_min: float = 2.0
    latency_seconds_max: float = 5.0


class SolConfig(BaseModel):
    mint: str = "So11111111111111111111111111111111111111112"
    fallback_usd: float = 150.0


class CapitalConfig(BaseModel):
    ceiling_usd: float = 50.0
    target_usd: float = 1000.0        # per-book goal — a strategy retires (stops opening) once its book reaches this
    bust_floor_usd: float = 5.0       # out of money — a strategy stops opening once its book falls to/below this
    min_trade_usd: float = 1.0        # cash-constrained sizing floor — don't open a position smaller than this (dust)


class RiskConfig(BaseModel):
    max_position_pct: float = 0.10
    max_concurrent_positions: int = 3
    mandatory_stop_loss: bool = True
    daily_loss_kill_pct: float = 0.20
    live_drift_disable_pct: float = 0.25
    # GLOBAL profit floor applied to EVERY strategy on top of its own exits: once a position is
    # up secure_profit_gain_pct (1.0 = +100%), make sure at least secure_profit_bank_pct of the
    # original is banked (sell DOWN to that). Locks in a win on a big runner even for
    # no-take-profit (trail) configs. Set gain_pct to 0 to disable (pure exit-style comparison).
    secure_profit_gain_pct: float = 1.0
    secure_profit_bank_pct: float = 0.5


class GateConfig(BaseModel):
    min_sample: int = 50
    min_expectancy_usd: float = 0.0


class PollingConfig(BaseModel):
    trending_seconds: int = 60
    new_tokens_seconds: int = 30
    signals_seconds: int = 15
    forward_track_seconds: int = 30
    mark_seconds: int = 6          # fast loop: how often open positions are marked & exited (DexScreener, batched)
    discover_seconds: int = 45     # slow loop: how often new entries are discovered (GMGN, ~1 req/s per IP)
    # GMGN price FALLBACK for freshly-migrated coins DexScreener hasn't indexed yet. Runs as a
    # non-blocking background sweep: gmgn_mark_batch token-info fetches every gmgn_mark_seconds
    # (sequential, so no burst -> safe under ~1 req/s), caching prices used to exit-check those
    # positions on the fast loop. Cached prices are trusted for gmgn_mark_ttl_seconds.
    gmgn_mark_seconds: int = 10
    gmgn_mark_batch: int = 4
    gmgn_mark_ttl_seconds: int = 150
    # Sanity guard: ignore a mark more than this multiple of the entry price — a glitched /
    # wrong-pair feed price (e.g. $32 on a coin bought at $0.004) would otherwise fake a huge
    # unrealized gain or a bogus take-profit. DOWN moves are never clamped (real rugs -> 0).
    mark_sanity_max_mult: float = 100.0


class DiscoveryConfig(BaseModel):
    """Which coins the momentum competition discovers each cycle.

    Widening = pulling ``market trending`` across several order-bys (each surfaces a
    DIFFERENT slice) plus the trenches feed, then de-duping. All sequential GMGN calls on
    the slow discover cadence, so this stays under the ~1 req/s per-IP ceiling."""

    pumpfun_only: bool = True                 # ONLY pump.fun tokens (mint suffix 'pump' + launchpad check)
    log_scans: bool = True                    # log EVERY discovered candidate to the `scans` corpus (for strategy mining)
    trending_interval: str = "5m"
    trending_limit: int = 100
    # Each order-by is one GMGN call ranking the SAME universe differently -> a wider union.
    trending_order_bys: list[str] = Field(
        default_factory=lambda: ["swaps", "volume", "change5m", "marketcap", "smart_degen_count"])
    # Only DEX-listed categories (DexScreener can mark them). On-curve (new_creation/pump)
    # would need GMGN-priced marking — out of scope for the fast batched mark loop.
    trenches_categories: list[str] = Field(default_factory=lambda: ["completed"])


class StorageConfig(BaseModel):
    db_path: str = "data/aitrader.db"


class WebConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8000


class RugRadarConfig(BaseModel):
    """Live signal feed from the Rug Radar bot's Supabase (convergence_events)."""

    enabled: bool = True
    poll_seconds: int = 30
    lookback_hours: int = 6            # cold-start window when no cursor exists yet
    settle_after_minutes: int = 360    # wait this long post-entry before settling via klines
    kline_interval: str = "1m"
    kline_limit: int = 1000


class GmgnCliConfig(BaseModel):
    """Bridge to the official GMGN OpenAPI via the `gmgn-cli` (Node) tool.

    The bot's httpx client targets GMGN's unofficial frontend (gmgn.ai/defi/quotation),
    which Cloudflare blocks for a Python TLS fingerprint. The official OpenAPI
    (openapi.gmgn.ai, X-APIKEY + signing) is reached by the installed `gmgn-cli`, which
    passes Cloudflare and holds the user's valid key in its own config (~/.config/gmgn/.env).
    ``command`` is the argv prefix used to invoke it (override to a built binary or
    ``node /path/dist/index.js`` if you don't want npx to fetch the published package).
    """

    command: list[str] = Field(default_factory=lambda: ["npx", "gmgn-cli"])
    timeout_seconds: float = 60.0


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
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    rugradar: RugRadarConfig = Field(default_factory=RugRadarConfig)
    gmgn_cli: GmgnCliConfig = Field(default_factory=GmgnCliConfig)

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
    # Rug Radar's Supabase (read-only) — feeds the live convergence paper strategy.
    supabase_url: str = Field(default="")
    supabase_key: str = Field(default="")

    def redacted(self) -> dict[str, str]:
        """Safe-to-log view: presence only, never the value."""

        def mask(v: str) -> str:
            return "set" if v else "unset"

        return {
            "gmgn_api_key": mask(self.gmgn_api_key),
            "gmgn_private_key": mask(self.gmgn_private_key),
            "burner_wallet_private_key": mask(self.burner_wallet_private_key),
            "supabase_url": mask(self.supabase_url),
            "supabase_key": mask(self.supabase_key),
            "live": str(self.live).lower(),
        }


@lru_cache(maxsize=1)
def get_config() -> AppConfig:
    return AppConfig.load(os.environ.get("AITRADER_CONFIG"))


@lru_cache(maxsize=1)
def get_secrets() -> Secrets:
    return Secrets()
