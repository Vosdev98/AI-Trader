"""Live paper runner: convergence signal -> open position -> settle via klines."""

from __future__ import annotations

import asyncio

from aitrader.config import AppConfig
from aitrader.db.store import Store
from aitrader.gmgn import models as m
from aitrader.gmgn.client import GmgnError
from aitrader.ingest.rugradar import ConvergenceSignal
from aitrader.paper.costs import CostModel
from aitrader.paper.live_runner import CycleSummary, LivePaperRunner
from aitrader.strategy.config import Entry, Exit, Position, StrategyConfig, TakeProfitRung

NAME = "rugradar_convergence"


class FakeBridge:
    """Returns its signals once (first call), then nothing — mimics cursor advance."""

    def __init__(self, signals: list[ConvergenceSignal]) -> None:
        self._signals = signals
        self.calls = 0

    def is_available(self) -> bool:
        return True

    async def convergence_since(self, after_iso: str, *, after_id: str = "",
                                min_wallets: int = 2, limit: int = 200):
        self.calls += 1
        if self.calls > 1:
            return []
        return [s for s in self._signals if s.tracked_wallets >= min_wallets]

    async def aclose(self) -> None:
        pass


class CursorBridge:
    """Honours the (alerted_at, id) keyset cursor + page limit, like the real bridge."""

    def __init__(self, signals: list[ConvergenceSignal]) -> None:
        self._signals = sorted(signals, key=lambda s: (s.alerted_at_iso, s.event_id))
        self.calls = 0

    async def convergence_since(self, after_iso: str, *, after_id: str = "",
                                min_wallets: int = 2, limit: int = 200):
        self.calls += 1
        out = [
            s for s in self._signals
            if s.tracked_wallets >= min_wallets
            and (s.alerted_at_iso, s.event_id) > (after_iso, after_id)
        ]
        return out[:limit]

    async def aclose(self) -> None:
        pass


class FakeClient:
    def __init__(self, candles: list[m.Candle], liquidity: float = 50000.0, price: float = 1.0) -> None:
        self._candles = candles
        self._liquidity = liquidity
        self._price = price

    async def token_overview(self, address: str) -> m.TokenOverview:
        return m.TokenOverview(address=address, price_usd=self._price, liquidity_usd=self._liquidity)

    async def kline(self, address: str, interval: str = "1m", limit: int = 200) -> m.Kline:
        return m.Kline(address=address, candles=self._candles)


class FailOverviewClient:
    """token_overview always fails (GMGN down/blocked); klines return nothing."""

    async def token_overview(self, address: str) -> m.TokenOverview:
        raise GmgnError("overview unavailable")

    async def kline(self, address: str, interval: str = "1m", limit: int = 200) -> m.Kline:
        return m.Kline(address=address, candles=[])


def _strategy(min_mc=50000, max_mc=150000) -> StrategyConfig:
    return StrategyConfig(
        name=NAME,
        entry=Entry(trigger="rugradar_convergence", min_wallets=2,
                    min_market_cap_usd=min_mc, max_market_cap_usd=max_mc),
        exit=Exit(stop_loss_pct=0.5, time_exit_minutes=360,
                  take_profit_ladder=[TakeProfitRung(gain_pct=1.0, sell_pct=1.0)]),
        position=Position(size_pct=0.10),
    )


def _signal(token="WIN", mc=100000.0, wallets=5, alerted="2026-06-24T21:40:49+00:00",
            fire=100, eid=None, price=1.0) -> ConvergenceSignal:
    return ConvergenceSignal(
        token_address=token, symbol=token, tier="strong", tracked_wallets=wallets,
        mc_at_alert=mc, price_at_alert=price,
        alerted_at_iso=alerted, fire_ts=fire, event_id=eid or f"{token}:strong",
    )


def _winner_candles() -> list[m.Candle]:
    return [
        m.Candle(time=160, open=1.0, high=1.0, low=1.0, close=1.0),
        m.Candle(time=170, open=1.0, high=2.5, low=1.0, close=2.4),  # +100% -> TP fires
    ]


def test_live_runner_retires_at_goal():
    """The live convergence runner also turns OFF at goal: once its book reaches target
    it opens no new positions, even with a valid signal waiting."""
    store = Store.memory()
    cfg = AppConfig()
    cfg.capital.ceiling_usd = 50.0
    cfg.capital.target_usd = 70.0        # +$20 realized to retire
    cost = CostModel.from_config(cfg.costs, sol_price_usd=150.0)
    # Bank a +$25 winner -> book $75 >= $70 target -> retired.
    store.conn.execute(
        "INSERT INTO trades (config_name, address, mode, status, net_pnl_usd, exit_ts, size_usd) "
        "VALUES (?, 'OLD', 'paper', 'closed', 25.0, 1, 10)", (NAME,))
    store.conn.commit()

    runner = LivePaperRunner(store, cfg, _strategy(), cost,
                             FakeClient(_winner_candles()), FakeBridge([_signal()]))
    summary = CycleSummary()
    asyncio.run(runner.ingest_new_signals(summary, now=300.0))

    assert summary.retired == 1
    assert summary.opened == 0
    assert store.count_open_positions(NAME) == 0     # the waiting signal was NOT opened


def test_live_runner_stops_when_out_of_money():
    """The live convergence runner also turns OFF when out of money: a book at/below the
    bust floor opens no new positions, even with a valid signal waiting."""
    store = Store.memory()
    cfg = AppConfig()
    cfg.capital.ceiling_usd = 50.0
    cfg.capital.bust_floor_usd = 20.0        # busted once book <= $20 (realized <= -$30)
    cost = CostModel.from_config(cfg.costs, sol_price_usd=150.0)
    # A -$40 realized loss -> book $10 <= $20 -> busted.
    store.conn.execute(
        "INSERT INTO trades (config_name, address, mode, status, net_pnl_usd, exit_ts, size_usd) "
        "VALUES (?, 'OLD', 'paper', 'closed', -40.0, 1, 10)", (NAME,))
    store.conn.commit()

    runner = LivePaperRunner(store, cfg, _strategy(), cost,
                             FakeClient(_winner_candles()), FakeBridge([_signal()]))
    summary = CycleSummary()
    asyncio.run(runner.ingest_new_signals(summary, now=300.0))

    assert summary.busted == 1
    assert summary.opened == 0
    assert store.count_open_positions(NAME) == 0


def test_convergence_entry_opens_and_settles_as_tp_winner():
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, sol_price_usd=150.0)
    runner = LivePaperRunner(store, cfg, _strategy(), cost,
                             FakeClient(_winner_candles()), FakeBridge([_signal()]))

    summary = asyncio.run(runner.cycle(now=300.0))

    assert summary.opened == 1
    assert summary.settled == 1
    assert store.count_open_positions(NAME) == 0
    closed = store.closed_trades(NAME)
    assert len(closed) == 1
    assert closed[0]["exit_reason"] == "tp"
    assert closed[0]["net_pnl_usd"] > 0           # 2x exit clears costs
    assert closed[0]["liquidity_usd"] == 50000.0  # entry liquidity snapshotted


def test_mc_band_filter_skips_out_of_band_signal():
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    # MC $20k is below the $50k floor -> skipped, no position.
    runner = LivePaperRunner(store, cfg, _strategy(), cost,
                             FakeClient(_winner_candles()), FakeBridge([_signal(mc=20000.0)]))

    summary = asyncio.run(runner.cycle(now=300.0))

    assert summary.opened == 0
    assert summary.skipped == 1
    assert store.count_open_positions(NAME) == 0


def test_no_duplicate_entry_for_open_token():
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    # A position is already open for WIN; an inbound signal for it must not re-open.
    store.open_position(config_name=NAME, address="WIN", signal_ts=100.0,
                        entry_price=1.0, size_usd=5.0, liquidity_usd=50000.0, stop_price=0.5)
    runner = LivePaperRunner(store, cfg, _strategy(), cost,
                             FakeClient([]), FakeBridge([_signal()]))

    summary = CycleSummary()
    asyncio.run(runner.ingest_new_signals(summary, now=300.0))

    assert summary.opened == 0
    assert summary.skipped == 1
    assert store.count_open_positions(NAME) == 1


def test_capped_signal_is_not_dropped_and_reappears_when_a_slot_frees():
    """#1: at the concurrency cap the signal is held, not silently lost to the cursor."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    sig = _signal(token="WIN", mc=100000.0)
    runner = LivePaperRunner(store, cfg, _strategy(), cost,
                             FakeClient(_winner_candles()), CursorBridge([sig]))
    store.set_meta(runner._cursor_key, "2026-06-24T00:00:00+00:00")
    # Fill all 3 concurrency slots.
    for i in range(3):
        store.open_position(config_name=NAME, address=f"D{i}", signal_ts=float(i),
                            entry_price=1.0, size_usd=5.0, liquidity_usd=0.0, stop_price=0.65)

    s1 = CycleSummary()
    asyncio.run(runner.ingest_new_signals(s1, now=300.0))
    assert s1.opened == 0
    assert not store.has_open_position(NAME, "WIN")
    # Cursor must NOT have advanced past the capped signal.
    assert store.get_meta(runner._cursor_key) == "2026-06-24T00:00:00+00:00"

    # Free a slot; the previously-capped signal must now be reconsidered and taken.
    freed = store.open_positions(NAME)[0]["id"]
    store.abandon_position(freed)
    s2 = CycleSummary()
    asyncio.run(runner.ingest_new_signals(s2, now=400.0))
    assert s2.opened == 1
    assert store.has_open_position(NAME, "WIN")
    assert store.get_meta(runner._cursor_key) == sig.alerted_at_iso


def test_empty_cold_start_cycle_does_not_persist_cursor():
    """#5: an idle bot must keep a sliding window, not freeze its cold-start anchor."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    runner = LivePaperRunner(store, cfg, _strategy(), cost, FakeClient([]), CursorBridge([]))

    asyncio.run(runner.ingest_new_signals(CycleSummary(), now=300.0))

    assert store.get_meta(runner._cursor_key) is None
    assert store.get_meta(runner._cursor_id_key) is None


def test_pages_through_until_short_page():
    """#3: more than one page of new events is fully ingested, not truncated at the limit."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    sigs = [_signal(token=f"T{i}", alerted=f"2026-06-24T21:4{i}:00+00:00", fire=100 + i) for i in range(3)]
    bridge = CursorBridge(sigs)
    runner = LivePaperRunner(store, cfg, _strategy(), cost, FakeClient(_winner_candles()), bridge)
    runner._page_limit = 2
    store.set_meta(runner._cursor_key, "2026-06-24T00:00:00+00:00")

    summary = CycleSummary()
    asyncio.run(runner.ingest_new_signals(summary, now=300.0))

    assert summary.opened == 3
    assert bridge.calls == 2  # page of 2, then page of 1 (< limit) -> stop
    assert store.count_open_positions(NAME) == 3


def test_missing_price_is_rejected_by_risk_gate():
    """#6/#10: an entry with no price (-> stop 0) is rejected by approve_entry, not admitted."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    sig = _signal(token="NOPX", mc=100000.0, price=None)  # overview fails + no alert price
    runner = LivePaperRunner(store, cfg, _strategy(), cost, FailOverviewClient(), CursorBridge([sig]))
    store.set_meta(runner._cursor_key, "2026-06-24T00:00:00+00:00")

    summary = CycleSummary()
    asyncio.run(runner.ingest_new_signals(summary, now=300.0))

    assert summary.opened == 0
    assert summary.skipped == 1
    assert store.count_open_positions(NAME) == 0
    assert any("risk" in e for e in summary.errors)


def test_overview_failure_still_opens_using_alert_price():
    """Regression guard: a blocked/failed GMGN overview must NOT drop a signal that carries its
    own alert price. Entry price comes from the event; the overview only enriches liquidity."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    sig = _signal(token="ALRT", mc=100000.0, price=0.5)  # has price_at_alert
    runner = LivePaperRunner(store, cfg, _strategy(), cost, FailOverviewClient(), CursorBridge([sig]))
    store.set_meta(runner._cursor_key, "2026-06-24T00:00:00+00:00")

    summary = CycleSummary()
    asyncio.run(runner.ingest_new_signals(summary, now=300.0))

    assert summary.opened == 1
    assert store.has_open_position(NAME, "ALRT")
    pos = store.open_positions(NAME)[0]
    assert pos["entry_price"] == 0.5     # alert price used despite the overview failure
    assert pos["liquidity_usd"] == 0.0   # overview failed -> no liquidity enrichment
    # And the cursor advanced past it (a taken signal is a permanent disposition).
    assert store.get_meta(runner._cursor_key) == sig.alerted_at_iso


def test_settle_abandons_unpriceable_position_past_maturity():
    """A position whose klines yield only non-positive prices is abandoned (slot freed), not pinned."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    bad_candles = [m.Candle(time=160, open=0.0, high=0.0, low=0.0, close=0.0)]
    runner = LivePaperRunner(store, cfg, _strategy(), cost, FakeClient(bad_candles), FakeBridge([]))
    tid = store.open_position(config_name=NAME, address="ZERO", signal_ts=100.0,
                              entry_price=1.0, size_usd=5.0, liquidity_usd=0.0, stop_price=0.65)

    summary = CycleSummary()
    asyncio.run(runner.settle_open(summary, now=70000.0))  # well past mature_after * 3

    assert summary.settled == 1
    assert store.count_open_positions(NAME) == 0
    row = store.conn.execute("SELECT status FROM trades WHERE id=?", (tid,)).fetchone()
    assert row["status"] == "abandoned"


def test_close_rewrites_entry_price_to_entry_mid():
    """#8: a settled live row stores entry_mid in entry_price, consistent with the batch path."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    # Overview price (9.0) differs from the candle-open at fill (1.0).
    client = FakeClient(_winner_candles(), liquidity=50000.0, price=9.0)
    runner = LivePaperRunner(store, cfg, _strategy(), cost, client, FakeBridge([_signal()]))

    asyncio.run(runner.cycle(now=300.0))

    closed = store.closed_trades(NAME)
    assert len(closed) == 1
    assert closed[0]["entry_price"] == 1.0  # entry_mid (candle open at fill), not the 9.0 snapshot


def test_abandoned_position_is_excluded_from_expectancy():
    """#2: a no-data abandonment is 'abandoned', not a phantom $0 closed trade."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    runner = LivePaperRunner(store, cfg, _strategy(), cost, FakeClient([]), FakeBridge([]))
    tid = store.open_position(config_name=NAME, address="DEAD", signal_ts=100.0,
                              entry_price=1.0, size_usd=5.0, liquidity_usd=0.0, stop_price=0.65)

    summary = CycleSummary()
    asyncio.run(runner.settle_open(summary, now=70000.0))  # well past mature_after * 3

    assert summary.settled == 1
    assert store.count_open_positions(NAME) == 0
    assert store.closed_trades(NAME) == []  # abandoned rows never enter the expectancy population
    row = store.conn.execute("SELECT status, exit_reason FROM trades WHERE id=?", (tid,)).fetchone()
    assert row["status"] == "abandoned"
    assert row["exit_reason"] == "no_data"


def test_already_handled_event_is_not_reopened_on_replay():
    """#11: a replayed batch must not re-open an event we already traded (even if now closed)."""
    store = Store.memory()
    cfg = AppConfig()
    cost = CostModel.from_config(cfg.costs, 150.0)
    tid = store.open_position(config_name=NAME, address="WIN", signal_ts=100.0,
                              entry_price=1.0, size_usd=5.0, liquidity_usd=0.0, stop_price=0.65)
    store.abandon_position(tid)  # no longer 'open', but the event WAS handled
    assert not store.has_open_position(NAME, "WIN")
    runner = LivePaperRunner(store, cfg, _strategy(), cost,
                             FakeClient(_winner_candles()), FakeBridge([_signal(fire=100)]))

    summary = CycleSummary()
    asyncio.run(runner.ingest_new_signals(summary, now=300.0))

    assert summary.opened == 0
    assert summary.skipped == 1
    n = store.conn.execute("SELECT COUNT(*) AS n FROM trades WHERE address='WIN'").fetchone()["n"]
    assert n == 1  # no duplicate
