"""Normalize raw GMGN models into flat rows for the store.

Keeps the merge logic (overview + security + dev + holders + stage -> one snapshot)
in one place so the poller and tests share identical semantics.
"""

from __future__ import annotations

from typing import Any

from ..gmgn import models as m


def build_snapshot(
    overview: m.TokenOverview,
    security: m.SecurityCheck | None = None,
    dev: m.DevInfo | None = None,
    holders: m.HolderList | None = None,
    stage: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    """Merge per-token GMGN reads into a single snapshot row dict."""
    smart = kol = None
    if holders is not None:
        smart = sum(1 for h in holders.holders if h.is_smart_money)
        kol = sum(1 for h in holders.holders if h.is_kol)

    snap: dict[str, Any] = {
        "address": overview.address,
        "price_usd": overview.price_usd,
        "liquidity_usd": overview.liquidity_usd,
        "market_cap_usd": overview.market_cap_usd,
        "holder_count": overview.holder_count,
        "top_10_holder_pct": overview.top_10_holder_pct,
        "dev_holding_pct": overview.dev_holding_pct,
        "stage": stage,
        "smart_money_holders": smart,
        "kol_holders": kol,
    }
    if security is not None:
        snap.update(
            is_honeypot=security.is_honeypot,
            mint_renounced=security.mint_authority_renounced,
            freeze_renounced=security.freeze_authority_renounced,
            lp_burned=security.lp_burned,
            buy_tax=security.buy_tax,
            sell_tax=security.sell_tax,
        )
    if dev is not None:
        snap["dev_prior_rugs"] = dev.prior_rugs
    if ts is not None:
        snap["ts"] = ts
    return snap
