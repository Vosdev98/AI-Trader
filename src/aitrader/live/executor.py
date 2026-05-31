"""Gated live-trading executor. Multiple independent gates, all OFF by default.

Before ANY transaction is signed, EVERY one of these must hold:
  1. ``LIVE=true`` in the environment (defaults false).
  2. The strategy is ``TRUSTED`` on paper (passed the expectancy gate).
  3. The risk manager approves the entry server-side (size, stop, concurrency,
     daily kill, circuit breaker).
  4. A live swap backend is explicitly wired in. By default there is NONE, so the
     executor cannot place an order even if 1-3 pass — a deliberate safe default.

Only the dedicated burner wallet is ever used (non-custodial; no other funds).
Each live trade records paper-predicted vs actual fill; drift beyond the configured
threshold AUTO-DISABLES live trading, trips the circuit breaker, and alerts.

This module intentionally contains NO real transaction-signing code. ``swap_backend``
is an injected callable the operator supplies only when they choose to go live.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..config import AppConfig, Secrets
from ..db.store import Store
from ..expectancy.gate import TRUSTED
from ..risk.manager import RiskManager
from .drift import DriftMonitor

# A swap backend takes (address, size_usd, predicted_fill_price) and returns the
# ACTUAL fill price achieved on-chain. Supplied by the operator only when going live.
SwapBackend = Callable[[str, float, float], float]
AlertFn = Callable[[str], None]


@dataclass
class LiveDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)


@dataclass
class LiveFill:
    address: str
    size_usd: float
    predicted_fill_price: float
    actual_fill_price: float
    drift_pct: float


class LiveExecutionBlocked(RuntimeError):
    """Raised when a live entry is attempted but a gate refuses it."""


class LiveExecutor:
    def __init__(
        self,
        config: AppConfig,
        store: Store,
        risk: RiskManager,
        secrets: Secrets,
        *,
        swap_backend: SwapBackend | None = None,
        alert_fn: AlertFn | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.risk = risk
        self.secrets = secrets
        self.swap_backend = swap_backend
        self.alert_fn = alert_fn or (lambda msg: None)
        self.drift = DriftMonitor(threshold_pct=config.risk.live_drift_disable_pct)
        # In-memory live switch, seeded from the env flag. Auto-disable flips this
        # off (we never rewrite the operator's .env).
        self.live_enabled = bool(secrets.live)
        self.disabled_reason: str | None = None

    # --- gating ---------------------------------------------------------------

    def gate(self, config_name: str) -> LiveDecision:
        reasons: list[str] = []
        if not self.live_enabled:
            reasons.append("LIVE is off" + (f" ({self.disabled_reason})" if self.disabled_reason else ""))
        status = self.store.expectancy_status(config_name)
        if status != TRUSTED:
            reasons.append(f"strategy '{config_name}' is {status or 'UNTRACKED'}, not {TRUSTED}")
        if self.risk.breaker.is_open:
            reasons.append(f"circuit breaker open: {self.risk.breaker.reason}")
        if not self.secrets.burner_wallet_private_key:
            reasons.append("no burner wallet configured")
        return LiveDecision(allowed=not reasons, reasons=reasons)

    def disable_live(self, reason: str) -> None:
        if self.live_enabled:
            self.live_enabled = False
            self.disabled_reason = reason
            self.risk.breaker.trip(f"live disabled: {reason}")
            self.alert_fn(f"LIVE auto-disabled: {reason}")

    # --- execution ------------------------------------------------------------

    def execute_entry(
        self,
        *,
        config_name: str,
        address: str,
        size_usd: float,
        predicted_fill_price: float,
        stop_price: float,
        capital_usd: float,
        concurrent: int,
        now: float | None = None,
    ) -> LiveFill:
        decision = self.gate(config_name)
        if not decision.allowed:
            raise LiveExecutionBlocked("; ".join(decision.reasons))

        risk_decision = self.risk.approve_entry(
            size_usd=size_usd, capital_usd=capital_usd, concurrent=concurrent,
            stop_price=stop_price, entry_price=predicted_fill_price, now=now,
        )
        if not risk_decision.allowed:
            raise LiveExecutionBlocked("; ".join(risk_decision.reasons))

        if self.swap_backend is None:
            # Safe default: gates passed but no execution path is wired in.
            raise LiveExecutionBlocked("no live swap backend configured (safe default)")

        actual = self.swap_backend(address, size_usd, predicted_fill_price)
        sample = self.drift.record(predicted_fill_price, actual)
        fill = LiveFill(address, size_usd, predicted_fill_price, actual, sample.drift_pct)

        if self.drift.breached(sample):
            self.disable_live(
                f"fill drift {sample.drift_pct:.1%} >= {self.config.risk.live_drift_disable_pct:.1%}"
            )
        return fill
