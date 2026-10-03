# Live check at the open (TICKET-002)

The `midterm-elections` tournament leaves `draft` on **2026-10-01 16:00 UTC** (18:00 Rome,
12:00 ET). Before that every order gets `403 "Tournament has not started yet"`.

Run everything from the project root with the python of the conda env `sigtrading`
(`C:\Users\nicol\miniconda3\envs\sigtrading\python.exe`, written `python` below; never
conda base). In PowerShell: `conda activate sigtrading` first, or
`Set-Alias python $env:USERPROFILE\miniconda3\envs\sigtrading\python.exe`. The bot itself:
`scripts\run_bot.bat [args]` (Git Bash: `scripts/run_bot.sh [args]`). Stop the trading
process (`python -m src.main`) first: the rate limit is per API key, and the tests use
their own client, so two processes would share the 100 requests per window.

Each step says what to look at and where to change the code if it differs. Every field
name to fix is in one place:

| What | Where |
|---|---|
| Position / Fill field names | `POSITION_FIELDS`, `FILL_FIELDS` in `src/supermarket_client.py` |
| NO cost convention | `NO_COST_IS_YES_PRICE` in `src/supermarket_client.py` |
| batch / multi-leg reply shape | `_split_batch_result`, `_order_ids_in`, `_item_error` in `src/executor.py` (and the fake replies in `src/dry_run.py`) |
| order status values | `CLOSED_STATUSES` in `src/executor.py`, `_update_order` in `src/inventory.py` |
| order rows from REST | `_parse_order` in `src/inventory.py` |
| violation event / payload | `VIOLATION_EVENT` in `src/arb_bot.py` |
| `bookDirty[]` items | `parse_book_dirty` in `src/sig_books.py` |
| relationship classes | `src/relationship_classes.py` (interim) -> `GET /relationships` (TICKET-008) |
| cash excludes resting orders | `CONFIG["cash_excludes_resting"]` in `src/config.py` |
| rate-limit pools | `CONFIG["rate_limit"]`, `pool_for` in `src/rate_limiter.py` |

---

## 0. The tournament is open

```powershell
python -c "import sys; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; t=S().get_tournament('midterm-elections'); print(t['status'], t.get('startDate'), t.get('myBalance'))"
```

- [ ] status is no longer `draft` (expect `active`); `myBalance` = 100000.

## 1. The trading test suite

PowerShell:
```powershell
$env:SUPERMARKET_LIVE_TRADING = "1"; python -m pytest -m trading -v; Remove-Item Env:SUPERMARKET_LIVE_TRADING
```
Git Bash:
```bash
SUPERMARKET_LIVE_TRADING=1 python -m pytest -m trading -v
```
All orders are quantity 1 at the far edge of the book (buy YES at 0.005 / buy NO at a
YES price of 0.995) and are cancelled on teardown. Then the read-only suite:
```powershell
python -m pytest -m "not trading" -v
```

- [ ] `test_batch_orders_and_split` passes: **orderId in batch responses** sits where
      `_order_ids_in` finds it (docs: `{results: [{index, ok, status, data}]}`, id expected
      in `data.orderId`). If it fails, print the raw reply and fix `_split_batch_result` /
      `_order_ids_in`, and make `DryRunClient.place_batch` return the same shape.
- [ ] `test_multi_leg` and `test_multi_leg_through_executor_is_tracked` pass: **one order id
      per leg** in multi-leg replies (`{results: [{index, data: MultiLegOrderData}]}`). If
      fewer ids than legs, `InventoryManager.on_report` falls back to a sync: OK but slow.
- [ ] `test_executor_urgent_batch_and_cancel` passes: **orderId and status values in
      WebSocket order updates** reach the executor. Note every `status` value seen and add
      the closed ones to `CLOSED_STATUSES`.
- [ ] `test_inventory_sync_parses_real_payloads` passes with no "unparseable order" warning:
      order rows from `GET /orders` have `id`, `exchangeId`, `side`, `action`, `quantity`,
      **`priceLimit`** (the docs' name; `_parse_order` reads `priceLimit` then `price`).

## 2. WebSocket payloads (fills, order updates, violations, bookDirty)

Terminal A: print everything the account, tournament and violation channels send.
```powershell
python -c "import sys,json,logging; sys.path.insert(0,'src'); logging.basicConfig(level=logging.INFO); from supermarket_client import SuperMarket as S; from supermarket_realtime import RealtimeFeed as F; sm=S.for_tournament('midterm-elections'); f=F(sm); f.subscribe_user(); f.subscribe_tournament(sm.tournament_id); f.subscribe_violations(sm.tournament_id); f.start(); [print(e.kind, e.topic, e.event, json.dumps(e.payload)[:1500], flush=True) for e in iter(f.events.get, None)]"
```
Terminal B: one resting order and its cancel (no fill):
```powershell
python -c "import sys; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; from executor import _order_ids_in as ids; sm=S.for_tournament('midterm-elections'); r=sm.buy('1077','yes',1,price=0.005); print(r); print(sm.cancel_order(next(ids(r))[0]))"
```

- [ ] `account_batch.orderUpdates[]`: the order id key (`orderId`? `id`?) and the `status`
      values (open / cancelled / filled / ...). Fix `_item_order_id(..., allow_id=True)` and
      `CLOSED_STATUSES` if needed.
- [ ] the `delivery` object (`revision`, `previousRevision`) is under `payload.delivery`.
- [ ] `tournament:{id}` sends `market_batch` with **`bookDirty[]`**: note whether the items are
      exchange ids, market ids or objects. `parse_book_dirty` accepts ids or `{exchangeId}`;
      if they are MARKET ids, map them to exchange ids (one exchange per market here).
- [ ] **Relationship-violation event name and payload** on `relationships:violations:{id}`:
      wait for one (they follow price moves; may take a while). Record the event name in
      `arb_bot.VIOLATION_EVENT` and implement trading on it. Until then violation events
      are only logged (the arb bot trades race pairs from the books, TICKET-066). On
      2026-10-03 GET /relationships was empty, so none may ever come.

**Fills (optional, costs at most ~1 SUSQie)**: to see a fill, a Position and the cost
fields you need a trade. If you accept that, in terminal B buy 1 YES at the best ask and
sell it back at the best bid (check the book first; pick a liquid market):
```powershell
python -c "import sys; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; sm=S.for_tournament('midterm-elections'); print(sm.get_best_bid_ask('1077'))"
python -c "import sys; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; sm=S.for_tournament('midterm-elections'); b,a=sm.get_best_bid_ask('1077'); print(sm.buy('1077','yes',1,price=a))"
python -c "import sys,json; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; sm=S.for_tournament('midterm-elections'); print(json.dumps(sm.get_positions('midterm-elections'),indent=1)[:3000]); print(json.dumps(sm.get_fills('midterm-elections', max_items=3),indent=1))"
```
Repeat with 1 NO (`sm.buy('1077','no',1,price=b)`, i.e. YES price at the bid) to see NO rows.
Then close both positions (`sm.close_position('1077','yes')`, `sm.close_position('1077','no')`).

- [ ] **Fill price fields** in `account_batch.fills[]` and `GET /portfolio/fills`: the key
      (`price`?) and whether a NO fill's price is the YES price (expected, docs: all prices
      YES-denominated). Fix `FILL_FIELDS["price"]`.
- [ ] **Sign of quantity**: Position `quantity` +YES / −NO, Fill `quantity` negative for NO.
      If a NO position comes back with positive quantity and a `side` field, `position_side_qty`
      already handles it; otherwise fix `POSITION_FIELDS["quantity"]`.
- [ ] **Position field names used by sync() and position_cost()**: `exchangeId`, `quantity`,
      `costBasis`, `avgCost`, `lots[{side, quantity, entryPrice}]`. For the NO row: is
      `avgCost` (and `entryPrice`) the price paid per NO share, or the YES price? Set
      `NO_COST_IS_YES_PRICE` (False = paid per share of the row's own side).
- [ ] Does holding YES and NO on the same exchange net out (one row, net quantity) or show
      both? (Affects the "locked by pairs" P&L only.)

## 3. GET /relationships format (replaces the interim classes of TICKET-008)

```powershell
python -c "import sys,json; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; sm=S.for_tournament('midterm-elections'); r=sm.get_relationships(limit=20); print(json.dumps(r,indent=1)[:6000]); print(json.dumps(sm.get_constraints(violationsOnly='true'),indent=1)[:3000])"
python src/relationship_classes.py
```

- [ ] `data[].type`, `nodes[].{exchangeId, role, outcome}`, `isExhaustive`, `status`: do the
      D/R pairs of a race appear as one relationship? Compare with the 117 interim classes
      printed by `relationship_classes.py`; if they agree, build the classes from the API
      (TICKET-008), keeping sign +1 / −1 / 0 for D / R / Independent.

## 4. Do orders count against the same rate-limit budget?

Wait at least 61 s with nothing running on the key, then (≈ 97 requests, 1 resting order):
```powershell
python -c "import sys,time; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; from executor import _order_ids_in as ids; sm=S.for_tournament('midterm-elections', max_retries=0); n=1; [sm.get_account() for _ in range(95)]; n+=95; r=sm.buy('1077','yes',1,price=0.005); n+=1; print('order ok after', n, 'requests'); [print(i, sm.get_account() and 'ok') for i in range(4)]; print(sm.cancel_order(next(ids(r))[0]))"
```
If it stops on a 429 before the cancel, wait 61 s and cancel the 1-share order:
```powershell
python -c "import sys; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; sm=S.for_tournament('midterm-elections'); print(sm.cancel_all(exchange_id='1077'))"
```
(`for_tournament` itself costs 1 request.) Expected if orders share the budget: the order
goes through as request 97 and a 429 arrives around request 101 (the 4 extra GETs).
If the GETs after the order all pass and the 429 only comes later, orders have their own
budget: then `pool_for` should stop putting POST /orders in the books pool and the pools
in `CONFIG["rate_limit"]` can grow.

- [ ] orders share the 100 / window budget (yes / no)
- [ ] any 429 body or header on orders that differs from GETs (`Retry-After`)

## 5. Does the cash balance already exclude resting orders?

```powershell
python -c "import sys,time; sys.path.insert(0,'src'); from supermarket_client import SuperMarket as S; from executor import _order_ids_in as ids; sm=S.for_tournament('midterm-elections'); a=sm.get_available_balance(); r=sm.buy('1077','yes',1000,price=0.01); time.sleep(2); b=sm.get_available_balance(); print('before', a, 'resting', b, 'diff', a-b if isinstance(a,(int,float)) and isinstance(b,(int,float)) else '?'); print(sm.cancel_order(next(ids(r))[0])); time.sleep(2); print('after cancel', sm.get_available_balance())"
```
A resting buy of 1000 YES at 0.01 ties up 10 SUSQies.

- [ ] balance drops by 10 while the order rests -> the exchange holds the collateral back:
      set `"cash_excludes_resting": True` in `src/config.py`.
- [ ] balance unchanged -> leave `False` (free cash = balance − resting collateral).
- [ ] note which endpoint gave the number (`/portfolio/collateral` field or `GET /account`
      `balance`); `get_available_balance` tries collateral first.

## 6. After the fixes

```powershell
python -m pytest -m offline
python -m src.main --dry-run --stage 1 --duration 900   # dry run at stage 1, nothing sent
```
Check the log in `src/files/logs/` (budget per pool every window, no 429, no "unparseable")
and `src/files/bot_state.json`. Only then go live through the ramp (TICKET-043, never
advanced automatically; `src/files/STAGE`, missing = 0):

```powershell
scripts\run_bot.bat --live --stage 1     # x0.10 sizes, <= 20 markets, takes only, <= 25% capital
scripts\run_bot.bat --stage 2            # from another terminal, when Nicola decides
scripts\run_bot.bat --stage 3            # full size
scripts\run_bot.bat --stage 0            # back to verification: no new orders
```
The first loop's orders are spread over 5 minutes, best edge first.

## 7. Alerts and uptime (TICKET-037 / TICKET-038)

The watchdog (`src/watchdog.py`) checks every 10 s that no task has ended and that each
loop's heartbeat is fresh (`CONFIG["watchdog"]`). On a failure it cancels every order (even
with `--keep-orders`), sends an urgent alert and exits with code **2**. Phone alerts
(`src/alerts.py`) go out in live mode (dry run: add `--alerts`):

| Event | Priority |
|---|---|
| bot started / stopped normally | default |
| watchdog trip, crash, exit with a failure, cancel-all failed on exit | urgent |
| manual kill (`--kill`, `trading_bot.py kill`) | urgent |
| pause file seen, >= 90% of markets with stale external books, new 429s | high (same alert at most every 10 min) |

Setup, once:
1. **ntfy** (push): install the *ntfy* app on the phone, subscribe to a long random topic
   name (anyone who knows it can read the alerts), e.g. `sig-bot-7f3k2q9x`.
2. **healthchecks.io** (dead-man switch: crash, PC asleep, network down): free account,
   new check with **period 1 minute, grace 3 minutes**, notifications to the phone (its
   own app, email, or the same ntfy topic via the ntfy integration). The bot pings every
   minute while healthy, `/start` at start-up and `/fail` on a failed exit.
3. In `.env` (see `.env.example`):
   ```
   NTFY_TOPIC=sig-bot-7f3k2q9x
   HEALTHCHECK_URL=https://hc-ping.com/<uuid>
   ```
4. Test: `python -m src.alerts test`. The phone gets a notification and the check turns
   green.
5. **No sleep.** While the bot runs it asks Windows not to sleep (`SetThreadExecutionState`).
   That doesn't cover closing the lid or a manual sleep, so on mains power also run:
   ```powershell
   powercfg /change standby-timeout-ac 0
   powercfg /change hibernate-timeout-ac 0
   ```
   and set "When I close the lid: Do nothing" (Control Panel > Power Options).
6. A watchdog exit is not restarted automatically. Read the log, fix the cause, restart.

Election night (3-4 Nov): a home PC still loses power and network. An always-on cloud VM
is the safer host; that is TICKET-054 (not done).
