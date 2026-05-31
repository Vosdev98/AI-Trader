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


def test_index_serves_html():
    client, _ = _client_with_data()
    r = client.get("/")
    assert r.status_code == 200
    assert "AI-TRADER" in r.text
