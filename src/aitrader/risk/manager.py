"""Risk management with HARDCODED, non-bypassable ceilings.

The absolute limits below are constants in code. ``config.yaml`` may only make them
STRICTER, never looser — :class:`RiskManager` takes ``min(hardcoded, configured)``.
Every entry is gated server-side through :meth:`approve_entry`; live trading (M6)
re-checks here before any transaction is signed.

Kill switches:
- Daily loss kill: halt ALL trading once the day is down ``daily_loss_kill_pct``.
- Global circuit breaker: ``trip()`` on any anomaly (API errors, stale data, wallet
  balance mismatch); while open, every entry is rejected.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import AppConfig

# --- Absolute, non-bypassable limits (the spec's hard caps) --------------------
HARD_MAX_POSITION_PCT = 0.10        # never risk more than 10% of capital per position
HARD_MAX_CONCURRENT = 3             # never more than 3 open positions
HARD_DAILY_LOSS_KILL_PCT = 0.20     # halt the day at -20%

_EPS = 1e-9


@dataclass
class RiskDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)

    @classmethod
    def ok(cls) -> "RiskDecision":
        return cls(True, [])

    @classmethod
    def reject(cls, *reasons: str) -> "RiskDecision":
        return cls(False, list(reasons))


class CircuitBreaker:
    """Global halt. Once tripped, stays open until explicitly reset."""

    def __init__(self) -> None:
        self._open = False
        self.reason: str | None = None
        self.tripped_at: float | None = None

    @property
    def is_open(self) -> bool:
        return self._open

    def trip(self, reason: str, now: float | None = None) -> None:
        if not self._open:
            self._open = True
            self.reason = reason
            self.tripped_at = time.time() if now is None else now

    def reset(self) -> None:
        self._open = False
        self.reason = None
        self.tripped_at = None

    # Anomaly detectors -------------------------------------------------------
    def check_data_freshness(self, last_update_ts: float, now: float, max_age_seconds: float) -> bool:
        if now - last_update_ts > max_age_seconds:
            self.trip(f"stale data: {now - last_update_ts:.0f}s old (> {max_age_seconds:.0f}s)", now=now)
        return self._open

    def check_wallet_balance(self, expected_usd: float, actual_usd: float, tolerance_usd: float = 0.5) -> bool:
        if abs(expected_usd - actual_usd) > tolerance_usd:
            self.trip(f"wallet balance mismatch: expected ${expected_usd:.2f}, got ${actual_usd:.2f}")
        return self._open


class DailyLossKillSwitch:
    """Halts trading when the day's equity drawdown reaches the kill threshold."""

    def __init__(self, kill_pct: float) -> None:
        self.kill_pct = kill_pct
        self._day: str | None = None
        self._day_start_equity: float | None = None

    @staticmethod
    def _day_key(now: float) -> str:
        return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")

    def observe(self, equity_usd: float, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        key = self._day_key(ts)
        if key != self._day:
            self._day = key
            self._day_start_equity = equity_usd

    def drawdown_pct(self, equity_usd: float) -> float:
        if not self._day_start_equity:
            return 0.0
        return max(0.0, (self._day_start_equity - equity_usd) / self._day_start_equity)

    def is_halted(self, equity_usd: float, now: float | None = None) -> bool:
        self.observe(equity_usd, now)
        return self.drawdown_pct(equity_usd) >= self.kill_pct


class RiskManager:
    def __init__(self, config: AppConfig) -> None:
        self.max_position_pct = min(HARD_MAX_POSITION_PCT, config.risk.max_position_pct)
        self.max_concurrent = min(HARD_MAX_CONCURRENT, config.risk.max_concurrent_positions)
        self.daily_kill_pct = min(HARD_DAILY_LOSS_KILL_PCT, config.risk.daily_loss_kill_pct)
        self.mandatory_stop = True  # always on, regardless of config
        self.breaker = CircuitBreaker()
        self.daily_kill = DailyLossKillSwitch(self.daily_kill_pct)

    def max_position_usd(self, capital_usd: float) -> float:
        return self.max_position_pct * capital_usd

    def approve_entry(
        self,
        *,
        size_usd: float,
        capital_usd: float,
        concurrent: int,
        stop_price: float | None,
        entry_price: float | None = None,
        now: float | None = None,
    ) -> RiskDecision:
        reasons: list[str] = []

        if self.breaker.is_open:
            reasons.append(f"circuit breaker open: {self.breaker.reason}")
        if self.daily_kill.is_halted(capital_usd, now):
            reasons.append(f"daily loss kill switch active (>= {self.daily_kill_pct:.0%})")

        # Mandatory stop-loss on EVERY position.
        if stop_price is None or stop_price <= 0:
            reasons.append("missing mandatory stop-loss")
        elif entry_price is not None and stop_price >= entry_price:
            reasons.append("stop-loss must be below entry price for a long")

        # Position size ceiling.
        max_size = self.max_position_usd(capital_usd)
        if size_usd <= 0:
            reasons.append("position size must be positive")
        elif size_usd > max_size + _EPS:
            reasons.append(f"position ${size_usd:.2f} > max ${max_size:.2f} ({self.max_position_pct:.0%})")

        # Concurrency ceiling.
        if concurrent >= self.max_concurrent:
            reasons.append(f"max concurrent positions reached ({concurrent}/{self.max_concurrent})")

        return RiskDecision(allowed=not reasons, reasons=reasons)
