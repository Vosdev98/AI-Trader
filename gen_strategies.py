"""Generate a FACTORIAL GRID of competing strategies: every entry profile x every exit
style, each written as its own strategies/g_*.yaml (its own $100 paper book).

Why a grid: discovery (GMGN trending/trenches) is SHARED across all strategies — it costs
the same few calls per cycle no matter how many strategies run — so the marginal cost of
another strategy is only (a) batched DexScreener marks for its open positions and (b) a
cheap in-memory filter pass. That means we can run many strategies cheaply, and the most
informative way to spend that budget is to cross the data-derived ENTRY profiles against
the ENTRY/EXIT styles so the leaderboard tells us which exit wins in which entry regime.

Run:  python gen_strategies.py            # write the full grid
      python gen_strategies.py --clean    # delete previously generated g_*.yaml first

Generated files are prefixed ``g_`` and carry a GENERATED header; delete any freely (or
--clean) — the hand-curated strategies (no g_ prefix) are never touched.
"""
from __future__ import annotations

import sys
from pathlib import Path

STRAT_DIR = Path(__file__).resolve().parent / "strategies"

# --- entry profiles (rows) — each a data-derived regime -------------------------
# filters + entry block. Percentages are FRACTIONS (0.40 == 40%).
PROFILES: dict[str, dict] = {
    # $150-500k band: strongest cut in the 3,136-scan data. Migrated + dex-paid + clean.
    "mid": {
        "filters": {"not_honeypot": True, "require_migrated": True, "require_dex_paid": True,
                    "max_bundler_pct": 0.15, "max_top_10_holder_pct": 0.40},
        "entry": {"source": "trending", "min_market_cap_usd": 150000, "max_market_cap_usd": 500000},
    },
    # $50-150k band (the KOL/convergence sweet spot), clean supply.
    "low": {
        "filters": {"not_honeypot": True, "require_migrated": True, "max_bundler_pct": 0.15},
        "entry": {"source": "trending", "min_market_cap_usd": 50000, "max_market_cap_usd": 150000},
    },
    # Fresh migrations off the trenches feed — the near-graduation pocket.
    "fresh": {
        "filters": {"not_honeypot": True, "require_migrated": True, "max_bundler_pct": 0.30,
                    "max_top_10_holder_pct": 0.65},
        "entry": {"source": "trenches", "min_market_cap_usd": 15000, "max_market_cap_usd": 120000},
    },
    # Raw movers with headroom for a multi-x (mcap-capped), loose book.
    "mover": {
        "filters": {"not_honeypot": True, "require_migrated": True, "max_bundler_pct": 0.40},
        "entry": {"source": "trending", "min_price_change_5m": 0.08, "max_market_cap_usd": 300000},
    },
    # Concentration-contrarian: WANT a real holder cohort (top-10 25-65%), not bot spray.
    "conc": {
        "filters": {"not_honeypot": True, "require_migrated": True, "min_top_10_holder_pct": 0.25,
                    "max_top_10_holder_pct": 0.65, "max_bundler_pct": 0.10},
        "entry": {"source": "trending", "min_market_cap_usd": 50000, "max_market_cap_usd": 500000},
    },
    # Patient: age 2-24h (beats <2h in the data), still moving.
    "patient": {
        "filters": {"not_honeypot": True, "require_migrated": True, "max_bundler_pct": 0.20,
                    "min_age_hours": 2, "max_age_hours": 24},
        "entry": {"source": "trending", "min_price_change_5m": 0.03, "min_market_cap_usd": 50000},
    },
}

# --- exit styles (cols) — position sizing rides with the style -------------------
EXITS: dict[str, dict] = {
    # Fast in/out on small pops.
    "scalp": {
        "exit": {"take_profit_ladder": [{"gain_pct": 0.15, "sell_pct": 0.60},
                                        {"gain_pct": 0.40, "sell_pct": 0.40}],
                 "stop_loss_pct": 0.15, "trailing_stop_pct": 0.12, "time_exit_minutes": 30},
        "position": {"size_pct": 0.15, "max_concurrent": 4},
    },
    # Classic scale-out: recover stake fast, trail a slice.
    "ladder": {
        "exit": {"take_profit_ladder": [{"gain_pct": 0.50, "sell_pct": 0.40},
                                        {"gain_pct": 1.50, "sell_pct": 0.30}],
                 "stop_loss_pct": 0.30, "trailing_stop_pct": 0.25, "time_exit_minutes": 480},
        "position": {"size_pct": 0.12, "max_concurrent": 3},
    },
    # DJ's runner: half at +100%, half at +300%, wide -50% stop + -50% trail.
    "runner": {
        "exit": {"take_profit_ladder": [{"gain_pct": 1.00, "sell_pct": 0.50},
                                        {"gain_pct": 3.00, "sell_pct": 0.50}],
                 "stop_loss_pct": 0.50, "trailing_stop_pct": 0.50, "time_exit_minutes": 1440},
        "position": {"size_pct": 0.12, "max_concurrent": 4},
    },
    # De-risk fast, ride a free moonbag on a very wide trail.
    "moonbag": {
        "exit": {"take_profit_ladder": [{"gain_pct": 0.50, "sell_pct": 0.60},
                                        {"gain_pct": 2.00, "sell_pct": 0.20}],
                 "stop_loss_pct": 0.45, "trailing_stop_pct": 0.60, "time_exit_minutes": 1440},
        "position": {"size_pct": 0.12, "max_concurrent": 4},
    },
    # Take the double and leave — control for exit style.
    "double": {
        "exit": {"take_profit_ladder": [{"gain_pct": 1.00, "sell_pct": 1.00}],
                 "stop_loss_pct": 0.40, "time_exit_minutes": 720},
        "position": {"size_pct": 0.12, "max_concurrent": 4},
    },
    # No take-profit rungs — pure trailing stop, let the whole position ride.
    "trail": {
        "exit": {"stop_loss_pct": 0.30, "trailing_stop_pct": 0.20, "time_exit_minutes": 240},
        "position": {"size_pct": 0.12, "max_concurrent": 3},
    },
}

_DESC = {
    "mid": "$150-500k (strongest band), migrated + dex-paid + clean supply",
    "low": "$50-150k sweet spot, migrated, clean bundlers",
    "fresh": "fresh migrations (trenches), $15-120k near-graduation pocket",
    "mover": "raw movers (>=+8%/5m), mcap-capped for multi-x headroom",
    "conc": "concentration-contrarian: real holder cohort (top-10 25-65%), no bot spray",
    "patient": "age 2-24h, still moving (beats the freshest in the data)",
}
_EXIT_DESC = {
    "scalp": "scalp +15%/+40%, tight -15% stop, fast 30m",
    "ladder": "scale out +50%/+150%, -30% stop, trail 25%",
    "runner": "half @ +100%, half @ +300%, wide -50% stop + -50% trail",
    "moonbag": "bank 60%@+50% + 20%@+200%, ride last 20% on a -60% trail",
    "double": "take the double (100% @ +100%), -40% stop — control",
    "trail": "no take-profit — pure -20% trailing stop, let it ride",
}


def _yaml(profile: str, exit_style: str) -> str:
    p, e = PROFILES[profile], EXITS[exit_style]
    entry = {"trigger": "momentum", **p["entry"]}
    filt = p["filters"]
    lines = [
        f"# GENERATED by gen_strategies.py (grid: {profile} x {exit_style}). Safe to delete/regenerate.",
        f"# Percentages are FRACTIONS. sell_pct is a fraction of ORIGINAL size.",
        f"name: g_{profile}_{exit_style}",
        f"description: >",
        f"  [{profile} x {exit_style}] Entry: {_DESC[profile]}. Exit: {_EXIT_DESC[exit_style]}.",
        "",
        "filters:",
    ]
    for k, v in filt.items():
        lines.append(f"  {k}: {_v(v)}")
    lines += ["", "entry:"]
    for k, v in entry.items():
        lines.append(f"  {k}: {_v(v)}")
    lines += ["", "exit:"]
    ex = e["exit"]
    if ex.get("take_profit_ladder"):
        lines.append("  take_profit_ladder:")
        for rung in ex["take_profit_ladder"]:
            lines.append(f"    - {{ gain_pct: {rung['gain_pct']}, sell_pct: {rung['sell_pct']} }}")
    for k, v in ex.items():
        if k == "take_profit_ladder":
            continue
        lines.append(f"  {k}: {_v(v)}")
    lines += ["", "position:"]
    for k, v in e["position"].items():
        lines.append(f"  {k}: {_v(v)}")
    return "\n".join(lines) + "\n"


def _v(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def clean() -> int:
    n = 0
    for f in STRAT_DIR.glob("g_*.yaml"):
        f.unlink()
        n += 1
    return n


def main() -> None:
    if "--clean" in sys.argv:
        removed = clean()
        print(f"removed {removed} previously generated g_*.yaml")
    written = 0
    for profile in PROFILES:
        for exit_style in EXITS:
            path = STRAT_DIR / f"g_{profile}_{exit_style}.yaml"
            path.write_text(_yaml(profile, exit_style), encoding="utf-8")
            written += 1
    print(f"wrote {written} grid strategies ({len(PROFILES)} profiles x {len(EXITS)} exits) to {STRAT_DIR}")


if __name__ == "__main__":
    main()
