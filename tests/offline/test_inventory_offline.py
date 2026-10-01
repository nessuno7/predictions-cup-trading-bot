"""InventoryManager: sign convention, limits, report flow and REST sync (faked)."""
import asyncio
import time

import pytest

from executor import ExecutionReport, Executor, OrderRequest
from inventory import InventoryManager, order_sign
from supermarket_realtime import Event


def accepted(req, oid, data=None):
    return ExecutionReport(req.bot_id, "accepted", req.request_id, oid,
                           data or {"orderId": oid, "open": True}, request=req)


def fill(oid, q, fid, **kw):
    return ExecutionReport("x", "fill", order_id=oid,
                           data={"orderId": oid, "quantity": q, "price": 0.5, "id": fid, **kw})


class FakeSM:
    def __init__(self):
        self.positions = {"data": []}
        self.open = []
        self.delay = 0

    def get_positions(self, slug=None):
        time.sleep(self.delay)
        return self.positions

    def get_open_orders(self, **kw):
        time.sleep(self.delay)
        return self.open


@pytest.fixture
def classed():
    """Class PA_dem (limit 500): +120 held on 36, a resting +80 buy on 41."""
    inv = InventoryManager(FakeSM(), default_limit=1000)
    inv.assign_class("PA_dem", {"36": +1, "41": +1, "42": -1})
    inv.set_limit("PA_dem", 500)
    inv._pos = {"36": {"yes": 120.0, "no": 0.0}}
    inv.on_report(accepted(OrderRequest.place("b", "41", "yes", "buy", 80, 0.4), "rest1"))
    return inv


@pytest.mark.parametrize("side, action, sign", [
    ("yes", "buy", 1), ("yes", "sell", -1), ("no", "buy", -1), ("no", "sell", 1)])
def test_order_sign(side, action, sign):
    assert order_sign(side, action) == sign


def test_fills_follow_sign_convention():
    inv = InventoryManager(FakeSM())
    for i, (side, action, q) in enumerate([("yes", "buy", 10), ("no", "buy", 4),
                                           ("yes", "sell", 3)]):
        r = OrderRequest.place("b", "36", side, action, q, 0.5)
        inv.on_report(accepted(r, f"o{i}"))
        inv.on_report(fill(f"o{i}", q, f"f{i}"))
    assert inv.inventory("36") == 3  # 10 - 4 - 3


def test_class_cap_counts_resting_same_direction(classed):
    c = classed.max_exposure(OrderRequest.place("b", "36", "yes", "buy", 400, 0.4))
    assert (c["class_inventory"], c["resting"], c["max_quantity"]) == (120, 80, 300)
    assert not c["allowed"] and c["binding"] == "class"


def test_reducing_order_ignores_opposite_resting(classed):
    c = classed.max_exposure(OrderRequest.place("b", "36", "yes", "sell", 600, 0.4))
    assert c["direction"] == -1 and c["resting"] == 0
    assert c["max_quantity"] == 620 and c["allowed"]


def test_negative_member_flips_direction(classed):
    c = classed.max_exposure(OrderRequest.place("b", "42", "yes", "buy", 10, 0.4))
    assert c["direction"] == -1 and c["max_quantity"] == 620
    c = classed.max_exposure(OrderRequest.place("b", "42", "no", "buy", 10, 0.4))
    assert c["direction"] == +1 and c["max_quantity"] == 300


def test_include_resting_false_is_plain_formula(classed):
    c = classed.max_exposure(OrderRequest.place("b", "36", "yes", "buy", 400, 0.4),
                             include_resting=False)
    assert c["max_quantity"] == 380


def test_multi_leg_hedge_nets_out(classed):
    hedge = OrderRequest.multi_leg("b", [
        dict(exchange_id="36", side="yes", action="buy", quantity=1000),
        dict(exchange_id="41", side="no", action="buy", quantity=1000)])
    m = classed.max_exposure(hedge)
    assert m["allowed"] and m["max_scale"] == float("inf")
    both = OrderRequest.multi_leg("b", [
        dict(exchange_id="36", side="yes", action="buy", quantity=100),
        dict(exchange_id="41", side="yes", action="buy", quantity=100)])
    m = classed.max_exposure(both)
    assert m["max_scale"] == 1.5 and m["allowed"]


def test_per_contract_cap_binds(classed):
    classed.set_limit("36", 200)
    c = classed.max_exposure(OrderRequest.place("b", "36", "yes", "buy", 400, 0.4))
    assert c["binding"] == "contract" and c["max_quantity"] == 80


def test_unclassed_contract_uses_default_limit():
    inv = InventoryManager(FakeSM(), default_limit=50)
    c = inv.max_exposure(OrderRequest.place("b", "99", "yes", "buy", 60, 0.4))
    assert c["class"] == "99" and c["max_quantity"] == 50 and not c["allowed"]
    assert InventoryManager(FakeSM()).max_exposure(
        OrderRequest.place("b", "99", "yes", "buy", 10 ** 9))["allowed"]  # no limit set


def test_max_exposure_by_order_id_excludes_itself(classed):
    c = classed.max_exposure("rest1")
    assert c["resting"] == 0 and c["max_quantity"] == 380 and c["allowed"]
    with pytest.raises(KeyError):
        classed.max_exposure("nope")


def test_report_flow_and_duplicate_fill():
    inv = InventoryManager(FakeSM())
    inv.on_report(accepted(OrderRequest.place("b", "36", "yes", "buy", 10, 0.5), "o1"))
    inv.on_report(fill("o1", 6, "f1"))
    inv.on_report(fill("o1", 6, "f1"))  # duplicate
    assert inv.inventory("36") == 6 and inv.orders()[0].remaining == 4
    inv.on_report(fill("o1", 4, "f2"))
    inv.on_report(ExecutionReport("b", "order_update", order_id="o1",
                                  data={"orderId": "o1", "status": "filled"}))
    assert inv.inventory("36") == 10 and inv.orders() == []
    assert inv._orders["o1"].status == "filled"


def test_cancel_closes_order():
    inv = InventoryManager(FakeSM())
    inv.on_report(accepted(OrderRequest.place("b", "36", "yes", "buy", 10, 0.5), "o1"))
    cancel = OrderRequest.cancel("b", "o1")
    inv.on_report(ExecutionReport("b", "accepted", cancel.request_id, "o1", {}, request=cancel))
    assert inv.orders() == []


def test_negative_no_fill_quantity_uses_magnitude():
    inv = InventoryManager(FakeSM())
    inv.on_report(accepted(OrderRequest.place("b", "36", "no", "buy", 4, 0.5), "n1"))
    inv.on_report(fill("n1", -4, "fn"))
    assert inv.inventory("36") == -4  # buy NO 4 -> inventory -4, not +4


async def test_sync_reads_signed_no_position():
    sm = FakeSM()
    sm.positions = {"positions": [{"exchangeId": "41", "quantity": -3}], "summary": {}}
    inv = InventoryManager(sm)
    await inv.sync()
    assert inv.inventory("41") == -3


def test_unknown_fill_requests_sync():
    inv = InventoryManager(FakeSM())
    inv._sync_wanted = asyncio.Event()
    inv.on_report(fill("ghost", 1, "f"))
    assert inv._sync_wanted.is_set() and inv.inventory("36") == 0


async def test_sync_overwrites_and_reports_discrepancies():
    sm = FakeSM()
    inv = InventoryManager(sm)
    inv.on_report(accepted(OrderRequest.place("b", "36", "yes", "buy", 10, 0.5), "o1"))
    inv.on_report(fill("o1", 5, "f1"))
    inv.on_report(accepted(OrderRequest.place("b", "41", "no", "buy", 3, 0.5), "gone"))
    for rec in inv._orders.values():
        rec.created_at -= 5
    sm.positions = {"positions": [{"exchangeId": "36", "quantity": 7}], "summary": {}}
    sm.open = [{"orderId": "o1", "exchangeId": "36", "side": "yes", "action": "buy",
                "quantity": 10, "filledQuantity": 7, "price": 0.5}]
    d = await inv.sync()
    assert sorted(x["type"] for x in d) == ["order_filled", "order_not_open_on_rest", "position"]
    assert inv.inventory("36") == 7
    assert inv._orders["gone"].status == "closed" and inv._orders["o1"].verified
    assert await inv.sync() == []  # stable on a second pass


async def test_sync_adopts_orders_only_rest_knows():
    sm = FakeSM()
    sm.open = [{"id": "x9", "exchangeId": "5", "side": "no", "action": "buy",
                "quantity": 4, "remainingQuantity": 1}]
    inv = InventoryManager(sm)
    d = await inv.sync()
    assert d == [{"type": "order_missing_locally", "order_id": "x9"}]
    assert inv._orders["x9"].filled == 3 and inv._orders["x9"].is_open


async def test_fill_mid_sync_requests_another_sync():
    sm = FakeSM()
    inv = InventoryManager(sm)
    inv.on_report(accepted(OrderRequest.place("b", "36", "yes", "buy", 10, 0.5), "o1"))
    inv._sync_wanted = asyncio.Event()
    sm.delay = 0.2
    task = asyncio.create_task(inv.sync())
    await asyncio.sleep(0.05)
    inv.on_report(fill("o1", 1, "f9"))
    await task
    assert inv._sync_wanted.is_set()


async def test_order_accepted_mid_sync_is_not_closed():
    sm = FakeSM()
    inv = InventoryManager(sm)
    sm.delay = 0.2
    task = asyncio.create_task(inv.sync())
    await asyncio.sleep(0.05)
    inv.on_report(accepted(OrderRequest.place("b", "50", "yes", "buy", 1, 0.5), "new"))
    await task
    assert inv._orders["new"].is_open


async def test_attached_to_executor():
    class SM:
        def place_order(self, *a, **k):
            return {"orderId": "9", "open": True}

    ex = Executor(SM(), realtime=False)
    inbox = ex.register("b")
    inv = InventoryManager(FakeSM())
    inv.attach(ex)
    run = asyncio.create_task(ex.run())
    try:
        await ex.submit(OrderRequest.place("b", "36", "yes", "buy", 5, 0.5, urgent=True))
        assert (await asyncio.wait_for(inbox.get(), 2)).kind == "accepted"
        assert "9" in inv._orders
        await ex.feed_events.put(Event("account", "user:x", "account_batch",
                                       {"fills": [{"orderId": "9", "quantity": 5, "id": "f"}]}))
        await asyncio.wait_for(inbox.get(), 2)
        assert inv.inventory("36") == 5
    finally:
        await ex.stop()
        await asyncio.wait_for(run, 5)  # run() returns after stop()


def test_reservation_price_needs_a_factor_model(classed):
    # implemented in TICKET-007; without attach_factor there is no fair value to price from
    assert classed.reservation_price("36") is None
    assert classed.max_exposure(OrderRequest.place("b", "36", "yes", "buy", 1, 0.4))["national"] is None


def test_dataframes(classed):
    df = classed.to_dataframe()
    assert set(df.exchange_id) == {"36", "41", "42"}
    row = df.set_index("exchange_id").loc["41"]
    assert row["resting_buy_net"] == 80 and row["class"] == "PA_dem" and row["limit"] == 500
    assert list(classed.orders_dataframe().order_id) == ["rest1"]


def test_csv_written(tmp_path, classed):
    classed.csv_path = tmp_path / "inv.csv"
    classed._maybe_write_csv(force=True)
    assert "PA_dem" in classed.csv_path.read_text()


# ---------------------------------------------------------------------- disk state

def test_state_survives_restart(tmp_path):
    path = tmp_path / "inv.pkl"
    inv = InventoryManager(FakeSM(), state_path=path)
    inv.assign_class("PA_dem", {"36": +1, "42": -1})
    inv.set_limit("PA_dem", 500)
    r = OrderRequest.place("b", "36", "yes", "buy", 10, 0.5)
    inv.on_report(accepted(r, "o1"))
    inv.on_report(fill("o1", 4, "f1"))

    again = InventoryManager(FakeSM(), state_path=path)
    assert again.inventory("36") == 4
    assert again.class_of("42") == "PA_dem" and again.class_inventory("PA_dem") == 4
    assert again.limits == {"PA_dem": 500}
    assert again.orders()[0].order_id == "o1" and again.orders()[0].remaining == 6
    again.on_report(fill("o1", 4, "f1"))  # same fill replayed after restart
    assert again.inventory("36") == 4


async def test_sync_writes_state(tmp_path):
    path = tmp_path / "inv.pkl"
    sm = FakeSM()
    sm.positions = {"positions": [{"exchangeId": "36", "quantity": -7}]}
    await InventoryManager(sm, state_path=path).sync()
    assert InventoryManager(FakeSM(), state_path=path).inventory("36") == -7


def test_default_state_path_is_used(tmp_path):
    import inventory
    InventoryManager(FakeSM()).save()
    assert inventory.STATE_PATH.parent == tmp_path and inventory.STATE_PATH.exists()


def test_memory_only_writes_nothing(tmp_path):
    import inventory
    inv = InventoryManager(FakeSM(), state_path=None)
    inv.on_report(accepted(OrderRequest.place("b", "36", "yes", "buy", 1, 0.5), "o1"))
    assert not inventory.STATE_PATH.exists()


def test_unreadable_state_starts_empty(tmp_path):
    path = tmp_path / "inv.pkl"
    path.write_bytes(b"not a pickle")
    inv = InventoryManager(FakeSM(), state_path=path)
    assert inv.inventory("36") == 0 and inv.orders() == []
