"""Typed SQLite data-access layer.

A thin, synchronous wrapper around ``sqlite3`` (WAL mode). One :class:`Store`
instance owns a connection; methods are small and explicit. Time is ``time.time``
epoch seconds throughout. Use ``Store.memory()`` for tests.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..gmgn import models as m
from ..gmgn.client import ApiCallRecord

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def _b(v: bool | None) -> int | None:
    return None if v is None else int(bool(v))


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self._apply_schema()

    @classmethod
    def open(cls, db_path: Path | str) -> "Store":
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False)
        return cls(conn)

    @classmethod
    def memory(cls) -> "Store":
        return cls(sqlite3.connect(":memory:", check_same_thread=False))

    def _apply_schema(self) -> None:
        self.conn.executescript(SCHEMA_PATH.read_text())
        # Idempotent migration: add columns introduced after a DB was first created
        # (CREATE TABLE IF NOT EXISTS won't add a column to an existing table).
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(trades)").fetchall()}
        if "liquidity_usd" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN liquidity_usd REAL")
        if "run_id" not in cols:
            # Existing trades belong to the first run (id 1) — the DEFAULT backfills them.
            self.conn.execute("ALTER TABLE trades ADD COLUMN run_id INTEGER NOT NULL DEFAULT 1")
        # Index created here (not in schema.sql) — run_id may not exist when the script first runs.
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_run ON trades(run_id, status)")
        self.conn.commit()
        # Every trade belongs to a RUN. Adopt the active run (creating run 1 if none exists);
        # a fresh DB's default run_id (1) then matches it.
        self._run_id = self._ensure_active_run()

    def close(self) -> None:
        self.conn.close()

    # --- runs (a competition session; ARCHIVED, never deleted) ---------------
    def _ensure_active_run(self) -> int:
        row = self.conn.execute(
            "SELECT id FROM runs WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            return int(row["id"])
        cur = self.conn.execute(
            "INSERT INTO runs (label, started_at, status) VALUES (?, ?, 'active')",
            (None, time.time()))
        self.conn.commit()
        return int(cur.lastrowid)

    def current_run_id(self) -> int:
        return self._run_id

    def archive_and_new_run(self, label: str | None = None, now: float | None = None) -> dict[str, Any]:
        """Archive the current run and start a fresh one at $100. The current run's trades are
        KEPT (tagged with its run_id) — NOTHING is deleted. Only derived/operational caches
        (expectancy, cursors, api-call audit — all recomputable) are cleared so the new run
        starts clean. This is what the dashboard's 'New Run' button calls instead of a wipe."""
        ts = time.time() if now is None else now
        old = self._run_id
        archived = int(self.conn.execute(
            "SELECT COUNT(*) AS n FROM trades WHERE run_id=?", (old,)).fetchone()["n"])
        self.conn.execute("UPDATE runs SET status='archived', ended_at=? WHERE id=?", (ts, old))
        cur = self.conn.execute(
            "INSERT INTO runs (label, started_at, status) VALUES (?, ?, 'active')", (label, ts))
        self._run_id = int(cur.lastrowid)
        # Derived/operational only — the run's trades (its results) are preserved.
        self.conn.execute("DELETE FROM expectancy")
        self.conn.execute("DELETE FROM api_calls")
        self.conn.execute("DELETE FROM meta WHERE key LIKE 'cursor%'")
        self.conn.commit()
        return {"archived_run_id": old, "new_run_id": self._run_id, "trades_archived": archived}

    def runs(self) -> list[sqlite3.Row]:
        """All runs, newest first, with rich per-run tracking stats (trade counts, win rate,
        net/avg/best/worst PnL, $ volume, strategies active)."""
        return self.conn.execute(
            """SELECT r.id, r.label, r.started_at, r.ended_at, r.status,
                      COUNT(t.id) AS trade_count,
                      SUM(CASE WHEN t.status='closed' THEN 1 ELSE 0 END) AS closed_count,
                      SUM(CASE WHEN t.status='open' THEN 1 ELSE 0 END) AS open_count,
                      SUM(CASE WHEN t.status='closed' AND t.net_pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
                      SUM(CASE WHEN t.status='closed' AND t.net_pnl_usd <= 0 THEN 1 ELSE 0 END) AS losses,
                      COALESCE(SUM(CASE WHEN t.status='closed' THEN t.net_pnl_usd END), 0.0) AS net_pnl_usd,
                      COALESCE(AVG(CASE WHEN t.status='closed' THEN t.net_pnl_usd END), 0.0) AS avg_pnl_usd,
                      COALESCE(MAX(CASE WHEN t.status='closed' THEN t.net_pnl_usd END), 0.0) AS best_trade_usd,
                      COALESCE(MIN(CASE WHEN t.status='closed' THEN t.net_pnl_usd END), 0.0) AS worst_trade_usd,
                      COALESCE(SUM(CASE WHEN t.status='closed' THEN t.fees_usd END), 0.0) AS fees_usd,
                      COALESCE(SUM(t.size_usd), 0.0) AS volume_usd,
                      COUNT(DISTINCT t.config_name) AS strategies
               FROM runs r LEFT JOIN trades t ON t.run_id = r.id
               GROUP BY r.id ORDER BY r.id DESC"""
        ).fetchall()

    def run_strategy_breakdown(self, run_id: int) -> list[sqlite3.Row]:
        """Per-strategy closed-trade summary for a run — a mini leaderboard for history."""
        return self.conn.execute(
            """SELECT config_name, COUNT(*) AS trades,
                      SUM(CASE WHEN net_pnl_usd>0 THEN 1 ELSE 0 END) AS wins,
                      COALESCE(SUM(net_pnl_usd), 0.0) AS net_pnl_usd
               FROM trades WHERE run_id=? AND status='closed'
               GROUP BY config_name ORDER BY net_pnl_usd DESC""",
            (int(run_id),),
        ).fetchall()

    # --- tokens ---------------------------------------------------------------

    def upsert_token(self, address: str, *, chain: str = "sol", symbol: str | None = None,
                     name: str | None = None, dev_address: str | None = None,
                     now: float | None = None) -> None:
        ts = time.time() if now is None else now
        self.conn.execute(
            """
            INSERT INTO tokens (address, chain, symbol, name, dev_address, first_seen_ts, last_seen_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(address) DO UPDATE SET
                symbol      = COALESCE(excluded.symbol, tokens.symbol),
                name        = COALESCE(excluded.name, tokens.name),
                dev_address = COALESCE(excluded.dev_address, tokens.dev_address),
                last_seen_ts = excluded.last_seen_ts
            """,
            (address, chain, symbol, name, dev_address, ts, ts),
        )
        self.conn.commit()

    def get_token(self, address: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM tokens WHERE address = ?", (address,)).fetchone()

    # --- snapshots ------------------------------------------------------------

    def insert_snapshot(self, snap: dict[str, Any], now: float | None = None) -> int:
        ts = snap.get("ts") or (time.time() if now is None else now)
        cols = (
            "address", "ts", "price_usd", "liquidity_usd", "market_cap_usd", "holder_count",
            "top_10_holder_pct", "dev_holding_pct", "is_honeypot", "mint_renounced",
            "freeze_renounced", "lp_burned", "buy_tax", "sell_tax", "dev_prior_rugs",
            "smart_money_holders", "kol_holders", "stage",
        )
        row = {**snap, "ts": ts}
        for boolcol in ("is_honeypot", "mint_renounced", "freeze_renounced", "lp_burned"):
            if boolcol in row:
                row[boolcol] = _b(row[boolcol])
        values = [row.get(c) for c in cols]
        cur = self.conn.execute(
            f"INSERT INTO snapshots ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", values
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def latest_snapshot(self, address: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM snapshots WHERE address = ? ORDER BY ts DESC LIMIT 1", (address,)
        ).fetchone()

    # --- signals --------------------------------------------------------------

    def insert_signals(self, signals: list[m.Signal], now: float | None = None) -> int:
        ts = time.time() if now is None else now
        rows = [
            (s.signal_type, s.token_address, s.wallet_address, s.timestamp, s.price_usd, ts)
            for s in signals
        ]
        self.conn.executemany(
            """INSERT INTO signals (signal_type, token_address, wallet_address, signal_ts, price_usd, ingested_ts)
               VALUES (?, ?, ?, ?, ?, ?)""",
            rows,
        )
        self.conn.commit()
        return len(rows)

    def signals_for_token(self, token_address: str, signal_type: str | None = None) -> list[sqlite3.Row]:
        if signal_type:
            return self.conn.execute(
                "SELECT * FROM signals WHERE token_address = ? AND signal_type = ? ORDER BY signal_ts",
                (token_address, signal_type),
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM signals WHERE token_address = ? ORDER BY signal_ts", (token_address,)
        ).fetchall()

    # --- klines ---------------------------------------------------------------

    def upsert_klines(self, kline: m.Kline) -> int:
        rows = [
            (kline.address, c.time, c.open, c.high, c.low, c.close, c.volume)
            for c in kline.candles
        ]
        self.conn.executemany(
            """INSERT INTO klines (address, time, open, high, low, close, volume)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(address, time) DO UPDATE SET
                 open=excluded.open, high=excluded.high, low=excluded.low,
                 close=excluded.close, volume=excluded.volume""",
            rows,
        )
        self.conn.commit()
        return len(rows)

    def klines_after(self, address: str, after_time: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM klines WHERE address = ? AND time >= ? ORDER BY time", (address, after_time)
        ).fetchall()

    # --- trades ---------------------------------------------------------------

    def insert_trade(self, t: Any, mode: str = "paper") -> int:
        """Persist a closed paper/live trade from a TradeResult-like object."""
        cur = self.conn.execute(
            """INSERT INTO trades
               (run_id, config_name, address, mode, status, signal_ts, entry_ts, entry_price,
                fill_price, size_usd, exit_ts, exit_price, exit_reason,
                gross_pnl_usd, fees_usd, net_pnl_usd, hold_seconds)
               VALUES (?, ?, ?, ?, 'closed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (self._run_id, t.config_name, t.address, mode, t.signal_ts, t.fill_ts, t.entry_mid,
             t.entry_fill_price, t.size_usd, t.exit_ts,
             t.exits[-1].price if getattr(t, "exits", None) else None,
             t.exit_reason, t.gross_pnl_usd, t.fees_usd, t.net_pnl_usd, t.hold_seconds),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def closed_trades(self, config_name: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM trades WHERE config_name = ? AND status = 'closed' AND run_id = ? "
            "ORDER BY exit_ts",
            (config_name, self._run_id),
        ).fetchall()

    def realized_pnl(self, config_name: str) -> float:
        """Net realized PnL from this config's CLOSED trades (its current book gain)."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(net_pnl_usd), 0.0) AS s FROM trades "
            "WHERE config_name=? AND status='closed' AND run_id=?",
            (config_name, self._run_id),
        ).fetchone()
        return float(row["s"] or 0.0)

    def committed_capital(self, config_name: str) -> float:
        """Cash currently tied up in this config's OPEN positions (sum of entry notionals).
        Free cash = ceiling + realized_pnl - committed_capital — what a new trade can spend."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0.0) AS s FROM trades "
            "WHERE config_name=? AND status='open' AND run_id=?",
            (config_name, self._run_id),
        ).fetchone()
        return float(row["s"] or 0.0)

    def peak_realized_pnl(self, config_name: str) -> float:
        """Highest cumulative realized PnL this config has EVER reached (oldest->newest).

        This is the high-water mark of its realized book gain. The goal-latch is built
        on the PEAK (not the current total) so a strategy that banks its target and then
        closes a later straggler at a loss stays retired instead of flapping back on.
        Returns >= 0 (0 when it has never been net-positive).

        The high-water advances once per ``exit_ts`` GROUP, not per row: every position
        closed in the same mark cycle carries an identical ``exit_ts`` (the cycle clock),
        and their intra-group order is arbitrary. Summing a same-cycle winner before a
        same-cycle loser would otherwise register a transient prefix peak the book never
        actually held at any observable cycle boundary — a phantom high that could retire
        a strategy that never truly reached its goal. Comparing only at group boundaries
        makes the peak the real end-of-cycle book value."""
        cum = 0.0
        peak = 0.0
        last_ts: Any = None
        for r in self.conn.execute(
            "SELECT exit_ts, net_pnl_usd FROM trades WHERE config_name=? AND status='closed' "
            "AND run_id=? ORDER BY exit_ts",
            (config_name, self._run_id),
        ):
            ts = r["exit_ts"]
            if last_ts is not None and ts != last_ts and cum > peak:
                peak = cum          # previous exit_ts group fully summed -> a real boundary
            cum += float(r["net_pnl_usd"] or 0.0)
            last_ts = ts
        return cum if cum > peak else peak   # final group boundary

    def at_goal(self, config_name: str, ceiling_usd: float, target_usd: float) -> bool:
        """Single source of truth for the goal-latch: has this config's book EVER reached
        target. Built on the realized high-water so it never flaps back off. Used by both
        the momentum CompetitionRunner and the live convergence runner (and the web)."""
        return (ceiling_usd + self.peak_realized_pnl(config_name)) >= target_usd

    def is_busted(self, config_name: str, ceiling_usd: float, floor_usd: float) -> bool:
        """Out of money: this config's CURRENT realized book (ceiling + net realized PnL)
        is at/below the floor. Unlike the goal latch this uses the CURRENT total, not the
        high-water — so a broke strategy that closes an open position back above the floor
        can resume (its recovering position was opened when it still had money). Only
        realized closes move it, so it never flaps on intra-position marks."""
        return (ceiling_usd + self.realized_pnl(config_name)) <= floor_usd

    def all_config_names(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT config_name FROM trades WHERE run_id=?", (self._run_id,)).fetchall()
        return [r["config_name"] for r in rows]

    def closed_trades_all(self) -> list[sqlite3.Row]:
        """All closed trades in the active run, oldest-first — for the equity curve."""
        return self.conn.execute(
            "SELECT config_name, exit_ts, net_pnl_usd FROM trades "
            "WHERE status='closed' AND run_id=? ORDER BY exit_ts",
            (self._run_id,),
        ).fetchall()

    def open_positions_all(self) -> list[sqlite3.Row]:
        """Every OPEN position in the active run, joined with token identity (symbol/name),
        newest first — the live trade tape's open side."""
        return self.conn.execute(
            """SELECT t.id, t.config_name, t.address, t.entry_price, t.size_usd, t.stop_price,
                      t.entry_ts, t.liquidity_usd, k.symbol, k.name
               FROM trades t LEFT JOIN tokens k ON k.address = t.address
               WHERE t.status='open' AND t.run_id=? ORDER BY t.entry_ts DESC""",
            (self._run_id,),
        ).fetchall()

    def recent_closed_all(self, limit: int = 150) -> list[sqlite3.Row]:
        """Recent CLOSED trades in the active run, joined with token identity, newest
        first — the live trade tape's settled side."""
        return self.conn.execute(
            """SELECT t.id, t.config_name, t.address, t.entry_price, t.fill_price, t.exit_price,
                      t.size_usd, t.exit_reason, t.net_pnl_usd, t.gross_pnl_usd, t.fees_usd,
                      t.entry_ts, t.exit_ts, t.hold_seconds, k.symbol, k.name
               FROM trades t LEFT JOIN tokens k ON k.address = t.address
               WHERE t.status='closed' AND t.run_id=? ORDER BY t.exit_ts DESC LIMIT ?""",
            (self._run_id, int(limit)),
        ).fetchall()

    # --- scan corpus (every discovery observation; permanent, never cleared) --
    _SCAN_COLS = ("ts", "run_id", "address", "symbol", "name", "source", "stage", "price_usd",
                  "market_cap_usd", "liquidity_usd", "top_10_holder_pct", "bundler_pct",
                  "sniper_pct", "bot_degen_pct", "dev_hold_pct", "dex_paid", "migrated",
                  "age_hours", "kol_count", "smart_wallets", "price_change_5m", "buy_share",
                  "swaps", "progress", "is_honeypot", "raw")

    def log_observations(self, candidates: list[Any], now: float | None = None,
                         run_id: int | None = None) -> int:
        """Persist one row per candidate for this discovery cycle — the raw material for
        mining feature -> outcome edges later. Candidates are duck-typed (address, symbol,
        name, price_usd, liquidity_usd, features dict). Best-effort + bulk; returns row count."""
        ts = time.time() if now is None else now
        rid = self._run_id if run_id is None else run_id
        rows = []
        for c in candidates:
            f = getattr(c, "features", None) or {}
            addr = getattr(c, "address", None)
            if not addr:
                continue
            rows.append((
                ts, rid, addr, getattr(c, "symbol", None), getattr(c, "name", None),
                f.get("_source"), f.get("stage"),
                getattr(c, "price_usd", None) or f.get("price_usd"),
                f.get("market_cap_usd"), f.get("liquidity_usd") or getattr(c, "liquidity_usd", None),
                f.get("top_10_holder_pct"), f.get("bundler_pct"), f.get("sniper_pct"),
                f.get("bot_degen_pct"), f.get("dev_hold_pct"), _b(f.get("dex_paid")),
                _b(f.get("migrated")), f.get("age_hours"), f.get("kol_count"),
                f.get("smart_wallets"), f.get("price_change_5m"), f.get("buy_share"),
                f.get("swaps"), f.get("progress"), _b(f.get("is_honeypot")),
                json.dumps({k: v for k, v in f.items() if not k.startswith("_")},
                           default=str, sort_keys=True),
            ))
        if not rows:
            return 0
        placeholders = ",".join("?" * len(self._SCAN_COLS))
        self.conn.executemany(
            f"INSERT INTO scans ({','.join(self._SCAN_COLS)}) VALUES ({placeholders})", rows)
        self.conn.commit()
        return len(rows)

    def observation_stats(self) -> dict[str, Any]:
        """Size of the scan corpus — count, distinct coins, and time span."""
        r = self.conn.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT address) AS coins, "
            "MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM scans").fetchone()
        return {"count": int(r["n"] or 0), "coins": int(r["coins"] or 0),
                "first_ts": r["first_ts"], "last_ts": r["last_ts"]}

    def observations_for(self, address: str, limit: int = 500) -> list[sqlite3.Row]:
        """Time-series of scans for one coin, oldest-first — the raw trajectory of its stats."""
        return self.conn.execute(
            "SELECT * FROM scans WHERE address=? ORDER BY ts LIMIT ?", (address, int(limit))
        ).fetchall()

    def reset(self) -> dict[str, Any]:
        """Clear the current run for a fresh $100 start. This now ARCHIVES the run (its
        trades are kept, tagged with its run_id) rather than deleting anything — see
        ``archive_and_new_run``. Kept as the name the dashboard's reset button calls."""
        return self.archive_and_new_run()

    # --- open positions (live paper) -----------------------------------------

    def open_position(self, *, config_name: str, address: str, signal_ts: float,
                      entry_price: float | None, size_usd: float, liquidity_usd: float,
                      stop_price: float | None, mode: str = "paper", now: float | None = None) -> int:
        ts = time.time() if now is None else now
        cur = self.conn.execute(
            """INSERT INTO trades
               (run_id, config_name, address, mode, status, signal_ts, entry_ts, entry_price,
                size_usd, stop_price, liquidity_usd)
               VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)""",
            (self._run_id, config_name, address, mode, signal_ts, ts, entry_price, size_usd,
             stop_price, liquidity_usd),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def has_open_position(self, config_name: str, address: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM trades WHERE config_name=? AND address=? AND status='open' "
            "AND run_id=? LIMIT 1",
            (config_name, address, self._run_id),
        ).fetchone()
        return row is not None

    def has_recent_trade(self, config_name: str, address: str, since_ts: float) -> bool:
        """Any trade for this (strategy, token) that opened or closed at/after ``since_ts``.

        Used as a re-entry cooldown so the competition never immediately re-buys a
        coin it just exited (revenge-buying a dump / churning fees on one token)."""
        row = self.conn.execute(
            """SELECT 1 FROM trades WHERE config_name=? AND address=? AND run_id=?
               AND (entry_ts >= ? OR (exit_ts IS NOT NULL AND exit_ts >= ?)) LIMIT 1""",
            (config_name, address, self._run_id, since_ts, since_ts),
        ).fetchone()
        return row is not None

    def has_position_for_signal(self, config_name: str, address: str, signal_ts: float) -> bool:
        """Any trade (open/closed/abandoned) for this exact convergence event.

        Keyed on the signal timestamp so a replayed batch (e.g. after a mid-cycle
        error left the cursor un-advanced) never double-opens an event we already
        handled — even one that has since closed or been abandoned.
        """
        row = self.conn.execute(
            "SELECT 1 FROM trades WHERE config_name=? AND address=? AND signal_ts=? "
            "AND run_id=? LIMIT 1",
            (config_name, address, signal_ts, self._run_id),
        ).fetchone()
        return row is not None

    def open_positions(self, config_name: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM trades WHERE config_name=? AND status='open' AND run_id=? "
            "ORDER BY entry_ts",
            (config_name, self._run_id),
        ).fetchall()

    def count_open_positions(self, config_name: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM trades WHERE config_name=? AND status='open' AND run_id=?",
            (config_name, self._run_id),
        ).fetchone()
        return int(row["n"])

    def close_position(self, trade_id: int, result: Any) -> None:
        """Settle an open position from a TradeResult-like object.

        ``entry_price`` is rewritten to the simulated ``entry_mid`` so a live row means
        the same as a batch row (``insert_trade`` stores ``entry_mid`` there): both have
        ``fill_price == entry_price`` adjusted only by slippage. The open-time price
        snapshot was only ever a placeholder for the still-unsettled position.
        """
        exit_price = result.exits[-1].price if getattr(result, "exits", None) else None
        self.conn.execute(
            """UPDATE trades SET status='closed', entry_price=?, fill_price=?, exit_ts=?,
               exit_price=?, exit_reason=?, gross_pnl_usd=?, fees_usd=?, net_pnl_usd=?,
               hold_seconds=? WHERE id=?""",
            (result.entry_mid, result.entry_fill_price, result.exit_ts, exit_price,
             result.exit_reason, result.gross_pnl_usd, result.fees_usd, result.net_pnl_usd,
             result.hold_seconds, trade_id),
        )
        self.conn.commit()

    def abandon_position(self, trade_id: int) -> None:
        """Retire a position that never got forward price data.

        Status is ``'abandoned'`` — deliberately NOT ``'closed'`` — so it frees its
        concurrency slot but is excluded from ``closed_trades`` and therefore never
        pollutes the expectancy/trust-gate population as a phantom $0 break-even trade.
        """
        self.conn.execute(
            """UPDATE trades SET status='abandoned', exit_reason='no_data',
               gross_pnl_usd=0, fees_usd=0, net_pnl_usd=0, hold_seconds=0 WHERE id=?""",
            (trade_id,),
        )
        self.conn.commit()

    # --- meta kv (cursors etc.) ----------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    # --- expectancy -----------------------------------------------------------

    def upsert_expectancy(self, config_name: str, metrics: Any, status: str,
                          now: float | None = None) -> None:
        ts = time.time() if now is None else now
        pf = metrics.profit_factor
        pf = None if pf == float("inf") else pf
        self.conn.execute(
            """INSERT INTO expectancy
               (config_name, trade_count, win_rate, avg_win_usd, avg_loss_usd,
                expectancy_usd, profit_factor, max_drawdown_usd, median_hold_seconds,
                status, updated_ts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(config_name) DO UPDATE SET
                 trade_count=excluded.trade_count, win_rate=excluded.win_rate,
                 avg_win_usd=excluded.avg_win_usd, avg_loss_usd=excluded.avg_loss_usd,
                 expectancy_usd=excluded.expectancy_usd, profit_factor=excluded.profit_factor,
                 max_drawdown_usd=excluded.max_drawdown_usd,
                 median_hold_seconds=excluded.median_hold_seconds,
                 status=excluded.status, updated_ts=excluded.updated_ts""",
            (config_name, metrics.trade_count, metrics.win_rate, metrics.avg_win_usd,
             metrics.avg_loss_usd, metrics.expectancy_usd, pf, metrics.max_drawdown_usd,
             metrics.median_hold_seconds, status, ts),
        )
        self.conn.commit()

    def expectancy_status(self, config_name: str) -> str | None:
        row = self.conn.execute(
            "SELECT status FROM expectancy WHERE config_name = ?", (config_name,)
        ).fetchone()
        return row["status"] if row else None

    def leaderboard(self) -> list[sqlite3.Row]:
        """Configs ranked by expectancy (TRUSTED first, then by expectancy desc)."""
        return self.conn.execute(
            """SELECT * FROM expectancy
               ORDER BY CASE status WHEN 'TRUSTED' THEN 0 WHEN 'FAILING' THEN 1 ELSE 2 END,
                        expectancy_usd DESC"""
        ).fetchall()

    # --- api call audit -------------------------------------------------------

    def log_api_call(self, rec: ApiCallRecord) -> None:
        self.conn.execute(
            """INSERT INTO api_calls (ts, endpoint, params_json, status, latency_ms, source, ok, attempts, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (rec.ts, rec.endpoint, json.dumps(rec.params, sort_keys=True), rec.status,
             rec.latency_ms, rec.source, int(rec.ok), rec.attempts, rec.error),
        )
        self.conn.commit()

    def api_call_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT source, COUNT(*) AS n FROM api_calls GROUP BY source"
        ).fetchall()
        return {r["source"]: r["n"] for r in rows}

    def network_calls_since(self, since_ts: float) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM api_calls WHERE source='network' AND ts >= ?", (since_ts,)
        ).fetchone()
        return int(row["n"])
