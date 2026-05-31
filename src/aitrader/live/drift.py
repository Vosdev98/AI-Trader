"""Model-drift detection: paper-predicted fill vs actual live fill.

If live fills diverge from what the paper engine predicted by more than the
configured fraction, the model is no longer trustworthy — the executor disables
LIVE and alerts. Both the most recent drift and a rolling mean are tracked so a
single bad fill OR sustained drift can trip the disable.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class DriftSample:
    predicted: float
    actual: float
    drift_pct: float


@dataclass
class DriftMonitor:
    threshold_pct: float
    window: int = 20
    samples: list[DriftSample] = field(default_factory=list)

    @staticmethod
    def drift_pct(predicted: float, actual: float) -> float:
        if predicted <= 0:
            return float("inf")
        return abs(actual - predicted) / predicted

    def record(self, predicted: float, actual: float) -> DriftSample:
        s = DriftSample(predicted, actual, self.drift_pct(predicted, actual))
        self.samples.append(s)
        if len(self.samples) > self.window:
            self.samples = self.samples[-self.window :]
        return s

    @property
    def mean_drift(self) -> float:
        if not self.samples:
            return 0.0
        return sum(s.drift_pct for s in self.samples) / len(self.samples)

    def breached(self, latest: DriftSample | None = None) -> bool:
        """True if the newest sample OR the rolling mean exceeds the threshold."""
        if latest is not None and latest.drift_pct > self.threshold_pct:
            return True
        return self.mean_drift > self.threshold_pct
