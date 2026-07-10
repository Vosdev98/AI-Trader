"""Live paper-trading loop driven by Rug Radar's convergence signals.

Model: **capture entry in real time, settle via GMGN klines as they mature.**
This reuses the proven, realistic :func:`paper.engine.simulate_trade` (latency,
slippage, fees, exit ladder) verbatim — the only new parts are reading live
signals (Supabase bridge), an open-positions ledger (the ``trades`` table's
``status='open'`` rows), and the orchestration here.

Each cycle:
  1. ingest_new_signals — pull convergence events newer than our cursor; for each
     fresh token (MC-banded, deduped, under the concurrency cap) record an OPEN
     position and snapshot its entry liquidity (one GMGN call).
  2. settle_open — for each open position whose forward window has matured, pull
     GMGN klines from entry and run simulate_trade; close it once the result is
     terminal (a stop/sm/tp-100% fired, or the full hold elapsed).

No Solana Tracker anywhere — this runs entirely on GMGN, unaffected by the ST cap.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ..config import AppConfig
from ..db.store import Store
from ..gmgn.client import GmgnClient, GmgnError
from ..ingest.rugradar import RugRadarBridge
from ..risk.manager import RiskManager
from ..strategy.config import StrategyConfig
from ..strategy.exits import Candle
from .costs import CostModel
from .engine import simulate_trade


@dataclass
class CycleSummary:
    opened: int = 0
    settled: int = 0
    skipped: int = 0
    retired: int = 0        # strategy hit its goal this cycle -> opened nothing new
    busted: int = 0         # strategy out of money this cycle -> opened nothing new
    open_now: int = 0
    errors: list[str] = field(default_factory=list)


class LivePaperRunner:
    def __init__(
        self,
        store: Store,
        config: AppConfig,
        strategy: StrategyConfig,
        cost: CostModel,
        client: GmgnClient,
        bridge: RugRadarBridge,
        risk: RiskManager | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.strategy = strategy
        self.cost = cost
        self.client = client
        self.bridge = bridge
        self.risk = risk or RiskManager(config)
        self._cursor_key = f"cursor:{strategy.name}"
        self._cursor_id_key = f"cursor_id:{strategy.name}"
        self._page_limit = 200  # PostgREST page size; paged through until a short page

    # --- sizing / timing -----------------------------------------------------
    def _equity(self) -> float:
        """Current wallet equity = starting bankroll + realized PnL."""
        return self.config.capital.ceiling_usd + self.store.realized_pnl(self.strategy.name)

    def _size_usd(self) -> float:
        """Cash-constrained: size_pct of CURRENT equity, capped by free cash (equity minus
        capital already tied up in open positions) and the risk manager's per-position cap.
        Each book is a real wallet — it can't deploy money it doesn't have."""
        equity = self._equity()
        free_cash = equity - self.store.committed_capital(self.strategy.name)
        desired = equity * self.strategy.position.size_pct
        return max(0.0, min(desired, free_cash, self.risk.max_position_usd(equity)))

    def _latency(self) -> float:
        c = self.config.costs
        return (c.latency_seconds_min + c.latency_seconds_max) / 2.0

    def _settle_after_seconds(self) -> float:
        # Wait at least the full intended hold so the kline window covers the trade.
        cfg_min = self.config.rugradar.settle_after_minutes
        hold = self.strategy.exit.time_exit_minutes or 0
        return max(cfg_min, hold) * 60.0

    def _cursor(self) -> tuple[str, str]:
        """The composite ``(alerted_at, id)`` keyset cursor — the processed high-water mark."""
        cur = self.store.get_meta(self._cursor_key)
        if cur:
            return cur, (self.store.get_meta(self._cursor_id_key) or "")
        # Cold start: look back a bounded window so we don't replay all history. We do NOT
        # persist this until a real signal advances it (see ingest), so an idle bot keeps a
        # sliding recent window instead of freezing on its first empty cycle.
        from datetime import datetime, timedelta, timezone
        start = datetime.now(timezone.utc) - timedelta(hours=self.config.rugradar.lookback_hours)
        return start.isoformat(), ""

    # --- ingest --------------------------------------------------------------
    async def ingest_new_signals(self, summary: CycleSummary, now: float | None = None) -> None:
        entry = self.strategy.entry
        name = self.strategy.name
        # Turn OFF at goal: once this book reaches target, open no new positions. Its
        # already-open positions still settle via settle_open (open money isn't abandoned).
        # Same latch the momentum competition uses (Store.at_goal high-water).
        if self.store.at_goal(name, self.config.capital.ceiling_usd, self.config.capital.target_usd):
            summary.retired += 1
            return
        # ...or once it runs out of money (Store.is_busted, current book vs floor).
        if self.store.is_busted(name, self.config.capital.ceiling_usd, self.config.capital.bust_floor_usd):
            summary.busted += 1
            return
        cap = self.risk.max_concurrent
        capital = self._equity()          # risk gate scales with the CURRENT wallet, not the start
        limit = self._page_limit
        after_iso, after_id = self._cursor()
        start = (after_iso, after_id)
        capped = False

        while not capped:
            signals = await self.bridge.convergence_since(
                after_iso, after_id=after_id, min_wallets=entry.min_wallets, limit=limit
            )
            if not signals:
                break
            for s in signals:
                # The concurrency cap is TRANSIENT (slots free as positions settle), so we
                # stop here WITHOUT advancing the cursor past this signal — it is reconsidered
                # next cycle. Advancing past it would silently drop it forever.
                if self.store.count_open_positions(name) >= cap:
                    capped = True
                    break
                # From here every disposition is permanent (taken, MC-rejected, duplicate),
                # so it is safe to advance the cursor past this signal.
                after_iso, after_id = s.alerted_at_iso, s.event_id
                mc = s.mc_at_alert
                if entry.min_market_cap_usd is not None and not (mc and mc >= entry.min_market_cap_usd):
                    summary.skipped += 1
                    continue
                if entry.max_market_cap_usd is not None and mc is not None and mc > entry.max_market_cap_usd:
                    summary.skipped += 1
                    continue
                # Dedup on token (one open position per token) AND on the exact event, so a
                # replayed batch never re-opens an event we already handled (even if closed).
                if (self.store.has_open_position(name, s.token_address)
                        or self.store.has_position_for_signal(name, s.token_address, s.fire_ts)):
                    summary.skipped += 1
                    continue
                # Entry price comes from the event itself (price_at_alert is present for any
                # well-formed signal); the GMGN overview only ENRICHES it with entry liquidity
                # and a fresher open-time price. So a transient/blocked overview never drops a
                # priceable signal — only a genuinely price-less event is rejected below.
                liquidity = None
                entry_price = s.price_at_alert
                try:
                    ov = await self.client.token_overview(s.token_address)
                    liquidity = ov.liquidity_usd
                    if ov.price_usd:
                        entry_price = ov.price_usd
                except GmgnError as exc:
                    summary.errors.append(f"overview {s.token_address[:6]}: {exc}")
                size_usd = self._size_usd()
                if size_usd < self.config.capital.min_trade_usd:   # wallet has no deployable cash
                    summary.skipped += 1
                    continue
                stop_price = (entry_price or 0.0) * (1 - self.strategy.exit.stop_loss_pct)
                # Same hardcoded risk gate the live executor enforces — mandatory stop-loss,
                # size ceiling, concurrency, kill switches. No entry bypasses it (this rejects
                # the entry_price=None / stop=0 case rather than admitting a stop-less position).
                decision = self.risk.approve_entry(
                    size_usd=size_usd, capital_usd=capital,
                    concurrent=self.store.count_open_positions(name),
                    stop_price=stop_price or None, entry_price=entry_price, now=now,
                )
                if not decision.allowed:
                    summary.skipped += 1
                    summary.errors.append(f"risk {s.token_address[:6]}: {'; '.join(decision.reasons)}")
                    continue
                self.store.upsert_token(s.token_address, chain=self.config.chain, symbol=s.symbol)
                self.store.open_position(
                    config_name=name,
                    address=s.token_address,
                    signal_ts=s.fire_ts,
                    entry_price=entry_price,
                    size_usd=size_usd,
                    liquidity_usd=liquidity or 0.0,
                    stop_price=stop_price,
                    now=now,
                )
                summary.opened += 1
            if len(signals) < limit:
                break  # last page drained

        # Persist only if the cursor actually advanced past a processed signal. On an empty
        # (or fully-capped-from-the-start) cycle it stays put, so the cold-start window slides.
        if (after_iso, after_id) != start:
            self.store.set_meta(self._cursor_key, after_iso)
            self.store.set_meta(self._cursor_id_key, after_id)

    # --- settle --------------------------------------------------------------
    async def settle_open(self, summary: CycleSummary, now: float | None = None) -> None:
        ts_now = time.time() if now is None else now
        latency = self._latency()
        # The modeled time-exit fires at fill_ts (= signal_ts + latency) + hold, so maturity
        # must include the latency — otherwise a full-hold position is closed a hair early and
        # mislabelled 'end' instead of 'time'.
        mature_after = latency + self._settle_after_seconds()
        rr = self.config.rugradar
        for pos in self.store.open_positions(self.strategy.name):
            signal_ts = pos["signal_ts"]
            if signal_ts is None:
                continue
            elapsed = ts_now - float(signal_ts)
            try:
                kline = await self.client.kline(pos["address"], interval=rr.kline_interval, limit=rr.kline_limit)
            except GmgnError as exc:
                summary.errors.append(f"kline {pos['address'][:6]}: {exc}")
                continue
            candles = [
                Candle(time=c.time, open=c.open, high=c.high, low=c.low, close=c.close)
                for c in kline.candles
                if c.time >= float(signal_ts)
            ]
            if not candles:
                # No forward data yet. Abandon as flat only if we've waited far too long.
                if elapsed > mature_after * 3:
                    self.store.abandon_position(pos["id"])
                    summary.settled += 1
                continue
            result = simulate_trade(
                self.strategy,
                address=pos["address"],
                signal_ts=float(signal_ts),
                candles=candles,
                liquidity_usd=float(pos["liquidity_usd"] or 0.0),
                cost=self.cost,
                size_usd=float(pos["size_usd"] or 0.0),
                latency_seconds=latency,
            )
            if result is None:
                # Unpriceable candles (e.g. all non-positive OHLC). Don't let it pin a slot
                # forever — abandon once we're well past the maturity window.
                if elapsed > mature_after * 3:
                    self.store.abandon_position(pos["id"])
                    summary.settled += 1
                continue
            # Terminal if a stop/sm/full-TP fired, or the modeled hold window has fully elapsed.
            terminal = result.exit_reason != "end" or elapsed >= mature_after
            if terminal:
                self.store.close_position(pos["id"], result)
                summary.settled += 1

    # --- orchestration -------------------------------------------------------
    async def cycle(self, now: float | None = None) -> CycleSummary:
        summary = CycleSummary()
        try:
            await self.ingest_new_signals(summary, now=now)
        except Exception as exc:  # noqa: BLE001 - one bad cycle must not kill the loop
            summary.errors.append(f"ingest: {exc}")
        try:
            await self.settle_open(summary, now=now)
        except Exception as exc:  # noqa: BLE001
            summary.errors.append(f"settle: {exc}")
        summary.open_now = self.store.count_open_positions(self.strategy.name)
        return summary

    async def run(
        self,
        *,
        should_continue: Callable[[], bool] = lambda: True,
        on_summary: Callable[[CycleSummary], None] | None = None,
        max_cycles: int | None = None,
        sleeper: Callable[[float], "asyncio.Future"] | None = None,
    ) -> None:
        sleep = sleeper or asyncio.sleep
        interval = self.config.rugradar.poll_seconds
        cycles = 0
        while should_continue():
            summary = await self.cycle()
            if on_summary:
                on_summary(summary)
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            await sleep(interval)
