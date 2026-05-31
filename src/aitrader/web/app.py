"""FastAPI app: expectancy leaderboard + observability.

Read-only view over the SQLite store. JSON endpoints back a single dark-terminal
HTML page (no build step). The dashboard's headline is the leaderboard with
TRUSTED / FAILING / INSUFFICIENT verdicts so a costly-but-pretty config can never
masquerade as a good one.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from ..config import AppConfig, get_config, get_secrets
from ..db.store import Store

TEMPLATES = Path(__file__).with_name("templates")


def _row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    for k, v in list(d.items()):
        if isinstance(v, float) and math.isinf(v):
            d[k] = None
    return d


def create_app(config: AppConfig | None = None, store: Store | None = None) -> FastAPI:
    cfg = config or get_config()
    app = FastAPI(title="AI-Trader", docs_url="/docs")

    def get_store() -> Store:
        return store or Store.open(cfg.db_path())

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (TEMPLATES / "dashboard.html").read_text()

    @app.get("/api/status")
    def status() -> JSONResponse:
        sec = get_secrets()
        s = get_store()
        return JSONResponse({
            "live": sec.live,
            "capital_ceiling_usd": cfg.capital.ceiling_usd,
            "gate": {"min_sample": cfg.gate.min_sample,
                     "min_expectancy_usd": cfg.gate.min_expectancy_usd},
            "risk": {"max_position_pct": cfg.risk.max_position_pct,
                     "max_concurrent_positions": cfg.risk.max_concurrent_positions,
                     "daily_loss_kill_pct": cfg.risk.daily_loss_kill_pct},
            "api_calls": s.api_call_counts(),
            "secrets": sec.redacted(),
        })

    @app.get("/api/leaderboard")
    def leaderboard() -> JSONResponse:
        s = get_store()
        return JSONResponse([_row_to_dict(r) for r in s.leaderboard()])

    @app.get("/api/trades/{config_name}")
    def trades(config_name: str) -> JSONResponse:
        s = get_store()
        return JSONResponse([_row_to_dict(r) for r in s.closed_trades(config_name)])

    return app
