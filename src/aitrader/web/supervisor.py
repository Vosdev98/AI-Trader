"""Bot supervisor — owns the paper-competition loop as a background task.

The dashboard server runs standalone (no bots). "Start Bots" calls :meth:`start`
(spawns the CompetitionRunner loop), "Stop Bots" calls :meth:`stop` (loop exits,
server stays up). The runner factory is injectable so tests drive it with fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..config import AppConfig
from ..db.store import Store


class BotSupervisor:
    def __init__(
        self,
        config: AppConfig,
        *,
        store_path: str | None = None,
        runner_factory: Callable[[Store], Any] | None = None,
    ) -> None:
        self.config = config
        self._store_path = store_path or str(config.db_path())
        self._runner_factory = runner_factory
        self._task: asyncio.Task | None = None
        self._running = False
        self._started_at: float | None = None
        self._cycles = 0
        self._last: dict[str, Any] | None = None
        self._preflight: dict[str, Any] | None = None
        self._error: str | None = None
        self._runner: Any = None
        self._cleanup: list[Callable[[], Awaitable[None]]] = []

    # --- lifecycle -----------------------------------------------------------
    async def start(self) -> dict[str, Any]:
        if self._running:
            return self.status()
        self._error = None
        try:
            store = Store.open(self._store_path)
            factory = self._runner_factory or self._default_runner
            self._runner = factory(store)
        except Exception as exc:  # noqa: BLE001 - surface start failures to the UI
            self._error = f"start failed: {exc}"
            return self.status()
        # Preflight: confirm discovery actually returns coins before we "run". Otherwise
        # the bots trade nothing SILENTLY (the recurring "0 coins" trap) — surface a loud,
        # specific error pointing at the usual cause (key/config), but still start in case
        # it's a transient blip. Skipped when the runner has no discovery (test fakes).
        disc = getattr(self._runner, "discovery", None)
        if disc is not None:
            n: int | None = None
            try:
                n = len(await disc.candidates())
            except Exception as exc:  # noqa: BLE001
                self._error = f"GMGN preflight error: {exc}"
            if n == 0 and not self._error:
                self._error = ("GMGN preflight: discovery returned 0 candidates. Check GMGN_API_KEY in "
                               "~/.config/gmgn/.env (it OVERRIDES any injected env), that gmgn-cli is installed "
                               "globally, and IPv4 connectivity (the CLI is IPv4-only).")
            self._preflight = {"candidates": n}
        self._running = True
        self._started_at = time.time()
        self._cycles = 0
        self._task = asyncio.create_task(self._loop())
        return self.status()

    async def stop(self) -> dict[str, Any]:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        for close in self._cleanup:
            with contextlib.suppress(Exception):
                await close()
        self._cleanup.clear()
        self._runner = None
        return self.status()

    async def close_all(self) -> dict[str, Any]:
        """Flatten every open position at its current price, then halt. If bots are running,
        the loop is cancelled FIRST (keeping the runner alive so partial-fill state is exact),
        then we close and tear down. If stopped, a throwaway runner reseeds from the DB and
        closes. Returns status with a ``closed`` count."""
        runner = self._runner
        if self._task is not None:                 # stop the loop, but keep the runner object
            self._running = False
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        if runner is None:                          # bots were stopped -> reseed via a temp runner
            try:
                store = Store.open(self._store_path)
                runner = (self._runner_factory or self._default_runner)(store)
            except Exception as exc:  # noqa: BLE001
                self._error = f"close-all failed: {exc}"
                return self.status()
        closed = 0
        try:
            fn = getattr(runner, "close_all", None)
            if fn is not None:
                closed = await fn()
        except Exception as exc:  # noqa: BLE001
            self._error = f"close-all error: {exc}"
        finally:
            for close in self._cleanup:
                with contextlib.suppress(Exception):
                    await close()
            self._cleanup.clear()
            self._runner = None
            self._running = False
        st = self.status()
        st["closed"] = closed
        return st

    async def _loop(self) -> None:
        def on_summary(s: Any) -> None:
            self._cycles += 1
            self._last = {
                "opened": s.opened, "closed": s.closed, "marked": s.marked,
                "skipped": s.skipped, "candidates": getattr(s, "candidates", 0),
                "filtered": getattr(s, "filtered", 0),
                "retired": getattr(s, "retired", 0), "busted": getattr(s, "busted", 0),
                "open_now": s.open_now, "errors": s.errors[:3],
            }
        try:
            await self._runner.run(
                should_continue=lambda: self._running,
                on_summary=on_summary,
                mark_interval=self.config.polling.mark_seconds,
                discover_interval=self.config.polling.discover_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._error = f"loop crashed: {exc}"
            self._running = False

    # --- default (live) runner ----------------------------------------------
    def _default_runner(self, store: Store) -> Any:
        from ..gmgn.cli_client import GmgnCliClient
        from ..ingest.providers import (CompositeDiscovery, DexScreenerPrice, GmgnPrice,
                                        GmgnTrenchesDiscovery, GmgnTrendingDiscovery)
        from ..paper.competition import CompetitionRunner
        from ..paper.costs import CostModel
        from ..strategy.config import load_strategies

        strategies = [s for s in load_strategies() if s.entry.trigger == "momentum"]
        # Fallback SOL price avoids blocking startup on a network call; the flat
        # priority/Jito cost barely moves with SOL, so this is fine for paper.
        cost = CostModel.from_config(self.config.costs, self.config.sol.fallback_usd)
        client = GmgnCliClient(self.config, call_logger=store.log_api_call)
        # Widen discovery: rank trending several ways (each order-by surfaces a different
        # slice of the SAME universe) + the freshly-migrated trenches feed, all pump.fun
        # only. CompositeDiscovery de-dupes the union by address. All sequential GMGN calls
        # on the slow discover cadence, so we stay under the ~1 req/s per-IP ceiling.
        d = self.config.discovery
        providers: list[Any] = [
            GmgnTrendingDiscovery(client, interval=d.trending_interval, order_by=ob,
                                  limit=d.trending_limit, pumpfun_only=d.pumpfun_only)
            for ob in d.trending_order_bys
        ]
        providers.append(GmgnTrenchesDiscovery(
            client, categories=tuple(d.trenches_categories), pumpfun_only=d.pumpfun_only))
        discovery = CompositeDiscovery(providers)
        price = DexScreenerPrice()
        self._cleanup = [client.aclose, price.aclose]
        # GMGN price fallback marks fresh migrations DexScreener hasn't indexed yet (bounded
        # background sweep; intervals/batch/TTL default from config.polling inside run()).
        return CompetitionRunner(store, self.config, strategies, cost, discovery, price,
                                 gmgn_price=GmgnPrice(client))

    def live_marks(self) -> dict[int, float]:
        """Current mark price per open trade_id, from the runner's in-memory state (no
        extra network). Empty when bots are stopped. Powers the live tape's unrealized PnL."""
        r = self._runner
        if not self._running or r is None:
            return {}
        positions = getattr(r, "_positions", None) or {}
        return {tid: pos.last_mark for tid, pos in positions.items()
                if getattr(pos, "last_mark", 0)}

    # --- status --------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        strat_names: list[str] = []
        if self._runner is not None and getattr(self._runner, "strategies", None):
            strat_names = [s.name for s in self._runner.strategies]
        return {
            "running": self._running,
            "cycles": self._cycles,
            "started_at": self._started_at,
            "uptime_seconds": (time.time() - self._started_at) if self._started_at and self._running else 0,
            "strategies": strat_names,
            "last_cycle": self._last,
            "preflight": self._preflight,
            "error": self._error,
        }
