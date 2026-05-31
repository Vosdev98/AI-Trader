"""Heavy coverage of expectancy metrics + the trust gate (the actual product)."""

from __future__ import annotations

import math

import pytest

from aitrader.config import GateConfig
from aitrader.expectancy.gate import FAILING, INSUFFICIENT, TRUSTED, classify
from aitrader.expectancy.tracker import compute_metrics


def trades(nets, grosses=None, holds=None):
    grosses = grosses or nets
    holds = holds or [60.0] * len(nets)
    return [{"net_pnl_usd": n, "gross_pnl_usd": g, "hold_seconds": h}
            for n, g, h in zip(nets, grosses, holds)]


def test_empty_is_zeroed():
    m = compute_metrics([])
    assert m.trade_count == 0
    assert m.expectancy_usd == 0.0


def test_basic_expectancy_and_winrate():
    m = compute_metrics(trades([2.0, -1.0, 3.0, -1.0]))
    assert m.trade_count == 4
    assert m.win_rate == 0.5
    assert m.avg_win_usd == pytest.approx(2.5)
    assert m.avg_loss_usd == pytest.approx(1.0)   # positive magnitude
    assert m.expectancy_usd == pytest.approx(0.75)


def test_profit_factor_and_infinite_when_no_losses():
    m = compute_metrics(trades([1.0, 2.0, 3.0]))
    assert math.isinf(m.profit_factor)
    m2 = compute_metrics(trades([3.0, -1.0, -2.0]))
    assert m2.profit_factor == pytest.approx(3.0 / 3.0)


def test_max_drawdown_tracks_peak_to_trough():
    # equity: +5, +3, +8, +2  -> peak 8 then 2 => DD = 6
    m = compute_metrics(trades([5.0, -2.0, 5.0, -6.0]))
    assert m.max_drawdown_usd == pytest.approx(6.0)


def test_median_hold():
    m = compute_metrics(trades([1.0, -1.0, 1.0], holds=[10.0, 30.0, 50.0]))
    assert m.median_hold_seconds == pytest.approx(30.0)


def test_raw_positive_net_negative_flag():
    # gross profitable, net losing -> the trap
    m = compute_metrics(trades(nets=[-0.5, -0.5], grosses=[1.0, 1.0]))
    assert m.expectancy_usd < 0
    assert m.gross_expectancy_usd > 0
    assert m.raw_positive_net_negative is True


def test_gate_insufficient_below_sample():
    m = compute_metrics(trades([1.0] * 10))
    res = classify(m, GateConfig(min_sample=50, min_expectancy_usd=0.0))
    assert res.status == INSUFFICIENT


def test_gate_trusted_when_positive_and_enough():
    m = compute_metrics(trades([0.5] * 60))
    res = classify(m, GateConfig(min_sample=50, min_expectancy_usd=0.0))
    assert res.status == TRUSTED


def test_gate_failing_when_negative_after_costs_even_if_raw_positive():
    m = compute_metrics(trades(nets=[-0.1] * 60, grosses=[0.5] * 60))
    res = classify(m, GateConfig(min_sample=50, min_expectancy_usd=0.0))
    assert res.status == FAILING
    assert "after costs" in res.reason


def test_gate_failing_when_flat_zero_expectancy():
    m = compute_metrics(trades([0.0] * 60))
    res = classify(m, GateConfig(min_sample=50, min_expectancy_usd=0.0))
    assert res.status == FAILING
