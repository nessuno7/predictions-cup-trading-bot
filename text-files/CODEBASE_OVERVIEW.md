# sig_trading: codebase overview (written to be pasted into a Claude chat)

Updated 2026-10-01. This document is self-contained. Read it top to bottom before
answering questions about the code. File paths are relative to the repo root.

---

## 1. What this project is

An automated trading bot for the **SIG "Super Market" prediction-market tournament
`midterm-elections`**: the 2026 US midterms (House districts, Senate seats, governors and
chamber control).

- **Markets:** 237 binary markets (one tradable contract each), e.g. "Will the Democratic
  Party win PA-07?".
- **Money:** play money called **SUSQies**. The starting balance is **100,000**.
- **Schedule:** the tournament opens **2026-10-01 16:00 UTC** and ends 2026-11-04 17:00
  UTC. The election is 2026-11-03.
- **Settlement:** a contract pays 1 if its outcome happens, else 0.
- **Strategy in one sentence:** estimate each contract's fair probability from the same
  markets on **Kalshi and Polymarket**, plus a statistical model for the House districts.
  Then take SIG quotes that are clearly mispriced and make two-sided markets around an
  inventory-adjusted price. All of this runs under strict risk caps, a capital calendar
  and the API's rate limit.

Language: Python 3.10, almost only the standard library. The bot runs in the conda env
`sigtrading`, launched with `scripts/run_bot.bat`. The commit messages, ROADMAP.md and
CHANGELOG.md are in Italian. Code and docstrings are in English.

---

## 2. Domain conventions (needed to read any of the code)

- **Exchange vs market.** In the API an *exchange* is a tradable contract (`exchangeId`),
  and a *market* is a container for one or more exchanges. Here every market has one
  exchange, so code mostly keys on `exchange_id`, which is a string such as `"886"`.
- **Every price is YES-denominated, in [0, 1].**
  - Buying NO "at price p" costs `1 - p` per share.
  - Limit prices sit on a **0.005 tick** in [0.005, 0.995].
  - Leaving out the price sends a market order.
  - There is no IOC/FOK order type.
- **Orders** carry `side` (yes/no), `action` (buy/sell) and a positive `quantity`.
  - A sell needs shares you already hold, so "selling YES" without holdings is done as
    "buy NO".
  - Every POST order needs an `idempotencyKey`. The batch limit is 50 orders; multi-leg
    (atomic) is at most 10 legs.
- **Inventory** is measured in YES-equivalent shares: `q = shares_yes - shares_no`.
  - buy YES: +q
  - sell YES: −q
  - buy NO: −q
  - sell NO: +q
- **Relationship class:** the contracts of one race (D and R of the same district, etc.).
  Each member has a sign: D = +1, R = −1, Independent = 0. Risk inside a class nets out.
- **National factor N:** a single shared "national swing toward Democrats" (generic
  ballot) that moves every race.
  - `beta_i = dp_i / dN` for each contract.
  - **E = Σ q_j β_j** is the portfolio's $ P&L per point of national swing.
  - E is capped at **E_MAX = 4,000**.
- **Reservation price:** `r_i = p_i − γ (C q)_i`.
  - p = fair value, C = covariance of the 0/1 payoffs, q = inventory, γ = 2.5e‑5.
  - This is the Avellaneda–Stoikov idea: the more you already hold, the lower your price
    to buy more.
- **Committed capital** = positions at cost + collateral of resting orders (what they
  would cost if filled). It is capped by a time-dependent schedule (§6.4).
- **Rate limit:** **100 requests per fixed ~60 s window per API key**, measured live.
  This shapes the whole design: one process, one shared limiter, and bulk endpoints
  wherever possible.

---

## 3. Repository map

```
src/                       the trading engine (all runtime code)
  main.py                  entry point; wires everything, runs async tasks
  config.py                CONFIG dict: every tunable number
  supermarket_client.py    REST client for the Super Market API (SuperMarket class)
  supermarket_realtime.py  WebSocket feed (Supabase Realtime) on a background thread
  rate_limiter.py          client-side mirror of the 100/60 s window, split into pools
  executor.py              single order executor shared by all bots
  inventory.py             positions, orders, caps, reservation price, P&L, state on disk
  capital.py               cash, committed capital, schedule, deleveraging plan
  fair_value.py            Kalshi+Polymarket -> Kalman filter -> blended fair value
  order_books.py           external order books (Kalshi, Polymarket), normalized to YES
  kalshi_quotes.py         older/simple Kalshi quote helper (used by tools)
  factor_exposure.py       betas, national exposure E, covariance, reservation-price math
  relationship_classes.py  race classes built from the market map (interim)
  sig_books.py             SIG top of book via bulk /exchanges/prices, budget-aware
  strategy_bot.py          StrategyBot base class + FeedRouter
  trading_bot.py           FairValueBot: the main strategy (take + make), kill switch
  arb_bot.py               RelationshipArbBot: race arbitrage (Σ YES bids > 1 → NO on all)
  deleverage_bot.py        sells down when committed capital is above the schedule
  ramp.py                  go-live stages 0-3 (size multipliers, market limits)
  book_recorder.py         snapshots SIG + external books every 60 s to parquet
  dry_run.py               DryRunClient: real reads, fake writes
  dashboard.py/.html       local web dashboard (reads the state file, never the API)
  files/                   runtime state: inventory.pkl, bot_state.json, STAGE, PAUSED,
                           logs/, snapshots/, market_factor_map.csv, resolution_check.csv
data/
  all_markets/market_map.csv   THE mapping: SIG market/exchange id -> race/state/district/
                               party, Kalshi ticker, Polymarket token, exclusion flags
  test_function/build_market_map.py   builds market_map.csv from the three venues' APIs
  check_resolution.py, fetch_*.py     resolution-rule comparison SIG vs Kalshi/Polymarket
EDA/                       research + House district pricing model
  eda_pipeline.py          historical data -> model parameters (eda_results.json)
  price_districts.py       Monte Carlo pricing of 2026 House districts -> fair_values.csv,
                           sim_winners.npz (simulation used for covariance and betas)
  backtest_districts.py    leave-one-year-out backtest 2018-2024
  scrape_rcp_generic.py    RealClearPolitics generic-ballot scraper
tests/                     offline tests (fakes, no key) + live API tests (01-06)
scripts/                   live_check.md (checklist for the open), run_bot.bat/.sh
text-files/                API docs, notes, readiness_report.md, this file
ROADMAP.md / CHANGELOG.md  open tickets / done tickets (project rule: every task is a ticket)
```

---

## 4. Runtime architecture

One process, `python -m src.main`, runs on one asyncio event loop. The WebSocket runs on
its own thread.

```
                 Kalshi API ─┐   Polymarket API ─┐
                             ▼                   ▼
                       order_books.OrderBooks (external YES books)
                                    │
            EDA/fair_values.csv ─▶ fair_value.BlendedFairValue ──▶ MarketFV per market
                                    │                              (fv, fv_sigma, stale,
                                    ▼                               jump, disagreement)
 SIG REST /exchanges/prices ─▶ sig_books.SigBooks ──┐
                                                    ▼
                         ┌──────── trading_bot.FairValueBot (every 5 s) ─────────┐
                         │ r = inventory.reservation_price(fv, q, factor model)  │
                         │ market_plan(): take / quote orders                     │
                         │ shrink by inventory.max_exposure + capital.check       │
                         │ ramp stage limits, rate-budget fit                     │
                         └──────────────┬─────────────────────────────────────────┘
   deleverage_bot ──┐                   │ OrderRequest (place / cancel / cancel_all)
   arb_bot (log) ───┼──────────────────▶▼
                    │        executor.Executor ──REST──▶ Super Market API
                    │          │  ▲                         │
                    │  reports │  │ account events          │ WebSocket (user channel:
                    │          ▼  │                         │ fills, order updates;
                    │   inventory.InventoryManager ◀── FeedRouter ◀── RealtimeFeed
                    │   (positions, orders, P&L,      tournament channel: bookDirty
                    │    REST sync every 60 s)        violations channel → arb_bot)
                    │          │
                    └── capital.CapitalManager (cash from REST every 60 s)

 rate_limiter.RateLimiter: EVERY HTTP request of the process takes a slot from it
 main.state_loop → src/files/bot_state.json (every 30 s) → dashboard.py
 book_recorder → src/files/snapshots/*.parquet (for later calibration)
```

### Async tasks started by `main.run()`

| Task | What it does |
|---|---|
| `executor` | Drains the order queue and sends REST calls. Routes WebSocket account events to the bots and inventory. |
| `inventory` | REST sync of positions and open orders: every 60 s, at once after a WebSocket reconnect or gap, and again after a discrepancy. |
| `cash` | `CapitalManager.refresh()` every 60 s. |
| `state` | Writes `bot_state.json` every 30 s. |
| `bot` | `FairValueBot.run()`: one loop every 5 s. |
| `delev` | `DeleverageBot.run()`: every 60 s, plus a daily liquidity check. |
| `recorder` | `BookRecorder.run()`: every 60 s. |
| `arb` | `RelationshipArbBot.run()`: every 2 s scans the cached SIG books for races whose YES bids sum above 1 + 1¢ and buys NO on every leg with one multi-leg (stage ≥ 2, own 25% budget). Violation events are only logged. Skipped with `--no-arb`. |

On exit (Ctrl+C, SIGTERM or `--duration`) the bot cancels all open orders (unless
`--keep-orders`), writes the final state, flushes the recorder and stops the feed.

---

## 5. One trading loop, step by step (`FairValueBot.step`)

1. **Pause check.** If `src/files/PAUSED` exists, the bot sends one cancel-everything and
   does nothing until the file is removed (`python src/trading_bot.py resume`).
2. **Mode.** `day` until 2026‑11‑03 18:00 ET, `night` until 2026‑11‑04 12:00 ET, then
   `closed`. In `closed` it cancels everything once and stops.
3. **Fair values.** `BlendedFairValue.markets(ids)` returns a `MarketFV` per market:
   - Fetch the Kalshi and Polymarket books in bulk.
   - Per venue: drop the venue if it is stale (>60 s; 15 s at night) or not sane; compute
     the microprice; convert to logit; weight = trust·depth/spread².
   - Combine the venues and run a 1‑D **Kalman filter in logit space**. Jump detection:
     an innovation above k·σ resets the variance.
   - For the ~66 House districts, blend with the model probability:
     `fv = σ((1−w)·logit(fv_ext) + w·logit(p_model))`. w is 0.10, or 0.25 when the books
     are wide or stale. When |p_model − fv_ext| > 0.20, w = 0 and `disagreement` is set.
   - No external quote means no fair value, and the market is not traded.
4. **Factor model update.** The betas are recomputed when fv moves more than 0.02 or every
   60 s. At night, races with fv outside [0.02, 0.98] count as "called" and get β = 0.
5. **SIG books.** `SigBooks.refresh()` fetches only "dirty" markets: those flagged by the
   WebSocket `bookDirty`, never fetched, or at most every 5 min when idle. It goes in
   priority order (position, open orders, edge) and stays within the books-pool budget.
6. **Which markets to process.** Markets whose book was just refreshed, whose fv moved at
   least 0.005 or changed state, or that were deferred last loop.
7. **Per market, `market_plan(m, r, sig_bid, sig_ask, held_yes, night)`.** Here
   r = `inventory.reservation_price(e).r`.
   - `thr = max(0.02, fv_sigma)` and `h = max(0.015, fv_sigma)`.
   - **Take:** if `ask < r − thr`, buy YES at the ask. If `bid > r + thr`, sell YES (or buy
     NO) at the bid. Each take is 2,000 shares.
   - **Make:** quote a bid at `r − h` and an ask at `r + h`, 500 shares per side. A quote
     never crosses the SIG book, and there is no quote on a side that is taking.
   - **Half size** on disagreement or when fv is outside [0.03, 0.97].
   - **Skip** (cancelling our quotes) when there is no fv, the fv is stale, or there is no
     r.
   - At night, a Kalman jump means cancel everything in that market first.
8. **Diff against the resting orders.** A quote already resting at the same price is kept.
   Everything else of ours in that market is cancelled. Two or more cancels in a market
   where every order is ours become one `cancel_all`.
9. **Rate-budget fit.** Groups that only cancel go first, then the rest by best edge.
   Whatever doesn't fit in this window is deferred whole to the next loop.
10. **Sizing.** Places are sorted by edge per unit of capital. Each one is shrunk by:
    - `inventory.max_exposure(req)`, which applies the class position cap, the national
      cap |E + resting + β·q| ≤ E_MAX and the class capital cap (8k; 12k for
      chamber-control classes; 15k for called races at night);
    - `capital.check(req)`, which applies the committed-capital schedule and keeps
      ≥ 5,000 free cash;
    - the go-live ramp stage (`ramp.py`): size multiplier, market limit, quotes allowed or
      not, and a 5‑min warm-up for the first burst.

    When cash is the binding limit, `capital.plan()` cancels the worst-edge resting orders
    so better orders can go out next loop.
11. **Send.** Each order is added to the inventory as *pending*, so later checks see its
    capital, then submitted to the executor. The bot waits for the accepted or rejected
    replies before sleeping.

---

## 6. Modules in more detail

### 6.1 `supermarket_client.py`: `SuperMarket`
- A synchronous REST client over `http.client` with pooled connections. Reads
  `SUPERMARKET_API_KEY` from `.env`.
- Retries only the codes the docs mark retryable. Every HTTP attempt takes a slot from the
  attached `RateLimiter`.
- Methods:
  - account, tournament, markets, `get_prices` (bulk, 100 ids per call), orderbook,
    trades, history;
  - `place_order`, `place_batch`, `place_multi_leg`, `cancel_order`, `cancel_all`,
    `cancel_everything`;
  - positions, fills, pnl, relationships, constraints, realtime token.
- **Parsing of Position/Fill fields is in one place:** `POSITION_FIELDS`, `FILL_FIELDS`,
  `position_costs_by_side()` and `NO_COST_IS_YES_PRICE`. These come from the docs and
  still have to be verified against live replies (TICKET‑002).

### 6.2 `supermarket_realtime.py`: `RealtimeFeed`
- Supabase Realtime over WebSocket, on a daemon thread, using a 3‑hour JWT from REST that
  is refreshed automatically.
- Channels: `user:{profile}` (fills, order updates, settlements), `tournament:{id}`
  (`market_batch` with `bookDirty[]` for all markets), and
  `relationships:violations:{id}`.
- Emits `Event(kind, ...)` with kind one of `account`, `market`, `violation`, `resync`.
- **There is no replay buffer.** After every reconnect, or a gap detected from revision
  numbers, it emits `resync` and consumers must re-read REST.
- `strategy_bot.FeedRouter` fans the events out:
  - account and resync go to the executor;
  - market and resync go to SigBooks;
  - violation goes to the arb bot.

### 6.3 `rate_limiter.py`: `RateLimiter`
- Mirrors the server's fixed window: 100 per ~60.5 s, of which 95 are usable.
- Three pools:
  - `cancel`: 20 reserved, and it can borrow anything left over;
  - `sync`: 10 (positions, orders, balance, token), with a floor of 4 that cancels can't
    borrow;
  - `books`: the remaining 65, shared by book reads and new orders.
- `acquire()` blocks before the limit is hit; `fits()` and `available()` let callers plan
  without blocking.
- On a 429, every pool except the cancel reserve pauses until the window resets.

### 6.4 `capital.py`: `CapitalManager` and the deleveraging math
- `committed = positions at cost + resting collateral`, and
  `free cash = REST balance − resting collateral`. The second term is skipped if
  `cash_excludes_resting` turns out to be true (still to be verified).
- Cap on committed capital, as a share of 100k:

  | Period | Cap | Phase |
  |---|---|---|
  | Until 2026‑11‑01 00:00 ET | 80% | `before` |
  | Then until 11‑03 18:00 ET | linear from 80% down to 60% | `ramp` |
  | Election night, until 11‑04 12:00 ET | 95% | `night` |
  | After that | 0 | `closed` |

  Free cash must always stay ≥ 5,000.
- `check(req)` returns the largest quantity that fits. `plan()` decides which candidate
  orders to fund and which resting orders to cancel.
- `edge_per_capital`: a YES buy at p earns (r−p)/p. For a NO, (p−r)/(1−p).
- `deleverage_plan()` frees capital when above the cap:
  - It sells converged winners first, then the positions with the least remaining edge
    per capital.
  - Sells are resting limits at r that don't cross the spread. Only in the last 6 h before
    election night may they cross, at most 0.02 from fv.
  - It never sells a position whose edge is above the median just to free cash.

### 6.5 `inventory.py`: `InventoryManager`
- Holds positions (YES and NO shares and cost, per side), open orders (`OrderRecord`,
  including *pending* ones not yet acknowledged), classes and limits.
- `on_report()` applies fills and order updates from the executor. Realized P&L on a sell
  is `proceeds − proportional cost`.
- `sync()` replaces state with REST and logs discrepancies.
- Persists state to `src/files/inventory.pkl`; a dry run uses `inventory_dryrun.pkl`.
- `max_exposure(req)` checks every cap ("bucket") the order touches and returns
  `max_quantity`, `max_scale` and `binding` (which cap bit).
- `reservation_price(e)` has two methods:
  - **simulation:** when every held contract is a House district covered by
    `EDA/sim_winners.npz`, C comes from the simulation itself;
  - **factor:** otherwise
    `r = p − γ(β·E·σ_N² + same-race exact term + q·v)`, with σ_N = 3.40 points.
- Also provides `pnl(e)` (realized, unrealized at the best bid, and profit locked by
  YES+NO pairs), `remaining_edge` and `converged`.

### 6.6 `factor_exposure.py`: `FactorModel`
- Classifies the 237 titles into office, state, district and party direction.
- Picks a beta per contract, using the first source that applies:
  1. the simulation's `beta_dem` (House districts);
  2. market-implied `sign·λ·φ(Φ⁻¹(p))/σ_office`;
  3. 0 for Independent markets, markets with no nominee, and called races.
- Provides `national_exposure()`, the covariance helpers, `derive_gamma()` and
  `implied_target_sizes` (the target position ≈ edge/(γ p(1−p)); for example, a 0.05 edge
  at p = 0.5 gives about 8,000 shares).

### 6.7 `executor.py`: `Executor`
- Every bot submits `OrderRequest`s (place, multi_leg, cancel, cancel_all,
  cancel_everything) to one queue.
- Each drain sends, in order:
  1. cancels first, in parallel, on their own thread pool;
  2. urgent places (takes) alone or in their own batch;
  3. multi-legs, one call each;
  4. the other places packed into batches of 50.
- Replies go back as `ExecutionReport`s to the bot's inbox: REST accepted or rejected
  first, then fills and updates from the WebSocket matched by order id.
- On `resync` it reconciles open orders with one REST list. Batch reply parsing
  (`_split_batch_result`, `_order_ids_in`) still has to be verified live.

### 6.8 Bots (`strategy_bot.py`, `trading_bot.py`, `deleverage_bot.py`, `arb_bot.py`)
- `StrategyBot` is the base class:
  - an inbox;
  - `send()`, which registers places as pending in the inventory;
  - `wait_replies()`;
  - `run()`, which loops step → wait → sleep, logging and swallowing exceptions;
  - sizing helpers.
- `FairValueBot` (alias `TradingBot`) is the strategy in §5. Its CLI:
  `python src/trading_bot.py kill | resume | sizes`.
- `DeleverageBot` applies `deleverage_plan` every 60 s and replaces or cancels its own
  sells. Once a day it runs a liquidity check using depth books.
- `RelationshipArbBot` (TICKET‑066): at most one party wins a race, so when the YES bids
  of a race's markets sum above 1 + `min_edge`, buying NO on all of them at those bids
  locks in Σbid − 1 per unit. Detection reads the `SigBooks` cache (0 requests); each
  attempt confirms with one orderbook per leg, then one multi-leg, at most 3 attempts per
  window. Own budget (25% of the starting balance) kept out of `CapitalManager.committed()`
  via `excluded`; its shares (`reserved()`, ledger `src/files/arb_pairs.json`) are never
  sold by the fair-value or deleverage bots. Stage 2 and 3 only. No ALL relationships
  exist (GET /relationships empty), so violation events are only logged.

### 6.9 `ramp.py`: go-live stages (TICKET‑043)
The stage is stored in `src/files/STAGE`. Only `python -m src.main --stage N` writes it,
and a missing file means stage 0.

| Stage | Orders | Size | Markets | Other limits |
|---|---|---|---|---|
| 0 | none | — | — | — |
| 1 | takes only | ×0.10 | ≤ 20 | both venues fresh, no disagreement, committed ≤ 10% |
| 2 | takes + quotes, arb on | ×0.5 | all eligible | — |
| 3 | full | ×1 | all | — |

A dry run uses a fixed stage, 3 by default. Every start spreads the first burst of orders
over 5 minutes.

### 6.10 Data and research side
- `data/all_markets/market_map.csv` is the join key for everything:
  `sm_exchange_id`, race, state, district, party, `kalshi_ticker`, `polymarket_token_yes`,
  and the `exclude_kalshi`/`exclude_polymarket` flags.
  - The exclusion flags are set by the resolution-rule check (TICKET-023). As of the
    latest check no market is excluded; Georgia and chamber control are included.
  - 233 of 237 markets are mapped to Polymarket. The four Alaska markets are Kalshi-only.
- House model (`EDA/`):
  - It is a mixed model of district margin on partisan lean, incumbency and a national
    year effect.
  - The national environment comes from the RCP generic ballot (D+8.3 on 30 Sep) with a
    bias correction.
  - It runs a 200k Monte Carlo with national (Student‑t), state and district errors.
  - Output: `p_dem` per district, `beta_dem`, and the simulation file used for C.
  - In the leave-one-year-out backtest the model is slightly overconfident and
    R-leaning, which is why `p_dem_slope1` is the column used.

---

## 7. Configuration (`src/config.py`, `CONFIG` dict)

| Group | Key values |
|---|---|
| Risk | `gamma` 2.5e‑5, `national_limit` (E_MAX) 4000, class capital caps 8000/12000/15000 |
| Trading rule | take ≥ max(0.02, fv_sigma), quote r ∓ max(0.015, fv_sigma), take 2000, quote 500, tick 0.005, loop 5 s |
| Fair value | blend w 0.10/0.25, max_disagreement 0.20, stale_after 60 s (15 s at night) |
| Capital | starting 100k, schedule 80%→60%→95%→0, min_free_cash 5000, `cash_excludes_resting` False (unverified) |
| Rate limit | 100/60.5 s, margin 5, cancel reserve 20, sync 10 (floor 4) |
| Sync | REST every 60 s, recheck 5 s after a discrepancy |
| Ramp | stage table, warm-up 300 s |
| Dates | phase_switch 2026‑11‑03 18:00 ET, trading_close 2026‑11‑04 12:00 ET |

The Kalman parameters (Q, R scale, k) live in `fair_value.Params`. They are first guesses
and not calibrated (TICKET‑023).

---

## 8. How to run

```
scripts\run_bot.bat                      dry run (default): real reads, orders only logged
scripts\run_bot.bat --live --stage 1     live trading at go-live stage 1
scripts\run_bot.bat --stage 2            change the stage of the running bot (file)
scripts\run_bot.bat --kill               cancel every open order + pause all bots
python src/trading_bot.py resume         remove the pause file
python src/dashboard.py                  http://localhost:8050 (reads bot_state.json)
python -m pytest tests/offline           offline tests (no API key)
SUPERMARKET_LIVE_TRADING=1 python -m pytest -m trading   live order tests
```

Logs go to `src/files/logs/main_*.log`. Use only one process per API key, because the
rate limit is per key.

---

## 9. Status and known gaps (as of 2026-10-01)

**Works and is tested:**
- the REST client and market data (live);
- the rate limiter (measured live);
- bulk SIG books (live);
- external fair values (live);
- the whole decision pipeline (≈ 284 offline tests);
- dry runs on the real books with no 429s.

**Not yet verified:**
- Nothing has been traded yet. The tournament was in draft, and every order returned 403.
- The parsers for batch replies, fills/order updates, Position fields, the sign of
  `quantity`, NO cost and whether the balance excludes resting orders are all unverified
  (TICKET‑002, checklist in `scripts/live_check.md`).
- Inventory, P&L and capital are only right once these are confirmed.

**Gaps:** see `text-files/readiness_report.md` and ROADMAP.md.
- No watchdog for dead tasks (TICKET‑037).
- No automatic kill switch or loss limit (TICKET‑015).
- No alerting (TICKET‑038).
- The dry run never simulates fills (TICKET‑039).
- Resting quotes tie up nearly all capital (TICKET‑040).
- Parameters are uncalibrated (TICKET‑023).
- Relationship classes are interim (TICKET‑008).
- The arbitrage bot only trades race pairs; the relationship-violation payload is still unknown.
- The reservation price is missing the state factor for mixed portfolios (TICKET‑031).

---

## 10. Gotchas when reasoning about the code

- **Prices are always the YES price,** even for NO orders. NO cost = 1 − price.
- **"Sell YES" without holdings is not possible;** the code turns it into "buy NO"
  (`_sell` in trading_bot.py).
- **Pending orders** have ids starting with `PENDING` (`inventory.PENDING`). They count
  toward the caps but can't be cancelled until acknowledged.
- **Every API call costs rate budget,** including in a dry run, which counts its fake
  writes too. When proposing changes, count the requests.
- **The dashboard and other tools must not call the API** while the bot runs. They read
  `bot_state.json`.
- **Times:** ET is EDT (UTC−4) until 2026‑11‑01, then EST (UTC−5). The election-night
  dates in config use EST.
- **Ticket rules:** new work gets a ticket in ROADMAP.md. Finished tickets move to
  CHANGELOG.md. Commits are in Italian with the ticket number, and have no AI attribution.
