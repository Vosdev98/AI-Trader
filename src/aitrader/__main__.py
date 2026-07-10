"""Enable ``python -m aitrader`` as a venv-location-independent entrypoint.

The generated ``aitrader`` console script embeds an absolute interpreter path at
install time, so it breaks if the venv is ever moved. ``python -m aitrader`` does
not, which makes it the robust way to invoke the CLI.
"""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
