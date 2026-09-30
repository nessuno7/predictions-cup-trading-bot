# Super Market API — Request Schema Reference

Source: Super Market API v1.0.0 (OpenAPI 3.1.0). This document lists **request schemas only** (path/query/header parameters and request bodies) for every endpoint, plus the shared conventions needed to build valid requests. Response shapes are named, not expanded, except for a short appendix of core models.

---

## 0. Conventions

### Base URL
- Production: `https://www.thesuper.market/api/v1`

### Authentication (all endpoints)
One of:
- `Authorization: Bearer <key>`
- `X-API-Key: <key>`

### Scopes
| Scope | Grants |
|---|---|
| `read` | All `GET` endpoints |
| `trade` | `POST`/`DELETE` order placement and cancellation; `POST /markets`, `PATCH /markets/{id}` |
| `admin` | `/dmm/*`; key owner must also be platform admin or owner/admin of the target organization |

Endpoints marked **[ADMIN]** are unavailable to participant keys. **[PLATFORM ADMIN]** = platform administrators only.

### Notation
`name: type (constraints) [REQUIRED] — note`
- Fields without `[REQUIRED]` are optional.
- `enum(a|b)` = allowed values.
- `id-string` = numeric ID encoded as a string, pattern `^\d+$` (or `^[1-9]\d*$` where noted).
- `uuid` = string, format uuid. `date-time` = ISO-8601 UTC string.
- Boolean query flags are passed as the strings `"true"` / `"false"`.

### Tournament context rule (applies to all `tournamentId` params)
- Omitted + **unbound key** → public global context.
- Omitted + **organization-bound key** → collection endpoints (`/markets`, `/exchanges`) return all accessible org tournament contexts; singular reads, orders, portfolio reads → the organization's **default tournament**.
- Provided → that one explicit accessible tournament.

### Price rules (orders)
- Limit prices: multiples of `0.005`, range `0.005`–`0.995`. Off-tick → `400 VALIDATION_ERROR`.
- Market order: omit `price`, or `price: 1` with `action: "buy"`, or `price: 0` with `action: "sell"`.
- All prices are YES-denominated probabilities in `[0,1]`.

### Pagination
- Cursor endpoints: `limit` + opaque `cursor` (pass back `pagination.nextCursor`).
- Offset endpoints (noted): `limit` + `offset`.

### Idempotency
- `POST /orders`, `/orders/batch`, `/orders/multi-leg`: body `idempotencyKey` REQUIRED (string 1–255). Same key + same payload → replay; different payload → `409 CONFLICT`; in-flight → `409 REQUEST_IN_FLIGHT` (retry after 90 s).
- DMM liquidity POST: body `operationKey` REQUIRED (1–100), namespaced per mode.
- DMM liquidity DELETE, DMM relationship DELETE: optional `Idempotency-Key` header.
- DMM relationship POST: optional body `idempotencyKey` (1–255).
- DMM reset-balances: body `resetKey` REQUIRED (1–100).

### Error envelope (all errors)
```
{ "error": { "code": string, "message": string, "details"?: object } }
```
Branch on `code`. Codes: MISSING_API_KEY, INVALID_API_KEY, API_KEY_REVOKED, API_KEY_EXPIRED, UNAUTHORIZED (401); INSUFFICIENT_SCOPES, ACCOUNT_BANNED, ADMIN_REQUIRED, FORBIDDEN, TERMS_NOT_ACKNOWLEDGED (403); NOT_FOUND (404); CONFLICT, REQUEST_IN_FLIGHT (409); RELATIONSHIP_VIOLATION (422); RATE_LIMITED (429); INVALID_JSON, INVALID_ID, INVALID_CURSOR, VALIDATION_ERROR (400); DATABASE_ERROR, INTERNAL_ERROR (500); ORDER_STATUS_UNKNOWN (502); TX_CONFLICT, SERVICE_UNAVAILABLE (503).
Retry only: 429, 409 REQUEST_IN_FLIGHT, 502 ORDER_STATUS_UNKNOWN (same idempotency key), 503 (exponential backoff).

---

## 1. Shared Request Body Schemas

### OrderInput
```
exchangeId:     id-string [REQUIRED]
side:           enum(yes|no) [REQUIRED]
action:         enum(buy|sell) [REQUIRED]
quantity:       integer (>0, ≤2147483647) [REQUIRED]
price:          number (0..1; limit orders on 0.005 tick in 0.005..0.995) — omit for market order
expirationDate: date-time (future) — limit orders only
tournamentId:   string (tournament UUID)
```

### SingleOrderInput = OrderInput + 
```
idempotencyKey: string (1..255) [REQUIRED]
```

### MarketCreateInput
```
marketSubmission:       MarketSubmission [REQUIRED]
customThumbnailUrl:     string (uri) — previously uploaded thumbnail owned by the key's namespace
generateVideo:          boolean — free for org-bound keys
liquidityAmount:        number (≥0) — must be 0/omitted for org-bound keys
superSignal:            boolean — must be false/omitted for org-bound keys
isSignalAnonymous:      boolean
tournamentId:           string — attach to private tournament (requires admin)
tournamentInitialPrice: number (exclusive 0..1) — seed price for tournament book
globalTournamentId:     string — enrol in global tournament (requires admin)
makeTournamentOnly:     boolean — requires tournamentId or globalTournamentId (admin)
preserveSubmittedTitle: boolean — org-bound keys, single-contract markets only
```

### MarketSubmission
```
title:       string [REQUIRED]
isAnonymous: boolean
rootNode:    MarketNode [REQUIRED]
```

### MarketNode (recursive)
```
nodeType:          enum(operator|contract) [REQUIRED]
position:          integer [REQUIRED]
operator:          enum(AND|OR|NOT|IF) — required when nodeType=operator
title:             string
settlementDate:    date-time (future) — required for contract nodes except "Imported Market";
                   Corporate Earnings may omit only while needsEarningsDateMonitoring=true and earningsDate=null
contractType:      enum(Freeform|Election Outcome|Sports Outcome|Economic Indicator|Financial Product|
                        Corporate Earnings|Imported Market|Existing Market)
contractDetails:   MarketContractDetails
settlementOptions: string[] (e.g. ["YES"])
children:          MarketNode[] — required for operator nodes
```

### MarketContractDetails
Free-form object keyed by `contractType`; server-validated per type.
For `Existing Market`:
```
contractType:     "Existing Market" [REQUIRED]
marketId:         id-string (positive) [REQUIRED]
marketTitle:      string [REQUIRED]
exchangeId:       id-string (positive) [REQUIRED*]
settlementOption: string (exact, non-empty) [REQUIRED*]
```
*Selector-less legacy form allowed only when the referenced market has exactly one exchange.

### MarketCreateMultipartInput (multipart/form-data)
```
payload:   string [REQUIRED] — JSON string with the MarketCreateInput schema
thumbnail: binary — JPEG/PNG/WebP, ≤3 MiB
```

### DesignatedMarketMakerLiquidityLevel
```
price:    number (0.005..0.995, 0.005 tick) [REQUIRED]
quantity: integer (>0, ≤2147483647) [REQUIRED]
```

### AllRelationshipType (enum)
`monotonic | complementary | mutually_exclusive | implication | boolean_and | boolean_or | boolean_not | conditional_if | boolean_expression`

---

## 2. Markets

### GET /markets — List markets
Query:
```
limit:            integer (1..100, default 20)
cursor:           string
tournamentId:     uuid
search:           string — case-insensitive title search
sort:             enum(recent|trending|closing|oldest), default recent
status:           enum(open|closed|settled|resolved|any), default any — "resolved" = deprecated alias of settled
category:         enum(sports-outcome|election-outcome|economic-indicator|financial-product|freeform|existing-market|corporate-earnings)
ids:              string — comma-separated market IDs
is_composite:     enum("true"|"false")
is_multi_outcome: enum("true"|"false")
```
Response: `{ data: Market[], pagination: Pagination }`

### POST /markets — Create market [ADMIN] (scope `trade`; explicit tournament fields also need `admin`)
Query:
```
latestPrice:  string — decimal in (0,1); single seed price
latestPrices: string — comma-separated decimals in (0,1), one per settlement option; mutually exclusive with latestPrice
```
Body: `application/json` → **MarketCreateInput**, or `multipart/form-data` → **MarketCreateMultipartInput**
Response 201: `{ message: string, marketId: number }`

### GET /markets/{id} — Get market
Path: `id: string [REQUIRED]`
Query: `tournamentId: uuid`
Response: `Market`

### PATCH /markets/{id} — Replace market thumbnail [ADMIN] (scope `trade`)
Path: `id: string [REQUIRED]`
Body (one of):
- `application/json`: `{ thumbnailUrl: string (uri) [REQUIRED] }` (no additional properties)
- `multipart/form-data`: `{ thumbnail: binary [REQUIRED] }` (JPEG/PNG/WebP ≤3 MiB)
Response: `{ videoStillActive: boolean }`

### GET /markets/{id}/orderbook — Combined market orderbook
Path: `id: string [REQUIRED]`
Query:
```
tournamentId: uuid
depth:        integer (1..200, default 20) — rungs per side per exchange
```
Response: `CombinedMarketOrderbook & { contexts: MarketOrderbookContext[] }`

### GET /markets/{id}/nodes — Market node tree
Path: `id: string [REQUIRED]`
Query: `tournamentId: uuid`
Response: `{ market_id: string, root: object (recursive node tree), contexts: MarketReadContextDescriptor[] }`

---

## 3. Exchanges

### GET /exchanges — List exchanges
Query:
```
marketId:     id-string — mutually exclusive with ids
ids:          string — comma-separated exchange IDs, max 100
limit:        integer (1..200, default 50)
cursor:       string
tournamentId: uuid
```
Response: `{ data: ExchangeListItem[], pagination: {limit, hasMore, nextCursor} }`

### GET /exchanges/{id}/price — Price snapshot
Path: `id: string [REQUIRED]`
Query: `tournamentId: string (uuid)`
Response: `{ exchangeId, marketId, option, latestPrice, bestBid, bestAsk, spread }`

### GET /exchanges/{id}/orderbook — Exchange orderbook
Path: `id: string [REQUIRED]`
Query:
```
depth:        integer (1..200, default 20)
tournamentId: string (uuid)
```
Response: `{ exchangeId, marketId, depth, bids: {price,quantity}[], asks: {price,quantity}[], bestBid, bestAsk, spread }`

### GET /exchanges/{id}/price-history — OHLCV candles
Path: `id: string [REQUIRED]`
Query:
```
tournamentId: string (uuid)
resolution:   enum(1m|5m|1h|1d|1w), default 1h
from:         date-time (inclusive; floored to bucket). Omitted → newest `limit` candles
to:           date-time (exclusive), default now
limit:        integer (1..1000, default 200)
```
Response: `{ exchangeId, marketId, resolution, from, to, candles: Candle[], coverage: {complete, projectedThroughSequence} }`

### GET /exchanges/{id}/trades — Trade tape
Path: `id: string [REQUIRED]`
Query:
```
tournamentId: uuid
from:         date-time (inclusive)
to:           date-time (exclusive), default now
limit:        integer (1..200, default 50)
cursor:       string
```
Response: `{ exchangeId, marketId, from, to, data: ExchangeTrade[], pagination, coverage? }`

### GET /exchanges/prices — Bulk price snapshot
Query:
```
ids:          string [REQUIRED] — comma-separated exchange IDs, max 100
tournamentId: uuid
```
Response: `{ data: BulkExchangePrice[], missingIds: string[] }`

---

## 4. Orders (scope `trade` for POST/DELETE)

### POST /orders — Place order
Body: **SingleOrderInput**
Response: `{ orderId, exchangeId, open, quantityTraded, totalCost, fillPrice, all: AllExecutionEconomics|null, remainingQuantity?, action?, side?, price?, quantity?, terminalReasonCode? }`

### GET /orders — List orders
Query:
```
status:       enum(open|closed|expired|all), default open
exchangeId:   string
marketId:     string
limit:        integer (1..200, default 50)
cursor:       string
tournamentId: string
```
Response: `{ data: Order[], pagination, coverage? }`

### POST /orders/batch — Place up to 50 orders (best-effort, per-item results)
Body:
```
idempotencyKey: string (1..255) [REQUIRED]
orders:         OrderInput[] (1..50) [REQUIRED]
```
Response: `{ results: {index, ok, status, data}[] }` — HTTP 200 / 207 / 422 / 429 / 502 / 503

### POST /orders/multi-leg — Place up to 10 orders atomically
Body:
```
legs:                   OrderInput[] (1..10) [REQUIRED]
idempotencyKey:         string (1..255) [REQUIRED]
relationshipConstraint: uuid — active ALL relationship all legs must belong to; one leg per exchange per tournament scope
```
Response: `{ results: {index, data: MultiLegOrderData}[] }`

### GET /orders/{id} — Get order
Path: `id: string [REQUIRED]`
Response: `Order`

### DELETE /orders/{id} — Cancel order
Path: `id: string [REQUIRED]`
Response: `{ orderId, tournamentId, message }`

### POST /orders/cancel-all — Cancel open orders
Body (optional; omit entirely for default context):
```
exchangeId:   id-string — mutually exclusive with marketId
marketId:     id-string — mutually exclusive with exchangeId
tournamentId: string
```
Response: `{ cancelled: integer, errors: {orderId, error}[] }` — HTTP 200 / 207 / 422 / 503

### GET /orders/{id}/fills — Fills for an order
Path: `id: string [REQUIRED]`
Query:
```
limit:  integer (1..200, default 50)
cursor: string
```
Response: `{ orderId, exchangeId, tournamentId, data: Fill[], pagination, coverage, totalQuantityFilled, avgFillPrice }`

---

## 5. Portfolio (default context; see §0 tournament rule)

### GET /portfolio/collateral
Query: `tournamentId: uuid`
Response: `{ data: PortfolioCollateral[] }`

### GET /portfolio/positions
No parameters. Response: `{ positions: Position[], summary: {totalMarketValue, totalCostBasis, totalUnrealizedPnl} }`

### GET /portfolio/pnl
Query: `period: enum(day|week|month|quarter|year|all), default quarter`
Response: `{ period, periodStart, periodEnd, periodPnl, unrealizedPnl, totalAccountValue, totalHoldingsValue, totalCostBasis, roi, sharpe }`

### GET /portfolio/history
Query:
```
interval: enum(1h|6h|1d|1w|all), default 1d
from:     date-time (inclusive, ≤ to)
to:       date-time (inclusive), default now
```
Max window: 1h→31 days, 6h→366 days, 1d/1w/all→1827 days. Max 2000 points.
Response: `{ interval, from, to, data: PortfolioHistoryPoint[] }`

### GET /portfolio/transactions
Query:
```
limit:  integer (1..200, default 50)
cursor: string
type:   string — comma-separated subset of trade,settlement,deposit,fee,market_creation
```
Response: `{ data: Transaction[], pagination, coverage: {complete} }`

### GET /portfolio/settlements
Query:
```
limit:    integer (1..200, default 50)
cursor:   string
type:     string — comma-separated subset of win,loss,refund,correction
marketId: string
```
Response: `{ data: SettlementEntry[], pagination, coverage }`

### GET /portfolio/fills
Query:
```
exchangeId:   string
marketId:     string
limit:        integer (1..200, default 50)
cursor:       string
tournamentId: string
```
Response: `{ data: Fill[], pagination, coverage? }`

---

## 6. Account

### GET /account
No parameters. Response: `{ id, username, email, createdAt, avatarUrl, bio, balance }`

---

## 7. Tournaments

### GET /tournaments — List accessible tournaments (offset pagination)
Query:
```
status:   enum(draft|active|ended|any), default any
limit:    integer (1..100, default 50)
offset:   integer (≥0, default 0)
marketId: integer (>0) — only tournaments containing this market
```
Response: `{ data: TournamentSummary[], pagination: {limit, offset, hasMore, total} }`

### GET /tournaments/{slug}
Path: `slug: string [REQUIRED]`
Response: tournament info incl. `id` (UUID to use as `tournamentId`), `myBalance`, `isPendingEnrolment`.

### GET /tournaments/{slug}/markets
Path: `slug: string [REQUIRED]`
Query:
```
limit:         integer (1..100, default 20)
cursor:        string
search:        string
status:        enum(open|closed|settled|resolved|any), default any
marketGroupId: uuid — must be bound to the tournament
```
Response: `{ data: TournamentMarket[], pagination }`

### GET /tournaments/{slug}/markets/{id}
Path: `slug: string [REQUIRED]`, `id: string [REQUIRED]`
Response: market with `exchanges: TournamentExchangeWithOrderbook[]`, `overround`, `hasArbitrageOpportunity`.

### GET /tournaments/{slug}/leaderboard (offset pagination)
Path: `slug: string [REQUIRED]`
Query:
```
period:  enum(1d|7d|30d|all), default all — UTC calendar-aligned (1d=today, 7d=since Sunday, 30d=since 1st of month)
limit:   integer (1..100, default 50)
offset:  integer (≥0, default 0)
groupId: string — user group bound to the tournament
season:  string — archived season key (e.g. "2026-Q1") or "current"; global tournaments only; requires period=all
```

### GET /tournaments/{slug}/seasons
Path: `slug: string [REQUIRED]`

### GET /tournaments/{slug}/portfolio/positions
Path: `slug: string [REQUIRED]`

### GET /tournaments/{slug}/portfolio/transactions
Path: `slug [REQUIRED]`. Query: `limit (1..200, default 50)`, `cursor`, `type` (comma list: trade,settlement,deposit,fee,market_creation)

### GET /tournaments/{slug}/portfolio/fills
Path: `slug [REQUIRED]`. Query: `exchangeId`, `marketId`, `limit (1..200, default 50)`, `cursor`

### GET /tournaments/{slug}/portfolio/history
Path: `slug [REQUIRED]`. Query: `interval enum(1h|6h|1d|1w|all) default 1d`, `from date-time`, `to date-time` (same window caps as §5)

### GET /tournaments/{slug}/portfolio/settlements
Path: `slug [REQUIRED]`. Query: `limit (1..200, default 50)`, `cursor`, `type` (comma list: win,loss,refund,correction), `marketId`

### GET /tournaments/{slug}/portfolio/pnl
Path: `slug [REQUIRED]`. Query: `period enum(day|week|month|quarter|year|all) default quarter`

### GET /tournaments/{slug}/me/smart-score
Path: `slug [REQUIRED]`. Response: `TournamentSmartScoreEntry[]`

---

## 8. Leaderboards

### GET /leaderboards (offset pagination)
Query:
```
tournamentSlug: string — omitted: org-bound key → org default tournament; unbound → global
groupId:        uuid — tournament-scoped requests only
period:         enum(1d|7d|30d|quarter|all), default all
sort:           enum(pnl|roi|winRate|volume|trades) — tournament-scoped only; default pnl
limit:          integer (1..100, default 50)
offset:         integer (≥0, default 0)
```
Response: `{ leaderboard: LeaderboardEntry[], total, period, limit, offset }`

---

## 9. Relationships (ALL)

### GET /relationships
Query:
```
marketId:     string (^[1-9]\d*$) — mutually exclusive with exchangeId
exchangeId:   string (^[1-9]\d*$) — mutually exclusive with marketId
type:         AllRelationshipType
depth:        integer (1..4, default 1)
limit:        integer (1..200, default 100)
cursor:       string
tournamentId: uuid
```
Response: `{ data: AllRelationship[], pagination }`

### GET /relationships/graph
Query:
```
marketId:     string (^[1-9]\d*$) [REQUIRED]
depth:        integer (1..4, default 2)
tournamentId: uuid
```
Response: `{ relationships: AllRelationship[], nodes: AllRelationshipNode[] }`

### GET /relationships/constraints
Query:
```
marketId:       string (^[1-9]\d*$)
relationshipId: uuid
violationsOnly: enum("true"|"false"), default "false"
minViolation:   number|null (0..1, default 0.01)
tournamentId:   uuid
```
Response: `{ data: AllRelationshipConstraint[], violationsCount, computedAt }`

---

## 10. Realtime

### POST /realtime/token
No parameters, no body. Token valid 3 hours.
Response: `{ token, expiresAt, supabaseUrl, anonKey, channels: { user: "user:<profile_id>" } }`

Subscription (not HTTP; Supabase Realtime private broadcast channels, `{ config: { private: true } }` after `setAuth(token)`):
| Channel | Event |
|---|---|
| `market:{exchange_id}` / `market:{market_id}:combined` | `market_batch` {trades[], bookDirty[], marketSettled[], delivery} |
| `tournament:{tournament_id}` | `market_batch` |
| `leaderboard:all` | `tick` {at, delivery} |
| `relationships:violations` / `relationships:violations:{tournamentId}` | `violation` |
| `user:{profile_id}` | `account_batch` {fills[], orderUpdates[], settlements[], refunds[], collateralChanges[], delivery} |
Gap detection: `delivery.previousRevision` must equal last accepted `delivery.revision`, else resync via REST.

---

## 11. DMM (all [ADMIN], scope `admin`)

### Tournaments

#### GET /dmm/tournaments
Query:
```
organizationSlug: string
archived:         enum(active|archived|all), default active
limit:            integer (1..200)
cursor:           string
```

#### POST /dmm/tournaments — Create tournament
Body:
```
name:                  string (1..100) [REQUIRED]
description:           string|null
startDate:             date-time
endDate:               date-time [REQUIRED]
initialVirtualBalance: number (>0)
autoEnrollOnSignup:    boolean (default false)
currencyName:          string (1..50) — must match org's locked currency name if locked
organizationSlug:      string (1..100) [REQUIRED]
mode:                  enum(cfmm|p2p), default p2p
visibility:            enum(private|open)
logoUrl:               string (uri)|null
bannerUrl:             string (uri)|null
```

#### PATCH /dmm/tournaments/{slug} — Update tournament
Path: `slug [REQUIRED]`. Body (all optional):
```
name:                  string (1..100)
description:           string|null
startDate:             date-time
endDate:               date-time
initialVirtualBalance: number (>0)
autoEnrollOnSignup:    boolean
currencyName:          string (1..50) — cannot change after first trade
visibility:            enum(private|open)
logoUrl:               string (uri)|null
bannerUrl:             string (uri)|null
```

#### DELETE /dmm/tournaments/{slug} — Delete draft tournament
Path: `slug [REQUIRED]`

### Relationships

#### POST /dmm/relationships — Create ALL relationship
Body (oneOf, discriminated by `type`). Common fields:
```
organizationSlug: string (1..100) — required for unbound platform-admin key
label:            string (≤300)
reason:           string (≤300)
idempotencyKey:   string (1..255)
```
MarketExchangeRef = `{ marketId: id-string [REQUIRED], exchangeId: id-string [REQUIRED] }` (pattern `^[1-9]\d*$`)
- Variant `Implication`: `type: "Implication" [REQUIRED]`, `antecedent: MarketExchangeRef [REQUIRED]`, `consequent: MarketExchangeRef [REQUIRED]`
- Variant `Complementary`: `type: "Complementary" [REQUIRED]`, `exchanges: MarketExchangeRef[] [REQUIRED]`
- Variant `MutuallyExclusive`: `type: "MutuallyExclusive" [REQUIRED]`, `exchanges: MarketExchangeRef[] (2..12) [REQUIRED]`
Response: 201 `{ data: AllRelationship }` or 202 `{ data: { operationId: uuid, status: "pending" } }`

#### DELETE /dmm/relationships/{relationshipId} — Disable relationship
Path: `relationshipId: uuid [REQUIRED]`
Header: `Idempotency-Key: string (1..255)`
Response: 200 `{ data: AllRelationship }` or 202 pending operation

#### GET /dmm/relationships/operations/{operationId}
Path: `operationId: uuid [REQUIRED]`
Response: `{ data: { operationId, kind: create|disable, status: pending|succeeded|failed, relationshipId?, engineStatus?, error?, createdAt, updatedAt } }`

#### POST /dmm/relationships/reconcile
Body (optional): `{ organizationSlug: string (1..100) }` — required for unbound platform-admin key

### Settlement

#### GET /dmm/failed-autosettlement [PLATFORM ADMIN] (offset pagination)
Query: `limit integer (1..200)`, `offset integer (≥0)`

#### GET /dmm/tournaments/{slug}/end-settlement — Preview
Path: `slug [REQUIRED]`

#### POST /dmm/tournaments/{slug}/end-settlement — Queue end-settlement
Path: `slug [REQUIRED]`
Body:
```
submittedPrices: array of {
  exchangeId: id-string [REQUIRED]
  price:      number (0..1) [REQUIRED]
} — only for exchanges flagged needsSubmittedPrice in preview
```
Response 202: `DesignatedMarketMakerEndSettlementQueueResponse`

#### GET /dmm/tournaments/{slug}/end-settlement/status
Path: `slug [REQUIRED]`

#### POST /dmm/tournaments/{slug}/settlement-overrides/preview (non-mutating)
#### POST /dmm/tournaments/{slug}/settlement-overrides (execute, destructive)
Path: `slug [REQUIRED]`. Body (both):
```
reason:    string (1..1000) [REQUIRED]
overrides: array (1..100, unique exchangeId) [REQUIRED] of {
  exchangeId: string (^[1-9]\d*$) [REQUIRED]
  price:      number (0..1) [REQUIRED]
}
```

#### POST /dmm/tournaments/{slug}/reset-balances (destructive)
Path: `slug [REQUIRED]`. Body:
```
confirm:  string [REQUIRED] — must equal path slug
resetKey: string (1..100) [REQUIRED] — stable retry key
```

### Rankings & Exports

#### GET /dmm/rankings — Org-wide rankings (offset pagination)
Query:
```
organizationSlug: string (1..100) — required if key not bound to one org
marketType:       string (default "global")
sortBy:           enum(smartScore|smartScoreRaw|roi|sharpe|winRate|realizedPnl|unrealizedPnl|totalStake|trades)
order:            enum(asc|desc)
limit:            integer (1..200)
offset:           integer (≥0)
userGroupId:      string (uuid)
marketGroupId:    string (uuid)
period:           enum(1d|7d|30d|all)
```

#### GET /dmm/icims/export
Query: `organizationSlug: string (1..100)` — required for platform admins

#### GET /dmm/tournaments/{slug}/rankings (offset pagination)
Path: `slug [REQUIRED]`. Query:
```
marketType:    string (default "global")
sortBy:        enum(smartScore|smartScoreRaw|roi|sharpe|winRate|realizedPnl|unrealizedPnl|totalStake|trades|balance)
order:         enum(asc|desc)
limit:         integer (1..200)
offset:        integer (≥0)
userGroupId:   string (uuid) — must be bound to tournament
marketGroupId: string (uuid)
period:        enum(1d|7d|30d|all)
```

### Tournament markets, members, groups

#### GET /dmm/tournaments/{slug}/market-assignments
#### GET /dmm/tournaments/{slug}/markets (DEPRECATED alias)
Path: `slug [REQUIRED]`. Query: `limit integer (1..200, default 50)`, `cursor string`

#### POST /dmm/tournaments/{slug}/markets — Attach market
Path: `slug [REQUIRED]`. Body: `{ marketId: id-string [REQUIRED] }`

#### DELETE /dmm/tournaments/{slug}/markets/{marketId} — Detach market (destructive)
Path: `slug [REQUIRED]`, `marketId: id-string [REQUIRED]`

#### GET /dmm/tournaments/{slug}/members
Path: `slug [REQUIRED]`

#### POST /dmm/tournaments/{slug}/members — Add member
Path: `slug [REQUIRED]`. Body (provide one):
```
username: string
email:    string (email)
```

#### DELETE /dmm/tournaments/{slug}/members/{profileId} (destructive)
Path: `slug [REQUIRED]`, `profileId: uuid [REQUIRED]`

#### GET /dmm/tournaments/{slug}/market-groups
#### GET /dmm/tournaments/{slug}/user-groups
Path: `slug [REQUIRED]`. Query: `limit integer (1..200, default 50)`, `cursor string`

#### POST /dmm/tournaments/{slug}/market-groups — Bind market group
Body: `{ marketGroupId: uuid [REQUIRED] }`

#### POST /dmm/tournaments/{slug}/user-groups — Bind user group
Body: `{ userGroupId: uuid [REQUIRED] }`

#### DELETE /dmm/tournaments/{slug}/market-groups/{groupId}
#### DELETE /dmm/tournaments/{slug}/user-groups/{groupId}
Path: `slug [REQUIRED]`, `groupId: uuid [REQUIRED]`

### Tournament activity feeds

#### GET /dmm/tournaments/{slug}/trades
#### GET /dmm/tournaments/{slug}/orders
#### GET /dmm/tournaments/{slug}/transactions
Path: `slug [REQUIRED]`. Query (all three):
```
from:   date-time (inclusive)
to:     date-time (inclusive)
limit:  integer (1..200)
cursor: string
```

### Liquidity & inventory

#### POST /dmm/tournaments/{slug}/exchanges/{exchangeId}/liquidity — Seed liquidity
Path: `slug [REQUIRED]`, `exchangeId: id-string [REQUIRED]`
Body:
```
mode:         enum(append|replace) [REQUIRED]
operationKey: string (1..100) [REQUIRED]
bids:         DesignatedMarketMakerLiquidityLevel[] (≤199, unique prices)
asks:         DesignatedMarketMakerLiquidityLevel[] (≤199, unique prices)
```
`append` requires ≥1 level; `replace` may be empty (clears managed liquidity).
Response: `{ mode, exchangeId, tradesExecuted, quantityMatched, restingOrdersCreated, sweptOrders, latestPrice, book: {bids, asks} }`

#### DELETE /dmm/tournaments/{slug}/exchanges/{exchangeId}/liquidity — Sweep liquidity
Path: `slug [REQUIRED]`, `exchangeId: id-string [REQUIRED]`
Header: `Idempotency-Key: string (1..100)`
Response: `{ exchangeId, sweptOrders }`

#### GET /dmm/tournaments/{slug}/inventory
Path: `slug [REQUIRED]`. Query: `market: id-string` (optional single-market scope)

### Trader analytics

#### GET /dmm/trader-analytics/users
Query:
```
tournamentId:     uuid
groupId:          uuid (user group)
marketGroupId:    uuid
marketType:       string (default "global")
period:           enum(day|week|month|quarter|all)
periodStart:      date-time — mutually exclusive with period≠all
minSmartScore:    number|null (0..100)
minTrades:        integer|null (≥0)
eliteOnly:        enum("true"|"false")
sort:             enum(smart_score_desc|profit_desc|roi_desc|sharpe_desc|win_rate_desc|trades_desc)
limit:            integer (1..200)
cursor:           string
organizationSlug: string — required for platform admins when tournamentId omitted
```

#### GET /dmm/trader-analytics/users/{profileId}
Path: `profileId: uuid [REQUIRED]`. Query:
```
tournamentId:     uuid
marketGroupId:    uuid
marketType:       string
period:           enum(day|week|month|quarter|all)
periodStart:      date-time
includeHistory:   enum("true"|"false")
organizationSlug: string
```

#### GET /dmm/trader-analytics/elite-summary
Query: `tournamentId: uuid`, `marketType: string`, `organizationSlug: string`

### Groups (market groups & user groups)

#### GET /dmm/groups/markets
#### GET /dmm/groups/users
Query:
```
limit:            integer (1..100, default 25)
cursor:           string
search:           string — name or slug
organizationSlug: string — platform admin only
```

#### POST /dmm/groups/markets
#### POST /dmm/groups/users
Body (GroupCreateInput, no additional properties):
```
name:             string (1..100) [REQUIRED]
slug:             string — lowercase alphanumeric + hyphens; auto-generated if omitted
description:      string (≤1000)|null
organizationSlug: string (1..100) — required for platform-admin callers
```

#### GET | PATCH | DELETE /dmm/groups/markets/{id}
#### GET | PATCH | DELETE /dmm/groups/users/{id}
Path: `id: uuid [REQUIRED]`
PATCH body (GroupPatchInput, all optional, no additional properties):
```
name:        string (1..100)
slug:        string
description: string (≤1000)|null
```

#### GET /dmm/groups/markets/{id}/members
#### GET /dmm/groups/users/{id}/members
Path: `id: uuid [REQUIRED]`. Query: `limit integer (1..100, default 25)`, `cursor string`

#### POST /dmm/groups/markets/{id}/members — Add markets
#### DELETE /dmm/groups/markets/{id}/members — Remove markets (destructive)
Path: `id: uuid [REQUIRED]`. Body (both, no additional properties):
```
marketIds: array of (string | number) (1..500) [REQUIRED] — send IDs ≥2^53 as strings
```

#### POST /dmm/groups/users/{id}/members — Add users
Path: `id: uuid [REQUIRED]`. Body (no additional properties; at least one field; combined length ≤500):
```
profileIds:  uuid[] (≤500)
identifiers: string[] (≤500) — emails or usernames, case-insensitive
```

#### DELETE /dmm/groups/users/{id}/members — Remove users (destructive)
Path: `id: uuid [REQUIRED]`. Body (no additional properties):
```
profileIds: uuid[] (1..500) [REQUIRED]
```

---

## Appendix A. Core Response Models (compact)

```
Pagination            { total: number, limit: number, hasMore: boolean, nextCursor: string|null }
Market                { id, title, thumbnailUrl|null, status: open|closed|settled, createdAt|null, settlementDate|null,
                        settledWith|null, settledOn|null, categories: string[], isComposite, isMultiOutcome,
                        exchanges: Exchange[], contexts: MarketPricingContext[], creator: {id, username}|null }
Exchange              { id, option|null, latestPrice: number|null, initialPrice: number|null }
MarketPricingContext  { type: public|tournament, tournament: {id, slug, name, currencyName, isOngoingPlay}|null,
                        exchanges: {id, latestPrice|null}[] }
Order                 { id: int, exchangeId, side: yes|no, action: buy|sell, quantity, priceLimit|null, open,
                        createdAt, expirationDate|null }
Fill                  { id: int, orderId|null, exchangeId, marketId, price|null, quantity (neg = NO), side, filledAt }
Position              { exchangeId, marketId, marketTitle, option|null, settled, quantity (+YES/−NO), avgCost,
                        currentPrice|null, marketValue, costBasis, unrealizedPnl, unrealizedPnlPct, moneyEarned,
                        lots: {lotId, side, quantity, entryPrice, openedAt}[] }
Candle                { time, open|null, high|null, low|null, close|null, vwap|null, volume, tradeCount }
AllExecutionEconomics { fullNotionalCost, effectiveEntryCost, collateralSavings, relationshipIds: uuid[],
                        componentId|null, guaranteedPayoutFloorAfter, outstandingAdvanceAfter,
                        collateralRepayment, netBuyingPowerImpact } | null
AllRelationship       { id: uuid, type: AllRelationshipType, source: auto_derived|admin_tagged,
                        status: active|stale|disabled|settled|deleted, label|null, reason|null, isExhaustive,
                        expression|null, nodes: AllRelationshipNode[], direction, constraint, createdAt|null,
                        updatedAt|null, version }
AllRelationshipNode   { exchangeId, marketId|null, marketTitle|null, outcome|null, currentPrice|null,
                        role: member|antecedent|consequent|output|input, contractId|null }
```
