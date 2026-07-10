"""The Supabase bridge parses convergence_events into entry signals."""

from __future__ import annotations

import asyncio

import httpx

from aitrader.ingest.rugradar import RugRadarBridge, iso_to_ts


def test_convergence_since_parses_rows_and_builds_query():
    rows = [
        {"id": "AAA:strong", "token": "AAA", "symbol": "AA", "tier": "strong",
         "tracked_wallets": 5, "mc_at_alert": 100000, "price_at_alert": 0.001,
         "alerted_at": "2026-06-24T21:40:49.441+00:00"},
        {"id": "BBB:normal", "token": "BBB", "symbol": "BB", "tier": "normal",
         "tracked_wallets": 3, "mc_at_alert": 60000, "price_at_alert": 0.002,
         "alerted_at": "2026-06-24T22:00:00+00:00"},
    ]
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/rest/v1/convergence_events")
        seen.update(dict(request.url.params))
        assert request.headers["apikey"] == "key"
        return httpx.Response(200, json=rows)

    bridge = RugRadarBridge("https://x.supabase.co", "key", transport=httpx.MockTransport(handler))

    # Cold start (no after_id) -> plain alerted_at window, ordered by the (alerted_at, id) keyset.
    sigs = asyncio.run(bridge.convergence_since("2026-06-24T00:00:00+00:00", min_wallets=2))

    assert seen["alerted_at"] == "gt.2026-06-24T00:00:00+00:00"
    assert "or" not in seen
    assert seen["tracked_wallets"] == "gte.2"
    assert seen["order"] == "alerted_at.asc,id.asc"
    assert "id" in seen["select"]
    assert [s.token_address for s in sigs] == ["AAA", "BBB"]
    assert sigs[0].tracked_wallets == 5
    assert sigs[0].mc_at_alert == 100000
    assert sigs[0].event_id == "AAA:strong"
    assert sigs[0].fire_ts == iso_to_ts("2026-06-24T21:40:49.441+00:00")


def test_convergence_since_uses_keyset_filter_when_after_id_given():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=[])

    bridge = RugRadarBridge("https://x.supabase.co", "key", transport=httpx.MockTransport(handler))
    asyncio.run(bridge.convergence_since("2026-06-24T22:00:00+00:00", after_id="BBB:normal"))

    # Tie-safe keyset: alerted_at > t OR (alerted_at == t AND id > last_id).
    assert seen["or"] == (
        "(alerted_at.gt.2026-06-24T22:00:00+00:00,"
        "and(alerted_at.eq.2026-06-24T22:00:00+00:00,id.gt.BBB:normal))"
    )
    assert "alerted_at" not in seen  # the window lives inside the `or`, not a top-level filter


def test_convergence_since_skips_rows_missing_token_or_time():
    rows = [
        {"id": "AAA:strong", "token": "AAA", "alerted_at": "2026-06-24T21:40:49+00:00", "tracked_wallets": 5},
        {"symbol": "no-token", "alerted_at": "2026-06-24T21:41:00+00:00"},
        {"token": "CCC", "tracked_wallets": 2},  # no alerted_at
    ]
    bridge = RugRadarBridge(
        "https://x.supabase.co", "key",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=rows)),
    )
    sigs = asyncio.run(bridge.convergence_since("2026-06-24T00:00:00+00:00"))
    assert [s.token_address for s in sigs] == ["AAA"]


def test_convergence_since_tolerates_non_list_body():
    # A 200 with a JSON object body (proxy/error envelope) must not crash the ingest cycle.
    bridge = RugRadarBridge(
        "https://x.supabase.co", "key",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"message": "weird"})),
    )
    sigs = asyncio.run(bridge.convergence_since("2026-06-24T00:00:00+00:00"))
    assert sigs == []
