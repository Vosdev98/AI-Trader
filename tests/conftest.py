"""Shared test fixtures."""

from __future__ import annotations

import itertools

import pytest

from aitrader.config import AppConfig
from aitrader.gmgn.client import GmgnClient
from aitrader.gmgn.recorder import FixtureStore


@pytest.fixture
def config() -> AppConfig:
    return AppConfig()


@pytest.fixture
def fixtures() -> FixtureStore:
    # Uses the repo's checked-in tests/fixtures/gmgn directory by default.
    return FixtureStore()


@pytest.fixture
def fake_clock():
    """A monotonic clock we control via .tick()."""

    class Clock:
        def __init__(self) -> None:
            self.t = 0.0

        def __call__(self) -> float:
            return self.t

        def tick(self, dt: float) -> None:
            self.t += dt

    return Clock()


@pytest.fixture
def replay_client(config, fixtures, fake_clock) -> GmgnClient:
    return GmgnClient(config, mode="replay", fixtures=fixtures, clock=fake_clock)
