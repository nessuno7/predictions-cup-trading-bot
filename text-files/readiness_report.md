# Live-trading readiness report

Date: 2026-10-01, 14:10 UTC (the tournament opens at 16:00 UTC).
Scope: `src/` (main, bots, executor, inventory, capital, fair value, rate limiter), the
dry-run logs in `src/files/logs/`, `bot_state.json`, ROADMAP.md, `scripts/live_check.md`.

## Verdict

**Not ready for unattended live trading. Ready for a dry run now, the live check at 16:00 UTC,
and then supervised live trading at small size.**

The pipeline is complete and tested offline: fair value → reservation price → orders →
rate-limited executor → inventory → capital schedule → deleveraging → state file/dashboard.
All **284 offline tests pass**, and dry runs against the real books show no 429s and no errors.

The problem is that most of the code that turns exchange replies into positions, cash and
order state has **never seen a real reply**. Every order has returned 403 so far because the
tournament is in `draft`. If one field name or sign convention is wrong, the bot
miscounts its inventory or capital, and every risk limit is built on top of those numbers.

## What works (verified)

| Area | Status |
|---|---|
| REST client, auth, market data, portfolio reads | Live-tested (tests 01–03) |
| Rate limiter (100/60.5 s, cancel/sync/books pools, 429 handling) | Live-measured, offline-tested |
| SIG books via bulk `/exchanges/prices` (3 requests for 237 markets) | Live-verified |
| External fair value (Kalshi + Polymarket, Kalman, microprice) | Live-verified; 233/237 markets mapped |
| Model blend for 66 House districts (backtested 2018–2024) | Done |
| Reservation price, national factor exposure, E_MAX, class caps | Offline-tested |
| Capital calendar 80% → 60% → 95% → 0, deleveraging bot | Offline-tested |
| Kill switch (manual), cancel-all on exit, dry-run mode with separate state | Working |
| WebSocket feed with reconnect and lost-batch detection | Offline + realtime tests |

## Blockers: must be done before `--live`

1. **TICKET-002: verify the parsers on the live API** (`scripts/live_check.md`). Unverified:
   - where `orderId` appears in batch replies
   - fill and order-update payloads, and the `status` values
   - Position/Fill field names (`POSITION_FIELDS`, `FILL_FIELDS`)
   - the sign of `quantity`
   - whether NO cost is quoted as a YES price (`NO_COST_IS_YES_PRICE`)
   - whether the balance already excludes resting collateral (`cash_excludes_resting`)
   - whether orders share the rate-limit budget
   - the format of `bookDirty[]`

   Every item on this list feeds positions, P&L, the capital check or the budget.
2. **TICKET-023 (1): check the resolution rules.** The fair value is built from Kalshi and
   Polymarket. If any market resolves differently from the SIG "Info" tab, the "edge" there
   is just a rules mismatch. Exclude those markets before trading them.
3. **Inventory reconciliation after the first fills.** Once a few real orders have filled,
   `inventory.sync()` must report zero discrepancies against REST positions, and our P&L
   must match the platform's. Until then, treat every cap as unreliable.

## High risk: should be fixed before running unattended

4. **No task supervision (new, TICKET-037).** `main.run()` waits only on the stop signal.
   If the executor task dies, the bots keep queuing orders that nobody sends. If the
   inventory loop dies, positions go stale while quoting continues. Nothing restarts the
   task, stops the process or cancels orders. Needed: a watchdog that checks every
   task's `done()` and each loop's heartbeat age, and on failure runs cancel-all and exits.
5. **No automatic kill switch (TICKET-015).** The only stop is manual. Missing:
   - a max daily loss or drawdown limit
   - a trip on the order-reject rate
   - a max orders/fills per minute
   - a stop when every external book is stale (today this skips markets one by one, but
     never halts)
   - a stop when inventory and REST disagree
6. **No alerting (new, TICKET-038).** The bot runs on a Windows PC. If the process
   crashes, the PC sleeps, the network drops or the kill switch fires, nobody is told.
   Election night (3–4 Nov) needs uptime and a phone notification. At minimum: disable
   sleep, add an alert on exit/kill/watchdog, and consider a small always-on VM.
7. **The dry run never fills (new, TICKET-039).** `DryRunClient` keeps fake orders open
   forever, so the fill → position → P&L → capital → deleverage path has only run with
   test fakes. The first real fills will be the first end-to-end run. Options: add a
   paper-fill simulator (fill when the SIG book trades through our price), or go live at
   tiny size first (see the plan below).

## Medium: affects P&L, not safety

8. **Resting quotes use up all the capital (new, TICKET-040).** In the 06:19 UTC dry run
   there were 399 resting orders, 79.7k committed against an 80k cap, and **0 positions**.
   500 × 2 quotes on ~200 markets fill the whole cap with collateral. Every take must
   first cancel quotes through `CapitalManager.plan()`, which costs a loop and cancel
   budget. Quotes also sit at a fixed size where the edge is tiny. Fixes: quote only where
   |fv − SIG mid| or the spread is worth it, or put a cap on collateral for quotes.
   `cash_excludes_resting` (TICKET-002) may change these numbers.
9. **Take orders are plain limit orders.** The API has no IOC, so an unfilled remainder
   rests at the take price until the next loop cancels it (≥ 5 s, longer if the budget
   defers the market). This is acceptable, but the leftover counts as a resting order.
10. **The parameters are uncalibrated (TICKET-023 (2)).**
    - Q, R, k and staleness are first guesses.
    - `quote_spread` is a constant.
    - γ was calibrated on external spreads (1¢), not on SIG books.
    - E_MAX 4,000 and the 8k/12k/15k class caps were chosen, not tested.
11. **Interim relationship classes (TICKET-008).** Netting and the class caps come from the
    market map, not from `GET /relationships`.
12. **State factor missing from the mixed-portfolio reservation price (TICKET-031).** Error
    up to ~0.0014, against a penalty of ~0.002.

## Missing features (no safety impact)

- **Arbitrage bot is a skeleton.** It logs violations and never trades. Needs the event
  name and payload (TICKET-002), then `relationshipConstraint` (TICKET-010).
- **Alaska markets (368, 369, 377, 378) have no Polymarket price** (TICKET-021). They
  run on Kalshi only.
- **Missing endpoints:** markets/{id} `overround`/`hasArbitrageOpportunity` (TICKET-009),
  offset pagination (TICKET-012), `expirationDate` (TICKET-014).
- **Environment:** the `sigtrading` conda env has no pytest. The tests run on base Python
  (`C:\Users\nicol\miniconda3\python.exe`), as `live_check.md` says.

## What a "real" engine would have on top of this

- **Supervisor/watchdog** with heartbeats, auto-flatten on failure, and restart with state
  recovery: open orders from REST at startup, fill replay from `seen_fills`.
- **Pre-trade risk gate in the executor**, independent of the bots:
  - per-order max notional
  - price-band check (never more than X from fv)
  - fat-finger and duplicate checks
  - global orders/minute

  Today the limits live in the bots, so a buggy bot can bypass them.
- **Post-trade controls:** realized and unrealized loss limits, a position-vs-REST
  reconciliation alarm, a fill-rate anomaly check (adverse selection: fills right before
  the fv moves against us).
- **Monitoring and alerting:** phone/email push on kill, crash, loss limit, stale feeds or
  429s, plus a log of every decision with its inputs (fv, r, book) so trades can be audited.
- **Paper trading/replay:** record SIG + external books, then replay them through the bot
  with a fill model to calibrate γ, thresholds and Q/R/k (TICKET-023).
- **Deployment:** always-on host, a process manager that restarts on crash, secrets outside
  the repo, and a clock-sync check (the calendar logic depends on the wall clock).
- **Runbook:** what to do on election night if the feed drops, the API returns 5xx, or a
  race is called while we hold the wrong side.

## Suggested go-live plan for today

1. **Now → 16:00 UTC:** run `python -m src.main --duration 1800` (dry run) and read the log.
2. **16:00:** stop the bot and run `scripts/live_check.md` step by step. Fix the parsers and
   re-run the offline tests.
3. Dry run again on the open books for about 30 min and check that the planned orders make
   sense (sizes, prices, no crossing).
4. **First live session, attended, at reduced size.** Override in `src/config.py`:
   - `quote_size` 50, `max_take_size` 200
   - `class_capital_cap` 1,000
   - `national_limit` 500

   Keep `python -m src.main --kill` ready in a second terminal.
5. After a few hours, check that `inventory.sync()` shows no discrepancies, P&L matches
   the platform, and there are no unexplained rejects. Then add the watchdog and
   auto-kill (TICKET-037, TICKET-015) and scale sizes up step by step.
