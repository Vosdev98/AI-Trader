"""Apply a strategy's eligibility filters to a token snapshot.

Returns a pass/fail plus the list of failing reasons (for dashboard transparency).
A snapshot may be a sqlite ``Row``, a dict, or anything with ``.get``/mapping
access; values may be ``None`` (unknown) — an unknown value FAILS a constraint that
requires knowing it, because we never trade on missing safety data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .config import Filters


@dataclass
class FilterResult:
    passed: bool
    reasons: list[str]


def _get(snapshot: Mapping[str, Any] | Any, key: str) -> Any:
    if isinstance(snapshot, Mapping):
        return snapshot.get(key)
    try:
        return snapshot[key]  # sqlite3.Row supports __getitem__
    except (KeyError, IndexError, TypeError):
        return getattr(snapshot, key, None)


def _truthy_flag(v: Any) -> bool:
    # snapshots store booleans as 0/1 ints
    return bool(v)


def evaluate(filters: Filters, snapshot: Mapping[str, Any] | Any) -> FilterResult:
    reasons: list[str] = []

    def require_true(key: str, want: bool | None, label: str) -> None:
        if want is None:
            return
        val = _get(snapshot, key)
        if val is None:
            reasons.append(f"{label}: unknown")
        elif _truthy_flag(val) != want:
            reasons.append(f"{label}: {bool(_truthy_flag(val))} != {want}")

    require_true("lp_burned", filters.lp_burned, "lp_burned")
    require_true("mint_renounced", filters.mint_renounced, "mint_renounced")
    require_true("freeze_renounced", filters.freeze_renounced, "freeze_renounced")

    if filters.not_honeypot:
        hp = _get(snapshot, "is_honeypot")
        if hp is None:
            reasons.append("is_honeypot: unknown")
        elif _truthy_flag(hp):
            reasons.append("is_honeypot: True")

    if filters.max_top_10_holder_pct is not None:
        v = _get(snapshot, "top_10_holder_pct")
        if v is None:
            reasons.append("top_10_holder_pct: unknown")
        elif v > filters.max_top_10_holder_pct:
            reasons.append(f"top_10_holder_pct {v} > {filters.max_top_10_holder_pct}")

    if filters.max_dev_prior_rugs is not None:
        v = _get(snapshot, "dev_prior_rugs")
        if v is None:
            reasons.append("dev_prior_rugs: unknown")
        elif v > filters.max_dev_prior_rugs:
            reasons.append(f"dev_prior_rugs {v} > {filters.max_dev_prior_rugs}")

    if filters.min_liquidity_usd is not None:
        v = _get(snapshot, "liquidity_usd")
        if v is None:
            reasons.append("liquidity_usd: unknown")
        elif v < filters.min_liquidity_usd:
            reasons.append(f"liquidity_usd {v} < {filters.min_liquidity_usd}")

    if filters.max_buy_tax is not None:
        v = _get(snapshot, "buy_tax")
        if v is not None and v > filters.max_buy_tax:
            reasons.append(f"buy_tax {v} > {filters.max_buy_tax}")

    if filters.max_sell_tax is not None:
        v = _get(snapshot, "sell_tax")
        if v is not None and v > filters.max_sell_tax:
            reasons.append(f"sell_tax {v} > {filters.max_sell_tax}")

    if filters.stage_in is not None:
        v = _get(snapshot, "stage")
        if v not in filters.stage_in:
            reasons.append(f"stage {v!r} not in {filters.stage_in}")

    # ── selection gates (lenient: unknown value skips the check) ──────────────
    def _max(key: str, cap: float | None, label: str) -> None:
        if cap is None:
            return
        v = _get(snapshot, key)
        if v is not None and v > cap:
            reasons.append(f"{label} {v} > {cap}")

    def _min(key: str, floor: float | None, label: str) -> None:
        if floor is None:
            return
        v = _get(snapshot, key)
        if v is not None and v < floor:
            reasons.append(f"{label} {v} < {floor}")

    _max("bundler_pct", filters.max_bundler_pct, "bundler_pct")
    _max("sniper_pct", filters.max_sniper_pct, "sniper_pct")
    _max("bot_degen_pct", filters.max_bot_degen_pct, "bot_degen_pct")
    _min("top_10_holder_pct", filters.min_top_10_holder_pct, "top_10_holder_pct")
    _min("age_hours", filters.min_age_hours, "age_hours")
    _max("age_hours", filters.max_age_hours, "age_hours")
    _min("kol_count", filters.min_kol_count, "kol_count")
    _max("kol_count", filters.max_kol_count, "kol_count")
    _min("smart_wallets", filters.min_smart_wallets, "smart_wallets")

    if filters.require_dex_paid:
        if not _truthy_flag(_get(snapshot, "dex_paid")):
            reasons.append("dex_paid: required")
    if filters.require_migrated:
        if not _truthy_flag(_get(snapshot, "migrated")):
            reasons.append("migrated: required")

    return FilterResult(passed=not reasons, reasons=reasons)
