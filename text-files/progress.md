# Progress

_Last updated: 2026-09-30_

## Project layout

```
sig_trading/
├── .env                      API key (SUPERMARKET_API_KEY), never commit
├── pytest.ini
├── CLAUDE.md                 working rules for Claude Code (not committed)
├── ROADMAP.md                open tickets
├── CHANGELOG.md              completed work
├── src/
│   ├── supermarket_client.py    REST wrapper
│   ├── supermarket_realtime.py  WebSocket feed
│   ├── executor.py              order executor shared by all bots
│   ├── inventory.py             positions, orders, exposure limits
│   ├── files/                   runtime state (inventory.pkl), not committed
│   └── supermarket_example.py   original API example (unchanged reference)
├── tests/
│   ├── test_01..06_*.py         live tests against the real API
│   └── offline/                 tests with fakes, no key needed
└── text-files/
    ├── instruction.md           API reference
    ├── ideas.txt                strategy notes
    └── progress.md              this file
```

## Architecture

```
 strategy bots ──OrderRequest──▶ Executor ──REST──▶ Super Market API
      ▲                          │   ▲                     │
      └──ExecutionReport (inbox)─┘   └── RealtimeFeed ◀─WebSocket (fills, order updates)
                                 │
                                 └─listener──▶ InventoryManager ◀──REST sync (positions, open orders)
```

## What's built

### `src/supermarket_client.py`: REST wrapper
- **Coverage:** one `SuperMarket` class for every endpoint a participant key can use: account, markets, exchanges, orders, portfolio, tournaments, relationships, realtime token.
- **Order calls:** `buy`/`sell` (limit if you give a price, market if not), `place_batch` (up to 50), `place_multi_leg` (up to 10, all-or-nothing), `cancel_order`, `cancel_all`, `close_position`.
- **Emergency stop:** `cancel_everything()` (or `cancel_all(everything=True)`) cancels every open order in the tournament, then re-checks and raises `CANCEL_INCOMPLETE` if any survive. It has to be asked for explicitly, so `cancel_all()` with a missing id still raises instead of wiping the book. Bots can send `OrderRequest.cancel_everything(bot_id)` through the executor.
- **Retries:** only the errors the docs call safe to retry (429, 409 in-flight, 502, 503), with increasing waits. A 429/502/503 from a proxy without the JSON error body is retried too, and `Retry-After` is respected. `REQUEST_IN_FLIGHT` keeps retrying for up to 95 s (the docs' 90 s lease) instead of giving up after about 20 s. A retry reuses the same idempotency key, so an order can never be placed twice.
- **Cancel after a lost reply:** if a cancel timed out and the resend gets 404/409, the client checks the order; if it's no longer open, the cancel counts as done.
- **Price and quantity checks:** `round_price()` snaps to the 0.005 tick. Off-tick prices are rejected before anything is sent (including sub-tick ones like 0.4251, which used to get through), and on-tick prices are sent exactly (no `0.42000000000000004`). `price=1` on a buy / `price=0` on a sell are allowed as market orders, per the docs. Quantity must be a whole number in 1..2147483647 (7.0 is sent as 7).
- **Positions:** read per the docs, `{positions: [...], summary}` with signed `quantity` (+YES / −NO). `get_position`/`close_position` and the inventory sync derive the side from the sign (they used to look for a `side` field that doesn't exist, so `close_position` never sold anything and sync saw no positions).
- **Other schema fixes (2026-09-30):** `get_prices` splits lists longer than the 100-id limit; `get_price_history(resolution=, from_=, to=, limit=)` and `get_trades(from_=, ...)` (`from` is a Python keyword); `list_exchanges`, `get_relationships`, `get_relationship_graph` now default to the client's tournament; a non-JSON success reply raises `SuperMarketError("INVALID_RESPONSE")`; order parsing reads `priceLimit`; a NO fill with negative `quantity` is counted by magnitude.
- **Tournament:** the one you set on the client is added to every call that accepts it.
- **Connection reuse:** each thread keeps one HTTPS connection open and reuses it. If the server has closed an idle connection, the client reconnects and resends once, which is safe because the idempotency key doesn't change. `close()` and `with SuperMarket() as sm:` release the connections. Measured: ~259 ms → ~210 ms median per request.
- **Balance:** `get_available_balance()` returns `balance` from `GET /account`. This was confirmed live, where `/portfolio/collateral` turned out to be a list, empty with no positions.

### `src/supermarket_realtime.py`: WebSocket feed
- **Connection:** talks to Supabase Realtime directly using `websockets`, on a background thread.
- **Upkeep:** heartbeat every 25 s, token renewed 10 minutes before its 3-hour expiry, reconnect and rejoin of every channel after a drop.
- **Resync events:** emitted after a (re)connect, a token renewal, or a missed batch, meaning "re-read state over REST". Missed batches are detected from `payload.delivery.revision` / `previousRevision`, where the docs put them (before 2026-09-30 it read the top level, so gaps were never caught).
- **Refused joins:** a channel whose join is refused (or that gets `phx_error`/`phx_close`) is retried in the background with a growing delay (1 s up to 30 s), without blocking the reader.
- **Output:** events go to a queue by default, or to any callback (`sink`). The executor uses the callback.

### `src/executor.py`: one executor shared by all bots
- **Draining:** it waits until the queue has something, then takes everything. Cancels go first, urgent orders go out immediately one by one, multi-leg orders are one atomic call each, and everything else is packed into batches of 50.
- **No blocking:** each group runs on its own, so a slow batch never delays an urgent order.
- **Replies:** each bot gets its REST reply in its own inbox. A partly failed batch is split so each bot gets only its own result.
- **WebSocket updates:** fills and order updates go to the bot that owns the order. A fill that arrives before the REST reply is held until the owner is known, and the `accepted` report always arrives first.
- **Reconnects:** after one, every open order is re-read over REST and the owner gets a `reconciled` report.
- **Listeners:** `add_listener()` lets other components (the inventory) see every report. A listener that crashes never blocks delivery.
- **Network failures:** a failure after all retries gives `rejected` with code `CLIENT_ERROR`. Resubmitting the same `OrderRequest` object is safe because its idempotency key is unchanged.

### `src/inventory.py`: positions, orders, exposure limits
- **Inventory:** per contract, YES shares minus NO shares. Buy YES +q, sell YES −q, buy NO −q, sell NO +q.
- **Relationship classes:** assigned by hand with `assign_class`, and each member gets +1 or −1. The class inventory is the sign-weighted sum of its members.
- **`max_exposure(order)`:** applies `abs(inventory + fill) <= MAX_POSITION` to the class, plus an optional per-contract cap.
  - It returns the largest allowed quantity, which is the "shrink to" size.
  - Your resting orders pushing the same way count as if filled. `include_resting=False` gives the plain formula.
  - Multi-leg hedges inside one class net out.
  - It also works on an existing order id.
- **Order tracking:** every order is tracked from executor reports. `sync()` replaces local state with REST data and records disagreements in `last_discrepancies`. Orders placed while a sync is running are protected from being wrongly closed.
- **Tables:** `to_dataframe()`, `orders_dataframe()`, and an optional CSV snapshot.
- **Disk state:** positions, orders, classes and limits are pickled to `src/files/inventory.pkl` after every report and sync (atomic write) and loaded at start-up; `state_path=None` keeps it in memory only. Pickle was the fastest to read back (~6 ms for 300 contracts / 3000 orders vs ~13 ms JSON or msgpack). REST still wins: the first `sync()` corrects whatever was loaded.
- **National factor (`src/factor_exposure.py`):** beta per contract to the national swing, E = Σ q·β, optional cap `set_limit("NATIONAL", E_MAX)` checked by `max_exposure` (binding `"national"`).
- **`reservation_price(exchange_id)`:** r = p − γ(Cq)_i, C from the House simulation or the factor model; bid/ask = r ∓ a constant spread until TICKET-023.

## Test status

| Suite | Count | Status |
|---|---|---|
| Offline (`tests/offline/`) | 117 | all pass, no key needed |
| Live, read-only | 31 | all pass with the real key |
| Live, places orders | 12 | skipped: needs `SUPERMARKET_LIVE_TRADING=1` **and** an open tournament |

```
python -m pytest                    # everything; order tests skip unless opted in
python -m pytest -m offline         # no network
python -m pytest -m "not trading"   # read-only against the real API
```
Order tests use quantity 1 at 0.005 (far from the market) and cancel their own orders on teardown, never `cancel_all`.

## Trading-test run (2026-09-29)
- **No orders could be placed.** The key's only tournament, **Midterm Elections** (`midterm-elections`), is still `draft` and opens **2026-10-01 16:00 UTC**. Until then every order returns `403 FORBIDDEN "Tournament has not started yet"`. Nothing was left open.
- **The order tests now check first.** They read the tournament's `status`/`startDate`/`endDate` and skip with that reason instead of failing.
- **Confirmed from real responses:**
  - **Batch reply.** A failure is HTTP 422 with `{"results":[{"index", "ok", "status", "data": {"error": "<text>"}}]}`. The error text sits under `data.error` as a plain string, and there's no top-level `error`. The executor's per-item parser now reads that format. Offline tests use the real payload.
  - **Multi-leg failure.** It comes back as `403 FORBIDDEN` with `details.leg` naming the failing leg.
  - **Tournament fields.** A tournament has `id, slug, name, status, startDate, endDate, initialBalance, currencyName ("SUSQies"), myBalance`. Starting balance is 100,000.

## Still unverified against the real API
The docs don't give these schemas, so the parsers accept several likely field names. They can only be checked once orders can be placed (after 2026-10-01 16:00 UTC).
- the per-item batch reply on **success** (where `orderId` sits in each item)
- `orderId` in WebSocket fills and order updates, and the order `status` values
- multi-leg replies giving one order id per leg
- the position and order field names used by `InventoryManager.sync()`. The read-only sync test passes, but the account currently holds no positions or orders, so the parsers haven't seen real rows yet.
- the event name on the relationship-violation channel

**Next step:** after the tournament opens (2026-10-01 16:00 UTC), run `SUPERMARKET_LIVE_TRADING=1 python -m pytest -m trading` and fix whichever parsers it points at.

## Open work

Tracked as tickets in `ROADMAP.md` (open) and `CHANGELOG.md` (done), per `CLAUDE.md`.
The API-doc review items, the "What's left" list and the ideas from `ideas.txt` are
TICKET-002 to TICKET-015 there.
