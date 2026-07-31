"""Live data providers for the paper competition.

- ``GmgnTrendingDiscovery`` finds momentum candidates via GMGN `market trending`
  (a few calls per cycle — well under the ~1 req/s per-IP ceiling), normalising the
  raw rows into the feature keys the strategy filters/entry gates read.
- ``DexScreenerPrice`` marks open positions (free, no key, ~300 req/min) — the right
  tool for frequent per-position price marks that GMGN's rate limit can't sustain.

Both degrade gracefully (return []/None on any error) so a data hiccup pauses trading
for a cycle rather than crashing the loop.
"""

from __future__ import annotations

from typing import Any

import asyncio

import httpx

from ..gmgn.cli_client import GmgnCliClient
from ..gmgn.client import GmgnError
from ..paper.competition import Candidate

_PCT = lambda v: (float(v) / 100.0 if v is not None and _isnum(v) else None)  # noqa: E731


def _isnum(v: Any) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _f(v: Any) -> float | None:
    return float(v) if _isnum(v) else None


def _now_hours_since(ts: Any) -> float | None:
    import time
    t = _f(ts)
    if t is None:
        return None
    if t > 1e12:  # ms
        t /= 1000.0
    return max(0.0, (time.time() - t) / 3600.0)


def _truthy(v: Any) -> bool:
    # GMGN mixes bools, 1/0, and "yes"/"no" strings — bool("no") is True, so handle strings.
    if isinstance(v, str):
        return v.strip().lower() in ("1", "yes", "true", "y")
    return bool(v)


def _is_pumpfun(addr: Any, row: dict | None = None) -> bool:
    """True iff this token is a pump.fun launch. The robust signal is the mint's vanity
    suffix ``pump`` — pump.fun grinds mint addresses ending in "pump", fixed at creation
    and unchanged by migration (the coin DJ scanned, ...gXjpump, is one). Also accept an
    explicit launchpad/is_pump field when a row carries one (trending/trenches rows usually
    don't). Excludes LetsBonk ("bonk" suffix) and non-launchpad tokens — pump.fun ONLY."""
    if addr and str(addr).lower().endswith("pump"):
        return True
    if row is not None:
        lp = str(row.get("launchpad_platform") or row.get("launchpad") or "").lower()
        if "pump" in lp:                       # "pump.fun" / "pump"
            return True
        if _truthy(row.get("is_pump")):
            return True
    return False


class GmgnTrendingDiscovery:
    """Discovery via GMGN trending. ``interval``/``order_by`` come from the lane."""

    def __init__(self, client: GmgnCliClient, *, interval: str = "5m",
                 order_by: str = "swaps", limit: int = 100, pumpfun_only: bool = False) -> None:
        self.client = client
        self.interval = interval
        self.order_by = order_by
        self.limit = limit
        self.pumpfun_only = pumpfun_only

    async def candidates(self) -> list[Candidate]:
        try:
            rows = await self.client.market_trending(
                interval=self.interval, limit=self.limit, order_by=self.order_by)
        except (GmgnError, Exception):  # noqa: BLE001 - never crash the loop on discovery
            return []
        out: list[Candidate] = []
        for r in rows:
            addr = r.get("address") or r.get("token_address")
            price = _f(r.get("price"))
            if not addr or not price or price <= 0:
                continue
            if self.pumpfun_only and not _is_pumpfun(addr, r):
                continue
            dad = r.get("dexscr_ad")
            feats: dict[str, Any] = {
                "market_cap_usd": _f(r.get("market_cap")),
                "liquidity_usd": _f(r.get("liquidity")),
                # GMGN *_rate fields are already fractions (0.63 = 63%).
                "top_10_holder_pct": _f(r.get("top_10_holder_rate")),
                "bundler_pct": _f(r.get("bundler_rate")),
                "sniper_pct": _f(r.get("sniper_rate")),
                "bot_degen_pct": _f(r.get("bot_degen_rate")),
                # dexscr_ad = the token paid for a DexScreener profile/boost.
                "dex_paid": None if dad is None else bool(dad),
                "migrated": True,  # trending is post-launch; treat as tradable
                "age_hours": _now_hours_since(r.get("open_timestamp") or r.get("creation_timestamp")),
                "kol_count": _f(r.get("renowned_count")),
                "smart_wallets": _f(r.get("smart_degen_count")),
                "price_change_5m": _pct_change(r.get("price_change_percent5m") or r.get("price_change_percent1m")),
                "buy_share": _buy_share(r.get("buys"), r.get("sells")),
                "swaps": _f(r.get("swaps")),
                "is_honeypot": _truthy(r.get("is_honeypot")),
                "_source": f"trending:{self.order_by}",
            }
            out.append(Candidate(
                address=str(addr), price_usd=price, symbol=r.get("symbol"), name=r.get("name"),
                liquidity_usd=_f(r.get("liquidity")) or 0.0, features=feats,
            ))
        return out


def _pct_change(v: Any) -> float | None:
    f = _f(v)
    if f is None:
        return None
    return f / 100.0 if abs(f) > 1.5 else f  # normalise % -> fraction


def _buy_share(buys: Any, sells: Any) -> float | None:
    b, s = _f(buys), _f(sells)
    if b is None or s is None or (b + s) <= 0:
        return None
    return b / (b + s)


class DexScreenerPrice:
    """Mark open positions via DexScreener (free, no key, ~300 req/min on the token
    endpoint). Prices are fetched in BATCHES — the `/tokens/{a1,a2,...}` endpoint takes
    up to 30 addresses per call — so N open positions cost ceil(N/30) calls, not N. A
    small min-interval spacer keeps us comfortably under the rate limit. This is what
    lets the mark/exit loop run on a tight interval without tripping the cap."""

    _MAX_BATCH = 30
    # Real USD-pricing quote assets. A token's USD price MUST be read from a pool quoted
    # against one of these — a pool quoted against a random memecoin (e.g. Jotchua/BUCKINGHAM)
    # reports a nonsense USD price and can even carry the highest "liquidity", so trusting the
    # max-liquidity pair blindly produced fake +735454% marks. Mints: wSOL / USDC / USDT.
    _QUOTE_MINTS = frozenset({
        "So11111111111111111111111111111111111111112",   # wSOL / SOL
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",   # USDC
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",   # USDT
    })

    def __init__(self, timeout: float = 8.0, min_interval: float = 0.25) -> None:
        self._client: httpx.AsyncClient | None = None
        self._timeout = timeout
        self._min_interval = min_interval   # ~4 req/s => ~240/min, under the 300/min cap
        self._last_call = 0.0

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def _space(self) -> None:
        import time as _t
        wait = self._min_interval - (_t.monotonic() - self._last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_call = _t.monotonic()

    @classmethod
    def _best_prices(cls, pairs: list) -> dict[str, float]:
        """Highest-liquidity pair's priceUsd per base-token address — but ONLY among pairs
        quoted against a real pricing asset (SOL/USDC/USDT). Pairs quoted against a random
        token report bogus USD prices, so they're skipped even if they claim more liquidity."""
        best: dict[str, tuple[float, float | None]] = {}
        for p in pairs or []:
            addr = (p.get("baseToken") or {}).get("address")
            if not addr:
                continue
            if (p.get("quoteToken") or {}).get("address") not in cls._QUOTE_MINTS:
                continue                                   # untrusted quote -> nonsense USD price
            liq = (p.get("liquidity") or {}).get("usd") or 0.0
            liq = float(liq) if _isnum(liq) else 0.0
            if addr not in best or liq > best[addr][0]:
                best[addr] = (liq, _f(p.get("priceUsd")))
        return {a: pr for a, (_, pr) in best.items() if pr and pr > 0}

    async def prices(self, addresses: list[str]) -> dict[str, float]:
        """Batch price fetch → {address: priceUsd}. Tokens without a DEX pair (on-curve /
        unlisted) are simply absent from the result."""
        uniq = list(dict.fromkeys(a for a in addresses if a))
        out: dict[str, float] = {}
        http = await self._http()
        for i in range(0, len(uniq), self._MAX_BATCH):
            chunk = uniq[i:i + self._MAX_BATCH]
            await self._space()
            try:
                resp = await http.get("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk))
                resp.raise_for_status()
                out.update(self._best_prices((resp.json() or {}).get("pairs") or []))
            except Exception:  # noqa: BLE001 - a failed batch just leaves those unmarked this tick
                continue
        return out

    async def price(self, address: str) -> float | None:
        return (await self.prices([address])).get(address)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class GmgnPrice:
    """Fallback price via GMGN `token info` for coins DexScreener hasn't indexed yet
    (freshly-migrated pump.fun on pumpswap). One subprocess call per address — the runner
    rate-paces how often it calls this (a small batch per sweep) to stay under GMGN's
    ~1 req/s per-IP ceiling. Returns None on any error/miss so the loop never crashes."""

    def __init__(self, client: GmgnCliClient) -> None:
        self.client = client

    async def price(self, address: str) -> float | None:
        try:
            ov = await self.client.token_overview(address)
        except Exception:  # noqa: BLE001
            return None
        px = getattr(ov, "price_usd", None)
        return px if px and px > 0 else None


class GmgnTrenchesDiscovery:
    """Fresh pump.fun launches via GMGN `market trenches`. Default to the `completed`
    (just-migrated) category — those are on a DEX so DexScreener can price/mark them.
    On-curve categories (new_creation / pump) aren't on a DEX yet, so they're off by
    default (they'd need GMGN-priced marking). Candidates carry price_usd=0.0; the
    competition runner fetches the live entry price when it actually opens one."""

    def __init__(self, client: GmgnCliClient, *, categories: tuple[str, ...] = ("completed",),
                 pumpfun_only: bool = False) -> None:
        self.client = client
        self.categories = categories
        self.pumpfun_only = pumpfun_only

    async def candidates(self) -> list[Candidate]:
        try:
            feed = await self.client.market_trenches()
        except (GmgnError, Exception):  # noqa: BLE001
            return []
        out: list[Candidate] = []
        for cat in self.categories:
            for r in feed.get(cat, []):
                addr = r.get("address")
                mcap = _f(r.get("usd_market_cap")) or _f(r.get("market_cap"))
                if not addr or not mcap or mcap <= 0:
                    continue
                if self.pumpfun_only and not _is_pumpfun(addr, r):
                    continue
                out.append(Candidate(
                    address=str(addr), price_usd=0.0, symbol=r.get("symbol"), name=r.get("name"),
                    liquidity_usd=_f(r.get("liquidity")) or 0.0,
                    features={
                        "market_cap_usd": mcap,
                        "liquidity_usd": _f(r.get("liquidity")),
                        "top_10_holder_pct": _f(r.get("top_10_holder_rate")),
                        "bundler_pct": _f(r.get("bundler_trader_amount_rate")) or _f(r.get("bundler_rate")),
                        "bot_degen_pct": _f(r.get("bot_degen_rate")),
                        "dex_paid": None if r.get("dexscr_ad") is None else _truthy(r.get("dexscr_ad")),
                        "migrated": cat == "completed",
                        "progress": _f(r.get("progress")),
                        "age_hours": _now_hours_since(r.get("complete_timestamp") or r.get("open_timestamp") or r.get("created_timestamp")),
                        "kol_count": _f(r.get("renowned_count")),
                        "smart_wallets": _f(r.get("smart_degen_count")),
                        "buy_share": _buy_share(r.get("buys_24h"), r.get("sells_24h")),
                        "swaps": _f(r.get("swaps_24h")),
                        "is_honeypot": _truthy(r.get("is_honeypot")),
                        "stage": cat,
                        "_source": f"trenches:{cat}",
                    },
                ))
        return out


class CompositeDiscovery:
    """Monitor several channels at once (e.g. trending movers + fresh launches).
    Merges each provider's candidates, de-duped by address (first provider wins)."""

    def __init__(self, providers: list) -> None:
        self.providers = providers

    async def candidates(self) -> list[Candidate]:
        seen: set[str] = set()
        out: list[Candidate] = []
        for p in self.providers:
            try:
                cands = await p.candidates()
            except Exception:  # noqa: BLE001 - one dead channel shouldn't kill the rest
                cands = []
            for c in cands:
                if c.address in seen:
                    continue
                seen.add(c.address)
                out.append(c)
        return out
