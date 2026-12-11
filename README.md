# Trading desk: 4-week paper-trading competition

Owner: Joseph Harari. **Paper money only.** No brokerage is connected and no real orders are placed. The fills below are a model on public market data.

* Crypto runs continuously from Thu 2026-12-10 20:00 America/New_York. Stocks and options run each US cash session from Fri 2026-12-11 09:30 through the close on Fri 2027-01-08 16:00. NYSE is closed Dec 25 and Jan 1. Dec 24 is an early close at 13:00.
* 35 strategy agents with $3,000 each (S01–S18 stocks, O01–O06 options, C01–C11 crypto), plus 2 benchmarks: buy-and-hold $3,000 of NVDA and $3,000 of AMD from the first live price after the Dec 11 open.
* C07 already holds its opening crypto trades (LTC, DOT, ETH). That ledger is the seed on the `state` branch and is never reset.

## Where things live

| what | where |
|---|---|
| Engine code | this branch (`main`) |
| Live ledger | branch `state`, file `desk.sqlite` (one rolling commit) |
| Lease | https://raw.githubusercontent.com/JH36-BH/trading-2/state/lease.json |
| Ledger download | https://raw.githubusercontent.com/JH36-BH/trading-2/state/desk.sqlite |
| Dashboard | https://raw.githubusercontent.com/JH36-BH/trading-2/main/docs/dashboard.json |
| Daily report | https://github.com/JH36-BH/trading-2/blob/main/reports/YYYY-MM-DD.md (and `.json`) |
| Final report | `reports/FINAL-2027-01-08.md` and `.json`, after the Jan 8 close |
| Runs | https://github.com/JH36-BH/trading-2/actions |

`raw.githubusercontent.com` can cache for a few minutes. The dashboard file itself is rewritten at least every 15 minutes while a session is up.

## How it stays up on GitHub Actions

GitHub kills a job at 6 hours, and `schedule` can be late or dropped. The desk does not depend on a single job:

1. **paper-engine** trades for 5 hours (`timeout-minutes: 350` so the job exits itself with time to spare).
2. After every loop it snapshots `desk.sqlite` and pushes it to `state` with `--force-with-lease`, so a conflict cannot clobber another runner's ledger. The branch is one commit on purpose: a 4-week history of sqlite blobs would blow the repository up. The ledger inside the file has every trade, position, equity mark, and agent state.
3. It renews a lease (`lease.json`, 3-minute expiry) about every 45 seconds. A second runner that sees a live lease exits without trading.
4. The workflow concurrency group `paper-trading-engine` (`cancel-in-progress: false`) allows one engine job plus one queued job. A queued backstop does not cancel the job that is trading.
5. Before exit the session releases the lease and `workflow_dispatch`es the next session. The queued run starts as soon as this job finishes. Startup is a checkout plus a cached `pip install`, so a clean handoff is usually a couple of minutes with no overlap.
6. A **cron every 5 minutes** is only the backstop. If the handoff dispatch fails, or a runner is killed, the next tick starts a session once the lease is free or expired. While a session is healthy those ticks queue and the previous pending tick is cancelled. Cancelled runs in the Actions tab are that replacement, not a dead engine.
7. The first boot is a short session (about 12 minutes) so the handoff is proven immediately. It sets `gha_bootstrap_done` in the ledger and dispatches the 5-hour session.
8. After the Jan 8 close the engine writes the daily report and `reports/FINAL-2027-01-08.*`, commits `COMPETITION_CLOSED`, deletes the `schedule` blocks, and does not dispatch another session.

An end-of-day report is also written by the engine about 20 minutes after the cash close (13:20 on Dec 24, otherwise 16:20 ET) and committed to `main`. `eod-report.yml` (21:20 UTC, which is 16:20 EST, plus a Jan 8 21:25 UTC backstop) reads the ledger and writes the same files if the engine missed it. Dec 25 and Jan 1 are skipped.

## Layout

| path | what |
|---|---|
| `desk/` | engine, data adapters, paper broker, indicators, strategies |
| `run_engine.py` | local entry (`--once`, `--loops N`). Same loop the Actions session calls |
| `ops/session.py` | Actions supervisor: lease, state push, dashboard, handoff |
| `report.py` | EOD / final report |
| `dashboard.py` | `docs/dashboard.json` |
| `tests/smoke_test.py` | read-only data check |
| `state/desk.sqlite` | created on the runner from the `state` branch; not committed on `main` |

Box-only pieces (cron, watchdog, keepalive, venv, pid/lock files) are not in this repo. The runner still takes a local file lock so two processes on one machine cannot both trade.

## Data and fills

* Stocks/ETFs: Yahoo Finance via yfinance. 1-minute bars polled about every 60 seconds during regular hours, plus 1 year of daily bars. Signals use completed bars only. Fills use the latest 1-minute price at the next poll after the signal, ±3 bps slippage, $0 commission. Fractional shares. Cash account: long-only, no margin. Bearish views use inverse ETFs (SH, PSQ).
* Options: Yahoo option chains (bid/ask, last-trade time), refreshed about every 2.5 minutes. Contracts are priced with Black-Scholes on the live underlying, using IV inverted from the bid/ask mid. If the chain looks delayed, IV is inverted against the underlying at the chain's quote time. Buys fill at model ask + $0.01, sells at model bid − $0.01, plus $0.65 per contract. Long premium or defined-risk spreads only. Option positions are closed 15 minutes before the cash close.
* Crypto: Coinbase Exchange public REST for candles, bid/ask, and the L2 book. OKX public API for perp funding rates. Buys fill at the ask, sells at the bid, ±1 bp, plus a 0.25% taker fee per side. Spot, long-only.

No API keys. Nothing was blocked from the GitHub-hosted runner, so the adapters are unchanged.

## Runner data check

Probed from a GitHub-hosted runner (`52.173.180.40`) on 2026-12-11: [data-probe run](https://github.com/JH36-BH/trading-2/actions/runs/48698461420).

| source | result |
|---|---|
| yfinance daily SPY, NVDA, AMD, ^VIX | pass (255 rows) |
| yfinance 1-minute SPY, NVDA, QQQ | pass (1950 rows) |
| yfinance SPY option chain | pass (expiry 2026-12-11, 187 calls / 159 puts, bid and ask present) |
| Coinbase BTC-USD ticker, 1-minute candles, L2 book | pass |
| OKX BTC-USDT-SWAP funding (current + 30 history) | pass |

Yahoo's chart API and Kraken's public ticker/OHLC also answered. They are not wired in, because the primaries worked. If a later probe fails, switch that feed to the one that still answers and record it here. Do not add a paid key.

## What already ran

* Bootstrap session (12 minutes, then handoff): https://github.com/JH36-BH/trading-2/actions/runs/48698461489
* Long session it started: https://github.com/JH36-BH/trading-2/actions/runs/48700138341

The bootstrap resumed 37 agents and C07's three crypto trades, pushed the ledger after every loop, published the dashboard, committed `reports/2026-12-10.md` and `.json`, released the lease, and dispatched the next run (HTTP 204). The next run's heartbeat was on the dashboard about 40 seconds later, still with those three trades. Clean handoffs after that are every 5 hours. A killed runner is picked up by the 5-minute schedule once the 3-minute lease expires; GitHub sometimes delays that cron, especially on a new workflow.

## Dashboard

`docs/dashboard.json` has, for every agent and both benchmarks: name, class, strategy, cash, equity, total percent and dollar P&L, today's percent, trade count, win rate, max drawdown, open positions, and the last 20 trades. Each agent has a 15-minute equity curve. `engine` has the last heartbeat and data-error counts. `last_updated` is America/New_York.

## Local

```bash
pip install -r requirements.txt
python tests/smoke_test.py
python report.py --date 2026-12-10
python dashboard.py
```

Running `run_engine.py` trades against `state/desk.sqlite`. On a laptop that file starts empty unless you download the ledger from the `state` branch. Do not point it at a live broker.
