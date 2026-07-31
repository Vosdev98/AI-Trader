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


def _close(s: Store, config: str, net: float, exit_ts: float) -> None:
    """Insert a settled trade with a chosen net PnL and exit_ts."""
    tid = s.open_position(config_name=config, address=f"{config}-{exit_ts}-{net}",
                          signal_ts=exit_ts - 1, entry_price=1.0, size_usd=10.0,
                          liquidity_usd=1e9, stop_price=0.5, now=exit_ts - 1)
    res = type("R", (), {
        "entry_mid": 1.0, "entry_fill_price": 1.0, "exit_ts": exit_ts, "exit_reason": "tp",
        "gross_pnl_usd": net, "fees_usd": 0.0, "net_pnl_usd": net, "hold_seconds": 1.0,
        "exits": [type("E", (), {"price": 1.0})()],
    })()
    s.close_position(tid, res)


def test_realized_and_peak_pnl_edge_cases():
    s = make_store()
    # empty ledger -> both zero, so a fresh strategy is never "at goal" by default
    assert s.realized_pnl("x") == 0.0
    assert s.peak_realized_pnl("x") == 0.0
    assert s.at_goal("x", 100.0, 1000.0) is False

    # only losses -> realized goes negative but the peak high-water is floored at 0
    _close(s, "losers", -5.0, 10.0)
    _close(s, "losers", -3.0, 20.0)
    assert s.realized_pnl("losers") == -8.0
    assert s.peak_realized_pnl("losers") == 0.0

    # win then a later loss (distinct exit_ts) -> high-water latches at the peak
    _close(s, "hw", 10.0, 10.0)
    _close(s, "hw", -4.0, 20.0)
    assert s.realized_pnl("hw") == 6.0
    assert s.peak_realized_pnl("hw") == 10.0


def test_peak_ignores_phantom_same_cycle_high():
    """A winner and a loser closing in the SAME mark cycle share exit_ts; the peak must
    reflect the true END-OF-CYCLE book, never a transient winner-before-loser prefix high."""
    s = make_store()
    _close(s, "cfg", 850.0, 10.0)     # prior banked gain, an earlier cycle
    _close(s, "cfg", 60.0, 20.0)      # winner \  identical exit_ts == same mark cycle
    _close(s, "cfg", -40.0, 20.0)     # loser  /  net for the group is +20
    assert s.realized_pnl("cfg") == 870.0
    assert s.peak_realized_pnl("cfg") == 870.0            # NOT the phantom 910
    # ceiling 100 + peak 870 = $970 < $1000 -> not at goal (the phantom would wrongly retire it)
    assert s.at_goal("cfg", 100.0, 1000.0) is False


def test_archive_and_new_run_preserves_trades_and_scopes_live_views():
    """Clearing a run archives it (trades KEPT, tagged to the run) and starts a fresh run;
    live views scope to the new run, but past-run trades remain queryable — never deleted."""
    s = make_store()
    assert s.current_run_id() == 1
    _close(s, "cfgA", 10.0, 100.0)                 # a closed trade in run 1
    assert len(s.closed_trades("cfgA")) == 1 and s.realized_pnl("cfgA") == 10.0

    info = s.archive_and_new_run()
    assert info == {"archived_run_id": 1, "new_run_id": 2, "trades_archived": 1}
    assert s.current_run_id() == 2

    # live views are scoped to the NEW (empty) run
    assert s.closed_trades("cfgA") == []
    assert s.realized_pnl("cfgA") == 0.0
    assert s.closed_trades_all() == []

    # ...but the trade is NOT deleted — it lives in the archived run
    runs = {r["id"]: r for r in s.runs()}
    assert runs[1]["status"] == "archived" and runs[1]["trade_count"] == 1
    assert runs[2]["status"] == "active" and runs[2]["trade_count"] == 0
    bd = s.run_strategy_breakdown(1)
    assert bd[0]["config_name"] == "cfgA" and bd[0]["net_pnl_usd"] == 10.0

    # a new trade lands in the active run and is visible again
    _close(s, "cfgB", 3.0, 200.0)
    assert s.realized_pnl("cfgB") == 3.0
    assert s.run_strategy_breakdown(2)[0]["config_name"] == "cfgB"


class _Cand:
    """Duck-typed candidate for the scan-corpus logger."""
    def __init__(self, address, symbol=None, name=None, price_usd=0.0, liquidity_usd=0.0, **features):
        self.address = address
        self.symbol = symbol
        self.name = name
        self.price_usd = price_usd
        self.liquidity_usd = liquidity_usd
        self.features = features


def test_scan_corpus_logs_observations_and_survives_archive():
    import json as _json
    s = make_store()
    cands = [
        _Cand("AAApump", symbol="A", price_usd=0.01, market_cap_usd=120000, bundler_pct=0.05,
              age_hours=3.2, dex_paid=True, migrated=True, is_honeypot=False, _source="trending:swaps"),
        _Cand("BBBpump", symbol="B", price_usd=0.02, market_cap_usd=60000, bundler_pct=0.30,
              is_honeypot=False, stage="completed", _source="trenches:completed"),
    ]
    assert s.log_observations(cands, now=1000.0) == 2
    st = s.observation_stats()
    assert st["count"] == 2 and st["coins"] == 2 and st["first_ts"] == 1000.0

    r = dict(s.observations_for("AAApump")[0])
    assert r["symbol"] == "A" and r["market_cap_usd"] == 120000 and r["bundler_pct"] == 0.05
    assert r["dex_paid"] == 1 and r["migrated"] == 1 and r["is_honeypot"] == 0
    assert r["source"] == "trending:swaps" and r["run_id"] == 1
    raw = _json.loads(r["raw"])
    assert raw["market_cap_usd"] == 120000 and "_source" not in raw   # internal keys stripped

    # a later scan of the same coin extends its time-series
    s.log_observations([cands[0]], now=1045.0)
    assert len(s.observations_for("AAApump")) == 2

    # the corpus is PERMANENT — archiving a run never deletes scans
    s.archive_and_new_run()
    assert s.observation_stats()["count"] == 3


def test_log_api_call_and_counts():
    s = make_store()
    s.log_api_call(ApiCallRecord("token_overview", {"address": "A"}, 200, 1.0, "network", True, ts=100.0))
    s.log_api_call(ApiCallRecord("token_overview", {"address": "A"}, 200, 0.0, "cache", True, ts=100.0))
    s.log_api_call(ApiCallRecord("kline", {"address": "A"}, 200, 2.0, "network", True, ts=1000.0))
    counts = s.api_call_counts()
    assert counts["network"] == 2
    assert counts["cache"] == 1
    assert s.network_calls_since(500.0) == 1
