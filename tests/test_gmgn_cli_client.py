"""GmgnCliClient: parse the gmgn-cli's official-shape --raw output into the bot's models.

The subprocess is mocked via the injectable `runner` (argv -> (rc, stdout, stderr)), so
these tests never spawn a process or touch the network.
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from aitrader.config import AppConfig
from aitrader.gmgn.cli_client import GmgnCliClient
from aitrader.gmgn.client import GmgnError


def _runner_for(responses: dict[str, tuple[int, str, str]]):
    """Build a fake runner keyed by the CLI subcommand (args[0]+' '+args[1])."""
    calls: list[list[str]] = []

    async def run(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        key = f"{args[0]} {args[1]}"
        return responses.get(key, (1, "", f"no stub for {key}"))

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_token_overview_parses_nested_price_and_liquidity():
    # Official `token info` shape: price is a nested object; liquidity is top-level.
    data = {"address": "MINT", "symbol": "WIF", "name": "dogwifhat",
            "price": {"price": "1.2345", "price_1h": "1.1"}, "liquidity": "42000.5",
            "holder_count": 1234}
    runner = _runner_for({"token info": (0, json.dumps(data), "")})
    client = GmgnCliClient(AppConfig(), runner=runner)

    ov = asyncio.run(client.token_overview("MINT"))

    assert ov.address == "MINT"
    assert ov.symbol == "WIF"
    assert ov.price_usd == pytest.approx(1.2345)
    assert ov.liquidity_usd == pytest.approx(42000.5)
    assert ov.holder_count == 1234
    # Correct CLI invocation was issued.
    assert runner.calls[0] == ["token", "info", "--chain", "sol", "--address", "MINT", "--raw"]


def test_kline_converts_ms_to_seconds_and_strings_to_floats():
    # Official `market kline`: time in MILLISECONDS, OHLC as strings, possibly unsorted.
    data = [
        {"time": 1782330180000, "open": "2.0", "high": "2.4", "low": "1.9", "close": "2.1", "volume": "555"},
        {"time": 1782330120000, "open": "1.0", "high": "1.5", "low": "0.9", "close": "1.2", "volume": "100"},
    ]
    runner = _runner_for({"market kline": (0, json.dumps(data), "")})
    client = GmgnCliClient(AppConfig(), runner=runner)

    kl = asyncio.run(client.kline("MINT", interval="1m", limit=10))

    assert [c.time for c in kl.candles] == [1782330120, 1782330180]  # ms -> s, sorted ascending
    assert kl.candles[0].open == pytest.approx(1.0)
    assert kl.candles[0].close == pytest.approx(1.2)
    assert kl.candles[1].high == pytest.approx(2.4)
    # Times are seconds-scale (not milliseconds) so the runner's c.time >= signal_ts holds.
    assert all(c.time < 1e12 for c in kl.candles)


def test_nonzero_exit_raises_gmgn_error():
    runner = _runner_for({"token info": (1, "", "AUTH_KEY_INVALID")})
    client = GmgnCliClient(AppConfig(), runner=runner)
    with pytest.raises(GmgnError) as ei:
        asyncio.run(client.token_overview("MINT"))
    assert "AUTH_KEY_INVALID" in str(ei.value)


def test_non_json_output_raises_gmgn_error():
    runner = _runner_for({"token info": (0, "not json at all", "")})
    client = GmgnCliClient(AppConfig(), runner=runner)
    with pytest.raises(GmgnError):
        asyncio.run(client.token_overview("MINT"))


def test_sol_price_falls_back_when_cli_fails():
    cfg = AppConfig()
    runner = _runner_for({"token info": (1, "", "boom")})
    client = GmgnCliClient(cfg, runner=runner)
    assert asyncio.run(client.sol_price_usd()) == cfg.sol.fallback_usd


def test_sol_price_uses_live_value_when_available():
    data = {"address": "So111", "price": {"price": "153.7"}, "liquidity": "9999999"}
    runner = _runner_for({"token info": (0, json.dumps(data), "")})
    client = GmgnCliClient(AppConfig(), runner=runner)
    assert asyncio.run(client.sol_price_usd()) == pytest.approx(153.7)


def test_run_spawns_a_real_subprocess_and_resolves_the_command():
    """Exercises the real (unmocked) subprocess path: command resolution + spawn + JSON parse.

    Guards the Windows fix — create_subprocess_exec needs a resolved executable path (npx is
    npx.CMD), so a bare command name must be resolved via PATH/PATHEXT before spawning.
    """
    client = GmgnCliClient(AppConfig(), command=[sys.executable])  # no runner -> real spawn
    out = asyncio.run(client._json("probe", ["-c", "import json;print(json.dumps({'ok': 1}))"]))
    assert out == {"ok": 1}


def test_real_subprocess_nonzero_exit_surfaces_stderr():
    client = GmgnCliClient(AppConfig(), command=[sys.executable])
    with pytest.raises(GmgnError):
        asyncio.run(client._json("probe", ["-c", "import sys;sys.stderr.write('boom');sys.exit(3)"]))


def test_runner_opens_and_settles_through_the_cli_bridge():
    """End-to-end: the live runner drives GmgnCliClient (mocked subprocess) to open from
    token info and settle a TP winner from ms-stamped klines."""
    from aitrader.db.store import Store
    from aitrader.ingest.rugradar import ConvergenceSignal
    from aitrader.paper.costs import CostModel
    from aitrader.paper.live_runner import LivePaperRunner
    from aitrader.strategy.config import Entry, Exit, Position, StrategyConfig, TakeProfitRung

    cfg = AppConfig()
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = StrategyConfig(
        name="rugradar_convergence",
        entry=Entry(trigger="rugradar_convergence", min_wallets=2,
                    min_market_cap_usd=50000, max_market_cap_usd=150000),
        exit=Exit(stop_loss_pct=0.5, time_exit_minutes=360,
                  take_profit_ladder=[TakeProfitRung(gain_pct=1.0, sell_pct=1.0)]),
        position=Position(size_pct=0.10),
    )
    sig_ts = 1782330100
    info = {"address": "WIN", "symbol": "WIN", "price": {"price": "1.0"}, "liquidity": "50000"}
    candles = [  # MILLISECOND stamps; second one doubles -> TP fires
        {"time": (sig_ts + 60) * 1000, "open": "1.0", "high": "1.0", "low": "1.0", "close": "1.0"},
        {"time": (sig_ts + 120) * 1000, "open": "1.0", "high": "2.5", "low": "1.0", "close": "2.4"},
    ]
    runner = _runner_for({
        "token info": (0, json.dumps(info), ""),
        "market kline": (0, json.dumps(candles), ""),
    })
    client = GmgnCliClient(cfg, runner=runner)

    class _Bridge:
        def __init__(self):
            self.calls = 0
        async def convergence_since(self, after_iso, *, after_id="", min_wallets=2, limit=200):
            self.calls += 1
            if self.calls > 1:
                return []
            return [ConvergenceSignal(
                token_address="WIN", symbol="WIN", tier="strong", tracked_wallets=5,
                mc_at_alert=100000.0, price_at_alert=1.0,
                alerted_at_iso="2026-06-24T21:40:49+00:00", fire_ts=sig_ts, event_id="WIN:strong")]
        async def aclose(self):
            pass

    lpr = LivePaperRunner(store, cfg, strat, cost, client, _Bridge())
    summary = asyncio.run(lpr.cycle(now=sig_ts + 7 * 3600))  # past settle maturity

    assert summary.opened == 1
    assert summary.settled == 1
    closed = store.closed_trades("rugradar_convergence")
    assert len(closed) == 1
    assert closed[0]["exit_reason"] == "tp"
    assert closed[0]["net_pnl_usd"] > 0
    assert closed[0]["liquidity_usd"] == 50000.0  # liquidity came through token info
