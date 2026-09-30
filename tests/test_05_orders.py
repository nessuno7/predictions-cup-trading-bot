"""Placing and cancelling real orders (opt-in: SUPERMARKET_LIVE_TRADING=1).

Every order is a quantity-1 limit at the far edge of the book, so it rests instead of
trading, and is cancelled on teardown.
"""
import uuid

import pytest

from helpers import SAFE_NO_BUY, SAFE_QTY, SAFE_YES_BUY, data_of, first_order_id
from executor import _order_ids_in, _split_batch_result
from supermarket_client import SuperMarketError

pytestmark = pytest.mark.trading


def _is_open(sm, oid):
    o = data_of(sm.get_order(oid))
    status = str(o.get("status", "")).lower()
    return o.get("open", status == "open")


def test_limit_order_lifecycle(sm, ctx, trading):
    resp = sm.buy(ctx.exchange_id, "yes", SAFE_QTY, price=SAFE_YES_BUY)
    oid = first_order_id(resp)
    trading.append(oid)
    assert data_of(resp).get("open") is True, resp

    assert str(first_order_id(sm.get_order(oid))) == oid
    assert oid in {first_order_id(o) for o in sm.get_open_orders(exchange_id=ctx.exchange_id)}

    sm.cancel_order(oid)
    assert not _is_open(sm, oid)
    assert oid not in {first_order_id(o) for o in sm.get_open_orders(exchange_id=ctx.exchange_id)}


def test_no_side_limit_order(sm, ctx, trading):
    resp = sm.buy(ctx.exchange_id, "no", SAFE_QTY, price=SAFE_NO_BUY)
    oid = first_order_id(resp)
    trading.append(oid)
    assert data_of(resp).get("open") is True, resp


def test_idempotency_key_replays_same_order(sm, ctx, trading):
    key = str(uuid.uuid4())
    a = sm.place_order(ctx.exchange_id, "yes", "buy", SAFE_QTY, SAFE_YES_BUY, idempotency_key=key)
    trading.append(first_order_id(a))
    b = sm.place_order(ctx.exchange_id, "yes", "buy", SAFE_QTY, SAFE_YES_BUY, idempotency_key=key)
    assert first_order_id(a) == first_order_id(b)


def test_idempotency_key_reuse_with_new_payload_conflicts(sm, ctx, trading):
    key = str(uuid.uuid4())
    a = sm.place_order(ctx.exchange_id, "yes", "buy", SAFE_QTY, SAFE_YES_BUY, idempotency_key=key)
    trading.append(first_order_id(a))
    with pytest.raises(SuperMarketError) as exc:
        sm.place_order(ctx.exchange_id, "yes", "buy", SAFE_QTY, 0.01, idempotency_key=key)
    assert exc.value.code == "CONFLICT"


def test_off_tick_price_rejected_by_server(sm, ctx, trading):
    # Bypass the client-side tick check to confirm the server enforces it too.
    with pytest.raises(SuperMarketError) as exc:
        sm.request("POST", "/orders", body={
            "idempotencyKey": str(uuid.uuid4()), "exchangeId": ctx.exchange_id,
            "side": "yes", "action": "buy", "quantity": SAFE_QTY, "price": 0.0123,
            "tournamentId": ctx.tournament_id})
    assert exc.value.code == "VALIDATION_ERROR"


def test_batch_orders_and_split(sm, ctx, trading):
    orders = [
        {"exchange_id": ctx.exchange_id, "side": "yes", "action": "buy",
         "quantity": SAFE_QTY, "price": SAFE_YES_BUY},
        {"exchange_id": ctx.exchange_id, "side": "no", "action": "buy",
         "quantity": SAFE_QTY, "price": SAFE_NO_BUY},
    ]
    resp = sm.place_batch(orders)
    items = _split_batch_result(resp, len(orders))
    ids = [oid for oid, _ in _order_ids_in(resp)]
    trading.extend(ids)
    assert items is not None, f"executor can't split this batch response shape: {resp}"
    assert len(ids) == len(orders), resp


def test_multi_leg(sm, ctx, trading):
    legs = [
        {"exchange_id": ctx.exchange_id, "side": "yes", "action": "buy",
         "quantity": SAFE_QTY, "price": SAFE_YES_BUY},
        {"exchange_id": ctx.exchange_id, "side": "no", "action": "buy",
         "quantity": SAFE_QTY, "price": SAFE_NO_BUY},
    ]
    resp = sm.place_multi_leg(legs)
    ids = [oid for oid, _ in _order_ids_in(resp)]
    trading.extend(ids)
    assert len(ids) == len(legs), f"expected one orderId per leg in: {resp}"


def test_cancel_all_on_exchange(sm, ctx, trading):
    for _ in range(2):
        trading.append(first_order_id(sm.buy(ctx.exchange_id, "yes", SAFE_QTY, price=SAFE_YES_BUY)))
    sm.cancel_all(exchange_id=ctx.exchange_id)
    assert sm.get_open_orders(exchange_id=ctx.exchange_id) == []


def test_order_fills_endpoint(sm, ctx, trading):
    oid = first_order_id(sm.buy(ctx.exchange_id, "yes", SAFE_QTY, price=SAFE_YES_BUY))
    trading.append(oid)
    assert sm.get_order_fills(oid) == []  # resting far from market: nothing filled
