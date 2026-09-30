"""Executor + InventoryManager end to end against the real API.

The read-only sync test runs with any valid key. The rest place far-from-market orders
(opt-in: SUPERMARKET_LIVE_TRADING=1).
"""
import asyncio
import logging

import pytest

from helpers import SAFE_NO_BUY, SAFE_QTY, SAFE_YES_BUY
from executor import Executor, OrderRequest, _order_ids_in
from inventory import InventoryManager


async def _collect(inbox, want, kinds=("accepted", "rejected"), timeout=30):
    """Read reports until `want` of the given kinds arrived; return all reports seen."""
    seen, got = [], 0
    async def loop():
        nonlocal got
        while got < want:
            r = await inbox.get()
            seen.append(r)
            got += r.kind in kinds
    await asyncio.wait_for(loop(), timeout)
    return seen


async def test_inventory_sync_parses_real_payloads(sm, ctx, caplog):
    """Positions and open orders from REST must parse without falling back to warnings."""
    caplog.set_level(logging.WARNING, logger="supermarket.inventory")
    inv = InventoryManager(sm, tournament_id=ctx.tournament_id, slug=ctx.slug)
    await inv.sync()
    assert inv.last_sync_at is not None
    assert "position row without side" not in caplog.text, caplog.text
    assert "unparseable order" not in caplog.text, caplog.text
    df = inv.to_dataframe()
    if len(df):
        assert (df["yes"] >= 0).all() and (df["no"] >= 0).all()
    # A second sync right after must agree with the first.
    assert await inv.sync() == []


@pytest.mark.trading
@pytest.mark.realtime
async def test_executor_urgent_batch_and_cancel(sm, ctx, trading):
    ex = Executor(sm)
    inbox = ex.register("live-test")
    inv = InventoryManager(sm, tournament_id=ctx.tournament_id, slug=ctx.slug)
    inv.attach(ex)
    await inv.sync()
    runner = asyncio.create_task(ex.run())
    try:
        await asyncio.sleep(2)  # let the feed join the user channel

        urgent = OrderRequest.place("live-test", ctx.exchange_id, "yes", "buy", SAFE_QTY,
                                    SAFE_YES_BUY, ctx.tournament_id, urgent=True)
        b1 = OrderRequest.place("live-test", ctx.exchange_id, "yes", "buy", SAFE_QTY,
                                SAFE_YES_BUY, ctx.tournament_id)
        b2 = OrderRequest.place("live-test", ctx.exchange_id, "no", "buy", SAFE_QTY,
                                SAFE_NO_BUY, ctx.tournament_id)
        for r in (urgent, b1, b2):
            await ex.submit(r)

        reports = await _collect(inbox, 3)
        for r in reports:  # register for teardown cleanup before any assertion
            trading.extend(oid for oid, _ in _order_ids_in(r.data))
        replies = {r.request_id: r for r in reports if r.kind in ("accepted", "rejected")}
        assert set(replies) == {urgent.request_id, b1.request_id, b2.request_id}
        for r in replies.values():
            assert r.kind == "accepted", (r.error, r.data)
            assert r.order_id, f"no order id in reply: {r.data}"
        ids = {r.order_id for r in replies.values()}
        assert len(ids) == 3, "batch reply was not split per order"

        # Inventory saw all three as resting orders.
        assert ids <= {o.order_id for o in inv.orders(ctx.exchange_id)}
        check = inv.max_exposure(OrderRequest.place(
            "live-test", ctx.exchange_id, "yes", "buy", 1, SAFE_YES_BUY))
        assert check["resting"] >= 1

        # Cancel everything on the exchange; websocket should report order updates.
        await ex.submit(OrderRequest.cancel_all("live-test", exchange_id=ctx.exchange_id,
                                                tournament_id=ctx.tournament_id))
        more = await _collect(inbox, 1, timeout=30)
        assert any(r.kind == "accepted" for r in more)
        updates = [r for r in more if r.kind == "order_update"]
        try:
            updates += [r for r in await _collect(inbox, 1, kinds=("order_update",), timeout=15)
                        if r.kind == "order_update"]
        except asyncio.TimeoutError:
            pass
        assert updates, "no order_update arrived over the websocket after cancel-all"
        assert {u.order_id for u in updates} <= ids | {None}

        # REST is the source of truth: nothing of ours is still open.
        await inv.sync()
        assert not ids & {o.order_id for o in inv.orders(ctx.exchange_id)}
    finally:
        await ex.stop()
        await asyncio.wait_for(runner, 5)  # run() returns after stop()


@pytest.mark.trading
async def test_executor_rejects_invalid_order(sm, ctx, trading):
    ex = Executor(sm, realtime=False)
    inbox = ex.register("live-test")
    runner = asyncio.create_task(ex.run())
    try:
        bad = OrderRequest("live-test", "place", {
            "exchange_id": "999999999", "side": "yes", "action": "buy",
            "quantity": SAFE_QTY, "price": SAFE_YES_BUY,
            "tournament_id": ctx.tournament_id}, urgent=True)
        await ex.submit(bad)
        (rep,) = await _collect(inbox, 1)
        assert rep.kind == "rejected" and rep.request_id == bad.request_id
        assert rep.error.code in ("NOT_FOUND", "VALIDATION_ERROR", "INVALID_ID")
    finally:
        await ex.stop()
        await asyncio.wait_for(runner, 5)  # run() returns after stop()


@pytest.mark.trading
async def test_multi_leg_through_executor_is_tracked(sm, ctx, trading):
    ex = Executor(sm, realtime=False)
    inbox = ex.register("live-test")
    inv = InventoryManager(sm, tournament_id=ctx.tournament_id, slug=ctx.slug)
    inv.attach(ex)
    runner = asyncio.create_task(ex.run())
    try:
        req = OrderRequest.multi_leg("live-test", [
            {"exchange_id": ctx.exchange_id, "side": "yes", "action": "buy",
             "quantity": SAFE_QTY, "price": SAFE_YES_BUY},
            {"exchange_id": ctx.exchange_id, "side": "no", "action": "buy",
             "quantity": SAFE_QTY, "price": SAFE_NO_BUY},
        ], tournament_id=ctx.tournament_id)
        assert inv.max_exposure(req)["allowed"]
        await ex.submit(req)
        (rep,) = await _collect(inbox, 1)
        trading.extend(oid for oid, _ in _order_ids_in(rep.data))
        assert rep.kind == "accepted", (rep.error, rep.data)
        tracked = [o for o in inv.orders(ctx.exchange_id) if o.bot_id == "live-test"]
        assert len(tracked) == 2, f"legs not mapped to order ids; reply: {rep.data}"
    finally:
        await ex.stop()
        await asyncio.wait_for(runner, 5)  # run() returns after stop()
