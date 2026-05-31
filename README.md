# AI-Trader — GMGN Solana Memecoin Expectancy Research Bot

**The product of this bot is a verdict, not trades.** It asks one question per
strategy configuration: *does this filter set have positive expectancy net of all
real costs (fees, priority fee, slippage, latency)?* It proves that on **paper**
over a statistically meaningful sample first, and only graduates proven configs to
micro-size live trades behind a hard-gated, off-by-default `LIVE` switch. If nothing
clears the bar, the correct output is **"do not trade."**

> Capital ceiling: **$50** in a dedicated burner wallet. The goal is NOT trade
> frequency — it is discovering edge.

## Status

This is a multi-session build. Milestones:

| # | Milestone | State |
|---|-----------|-------|
| 1 | Repo scaffold + GMGN client wrapper + fixture tests | ✅ |
| 2 | Data ingestion + SQLite schema + polling loop | ✅ |
| 3 | Strategy-config loader + paper engine + realistic costs | ✅ |
| 4 | Expectancy tracker + dashboard leaderboard | ✅ |
| 5 | Risk manager + kill switches | ✅ |
| 6 | Gated live mode (LIVE=false) | ✅ |

> Live trading remains **disabled**. It stays off until you (a) review paper
> expectancy, (b) see a config marked `TRUSTED`, (c) set `LIVE=true`, and (d)
> explicitly wire a swap backend. Even then the risk manager re-checks every entry
> server-side and auto-disables live on model drift.

## Requirements

- Python 3.11+
- [`uv`](https://docs.astral.sh/uv/) (or plain `pip`)

## Setup

```bash
uv venv --python 3.11
uv pip install -e ".[dev]"
cp .env.example .env   # then edit .env (gitignored — never commit secrets)
```

### Secrets (`.env`, gitignored)

| Var | Purpose |
|-----|---------|
| `GMGN_API_KEY` | GMGN data access. Register at https://gmgn.ai/ai . Public demo key `gmgn_solbscbaseethmonadtron` works for testing. |
| `GMGN_PRIVATE_KEY` | Ed25519 key for GMGN signed/trading calls. Only needed for `LIVE`. |
| `BURNER_WALLET_PRIVATE_KEY` | The dedicated $50 burner wallet. Only used when `LIVE=true`. |
| `LIVE` | Master live switch. **Defaults `false`.** Keep it false until a config passes the paper gate. |

Keys are **never** logged or committed. The client redacts them everywhere.

## Run

```bash
# Show resolved config + secret presence (redacted — no values printed)
aitrader info

# Run the test suite (no API key needed — tests replay recorded fixtures)
uv run pytest
```

### Paper mode (the default and only meaningful mode today)

Everything runs against **recorded GMGN fixtures** with no key. Once you add a real
`GMGN_API_KEY`, capture live fixtures so tests track reality:

```bash
aitrader record-fixtures --address <TOKEN_MINT>
```

Then drive strategies over stored data and inspect the leaderboard:

```bash
aitrader paper-run            # run every strategy in strategies/ over stored data
aitrader leaderboard          # ranked configs: TRUSTED / FAILING / INSUFFICIENT
aitrader serve                # dark-terminal dashboard at http://127.0.0.1:8000
```

`LIVE` stays `false`. Live trading is unlocked manually only after you review paper
expectancy and a config has passed the gate (Milestone 6).

## How it's organized

- `config.yaml` — all behaviour (cost model, polling, risk limits, gate). No secrets.
- `strategies/*.yaml` — **one file per strategy**. A strategy is *data, not code*:
  a named filter set + entry/exit rules. Adding one is a single-file change.
- `src/aitrader/gmgn/` — typed httpx client wrapper. `endpoints.py` is the single
  place GMGN's API surface is defined; everything else is decoupled from it.
- `tests/` — pytest. Expectancy, cost, and risk logic get the heaviest coverage
  because they are the parts that must be correct.

## Design rules

- **Realistic, not optimistic:** 1% fee per side (2% round trip), ~0.006 SOL
  priority fee, slippage that worsens on thin liquidity, and a 2–5s signal→fill
  latency (fills use the price *after* the delay, not the signal price).
- **Risk limits are hardcoded** and non-bypassable: max 10% position, max 3
  concurrent, mandatory stop-loss, daily −20% kill switch, global circuit breaker.
  `config.yaml` may only make them *stricter*.
- **Ruthless expectancy:** positive raw returns but negative expectancy after costs
  is flagged **FAILING**, never trusted.
- **Non-custodial:** no deposit/withdraw flows; the bot only ever touches the burner.

## Safety / ToS

Uses GMGN's official API/skills only. Respects rate limits (conservative client-side
cap; every call is logged for cost/rate auditing). No scraping around bot detection.
