"""The competition runner: a full open -> partial TP -> trailing-stop close cycle,
driven by fake providers (no network), asserting the ledger + leaderboard populate."""

from __future__ import annotations

import asyncio

from aitrader.config import AppConfig, get_config
from aitrader.db.store import Store
from aitrader.expectancy.service import refresh_all
from aitrader.paper.competition import (Candidate, CompetitionRunner, CycleSummary,
                                         _Result, _Sell)
from aitrader.paper.costs import CostModel
from aitrader.strategy.config import Exit, Entry, Filters, Position, StrategyConfig, TakeProfitRung


class FakeDiscovery:
    def __init__(self, candidates):
        self._c = candidates

    async def candidates(self):
        return list(self._c)


class ScriptedPrice:
    """Returns the next scripted price for an address on each call."""
    def __init__(self, script: dict[str, list[float]]):
        self._script = {k: list(v) for k, v in script.items()}

    async def price(self, address: str):
        seq = self._script.get(address)
        if not seq:
            return None
        return seq.pop(0)


def _strategy() -> StrategyConfig:
    return StrategyConfig(
        name="test_mom",
        filters=Filters(not_honeypot=True, max_bundler_pct=0.15),
        entry=Entry(trigger="momentum", min_market_cap_usd=50_000, max_market_cap_usd=500_000),
        exit=Exit(
            stop_loss_pct=0.25,
            trailing_stop_pct=0.20,
            take_profit_ladder=[TakeProfitRung(gain_pct=0.5, sell_pct=0.5)],
        ),
        position=Position(size_pct=0.2),
    )


def test_competition_open_tp_then_trailing_close():
    cfg = get_config()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)

    good = Candidate(address="GOOD", price_usd=1.0, symbol="GOOD", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.10, "is_honeypot": False})
    bad = Candidate(address="BADB", price_usd=1.0, symbol="BADB", liquidity_usd=1e9,
                    features={"market_cap_usd": 100_000, "bundler_pct": 0.50, "is_honeypot": False})

    # GOOD: cycle2 spikes to 1.6 (fires the +50% rung), cycle3 falls to 1.2 (trails out).
    price = ScriptedPrice({"GOOD": [1.6, 1.2]})
    discovery = FakeDiscovery([good, bad])

    t = [1_000_000.0]
    clock = lambda: t[0]
    runner = CompetitionRunner(store, cfg, [_strategy()], cost, discovery, price, clock=clock)

    async def go():
        await runner.cycle()             # c1: open GOOD (bad filtered out)
        assert store.count_open_positions("test_mom") == 1
        assert not store.has_open_position("test_mom", "BADB")
        t[0] += 60
        await runner.cycle()             # c2: mark 1.6 -> partial TP, still open
        assert store.count_open_positions("test_mom") == 1
        t[0] += 60
        await runner.cycle()             # c3: mark 1.2 -> trailing stop closes it
        assert store.count_open_positions("test_mom") == 0

    asyncio.run(go())

    closed = store.closed_trades("test_mom")
    assert len(closed) == 1
    row = closed[0]
    assert row["exit_reason"] == "trail"
    assert row["net_pnl_usd"] > 0            # +50% TP then trailed out well above entry = a winner

    refresh_all(store, cfg.gate)
    lb = store.leaderboard()
    assert any(r["config_name"] == "test_mom" and r["trade_count"] == 1 for r in lb)


class CountingDiscovery:
    """Records how many times discovery is polled (to assert the slow cadence)."""
    def __init__(self, candidates):
        self._c = candidates
        self.calls = 0

    async def candidates(self):
        self.calls += 1
        return list(self._c)


class BatchPrice:
    """Exposes a batch ``prices()`` (like DexScreenerPrice) plus a per-address
    ``price()``; counts each so we can prove marking uses the batch path."""
    def __init__(self, table: dict[str, float]):
        self.table = table
        self.batch_calls = 0
        self.single_calls = 0
        self.last_addrs: list[str] | None = None

    async def prices(self, addresses):
        self.batch_calls += 1
        self.last_addrs = list(addresses)
        return {a: self.table[a] for a in addresses if a in self.table}

    async def price(self, address: str):
        self.single_calls += 1
        return self.table.get(address)


def test_run_marks_fast_discovers_slow_and_batches_prices():
    """run() marks open positions EVERY tick (fast, batched) but only discovers
    new entries once discover_interval has elapsed (slow, GMGN-bound)."""
    cfg = get_config()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)

    good = Candidate(address="GOOD", price_usd=1.0, symbol="GOOD", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    price = BatchPrice({"GOOD": 1.05})       # small drift up — never trips stop/TP/trail
    discovery = CountingDiscovery([good])

    t = [0.0]

    async def fake_sleep(sec):               # advance the clock by the slept interval
        t[0] += sec

    runner = CompetitionRunner(store, cfg, [_strategy()], cost, discovery, price,
                               clock=lambda: t[0])

    asyncio.run(runner.run(
        should_continue=lambda: True,
        mark_interval=6, discover_interval=45, max_cycles=10, sleeper=fake_sleep,
    ))

    # 10 ticks * 6s = 60s elapsed -> discovery fires at t=0 and again at t>=45 -> exactly twice.
    assert discovery.calls == 2
    # Marking always used the BATCH path (once a position was open) and never per-address.
    assert price.batch_calls >= 1
    assert price.single_calls == 0
    assert price.last_addrs == ["GOOD"]
    # The one candidate opened once and stayed open (price never left the stop/trail band).
    assert store.count_open_positions("test_mom") == 1


def _inject_closed(store, config_name: str, net_pnl_usd: float, exit_ts: float) -> None:
    """Write a settled trade straight to the ledger with a chosen net PnL."""
    tid = store.open_position(config_name=config_name, address=f"T{exit_ts}", signal_ts=exit_ts - 10,
                              entry_price=1.0, size_usd=20.0, liquidity_usd=1e9, stop_price=0.75,
                              now=exit_ts - 10)
    store.close_position(tid, _Result(
        entry_mid=1.0, entry_fill_price=1.0, exit_ts=exit_ts, exit_reason="tp",
        gross_pnl_usd=net_pnl_usd, fees_usd=0.0, net_pnl_usd=net_pnl_usd,
        hold_seconds=10.0, exits=[_Sell(price=1.0 + net_pnl_usd / 20.0, reason="tp")],
    ))


def test_strategy_retires_when_it_hits_its_goal():
    """A strategy whose $100 book reaches target_usd opens NO new positions."""
    cfg = AppConfig.load()                  # fresh instance — don't mutate the cached singleton
    cfg.capital.ceiling_usd = 100.0
    cfg.capital.target_usd = 150.0          # need +$50 realized to retire
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()

    good = Candidate(address="GOOD", price_usd=1.0, symbol="GOOD", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([good]),
                               ScriptedPrice({"GOOD": [1.0]}), clock=lambda: 2_000_000.0)

    # Not yet at goal -> it opens a position.
    assert runner._at_goal(strat) is False
    s1 = CycleSummary()
    asyncio.run(runner.open_entries(s1, now=2_000_000.0))
    assert s1.opened == 1 and s1.retired == 0

    # Bank a +$60 winner -> book peak $160 >= $150 target -> retired.
    _inject_closed(store, strat.name, net_pnl_usd=60.0, exit_ts=2_000_100.0)
    assert runner._at_goal(strat) is True
    s2 = CycleSummary()
    asyncio.run(runner.open_entries(s2, now=2_000_200.0))
    assert s2.retired == 1 and s2.opened == 0


def test_goal_latch_does_not_flap_when_a_later_trade_dips_the_book():
    """Once retired (peak crossed target), a subsequent losing trade that drops the
    CURRENT book below target must NOT turn the strategy back on."""
    cfg = AppConfig.load()                  # fresh instance — don't mutate the cached singleton
    cfg.capital.ceiling_usd = 100.0
    cfg.capital.target_usd = 150.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([]),
                               ScriptedPrice({}), clock=lambda: 3_000_000.0)

    _inject_closed(store, strat.name, net_pnl_usd=60.0, exit_ts=3_000_100.0)   # book -> $160 (peak)
    assert runner._at_goal(strat) is True
    _inject_closed(store, strat.name, net_pnl_usd=-30.0, exit_ts=3_000_200.0)  # current book -> $130
    assert store.realized_pnl(strat.name) == 30.0                              # below the +$50 needed
    assert store.peak_realized_pnl(strat.name) == 60.0                         # high-water holds
    assert runner._at_goal(strat) is True                                      # still retired (latched)


def test_retired_strategy_still_marks_and_exits_open_positions():
    """A retired strategy opens NO new positions, but its ALREADY-OPEN positions keep
    marking and exit on their own rules — open money is never abandoned. This pins the
    deliberate asymmetry (open_entries is gated by _at_goal; mark_and_exit is NOT)."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    cfg.capital.target_usd = 150.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()

    good = Candidate(address="GOOD", price_usd=1.0, symbol="GOOD", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    price = ScriptedPrice({"GOOD": [0.6]})     # -40%, below the 25% hard stop
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([good]), price,
                               clock=lambda: 5_000_000.0)

    async def go():
        await runner.cycle()                             # opens GOOD (not yet at goal)
        assert store.count_open_positions(strat.name) == 1
        assert runner._at_goal(strat) is False
        _inject_closed(store, strat.name, net_pnl_usd=60.0, exit_ts=5_000_100.0)  # book peak $160
        assert runner._at_goal(strat) is True            # retired now
        return await runner.cycle()                      # retired: marks GOOD, opens nothing new

    c2 = asyncio.run(go())
    assert c2.retired == 1 and c2.opened == 0            # opened nothing new while retired
    assert store.count_open_positions(strat.name) == 0   # BUT the open position still exited
    reasons = [c["exit_reason"] for c in store.closed_trades(strat.name)]
    assert "stop" in reasons                             # GOOD hit its hard stop despite retirement


class _NoDexPrice:
    """DexScreener that can price NOTHING (fresh migration not indexed yet)."""
    async def prices(self, addresses):
        return {}

    async def price(self, address):
        return 1.0            # entry-price resolution only (candidate carries its own price anyway)


class _FakeGmgnPrice:
    def __init__(self, seq):
        self._seq = list(seq)

    async def price(self, address):
        return self._seq.pop(0) if self._seq else None


def test_cash_constrained_sizing_compounds_up_and_shrinks_down():
    """Position size is size_pct of CURRENT equity (not the fixed start), capped by free
    cash — so a winning wallet bets bigger and a losing one bets smaller."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()  # size_pct 0.2
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([]),
                               ScriptedPrice({}), clock=lambda: 1.0)

    # fresh wallet: equity $100 -> 20% = $20
    assert runner._equity(strat) == 100.0
    assert runner._size_usd(strat, 100.0, free_cash=100.0) == 20.0
    # free-cash cap: only $12 deployable -> size clamped to $12
    assert runner._size_usd(strat, 100.0, free_cash=12.0) == 12.0
    # after a +$400 win the wallet is $500 -> 20% = $100 (compounds up)
    _inject_closed(store, strat.name, net_pnl_usd=400.0, exit_ts=10.0)
    assert runner._equity(strat) == 500.0
    assert runner._size_usd(strat, runner._equity(strat), free_cash=1e9) == 100.0
    # then a big loss drops it to $40 -> 20% = $8 (shrinks down)
    _inject_closed(store, strat.name, net_pnl_usd=-460.0, exit_ts=20.0)
    assert runner._equity(strat) == 40.0
    assert runner._size_usd(strat, runner._equity(strat), free_cash=1e9) == 8.0


def test_open_entries_stops_at_free_cash_within_a_cycle():
    """A wallet can't deploy more cash than it has: with 50%-size and $100, it opens two
    $50 positions and then stops — not five — even though max_concurrent allows more."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = StrategyConfig(
        name="halfsize", filters=Filters(not_honeypot=True), entry=Entry(trigger="momentum"),
        exit=Exit(stop_loss_pct=0.30, take_profit_ladder=[TakeProfitRung(gain_pct=0.5, sell_pct=1.0)]),
        position=Position(size_pct=0.5, max_concurrent=5),
    )
    cands = [Candidate(address=f"C{i}", price_usd=1.0, symbol=f"C{i}", liquidity_usd=1e9,
                       features={"market_cap_usd": 100_000, "is_honeypot": False}) for i in range(5)]
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery(cands),
                               ScriptedPrice({}), clock=lambda: 1.0)
    summary = CycleSummary()
    asyncio.run(runner.open_entries(summary, 1.0))

    assert summary.opened == 2                          # $50 + $50 = the whole $100 wallet
    assert store.count_open_positions("halfsize") == 2
    assert store.committed_capital("halfsize") == 100.0


def test_strategy_stops_when_out_of_money_and_resumes_on_recovery():
    """A strategy whose book falls to/below the bust floor opens NO new positions; if a
    later close lifts the book back above the floor it resumes (bust is live, not latched)."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    cfg.capital.bust_floor_usd = 50.0        # busted once book <= $50 (realized <= -$50)
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()
    good = Candidate(address="GOOD", price_usd=1.0, symbol="GOOD", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([good]),
                               ScriptedPrice({"GOOD": [1.0]}), clock=lambda: 4_000_000.0)

    # Heavy realized loss -> book $40 <= $50 floor -> busted, opens nothing.
    _inject_closed(store, strat.name, net_pnl_usd=-60.0, exit_ts=4_000_100.0)
    assert runner._busted(strat) is True
    s1 = CycleSummary()
    asyncio.run(runner.open_entries(s1, 4_000_200.0))
    assert s1.busted == 1 and s1.opened == 0
    assert store.count_open_positions(strat.name) == 0

    # A winning close lifts the book to $70 (> $50) -> no longer busted -> trades again.
    _inject_closed(store, strat.name, net_pnl_usd=30.0, exit_ts=4_000_300.0)
    assert runner._busted(strat) is False
    s2 = CycleSummary()
    asyncio.run(runner.open_entries(s2, 4_000_400.0))
    assert s2.busted == 0 and s2.opened == 1


def test_glitch_up_spike_is_rejected_and_uses_gmgn_second_opinion():
    """A DexScreener mark far above entry (a wrong-pair glitch) is rejected; the sane GMGN
    price is used instead — so no fake take-profit or unrealized gain fires."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    cfg.polling.mark_sanity_max_mult = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()  # TP first rung at +50%

    class GlitchDex:
        async def prices(self, addrs):
            return {"GLIT": 5000.0}      # 5000x entry -> glitch
        async def price(self, a):
            return 1.0

    good = Candidate(address="GLIT", price_usd=1.0, symbol="G", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([good]), GlitchDex(),
                               clock=lambda: 1000.0, gmgn_price=_FakeGmgnPrice([]))

    async def go():
        s0 = CycleSummary()
        await runner.open_entries(s0, 1000.0)            # opens at $1.00
        assert store.count_open_positions(strat.name) == 1
        runner._gmgn_cache["GLIT"] = (1.1, 1001.0)       # sane GMGN price available (+10%)
        s1 = CycleSummary()
        await runner.mark_and_exit(s1, 1001.0)
        return s1

    s1 = asyncio.run(go())
    assert s1.marked == 1 and s1.closed == 0             # marked, but NOT on the glitch (no fake TP)
    pos = next(iter(runner._positions.values()))
    assert pos.last_mark == 1.1                          # used the GMGN price, not 5000x
    assert "GLIT" in runner._unlisted                    # queued for the GMGN sweep


def test_gmgn_fallback_marks_dexscreener_unlisted_positions():
    """A position on a coin DexScreener can't price yet is still exit-checked via the
    cached GMGN fallback price — so fresh-migration exits aren't missed."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()

    fresh = Candidate(address="FRESHpump", price_usd=1.0, symbol="F", liquidity_usd=1e9,
                      features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    gmgn = _FakeGmgnPrice([0.6])         # -40% -> below the 25% hard stop
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([fresh]), _NoDexPrice(),
                               clock=lambda: 1000.0, gmgn_price=gmgn)

    async def go():
        s0 = CycleSummary()
        await runner.open_entries(s0, 1000.0)                 # opens FRESHpump
        assert store.count_open_positions(strat.name) == 1

        s1 = CycleSummary()
        await runner.mark_and_exit(s1, 1000.0)                # DexScreener blank -> not marked yet
        assert s1.marked == 0
        assert runner._unlisted == ["FRESHpump"]

        await runner._refresh_gmgn(batch=4)                   # background sweep caches the GMGN price
        assert "FRESHpump" in runner._gmgn_cache

        s2 = CycleSummary()
        await runner.mark_and_exit(s2, 1001.0)                # now marked off the cache -> hits stop
        assert s2.marked == 1 and s2.closed == 1

    asyncio.run(go())
    assert store.count_open_positions(strat.name) == 0
    assert store.closed_trades(strat.name)[0]["exit_reason"] == "stop"


def test_gmgn_cache_price_expires_after_ttl():
    """A stale cached GMGN price (older than the TTL) is NOT used to mark a position."""
    cfg = AppConfig.load()
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    runner = CompetitionRunner(store, cfg, [_strategy()], cost, FakeDiscovery([]), _NoDexPrice(),
                               clock=lambda: 0.0, gmgn_price=_FakeGmgnPrice([]))
    runner._gmgn_ttl = 150.0
    runner._gmgn_cache["X"] = (0.5, 1000.0)
    assert runner._gmgn_cached_price("X", 1100.0) == 0.5      # 100s old -> fresh
    assert runner._gmgn_cached_price("X", 1200.0) is None     # 200s old -> expired


def test_close_all_flattens_and_preserves_partial_fills():
    """close_all() force-exits every open position at the current price with reason 'manual',
    and a position that already banked a partial take-profit keeps that gain."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    strat = _strategy()  # ladder rung +50% sell 50%, stop 25%, trail 20%
    good = Candidate(address="GOOD", price_usd=1.0, symbol="G", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    price = BatchPrice({"GOOD": 1.6})   # +60% -> fires the +50% rung on the mark
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([good]), price,
                               clock=lambda: 1000.0)

    async def go():
        await runner.cycle()                          # open GOOD at $1.00
        s = CycleSummary()
        await runner.mark_and_exit(s, 1001.0)         # +60% -> sell half at the +50% rung
        assert store.count_open_positions(strat.name) == 1
        pos = next(iter(runner._positions.values()))
        assert 0 < pos.remaining < 1.0                # partially filled, still open
        return await runner.close_all()               # flatten the rest now

    n = asyncio.run(go())
    assert n == 1
    assert store.count_open_positions(strat.name) == 0
    closed = store.closed_trades(strat.name)
    assert len(closed) == 1
    assert closed[0]["exit_reason"] == "manual"
    assert closed[0]["net_pnl_usd"] > 0               # +50% on half + ~+60% on the rest = a winner


def test_open_entries_logs_every_candidate_to_the_scan_corpus():
    """Each discovery cycle logs all candidates (traded or not) to the scans corpus."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    seen = Candidate(address="GOODpump", price_usd=1.0, symbol="G", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0,
                               "is_honeypot": False, "_source": "trending:swaps"})
    # A candidate that fails filters is still logged (data is captured regardless of trading).
    skipped = Candidate(address="BADpump", price_usd=1.0, symbol="B", liquidity_usd=1e9,
                        features={"market_cap_usd": 100_000, "bundler_pct": 0.90,
                                  "is_honeypot": False, "_source": "trending:swaps"})
    runner = CompetitionRunner(store, cfg, [_strategy()], cost, FakeDiscovery([seen, skipped]),
                               ScriptedPrice({}), clock=lambda: 1.0)
    asyncio.run(runner.open_entries(CycleSummary(), 1.0))

    assert store.observation_stats()["count"] == 2       # BOTH candidates logged
    assert dict(store.observations_for("GOODpump")[0])["source"] == "trending:swaps"


def _no_tp_strategy():
    """A pure-trailing strategy with NO take-profit ladder (like the g_*_trail grid cells)."""
    return StrategyConfig(
        name="trailer", filters=Filters(not_honeypot=True), entry=Entry(trigger="momentum"),
        exit=Exit(stop_loss_pct=0.5, trailing_stop_pct=0.5, take_profit_ladder=[]),
        position=Position(size_pct=0.2),
    )


def _runner_strategy():
    return StrategyConfig(
        name="runner", filters=Filters(not_honeypot=True), entry=Entry(trigger="momentum"),
        exit=Exit(stop_loss_pct=0.5, trailing_stop_pct=0.5, take_profit_ladder=[
            TakeProfitRung(gain_pct=1.0, sell_pct=0.5), TakeProfitRung(gain_pct=3.0, sell_pct=0.5)]),
        position=Position(size_pct=0.2),
    )


def _open_then_mark(cfg, strat, prices):
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    good = Candidate(address="RUNpump", price_usd=1.0, symbol="R", liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    runner = CompetitionRunner(store, cfg, [strat], cost, FakeDiscovery([good]),
                               ScriptedPrice({"RUNpump": prices}), clock=lambda: 1000.0)

    async def go():
        await runner.cycle()                       # open at $1.00
        for i in range(len(prices)):
            await runner.mark_and_exit(CycleSummary(), 1001.0 + i)
    asyncio.run(go())
    return runner, store


def test_secure_profit_floor_banks_half_at_100pct_for_no_tp_strategy():
    """A no-take-profit (trail) strategy up +100% banks half via the global profit floor,
    instead of riding the whole position and round-tripping."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    assert cfg.risk.secure_profit_gain_pct == 1.0            # enabled by default
    runner, store = _open_then_mark(cfg, _no_tp_strategy(), [2.0, 2.5])   # +100% then +150%
    pos = next(iter(runner._positions.values()))
    assert abs(pos.remaining - 0.5) < 1e-9                   # half banked, half still riding
    assert pos.realized_usd > 0                              # the half is locked in
    assert store.count_open_positions("trailer") == 1        # still open (didn't fully exit)


def test_secure_profit_floor_does_not_double_sell_runner():
    """runner already sells 50% at +100% and holds 50% for +300% — the floor must NOT sell
    that held half again (no double-sell)."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    runner, _ = _open_then_mark(cfg, _runner_strategy(), [2.0])           # +100%
    pos = next(iter(runner._positions.values()))
    assert pos.rungs_filled[0] is True                       # rung1 fired
    assert abs(pos.remaining - 0.5) < 1e-9                   # exactly half kept for +300%, not 0


def test_secure_profit_floor_disabled_when_gain_pct_zero():
    """Setting risk.secure_profit_gain_pct = 0 restores pure exit-style behavior."""
    cfg = AppConfig.load()
    cfg.capital.ceiling_usd = 100.0
    cfg.risk.secure_profit_gain_pct = 0.0
    runner, _ = _open_then_mark(cfg, _no_tp_strategy(), [2.0])            # +100%, floor OFF
    pos = next(iter(runner._positions.values()))
    assert abs(pos.remaining - 1.0) < 1e-9                   # nothing sold — rides fully


def test_hard_stop_closes_loser():
    cfg = get_config()
    cfg.capital.ceiling_usd = 100.0
    store = Store.memory()
    cost = CostModel.from_config(cfg.costs, 150.0)
    good = Candidate(address="DUMP", price_usd=1.0, liquidity_usd=1e9,
                     features={"market_cap_usd": 100_000, "bundler_pct": 0.0, "is_honeypot": False})
    price = ScriptedPrice({"DUMP": [0.6]})   # -40% -> below the 25% stop
    runner = CompetitionRunner(store, cfg, [_strategy()], cost, FakeDiscovery([good]), price,
                               clock=lambda: 1_000_000.0)

    async def go():
        await runner.cycle()   # open
        await runner.cycle()   # mark 0.6 -> stop
    asyncio.run(go())

    closed = store.closed_trades("test_mom")
    assert len(closed) == 1
    assert closed[0]["exit_reason"] == "stop"
    assert closed[0]["net_pnl_usd"] < 0
