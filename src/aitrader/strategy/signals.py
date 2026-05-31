"""Entry-trigger evaluation: smart-money cluster buys.

A cluster fires when >= ``min_wallets`` DISTINCT smart-money wallets buy the same
token within a rolling ``window_minutes`` window. The fire time/price is taken from
the buy that completes the cluster (the Nth distinct wallet).
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import Entry


@dataclass
class ClusterEntry:
    token_address: str
    fire_ts: int
    price_usd: float | None
    wallet_count: int


@dataclass
class BuyEvent:
    token_address: str
    wallet_address: str
    ts: int
    price_usd: float | None = None


def detect_cluster(entry: Entry, buys: list[BuyEvent]) -> ClusterEntry | None:
    """Return the first cluster entry, or None. ``buys`` need not be pre-sorted."""
    if entry.trigger != "smart_money_cluster":
        raise ValueError(f"Unsupported entry trigger: {entry.trigger}")
    window = entry.window_minutes * 60.0
    ordered = sorted((b for b in buys if b.ts is not None), key=lambda b: b.ts)

    # Sliding window of (ts, wallet) keeping only distinct wallets within `window`.
    for i, pivot in enumerate(ordered):
        wallets: dict[str, int] = {}
        for b in ordered[: i + 1]:
            if pivot.ts - b.ts <= window:
                wallets[b.wallet_address] = b.ts
        if len(wallets) >= entry.min_wallets:
            return ClusterEntry(
                token_address=pivot.token_address,
                fire_ts=pivot.ts,
                price_usd=pivot.price_usd,
                wallet_count=len(wallets),
            )
    return None
