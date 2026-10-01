"""Shared helpers for the live tests."""
from executor import _order_ids_in

# Far from any realistic market: rests on the book instead of trading.
SAFE_QTY = 1
SAFE_YES_BUY = 0.005     # buy YES at 0.005
SAFE_NO_BUY = 0.995      # buy NO at YES price 0.995 -> NO costs 0.005


def data_of(resp):
    """Unwrap an optional {"data": ...} envelope."""
    if isinstance(resp, dict) and "data" in resp and not isinstance(resp.get("pagination"), dict):
        return resp["data"]
    return resp


def first_order_id(resp):
    ids = [oid for oid, _ in _order_ids_in(resp)]
    if not ids and isinstance(data_of(resp), dict) and data_of(resp).get("id") is not None:
        ids = [str(data_of(resp)["id"])]  # GET /orders/{id} returns Order{id, ...}
    assert ids, f"no orderId in response: {resp}"
    return ids[0]
