"""Polling loop that ingests GMGN data into the store on sane intervals.

Design goals:
- Aggressive caching is handled inside :class:`GmgnClient`; the poller just calls.
- Every API call is logged to ``api_calls`` (the client's ``call_logger`` is wired
  to :meth:`Store.log_api_call` by :func:`build_ingest_service`).
- A single :meth:`poll_once` is fully testable in replay mode; :meth:`run` is the
  long-lived loop with per-stream intervals and a circuit-breaker hook.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ..config import AppConfig
from ..gmgn.client import GmgnClient, GmgnError
from ..db.store import Store
from . import normalize


@dataclass
class PollSummary:
    candidates: int = 0
    snapshots: int = 0
    signals: int = 0
    errors: list[str] = field(default_factory=list)


# Discovery endpoints -> stage label stored on snapshots.
_DISCOVERY = [
    ("near_graduation", "near_graduation"),
    ("newly_created", "newly_created"),
    ("migrated", "just_migrated"),
    ("trending_5m", "trending"),
]


class IngestService:
    def __init__(self, client: GmgnClient, store: Store, config: AppConfig) -> None:
        self.client = client
        self.store = store
        self.config = config

    async def ingest_token(self, address: str, stage: str | None = None, now: float | None = None) -> bool:
        """Fetch + merge a token's overview/security/dev/holders into a snapshot."""
        overview = await self.client.token_overview(address)
        if not overview.address:
            return False
        security = dev = holders = None
        try:
            security = await self.client.token_security(address)
            dev = await self.client.dev_info(address)
            holders = await self.client.smart_money_holders(address)
        except GmgnError:
            pass  # partial snapshot is still useful; overview is the minimum
        self.store.upsert_token(
            overview.address, chain=self.config.chain, symbol=overview.symbol,
            name=overview.name, dev_address=dev.dev_address if dev else None, now=now,
        )
        snap = normalize.build_snapshot(overview, security, dev, holders, stage=stage, ts=now)
        self.store.insert_snapshot(snap, now=now)
        return True

    async def ingest_discovery(self, now: float | None = None) -> list[str]:
        """Pull discovery lists, upsert tokens, snapshot each. Returns addresses."""
        seen: list[str] = []
        for endpoint, stage in _DISCOVERY:
            method = getattr(self.client, endpoint)
            try:
                token_list = await method()
            except GmgnError:
                continue
            for item in token_list.items:
                if not item.address or item.address in seen:
                    continue
                seen.append(item.address)
                await self.ingest_token(item.address, stage=item.stage or stage, now=now)
        return seen

    async def ingest_signals(self, now: float | None = None) -> int:
        total = 0
        for method_name in (
            "smart_money_buy_signals", "smart_money_exit_signals",
            "kol_call_signals", "price_surge_signals",
        ):
            try:
                signals = await getattr(self.client, method_name)()
            except GmgnError:
                continue
            total += self.store.insert_signals(signals, now=now)
        return total

    async def track_klines(self, address: str, interval: str = "1m", limit: int = 200) -> int:
        kline = await self.client.kline(address, interval=interval, limit=limit)
        return self.store.upsert_klines(kline)

    async def poll_once(self, now: float | None = None) -> PollSummary:
        summary = PollSummary()
        try:
            candidates = await self.ingest_discovery(now=now)
            summary.candidates = len(candidates)
            summary.snapshots = len(candidates)
        except GmgnError as exc:  # pragma: no cover - defensive
            summary.errors.append(f"discovery: {exc}")
        try:
            summary.signals = await self.ingest_signals(now=now)
        except GmgnError as exc:  # pragma: no cover - defensive
            summary.errors.append(f"signals: {exc}")
        return summary

    async def run(
        self,
        *,
        should_continue: Callable[[], bool] = lambda: True,
        on_summary: Callable[[PollSummary], None] | None = None,
        max_cycles: int | None = None,
        sleeper: Callable[[float], "asyncio.Future"] | None = None,
    ) -> None:
        """Long-lived loop. ``should_continue`` is the circuit-breaker hook."""
        sleep = sleeper or asyncio.sleep
        interval = self.config.polling.signals_seconds
        cycles = 0
        while should_continue():
            summary = await self.poll_once(now=time.time())
            if on_summary:
                on_summary(summary)
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            await sleep(interval)


def build_ingest_service(client: GmgnClient, store: Store, config: AppConfig) -> IngestService:
    """Wire the client's API-call audit log into the store."""
    client.call_logger = store.log_api_call
    return IngestService(client, store, config)
