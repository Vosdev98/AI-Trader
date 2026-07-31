"""FastAPI app: paper-competition control plane + expectancy leaderboard.

The server starts standalone (NO bots running). The dashboard drives the bots via
Start/Stop endpoints; a Stop-Server endpoint requests a graceful uvicorn shutdown.
Read views (leaderboard, trades, equity) are backed by the SQLite store; the
TRUSTED / FAILING / INSUFFICIENT verdict keeps a costly-but-pretty config honest.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from ..config import AppConfig, get_config, get_secrets
from ..db.store import Store
from ..strategy.config import StrategyConfig, load_strategies
from .supervisor import BotSupervisor

TEMPLATES = Path(__file__).with_name("templates")


def _row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    for k, v in list(d.items()):
        if isinstance(v, float) and math.isinf(v):
            d[k] = None
    return d


def _pct(v: float | None) -> int | None:
    return None if v is None else int(round(v * 100))


def _strategy_rules(s: StrategyConfig) -> list[str]:
    """Human-readable summary of what a strategy is testing (for its dashboard card)."""
    e, f, x = s.entry, s.filters, s.exit
    r = [f"discovery: {e.source}"]
    if e.min_market_cap_usd or e.max_market_cap_usd:
        lo = f"${int(e.min_market_cap_usd / 1000)}k" if e.min_market_cap_usd else "$0"
        hi = f"${int(e.max_market_cap_usd / 1000)}k" if e.max_market_cap_usd else "inf"
        r.append(f"mcap {lo}-{hi}")
    if e.min_price_change_5m:
        r.append(f"5m change >= {_pct(e.min_price_change_5m)}%")
    if e.min_buy_share:
        r.append(f"buy share >= {_pct(e.min_buy_share)}%")
    if f.require_migrated:
        r.append("migrated")
    if f.require_dex_paid:
        r.append("dex-paid")
    if f.max_bundler_pct is not None:
        r.append(f"bundler <= {_pct(f.max_bundler_pct)}%")
    if f.max_sniper_pct is not None:
        r.append(f"sniper <= {_pct(f.max_sniper_pct)}%")
    if f.min_top_10_holder_pct is not None:
        r.append(f"top10 >= {_pct(f.min_top_10_holder_pct)}%")
    if f.max_top_10_holder_pct is not None:
        r.append(f"top10 <= {_pct(f.max_top_10_holder_pct)}%")
    if f.min_kol_count is not None or f.max_kol_count is not None:
        hi = f.max_kol_count if f.max_kol_count is not None else "inf"
        r.append(f"KOLs {f.min_kol_count or 0}-{hi}")
    if f.min_age_hours is not None or f.max_age_hours is not None:
        hi = f.max_age_hours if f.max_age_hours is not None else "inf"
        r.append(f"age {f.min_age_hours or 0}-{hi}h")
    if x.take_profit_ladder:
        tp = ", ".join(f"+{_pct(rg.gain_pct)}%->{_pct(rg.sell_pct)}%" for rg in x.take_profit_ladder)
        r.append(f"TP {tp}")
    if x.trailing_stop_pct:
        r.append(f"trail {_pct(x.trailing_stop_pct)}%")
    r.append(f"stop {_pct(x.stop_loss_pct)}%")
    if x.time_exit_minutes:
        r.append(f"time {int(x.time_exit_minutes / 60)}h" if x.time_exit_minutes >= 60
                 else f"time {int(x.time_exit_minutes)}m")
    r.append(f"size {_pct(s.position.size_pct)}%")
    return r


def create_app(
    config: AppConfig | None = None,
    store: Store | None = None,
    supervisor: BotSupervisor | None = None,
) -> FastAPI:
    cfg = config or get_config()
    # Swagger UI moved off /docs so that path can serve our own project docs page.
    app = FastAPI(title="AI-Trader", docs_url="/api-docs")
    # Bots do NOT auto-start — the dashboard is a control plane you start explicitly.
    app.state.supervisor = supervisor or BotSupervisor(cfg)
    app.state.request_shutdown = None  # set by `aitrader serve` to the uvicorn stop hook

    def get_store() -> Store:
        return store or Store.open(cfg.db_path())

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        # UTF-8 explicitly: the file has non-ASCII glyphs and Path.read_text()
        # defaults to the platform encoding (cp1252 on Windows) -> mojibake.
        return (TEMPLATES / "dashboard.html").read_text(encoding="utf-8")

    @app.get("/s/{name}", response_class=HTMLResponse)
    def strategy_page(name: str) -> str:
        # A single strategy's own window (pop-out). Reads its name from the URL.
        return (TEMPLATES / "strategy.html").read_text(encoding="utf-8")

    @app.get("/tape", response_class=HTMLResponse)
    def tape_page() -> str:
        # Global live trade tape (pop-out): every open + recent closed trade, all strategies.
        return (TEMPLATES / "tape.html").read_text(encoding="utf-8")

    @app.get("/docs", response_class=HTMLResponse)
    def docs_page() -> str:
        # Project docs: overview, how-it-works, config reference, changelog, troubleshooting log.
        return (TEMPLATES / "docs.html").read_text(encoding="utf-8")

    @app.get("/runs", response_class=HTMLResponse)
    def runs_page() -> str:
        # Run history (pop-out): every archived run + the active one, with results.
        return (TEMPLATES / "runs.html").read_text(encoding="utf-8")

    @app.get("/api/status")
    def status() -> JSONResponse:
        sec = get_secrets()
        s = get_store()
        return JSONResponse({
            "live": sec.live,
            "capital_ceiling_usd": cfg.capital.ceiling_usd,
            "goal_usd": cfg.capital.target_usd,
            "gate": {"min_sample": cfg.gate.min_sample, "min_expectancy_usd": cfg.gate.min_expectancy_usd},
            "risk": {"max_position_pct": cfg.risk.max_position_pct,
                     "max_concurrent_positions": cfg.risk.max_concurrent_positions,
                     "daily_loss_kill_pct": cfg.risk.daily_loss_kill_pct},
            "api_calls": s.api_call_counts(),
            "scans": s.observation_stats(),
            "secrets": sec.redacted(),
            "bots": app.state.supervisor.status(),
        })

    @app.get("/api/scans/stats")
    def scans_stats() -> JSONResponse:
        """Size of the scan corpus — the growing dataset every strategy edge is mined from."""
        return JSONResponse(get_store().observation_stats())

    @app.get("/api/leaderboard")
    def leaderboard() -> JSONResponse:
        s = get_store()
        return JSONResponse([_row_to_dict(r) for r in s.leaderboard()])

    @app.get("/api/trades/{config_name}")
    def trades(config_name: str) -> JSONResponse:
        s = get_store()
        return JSONResponse([_row_to_dict(r) for r in s.closed_trades(config_name)])

    @app.get("/api/equity")
    def equity() -> JSONResponse:
        """Combined realized equity across all books (each strategy runs its own $100)."""
        s = get_store()
        mom_names = {x.name for x in load_strategies() if x.entry.trigger == "momentum"}
        n = len(mom_names) or 1
        per_book = cfg.capital.ceiling_usd
        start = per_book * n
        eq = start
        points: list[dict[str, Any]] = [{"ts": None, "equity": round(start, 4)}]
        # Sum only the momentum books so the combined curve matches start/goal (which count
        # momentum books). Trades from other lanes (e.g. the live convergence strategy) have
        # their own books and must not pollute this competition's equity.
        for r in s.closed_trades_all():
            if r["config_name"] not in mom_names:
                continue
            eq += float(r["net_pnl_usd"] or 0.0)
            points.append({"ts": r["exit_ts"], "equity": round(eq, 4)})
        return JSONResponse({"start": start, "current": round(eq, 4),
                             "goal": cfg.capital.target_usd * n,
                             "books": n, "per_book_start": per_book,
                             "trades": len(points) - 1, "points": points})

    @app.get("/api/tape")
    def tape() -> JSONResponse:
        """Global live trade tape: every OPEN position (with live unrealized PnL from the
        runner's in-memory marks) + recent CLOSED trades, across ALL strategies, with coin
        identity (symbol/name)."""
        s = get_store()
        try:
            marks = app.state.supervisor.live_marks()
        except Exception:  # noqa: BLE001 - tape must render even if the supervisor is mid-transition
            marks = {}
        opens: list[dict[str, Any]] = []
        for r in s.open_positions_all():
            d = _row_to_dict(r)
            entry = d.get("entry_price")
            mark = marks.get(d["id"])
            unreal_pct = round((mark / entry - 1.0) * 100, 1) if (mark and entry) else None
            unreal_usd = (round((mark / entry - 1.0) * (d.get("size_usd") or 0.0), 2)
                          if (mark and entry) else None)
            opens.append({
                "id": d["id"], "strategy": d["config_name"], "address": d["address"],
                "symbol": d.get("symbol"), "name": d.get("name"), "entry": entry, "mark": mark,
                "size_usd": d.get("size_usd"), "unreal_pct": unreal_pct, "unreal_usd": unreal_usd,
                "entry_ts": d.get("entry_ts"),
            })
        closed: list[dict[str, Any]] = []
        for r in s.recent_closed_all(150):
            d = _row_to_dict(r)
            closed.append({
                "id": d["id"], "strategy": d["config_name"], "address": d["address"],
                "symbol": d.get("symbol"), "name": d.get("name"),
                "entry": d.get("fill_price") or d.get("entry_price"), "exit": d.get("exit_price"),
                "reason": d.get("exit_reason"), "net_pnl_usd": d.get("net_pnl_usd"),
                "size_usd": d.get("size_usd"), "hold_seconds": d.get("hold_seconds"),
                "exit_ts": d.get("exit_ts"),
            })
        bots = app.state.supervisor.status()
        return JSONResponse({
            "open": opens, "closed": closed, "open_count": len(opens),
            "bots_running": bool(bots.get("running")), "marks_live": bool(marks),
        })

    # --- per-strategy views (each competitor's own board) --------------------
    def _running_set() -> set[str]:
        bs = app.state.supervisor.status()
        return set(bs.get("strategies") or []) if bs.get("running") else set()

    def _payload(s: Store, strat: StrategyConfig, lb: dict, running: set[str], *, full: bool) -> dict[str, Any]:
        name = strat.name
        row = lb.get(name) or {}
        closed = [_row_to_dict(r) for r in s.closed_trades(name)]
        opens = [_row_to_dict(r) for r in s.open_positions(name)]
        net = round(sum(float(t.get("net_pnl_usd") or 0.0) for t in closed), 4)
        target = cfg.capital.target_usd
        # Goal-latch on the realized HIGH-WATER (SAME Store.at_goal the runner uses, so the
        # dashboard can never disagree with the runner about which strategies are retired).
        peak_book = round(cfg.capital.ceiling_usd + s.peak_realized_pnl(name), 2)
        at_goal = s.at_goal(name, cfg.capital.ceiling_usd, target)
        busted = s.is_busted(name, cfg.capital.ceiling_usd, cfg.capital.bust_floor_usd)
        p: dict[str, Any] = {
            "name": name,
            "description": " ".join((strat.description or "").split()),
            "rules": _strategy_rules(strat),
            "running": name in running,
            "at_goal": at_goal,          # hit its $1000 target -> retired (opens no new trades)
            "busted": busted,            # ran out of money -> stops opening (open positions still exit)
            "status": row.get("status") or "INSUFFICIENT",
            "trade_count": row.get("trade_count") or 0,
            "win_rate": row.get("win_rate"),
            "expectancy_usd": row.get("expectancy_usd"),
            "profit_factor": row.get("profit_factor"),
            "max_drawdown_usd": row.get("max_drawdown_usd"),
            "median_hold_seconds": row.get("median_hold_seconds"),
            "net_pnl_usd": net,
            # Each strategy trades its OWN $100 book.
            "book_start": cfg.capital.ceiling_usd,
            "book_equity": round(cfg.capital.ceiling_usd + net, 2),
            "book_peak_equity": peak_book,
            "goal_usd": target,
            "pct_to_goal": round((cfg.capital.ceiling_usd + net) / target * 100, 1),
            "open_count": len(opens),
            "open_positions": opens,
        }
        p["closed_trades" if full else "recent_trades"] = list(reversed(closed)) if full else list(reversed(closed[-6:]))
        return p

    @app.get("/api/strategies")
    def strategies() -> JSONResponse:
        s = get_store()
        lb = {r["config_name"]: _row_to_dict(r) for r in s.leaderboard()}
        running = _running_set()
        out = [_payload(s, strat, lb, running, full=False)
               for strat in load_strategies() if strat.entry.trigger == "momentum"]
        out.sort(key=lambda p: (p["expectancy_usd"] is None, -(p["expectancy_usd"] or 0.0)))
        return JSONResponse(out)

    @app.get("/api/strategy/{name}")
    def strategy(name: str) -> JSONResponse:
        s = get_store()
        strat = next((x for x in load_strategies() if x.name == name), None)
        if strat is None:
            return JSONResponse({"error": f"no strategy named {name!r}"}, status_code=404)
        lb = {r["config_name"]: _row_to_dict(r) for r in s.leaderboard()}
        return JSONResponse(_payload(s, strat, lb, _running_set(), full=True))

    # --- control plane -------------------------------------------------------
    @app.post("/api/bots/start")
    async def bots_start() -> JSONResponse:
        return JSONResponse(await app.state.supervisor.start())

    @app.post("/api/bots/stop")
    async def bots_stop() -> JSONResponse:
        return JSONResponse(await app.state.supervisor.stop())

    @app.get("/api/bots/status")
    def bots_status() -> JSONResponse:
        return JSONResponse(app.state.supervisor.status())

    @app.post("/api/positions/close_all")
    async def close_all_positions() -> JSONResponse:
        # Flatten every open position at current price and halt the bots.
        return JSONResponse(await app.state.supervisor.close_all())

    @app.post("/api/reset")
    async def reset() -> JSONResponse:
        # Stop the bots first — resetting mid-run would orphan the runner's positions.
        # This ARCHIVES the current run (its trades are kept) and starts a fresh one.
        await app.state.supervisor.stop()
        info = get_store().archive_and_new_run()
        return JSONResponse({"reset": True, "archived": True, **info,
                             "bots": app.state.supervisor.status()})

    @app.get("/api/runs")
    def runs() -> JSONResponse:
        """All runs (newest first) with trade count + net realized PnL. The active run is
        the live competition; the rest are archived history — never deleted."""
        s = get_store()
        active = s.current_run_id()
        ceiling = cfg.capital.ceiling_usd
        out = []
        for r in s.runs():
            d = _row_to_dict(r)
            d["active"] = (d["id"] == active)
            closed = d.get("closed_count") or 0
            d["win_rate"] = round((d.get("wins") or 0) / closed, 4) if closed else None
            # Aggregate return: net PnL vs the capital deployed (each strategy runs its own $100).
            invested = ceiling * (d.get("strategies") or 0)
            d["return_pct"] = round((d.get("net_pnl_usd") or 0.0) / invested * 100, 2) if invested else None
            out.append(d)
        return JSONResponse({"active_run_id": active, "per_book_usd": ceiling, "runs": out})

    @app.get("/api/run/{run_id}")
    def run_detail(run_id: int) -> JSONResponse:
        """Per-strategy closed-trade breakdown for one run — a mini leaderboard for history."""
        s = get_store()
        return JSONResponse({"run_id": run_id,
                             "strategies": [_row_to_dict(r) for r in s.run_strategy_breakdown(run_id)]})

    @app.post("/api/server/stop")
    async def server_stop() -> JSONResponse:
        # Stop bots first, then ask uvicorn to shut down (hook set by `aitrader serve`).
        await app.state.supervisor.stop()
        hook = app.state.request_shutdown
        if hook is not None:
            hook()
            return JSONResponse({"stopping": True})
        return JSONResponse({"stopping": False, "reason": "no server shutdown hook (not run via `aitrader serve`)"})

    return app
