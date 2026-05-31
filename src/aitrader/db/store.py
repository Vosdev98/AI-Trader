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
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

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
               (config_name, address, mode, status, signal_ts, entry_ts, entry_price,
                fill_price, size_usd, exit_ts, exit_price, exit_reason,
                gross_pnl_usd, fees_usd, net_pnl_usd, hold_seconds)
               VALUES (?, ?, ?, 'closed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (t.config_name, t.address, mode, t.signal_ts, t.fill_ts, t.entry_mid,
             t.entry_fill_price, t.size_usd, t.exit_ts,
             t.exits[-1].price if getattr(t, "exits", None) else None,
             t.exit_reason, t.gross_pnl_usd, t.fees_usd, t.net_pnl_usd, t.hold_seconds),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def closed_trades(self, config_name: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM trades WHERE config_name = ? AND status = 'closed' ORDER BY exit_ts",
            (config_name,),
        ).fetchall()

    def all_config_names(self) -> list[str]:
        rows = self.conn.execute("SELECT DISTINCT config_name FROM trades").fetchall()
        return [r["config_name"] for r in rows]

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
