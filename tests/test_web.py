"""Dashboard API smoke tests via FastAPI TestClient."""

from __future__ import annotations

from fastapi.testclient import TestClient

from aitrader.config import AppConfig
from aitrader.db.store import Store
from aitrader.expectancy.service import refresh_config
from aitrader.web.app import create_app


def _client_with_data():
    store = Store.memory()
    store.upsert_token("A", now=1.0)
    for net in (0.5, -0.2, 0.7):
        store.conn.execute(
            """INSERT INTO trades (config_name, address, mode, status, exit_ts,
                 size_usd, fill_price, exit_price, fees_usd, net_pnl_usd, gross_pnl_usd, hold_seconds)
               VALUES ('cfgA','A','paper','closed', 100, 5, 1.0, 1.5, 0.1, ?, ?, 60)""",
            (net, net + 0.1),
        )
    store.conn.commit()
    refresh_config(store, "cfgA", AppConfig().gate)
    app = create_app(AppConfig(), store=store)
    return TestClient(app), store


def test_status_endpoint_reports_gate_and_redacted_secrets():
    client, _ = _client_with_data()
    r = client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["live"] is False
    assert body["gate"]["min_sample"] == 50
    # secrets are presence-only, never values
    assert set(body["secrets"].values()) <= {"set", "unset", "true", "false"}


def test_leaderboard_endpoint_lists_config():
    client, _ = _client_with_data()
    r = client.get("/api/leaderboard")
    assert r.status_code == 200
    rows = r.json()
    assert rows and rows[0]["config_name"] == "cfgA"
    assert rows[0]["status"] in {"TRUSTED", "FAILING", "INSUFFICIENT"}


def test_trades_endpoint():
    client, _ = _client_with_data()
    r = client.get("/api/trades/cfgA")
    assert r.status_code == 200
    assert len(r.json()) == 3


def test_strategy_payload_exposes_at_goal_and_latches():
    """The per-strategy payload emits at_goal (latched on the realized high-water, the
    SAME store.at_goal the runner uses) plus goal_usd / book_peak_equity, so the dashboard
    can never disagree with the runner about which strategies are retired."""
    from aitrader.strategy.config import load_strategies

    cfg = AppConfig()
    cfg.capital.ceiling_usd = 50.0
    cfg.capital.target_usd = 70.0            # need +$20 realized to retire
    store = Store.memory()
    name = next(s.name for s in load_strategies() if s.entry.trigger == "momentum")

    def _close(net: float, exit_ts: float) -> None:
        store.conn.execute(
            """INSERT INTO trades (config_name, address, mode, status, exit_ts,
                 size_usd, fill_price, exit_price, fees_usd, net_pnl_usd, gross_pnl_usd, hold_seconds)
               VALUES (?, ?, 'paper','closed', ?, 10, 1.0, 1.5, 0.0, ?, ?, 60)""",
            (name, f"{name}-{exit_ts}", exit_ts, net, net),
        )
        store.conn.commit()

    client = TestClient(create_app(cfg, store=store))

    # Bank a +$25 winner -> book peak $75 >= $70 target -> at goal.
    _close(25.0, 100.0)
    row = client.get(f"/api/strategy/{name}").json()
    assert row["at_goal"] is True
    assert row["goal_usd"] == 70.0
    assert row["book_peak_equity"] == 75.0

    # A later -$40 loser drops the CURRENT book below target, but the latch must hold.
    _close(-40.0, 200.0)
    row2 = client.get(f"/api/strategy/{name}").json()
    assert row2["at_goal"] is True                    # peak high-water latch, no flapping
    assert row2["book_peak_equity"] == 75.0           # unchanged
    assert row2["book_equity"] < 70.0                 # current book dipped below target


def test_tape_endpoint_lists_open_and_closed_with_coin_identity():
    """The global tape returns open + recent closed trades across ALL strategies, each with
    coin symbol/name joined from the tokens table."""
    store = Store.memory()
    store.upsert_token("AAApump", symbol="AAA", name="Alpha", now=1.0)
    store.upsert_token("BBBpump", symbol="BBB", name="Beta", now=1.0)
    # one open position (strat X) and one closed trade (strat Y)
    store.conn.execute(
        "INSERT INTO trades (config_name, address, mode, status, entry_price, size_usd, entry_ts) "
        "VALUES ('stratX','AAApump','paper','open', 1.0, 20, 100)")
    store.conn.execute(
        "INSERT INTO trades (config_name, address, mode, status, fill_price, exit_price, "
        "  exit_reason, net_pnl_usd, size_usd, entry_ts, exit_ts, hold_seconds) "
        "VALUES ('stratY','BBBpump','paper','closed', 1.0, 1.5, 'tp', 9.4, 20, 90, 200, 110)")
    store.conn.commit()

    client = TestClient(create_app(AppConfig(), store=store))
    d = client.get("/api/tape").json()

    assert d["open_count"] == 1
    op = d["open"][0]
    assert op["strategy"] == "stratX" and op["symbol"] == "AAA" and op["name"] == "Alpha"
    assert op["entry"] == 1.0
    assert op["mark"] is None            # no bots running in this test -> no live mark

    cl = d["closed"][0]
    assert cl["strategy"] == "stratY" and cl["symbol"] == "BBB"
    assert cl["reason"] == "tp" and cl["net_pnl_usd"] == 9.4
    assert cl["exit"] == 1.5


def test_strategy_payload_flags_busted_when_out_of_money():
    """The per-strategy payload exposes `busted` when the book falls to/below the floor."""
    from aitrader.strategy.config import load_strategies

    cfg = AppConfig()
    cfg.capital.ceiling_usd = 50.0
    cfg.capital.bust_floor_usd = 20.0
    store = Store.memory()
    name = next(s.name for s in load_strategies() if s.entry.trigger == "momentum")
    store.conn.execute(
        "INSERT INTO trades (config_name, address, mode, status, net_pnl_usd, exit_ts, size_usd) "
        "VALUES (?, 'A', 'paper', 'closed', -40.0, 100, 10)", (name,))   # book $10 <= $20 floor
    store.conn.commit()

    client = TestClient(create_app(cfg, store=store))
    row = client.get(f"/api/strategy/{name}").json()
    assert row["busted"] is True
    assert row["at_goal"] is False


def test_index_serves_html():
    client, _ = _client_with_data()
    r = client.get("/")
    assert r.status_code == 200
    assert "AI-Trader" in r.text
    assert "Strategy Competition" in r.text   # the per-strategy grid section


def test_docs_page_serves():
    client, _ = _client_with_data()
    r = client.get("/docs")
    assert r.status_code == 200
    assert "Project docs" in r.text or "project docs" in r.text
    assert "Troubleshooting log" in r.text     # the living troubleshooting section
