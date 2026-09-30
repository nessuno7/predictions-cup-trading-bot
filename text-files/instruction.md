# Super Market API — Participant Reference (non-admin)

> Condensed reference for the Super Market prediction-market API, trimmed to what a **participant (non-admin) key** can use.
> Admin-only material has been removed: `POST /markets`, `PATCH /markets/{id}`, the `admin` scope, and all `/dmm/*` endpoints.
> **Coverage note:** Only the Markets section was fully expanded in the source. For Exchanges, Orders, Relationships, Portfolio, Account, Tournaments, Realtime and Leaderboards, parameters and response schemas are **not** documented here unless mentioned in the overview text. Check the live docs for those.

---

## 0. Quick Facts (cheat sheet)

| Item | Value |
|---|---|
| Base URL | `https://www.thesuper.market/api/v1` |
| Auth header | `Authorization: Bearer <key>` **or** `X-API-Key: <key>` |
| Format | JSON in/out; timestamps ISO-8601 UTC |
| Price range | `0.005`–`0.995`, on a `0.005` tick (limit orders) |
| Market order | Omit `price`, or `price: 1` (buy) / `price: 0` (sell) |
| Price convention | Always **YES-denominated** in `[0, 1]`. NO cost per share = `1 - price` |
| Quantity | Always positive; `side` (`yes`/`no`) + `action` (`buy`/`sell`) set direction |
| Orders target | `exchangeId` (never `marketId`) |
| Idempotency | `idempotencyKey` **required** on `POST /orders`, `/orders/batch`, `/orders/multi-leg` |
| Pagination | `limit` + opaque `cursor`; response has `pagination.hasMore`, `pagination.nextCursor` |
| Page size cap | Typically 200 for history endpoints; `GET /markets` max 100 |
| Realtime token life | 3 hours |
| Idempotency lease | 90 seconds |
| Batch limit | 50 orders (`/orders/batch`), 10 legs (`/orders/multi-leg`) |

---

## 1. Data Model

```
Market (container)
├── exchanges[]                 ← tradable contracts
│   ├── Binary: 1 exchange (YES/NO)
│   ├── Multi-outcome: N exchanges (mutually exclusive)
│   └── Each exchange: option, orderbook, trades
└── market_nodes[]              ← composite markets only
    ├── operator node (AND / OR / NOT / IF) → children
    └── contract node (leaf) → maps to an Exchange
        └── contract_details: { instrument, strike, comparison, date }
```

- **Market**: a container for one or more tradable outcomes (e.g. a question).
- **Exchange**: the API's name for a tradable contract. All orders, trades and positions reference an `exchangeId`. Each exchange has an `option` label (e.g. `"YES"`, `"Trump"`, `"Over 3.5"`).
- **Market Nodes**: a boolean logic tree. Operators (`AND`, `OR`, `NOT`, `IF`) combine leaf contract nodes. Simple and multi-outcome markets have flat node structures.
- **Relationships (ALL = Advanced Logic Linking)**: cross-market logical links.
  - `GET /relationships`: the canonical engine-owned graph.
  - `GET /relationships/graph`: traverses the graph from a market.
  - `GET /relationships/constraints`: engine-evaluated price constraints, with suggested corrective trades.
- **Tournament**: an isolated context with a virtual currency (e.g. "SIG Coins") and its own orderbooks.
- **Context**: the pricing/trading scope a market is seen in. It is `public` (tournament `null`) or a specific tournament.

---

## 2. Authentication & Keys

- All endpoints require an API key.
- Keys are SHA-256 hashed before storage, so a key **cannot be recovered**. Copy it at creation.
- Keys owned by org members are automatically bound to that org. Removing a member from the org revokes their bound keys.

**Generating a key:** Settings → API Keys → Generate New Key → name it and select scopes → copy it immediately.

### Scopes (participant)

| Scope | Grants |
|---|---|
| `read` | GET: market data, prices, orderbooks, positions, fills, transaction history |
| `trade` | POST / DELETE: place and cancel orders |

Any combination of scopes is allowed. A missing scope returns `403 INSUFFICIENT_SCOPES`.

### What a participant key can do

- use `/account`
- read markets and exchanges
- place single, batch and multi-leg orders
- inspect and cancel orders
- read leaderboards, tournaments and relationships
- mint `/realtime/token`
- read portfolio endpoints after enrolling in their resolved tournament (collateral needs only read scope)

---

## 3. Errors

Every error response has this shape:

```json
{ "error": { "code": "<CODE>", "message": "<human-readable>", "details": { } } }
```

**Branch on `code`**, which is stable. The `message` is free-form and may change.

| Code | Status | Meaning | Retry? |
|---|---|---|---|
| `MISSING_API_KEY` | 401 | No auth header | No |
| `INVALID_API_KEY` | 401 | Key not recognised | No |
| `API_KEY_REVOKED` | 401 | Key revoked | No |
| `API_KEY_EXPIRED` | 401 | Past `expires_at` | No |
| `UNAUTHORIZED` | 401 | Upstream auth failed (engine lost auth context); not a client-key problem | Investigate |
| `INSUFFICIENT_SCOPES` | 403 | Missing scope (`details.required`, `details.missing`) | No |
| `ACCOUNT_BANNED` | 403 | Account banned | No |
| `FORBIDDEN` | 403 | Generic, e.g. not a tournament member, or another user's order | No |
| `TERMS_NOT_ACKNOWLEDGED` | 403 | Current terms not accepted (`details.missingDocuments`) | No |
| `RATE_LIMITED` | 429 | Per-key rate limit exceeded | **Yes, back off** |
| `INVALID_JSON` | 400 | Body not valid JSON | No |
| `INVALID_ID` | 400 | Bad path-param ID | No |
| `INVALID_CURSOR` | 400 | Bad pagination cursor | No |
| `VALIDATION_ERROR` | 400 | Body/query validation failed (incl. off-tick prices) | No |
| `NOT_FOUND` | 404 | Missing or not accessible | No |
| `CONFLICT` | 409 | State conflict; also idempotency key reused with a **different** payload | No |
| `REQUEST_IN_FLIGHT` | 409 | Same idempotency key still executing | **Yes, after 90 s, same key and payload** |
| `RELATIONSHIP_VIOLATION` | 422 | Legs violate an active ALL relationship's membership or price rule | No |
| `DATABASE_ERROR` | 500 | Underlying DB error | Investigate |
| `INTERNAL_ERROR` | 500 | Unexpected failure | Investigate |
| `ORDER_STATUS_UNKNOWN` | 502 | Engine may have accepted the order but didn't confirm | **Check positions, or retry with the same key** |
| `TX_CONFLICT` | 503 | Serializable transaction conflict | **Yes, exponential backoff** |
| `SERVICE_UNAVAILABLE` | 503 | Engine, reporting or another service temporarily down | **Yes, exponential backoff** |

---

## 4. Rate Limits & Retry Rules

1. Rate limits apply **per API key**. A `429 RATE_LIMITED` means back off and retry.
2. **Idempotency keys:**
   - Generate one key per logical operation.
   - Reuse it **only** when retrying the identical payload.
   - A completed retry replays the stored response.
   - Reusing a key with a changed payload returns `409 CONFLICT`.
3. **Batch retries:**
   - Item order is preserved.
   - A retry resumes only the indexes whose prior result was 429 or 5xx.
   - A batch can return `503` if it hits its time budget. Orders already placed are kept, so **retry with the same key** to resume.
4. **502 `ORDER_STATUS_UNKNOWN`:** the order may already have been placed. Check positions, or retry with the same idempotency key. This will not double-place.
5. **503 `TX_CONFLICT` / `SERVICE_UNAVAILABLE`:** transient. Use exponential backoff with jitter (e.g. 100 ms → 200 ms → 400 ms).
6. **Don't auto-retry other 4xx errors.** Only 429 and `409 REQUEST_IN_FLIGHT` are retryable.
7. **Don't tight-poll.** Use Realtime feeds as invalidation hints, then reconcile with REST.

---

## 5. Tournament / Context Resolution

This is the most common source of bugs.

| Key type | `GET /markets` without `tournamentId` | Singular reads & orders without `tournamentId` | Plain `/portfolio/*` |
|---|---|---|---|
| **Unbound** | Public global markets (context `tournament: null`) | Public context | Public global |
| **Org-bound** | One deduplicated row per market across **all** accessible org tournaments, with a `contexts[]` entry for each | Org's **default** tournament | Org's **default** tournament |

- **Org default tournament:** whichever tournament the org has designated. If none is designated, it falls back to the org's **Ongoing Play** tournament. The default **may be finite** (not Ongoing Play).
- **Rule of thumb:** pick a `contexts[i].tournament.id` and pass it as `tournamentId` on every discovery, price, orderbook and order call.
- `/portfolio/positions`, `/pnl`, `/history`, `/settlements` and `/transactions` **don't accept** `tournamentId`. They always report the default.
  - For a non-default tournament, use `GET /tournaments/{slug}/portfolio/*` instead.
  - Only `/portfolio/collateral` and `/portfolio/fills` take `tournamentId`.
- **Membership:**
  - Account reads need no enrolment.
  - The five default-scoped portfolio reads require membership in the default tournament.
  - Fills require membership in the requested (or default) tournament.
  - Collateral needs only read scope.
  - Auto-signup enrolment may already cover membership. Otherwise eligible users are enrolled just in time on their first order.
- **`GET /account` balance:**
  - Org key: the default tournament's balance. Before enrolment, this is the tournament's *initial* virtual balance.
  - Unbound key: the public-global cash balance.
  - For an explicit tournament balance, use `GET /tournaments/{slug}`.
- **Market groups:** Markets present only through a bound market group aren't listed until they are assigned to the tournament.

---

## 6. Quickstart (zero → placed order)

```bash
BASE="https://www.thesuper.market/api/v1"
KEY="<your key>"

# 1. Verify key (needs read scope)
curl -s "$BASE/account" -H "Authorization: Bearer $KEY"

# 2. Discover a market and choose a context
MARKETS="$(curl -s "$BASE/markets?limit=20" -H "Authorization: Bearer $KEY")"
MARKET_ID="$(printf '%s' "$MARKETS" | jq -r '.data[0].id')"
EXCHANGE_ID="$(printf '%s' "$MARKETS" | jq -r '.data[0].exchanges[0].id')"
TOURNAMENT_ID="$(printf '%s' "$MARKETS" | jq -r '.data[0].contexts[0].tournament.id')"
TOURNAMENT_SLUG="$(printf '%s' "$MARKETS" | jq -r '.data[0].contexts[0].tournament.slug')"
# For an unbound key, tournament is null: omit tournamentId below.

curl -s "$BASE/markets/$MARKET_ID?tournamentId=$TOURNAMENT_ID" -H "Authorization: Bearer $KEY"
curl -s "$BASE/tournaments/$TOURNAMENT_SLUG" -H "Authorization: Bearer $KEY"

# 3. Check price
curl -s "$BASE/exchanges/$EXCHANGE_ID/orderbook?tournamentId=$TOURNAMENT_ID" -H "Authorization: Bearer $KEY"
curl -s "$BASE/exchanges/$EXCHANGE_ID/price?tournamentId=$TOURNAMENT_ID"     -H "Authorization: Bearer $KEY"

# 4. Place a limit order (needs trade scope)
ORDER_KEY="$(uuidgen)"
curl -s -X POST "$BASE/orders" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d "{\"idempotencyKey\":\"$ORDER_KEY\",\"exchangeId\":\"$EXCHANGE_ID\",\"side\":\"yes\",\"action\":\"buy\",\"quantity\":100,\"price\":0.42,\"tournamentId\":\"$TOURNAMENT_ID\"}"
# Response includes: orderId, open (true if resting), quantityTraded, fillPrice

# 5. Track / cancel
curl -s "$BASE/orders/1001"           -H "Authorization: Bearer $KEY"
curl -s "$BASE/orders/1001/fills"     -H "Authorization: Bearer $KEY"
curl -s -X DELETE "$BASE/orders/1001" -H "Authorization: Bearer $KEY"
```

### `POST /orders` body fields

| Field | Type | Notes |
|---|---|---|
| `idempotencyKey` | string | Required. One per logical order |
| `exchangeId` | string | Required |
| `side` | `"yes"` \| `"no"` | Direction |
| `action` | `"buy"` \| `"sell"` | |
| `quantity` | number | Always positive |
| `price` | number | Optional. `0.005`–`0.995` on a `0.005` tick. Omit for a market order |
| `tournamentId` | uuid | Optional. Defaults per section 5 |

---

## 7. Common Bot Workflows

### Market-making / quoting
1. Bracket the spread with a YES and a NO order via `POST /orders/multi-leg`. This is atomic: all legs land or none do.
2. To re-quote, call `POST /orders/cancel-all` with `{ "exchangeId": "36" }` (or `marketId`), then re-post. Don't cancel order by order.
3. Handle each cancel-all response before re-posting:
   - **200**: safe to re-post.
   - **503 `SERVICE_UNAVAILABLE`**: the sweep paused. `error.details` shows how many orders were cancelled and how many remain unconfirmed. Retry the same cancel-all with backoff.
   - **207 / 422**: the orders listed in `errors` were **not** cancelled. Confirm with `GET /orders?status=open`, scoped to the same exchange or market, that none remain open before re-posting, so quotes never stack.

### Bulk entry
- `POST /orders/batch` handles **up to 50** orders.
  - Each order is attempted independently, so partial success is possible and returns `207`.
  - Orders are placed serially under a time budget and may return `503` partway through. Retry with the same `idempotencyKey` to resume.
  - Size batches to the latency you observe.
- `POST /orders/multi-leg` handles **up to 10** legs, all-or-nothing (e.g. a hedged pair).

### Position monitoring
- `GET /portfolio/positions` shows open exposure. `GET /portfolio/pnl` shows realized and unrealized P&L.
- Page through `GET /portfolio/fills` or `GET /orders/{id}/fills` to confirm executions.
- For non-default tournaments, use `/tournaments/{slug}/portfolio/*` (see section 5).

### Tournament trading
1. Resolve a slug with `GET /tournaments/{slug}` to get its UUID `id`.
2. Pass that `id` as `tournamentId` on discovery, price/orderbook reads and orders.

### Event-driven loop
1. Establish initial state via REST.
2. Subscribe to `user:{profile_id}` (for `account_batch`) and `market:{exchange_id}` (for `market_batch`).
3. **Mandatory:** re-sync via REST on every reconnect, token refresh, socket error or revision gap.

---

## 8. Realtime (WebSocket)

- Runs on **Supabase Realtime private broadcast channels**, with server-signed payloads.
- Events are grouped into **250 ms batches** that keep the full trade, fill and order payloads.
- Each topic has `revision` and `previousRevision`. A mismatch means **refetch REST before acting**. (Engine sequence bounds are provenance only, not the gap counter.)
- Delivery is **best-effort with no replay buffer**. Never use it as a substitute for REST sync.
- In `trades[]` and `fills[]`, `price` is YES-denominated `[0, 1]`. For NO, the effective cost is `1 - price`.
- The old per-item event names still work temporarily. **Use the batch events.**

### Channels

| Channel | Event | Payload | Access |
|---|---|---|---|
| `market:{exchange_id}` or `market:{market_id}:combined` | `market_batch` | `trades[]`, `bookDirty[]`, `marketSettled[]` (each `{ marketId, tournamentId, settledWith, at }`; `settledWith` = `REFUND` for refunds) | Any token holder |
| `user:{profile_id}` | `account_batch` | `fills[]`, `orderUpdates[]`, `settlements[]`, `refunds[]`, `collateralChanges[]` | Private (token's `realtime_profile_id`) |
| `leaderboard:all` | tick | — (debounce, then refetch `GET /leaderboards`) | — |
| `relationships:violations` | constraint evaluation | Emitted after a fill leaves a touched ALL relationship violated (global scope) | Public |
| `relationships:violations:{tournamentId}` | constraint evaluation | Tournament-scope violations | Membership-gated |

**Violation channels** fire at most once per relationship id per scope per batch. Satisfied constraints emit nothing, so confirm a violation has cleared with `GET /relationships/constraints`.

### Setup

```bash
curl -s -X POST "$BASE/realtime/token" -H "Authorization: Bearer $KEY"
# → { "token", "expiresAt", "supabaseUrl", "anonKey", "channels": { "user": "user:<profile_id>" } }
```

Tokens expire after **3 h**. Mint a new one before expiry and call `setAuth` again.

```js
import { createClient } from "@supabase/supabase-js";

const { token, anonKey, supabaseUrl, channels } = await fetch("/api/v1/realtime/token", {
  method: "POST",
  headers: { Authorization: `Bearer ${API_KEY}` },
}).then((r) => r.json());

const supabase = createClient(supabaseUrl, anonKey);
await supabase.realtime.setAuth(token); // all channels are private

supabase
  .channel(channels.user, { config: { private: true } })
  .on("broadcast", { event: "account_batch" }, ({ payload }) => {
    payload.fills.forEach(onFill);
    payload.orderUpdates.forEach(onOrderUpdate);
    payload.settlements.forEach(onSettled);
  })
  .subscribe();

supabase
  .channel("market:36", { config: { private: true } })
  .on("broadcast", { event: "market_batch" }, ({ payload }) => {
    payload.trades.forEach(onTrade);
    if (payload.bookDirty.length) refetchOrderBook();
  })
  .subscribe();
```

---

## 9. Pagination & Coverage

- History list endpoints return bounded pages (`limit`, typically capped at 200).
- Continue with `?cursor=<pagination.nextCursor>` while `pagination.hasMore` is true.
- The optional `coverage` object contains:
  - `complete`: whether the requested window is fully covered.
  - `projectedThroughSequence`: the newest engine event reflected in the read models.
- **Price history:**
  - Without `from`, it returns the **newest** `limit` buckets.
  - With `from`, it serves forward from `from`.
  - Truncation is signalled by `coverage.complete = false`, not by an error.

---

## 10. Endpoint Reference

### 10.1 Markets (read-only for participants)

#### `GET /markets` — List markets
The canonical discovery endpoint. See section 5 for scoping.

| Query param | Type | Notes |
|---|---|---|
| `limit` | int 1–100 | Page size |
| `cursor` | string | From a previous response |
| `tournamentId` | uuid | Limit to one accessible tournament context |
| `search` | string | Case-insensitive title keyword |
| `sort` | enum | `recent`, `trending`, `closing`, `oldest` |
| `status` | enum | `open`, `closed`, `settled`, `resolved` (deprecated alias of `settled`), `any` |
| `category` | enum | `sports-outcome`, `election-outcome`, `economic-indicator`, `financial-product`, `freeform`, `existing-market`, `corporate-earnings`. Composite markets mixing types match none; use `is_composite` |
| `ids` | string | Comma-separated market IDs |
| `is_composite` | `"true"`/`"false"` | Multi-condition markets |
| `is_multi_outcome` | `"true"`/`"false"` | More than one exchange |

Responses: `200`, `400`, `500`. Equivalent slug-based view: `/tournaments/{slug}/markets`.

**Response shape:**
```json
{
  "data": [{
    "id": "26",
    "title": "Will US unemployment rate be below 4% on Jan 1, 2026?",
    "thumbnailUrl": "https://...webp",
    "status": "open",
    "createdAt": "2025-06-14T00:19:53.022Z",
    "settlementDate": "2026-01-01T04:59:00.000Z",
    "settledWith": "YES",
    "settledOn": "2026-01-02T12:00:00.000Z",
    "categories": ["Economic Indicator"],
    "isComposite": true,
    "isMultiOutcome": true,
    "exchanges": [{ "id": "36", "option": "YES", "latestPrice": 0.42, "initialPrice": 0.5 }],
    "contexts": [{
      "type": "public",
      "tournament": {
        "id": "550e8400-...", "slug": "sig-tournament", "name": "SIG Quarterly Season",
        "currencyName": "SIG Coins", "isOngoingPlay": false
      },
      "exchanges": [{ "id": "36", "latestPrice": 0.42 }]
    }],
    "creator": { "id": "string", "username": null }
  }],
  "pagination": { "total": 142, "limit": 20, "hasMore": true, "nextCursor": null }
}
```

#### `GET /markets/{id}` — Get market
- Same scoping as `GET /markets`. Optional `tournamentId`.
- Returns a single market object with the same shape as a `data[]` item above.
- Responses: `200`, `400`, `404`, `500`.

#### `GET /markets/{id}/orderbook` — Market orderbook
Returns YES-perspective orderbooks for **every exchange** in the market, plus the overround.

| Query param | Notes |
|---|---|
| `tournamentId` | Optional explicit context |
| `depth` | 1–200 (default 20). Price rungs per side, per exchange |

- **Org keys:** one `contexts[]` entry per accessible tournament. The top-level fields mirror the default tournament if the market is attached there, otherwise the first context.
- **Responses:** `200`, `400`, `404`, `500`, `503` (orderbook temporarily unavailable).

```json
{
  "exchanges": [{
    "exchangeId": "36", "option": "YES", "impliedProbability": 0.55,
    "bids": [{ "price": 0.55, "quantity": 600 }],
    "asks": [{ "price": 0.55, "quantity": 600 }]
  }],
  "overround": 1.05,
  "hasArbitrageOpportunity": false,
  "contexts": [{ "type": "public", "tournament": { "...": "..." }, "orderbook": { "exchanges": [], "overround": 1.05, "hasArbitrageOpportunity": false } }]
}
```

#### `GET /markets/{id}/nodes` — Resolution logic tree
- Contract nodes contain settlement dates and outcomes.
- Operator nodes (`AND`/`OR`/`NOT`) combine them.
- Optional `tournamentId`.
- Responses: `200 { "market_id": "26", "root": {}, "contexts": [...] }`, `400`, `404`, `500`.

### 10.2 Exchanges *(details not in source)*
An exchange is the atomic tradable contract. These endpoints provide price snapshots, depth and OHLCV candles.

| Method | Path | Purpose (inferred from name/overview) |
|---|---|---|
| GET | `/exchanges` | List exchanges |
| GET | `/exchanges/{id}/price` | Price snapshot (accepts `tournamentId`) |
| GET | `/exchanges/{id}/orderbook` | Orderbook depth (accepts `tournamentId`) |
| GET | `/exchanges/{id}/price-history` | OHLCV candles; newest buckets unless `from` is given |
| GET | `/exchanges/{id}/trades` | Trade tape |
| GET | `/exchanges/prices` | Multiple price snapshots |

### 10.3 Orders *(details partially in source)*

| Method | Path | Purpose |
|---|---|---|
| POST | `/orders` | Place a limit or market order (see section 6 for the body) |
| GET | `/orders` | List orders (e.g. `?status=open`, scoped by exchange or market) |
| POST | `/orders/batch` | Up to 50 independent orders; `207` on partial success |
| POST | `/orders/multi-leg` | Up to 10 legs, atomic |
| GET | `/orders/{id}` | Order detail |
| DELETE | `/orders/{id}` | Cancel one order |
| POST | `/orders/cancel-all` | Cancel all, scoped by `{ "exchangeId" }` or `{ "marketId" }`; returns 200 / 207 / 422 / 503 |
| GET | `/orders/{id}/fills` | Fills for an order (paginated) |

### 10.4 Relationships (ALL) *(details not in source)*

| Method | Path | Purpose |
|---|---|---|
| GET | `/relationships` | Canonical engine-owned relationship graph |
| GET | `/relationships/graph` | Traverse the graph from a market |
| GET | `/relationships/constraints` | Engine-evaluated price constraints and suggested corrective trades |

### 10.5 Portfolio *(details not in source)*
Read-only views of the authenticated user's portfolio. See section 5 for scoping.

| Method | Path | Takes `tournamentId`? |
|---|---|---|
| GET | `/portfolio/collateral` | Yes (read scope only) |
| GET | `/portfolio/positions` | No (default tournament) |
| GET | `/portfolio/pnl` | No |
| GET | `/portfolio/history` | No |
| GET | `/portfolio/transactions` | No |
| GET | `/portfolio/settlements` | No |
| GET | `/portfolio/fills` | Yes |

### 10.6 Account

| Method | Path | Purpose |
|---|---|---|
| GET | `/account` | Profile and balance (see section 5 for which balance) |

### 10.7 Tournaments *(details not in source)*
Private tournaments with isolated virtual-currency orderbooks.

| Method | Path |
|---|---|
| GET | `/tournaments` |
| GET | `/tournaments/{slug}` (resolve slug → UUID; balance) |
| GET | `/tournaments/{slug}/markets` |
| GET | `/tournaments/{slug}/markets/{id}` |
| GET | `/tournaments/{slug}/leaderboard` |
| GET | `/tournaments/{slug}/seasons` |
| GET | `/tournaments/{slug}/portfolio/positions` |
| GET | `/tournaments/{slug}/portfolio/transactions` |
| GET | `/tournaments/{slug}/portfolio/fills` |
| GET | `/tournaments/{slug}/portfolio/history` |
| GET | `/tournaments/{slug}/portfolio/settlements` |
| GET | `/tournaments/{slug}/portfolio/pnl` |
| GET | `/tournaments/{slug}/me/smart-score` |

### 10.8 Realtime

| Method | Path | Purpose |
|---|---|---|
| POST | `/realtime/token` | Mint a 3-hour JWT plus Supabase connection info (see section 8) |

### 10.9 Leaderboards

| Method | Path |
|---|---|
| GET | `/leaderboards` |

---

## 11. Gotchas Checklist

- [ ] Orders use `exchangeId`, not `marketId`.
- [ ] Prices are YES-denominated. NO cost = `1 - price`.
- [ ] Limit prices are on a 0.005 tick within [0.005, 0.995]. Off-tick returns `400`.
- [ ] Use a fresh `idempotencyKey` per logical order, and reuse it only for identical retries.
- [ ] On `502 ORDER_STATUS_UNKNOWN`, don't use a new key. Check positions or retry with the same key.
- [ ] With org keys, always pass `tournamentId` explicitly to avoid silently using the default tournament.
- [ ] Plain `/portfolio/*` shows the **default** tournament. Use `/tournaments/{slug}/portfolio/*` for others.
- [ ] After cancel-all returns 207/422/503, verify no orders remain open before re-quoting.
- [ ] Realtime is hints only. Always reconcile via REST after a reconnect, token refresh or revision gap.
- [ ] Refresh the realtime token before its 3-hour expiry.
- [ ] Only retry 429, `409 REQUEST_IN_FLIGHT`, 502 (same key) and 503.
