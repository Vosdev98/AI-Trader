"""Record/replay layer for GMGN responses.

Tests run with no API key by *replaying* JSON fixtures. When a real key is present,
``record=True`` captures live responses into the same fixture files so the suite
keeps tracking reality. Fixtures are keyed by the logical endpoint + sorted params,
hashed to a stable filename.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .cache import cache_key

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "gmgn"


def fixture_filename(endpoint: str, params: dict[str, Any]) -> str:
    key = cache_key(endpoint, params)
    digest = hashlib.sha1(key.encode()).hexdigest()[:10]
    return f"{endpoint}__{digest}.json"


class FixtureStore:
    def __init__(self, directory: Path | str | None = None) -> None:
        self.dir = Path(directory) if directory else DEFAULT_FIXTURES_DIR

    def path_for(self, endpoint: str, params: dict[str, Any]) -> Path:
        return self.dir / fixture_filename(endpoint, params)

    def load(self, endpoint: str, params: dict[str, Any]) -> Any | None:
        path = self.path_for(endpoint, params)
        if not path.exists():
            # Fall back to any single fixture for this endpoint (param-agnostic).
            candidates = sorted(self.dir.glob(f"{endpoint}__*.json"))
            if not candidates:
                return None
            path = candidates[0]
        return json.loads(path.read_text())

    def save(self, endpoint: str, params: dict[str, Any], payload: Any) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.path_for(endpoint, params)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True))
        return path
