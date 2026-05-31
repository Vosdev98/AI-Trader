"""GMGN endpoint registry — the single isolation point for API surface.

GMGN's official product exposes skills (``/gmgn-token``, ``/gmgn-market``,
``/gmgn-track`` ...) over REST. Exact paths/params are confirmed against a live
key; when GMGN changes them, ONLY this file should need editing. Each endpoint is
named by a stable internal key used throughout the codebase (cache, fixtures,
api_calls logging) so the rest of the app never hardcodes a URL.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Endpoint:
    """A logical GMGN endpoint.

    ``path`` is a format string that may reference ``{chain}`` and route params.
    ``cache_key`` selects the TTL bucket in ``config.yaml`` ``gmgn.cache_ttl_seconds``.
    """

    name: str
    path: str
    cache_key: str
    required_params: tuple[str, ...] = field(default_factory=tuple)


# NOTE: These mirror GMGN's documented quotation/defi REST surface. Treat them as
# the starting point; reconcile against live responses via `aitrader record-fixtures`.
_DEFS: tuple[Endpoint, ...] = (
    # --- /gmgn-token: fundamentals, security, dev, holders, traders -------------
    Endpoint("token_overview", "/defi/quotation/v1/tokens/{chain}/{address}", "token_overview", ("address",)),
    Endpoint("token_security", "/defi/quotation/v1/tokens/security/{chain}/{address}", "token_security", ("address",)),
    Endpoint("dev_info", "/defi/quotation/v1/tokens/dev/{chain}/{address}", "dev_info", ("address",)),
    Endpoint("dev_launch_history", "/defi/quotation/v1/wallet/{chain}/{dev_address}/launches", "dev_info", ("dev_address",)),
    Endpoint("top_holders", "/defi/quotation/v1/tokens/top_holders/{chain}/{address}", "holders", ("address",)),
    Endpoint("top_traders", "/defi/quotation/v1/tokens/top_traders/{chain}/{address}", "holders", ("address",)),
    Endpoint("smart_money_holders", "/defi/quotation/v1/tokens/smart_money/{chain}/{address}", "holders", ("address",)),
    Endpoint("kol_holders", "/defi/quotation/v1/tokens/kol/{chain}/{address}", "holders", ("address",)),
    # --- /gmgn-track: signals ---------------------------------------------------
    Endpoint("smart_money_buy_signal", "/defi/quotation/v1/signals/{chain}/smart_money_buy", "signals"),
    Endpoint("smart_money_exit_signal", "/defi/quotation/v1/signals/{chain}/smart_money_exit", "signals"),
    Endpoint("kol_call_signal", "/defi/quotation/v1/signals/{chain}/kol_call", "signals"),
    Endpoint("price_surge_signal", "/defi/quotation/v1/signals/{chain}/price_surge", "signals"),
    # --- /gmgn-market: discovery + OHLCV ---------------------------------------
    Endpoint("newly_created", "/defi/quotation/v1/rank/{chain}/new_pair", "token_list"),
    Endpoint("near_graduation", "/defi/quotation/v1/rank/{chain}/near_graduation", "token_list"),
    Endpoint("migrated", "/defi/quotation/v1/rank/{chain}/migrated", "token_list"),
    Endpoint("trending_5m", "/defi/quotation/v1/rank/{chain}/swaps/5m", "token_list"),
    Endpoint("kline", "/defi/quotation/v1/tokens/kline/{chain}/{address}", "kline", ("address",)),
)

ENDPOINTS: dict[str, Endpoint] = {e.name: e for e in _DEFS}


def get_endpoint(name: str) -> Endpoint:
    try:
        return ENDPOINTS[name]
    except KeyError as exc:  # pragma: no cover - programmer error
        raise KeyError(f"Unknown GMGN endpoint '{name}'. Known: {sorted(ENDPOINTS)}") from exc


def build_path(name: str, chain: str, **params: str) -> str:
    """Render an endpoint path. Raises if a required path/route param is missing."""
    ep = get_endpoint(name)
    fmt_args = {"chain": chain, **params}
    try:
        return ep.path.format(**fmt_args)
    except KeyError as exc:  # pragma: no cover - programmer error
        raise KeyError(f"Missing path param {exc} for endpoint '{name}'") from exc
