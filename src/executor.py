"""Order executor shared by many strategy bots.

Bots put complete `OrderRequest`s on one queue. The executor waits until the queue is
non-empty, drains it, sends everything over REST, and sends each bot `ExecutionReport`s
in that bot's own inbox: the REST reply first, then fills / order updates / settlements
from the realtime feed for the orders it owns.

    ex = Executor(SuperMarket(tournament_id=...))
    inbox = ex.register("arb_bot")
    asyncio.create_task(ex.run())
    await ex.submit(OrderRequest.place("arb_bot", "36", "yes", "buy", 10, 0.42, urgent=True))
    report = await inbox.get()

Delivery per drain:
    cancel / cancel_all   first, in parallel, on their own threads (so a re-quote cancels
                          before it re-posts, and cancels never queue behind requests
                          waiting for rate budget)
    urgent place          one alone: POST /orders; several: their own POST /orders/batch,
                          sent before the others (every request costs the same budget,
                          TICKET-025)
    multi_leg             its own POST /orders/multi-leg each (atomic)
    place (not urgent)    packed into POST /orders/batch, 50 per call

There is no order placement over the WebSocket; "urgent" means "never wait for a batch".
Ordering is only guaranteed within one drain: a bot needing strict sequencing should wait
for its own `accepted` report before sending the next step.

On `rejected` with code CLIENT_ERROR (network failure after retries) the order may or may
not have been placed. Re-submit the SAME OrderRequest object: its idempotency_key makes the
retry safe.
"""
import asyncio
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Optional

from supermarket_client import SuperMarketError

log = logging.getLogger("supermarket.executor")

BATCH_LIMIT = 50
# Seconds a websocket item waits for its order's owner to be known. Live replies to
# POST /orders came up to ~100 s after the fill (TICKET-061).
UNMATCHED_TTL = 180.0
CLOSED_STATUSES = {"filled", "cancelled", "canceled", "closed", "expired", "rejected",
                   "settled"}


def _new_id():
    return str(uuid.uuid4())


@dataclass
class OrderRequest:
    """Bot -> executor. Carries everything needed to run the request."""
    bot_id: str
    op: str                  # "place" | "multi_leg" | "cancel" | "cancel_all"
    params: dict             # kwargs for the matching SuperMarket method
    urgent: bool = False     # place only: send now as a single POST /orders
    request_id: str = field(default_factory=_new_id)
    idempotency_key: str = field(default_factory=_new_id)  # place / multi_leg

    @classmethod
    def place(cls, bot_id, exchange_id, side, action, quantity, price=None,
              tournament_id=None, urgent=False):
        return cls(bot_id, "place", {
            "exchange_id": str(exchange_id), "side": side, "action": action,
            "quantity": quantity, "price": price, "tournament_id": tournament_id,
        }, urgent=urgent)

    @classmethod
    def multi_leg(cls, bot_id, legs, tournament_id=None):
        """legs: dicts with exchange_id, side, action, quantity, optional price."""
        return cls(bot_id, "multi_leg", {"legs": legs, "tournament_id": tournament_id})

    @classmethod
    def cancel(cls, bot_id, order_id):
        return cls(bot_id, "cancel", {"order_id": str(order_id)})

    @classmethod
    def cancel_all(cls, bot_id, exchange_id=None, market_id=None, tournament_id=None):
        return cls(bot_id, "cancel_all", {"exchange_id": exchange_id,
                                          "market_id": market_id,
                                          "tournament_id": tournament_id})

    @classmethod
    def cancel_everything(cls, bot_id, tournament_id=None):
        """Emergency stop: cancel every open order in the tournament, all bots' included."""
        return cls(bot_id, "cancel_all", {"everything": True,
                                          "tournament_id": tournament_id})


@dataclass
class ExecutionReport:
    """Executor -> bot inbox."""
    bot_id: str
    kind: str                # accepted | rejected | fill | order_update | settlement | refund | reconciled
                             # | unowned_fill (listeners only, TICKET-061)
    request_id: Optional[str] = None
    order_id: Optional[str] = None
    data: object = None      # raw REST result or websocket item
    error: Optional[SuperMarketError] = None
    at: float = field(default_factory=time.time)
    request: Optional[OrderRequest] = None   # set on accepted / rejected replies


class Executor:
    def __init__(self, client, batch_window=0.0, realtime=True, feed=None):
        """
        client:       SuperMarket (sync; called via asyncio.to_thread)
        batch_window: seconds to wait after the first request so more can join the drain
        realtime:     start a RealtimeFeed on run() to route fills / order updates
        feed:         an already-built RealtimeFeed to use instead of creating one
        """
        self.sm = client
        self.batch_window = batch_window
        self.realtime = realtime
        self.feed = feed
        self.requests = asyncio.Queue()
        self.feed_events = asyncio.Queue()
        self.inboxes = {}
        self.order_owner = {}       # order_id -> bot_id
        self.open_orders = set()    # order ids believed to be resting
        self._unmatched = []        # (deadline, kind, order_id, item)
        self._tasks = set()
        self._running = False
        self.listeners = []         # fn(report), called for every report sent to any bot
        self._cancel_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="sm-cancel")
        self.last_beat = None       # time.monotonic(), set by the feed loop at least every 1 s

    # ------------------------------------------------------------------ bot API

    def add_listener(self, fn):
        """Observe every ExecutionReport (e.g. InventoryManager.on_report). Called on the
        event loop right after the report is put in the bot's inbox; must not block."""
        self.listeners.append(fn)

    def register(self, bot_id):
        """Create (or return) the bot's inbox of ExecutionReports."""
        return self.inboxes.setdefault(bot_id, asyncio.Queue())

    async def submit(self, request):
        self.submit_nowait(request)

    def submit_nowait(self, request):
        if request.bot_id not in self.inboxes:
            raise ValueError(f"bot {request.bot_id!r} is not registered")
        if request.op not in ("place", "multi_leg", "cancel", "cancel_all"):
            raise ValueError(f"unknown op {request.op!r}")
        self.requests.put_nowait(request)

    # ------------------------------------------------------------------ lifecycle

    async def run(self):
        """Run until stop(). Starts the realtime feed if enabled."""
        self._running = True
        loop = asyncio.get_running_loop()
        if self.realtime and self.feed is None:
            from supermarket_realtime import RealtimeFeed
            self.feed = RealtimeFeed(
                self.sm, sink=lambda ev: loop.call_soon_threadsafe(
                    self.feed_events.put_nowait, ev))
            await asyncio.to_thread(self.feed.subscribe_user)
            self.feed.start()
        self._main = asyncio.gather(self._request_loop(), self._feed_loop())
        try:
            await self._main
        except asyncio.CancelledError:
            if self._running:
                raise

    async def stop(self):
        """Stop the loops and the feed; wait for in-flight REST calls. Open orders are
        left alone: cancel them yourself first if you want that."""
        self._running = False
        if self.feed is not None:
            await asyncio.to_thread(self.feed.stop)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._cancel_pool.shutdown(wait=False)
        if getattr(self, "_main", None):
            self._main.cancel()

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ------------------------------------------------------------------ request side

    async def _request_loop(self):
        while True:
            first = await self.requests.get()
            if self.batch_window > 0:
                await asyncio.sleep(self.batch_window)
            drained = [first]
            while True:
                try:
                    drained.append(self.requests.get_nowait())
                except asyncio.QueueEmpty:
                    break
            await self._dispatch(drained)

    async def _dispatch(self, reqs):
        cancels = [r for r in reqs if r.op in ("cancel", "cancel_all")]
        urgent = [r for r in reqs if r.op == "place" and r.urgent]
        legs = [r for r in reqs if r.op == "multi_leg"]
        batched = [r for r in reqs if r.op == "place" and not r.urgent]

        # Cancels go first: start them and let them reach the wire before placements.
        for r in cancels:
            self._spawn(self._run_single(r))
        await asyncio.sleep(0)
        if len(urgent) > 1:
            for i in range(0, len(urgent), BATCH_LIMIT):
                self._spawn(self._run_batch(urgent[i:i + BATCH_LIMIT]))
            urgent = []
        for r in urgent + legs:
            self._spawn(self._run_single(r))
        for i in range(0, len(batched), BATCH_LIMIT):
            self._spawn(self._run_batch(batched[i:i + BATCH_LIMIT]))

    async def _run_single(self, r):
        p = r.params
        try:
            if r.op == "place":
                result = await asyncio.to_thread(
                    self.sm.place_order, p["exchange_id"], p["side"], p["action"],
                    p["quantity"], p.get("price"), tournament_id=p.get("tournament_id"),
                    idempotency_key=r.idempotency_key)
            elif r.op == "multi_leg":
                result = await asyncio.to_thread(
                    self.sm.place_multi_leg, p["legs"], tournament_id=p.get("tournament_id"),
                    idempotency_key=r.idempotency_key)
            elif r.op == "cancel":
                result = await self._in_cancel_pool(self.sm.cancel_order, p["order_id"])
            else:
                result = await self._in_cancel_pool(
                    lambda: self.sm.cancel_all(
                        exchange_id=p.get("exchange_id"), market_id=p.get("market_id"),
                        tournament_id=p.get("tournament_id"),
                        everything=p.get("everything", False)))
        except Exception as e:
            err = _as_error(e)
            if r.op in ("place", "multi_leg"):
                _mark_uncertain(err, e)
            self._reply(r, "rejected", data=getattr(e, "body", None), error=err)
            return
        if r.op == "cancel":
            self.open_orders.discard(p["order_id"])
            self._reply(r, "accepted", result, order_id=p["order_id"])
        else:
            self._reply(r, "accepted", result)

    async def _in_cancel_pool(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._cancel_pool, fn, *args)

    async def _run_batch(self, reqs):
        orders = [dict(r.params) for r in reqs]
        # One idempotency key per batch call; the client's retries reuse it, so a 503
        # time-budget cut resumes instead of double-placing.
        try:
            result = await asyncio.to_thread(self.sm.place_batch, orders,
                                             idempotency_key=_new_id())
            error = None
        except Exception as e:
            result, error = getattr(e, "body", None), _mark_uncertain(_as_error(e), e)

        items = _split_batch_result(result, len(reqs))
        if items is None:
            # Unknown shape (or whole-call failure): don't guess per item.
            for r in reqs:
                if error is not None:
                    self._reply(r, "rejected", result, error=error)
                else:
                    self._reply(r, "accepted", result)
            return
        for r, item in zip(reqs, items):
            item_error = _item_error(item)
            if item_error is not None:
                _mark_uncertain(item_error)
                self._reply(r, "rejected", item, error=item_error)
            else:
                self._reply(r, "accepted", item)

    def _reply(self, r, kind, data=None, error=None, order_id=None):
        found = []
        if kind == "accepted" and r.op in ("place", "multi_leg"):
            found = list(_order_ids_in(data))
            if found:
                order_id = order_id or found[0][0]
        if r.op in ("place", "multi_leg"):
            p = r.params
            what = (f"{p['action']} {p['quantity']} {p['side']} @ {p.get('price')} "
                    f"on {p['exchange_id']}" if r.op == "place" else f"{len(p['legs'])} legs")
            if kind == "accepted":
                log.info("ORDER %s %s [%s] id=%s reply=%s", r.op, what, r.bot_id, order_id,
                         str(data)[:500])
            else:
                log.warning("ORDER REJECTED %s %s [%s]: %s %s", r.op, what, r.bot_id, error,
                            str(data)[:500])
        elif kind != "accepted":
            log.warning("%s rejected [%s]: %s", r.op, r.bot_id, error)
        # Post the reply before tracking: tracking flushes buffered fills, which must
        # reach the bot (and listeners) after the `accepted` that introduces the order.
        self._post(ExecutionReport(r.bot_id, kind, request_id=r.request_id,
                                   order_id=order_id, data=data, error=error, request=r))
        for oid, is_open in found:
            self._track(oid, r.bot_id, is_open)

    def _post(self, report):
        self.inboxes[report.bot_id].put_nowait(report)
        self._notify(report)

    def _notify(self, report):
        for fn in self.listeners:
            try:
                fn(report)
            except Exception:
                log.exception("listener %r failed on %s", fn, report.kind)

    def _track(self, order_id, bot_id, is_open):
        self.order_owner[order_id] = bot_id
        if is_open is False:
            self.open_orders.discard(order_id)
        else:
            self.open_orders.add(order_id)
        self._flush_unmatched(order_id)

    # ------------------------------------------------------------------ realtime side

    async def _feed_loop(self):
        while True:
            self.last_beat = time.monotonic()
            try:
                ev = await asyncio.wait_for(self.feed_events.get(), timeout=1.0)
            except asyncio.TimeoutError:
                self._prune_unmatched()
                continue
            if ev.kind == "account":
                self._route_account(ev.payload)
            elif ev.kind == "resync" and (ev.topic == "*" or ev.topic.startswith("user:")):
                self._spawn(self._reconcile())
            self._prune_unmatched()

    def _route_account(self, payload):
        for key, kind in (("fills", "fill"), ("orderUpdates", "order_update"),
                          ("settlements", "settlement"), ("refunds", "refund")):
            for item in payload.get(key) or []:
                log.info("WS %s %s", kind.upper(), str(item)[:500])
                oid = _item_order_id(item, allow_id=(kind == "order_update"))
                if oid is None:
                    if kind in ("settlement", "refund"):
                        for bot_id in self.inboxes:  # market-level: everyone may hold it
                            self._deliver(bot_id, kind, None, item)
                    else:
                        log.warning("%s without order id: %s", kind, item)
                    continue
                if kind == "order_update":
                    self._update_open_state(oid, item)
                bot_id = self.order_owner.get(oid)
                if bot_id is None:
                    # Websocket can beat the REST reply; hold until we learn the owner.
                    self._unmatched.append((time.monotonic() + UNMATCHED_TTL, kind, oid, item))
                    if kind == "fill":
                        # listeners only (no bot owns it yet): the inventory can match it
                        # to an in-flight order and book the position now (TICKET-061)
                        self._notify(ExecutionReport(None, "unowned_fill", order_id=oid,
                                                     data=item))
                else:
                    self._deliver(bot_id, kind, oid, item)

    def _deliver(self, bot_id, kind, order_id, item):
        self._post(ExecutionReport(bot_id, kind, order_id=order_id, data=item))

    def _flush_unmatched(self, order_id):
        if not self._unmatched:
            return
        keep = []
        for entry in self._unmatched:
            _, kind, oid, item = entry
            if oid == order_id:
                if kind == "order_update":   # the reply's open flag may predate it
                    self._update_open_state(oid, item)
                self._deliver(self.order_owner[oid], kind, oid, item)
            else:
                keep.append(entry)
        self._unmatched = keep

    def _prune_unmatched(self):
        now = time.monotonic()
        expired = [e for e in self._unmatched if e[0] <= now]
        if expired:
            for _, kind, oid, item in expired:
                log.info("dropping %s for unknown order %s (not ours?)", kind, oid)
            self._unmatched = [e for e in self._unmatched if e[0] > now]

    def _update_open_state(self, order_id, item):
        status = str(item.get("status", "")).lower()
        if item.get("open") is False or status in CLOSED_STATUSES:
            self.open_orders.discard(order_id)
        elif item.get("open") is True or status == "open":
            if order_id in self.order_owner:
                self.open_orders.add(order_id)

    async def _reconcile(self):
        """After a (re)connect / gap: re-read every open order over REST. With
        get_open_orders that is one paged list (1 request per 200 orders) instead of one
        GET per order (TICKET-025); an order missing from the list is reported closed."""
        if hasattr(self.sm, "get_open_orders"):
            try:
                rows = await asyncio.to_thread(self.sm.get_open_orders)
            except Exception as e:
                log.warning("reconcile: open orders not read: %s", e)
                return
            listed = {}
            for row in rows or []:
                oid = _item_order_id(row, allow_id=True)
                if oid is not None:
                    listed[oid] = row
            for oid in list(self.open_orders):
                item = listed.get(oid, {"id": oid, "open": False, "status": "closed"})
                self._update_open_state(oid, item)
                bot_id = self.order_owner.get(oid)
                if bot_id:
                    self._deliver(bot_id, "reconciled", oid, item)
            return

        async def one(oid):
            try:
                data = await asyncio.to_thread(self.sm.get_order, oid)
            except Exception as e:
                log.warning("reconcile %s failed: %s", oid, e)
                return
            item = data.get("data", data) if isinstance(data, dict) else data
            if isinstance(item, dict):
                self._update_open_state(oid, item)
            bot_id = self.order_owner.get(oid)
            if bot_id:
                self._deliver(bot_id, "reconciled", oid, data)
        await asyncio.gather(*(one(oid) for oid in list(self.open_orders)))


# ---------------------------------------------------------------------- helpers

def _as_error(e):
    if isinstance(e, SuperMarketError):
        return e
    return SuperMarketError(0, "CLIENT_ERROR", f"{type(e).__name__}: {e}")


# The order may exist on the server even though the call failed: the idempotency lease was
# still held (REQUEST_IN_FLIGHT, seen live with ~110 s replies), the status is unknown, a
# 503 cut a batch short, or the connection died after sending (TICKET-059).
UNCERTAIN_CODES = {"REQUEST_IN_FLIGHT", "ORDER_STATUS_UNKNOWN", "SERVICE_UNAVAILABLE"}


def _mark_uncertain(err, exc=None):
    """Set err.uncertain: True when a failed placement may still have reached the book."""
    err.uncertain = bool(err.code in UNCERTAIN_CODES
                         or getattr(err, "after_network_retry", False)
                         or isinstance(exc, (OSError, TimeoutError)))
    return err


def _split_batch_result(result, n):
    """Per-item results of a batch, in request order, or None if the shape is unknown.
    The batch response isn't documented: adjust once a real one has been seen."""
    items = None
    if isinstance(result, list):
        items = result
    elif isinstance(result, dict):
        for key in ("results", "data", "orders", "items"):
            if isinstance(result.get(key), list):
                items = result[key]
                break
    if items is None or len(items) != n:
        return None
    return items


def _item_error(item):
    """Error for one batch item, or None if it succeeded.

    Seen live (POST /orders/batch, 422):
        {"index": 0, "ok": false, "status": 403, "data": {"error": "Tournament has not started yet"}}
    i.e. the error sits under `data.error` and may be a plain string."""
    if not isinstance(item, dict):
        return None
    data = item.get("data") if isinstance(item.get("data"), dict) else {}
    err = item.get("error") or data.get("error")
    status = item.get("status")
    if err or (isinstance(status, int) and status >= 400) or item.get("ok") is False:
        err = err if isinstance(err, dict) else {"message": err}
        return SuperMarketError(status if isinstance(status, int) else 0,
                                err.get("code") or _code_for_status(status),
                                err.get("message") or "batch item failed",
                                err.get("details"), item)
    return None


def _code_for_status(status):
    """Best-guess error code when a batch item only carries an HTTP status."""
    return {400: "VALIDATION_ERROR", 401: "UNAUTHORIZED", 403: "FORBIDDEN",
            404: "NOT_FOUND", 409: "CONFLICT", 422: "RELATIONSHIP_VIOLATION",
            429: "RATE_LIMITED", 503: "SERVICE_UNAVAILABLE"}.get(status, "BATCH_ITEM_ERROR")


def _order_ids_in(data, _depth=0):
    """Yield (order_id, is_open) for every order found in a REST reply."""
    if _depth > 4:
        return
    if isinstance(data, list):
        for x in data:
            yield from _order_ids_in(x, _depth + 1)
    elif isinstance(data, dict):
        oid = data.get("orderId", data.get("order_id"))
        if oid is not None:
            yield str(oid), data.get("open")
        for v in data.values():
            if isinstance(v, (dict, list)):
                yield from _order_ids_in(v, _depth + 1)


def _item_order_id(item, allow_id=False):
    if not isinstance(item, dict):
        return None
    oid = item.get("orderId", item.get("order_id"))
    if oid is None and allow_id:
        oid = item.get("id")
    return None if oid is None else str(oid)


# ---------------------------------------------------------------------- demo

class DryRunClient:
    """Prints calls and returns fake results. Nothing is sent."""
    def __init__(self):
        self._n = 1000

    def _oid(self):
        self._n += 1
        return str(self._n)

    def place_order(self, exchange_id, side, action, quantity, price=None, **kw):
        print(f"  POST /orders {action} {quantity} {side} @ {price or 'MKT'} on {exchange_id}")
        return {"orderId": self._oid(), "open": price is not None, "quantityTraded": 0}

    def place_batch(self, orders, **kw):
        print(f"  POST /orders/batch ({len(orders)} orders)")
        return {"results": [{"status": 201, "orderId": self._oid(), "open": True}
                            for _ in orders]}

    def place_multi_leg(self, legs, **kw):
        print(f"  POST /orders/multi-leg ({len(legs)} legs)")
        return {"legs": [{"orderId": self._oid(), "open": True} for _ in legs]}

    def cancel_order(self, order_id):
        print(f"  DELETE /orders/{order_id}")
        return {"cancelled": True}

    def cancel_all(self, **kw):
        print(f"  POST /orders/cancel-all {kw}")
        return {"cancelled": 0}

    def get_order(self, order_id):
        return {"orderId": order_id, "status": "open"}


async def _demo():
    ex = Executor(DryRunClient(), realtime=False)
    inboxes = {b: ex.register(b) for b in ("arb", "mm")}
    runner = asyncio.create_task(ex.run())

    await ex.submit(OrderRequest.cancel_all("mm", exchange_id="36"))
    await ex.submit(OrderRequest.place("mm", "36", "yes", "buy", 10, 0.40))
    await ex.submit(OrderRequest.place("mm", "36", "no", "buy", 10, 0.45))
    await ex.submit(OrderRequest.place("arb", "41", "yes", "buy", 5, urgent=True))
    await ex.submit(OrderRequest.multi_leg("arb", [
        {"exchange_id": "41", "side": "yes", "action": "buy", "quantity": 5, "price": 0.3},
        {"exchange_id": "42", "side": "no", "action": "buy", "quantity": 5, "price": 0.6},
    ]))
    await asyncio.sleep(0.3)
    for bot, inbox in inboxes.items():
        while not inbox.empty():
            rep = inbox.get_nowait()
            print(f"[{bot}] {rep.kind} order={rep.order_id} data={rep.data}")
    await ex.stop()
    runner.cancel()


if __name__ == "__main__":
    asyncio.run(_demo())
