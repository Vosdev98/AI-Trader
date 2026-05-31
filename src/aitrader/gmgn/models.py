"""Typed, normalized GMGN response models.

GMGN's raw JSON is permissive and may evolve, so models use ``extra="allow"`` and
tolerant parsing. The goal is a *stable internal shape* the rest of the bot relies
on, decoupled from GMGN's exact field names. Helpers pull the first present key
from a list of candidate names so minor GMGN renames don't break ingestion.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def _first(d: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def _as_float(v: Any, default: float | None = 0.0) -> float | None:
    if v is None:
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _as_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes", "y", "renounced", "burned"}
    return False


class _Base(BaseModel):
    model_config = ConfigDict(extra="allow")


class TokenOverview(_Base):
    address: str
    symbol: str | None = None
    name: str | None = None
    price_usd: float | None = None
    liquidity_usd: float | None = None
    market_cap_usd: float | None = None
    holder_count: int | None = None
    top_10_holder_pct: float | None = None
    dev_holding_pct: float | None = None

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "TokenOverview":
        d = raw.get("data", raw) if isinstance(raw, dict) else {}
        if isinstance(d, dict) and "token" in d and isinstance(d["token"], dict):
            d = d["token"]
        return cls(
            address=str(_first(d, "address", "token_address", "mint", default="")),
            symbol=_first(d, "symbol"),
            name=_first(d, "name"),
            price_usd=_as_float(_first(d, "price", "price_usd")),
            liquidity_usd=_as_float(_first(d, "liquidity", "liquidity_usd", "liq")),
            market_cap_usd=_as_float(_first(d, "market_cap", "market_cap_usd", "mcap")),
            holder_count=_first(d, "holder_count", "holders"),
            top_10_holder_pct=_as_float(_first(d, "top_10_holder_rate", "top_10_holder_pct"), default=None),
            dev_holding_pct=_as_float(_first(d, "dev_token_burn_ratio", "dev_holding_pct", "creator_percentage"), default=None),
        )


class SecurityCheck(_Base):
    address: str
    is_honeypot: bool = False
    mint_authority_renounced: bool = False
    freeze_authority_renounced: bool = False
    lp_burned: bool = False
    buy_tax: float | None = None
    sell_tax: float | None = None

    @classmethod
    def from_raw(cls, raw: dict[str, Any], address: str = "") -> "SecurityCheck":
        d = raw.get("data", raw) if isinstance(raw, dict) else {}
        return cls(
            address=str(_first(d, "address", "token_address", default=address)),
            is_honeypot=_as_bool(_first(d, "is_honeypot", "honeypot", default=False)),
            mint_authority_renounced=_as_bool(
                _first(d, "renounced_mint", "mint_authority_disabled", "mint_renounced", default=False)
            ),
            freeze_authority_renounced=_as_bool(
                _first(d, "renounced_freeze_account", "freeze_authority_disabled", "freeze_renounced", default=False)
            ),
            lp_burned=_as_bool(_first(d, "lp_burned", "burn_status", "is_lp_burned", default=False)),
            buy_tax=_as_float(_first(d, "buy_tax"), default=None),
            sell_tax=_as_float(_first(d, "sell_tax"), default=None),
        )


class DevInfo(_Base):
    address: str
    dev_address: str | None = None
    prior_rugs: int = 0
    launch_count: int = 0

    @classmethod
    def from_raw(cls, raw: dict[str, Any], address: str = "") -> "DevInfo":
        d = raw.get("data", raw) if isinstance(raw, dict) else {}
        return cls(
            address=str(_first(d, "address", "token_address", default=address)),
            dev_address=_first(d, "dev_address", "creator", "creator_address"),
            prior_rugs=int(_first(d, "rug_count", "prior_rugs", "rugged_count", default=0) or 0),
            launch_count=int(_first(d, "launch_count", "created_token_count", default=0) or 0),
        )


class HolderEntry(_Base):
    address: str
    amount_pct: float | None = None
    is_smart_money: bool = False
    is_kol: bool = False


class HolderList(_Base):
    address: str
    holders: list[HolderEntry] = Field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: dict[str, Any], address: str = "") -> "HolderList":
        d = raw.get("data", raw) if isinstance(raw, dict) else {}
        items = d if isinstance(d, list) else _first(d, "holders", "list", default=[])
        holders = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            holders.append(
                HolderEntry(
                    address=str(_first(it, "address", "wallet", default="")),
                    amount_pct=_as_float(_first(it, "amount_percentage", "pct", "rate"), default=None),
                    is_smart_money=_as_bool(_first(it, "is_smart_money", "smart_money", default=False)),
                    is_kol=_as_bool(_first(it, "is_kol", "kol", default=False)),
                )
            )
        return cls(address=address, holders=holders)


class Signal(_Base):
    """A market signal (smart-money buy/exit, KOL call, price surge)."""

    signal_type: str
    token_address: str
    wallet_address: str | None = None
    timestamp: int | None = None
    price_usd: float | None = None

    @classmethod
    def list_from_raw(cls, raw: dict[str, Any], signal_type: str) -> list["Signal"]:
        d = raw.get("data", raw) if isinstance(raw, dict) else {}
        items = d if isinstance(d, list) else _first(d, "signals", "list", default=[])
        out: list[Signal] = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            out.append(
                cls(
                    signal_type=signal_type,
                    token_address=str(_first(it, "token_address", "address", "mint", default="")),
                    wallet_address=_first(it, "wallet_address", "wallet", "address"),
                    timestamp=_first(it, "timestamp", "time", "ts"),
                    price_usd=_as_float(_first(it, "price", "price_usd"), default=None),
                )
            )
        return out


class TokenListItem(_Base):
    address: str
    symbol: str | None = None
    liquidity_usd: float | None = None
    stage: str | None = None


class TokenList(_Base):
    items: list[TokenListItem] = Field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: dict[str, Any], stage: str | None = None) -> "TokenList":
        d = raw.get("data", raw) if isinstance(raw, dict) else {}
        items = d if isinstance(d, list) else _first(d, "rank", "list", "tokens", default=[])
        out = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            out.append(
                TokenListItem(
                    address=str(_first(it, "address", "token_address", "mint", default="")),
                    symbol=_first(it, "symbol"),
                    liquidity_usd=_as_float(_first(it, "liquidity", "liquidity_usd"), default=None),
                    stage=_first(it, "stage", default=stage),
                )
            )
        return cls(items=out)


class Candle(_Base):
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


class Kline(_Base):
    address: str
    candles: list[Candle] = Field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: dict[str, Any], address: str = "") -> "Kline":
        d = raw.get("data", raw) if isinstance(raw, dict) else {}
        items = d if isinstance(d, list) else _first(d, "list", "klines", "candles", default=[])
        candles: list[Candle] = []
        for it in items or []:
            if isinstance(it, dict):
                candles.append(
                    Candle(
                        time=int(_first(it, "time", "ts", "t", default=0) or 0),
                        open=_as_float(_first(it, "open", "o")) or 0.0,
                        high=_as_float(_first(it, "high", "h")) or 0.0,
                        low=_as_float(_first(it, "low", "l")) or 0.0,
                        close=_as_float(_first(it, "close", "c")) or 0.0,
                        volume=_as_float(_first(it, "volume", "v"), default=0.0) or 0.0,
                    )
                )
        return cls(address=address, candles=candles)
