"""Thin wrapper around the Super Market API (participant key).

No third-party dependencies. Reads SUPERMARKET_API_KEY / SUPERMARKET_BASE_URL from .env.

    from supermarket_client import SuperMarket
    sm = SuperMarket(tournament_id="...")      # or SuperMarket.for_tournament("sig-tournament")
    sm.get_account()
    sm.buy("36", "yes", 10, price=0.42)       # limit buy YES
    sm.sell("36", "yes", 10)                  # market sell YES shares you hold
    sm.cancel_all(exchange_id="36")
    sm.cancel_everything()                    # emergency stop: every open order

Conventions (see text-files/instruction.md):
- Prices are YES-denominated in [0, 1]; a NO share costs 1 - price.
- Limit prices must sit on a 0.005 tick in [0.005, 0.995]; use `round_price`.
- Omitting `price` sends a market order.
- Every write gets one idempotency key, reused across its own retries only.
"""
import http.client
import json
import math
import os
import random
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

TICK = 0.005
MIN_PRICE = 0.005
MAX_PRICE = 0.995
MAX_QUANTITY = 2147483647
MAX_IDS_PER_CALL = 100  # GET /exchanges/prices

# Only these are safe to retry (section 4 of text-files/instruction.md).
RETRYABLE_CODES = {"RATE_LIMITED", "REQUEST_IN_FLIGHT", "ORDER_STATUS_UNKNOWN",
                   "TX_CONFLICT", "SERVICE_UNAVAILABLE"}
# Proxies can answer 429/502/503 without the JSON error envelope; retry those too.
RETRYABLE_BARE_STATUSES = {429, 502, 503}
# The idempotency lease behind REQUEST_IN_FLIGHT lasts 90 s: keep retrying that long.
IN_FLIGHT_WAIT = 95


# .env lives in the project root (one level above src/).
ENV_PATH = Path(__file__).resolve().parents[1] / ".env"


def load_env(path=ENV_PATH):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def round_price(price, mode="nearest"):
    """Snap a YES price onto the 0.005 tick and clamp to [0.005, 0.995].

    mode: "nearest", "down" (never pay more on a buy) or "up" (never sell cheaper).
    """
    steps = price / TICK
    if mode == "down":
        steps = math.floor(steps + 1e-9)
    elif mode == "up":
        steps = math.ceil(steps - 1e-9)
    else:
        steps = round(steps)
    return round(min(MAX_PRICE, max(MIN_PRICE, steps * TICK)), 3)


class SuperMarketError(RuntimeError):
    def __init__(self, status, code, message, details=None, body=None, retry_after=None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        self.body = body  # full parsed body, e.g. per-item results of a 207/422 batch
        self.retry_after = retry_after  # seconds, from the Retry-After header
        self.after_network_retry = False  # set when an earlier attempt died on the network

    @property
    def retryable(self):
        return (self.code in RETRYABLE_CODES
                or (self.code == "HTTP_ERROR" and self.status in RETRYABLE_BARE_STATUSES))


class SuperMarket:
    def __init__(self, api_key=None, base_url=None, tournament_id=None,
                 timeout=15, max_retries=4, limiter=None):
        """limiter: rate_limiter.RateLimiter shared by everything using this API key
        (TICKET-025); every HTTP attempt takes a slot from it first. None = no limit."""
        load_env()
        self.limiter = limiter
        self.api_key = api_key or os.environ["SUPERMARKET_API_KEY"]
        self.base_url = (base_url or os.environ.get(
            "SUPERMARKET_BASE_URL", "https://www.thesuper.market/api/v1")).rstrip("/")
        # Default context for every call that accepts tournamentId. With an org key,
        # leaving this None silently targets the org's default tournament.
        self.tournament_id = tournament_id
        self.place_guard = None   # () -> bool; False blocks new orders (cancels pass)
        self.timeout = timeout
        self.max_retries = max_retries
        url = urllib.parse.urlsplit(self.base_url)
        self._conn_cls = (http.client.HTTPSConnection if url.scheme == "https"
                          else http.client.HTTPConnection)
        self._host, self._port, self._prefix = url.hostname, url.port, url.path
        # One keep-alive connection per thread: http.client connections carry one
        # request at a time, and the executor calls in from a thread pool.
        self._local = threading.local()
        self._conns = []
        self._conns_lock = threading.Lock()

    def close(self):
        """Close every pooled connection (they reopen on the next request)."""
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for c in conns:
            c.close()
        self._local = threading.local()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @classmethod
    def for_tournament(cls, slug, **kwargs):
        """Build a client pinned to a tournament, resolved from its slug."""
        client = cls(**kwargs)
        client.tournament_id = client.get_tournament(slug)["id"]
        return client

    # ------------------------------------------------------------------ transport

    def _connection(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._conn_cls(self._host, self._port, timeout=self.timeout)
            self._local.conn = conn
            with self._conns_lock:
                self._conns.append(conn)
        return conn

    def _drop_connection(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
            with self._conns_lock:
                if conn in self._conns:
                    self._conns.remove(conn)

    def _request(self, method, path, params=None, body=None):
        target = self._prefix + path
        if params:
            query = {k: v for k, v in params.items() if v is not None}
            if query:
                target += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {"Authorization": f"Bearer {self.api_key}",
                   "Accept": "application/json", "Connection": "keep-alive"}
        if body is not None:
            data = json.dumps({k: v for k, v in body.items() if v is not None}).encode()
            headers["Content-Type"] = "application/json"

        pool = None
        if self.limiter is not None:
            from rate_limiter import pool_for
            pool = pool_for(method, path)
        for attempt in (0, 1):
            if pool is not None:
                self.limiter.acquire(pool)
            if (self.place_guard is not None and _is_placement(method, path)
                    and not self.place_guard()):
                # TICKET-057: a placement that waited for the limiter (or a retry) must not
                # go out once trading is halted.
                raise SuperMarketError(0, "HALTED", "trading halted: order not sent")
            conn = self._connection()
            reused = conn.sock is not None
            try:
                conn.request(method, target, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
            except (http.client.HTTPException, OSError) as e:
                self._drop_connection()
                # The server may have closed an idle keep-alive socket: reconnect and
                # resend once. Safe for writes too, since the idempotency key is unchanged.
                if reused and attempt == 0 and not isinstance(e, TimeoutError):
                    continue
                raise ConnectionError(f"{method} {path}: {type(e).__name__}: {e}") from e
            break
        if resp.will_close:
            self._drop_connection()

        if resp.status >= 400:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            # 207 partial success is 2xx and returns normally; only >=400 lands here.
            err = (parsed or {}).get("error", {}) if isinstance(parsed, dict) else {}
            if not isinstance(err, dict):
                err = {}
            raise SuperMarketError(resp.status, err.get("code", "HTTP_ERROR"),
                                   err.get("message", raw[:200].decode(errors="replace")),
                                   err.get("details"), parsed,
                                   _retry_after(resp.getheader("Retry-After")))
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise SuperMarketError(resp.status, "INVALID_RESPONSE",
                                   f"non-JSON body: {raw[:200].decode(errors='replace')}")

    def request(self, method, path, params=None, body=None):
        """Call the API, retrying only the error codes the docs mark retryable.

        Writes keep the same body (and so the same idempotencyKey) across retries,
        so a retry after ORDER_STATUS_UNKNOWN can never double-place.
        REQUEST_IN_FLIGHT is retried for up to IN_FLIGHT_WAIT seconds regardless of
        max_retries, since the docs say to retry after the 90 s lease.
        """
        delay, attempt, in_flight_waited, network_failed = 0.2, 0, 0.0, False
        while True:
            try:
                return self._request(method, path, params, body)
            except SuperMarketError as e:
                e.after_network_retry = network_failed
                if not e.retryable:
                    raise
                if e.code == "REQUEST_IN_FLIGHT":
                    if in_flight_waited >= IN_FLIGHT_WAIT:
                        raise
                    wait = min(max(e.retry_after or 0, 10), IN_FLIGHT_WAIT - in_flight_waited)
                    in_flight_waited += wait
                    time.sleep(wait)
                    continue
                if attempt >= self.max_retries:
                    raise
                wait = delay * (1 + random.random())
                if self._is_429(e) and self.limiter is not None:
                    # The limiter pauses the non-cancel pools until the window resets, so
                    # the next acquire() does the waiting; a cancel only backs off a little.
                    from rate_limiter import CANCEL, pool_for
                    pool = pool_for(method, path)
                    self.limiter.on_429(e.retry_after, pool)
                    wait = min(wait, 5.0) if pool == CANCEL else 0.0
                elif e.retry_after is not None:
                    wait = max(wait, min(e.retry_after, 60))
                time.sleep(wait)
            except OSError:
                # Network failure (ConnectionError, timeouts): a write may or may not have landed. Retrying the same
                # idempotency key is safe; the server replays the stored result.
                if attempt >= self.max_retries:
                    raise
                network_failed = True
                time.sleep(delay * (1 + random.random()))
            attempt += 1
            delay = min(delay * 2, 10)

    @staticmethod
    def _is_429(e):
        return e.code == "RATE_LIMITED" or e.status == 429

    def get(self, path, **params):
        return self.request("GET", path, params=params)

    def paginate(self, path, limit=200, max_items=None, **params):
        """Yield items from `data` across pages, following pagination.nextCursor."""
        cursor, seen = None, 0
        while True:
            page = self.get(path, limit=limit, cursor=cursor, **params)
            for item in page.get("data", []):
                yield item
                seen += 1
                if max_items is not None and seen >= max_items:
                    return
            pag = page.get("pagination") or {}
            cursor = pag.get("nextCursor")
            if not pag.get("hasMore") or not cursor:
                return

    def _tid(self, tournament_id):
        return tournament_id if tournament_id is not None else self.tournament_id

    # ------------------------------------------------------------------ account

    def get_account(self):
        """Profile + balance. Org key: default tournament's balance (see section 5)."""
        return self.get("/account")

    def get_collateral(self, tournament_id=None):
        """Collateral / available cash for a tournament context (read scope only)."""
        return self.get("/portfolio/collateral", tournamentId=self._tid(tournament_id))

    def get_available_balance(self, tournament_id=None):
        """Best-effort number for spendable cash.

        Seen live: /portfolio/collateral returns {"data": [...]} (a list, empty with no
        positions) and the cash figure is `balance` on GET /account. So: use a cash
        field from collateral if one ever appears, else the account balance. Note the
        account balance is the key's DEFAULT tournament (or public cash for an unbound
        key); for another tournament use get_tournament(slug).
        """
        col = None
        if getattr(self, "_collateral_has_cash", True):
            col = self.get_collateral(tournament_id)
            src = col.get("data", col) if isinstance(col, dict) else col
            if isinstance(src, dict):
                for key in ("available", "availableBalance", "availableCollateral",
                            "freeCollateral", "cash", "balance"):
                    if isinstance(src.get(key), (int, float)):
                        return src[key]
            # no cash field there: from now on go straight to GET /account (one sync
            # request per cash refresh instead of two, TICKET-044)
            self._collateral_has_cash = False
        balance = self.get_account().get("balance")
        return balance if isinstance(balance, (int, float)) else col

    # ------------------------------------------------------------------ tournaments

    def list_tournaments(self):
        return self.get("/tournaments")

    def get_tournament(self, slug):
        """Resolve slug -> tournament (includes UUID `id` and your balance there)."""
        return self.get(f"/tournaments/{slug}")

    def get_tournament_leaderboard(self, slug):
        return self.get(f"/tournaments/{slug}/leaderboard")

    def get_leaderboards(self):
        return self.get("/leaderboards")

    # ------------------------------------------------------------------ markets

    def list_markets(self, limit=100, status="open", search=None, sort=None,
                     category=None, ids=None, is_composite=None, is_multi_outcome=None,
                     tournament_id=None, cursor=None):
        """One page of markets (raw response with `data` + `pagination`)."""
        return self.get("/markets", limit=limit, cursor=cursor, status=status,
                        search=search, sort=sort, category=category,
                        ids=",".join(map(str, ids)) if ids else None,
                        is_composite=_bool(is_composite),
                        is_multi_outcome=_bool(is_multi_outcome),
                        tournamentId=self._tid(tournament_id))

    def iter_markets(self, status="open", tournament_id=None, max_items=None, **filters):
        """Every market across pages (GET /markets caps page size at 100)."""
        return self.paginate("/markets", limit=100, max_items=max_items, status=status,
                             tournamentId=self._tid(tournament_id), **filters)

    def get_market(self, market_id, tournament_id=None):
        return self.get(f"/markets/{market_id}", tournamentId=self._tid(tournament_id))

    def get_market_orderbook(self, market_id, depth=20, tournament_id=None):
        """Orderbooks for every exchange in a market, plus overround."""
        return self.get(f"/markets/{market_id}/orderbook", depth=depth,
                        tournamentId=self._tid(tournament_id))

    def get_market_nodes(self, market_id, tournament_id=None):
        return self.get(f"/markets/{market_id}/nodes", tournamentId=self._tid(tournament_id))

    # ------------------------------------------------------------------ exchanges

    def list_exchanges(self, tournament_id=None, **params):
        tid = params.pop("tournamentId", tournament_id)  # accept the API's spelling too
        return self.get("/exchanges", tournamentId=self._tid(tid), **params)

    def get_price(self, exchange_id, tournament_id=None):
        return self.get(f"/exchanges/{exchange_id}/price", tournamentId=self._tid(tournament_id))

    def get_prices(self, exchange_ids, tournament_id=None):
        """Bulk price snapshot. The API caps `ids` at 100, so longer lists are split
        and merged into one {"data": [...], "missingIds": [...]}."""
        ids = [str(i) for i in exchange_ids]
        out = {"data": [], "missingIds": []}
        for i in range(0, len(ids), MAX_IDS_PER_CALL):
            page = self.get("/exchanges/prices", ids=",".join(ids[i:i + MAX_IDS_PER_CALL]),
                            tournamentId=self._tid(tournament_id))
            out["data"].extend(page.get("data") or [])
            out["missingIds"].extend(page.get("missingIds") or [])
        return out

    def get_orderbook(self, exchange_id, tournament_id=None, **params):
        return self.get(f"/exchanges/{exchange_id}/orderbook",
                        tournamentId=self._tid(tournament_id), **params)

    def get_best_bid_ask(self, exchange_id, tournament_id=None):
        """(best_bid, best_ask) YES prices, None where a side is empty."""
        book = self.get_orderbook(exchange_id, tournament_id)
        book = book.get("data", book)
        bids = [lvl["price"] for lvl in book.get("bids", [])]
        asks = [lvl["price"] for lvl in book.get("asks", [])]
        return (max(bids) if bids else None, min(asks) if asks else None)

    def get_price_history(self, exchange_id, resolution=None, from_=None, to=None,
                          limit=None, tournament_id=None):
        """OHLCV candles. resolution: 1m|5m|1h|1d|1w (server default 1h).
        from_ (inclusive) / to (exclusive) are ISO-8601 UTC strings; `from_` because
        `from` is a Python keyword."""
        return self.get(f"/exchanges/{exchange_id}/price-history",
                        tournamentId=self._tid(tournament_id), resolution=resolution,
                        limit=limit, to=to, **{"from": from_})

    def get_trades(self, exchange_id, from_=None, to=None, limit=None, cursor=None,
                   tournament_id=None):
        """One page of the trade tape. from_ (inclusive) / to (exclusive), ISO-8601 UTC."""
        return self.get(f"/exchanges/{exchange_id}/trades",
                        tournamentId=self._tid(tournament_id), limit=limit,
                        cursor=cursor, to=to, **{"from": from_})

    # ------------------------------------------------------------------ orders

    def _order_body(self, exchange_id, side, action, quantity, price, tournament_id):
        side, action = side.lower(), action.lower()
        if side not in ("yes", "no"):
            raise ValueError("side must be 'yes' or 'no'")
        if action not in ("buy", "sell"):
            raise ValueError("action must be 'buy' or 'sell'")
        # Whole floats (e.g. 7.0 from max_exposure) are accepted and sent as ints.
        if isinstance(quantity, float) and quantity.is_integer():
            quantity = int(quantity)
        if (isinstance(quantity, bool) or not isinstance(quantity, int)
                or not 0 < quantity <= MAX_QUANTITY):
            raise ValueError(f"quantity must be a whole number in 1..{MAX_QUANTITY}, "
                             f"got {quantity!r}")
        price = wire_price(_check_price(price, action), side, action)
        return {"exchangeId": str(exchange_id), "side": side, "action": action,
                "quantity": quantity, "price": price,
                "tournamentId": self._tid(tournament_id)}

    def place_order(self, exchange_id, side, action, quantity, price=None,
                    tournament_id=None, idempotency_key=None):
        """Place one order. price=None -> market order. Returns orderId, open,
        quantityTraded, fillPrice (per the quickstart)."""
        body = self._order_body(exchange_id, side, action, quantity, price, tournament_id)
        body["idempotencyKey"] = idempotency_key or str(uuid.uuid4())
        return self.request("POST", "/orders", body=body)

    def buy(self, exchange_id, side, quantity, price=None, **kwargs):
        """Buy `quantity` YES or NO shares. Limit if `price` given, else market."""
        return self.place_order(exchange_id, side, "buy", quantity, price, **kwargs)

    def sell(self, exchange_id, side, quantity, price=None, **kwargs):
        """Sell `quantity` YES or NO shares you hold. Limit if `price` given, else market."""
        return self.place_order(exchange_id, side, "sell", quantity, price, **kwargs)

    def place_batch(self, orders, tournament_id=None, idempotency_key=None):
        """Up to 50 independent orders. Each order is a dict with exchange_id, side,
        action, quantity and optional price. Partial success -> 207 (returned normally);
        on a 503 time-budget cut, call again with the same idempotency_key to resume."""
        if not 1 <= len(orders) <= 50:
            raise ValueError("batch takes 1-50 orders")
        body = {"idempotencyKey": idempotency_key or str(uuid.uuid4()),
                "orders": [self._leg(o, tournament_id) for o in orders]}
        return self.request("POST", "/orders/batch", body=body)

    def place_multi_leg(self, legs, tournament_id=None, idempotency_key=None):
        """Up to 10 legs, all-or-nothing (e.g. bracket a spread with YES + NO)."""
        if not 1 <= len(legs) <= 10:
            raise ValueError("multi-leg takes 1-10 legs")
        body = {"idempotencyKey": idempotency_key or str(uuid.uuid4()),
                "legs": [self._leg(o, tournament_id) for o in legs]}
        return self.request("POST", "/orders/multi-leg", body=body)

    def _leg(self, o, tournament_id):
        leg = self._order_body(o["exchange_id"], o["side"], o["action"], o["quantity"],
                               o.get("price"), o.get("tournament_id", tournament_id))
        return {k: v for k, v in leg.items() if v is not None}

    def get_order(self, order_id):
        return self.get(f"/orders/{order_id}")

    def list_orders(self, status=None, exchange_id=None, market_id=None,
                    tournament_id=None, limit=200, cursor=None):
        return self.get("/orders", status=status, exchangeId=exchange_id,
                        marketId=market_id, tournamentId=self._tid(tournament_id),
                        limit=limit, cursor=cursor)

    def get_open_orders(self, exchange_id=None, market_id=None, tournament_id=None):
        """All open orders, across pages."""
        return list(self.paginate("/orders", status="open", exchangeId=exchange_id,
                                  marketId=market_id,
                                  tournamentId=self._tid(tournament_id)))

    def get_order_fills(self, order_id, limit=200):
        return list(self.paginate(f"/orders/{order_id}/fills", limit=limit))

    def cancel_order(self, order_id):
        try:
            return self.request("DELETE", f"/orders/{order_id}")
        except SuperMarketError as e:
            # A cancel that timed out may have landed; the resend then gets 404/409.
            # If the order is no longer open, the cancel did its job.
            if not (e.after_network_retry and e.status in (404, 409)):
                raise
            try:
                order = self.get_order(order_id)
            except SuperMarketError:
                raise e
            if isinstance(order, dict) and order.get("data", order).get("open") is False:
                return {"orderId": str(order_id), "tournamentId": None,
                        "message": "not open after a retried cancel", "open": False}
            raise

    def cancel_all(self, exchange_id=None, market_id=None, tournament_id=None,
                   verify=True, everything=False):
        """Cancel every open order on an exchange or market.

        everything=True (and no exchange/market) is the emergency stop: it cancels
        every open order in the tournament context (the client's tournament, else the
        key's default context). It must be asked for explicitly so a missing id can
        never wipe the whole book by accident; see also `cancel_everything`.

        503 is retried by `request`. On 207/422 (some cancels failed) and verify=True,
        re-checks open orders and raises if any survive, so quotes never stack.
        """
        if everything:
            if exchange_id is not None or market_id is not None:
                raise ValueError("everything=True cancels all orders; don't also pass "
                                 "exchange_id / market_id")
        elif (exchange_id is None) == (market_id is None):
            raise ValueError("pass exactly one of exchange_id / market_id "
                             "(or everything=True to cancel all open orders)")
        body = {"exchangeId": _str(exchange_id), "marketId": _str(market_id),
                "tournamentId": self._tid(tournament_id)}
        if all(v is None for v in body.values()):
            body = None  # docs: omit the body entirely for the default context
        try:
            result = self.request("POST", "/orders/cancel-all", body=body)
            partial = isinstance(result, dict) and result.get("errors")
        except SuperMarketError as e:
            if e.status != 422:
                raise
            result, partial = e.body, True
        if partial and verify:
            left = self.get_open_orders(exchange_id, market_id, tournament_id)
            if left:
                raise SuperMarketError(207, "CANCEL_INCOMPLETE",
                                       f"{len(left)} order(s) still open after cancel-all",
                                       {"open": left}, result)
        return result

    def cancel_everything(self, tournament_id=None, verify=True):
        """Emergency stop: cancel every open order in the tournament context."""
        return self.cancel_all(tournament_id=tournament_id, verify=verify, everything=True)

    # ------------------------------------------------------------------ portfolio
    # Plain /portfolio/* reads (except collateral + fills) always report the key's
    # DEFAULT tournament. When pinned to another tournament, pass `slug` to use
    # /tournaments/{slug}/portfolio/* instead.

    def _portfolio(self, what, slug=None, **params):
        path = f"/tournaments/{slug}/portfolio/{what}" if slug else f"/portfolio/{what}"
        return self.get(path, **params)

    def get_positions(self, slug=None):
        return self._portfolio("positions", slug)

    def get_pnl(self, slug=None):
        return self._portfolio("pnl", slug)

    def get_history(self, slug=None, **params):
        return self._portfolio("history", slug, **params)

    def get_transactions(self, slug=None, **params):
        return self._portfolio("transactions", slug, **params)

    def get_settlements(self, slug=None, **params):
        return self._portfolio("settlements", slug, **params)

    def get_fills(self, slug=None, tournament_id=None, max_items=None, **params):
        """All your fills, across pages."""
        if slug:
            return list(self.paginate(f"/tournaments/{slug}/portfolio/fills",
                                      max_items=max_items, **params))
        return list(self.paginate("/portfolio/fills", max_items=max_items,
                                  tournamentId=self._tid(tournament_id), **params))

    def get_position(self, exchange_id, side=None, slug=None):
        """Your position row(s) on one exchange, optionally filtered to 'yes'/'no'.

        Per the docs a Position has a signed `quantity` (+YES / -NO) and no side
        field; `position_side_qty` derives the side from the sign.
        """
        resp = self.get_positions(slug)
        out = []
        for p in position_rows(resp):
            ex = p.get("exchangeId", p.get("exchange_id"))
            if str(ex) != str(exchange_id):
                continue
            p_side, qty = position_side_qty(p)
            if qty and (side is None or p_side == side.lower()):
                out.append(p)
        return out

    def close_position(self, exchange_id, side, price=None, slug=None,
                       tournament_id=None):
        """Sell ALL shares held on one side of an exchange. Market order unless `price`.

        Returns None if you hold nothing (unsettled) there.
        """
        held = sum(position_side_qty(p)[1] for p in self.get_position(exchange_id, side, slug)
                   if not p.get("settled"))
        if held <= 0:
            return None
        return self.sell(exchange_id, side, held, price, tournament_id=tournament_id)

    # ------------------------------------------------------------------ relationships

    def get_relationships(self, tournament_id=None, **params):
        tid = params.pop("tournamentId", tournament_id)  # accept the API's spelling too
        return self.get("/relationships", tournamentId=self._tid(tid), **params)

    def get_relationship_graph(self, market_id, depth=None, tournament_id=None):
        return self.get("/relationships/graph", marketId=market_id, depth=depth,
                        tournamentId=self._tid(tournament_id))

    def get_constraints(self, tournament_id=None, **params):
        """Engine-evaluated price constraints + suggested corrective trades."""
        return self.get("/relationships/constraints",
                        tournamentId=self._tid(tournament_id), **params)

    # ------------------------------------------------------------------ realtime

    def get_realtime_token(self):
        """3-hour JWT + Supabase connection info for WebSocket feeds."""
        return self.request("POST", "/realtime/token")


def _bool(v):
    return None if v is None else ("true" if v else "false")


def _str(v):
    return None if v is None else str(v)


def _retry_after(value):
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None  # HTTP-date form; fall back to our own backoff


def _check_price(price, action):
    """Validate a YES price and return it snapped exactly onto the tick.

    None = market order. The docs also allow price 1 on a buy / 0 on a sell as
    market orders; those pass through unchanged.
    """
    if price is None:
        return None
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        raise ValueError(f"price must be a number, got {price!r}")
    if (action == "buy" and price == 1) or (action == "sell" and price == 0):
        return price
    snapped = round_price(price)
    if abs(snapped - price) > 1e-9:
        raise ValueError(f"price {price} is off the 0.005 tick / [0.005, 0.995] range;"
                         " use round_price()")
    return snapped  # removes float noise such as 0.42000000000000004


PLACEMENT_PATHS = ("/orders", "/orders/batch", "/orders/multi-leg")


def _is_placement(method, path):
    return method.upper() == "POST" and path.split("?", 1)[0] in PLACEMENT_PATHS


def wire_price(price, side, action=None):
    """YES price <-> the price the API uses for `side` (the map is its own inverse).

    Seen live on 2026-10-01 (TICKET-056), against the docs: a NO order's `price`, a NO
    order's `priceLimit` and a NO fill's `price` are per NO share. Everything inside the
    bot is a YES price, so NO prices are flipped here and nowhere else. None and the
    market sentinels (buy at 1, sell at 0) pass through.
    """
    if price is None or str(side).lower() != "no":
        return price
    if (action == "buy" and price == 1) or (action == "sell" and price == 0):
        return price
    return round(1 - price, 6)


def position_rows(resp):
    """Position rows from GET /portfolio/positions ({positions: [...], summary})."""
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for key in ("positions", "data"):
            if isinstance(resp.get(key), list):
                return resp[key]
    return []


# TODO TICKET-002: Position / Fill field names below come from the docs' schemas
# (Appendix A) and have not been seen live. Every reader of a position or fill row goes
# through these tuples (first key present wins); fix them here once real payloads are seen.
POSITION_FIELDS = {
    "exchange_id": ("exchangeId", "exchange_id"),
    "quantity": ("quantity", "shares", "size", "position", "netQuantity"),  # +YES / -NO
    "side": ("side", "outcome"),
    "cost_basis": ("costBasis",),          # $ paid for the position
    "avg_cost": ("avgCost",),              # $ per share
    "lots": ("lots",),                     # [{side, quantity, entryPrice}]
    "lot_side": ("side",),
    "lot_quantity": ("quantity",),
    "lot_entry_price": ("entryPrice",),
}
FILL_FIELDS = {
    "id": ("fillId", "tradeId", "id"),
    "price": ("price", "fillPrice"),       # per share of the fill's side (TICKET-056)
    "quantity": ("quantity", "size", "shares", "filledQuantity"),   # negative for NO
}
# avgCost / lot entryPrice of a NO position: what was paid per NO share (seen live on
# 2026-10-01, TICKET-056).
NO_COST_IS_YES_PRICE = False


def field(row, name, fields=POSITION_FIELDS, numeric=False):
    """First of fields[name] present in row (a number if numeric), else None."""
    for key in fields[name]:
        v = row.get(key) if isinstance(row, dict) else None
        if v is None:
            continue
        if numeric and (isinstance(v, bool) or not isinstance(v, (int, float))):
            continue
        return v
    return None


def position_side_qty(p):
    """(side, shares) for one position row.

    Docs: `quantity` is signed, +YES / -NO. An explicit side/outcome field, if a
    row ever has one, wins and the quantity is taken as unsigned.
    """
    qty = field(p, "quantity", numeric=True) or 0
    side = str(field(p, "side") or "").lower()
    if side not in ("yes", "no"):
        side = "no" if qty < 0 else "yes"
    return side, abs(qty)


def _per_share(price, side):
    return (1 - price) if side == "no" and NO_COST_IS_YES_PRICE else price


def position_costs_by_side(p):
    """{side: $ paid} for the side(s) one position row reports, or None if it doesn't say.
    lots (side, quantity, entryPrice) first, then costBasis, then avgCost x shares; the
    last two go to the side of the signed quantity. This and position_cost are the only
    places that read the cost fields (TICKET-002)."""
    lots = field(p, "lots")
    if isinstance(lots, list) and lots:
        out = {}
        for lot in lots:
            side = str(field(lot, "lot_side") or "").lower()
            q = field(lot, "lot_quantity", numeric=True)
            price = field(lot, "lot_entry_price", numeric=True)
            if side not in ("yes", "no") or q is None or price is None:
                break
            out[side] = out.get(side, 0.0) + abs(q) * _per_share(float(price), side)
        else:
            return out
    side, qty = position_side_qty(p)
    v = field(p, "cost_basis", numeric=True)
    if v is not None:
        return {side: abs(float(v))}
    avg = field(p, "avg_cost", numeric=True)
    if avg is not None:
        return {side: _per_share(abs(float(avg)), side) * qty}
    return None


def position_cost(p):
    """$ paid for one position row (both sides), or None if the row doesn't say."""
    c = position_costs_by_side(p)
    return None if c is None else sum(c.values())


if __name__ == "__main__":
    sm = SuperMarket()
    print(json.dumps(sm.get_account(), indent=2))
    print("Available:", sm.get_available_balance())
    for m in sm.list_markets(limit=5)["data"]:
        print(f"[{m['id']}] {m['title']}  exchanges={[e['id'] for e in m['exchanges']]}")
