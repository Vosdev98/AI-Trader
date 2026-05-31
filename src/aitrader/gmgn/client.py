"""Async GMGN REST client wrapper.

Responsibilities:
- Build requests from the endpoint registry (never hardcode URLs elsewhere).
- Retry with exponential backoff on transient failures (network, 429, 5xx).
- Enforce a conservative client-side rate cap (GMGN publishes none officially).
- Cache responses per endpoint TTL.
- Log EVERY call (endpoint, params, status, latency, source) via a callback for
  cost/rate auditing — values only, never secrets.
- Support three transport modes: ``live`` (httpx), ``replay`` (fixtures only,
  used by tests/no-key), and ``record`` (httpx + persist fixtures).

Secrets: the API key is sent as a header and is NEVER logged. ``__repr__`` and the
call log redact it.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from ..config import AppConfig, get_config
from . import endpoints as ep
from . import models as m
from .cache import TTLCache, cache_key
from .recorder import FixtureStore

Mode = Literal["live", "replay", "record"]

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


@dataclass
class ApiCallRecord:
    """One audited GMGN call. Contains no secrets."""

    endpoint: str
    params: dict[str, Any]
    status: int | None
    latency_ms: float
    source: str  # "network" | "cache" | "fixture"
    ok: bool
    attempts: int = 1
    error: str | None = None
    ts: float = field(default_factory=time.time)


CallLogger = Callable[[ApiCallRecord], None]
Sleeper = Callable[[float], Awaitable[None]]


class GmgnError(RuntimeError):
    pass


class RateLimiter:
    """Simple sliding-window limiter: at most N starts per 60s."""

    def __init__(self, max_per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_per_minute = max(1, max_per_minute)
        self.clock = clock
        self._starts: deque[float] = deque()

    def delay_needed(self) -> float:
        now = self.clock()
        while self._starts and now - self._starts[0] >= 60.0:
            self._starts.popleft()
        if len(self._starts) < self.max_per_minute:
            return 0.0
        return 60.0 - (now - self._starts[0])

    def record_start(self) -> None:
        self._starts.append(self.clock())


class GmgnClient:
    def __init__(
        self,
        config: AppConfig | None = None,
        api_key: str = "",
        mode: Mode = "replay",
        *,
        http: httpx.AsyncClient | None = None,
        call_logger: CallLogger | None = None,
        fixtures: FixtureStore | None = None,
        sleeper: Sleeper | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or get_config()
        self._api_key = api_key
        self.mode: Mode = mode
        self._http = http
        self._owns_http = http is None
        self.call_logger = call_logger
        self.fixtures = fixtures or FixtureStore()
        self.cache = TTLCache(clock=clock)
        self.rate_limiter = RateLimiter(self.config.gmgn.max_requests_per_minute, clock=clock)
        self._sleep: Sleeper = sleeper or asyncio.sleep
        self._clock = clock

    def __repr__(self) -> str:  # never leak the key
        return f"GmgnClient(mode={self.mode!r}, base_url={self.config.gmgn.base_url!r}, key={'set' if self._api_key else 'unset'})"

    async def __aenter__(self) -> "GmgnClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._http is not None and self._owns_http:
            await self._http.aclose()
            self._http = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            headers = {"Accept": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            self._http = httpx.AsyncClient(
                base_url=self.config.gmgn.base_url,
                timeout=self.config.gmgn.timeout_seconds,
                headers=headers,
            )
        return self._http

    def _log(self, record: ApiCallRecord) -> None:
        if self.call_logger is not None:
            self.call_logger(record)

    async def _fetch(self, endpoint: str, params: dict[str, Any]) -> Any:
        """Core fetch with cache, rate limit, retry, record/replay."""
        chain = self.config.chain
        path_params = {k: v for k, v in params.items() if v is not None}
        key = cache_key(endpoint, path_params)

        cached = self.cache.get(key)
        if cached is not None:
            self._log(ApiCallRecord(endpoint, path_params, status=200, latency_ms=0.0, source="cache", ok=True))
            return cached

        ttl = self.config.gmgn.ttl_for(ep.get_endpoint(endpoint).cache_key)

        if self.mode == "replay":
            payload = self.fixtures.load(endpoint, path_params)
            if payload is None:
                raise GmgnError(f"No fixture for endpoint '{endpoint}' params={path_params}")
            self.cache.set(key, payload, ttl)
            self._log(ApiCallRecord(endpoint, path_params, status=200, latency_ms=0.0, source="fixture", ok=True))
            return payload

        payload, status, attempts = await self._request_with_retry(endpoint, path_params)
        self.cache.set(key, payload, ttl)
        if self.mode == "record":
            self.fixtures.save(endpoint, path_params, payload)
        self._log(
            ApiCallRecord(endpoint, path_params, status=status, latency_ms=0.0, source="network", ok=True, attempts=attempts)
        )
        return payload

    async def _request_with_retry(self, endpoint: str, params: dict[str, Any]) -> tuple[Any, int, int]:
        retry = self.config.gmgn.retry
        # path params (in the URL) vs query params: anything not consumed by the
        # path template is sent as a query string.
        path = ep.build_path(endpoint, self.config.chain, **{k: str(v) for k, v in params.items()})
        consumed = ep.get_endpoint(endpoint).required_params
        query = {k: v for k, v in params.items() if k not in consumed and k != "chain"}

        last_error: Exception | None = None
        for attempt in range(1, retry.max_attempts + 1):
            wait = self.rate_limiter.delay_needed()
            if wait > 0:
                await self._sleep(wait)
            self.rate_limiter.record_start()

            started = self._clock()
            try:
                resp = await self._client().get(path, params=query)
                latency_ms = (self._clock() - started) * 1000.0
                if resp.status_code in RETRYABLE_STATUS:
                    last_error = GmgnError(f"HTTP {resp.status_code} on {endpoint}")
                    if attempt < retry.max_attempts:
                        await self._sleep(self._backoff(attempt))
                        continue
                    self._log(
                        ApiCallRecord(endpoint, params, status=resp.status_code, latency_ms=latency_ms,
                                      source="network", ok=False, attempts=attempt, error=str(last_error))
                    )
                    raise last_error
                resp.raise_for_status()
                return resp.json(), resp.status_code, attempt
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_error = exc
                if attempt < retry.max_attempts:
                    await self._sleep(self._backoff(attempt))
                    continue
                self._log(
                    ApiCallRecord(endpoint, params, status=None, latency_ms=(self._clock() - started) * 1000.0,
                                  source="network", ok=False, attempts=attempt, error=str(exc))
                )
                raise GmgnError(f"GMGN request failed for '{endpoint}': {exc}") from exc
        raise GmgnError(f"GMGN request exhausted retries for '{endpoint}': {last_error}")

    def _backoff(self, attempt: int) -> float:
        base = self.config.gmgn.retry.backoff_base_seconds
        return min(self.config.gmgn.retry.backoff_max_seconds, base * (2 ** (attempt - 1)))

    # --- Typed endpoint methods ------------------------------------------------

    async def token_overview(self, address: str) -> m.TokenOverview:
        return m.TokenOverview.from_raw(await self._fetch("token_overview", {"address": address}))

    async def token_security(self, address: str) -> m.SecurityCheck:
        return m.SecurityCheck.from_raw(await self._fetch("token_security", {"address": address}), address)

    async def dev_info(self, address: str) -> m.DevInfo:
        return m.DevInfo.from_raw(await self._fetch("dev_info", {"address": address}), address)

    async def top_holders(self, address: str) -> m.HolderList:
        return m.HolderList.from_raw(await self._fetch("top_holders", {"address": address}), address)

    async def top_traders(self, address: str) -> m.HolderList:
        return m.HolderList.from_raw(await self._fetch("top_traders", {"address": address}), address)

    async def smart_money_holders(self, address: str) -> m.HolderList:
        return m.HolderList.from_raw(await self._fetch("smart_money_holders", {"address": address}), address)

    async def kol_holders(self, address: str) -> m.HolderList:
        return m.HolderList.from_raw(await self._fetch("kol_holders", {"address": address}), address)

    async def smart_money_buy_signals(self) -> list[m.Signal]:
        return m.Signal.list_from_raw(await self._fetch("smart_money_buy_signal", {}), "smart_money_buy")

    async def smart_money_exit_signals(self) -> list[m.Signal]:
        return m.Signal.list_from_raw(await self._fetch("smart_money_exit_signal", {}), "smart_money_exit")

    async def kol_call_signals(self) -> list[m.Signal]:
        return m.Signal.list_from_raw(await self._fetch("kol_call_signal", {}), "kol_call")

    async def price_surge_signals(self) -> list[m.Signal]:
        return m.Signal.list_from_raw(await self._fetch("price_surge_signal", {}), "price_surge")

    async def newly_created(self) -> m.TokenList:
        return m.TokenList.from_raw(await self._fetch("newly_created", {}), "newly_created")

    async def near_graduation(self) -> m.TokenList:
        return m.TokenList.from_raw(await self._fetch("near_graduation", {}), "near_graduation")

    async def migrated(self) -> m.TokenList:
        return m.TokenList.from_raw(await self._fetch("migrated", {}), "just_migrated")

    async def trending_5m(self) -> m.TokenList:
        return m.TokenList.from_raw(await self._fetch("trending_5m", {}), "trending")

    async def kline(self, address: str, interval: str = "1m", limit: int = 200) -> m.Kline:
        raw = await self._fetch("kline", {"address": address, "interval": interval, "limit": limit})
        return m.Kline.from_raw(raw, address)

    async def sol_price_usd(self) -> float:
        """SOL/USD from GMGN's own SOL token — single source of truth for cost model."""
        try:
            ov = await self.token_overview(self.config.sol.mint)
            if ov.price_usd and ov.price_usd > 0:
                return ov.price_usd
        except GmgnError:
            pass
        return self.config.sol.fallback_usd
