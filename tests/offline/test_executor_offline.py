"""Executor routing, batching and websocket handling with a fake REST client."""
import asyncio
import threading
import time

import pytest

from executor import (Executor, OrderRequest, _item_error, _order_ids_in,
                      _split_batch_result)
from supermarket_client import SuperMarketError
from supermarket_realtime import Event


class FakeSM:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.n = 100
        self.batch_delay = 0
        self.batch_result = None

    def _log(self, *c):
        with self.lock:
            self.calls.append(c)

    def _oid(self):
        with self.lock:
            self.n += 1
            return str(self.n)

    def place_order(self, ex, side, action, qty, price=None, **kw):
        self._log("place", ex, kw["idempotency_key"])
        return {"orderId": self._oid(), "open": True}

    def place_batch(self, orders, **kw):
        self._log("batch", len(orders))
        time.sleep(self.batch_delay)
        if self.batch_result:
            return self.batch_result(orders)
        return {"results": [{"status": 201, "orderId": self._oid(), "open": True}
                            for _ in orders]}

    def place_multi_leg(self, legs, **kw):
        self._log("multi", len(legs))
        return {"legs": [{"orderId": self._oid(), "open": True} for _ in legs]}

    def cancel_order(self, oid):
        self._log("cancel", oid)
        time.sleep(0.05)
        return {"ok": True}

    def cancel_all(self, **kw):
        self._log("cancel_all", kw)
        return {}

    def get_order(self, oid):
        self._log("get_order", oid)
        return {"orderId": oid, "status": "filled"}


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


@pytest.fixture
async def rig():
    sm = FakeSM()
    ex = Executor(sm, realtime=False)
    a, b = ex.register("a"), ex.register("b")
    task = asyncio.create_task(ex.run())
    yield sm, ex, a, b
    await ex.stop()
    await asyncio.wait_for(task, 5)  # run() returns after stop()


async def test_batch_urgent_and_cancel_first(rig):
    sm, ex, a, b = rig
    for r in [OrderRequest.place("a", "1", "yes", "buy", 1, 0.5),
              OrderRequest.place("b", "2", "no", "buy", 1, 0.5),
              OrderRequest.place("b", "3", "yes", "sell", 1, urgent=True),
              OrderRequest.cancel("a", "999")]:
        ex.submit_nowait(r)
    await asyncio.sleep(0.3)
    kinds = [c[0] for c in sm.calls]
    assert kinds[0] == "cancel", kinds
    assert kinds.count("batch") == 1 and kinds.count("place") == 1
    assert next(c for c in sm.calls if c[0] == "batch")[1] == 2
    ra, rb = drain(a), drain(b)
    assert len(ra) == 2 and all(r.bot_id == "a" and r.kind == "accepted" for r in ra)
    assert len(rb) == 2 and all(r.bot_id == "b" and r.kind == "accepted" for r in rb)
    assert all(r.request is not None for r in ra + rb)


async def test_cancel_everything_passes_the_emergency_flag(rig):
    sm, ex, a, b = rig
    ex.submit_nowait(OrderRequest.cancel_everything("a", tournament_id="T1"))
    await asyncio.sleep(0.2)
    (_, kw), = [c for c in sm.calls if c[0] == "cancel_all"]
    assert kw["everything"] is True and kw["tournament_id"] == "T1"
    assert kw["exchange_id"] is None and kw["market_id"] is None
    assert drain(a)[0].kind == "accepted"


async def test_batch_chunks_of_50(rig):
    sm, ex, a, b = rig
    for _ in range(120):
        ex.submit_nowait(OrderRequest.place("a", "1", "yes", "buy", 1, 0.5))
    await asyncio.sleep(0.3)
    assert sorted(c[1] for c in sm.calls if c[0] == "batch") == [20, 50, 50]
    assert len(drain(a)) == 120


async def test_partial_batch_split_per_item(rig):
    sm, ex, a, b = rig
    sm.batch_result = lambda orders: {"results": [
        {"status": 201, "orderId": "500", "open": True},
        {"status": 400, "error": {"code": "VALIDATION_ERROR", "message": "off tick"}}]}
    req_a = OrderRequest.place("a", "1", "yes", "buy", 1, 0.5)
    ex.submit_nowait(req_a)
    ex.submit_nowait(OrderRequest.place("b", "1", "yes", "buy", 1, 0.5))
    await asyncio.sleep(0.2)
    (ra,), (rb,) = drain(a), drain(b)
    assert ra.kind == "accepted" and ra.order_id == "500" and ra.request_id == req_a.request_id
    assert rb.kind == "rejected" and rb.error.code == "VALIDATION_ERROR"


async def test_unknown_batch_shape_gives_everyone_the_raw_reply(rig):
    sm, ex, a, b = rig
    sm.batch_result = lambda orders: {"weird": True}
    ex.submit_nowait(OrderRequest.place("a", "1", "yes", "buy", 1, 0.5))
    ex.submit_nowait(OrderRequest.place("b", "1", "yes", "buy", 1, 0.5))
    await asyncio.sleep(0.2)
    (ra,), (rb,) = drain(a), drain(b)
    assert ra.kind == rb.kind == "accepted" and ra.data == rb.data == {"weird": True}


async def test_multi_leg_tracks_every_leg(rig):
    sm, ex, a, b = rig
    ex.submit_nowait(OrderRequest.multi_leg("a", [
        {"exchange_id": "1", "side": "yes", "action": "buy", "quantity": 1, "price": 0.3},
        {"exchange_id": "2", "side": "no", "action": "buy", "quantity": 1, "price": 0.6}]))
    await asyncio.sleep(0.2)
    (r,) = drain(a)
    assert r.kind == "accepted"
    assert {ex.order_owner[o] for o in ("101", "102")} == {"a"}


async def test_early_fill_is_buffered_then_delivered(rig):
    sm, ex, a, b = rig
    ex.feed_events.put_nowait(Event("account", "user:x", "account_batch", {
        "fills": [{"orderId": "101", "quantity": 1}],
        "orderUpdates": [{"orderId": "101", "status": "filled"}]}))
    await asyncio.sleep(0.05)
    assert drain(a) == [] and drain(b) == []
    ex.submit_nowait(OrderRequest.place("b", "1", "yes", "buy", 1, urgent=True))  # -> 101
    await asyncio.sleep(0.2)
    # `accepted` must come first so listeners learn the order before its fills.
    assert [r.kind for r in drain(b)] == ["accepted", "fill", "order_update"]


async def test_settlement_without_order_goes_to_everyone(rig):
    sm, ex, a, b = rig
    ex.feed_events.put_nowait(Event("account", "user:x", "account_batch",
                                    {"settlements": [{"marketId": "9", "settledWith": "YES"}]}))
    await asyncio.sleep(0.1)
    assert [r.kind for r in drain(a)] == ["settlement"]
    assert [r.kind for r in drain(b)] == ["settlement"]


async def test_resync_reconciles_open_orders(rig):
    sm, ex, a, b = rig
    ex.submit_nowait(OrderRequest.place("a", "1", "yes", "buy", 1, 0.5))
    ex.submit_nowait(OrderRequest.place("b", "1", "yes", "buy", 1, 0.5))
    await asyncio.sleep(0.2)
    drain(a), drain(b)
    assert ex.open_orders == {"101", "102"}
    ex.feed_events.put_nowait(Event("resync", "user:x", "resync", reason="joined"))
    await asyncio.sleep(0.2)
    assert [r.kind for r in drain(a)] == ["reconciled"]
    assert [r.kind for r in drain(b)] == ["reconciled"]
    assert ex.open_orders == set()


async def test_urgent_not_blocked_by_slow_batch(rig):
    sm, ex, a, b = rig
    sm.batch_delay = 1.0
    ex.submit_nowait(OrderRequest.place("a", "1", "yes", "buy", 1, 0.5))
    await asyncio.sleep(0.1)
    t0 = time.monotonic()
    ex.submit_nowait(OrderRequest.place("b", "1", "yes", "buy", 1, urgent=True))
    while not [r for r in drain(b) if r.kind == "accepted"]:
        await asyncio.sleep(0.01)
    assert time.monotonic() - t0 < 0.3


async def test_client_error_and_safe_resubmit(rig):
    sm, ex, a, b = rig
    orig, state = sm.place_order, {"fail": True}

    def flaky(*args, **kw):
        if state["fail"]:
            state["fail"] = False
            sm._log("place", args[0], kw["idempotency_key"])
            raise OSError("connection reset")
        return orig(*args, **kw)
    sm.place_order = flaky
    req = OrderRequest.place("a", "1", "yes", "buy", 1, urgent=True)
    ex.submit_nowait(req)
    await asyncio.sleep(0.1)
    (r,) = drain(a)
    assert r.kind == "rejected" and r.error.code == "CLIENT_ERROR"
    ex.submit_nowait(req)  # same object -> same idempotency key
    await asyncio.sleep(0.1)
    keys = [c[2] for c in sm.calls if c[0] == "place"]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert drain(a)[0].kind == "accepted"


async def test_listener_sees_everything_and_failures_are_isolated(rig):
    sm, ex, a, b = rig
    seen = []
    ex.add_listener(lambda r: 1 / 0)
    ex.add_listener(seen.append)
    ex.submit_nowait(OrderRequest.place("a", "1", "yes", "buy", 1, urgent=True))
    await asyncio.sleep(0.1)
    assert [r.kind for r in drain(a)] == ["accepted"]
    assert [r.kind for r in seen] == ["accepted"]


async def test_submit_validation(rig):
    sm, ex, a, b = rig
    with pytest.raises(ValueError):
        ex.submit_nowait(OrderRequest.place("stranger", "1", "yes", "buy", 1))
    with pytest.raises(ValueError):
        ex.submit_nowait(OrderRequest("a", "teleport", {}))


def test_helpers():
    assert _split_batch_result({"results": [1, 2]}, 2) == [1, 2]
    assert _split_batch_result([1, 2], 2) == [1, 2]
    assert _split_batch_result({"results": [1]}, 2) is None
    assert _item_error({"status": 201}) is None
    assert _item_error({"status": 422, "error": {"code": "X"}}).code == "X"
    assert _item_error({"ok": False, "error": "boom"}).message == "boom"
    assert [o for o, _ in _order_ids_in({"legs": [{"orderId": 1}, {"orderId": 2}]})] == ["1", "2"]
    assert isinstance(_item_error({"error": "x"}), SuperMarketError)


# Real payload captured from POST /orders/batch (422) while the tournament was in draft.
REAL_BATCH_422 = {"results": [
    {"index": 0, "ok": False, "status": 403, "data": {"error": "Tournament has not started yet"}},
    {"index": 1, "ok": False, "status": 403, "data": {"error": "Tournament has not started yet"}}]}


def test_item_error_reads_real_batch_format():
    err = _item_error(REAL_BATCH_422["results"][0])
    assert err.status == 403 and err.code == "FORBIDDEN"
    assert err.message == "Tournament has not started yet"
    assert _split_batch_result(REAL_BATCH_422, 2) == REAL_BATCH_422["results"]


async def test_real_422_batch_rejects_each_bot_with_message(rig):
    sm, ex, a, b = rig

    def boom(orders):
        raise SuperMarketError(422, "HTTP_ERROR", "batch failed", body=REAL_BATCH_422)
    sm.batch_result = boom
    ex.submit_nowait(OrderRequest.place("a", "1", "yes", "buy", 1, 0.5))
    ex.submit_nowait(OrderRequest.place("b", "1", "no", "buy", 1, 0.5))
    await asyncio.sleep(0.2)
    (ra,), (rb,) = drain(a), drain(b)
    for r in (ra, rb):
        assert r.kind == "rejected" and r.error.code == "FORBIDDEN"
        assert r.error.message == "Tournament has not started yet"
