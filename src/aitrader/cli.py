"""Command-line entrypoints. Grows per milestone.

M1 commands:
  aitrader info             Show config + secret presence (redacted).
  aitrader record-fixtures  Capture live GMGN responses into tests/fixtures/gmgn.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from .config import get_config, get_secrets
from .gmgn.client import GmgnClient


def _cmd_info(_: argparse.Namespace) -> int:
    cfg = get_config()
    sec = get_secrets()
    print("AI-Trader config")
    print(f"  chain:        {cfg.chain}")
    print(f"  gmgn.base_url:{cfg.gmgn.base_url}")
    print(f"  db_path:      {cfg.db_path()}")
    print(f"  capital:      ${cfg.capital.ceiling_usd:.2f}")
    print(f"  risk:         max_pos={cfg.risk.max_position_pct:.0%} "
          f"concurrent={cfg.risk.max_concurrent_positions} "
          f"daily_kill={cfg.risk.daily_loss_kill_pct:.0%}")
    print(f"  gate:         min_sample={cfg.gate.min_sample} "
          f"min_expectancy=${cfg.gate.min_expectancy_usd:.4f}")
    print(f"  secrets:      {sec.redacted()}")
    print(f"  LIVE:         {str(sec.live).lower()}")
    return 0


def _cmd_record_fixtures(args: argparse.Namespace) -> int:
    cfg = get_config()
    sec = get_secrets()
    if not sec.gmgn_api_key:
        print("No GMGN_API_KEY set; cannot record fixtures.", file=sys.stderr)
        return 2
    address = args.address

    async def run() -> None:
        async with GmgnClient(cfg, api_key=sec.gmgn_api_key, mode="record") as client:
            await client.token_overview(address)
            await client.token_security(address)
            await client.dev_info(address)
            await client.top_holders(address)
            await client.smart_money_buy_signals()
            await client.near_graduation()
            await client.kline(address)
            print("Recorded fixtures into tests/fixtures/gmgn/")

    asyncio.run(run())
    return 0


def _cmd_paper_run(args: argparse.Namespace) -> int:
    import asyncio as _asyncio

    from .db.store import Store
    from .expectancy.service import refresh_all
    from .gmgn.client import GmgnClient
    from .paper.costs import CostModel
    from .paper.runner import PaperRunner
    from .strategy.config import load_strategies

    cfg = get_config()
    sec = get_secrets()
    store = Store.open(cfg.db_path())
    strategies = load_strategies()
    if args.config:
        strategies = [s for s in strategies if s.name == args.config]
        if not strategies:
            print(f"No strategy named {args.config!r}", file=sys.stderr)
            return 2

    mode = "live" if (sec.gmgn_api_key and args.use_api) else "replay"

    async def sol_price() -> float:
        async with GmgnClient(cfg, api_key=sec.gmgn_api_key, mode=mode,
                              call_logger=store.log_api_call) as client:
            return await client.sol_price_usd()

    sol_usd = _asyncio.run(sol_price())
    cost = CostModel.from_config(cfg.costs, sol_usd)
    runner = PaperRunner(store, cfg)

    for strat in strategies:
        report = runner.run_strategy(strat, cost)
        print(f"[{strat.name}] eligible={report.eligible} entries={report.entries} "
              f"trades={len(report.trades)}")
    results = refresh_all(store, cfg.gate)
    for name, res in results.items():
        print(f"  {name}: {res.status} — {res.reason}")
    return 0


def _cmd_leaderboard(_: argparse.Namespace) -> int:
    from .db.store import Store

    cfg = get_config()
    store = Store.open(cfg.db_path())
    rows = store.leaderboard()
    if not rows:
        print("No expectancy data yet. Run: aitrader paper-run")
        return 0
    print(f"{'config':24} {'status':12} {'N':>4} {'win%':>5} {'exp$':>9} {'PF':>6} {'maxDD$':>8}")
    for r in rows:
        pf = "inf" if r["profit_factor"] is None else f"{r['profit_factor']:.2f}"
        print(f"{r['config_name']:24} {r['status']:12} {r['trade_count']:>4} "
              f"{(r['win_rate'] or 0)*100:>5.0f} {r['expectancy_usd']:>9.4f} {pf:>6} "
              f"{r['max_drawdown_usd'] or 0:>8.2f}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .web.app import create_app

    cfg = get_config()
    host = args.host or cfg.web.host
    port = args.port or cfg.web.port
    app = create_app(cfg)
    # Build the server explicitly so the dashboard's "Stop Server" button can ask it
    # to exit gracefully (uvicorn stops after the in-flight request). Bots do NOT
    # start here — the dashboard starts them on demand via "Start Bots".
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
    app.state.request_shutdown = lambda: setattr(server, "should_exit", True)

    # 0.0.0.0 isn't browsable - send the browser to localhost.
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
    # ASCII only: the Windows console is cp1252 and crashes on fancy glyphs.
    print("")
    print(f"  AI-Trader dashboard -> {url}")
    print("  Bots start idle. Open the page and click Start Bots. Ctrl+C to quit.")
    print("")
    if not args.no_browser:
        import threading
        import time as _t
        import webbrowser

        def _open() -> None:
            _t.sleep(1.5)  # let uvicorn bind before we open the tab
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001 - a headless box just won't open a tab
                pass
        threading.Thread(target=_open, daemon=True).start()
    try:
        server.run()
    except OSError as exc:  # e.g. port already in use — make it visible, not a silent flash
        print(f"\n  Could not start the server on {url}: {exc}")
        print(f"  Another program may be using port {port}. Try:  aitrader serve --port 8123\n")
        return 1
    return 0


def _cmd_live(args: argparse.Namespace) -> int:
    import asyncio as _asyncio

    from .db.store import Store
    from .expectancy.service import refresh_all
    from .gmgn.cli_client import GmgnCliClient
    from .gmgn.client import GmgnClient
    from .ingest.rugradar import RugRadarBridge
    from .paper.costs import CostModel
    from .paper.live_runner import LivePaperRunner
    from .strategy.config import load_strategies

    cfg = get_config()
    sec = get_secrets()
    if not (sec.supabase_url and sec.supabase_key):
        print("SUPABASE_URL and SUPABASE_KEY required for live convergence paper-trading.", file=sys.stderr)
        return 2
    name = args.config or "rugradar_convergence"
    strat = next((s for s in load_strategies() if s.name == name), None)
    if strat is None:
        print(f"No strategy named {name!r}", file=sys.stderr)
        return 2

    store = Store.open(cfg.db_path())
    # Live GMGN data goes through the gmgn-cli bridge (official OpenAPI; the bot's own httpx
    # path is Cloudflare-blocked). Gate it behind --use-api so a default run never shells out;
    # without it we replay fixtures (positions open from the alert price but can't settle live).
    use_api = bool(args.use_api)
    if not use_api:
        print("GMGN data disabled (replay/fixtures): positions open from the alert price but "
              "settle only against recorded fixtures. Pass --use-api to settle live via the "
              "gmgn-cli bridge (uses the gmgn-cli's own key/config).", file=sys.stderr)

    def _print(summary: object) -> None:
        print(f"[{strat.name}] opened={summary.opened} settled={summary.settled} "
              f"skipped={summary.skipped} open_now={summary.open_now}"
              + (f" errors={summary.errors[:2]}" if summary.errors else ""))

    def _make_client():
        if use_api:
            return GmgnCliClient(cfg, call_logger=store.log_api_call)
        return GmgnClient(cfg, api_key=sec.gmgn_api_key, mode="replay", call_logger=store.log_api_call)

    async def run() -> None:
        async with _make_client() as client:
            sol_usd = await client.sol_price_usd()
            cost = CostModel.from_config(cfg.costs, sol_usd)
            bridge = RugRadarBridge(sec.supabase_url, sec.supabase_key)
            runner = LivePaperRunner(store, cfg, strat, cost, client, bridge)
            try:
                if args.once:
                    _print(await runner.cycle())
                else:
                    await runner.run(max_cycles=args.max_cycles, on_summary=_print)
            finally:
                await bridge.aclose()
        for cfg_name, res in refresh_all(store, cfg.gate).items():
            print(f"  {cfg_name}: {res.status} — {res.reason}")

    _asyncio.run(run())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aitrader", description="GMGN expectancy research bot")
    sub = parser.add_subparsers(dest="command", required=True)

    p_info = sub.add_parser("info", help="Show config + secret presence (redacted)")
    p_info.set_defaults(func=_cmd_info)

    p_rec = sub.add_parser("record-fixtures", help="Capture live GMGN responses as fixtures")
    p_rec.add_argument("--address", required=True, help="Token mint to record")
    p_rec.set_defaults(func=_cmd_record_fixtures)

    p_run = sub.add_parser("paper-run", help="Run strategies over stored data (paper)")
    p_run.add_argument("--config", help="Only run this strategy name (default: all)")
    p_run.add_argument("--use-api", action="store_true",
                       help="Fetch SOL price live (needs GMGN_API_KEY); default replays fixtures")
    p_run.set_defaults(func=_cmd_paper_run)

    p_lb = sub.add_parser("leaderboard", help="Print the expectancy leaderboard")
    p_lb.set_defaults(func=_cmd_leaderboard)

    p_serve = sub.add_parser("serve", help="Run the dashboard web server")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--no-browser", action="store_true",
                         help="Don't auto-open the dashboard in a browser")
    p_serve.set_defaults(func=_cmd_serve)

    p_live = sub.add_parser("live", help="Live paper-trade Rug Radar convergence signals (GMGN prices)")
    p_live.add_argument("--config", default=None, help="Strategy name (default: rugradar_convergence)")
    p_live.add_argument("--use-api", action="store_true",
                        help="Fetch live GMGN price/klines via the gmgn-cli bridge; default replays fixtures")
    p_live.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    p_live.add_argument("--max-cycles", type=int, default=None, help="Stop after N cycles (default: run forever)")
    p_live.set_defaults(func=_cmd_live)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
