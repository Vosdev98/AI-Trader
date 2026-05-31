"""Tests for the GMGN client wrapper: replay, parsing, call-logging, retry, rate cap."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from aitrader.config import AppConfig
from aitrader.gmgn.client import ApiCallRecord, GmgnClient, GmgnError, RateLimiter


def run(coro):
    return asyncio.run(coro)


def test_replay_parses_token_overview(replay_client):
    ov = run(replay_client.token_overview("So11111111111111111111111111111111111111112"))
    assert ov.symbol == "WIFDOG"
    assert ov.price_usd == pytest.approx(0.0023)
    assert ov.liquidity_usd == pytest.approx(42000.0)
    assert ov.top_10_holder_pct == pytest.approx(0.18)


def test_replay_security_and_dev(replay_client):
    sec = run(replay_client.token_security("X"))
    assert sec.is_honeypot is False
    assert sec.mint_authority_renounced is True
    assert sec.freeze_authority_renounced is True
    assert sec.lp_burned is True

    dev = run(replay_client.dev_info("X"))
    assert dev.prior_rugs == 0
    assert dev.launch_count == 3


def test_replay_holders_and_signals_and_list_and_kline(replay_client):
    holders = run(replay_client.top_holders("X"))
    assert any(h.is_smart_money for h in holders.holders)
    assert any(h.is_kol for h in holders.holders)

    sigs = run(replay_client.smart_money_buy_signals())
    assert len(sigs) == 2
    assert sigs[0].signal_type == "smart_money_buy"

    near = run(replay_client.near_graduation())
    assert len(near.items) == 2
    assert near.items[0].stage == "near_graduation"

    kl = run(replay_client.kline("X"))
    assert len(kl.candles) == 4
    assert kl.candles[0].close == pytest.approx(0.0023)


def test_missing_fixture_raises(config, fixtures):
    client = GmgnClient(config, mode="replay", fixtures=fixtures)
    with pytest.raises(GmgnError):
        run(client.top_traders("X"))  # no top_traders fixture provided


def test_call_logger_records_source(replay_client):
    logs: list[ApiCallRecord] = []
    replay_client.call_logger = logs.append
    run(replay_client.token_overview("X"))
    assert logs and logs[0].source == "fixture"
    assert logs[0].endpoint == "token_overview"
    # second call should hit the TTL cache
    run(replay_client.token_overview("X"))
    assert logs[-1].source == "cache"


def test_sol_price_uses_overview(replay_client):
    price = run(replay_client.sol_price_usd())
    assert price == pytest.approx(0.0023)


def test_sol_price_fallback_when_unavailable(config, fixtures):
    # Empty fixtures dir -> overview fails -> fallback constant.
    client = GmgnClient(config, mode="replay", fixtures=type(fixtures)("/nonexistent"))
    price = run(client.sol_price_usd())
    assert price == pytest.approx(config.sol.fallback_usd)


def test_retry_then_success_with_mock_transport(config, fake_clock):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, json={"err": "busy"})
        return httpx.Response(200, json={"data": {"token": {"address": "X", "price": 1.5}}})

    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport, base_url=config.gmgn.base_url)
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    client = GmgnClient(config, mode="live", http=http, sleeper=fake_sleep, clock=fake_clock)
    ov = run(client.token_overview("X"))
    assert ov.price_usd == pytest.approx(1.5)
    assert calls["n"] == 3
    # backoff slept twice with exponential growth (1s, 2s)
    assert sleeps == [1.0, 2.0]


def test_retry_exhausted_raises(config):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"err": "down"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=config.gmgn.base_url)

    async def fake_sleep(_: float) -> None:
        return None

    client = GmgnClient(config, mode="live", http=http, sleeper=fake_sleep)
    with pytest.raises(GmgnError):
        run(client.token_overview("X"))


def test_rate_limiter_delays_after_cap():
    t = {"v": 0.0}
    rl = RateLimiter(max_per_minute=2, clock=lambda: t["v"])
    assert rl.delay_needed() == 0.0
    rl.record_start()
    assert rl.delay_needed() == 0.0
    rl.record_start()
    # at cap now; must wait until first start ages out of the 60s window
    assert rl.delay_needed() == pytest.approx(60.0)
    t["v"] = 60.0
    assert rl.delay_needed() == pytest.approx(0.0)


def test_repr_never_leaks_key(config):
    client = GmgnClient(config, api_key="supersecret", mode="replay")
    assert "supersecret" not in repr(client)
    assert "key=set" in repr(client)
