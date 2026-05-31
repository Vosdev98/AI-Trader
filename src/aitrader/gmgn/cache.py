"""Tiny TTL cache for GMGN responses, keyed by endpoint + params.

In-memory with a pluggable clock so tests are deterministic. Caching is keyed by
the logical endpoint name and sorted params, never by full URL, so it stays stable
across base-url or path changes.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


def cache_key(endpoint: str, params: dict[str, Any]) -> str:
    parts = [endpoint] + [f"{k}={params[k]}" for k in sorted(params)]
    return "|".join(parts)


@dataclass
class _Entry:
    value: Any
    expires_at: float


@dataclass
class TTLCache:
    clock: Callable[[], float] = time.monotonic
    _store: dict[str, _Entry] = field(default_factory=dict)

    def get(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        if self.clock() >= entry.expires_at:
            del self._store[key]
            return None
        return entry.value

    def set(self, key: str, value: Any, ttl_seconds: int) -> None:
        self._store[key] = _Entry(value=value, expires_at=self.clock() + max(0, ttl_seconds))

    def clear(self) -> None:
        self._store.clear()
