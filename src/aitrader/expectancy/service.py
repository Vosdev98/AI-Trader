"""Glue: recompute expectancy from stored trades and persist the verdict."""

from __future__ import annotations

from ..config import GateConfig
from ..db.store import Store
from .gate import GateResult, classify
from .tracker import ExpectancyMetrics, compute_metrics


def refresh_config(store: Store, config_name: str, gate: GateConfig,
                   now: float | None = None) -> tuple[ExpectancyMetrics, GateResult]:
    trades = [dict(r) for r in store.closed_trades(config_name)]
    metrics = compute_metrics(trades)
    result = classify(metrics, gate)
    store.upsert_expectancy(config_name, metrics, result.status, now=now)
    return metrics, result


def refresh_all(store: Store, gate: GateConfig, now: float | None = None) -> dict[str, GateResult]:
    return {name: refresh_config(store, name, gate, now=now)[1] for name in store.all_config_names()}
