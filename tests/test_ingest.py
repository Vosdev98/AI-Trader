"""Tests for normalization + the ingestion poller (replay mode, no API key)."""

from __future__ import annotations

import asyncio

from aitrader.db.store import Store
from aitrader.gmgn import models as m
from aitrader.ingest import normalize
from aitrader.ingest.poller import build_ingest_service


def run(coro):
    return asyncio.run(coro)


def test_build_snapshot_merges_and_counts_holders():
    overview = m.TokenOverview(address="A", symbol="FOO", price_usd=0.01, liquidity_usd=20000.0,
                               top_10_holder_pct=0.2)
    security = m.SecurityCheck(address="A", is_honeypot=False, lp_burned=True,
                               mint_authority_renounced=True, freeze_authority_renounced=True)
    dev = m.DevInfo(address="A", dev_address="DEV", prior_rugs=0)
    holders = m.HolderList(address="A", holders=[
        m.HolderEntry(address="h1", is_smart_money=True),
        m.HolderEntry(address="h2", is_smart_money=True),
        m.HolderEntry(address="h3", is_kol=True),
    ])
    snap = normalize.build_snapshot(overview, security, dev, holders, stage="near_graduation")
    assert snap["lp_burned"] is True
    assert snap["dev_prior_rugs"] == 0
    assert snap["smart_money_holders"] == 2
    assert snap["kol_holders"] == 1
    assert snap["stage"] == "near_graduation"


def test_ingest_token_writes_token_and_snapshot(replay_client):
    store = Store.memory()
    svc = build_ingest_service(replay_client, store, replay_client.config)
    ok = run(svc.ingest_token("So11111111111111111111111111111111111111112", stage="near_graduation", now=10.0))
    assert ok
    snap = store.latest_snapshot("So11111111111111111111111111111111111111112")
    assert snap is not None
    assert snap["lp_burned"] == 1
    assert snap["stage"] == "near_graduation"
    # api calls were audited to the store
    assert store.api_call_counts().get("fixture", 0) >= 1


def test_poll_once_runs_discovery_and_signals(replay_client):
    store = Store.memory()
    svc = build_ingest_service(replay_client, store, replay_client.config)
    summary = run(svc.poll_once(now=10.0))
    assert summary.candidates >= 1
    assert summary.signals >= 1
    assert summary.errors == []


def test_run_stops_on_circuit_breaker(replay_client):
    store = Store.memory()
    svc = build_ingest_service(replay_client, store, replay_client.config)
    cycles = {"n": 0}

    def should_continue() -> bool:
        cycles["n"] += 1
        return cycles["n"] <= 2  # allow 2 cycles then "trip"

    async def no_sleep(_: float) -> None:
        return None

    run(svc.run(should_continue=should_continue, sleeper=no_sleep, max_cycles=10))
    # stopped by breaker before hitting max_cycles
    assert cycles["n"] == 3
