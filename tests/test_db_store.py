"""Tests for the SQLite store: schema, upserts, snapshots, signals, klines, audit."""

from __future__ import annotations

from aitrader.db.store import Store
from aitrader.gmgn import models as m
from aitrader.gmgn.client import ApiCallRecord


def make_store() -> Store:
    return Store.memory()


def test_upsert_token_is_idempotent_and_merges():
    s = make_store()
    s.upsert_token("A", symbol="FOO", now=100.0)
    s.upsert_token("A", name="Foo Token", dev_address="DEV", now=200.0)
    row = s.get_token("A")
    assert row["symbol"] == "FOO"          # preserved
    assert row["name"] == "Foo Token"      # added
    assert row["dev_address"] == "DEV"
    assert row["first_seen_ts"] == 100.0   # unchanged
    assert row["last_seen_ts"] == 200.0    # advanced


def test_insert_and_read_snapshot():
    s = make_store()
    s.upsert_token("A", now=1.0)
    s.insert_snapshot(
        {"address": "A", "price_usd": 0.01, "liquidity_usd": 20000.0,
         "lp_burned": True, "is_honeypot": False, "top_10_holder_pct": 0.2},
        now=10.0,
    )
    snap = s.latest_snapshot("A")
    assert snap["price_usd"] == 0.01
    assert snap["lp_burned"] == 1          # bool stored as int
    assert snap["is_honeypot"] == 0
    assert snap["ts"] == 10.0


def test_insert_signals_and_query():
    s = make_store()
    sigs = [
        m.Signal(signal_type="smart_money_buy", token_address="A", wallet_address="W1", timestamp=100),
        m.Signal(signal_type="smart_money_buy", token_address="A", wallet_address="W2", timestamp=160),
        m.Signal(signal_type="smart_money_exit", token_address="A", wallet_address="W1", timestamp=500),
    ]
    assert s.insert_signals(sigs, now=1.0) == 3
    buys = s.signals_for_token("A", "smart_money_buy")
    assert len(buys) == 2
    assert s.signals_for_token("A")[0]["signal_ts"] == 100


def test_upsert_klines_dedupes_on_conflict():
    s = make_store()
    k1 = m.Kline(address="A", candles=[m.Candle(time=1, open=1, high=2, low=1, close=1.5)])
    k2 = m.Kline(address="A", candles=[m.Candle(time=1, open=1, high=3, low=1, close=2.0)])
    s.upsert_klines(k1)
    s.upsert_klines(k2)
    rows = s.klines_after("A", 0)
    assert len(rows) == 1
    assert rows[0]["close"] == 2.0         # updated in place


def test_log_api_call_and_counts():
    s = make_store()
    s.log_api_call(ApiCallRecord("token_overview", {"address": "A"}, 200, 1.0, "network", True, ts=100.0))
    s.log_api_call(ApiCallRecord("token_overview", {"address": "A"}, 200, 0.0, "cache", True, ts=100.0))
    s.log_api_call(ApiCallRecord("kline", {"address": "A"}, 200, 2.0, "network", True, ts=1000.0))
    counts = s.api_call_counts()
    assert counts["network"] == 2
    assert counts["cache"] == 1
    assert s.network_calls_since(500.0) == 1
