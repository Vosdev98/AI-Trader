"""Reach GMGN's official OpenAPI through the `gmgn-cli` (Node) tool.

Why this exists: the bot's :class:`~aitrader.gmgn.client.GmgnClient` calls GMGN's
*unofficial* frontend surface (``gmgn.ai/defi/quotation/v1`` with a Bearer header), which
Cloudflare 403s for a Python TLS fingerprint. The **official** GMGN OpenAPI lives at
``openapi.gmgn.ai`` (X-APIKEY + timestamp + client_id, Ed25519 signing for trades) and is
reached fine by the installed ``gmgn-cli`` — it passes Cloudflare and reads the user's
valid key from its own config (``~/.config/gmgn/.env``). So rather than reimplement the
OpenAPI + a TLS-impersonating client + key handling in Python, we shell out to that CLI
for the read-only data the live runner needs.

This client implements the subset of :class:`GmgnClient`'s interface the live runner uses
(``token_overview``, ``kline``, ``sol_price_usd``, async context manager). It normalises the
CLI's official-shape output to the bot's models:
  - ``token info`` -> price is the nested ``data.price.price`` (string); liquidity is
    ``data.liquidity``.
  - ``market kline`` -> ``time`` is epoch **milliseconds** (the bot works in seconds) and
    OHLC are **strings**; both are converted here.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import Awaitable, Callable

from ..config import AppConfig
from . import models as m
from .client import ApiCallRecord, CallLogger, GmgnError

# argv -> (returncode, stdout, stderr); injectable so tests don't spawn a process.
CliRunner = Callable[[list[str]], Awaitable[tuple[int, str, str]]]

_RESOLUTION_SECONDS = {
    "1s": 1, "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "4h": 14400, "1d": 86400,
}


def _f(v: object) -> float | None:
    """Coerce str/number to float, dropping NaN and junk."""
    if v is None:
        return None
    try:
        f = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _int(v: object) -> int | None:
    try:
        return int(v) if v is not None else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _ts_seconds(v: object) -> int | None:
    """Kline ``time`` is epoch milliseconds per the GMGN OpenAPI; the bot uses seconds.

    Heuristic so the bridge is correct whether the API ever returns s or ms: anything
    past ~year 2001 in *seconds* (> 1e12) is treated as milliseconds and divided by 1000.
    """
    f = _f(v)
    if f is None:
        return None
    return int(f / 1000) if f > 1e12 else int(f)


class GmgnCliClient:
    def __init__(
        self,
        config: AppConfig,
        *,
        chain: str | None = None,
        command: list[str] | None = None,
        timeout: float | None = None,
        call_logger: CallLogger | None = None,
        runner: CliRunner | None = None,
    ) -> None:
        self.config = config
        self.chain = chain or config.chain
        self.command = list(command) if command is not None else list(config.gmgn_cli.command)
        self.timeout = timeout if timeout is not None else config.gmgn_cli.timeout_seconds
        self.call_logger = call_logger
        self._runner = runner  # tests inject a fake; production spawns the subprocess

    def __repr__(self) -> str:
        return f"GmgnCliClient(command={self.command!r}, chain={self.chain!r})"

    async def __aenter__(self) -> "GmgnCliClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        return None

    # --- subprocess plumbing -------------------------------------------------
    async def _run(self, args: list[str]) -> tuple[int, str, str]:
        if self._runner is not None:
            return await self._runner(args)
        # Resolve the executable via PATH/PATHEXT first. On Windows, `npx`/`npm` are `.CMD`
        # scripts and create_subprocess_exec does NOT do the extension resolution a shell does,
        # so a bare "npx" raises WinError 2 — resolving to the full "npx.CMD" path fixes it.
        exe = shutil.which(self.command[0]) or self.command[0]
        argv = [exe, *self.command[1:], *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, ValueError) as exc:  # command not found / bad argv
            raise GmgnError(f"gmgn-cli not runnable ({self.command!r}): {exc}") from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise GmgnError(f"gmgn-cli timed out after {self.timeout}s: {' '.join(args)}") from exc
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def _json(self, endpoint: str, args: list[str]) -> object:
        started = time.monotonic()
        rc, out, err = await self._run(args)
        latency_ms = (time.monotonic() - started) * 1000.0
        if rc != 0:
            self._log(endpoint, status=rc, ok=False, latency_ms=latency_ms, error=err.strip()[:300])
            raise GmgnError(f"gmgn-cli failed (exit {rc}) for {endpoint}: {err.strip()[:300]}")
        try:
            payload = json.loads(out)
        except json.JSONDecodeError as exc:
            self._log(endpoint, status=rc, ok=False, latency_ms=latency_ms, error="non-JSON output")
            raise GmgnError(f"gmgn-cli non-JSON output for {endpoint}: {out.strip()[:200]}") from exc
        # gmgn-cli --raw returns the API envelope {code, message, data, ...}. Unwrap to
        # `data` (a non-zero code is a real error). Tolerates already-unwrapped fixtures.
        if isinstance(payload, dict) and "data" in payload and ("code" in payload or "message" in payload):
            code = payload.get("code")
            if code not in (0, "0", None):
                msg = payload.get("message") or payload.get("reason") or "error"
                self._log(endpoint, status=1, ok=False, latency_ms=latency_ms, error=str(msg)[:200])
                raise GmgnError(f"gmgn-cli {endpoint}: code {code} - {msg}")
            payload = payload["data"]
        self._log(endpoint, status=0, ok=True, latency_ms=latency_ms)
        return payload

    def _log(self, endpoint: str, *, status: int, ok: bool, latency_ms: float, error: str | None = None) -> None:
        if self.call_logger is None:
            return
        self.call_logger(ApiCallRecord(
            endpoint=endpoint, params={"chain": self.chain}, status=status,
            latency_ms=latency_ms, source="gmgn-cli", ok=ok, error=error,
        ))

    # --- typed endpoints (subset the live runner needs) ----------------------
    async def token_overview(self, address: str) -> m.TokenOverview:
        data = await self._json(
            "token_info",
            ["token", "info", "--chain", self.chain, "--address", address, "--raw"],
        )
        if not isinstance(data, dict):
            raise GmgnError(f"unexpected token info payload for {address[:6]}")
        price = data.get("price")
        if isinstance(price, dict):                 # official shape: price is a nested object
            price_usd = _f(price.get("price"))
        else:
            price_usd = _f(price)                   # tolerate a flat price too
        return m.TokenOverview(
            address=str(data.get("address") or address),
            symbol=data.get("symbol"),
            name=data.get("name"),
            price_usd=price_usd,
            liquidity_usd=_f(data.get("liquidity")),
            holder_count=_int(data.get("holder_count")),
        )

    async def kline(self, address: str, interval: str = "1m", limit: int = 200) -> m.Kline:
        now = int(time.time())
        span = _RESOLUTION_SECONDS.get(interval, 60) * max(1, limit)
        data = await self._json(
            "kline",
            ["market", "kline", "--chain", self.chain, "--address", address,
             "--resolution", interval, "--from", str(now - span), "--to", str(now), "--raw"],
        )
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = data.get("list") or data.get("candles") or data.get("klines") or []
        else:
            rows = []
        candles: list[m.Candle] = []
        for it in rows:
            if not isinstance(it, dict):
                continue
            t = _ts_seconds(it.get("time", it.get("ts", it.get("t"))))
            if t is None:
                continue
            candles.append(m.Candle(
                time=t,
                open=_f(it.get("open", it.get("o"))) or 0.0,
                high=_f(it.get("high", it.get("h"))) or 0.0,
                low=_f(it.get("low", it.get("l"))) or 0.0,
                close=_f(it.get("close", it.get("c"))) or 0.0,
                volume=_f(it.get("volume", it.get("v"))) or 0.0,
            ))
        candles.sort(key=lambda c: c.time)
        return m.Kline(address=address, candles=candles)

    async def market_trending(self, *, interval: str = "5m", limit: int = 100,
                              order_by: str = "swaps") -> list[dict]:
        """Raw trending rows from GMGN `market trending` (the discovery feed).

        Returns the per-token dicts (price, market_cap, price_change_percent5m,
        swaps, holder_count, top_10_holder_rate, bundler_rate, sniper_count,
        smart_degen_count, renowned_count, creation_timestamp, ...). Empty on error."""
        data = await self._json(
            "market_trending",
            ["market", "trending", "--chain", self.chain, "--interval", interval,
             "--limit", str(limit), "--order-by", order_by, "--direction", "desc", "--raw"],
        )
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        if isinstance(data, dict):
            rows = data.get("rank") or data.get("list") or data.get("tokens") or []
            return [r for r in rows if isinstance(r, dict)]
        return []

    async def market_trenches(self) -> dict[str, list[dict]]:
        """Fresh-launch feed: {new_creation (on curve), pump (near-graduation),
        completed (just migrated)}. Each a list of token dicts. Empty on error."""
        data = await self._json(
            "market_trenches", ["market", "trenches", "--chain", self.chain, "--raw"])
        out: dict[str, list[dict]] = {"new_creation": [], "pump": [], "completed": []}
        if isinstance(data, dict):
            for k in out:
                v = data.get(k)
                if isinstance(v, list):
                    out[k] = [r for r in v if isinstance(r, dict)]
        return out

    async def sol_price_usd(self) -> float:
        try:
            ov = await self.token_overview(self.config.sol.mint)
            if ov.price_usd and ov.price_usd > 0:
                return ov.price_usd
        except GmgnError:
            pass
        return self.config.sol.fallback_usd
