"""Bridge: read Rug Radar's live signals from Supabase as paper-trade entries.

Rug Radar (the Node bot) writes ``convergence_events`` to Supabase whenever its
curated wallet bank clusters into a token. We consume those rows, read-only, via
Supabase's PostgREST API — decoupled, with zero changes to Rug Radar. Each event
is a pre-formed entry trigger (the cluster already happened), carrying the entry
market cap / price / time and the tracked-wallet count.

Async (httpx.AsyncClient) to match the GMGN client + the live runner loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import httpx


def _num(v: object) -> float | None:
    try:
        f = float(v)  # type: ignore[arg-type]
        return f if f == f else None  # drop NaN
    except (TypeError, ValueError):
        return None


def iso_to_ts(iso: str) -> int:
    """ISO-8601 (with Z or offset) -> epoch seconds. 0 on failure."""
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except (ValueError, AttributeError):
        return 0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ConvergenceSignal:
    token_address: str
    symbol: str | None
    tier: str | None
    tracked_wallets: int
    mc_at_alert: float | None
    price_at_alert: float | None
    alerted_at_iso: str
    fire_ts: int
    event_id: str = ""  # convergence_events PK ("<token>:<tier>"); cursor tie-breaker


class RugRadarBridge:
    """Read-only client for Rug Radar's Supabase tables (PostgREST)."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        http: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._http = http
        self._owns_http = http is None
        self._transport = transport  # for tests: build our own client (with headers) over a mock
        self.timeout = timeout

    def is_available(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            kwargs: dict = dict(
                base_url=self.base_url,
                timeout=self.timeout,
                headers={
                    "apikey": self.api_key,
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept": "application/json",
                },
            )
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._http = httpx.AsyncClient(**kwargs)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and self._owns_http:
            await self._http.aclose()
            self._http = None

    async def convergence_since(
        self,
        after_iso: str,
        *,
        after_id: str = "",
        min_wallets: int = 2,
        limit: int = 200,
    ) -> list[ConvergenceSignal]:
        """One page of convergence events after the cursor, oldest-first.

        The cursor is the composite **(alerted_at, id)** keyset: rows are ordered by
        ``alerted_at.asc,id.asc`` and we fetch strictly after ``(after_iso, after_id)``.
        ``id`` (the ``<token>:<tier>`` PK) is the unique tie-breaker, so events that
        share an ``alerted_at`` timestamp are never skipped at a page boundary — the
        caller pages by passing the last returned event's ``(alerted_at_iso, event_id)``.
        On cold start (``after_id`` empty) we fall back to a plain ``alerted_at`` window.
        """
        params = {
            "select": "id,token,symbol,tier,tracked_wallets,mc_at_alert,price_at_alert,alerted_at",
            "tracked_wallets": f"gte.{min_wallets}",
            "order": "alerted_at.asc,id.asc",
            "limit": str(limit),
        }
        if after_id:
            # Keyset: alerted_at > t  OR  (alerted_at == t AND id > last_id).
            params["or"] = (
                f"(alerted_at.gt.{after_iso},and(alerted_at.eq.{after_iso},id.gt.{after_id}))"
            )
        else:
            params["alerted_at"] = f"gt.{after_iso}"
        resp = await self._client().get("/rest/v1/convergence_events", params=params)
        resp.raise_for_status()
        body = resp.json()
        rows = body if isinstance(body, list) else []  # tolerate a non-array 200 body
        out: list[ConvergenceSignal] = []
        for r in rows:
            token = r.get("token")
            alerted = r.get("alerted_at")
            if not token or not alerted:
                continue
            out.append(
                ConvergenceSignal(
                    token_address=token,
                    symbol=r.get("symbol"),
                    tier=r.get("tier"),
                    tracked_wallets=int(r.get("tracked_wallets") or 0),
                    mc_at_alert=_num(r.get("mc_at_alert")),
                    price_at_alert=_num(r.get("price_at_alert")),
                    alerted_at_iso=alerted,
                    fire_ts=iso_to_ts(alerted),
                    event_id=str(r.get("id") or ""),
                )
            )
        return out
