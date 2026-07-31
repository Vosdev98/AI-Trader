"""Live paper-trading COMPETITION — many strategies, one shared discovery feed.

Each strategy keeps its own paper book (rows in the ``trades`` table); they are
ranked head-to-head on the expectancy leaderboard. This is the loop the dashboard
"Start Bots" button runs in the background.

Design:
  - Providers are injected (``DiscoveryProvider`` finds candidates, ``PriceProvider``
    marks open positions), so the whole loop is unit-testable with fakes — no network.
  - Fills use the realistic :class:`~aitrader.paper.costs.CostModel` (slippage + per-side
    fee + DJ's real priority/Jito flat cost on every tx).
  - Exits are evaluated INCREMENTALLY as prices arrive each cycle (hard stop, trailing
    stop from the high-water mark, take-profit ladder, time cap) — a live bot marks its
    book cycle by cycle, unlike the batch forward-candle simulate_trade.
  - Every entry passes the same non-bypassable RiskManager gate the live executor uses.

Restart note: per-position incremental state (high-water, filled rungs) is in-memory;
on a mid-trade restart a position is re-seeded from its ledger row and re-marked from
the current price (conservative — it just loses the interim high-water).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..config import AppConfig
from ..db.store import Store
from ..risk.manager import RiskManager
from ..strategy.config import StrategyConfig
from ..strategy.filters import evaluate as eval_filters
from .costs import CostModel


@dataclass
class Candidate:
    """A discovered token, ready for entry evaluation. ``features`` carries the
    snapshot keys the filters/entry gates read (market_cap_usd, top_10_holder_pct,
    bundler_pct, sniper_pct, bot_degen_pct, dex_paid, migrated, age_hours,
    kol_count, smart_wallets, price_change_5m, buy_share, swaps, is_honeypot, ...)."""
    address: str
    price_usd: float
    features: dict[str, Any] = field(default_factory=dict)
    symbol: str | None = None
    name: str | None = None
    liquidity_usd: float = 0.0


class DiscoveryProvider(Protocol):
    async def candidates(self) -> list[Candidate]: ...


class PriceProvider(Protocol):
    async def price(self, address: str) -> float | None: ...


@dataclass
class _Sell:
    price: float
    reason: str


@dataclass
class _Result:
    """TradeResult-like shape consumed by Store.close_position."""
    entry_mid: float
    entry_fill_price: float
    exit_ts: float
    exit_reason: str
    gross_pnl_usd: float
    fees_usd: float
    net_pnl_usd: float
    hold_seconds: float
    exits: list[_Sell]


@dataclass
class _Pos:
    trade_id: int
    strategy: str
    address: str
    entry_ts: float
    entry_mid: float
    entry_fill: float
    tokens: float
    tokens_mid: float
    size_usd: float
    liquidity_usd: float
    stop_price: float
    high_water: float
    rungs_filled: list[bool]
    remaining: float          # fraction of original still held (1.0 -> 0.0)
    cost_basis_out: float     # size + buy fee + buy priority (what we paid to enter)
    realized_usd: float = 0.0 # net proceeds banked from sells so far
    gross_proceeds: float = 0.0
    fees_usd: float = 0.0
    last_reason: str = "end"
    last_price: float = 0.0
    last_mark: float = 0.0     # most recent mark price (mid) — powers the live trade tape


@dataclass
class CycleSummary:
    opened: int = 0
    closed: int = 0
    marked: int = 0
    skipped: int = 0
    candidates: int = 0     # coins discovery returned this cycle
    filtered: int = 0       # candidate/strategy pairs rejected by filters/entry gates
    retired: int = 0        # strategies skipped this cycle because they hit their goal
    busted: int = 0         # strategies skipped this cycle because they ran out of money
    open_now: int = 0
    errors: list[str] = field(default_factory=list)


class CompetitionRunner:
    def __init__(
        self,
        store: Store,
        config: AppConfig,
        strategies: list[StrategyConfig],
        cost: CostModel,
        discovery: DiscoveryProvider,
        price: PriceProvider,
        *,
        risk: RiskManager | None = None,
        clock: Callable[[], float] = time.time,
        on_close: Callable[[], None] | None = None,
        reentry_cooldown_seconds: float = 3600.0,
        gmgn_price: Any = None,
    ) -> None:
        self.store = store
        self.config = config
        self.strategies = strategies
        self.cost = cost
        self.discovery = discovery
        self.price = price
        self.risk = risk or RiskManager(config)
        self._clock = clock
        self._on_close = on_close
        self._cooldown = reentry_cooldown_seconds
        self._positions: dict[int, _Pos] = {}
        # GMGN price fallback for coins DexScreener can't price yet (fresh migrations).
        self.gmgn_price = gmgn_price
        self._gmgn_cache: dict[str, tuple[float, float]] = {}   # addr -> (price, ts)
        self._unlisted: list[str] = []                          # open addrs DexScreener missed last mark
        self._gmgn_cursor = 0
        self._gmgn_task: Any = None
        self._gmgn_ttl = 150.0

    # --- sizing (true cash-constrained — each book is a real wallet) ---------
    def _equity(self, strat: StrategyConfig) -> float:
        """Current book equity = starting wallet + realized PnL (open positions counted at
        entry cost). This is the bankroll size_pct is taken from — so a winning book
        compounds into bigger bets and a losing one shrinks."""
        return self.config.capital.ceiling_usd + self.store.realized_pnl(strat.name)

    def _size_usd(self, strat: StrategyConfig, equity: float, free_cash: float) -> float:
        """size_pct of CURRENT equity, but never more than the free cash actually available
        (equity minus what's already tied up in open positions). You can't spend a wallet
        you don't have — this is what makes each book behave like a real wallet."""
        desired = max(0.0, equity * strat.position.size_pct)
        return min(desired, max(0.0, free_cash))

    # --- entry gates ---------------------------------------------------------
    def _entry_ok(self, strat: StrategyConfig, snap: dict[str, Any]) -> bool:
        e = strat.entry
        mc = snap.get("market_cap_usd")
        if e.min_market_cap_usd is not None and not (mc and mc >= e.min_market_cap_usd):
            return False
        if e.max_market_cap_usd is not None and mc is not None and mc > e.max_market_cap_usd:
            return False
        # Momentum gates: when set, require the field present AND clearing the bar.
        if e.min_price_change_5m is not None:
            v = snap.get("price_change_5m")
            if v is None or v < e.min_price_change_5m:
                return False
        if e.min_buy_share is not None:
            v = snap.get("buy_share")
            if v is None or v < e.min_buy_share:
                return False
        if e.min_swaps is not None:
            v = snap.get("swaps")
            if v is None or v < e.min_swaps:
                return False
        return True

    # --- goal latch ----------------------------------------------------------
    def _at_goal(self, strat: StrategyConfig) -> bool:
        """True once this strategy's $100 book has EVER reached the target.

        Uses the realized high-water (``peak_realized_pnl``) so a strategy that banks
        its goal is retired for good and never turns back on if a later straggler
        closes at a loss. A retired strategy opens no new positions; its still-open
        positions continue to be marked and exit on their own rules (open money is
        never abandoned)."""
        return self.store.at_goal(strat.name, self.config.capital.ceiling_usd,
                                  self.config.capital.target_usd)

    def _busted(self, strat: StrategyConfig) -> bool:
        """True once this strategy's book has fallen to/below the bust floor (out of money).
        Opens no new positions while busted; its open positions still mark & exit and can
        lift the book back above the floor, at which point it resumes (see Store.is_busted)."""
        return self.store.is_busted(strat.name, self.config.capital.ceiling_usd,
                                    self.config.capital.bust_floor_usd)

    # --- open new entries ----------------------------------------------------
    async def open_entries(self, summary: CycleSummary, now: float) -> None:
        cands = await self.discovery.candidates()
        summary.candidates = len(cands)
        # Log EVERY candidate + its stats to the permanent scan corpus (for strategy mining).
        # Best-effort: a logging hiccup must never stop the loop from trading.
        if getattr(self.config.discovery, "log_scans", False) and cands:
            try:
                self.store.log_observations(cands, now=now)
            except Exception as exc:  # noqa: BLE001
                summary.errors.append(f"scanlog: {exc}")
        for strat in self.strategies:
            # Turn a strategy OFF once it hits its goal — no new entries.
            if self._at_goal(strat):
                summary.retired += 1
                continue
            # ...or once it runs out of money.
            if self._busted(strat):
                summary.busted += 1
                continue
            cap = strat.position.max_concurrent or self.risk.max_concurrent
            # Cash-constrained: this book is a real wallet. Size each entry off current
            # equity, and track the free cash left as we open within this cycle so we never
            # over-deploy. equity is fixed for the cycle (realized only moves on closes);
            # free_cash is decremented per open below.
            equity = self._equity(strat)
            free_cash = equity - self.store.committed_capital(strat.name)
            min_trade = self.config.capital.min_trade_usd
            for c in cands:
                if self.store.count_open_positions(strat.name) >= cap:
                    break
                if free_cash < min_trade:          # wallet fully deployed — out of cash this cycle
                    break
                if self.store.has_open_position(strat.name, c.address):
                    continue
                # Re-entry cooldown: don't re-buy a coin this strategy recently exited.
                if self.store.has_recent_trade(strat.name, c.address, now - self._cooldown):
                    continue
                snap = dict(c.features)
                if not eval_filters(strat.filters, snap).passed or not self._entry_ok(strat, snap):
                    summary.filtered += 1
                    continue
                # Resolve entry price: trending candidates carry it; fresh-launch
                # (trenches) candidates don't, so fetch it live only for the ones that
                # pass filters (keeps price-feed calls bounded).
                price = c.price_usd
                if not price or price <= 0:
                    try:
                        price = await self.price.price(c.address)
                    except Exception:  # noqa: BLE001
                        price = None
                if not price or price <= 0:
                    summary.skipped += 1
                    continue
                size = self._size_usd(strat, equity, free_cash)
                stop = price * (1 - strat.exit.stop_loss_pct)
                # Mandatory stop below entry. Size is bounded by the wallet's free cash, so
                # each strategy only ever risks money it actually has.
                if size < min_trade or stop <= 0 or stop >= price:
                    summary.skipped += 1
                    continue
                entry_fill = self.cost.buy_fill_price(price, size, c.liquidity_usd)
                tokens = size / entry_fill if entry_fill > 0 else 0.0
                if tokens <= 0:
                    continue
                buy_fee = self.cost.side_fee_usd(size)
                buy_prio = self.cost.priority_fee_usd()
                self.store.upsert_token(c.address, chain=self.config.chain, symbol=c.symbol, name=c.name)
                tid = self.store.open_position(
                    config_name=strat.name, address=c.address, signal_ts=now,
                    entry_price=price, size_usd=size, liquidity_usd=c.liquidity_usd,
                    stop_price=stop, now=now,
                )
                self._positions[tid] = _Pos(
                    trade_id=tid, strategy=strat.name, address=c.address, entry_ts=now,
                    entry_mid=price, entry_fill=entry_fill, tokens=tokens,
                    tokens_mid=size / price, size_usd=size, liquidity_usd=c.liquidity_usd,
                    stop_price=stop, high_water=price,
                    rungs_filled=[False] * len(strat.exit.take_profit_ladder),
                    remaining=1.0, cost_basis_out=size + buy_fee + buy_prio,
                    fees_usd=buy_fee + buy_prio,
                )
                free_cash -= size            # this cycle's remaining deployable cash
                summary.opened += 1

    # --- mark open positions & apply exits -----------------------------------
    def _bank(self, pos: _Pos, fraction: float, price: float, reason: str) -> None:
        """Sell ``fraction`` of the ORIGINAL position at ``price`` (mid), netting costs."""
        fraction = min(fraction, pos.remaining)
        if fraction <= 0:
            return
        tokens_sold = pos.tokens * fraction
        notional_at_mid = tokens_sold * price
        sell_fill = self.cost.sell_fill_price(price, notional_at_mid, pos.liquidity_usd)
        proceeds = tokens_sold * sell_fill
        sell_fee = self.cost.side_fee_usd(proceeds)
        prio = self.cost.priority_fee_usd()
        pos.realized_usd += proceeds - sell_fee - prio
        pos.gross_proceeds += (pos.tokens_mid * fraction) * price
        pos.fees_usd += sell_fee + prio
        pos.remaining -= fraction
        pos.last_reason = reason
        pos.last_price = sell_fill

    def _apply_exits(self, strat: StrategyConfig, pos: _Pos, price: float, now: float) -> None:
        ex = strat.exit
        pos.high_water = max(pos.high_water, price)
        # 1. Hard stop (risk first).
        if price <= pos.stop_price:
            self._bank(pos, pos.remaining, pos.stop_price, "stop")
            return
        # 2. Trailing stop from the high-water mark.
        if ex.trailing_stop_pct is not None and price <= pos.high_water * (1 - ex.trailing_stop_pct):
            self._bank(pos, pos.remaining, price, "trail")
            return
        # 3. Take-profit ladder (each rung fires once).
        rungs = sorted(enumerate(ex.take_profit_ladder), key=lambda kv: kv[1].gain_pct)
        for idx, rung in rungs:
            if pos.rungs_filled[idx]:
                continue
            if price >= pos.entry_mid * (1 + rung.gain_pct):
                self._bank(pos, rung.sell_pct, pos.entry_mid * (1 + rung.gain_pct), "tp")
                pos.rungs_filled[idx] = True
            if pos.remaining <= 1e-9:
                return
        # 3b. Global profit floor: by +secure_profit_gain_pct, ensure at least
        # secure_profit_bank_pct of the original is realized — sell DOWN to the keep level.
        # Applies to EVERY strategy on top of its own ladder, so even no-take-profit (trail)
        # configs lock in a win on a big runner instead of round-tripping. No double-sell: a
        # position already holding <= the keep level (e.g. runner, which keeps 50% for +300%)
        # is untouched. Set risk.secure_profit_gain_pct = 0 to disable.
        r = self.config.risk
        gp = getattr(r, "secure_profit_gain_pct", 0.0) or 0.0
        if gp > 0 and price >= pos.entry_mid * (1 + gp):
            keep = max(0.0, 1.0 - (getattr(r, "secure_profit_bank_pct", 0.0) or 0.0))
            if pos.remaining - keep > 1e-9:
                self._bank(pos, pos.remaining - keep, price, "secure")
            if pos.remaining <= 1e-9:
                return
        # 4. Time cap.
        if ex.time_exit_minutes is not None and now - pos.entry_ts >= ex.time_exit_minutes * 60.0:
            self._bank(pos, pos.remaining, price, "time")

    def _reseed(self, row: Any, strat: StrategyConfig) -> _Pos:
        """Rebuild in-memory state for an open ledger row we don't have (post-restart)."""
        entry = float(row["entry_price"] or 0.0) or 1e-9
        size = float(row["size_usd"] or 0.0)
        fill = self.cost.buy_fill_price(entry, size, float(row["liquidity_usd"] or 0.0))
        return _Pos(
            trade_id=row["id"], strategy=strat.name, address=row["address"],
            entry_ts=float(row["entry_ts"] or self._clock()), entry_mid=entry, entry_fill=fill,
            tokens=size / fill if fill > 0 else 0.0, tokens_mid=size / entry, size_usd=size,
            liquidity_usd=float(row["liquidity_usd"] or 0.0),
            stop_price=float(row["stop_price"] or entry * (1 - strat.exit.stop_loss_pct)),
            high_water=entry, rungs_filled=[False] * len(strat.exit.take_profit_ladder),
            remaining=1.0, cost_basis_out=size + self.cost.side_fee_usd(size) + self.cost.priority_fee_usd(),
            fees_usd=self.cost.side_fee_usd(size) + self.cost.priority_fee_usd(),
        )

    async def _fetch_marks(self, addrs: list[str], summary: CycleSummary) -> dict[str, float | None]:
        """Batch-price the given addresses via the price provider (DexScreener). One call for
        up to 30 addresses; degrades to per-address if the provider has no batch API."""
        prices: dict[str, float | None] = {}
        if not addrs:
            return prices
        batch = getattr(self.price, "prices", None)
        try:
            if batch is not None:
                prices = await batch(addrs)
            else:
                for a in addrs:
                    prices[a] = await self.price.price(a)
        except Exception as exc:  # noqa: BLE001 - one bad mark must not kill the loop
            summary.errors.append(f"price: {exc}")
        return prices

    def _settle(self, tid: int, pos: _Pos, now: float, summary: CycleSummary) -> None:
        """Write a fully-exited position to the ledger from its in-memory state."""
        net = pos.realized_usd - pos.cost_basis_out
        result = _Result(
            entry_mid=pos.entry_mid, entry_fill_price=pos.entry_fill, exit_ts=now,
            exit_reason=pos.last_reason, gross_pnl_usd=pos.gross_proceeds - pos.size_usd,
            fees_usd=pos.fees_usd, net_pnl_usd=net, hold_seconds=max(0.0, now - pos.entry_ts),
            exits=[_Sell(price=pos.last_price, reason=pos.last_reason)],
        )
        self.store.close_position(tid, result)
        self._positions.pop(tid, None)
        summary.closed += 1

    async def mark_and_exit(self, summary: CycleSummary, now: float) -> None:
        # Collect every open position, then price all UNIQUE addresses in ONE batched
        # fetch (DexScreener takes up to 30 tokens/call) so marking is cheap and fast no
        # matter how many positions are open — this is what lets exits be checked on a
        # tight interval without tripping the rate limit.
        open_rows = [(strat, row) for strat in self.strategies
                     for row in self.store.open_positions(strat.name)]
        addrs = list({row["address"] for _, row in open_rows})
        prices = await self._fetch_marks(addrs, summary)
        mispriced: set[str] = set()      # DS missing OR glitched -> keep the GMGN sweep on it
        for strat, row in open_rows:
            tid = row["id"]
            pos = self._positions.get(tid) or self._reseed(row, strat)
            self._positions[tid] = pos
            p = prices.get(pos.address)
            ds_ok = p is not None and p > 0 and self._sane_mark(pos, p)
            if ds_ok:
                mark = p                                       # trust DexScreener
            else:
                mispriced.add(pos.address)                     # DS missing/glitched -> GMGN sweeps it
                g = self._gmgn_cached_price(pos.address, now)  # ...and mark off its 2nd opinion now
                mark = g if (g is not None and g > 0 and self._sane_mark(pos, g)) else None
            if mark is None:
                continue                                       # no sane price this tick
            summary.marked += 1
            pos.last_mark = mark         # expose the current mark to the live tape
            self._apply_exits(strat, pos, mark, now)
            if pos.remaining <= 1e-9:
                self._settle(tid, pos, now, summary)
        # GMGN sweep targets: coins DexScreener didn't list OR priced implausibly this tick.
        self._unlisted = list({a for a in addrs if a not in prices} | mispriced)

    async def close_all(self, reason: str = "manual") -> int:
        """Force-close EVERY open position in the active run at its current price (a manual
        flatten). Uses live in-memory position state — reseeding any it lacks — so any
        partial fills already banked are preserved. Prices come from DexScreener, then the
        GMGN cache, then the last mark / entry as a floor. Returns the number closed.

        Must be called with the run loop stopped (the supervisor cancels it first) so it
        never races mark_and_exit over the same positions."""
        now = self._clock()
        summary = CycleSummary()
        open_rows = [(strat, row) for strat in self.strategies
                     for row in self.store.open_positions(strat.name)]
        prices = await self._fetch_marks(list({row["address"] for _, row in open_rows}), summary)
        for strat, row in open_rows:
            tid = row["id"]
            pos = self._positions.get(tid) or self._reseed(row, strat)
            self._positions[tid] = pos
            p = prices.get(pos.address)
            if not (p and p > 0 and self._sane_mark(pos, p)):
                p = (self._gmgn_cached_price(pos.address, now)
                     or (pos.last_mark if pos.last_mark > 0 else pos.entry_mid))
            self._bank(pos, pos.remaining, p, reason)          # sell everything still held
            self._settle(tid, pos, now, summary)
        if summary.closed and self._on_close:
            self._on_close()
        return summary.closed

    # --- mark sanity (glitch guard) ------------------------------------------
    def _sane_mark(self, pos: _Pos, price: float) -> bool:
        """Backstop against a glitched/wrong-pair feed price. Reject a mark more than
        mark_sanity_max_mult x the entry — such an UP spike would fake a huge unrealized
        gain or a bogus take-profit. DOWN moves are never clamped (a coin really can rug to
        ~0 and we must still stop out). This is a second line of defence behind the price
        provider's quote-token filter."""
        cap = self.config.polling.mark_sanity_max_mult
        return not (cap > 0 and pos.entry_mid > 0 and price > pos.entry_mid * cap)

    # --- GMGN price fallback (fresh coins DexScreener hasn't indexed) ---------
    def _gmgn_cached_price(self, addr: str, now: float) -> float | None:
        cp = self._gmgn_cache.get(addr)
        if cp and (now - cp[1]) <= self._gmgn_ttl:
            return cp[0]
        return None

    async def _refresh_gmgn(self, batch: int) -> None:
        """Sweep up to ``batch`` of the currently DexScreener-unlisted open positions,
        fetching each price via GMGN (sequentially — no burst) and caching it. Runs as a
        background task off the fast loop, so these slow subprocess calls never stall
        DexScreener marking. Rotates so all unlisted coins are covered over successive sweeps."""
        pool = list(self._unlisted)
        if not self.gmgn_price or not pool:
            return
        for _ in range(min(batch, len(pool))):
            self._gmgn_cursor = (self._gmgn_cursor + 1) % len(pool)
            addr = pool[self._gmgn_cursor]
            try:
                px = await self.gmgn_price.price(addr)
            except Exception:  # noqa: BLE001 - a bad fetch just leaves it uncached this sweep
                px = None
            if px and px > 0:
                self._gmgn_cache[addr] = (px, self._clock())

    # --- orchestration -------------------------------------------------------
    async def cycle(self) -> CycleSummary:
        now = self._clock()
        summary = CycleSummary()
        try:
            await self.mark_and_exit(summary, now)   # free slots first
        except Exception as exc:  # noqa: BLE001
            summary.errors.append(f"mark: {exc}")
        try:
            await self.open_entries(summary, now)
        except Exception as exc:  # noqa: BLE001
            summary.errors.append(f"open: {exc}")
        summary.open_now = sum(self.store.count_open_positions(s.name) for s in self.strategies)
        if summary.closed and self._on_close:
            self._on_close()
        return summary

    async def run(
        self,
        *,
        should_continue: Callable[[], bool] = lambda: True,
        on_summary: Callable[[CycleSummary], None] | None = None,
        mark_interval: float | None = None,
        discover_interval: float | None = None,
        gmgn_interval: float | None = None,
        gmgn_batch: int | None = None,
        gmgn_ttl: float | None = None,
        max_cycles: int | None = None,
        sleeper: Callable[[float], "asyncio.Future"] | None = None,
    ) -> None:
        # THREE cadences on one loop: MARK open positions every tick (cheap, batched via
        # DexScreener) so exits fire promptly; DISCOVER new entries only every
        # discover_interval (GMGN, ~1 req/s per IP); and a GMGN price-fallback SWEEP every
        # gmgn_interval for coins DexScreener can't price yet — spawned as a background task
        # so its slow subprocess calls never stall the fast mark loop. Exit latency ~=
        # mark_interval for DEX-listed coins; DS-unlisted coins are exit-checked off the
        # GMGN cache, refreshed each sweep. GMGN stays well under its per-IP limit.
        sleep = sleeper or asyncio.sleep
        mark_iv = mark_interval if mark_interval is not None else self.config.polling.mark_seconds
        disc_iv = discover_interval if discover_interval is not None else self.config.polling.discover_seconds
        gmgn_iv = gmgn_interval if gmgn_interval is not None else self.config.polling.gmgn_mark_seconds
        gmgn_bt = gmgn_batch if gmgn_batch is not None else self.config.polling.gmgn_mark_batch
        self._gmgn_ttl = gmgn_ttl if gmgn_ttl is not None else self.config.polling.gmgn_mark_ttl_seconds
        ticks = 0
        last_discover = float("-inf")
        last_gmgn = float("-inf")
        while should_continue():
            now = self._clock()
            summary = CycleSummary()
            try:
                await self.mark_and_exit(summary, now)       # every tick — fast, batched
            except Exception as exc:  # noqa: BLE001
                summary.errors.append(f"mark: {exc}")
            # GMGN fallback sweep for DS-unlisted coins — non-blocking, single-flight.
            if (self.gmgn_price and self._unlisted and now - last_gmgn >= gmgn_iv
                    and (self._gmgn_task is None or self._gmgn_task.done())):
                self._gmgn_task = asyncio.ensure_future(self._refresh_gmgn(gmgn_bt))
                last_gmgn = now
            if now - last_discover >= disc_iv:
                try:
                    await self.open_entries(summary, now)    # less often — GMGN-bound
                except Exception as exc:  # noqa: BLE001
                    summary.errors.append(f"open: {exc}")
                last_discover = now
            summary.open_now = sum(self.store.count_open_positions(s.name) for s in self.strategies)
            if summary.closed and self._on_close:
                self._on_close()
            if on_summary:
                on_summary(summary)
            ticks += 1
            if max_cycles is not None and ticks >= max_cycles:
                break
            await sleep(mark_iv)
        if self._gmgn_task is not None and not self._gmgn_task.done():
            self._gmgn_task.cancel()
