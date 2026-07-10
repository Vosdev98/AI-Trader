"""Discovery filters to pump.fun-only when configured: mint-suffix 'pump' is the robust
signal (survives migration), with an explicit launchpad/is_pump field as a bonus. bonk
and non-launchpad tokens are dropped."""
from __future__ import annotations

import asyncio

from aitrader.ingest.providers import DexScreenerPrice, GmgnTrenchesDiscovery, GmgnTrendingDiscovery


def test_best_prices_ignores_pairs_quoted_against_random_tokens():
    """A token's USD price must come from a SOL/USDC/USDT-quoted pool. A high-'liquidity'
    pool quoted against a random memecoin reports a nonsense price and must be ignored
    (this is the Jotchua/BUCKINGHAM $31.40 vs real $0.0059 glitch)."""
    SOL = "So11111111111111111111111111111111111111112"
    USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    pairs = [
        # bogus: highest 'liquidity' but quoted against a random token -> skipped
        {"baseToken": {"address": "JOT"}, "quoteToken": {"address": "BUCKINGHAM"},
         "priceUsd": "31.40", "liquidity": {"usd": 6_943_104.0}},
        {"baseToken": {"address": "JOT"}, "quoteToken": {"address": USDC},
         "priceUsd": "0.005920", "liquidity": {"usd": 356_861.0}},
        {"baseToken": {"address": "JOT"}, "quoteToken": {"address": SOL},
         "priceUsd": "0.005936", "liquidity": {"usd": 256_611.0}},
    ]
    out = DexScreenerPrice._best_prices(pairs)
    assert out["JOT"] == 0.005920          # the USDC pool, not the $31.40 BUCKINGHAM pool


class FakeClient:
    def __init__(self, trending=None, trenches=None):
        self._trending = trending or []
        self._trenches = trenches or {"new_creation": [], "pump": [], "completed": []}

    async def market_trending(self, *, interval="5m", limit=100, order_by="swaps"):
        return list(self._trending)

    async def market_trenches(self):
        return {k: list(v) for k, v in self._trenches.items()}


def test_trending_pumpfun_only_filters_non_pump():
    rows = [
        {"address": "AAApump", "price": 1.0, "symbol": "A"},           # pump suffix -> keep
        {"address": "BBBraydium", "price": 1.0, "symbol": "B"},        # not pump -> drop
        {"address": "CCC", "price": 1.0, "symbol": "C", "launchpad": "pump.fun"},  # launchpad field -> keep
        {"address": "DDDbonk", "price": 1.0, "symbol": "D"},           # bonk -> drop
    ]
    c = FakeClient(trending=rows)

    kept = asyncio.run(GmgnTrendingDiscovery(c, pumpfun_only=True).candidates())
    assert {x.address for x in kept} == {"AAApump", "CCC"}

    # Filter off -> every priceable row passes (pump-only is opt-in).
    allc = asyncio.run(GmgnTrendingDiscovery(c, pumpfun_only=False).candidates())
    assert {x.address for x in allc} == {"AAApump", "BBBraydium", "CCC", "DDDbonk"}


def test_trenches_pumpfun_only_filters_non_pump():
    feed = {"new_creation": [], "pump": [], "completed": [
        {"address": "XXXpump", "usd_market_cap": 50000},
        {"address": "YYYbonk", "usd_market_cap": 50000},               # bonk -> drop
        {"address": "ZZZ", "usd_market_cap": 50000, "is_pump": True},  # is_pump flag -> keep
    ]}
    c = FakeClient(trenches=feed)

    kept = asyncio.run(
        GmgnTrenchesDiscovery(c, categories=("completed",), pumpfun_only=True).candidates())
    assert {x.address for x in kept} == {"XXXpump", "ZZZ"}
