# QuantBot — US Stock AI Quant Bot (Paper Trading Only)

A rule-based + AI-assisted quant trading bot for US stocks, running in **paper
(PAPER) mode only**. Live orders are triple-locked behind a dry-run gate, so no
real order can be placed unless the locks are explicitly released.

> **Not investment advice.** This is a personal research project. Past
> (simulated) performance does not predict future results.

## Strategy (Python v2.1)

- **Entry:** EMA10/EMA30 crossover confirmed by SMA50
- **Stop:** ATR(14) × 3 Chandelier stop, 1.75 × ATR trailing in bear markets
- **Oversold dip-buy:** in BEAR regime, RSI14 ≤ 38 buys at 70% of normal size
- **Defensive ETFs:** TLT (bonds) / GLD (gold) included in the universe
- **Universe (9):** SPY · QQQ · SOXX · NVDA · AAPL · MSFT · SCHD · TLT · GLD
- **Risk:** 3% per position, max 5 open positions, min 5-day hold, VIX filter,
  10-minute duplicate-order block, 20-hour auto-cancel of unfilled orders

## Status (as of 2026-12-05, 3rd week of paper trading)

- Deposited: 200,000 KRW (≈ $150.07) over 4 weekly deposits
- Portfolio: **$149.32 (−0.50%)**, cash $83.62 + holdings $65.71
- Holdings: AAPL 0.026 / SCHD 0.527 / GLD 0.034 / MSFT 0.058 shares
- Realized P&L: −$1.32 (2 stop-loss exits), win rate 0%, max drawdown −2.59%
- Python tests: 672 collected, **670 passing** (last run 2026-12-05)
- Rust app: v3.1.0, 136 tests (strategy v2.0 — v2.1 port is pending)

## Repository layout

| Path | What it is |
|---|---|
| `python/` | Strategy engine (strategy v2.1, code v1.9.3): Streamlit dashboard, SQLite ledger, paper + Toss/KIS broker adapters, backtester, 672 pytest tests |
| `rust/` | Native desktop app (v3.1.0, **strategy v2.0**): 18 modules, 136 tests, `--selfcheck` diagnostics, safety gates |

Korean install guides live inside each folder
(`python/README_설치가이드.md`, `rust/README_설치가이드.md`).

## Known issues (honest notes)

1. **Timezone assumption (important):** the Python engine records trade times
   with the host OS local clock but compares them in KST (Asia/Seoul). On a
   host whose timezone is not KST (e.g. a UTC server), the duplicate-order
   guard and re-entry cooldown silently stop working. **Run it on a KST host
   until this is fixed.**
2. **Live-news-dependent test:** `test_universe_setting_is_used` calls real
   Yahoo news, so it can fail when a "lawsuit" headline appears. Test-design
   issue, not a strategy bug.
3. **Backtester is v2.0-based:** oversold dip-buy and defensive-ETF rules are
   not yet reflected in `backtester.py`.

## Running it

```bash
# Python engine (paper mode)
cd python
pip install -r requirements.txt
cp .env.example .env   # fill in API keys ONLY if you use live brokers
streamlit run app.py
```

```bash
# Rust desktop app
cd rust
cargo run --release
```

API keys go in `.env` (or the dashboard settings) and are **never committed**.
`.env.example` shows the expected keys with empty values. The Toss/KIS live
brokers are disabled by default; enabling them requires an explicit unlock.

## Tests

```bash
cd python && pytest -q        # 672 tests
cd rust && cargo test          # 136 tests
```

## License

MIT — see [LICENSE](LICENSE).
