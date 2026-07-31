"""Control-plane endpoints: the server starts WITHOUT bots; Start/Stop Bots and
Stop-Server behave. Uses a fake runner so nothing touches the network."""

from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient

from aitrader.config import get_config
from aitrader.db.store import Store
from aitrader.web.app import create_app
from aitrader.web.supervisor import BotSupervisor


class FakeRunner:
    """Stands in for CompetitionRunner: loops until told to stop, counting cycles."""
    def __init__(self):
        self.strategies = []
        self.cycles = 0

    async def run(self, *, should_continue, on_summary=None, interval_seconds=None, **_):
        while should_continue():
            self.cycles += 1
            if on_summary:
                on_summary(type("S", (), {
                    "opened": 1, "closed": 0, "marked": 0, "skipped": 0,
                    "open_now": 1, "errors": [],
                })())
            await asyncio.sleep(0.005)


def _client():
    cfg = get_config()
    sup = BotSupervisor(cfg, store_path=":memory:", runner_factory=lambda store: FakeRunner())
    # Pass a clean in-memory store so read views (equity/leaderboard) aren't polluted
    # by whatever is in the real data/aitrader.db on this machine.
    return TestClient(create_app(cfg, store=Store.memory(), supervisor=sup))


def test_server_starts_without_bots():
    c = _client()
    st = c.get("/api/status").json()
    assert st["bots"]["running"] is False          # server up, bots idle
    assert st["goal_usd"] == 1000.0


def test_start_and_stop_bots():
    c = _client()
    assert c.post("/api/bots/start").json()["running"] is True
    time.sleep(0.05)                                # let the loop turn a few cycles
    st = c.get("/api/bots/status").json()
    assert st["running"] is True and st["cycles"] >= 1
    assert st["last_cycle"]["open_now"] == 1
    assert c.post("/api/bots/stop").json()["running"] is False


def test_stop_server_without_hook_is_graceful():
    c = _client()
    # No uvicorn hook in tests -> reports it can't stop rather than crashing.
    body = c.post("/api/server/stop").json()
    assert body["stopping"] is False


def test_equity_curve_starts_clean():
    c = _client()
    eq = c.get("/api/equity").json()
    assert eq["per_book_start"] == 100.0            # each strategy runs its own $100 book
    assert eq["books"] >= 1
    assert eq["start"] == 100.0 * eq["books"]       # combined = N books x $100
    assert eq["goal"] == 1000.0 * eq["books"]
    assert eq["current"] == eq["start"] and eq["trades"] == 0


def test_supervisor_close_all_stops_bots_and_reports_count():
    """close_all() cancels the run loop and returns how many positions were flattened."""
    cfg = get_config()

    class _R:
        def __init__(self):
            self.strategies = []
            self.discovery = None

        async def run(self, **kw):
            cont = kw.get("should_continue", lambda: False)
            while cont():
                await asyncio.sleep(0.005)

        async def close_all(self, reason="manual"):
            return 3

    sup = BotSupervisor(cfg, store_path=":memory:", runner_factory=lambda s: _R())

    async def go():
        await sup.start()
        assert sup.status()["running"] is True
        return await sup.close_all()

    res = asyncio.run(go())
    assert res["closed"] == 3
    assert res["running"] is False        # bots halted after flattening


def test_reset_archives_the_run_and_starts_fresh():
    from aitrader.strategy.config import load_strategies
    cfg = get_config()
    store = Store.memory()
    # Seed under a REAL momentum strategy name — /api/equity now sums only the momentum
    # competition books (non-momentum lanes have their own books, excluded from the hero).
    mom = next(s.name for s in load_strategies() if s.entry.trigger == "momentum")
    store.conn.execute(
        "INSERT INTO trades (config_name, address, mode, status, net_pnl_usd, exit_ts, size_usd) "
        "VALUES (?, 'A', 'paper', 'closed', -5.0, 1, 10)", (mom,))
    store.conn.commit()
    sup = BotSupervisor(cfg, store_path=":memory:", runner_factory=lambda s: FakeRunner())
    c = TestClient(create_app(cfg, store=store, supervisor=sup))

    assert c.get("/api/equity").json()["trades"] == 1     # seeded trade in the active run
    body = c.post("/api/reset").json()
    assert body["reset"] is True and body["archived"] is True and body["trades_archived"] == 1
    # Fresh run: live views are clean, but the trade is NOT deleted — it lives in the archive.
    eq = c.get("/api/equity").json()
    assert eq["trades"] == 0 and eq["current"] == eq["start"]
    assert c.get("/api/leaderboard").json() == []
    runs = c.get("/api/runs").json()
    assert len(runs["runs"]) == 2                          # archived run #1 + active run #2
    archived = next(r for r in runs["runs"] if not r["active"])
    assert archived["trade_count"] == 1                    # the seeded trade is preserved, not deleted
