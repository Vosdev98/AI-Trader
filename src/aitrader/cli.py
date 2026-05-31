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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aitrader", description="GMGN expectancy research bot")
    sub = parser.add_subparsers(dest="command", required=True)

    p_info = sub.add_parser("info", help="Show config + secret presence (redacted)")
    p_info.set_defaults(func=_cmd_info)

    p_rec = sub.add_parser("record-fixtures", help="Capture live GMGN responses as fixtures")
    p_rec.add_argument("--address", required=True, help="Token mint to record")
    p_rec.set_defaults(func=_cmd_record_fixtures)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
