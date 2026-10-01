"""First live session, 2026-10-01 (TICKET-057/058/059): halt on pause / stage 0, uncertain
placements kept as pending, stage cap that never forces selling."""
import time
from types import SimpleNamespace

import pytest

import ramp as ramp_mod
from capital import CapitalManager
from config import CONFIG
from deleverage_bot import DeleverageBot
from executor import ExecutionReport, OrderRequest, _mark_uncertain
from inventory import PENDING, InventoryManager
from supermarket_client import SuperMarket, SuperMarketError, _is_placement

OCT = 1792065600.0   # 2026-10-15 12:00 UTC: phase "before", schedule cap 80%


# ---------------------------------------------------------------------- TICKET-057

def test_pause_file_halts_every_bot(tmp_path):
    stage, pause = tmp_path / "STAGE", tmp_path / "PAUSED"
    ramp_mod.write_stage(2, stage)
    r = ramp_mod.Ramp(path=stage, pause_path=pause)
    assert r.allows("delev") and not r.halted()
    pause.write_text("x")
    assert not r.allows("delev") and not r.allows("mm") and r.halted()
    pause.unlink()
    ramp_mod.write_stage(0, stage)
    assert r.halted()


def test_client_guard_blocks_placements_not_cancels():
    sm = SuperMarket(api_key="k", base_url="http://127.0.0.1:9/api/v1", max_retries=0)
    sm.place_guard = lambda: False
    with pytest.raises(SuperMarketError) as e:
        sm.buy("1", "yes", 1, price=0.5)
    assert e.value.code == "HALTED" and not e.value.retryable
    with pytest.raises(SuperMarketError) as e:
        sm.place_batch([{"exchange_id": "1", "side": "no", "action": "buy",
                         "quantity": 1, "price": 0.5}])
    assert e.value.code == "HALTED"
    assert _is_placement("POST", "/orders") and _is_placement("POST", "/orders/multi-leg")
    assert not _is_placement("POST", "/orders/cancel-all")
    assert not _is_placement("DELETE", "/orders/7")


# ---------------------------------------------------------------------- TICKET-059

def test_in_flight_and_network_errors_are_uncertain():
    assert _mark_uncertain(SuperMarketError(409, "REQUEST_IN_FLIGHT", "x")).uncertain
    assert _mark_uncertain(SuperMarketError(502, "ORDER_STATUS_UNKNOWN", "x")).uncertain
    assert _mark_uncertain(SuperMarketError(0, "CLIENT_ERROR", "x"),
                           ConnectionError("reset")).uncertain
    assert not _mark_uncertain(SuperMarketError(403, "FORBIDDEN", "x")).uncertain
    assert not _mark_uncertain(SuperMarketError(0, "HALTED", "x")).uncertain


class FakeSM:
    def __init__(self):
        self.positions = {"positions": []}
        self.open = []

    def get_positions(self, slug=None):
        return self.positions

    def get_open_orders(self, **kw):
        return self.open


def _rejected(req, code):
    err = _mark_uncertain(SuperMarketError(409, code, "x"))
    return ExecutionReport(req.bot_id, "rejected", req.request_id, error=err, request=req)


async def test_uncertain_rejection_keeps_pending_until_rest_shows_the_order():
    sm = FakeSM()
    inv = InventoryManager(sm, state_path=None)
    req = OrderRequest.place("mm", "5", "yes", "buy", 250, 0.4)
    inv.add_pending(req)
    inv.on_report(_rejected(req, "REQUEST_IN_FLIGHT"))
    assert [o.order_id for o in inv.orders("5")] == [PENDING + req.request_id]
    assert inv.resting_collateral() == pytest.approx(100.0)
    # REST doesn't show it yet: still pending (not dropped as "not open on REST")
    await inv.sync()
    assert [o.order_id for o in inv.orders("5")] == [PENDING + req.request_id]
    # REST shows it: the real order replaces the pending one, owned by the same bot
    sm.open = [{"id": 77, "exchangeId": "5", "side": "yes", "action": "buy",
                "quantity": 250, "priceLimit": 0.4, "open": True}]
    d = await inv.sync()
    assert [(o.order_id, o.bot_id) for o in inv.orders("5")] == [("77", "mm")]
    assert d[0]["matched_pending"] == PENDING + req.request_id
    assert inv.resting_collateral() == pytest.approx(100.0)


async def test_plain_rejection_drops_pending_and_uncertain_one_expires():
    inv = InventoryManager(FakeSM(), state_path=None)
    a = OrderRequest.place("mm", "5", "yes", "buy", 10, 0.4)
    b = OrderRequest.place("mm", "6", "yes", "buy", 10, 0.4)
    inv.add_pending(a)
    inv.add_pending(b)
    inv.on_report(_rejected(a, "VALIDATION_ERROR"))
    assert inv.orders("5") == []
    inv.on_report(_rejected(b, "REQUEST_IN_FLIGHT"))
    inv._orders[PENDING + b.request_id].uncertain_until = time.time() - 1
    await inv.sync()
    assert inv.orders("6") == []


async def test_in_flight_pending_survives_sync_until_max_age():
    inv = InventoryManager(FakeSM(), state_path=None)
    req = OrderRequest.place("mm", "5", "no", "buy", 10, 0.6)
    inv.add_pending(req)
    inv._orders[PENDING + req.request_id].created_at -= 100      # slow reply, no answer yet
    await inv.sync()
    assert len(inv.orders("5")) == 1
    inv._orders[PENDING + req.request_id].created_at -= 1000
    await inv.sync()
    assert inv.orders("5") == []


# ---------------------------------------------------------------------- TICKET-058

class FakeEx:
    def __init__(self):
        self.sent = []

    def register(self, bot_id):
        import asyncio
        return asyncio.Queue()

    def submit_nowait(self, r):
        self.sent.append(r)


def rig(position_cost, resting):
    """One position at `position_cost`; `resting` = [(order_id, quantity, price)] mm buys."""
    inv = InventoryManager(None, state_path=None)
    inv._pos["1"] = {"yes": position_cost / 0.5, "no": 0.0}
    inv._cost["1"] = {"yes": position_cost, "no": 0.0}
    inv.attach_market(lambda e: (0.49, 0.51), lambda e: 0.50)
    for oid, q, p in resting:
        req = OrderRequest.place("mm", "2", "yes", "buy", q, p)
        inv.on_report(ExecutionReport("mm", "accepted", req.request_id, oid,
                                      {"orderId": oid, "open": True}, request=req))
    cap = CapitalManager(inv, None, clock=lambda: OCT)
    cap.set_cash(100000.0)
    bot = DeleverageBot(FakeEx(), inv, cap, client=SimpleNamespace(), clock=lambda: OCT)
    bot.liquidity_step = _noop
    return bot, inv, cap


async def _noop(now=None):
    return None


def test_stage_cap_limits_buys_but_creates_no_excess():
    bot, inv, cap = rig(20000.0, [])
    cap.share_cap = 0.10                                   # stage 1
    assert cap.phase_limit(OCT) == pytest.approx(10000)    # no new buys
    assert cap.headroom(OCT) == 0
    assert cap.excess(OCT) == 0                            # but nothing to sell


async def test_deleverage_cancels_resting_buys_before_selling():
    # 70,000 in a position + 2 x 10,000 of resting buys = 90,000 > 80,000
    bot, inv, cap = rig(70000.0, [("q1", 20000, 0.5), ("q2", 25000, 0.4)])
    assert cap.excess(OCT) == pytest.approx(10000)
    sent = await bot.step(OCT)
    assert [r.op for r in sent] == ["cancel"]              # one cancel frees enough
    assert sent[0].params["order_id"] in ("q1", "q2")
    assert not [r for r in sent if r.op == "place"]


async def test_deleverage_sells_only_what_cancels_cannot_free():
    bot, inv, cap = rig(85000.0, [("q1", 10000, 0.5)])      # 90,000: 5,000 resting
    sent = await bot.step(OCT)
    cancels = [r for r in sent if r.op == "cancel"]
    sells = [r for r in sent if r.op == "place"]
    assert [r.params["order_id"] for r in cancels] == ["q1"]
    assert len(sells) == 1
    assert sells[0].params["quantity"] * 0.5 == pytest.approx(5000, abs=5)


async def test_bots_wait_for_the_first_sync_of_the_run():
    import asyncio
    from strategy_bot import StrategyBot

    class Bot(StrategyBot):
        steps = 0

        async def step(self, now=None):
            Bot.steps += 1
            return []

    inv = InventoryManager(FakeSM(), state_path=None)
    b = Bot("b", FakeEx(), inv, None)
    b.wait_first_sync = True
    task = asyncio.create_task(b.run(interval=0.01))
    await asyncio.sleep(0.05)
    assert Bot.steps == 0 and b.last_beat is not None     # alive, but no decisions
    await inv.sync()
    await asyncio.sleep(0.05)
    task.cancel()
    assert Bot.steps > 0


# ---------------------------------------------------------------------- TICKET-061

def _ws_fill(oid="871467", ex="1058", qty=200, price=0.25):   # live: NO fills are positive
    return {"exchangeId": ex, "orderId": oid, "price": price, "quantity": qty,
            "executedAt": "2026-10-01T18:04:00.6811192+00:00"}


def test_fill_before_reply_is_booked_once():
    inv = InventoryManager(FakeSM(), state_path=None)
    req = OrderRequest.place("mm", "1058", "no", "buy", 200, 0.25)
    inv.add_pending(req)
    fill = _ws_fill()
    inv.on_report(ExecutionReport(None, "unowned_fill", order_id="871467", data=fill))
    assert inv.inventory("1058") == -200          # booked before the reply
    assert inv.orders("1058") == []               # the filled pending no longer ties up capital
    inv.on_report(ExecutionReport("mm", "accepted", req.request_id, order_id="871467",
                                  data={"orderId": 871467, "open": False}, request=req))
    inv.on_report(ExecutionReport("mm", "fill", order_id="871467", data=fill))  # buffered copy
    assert inv.inventory("1058") == -200
    rec = inv._orders["871467"]
    assert rec.filled == 200 and not rec.is_open
    assert not any(o.startswith(PENDING) for o in inv._orders)


def test_early_fill_without_a_single_pending_match_waits():
    inv = InventoryManager(FakeSM(), state_path=None)
    inv.on_report(ExecutionReport(None, "unowned_fill", order_id="9", data=_ws_fill("9")))
    assert inv.inventory("1058") == 0             # not ours as far as we know: REST decides
    buy = OrderRequest.place("mm", "1058", "no", "buy", 200, 0.25)
    sell = OrderRequest.place("delev", "1058", "no", "sell", 200, 0.25)
    inv.add_pending(buy)
    inv.add_pending(sell)
    inv.on_report(ExecutionReport(None, "unowned_fill", order_id="9", data=_ws_fill("9")))
    assert inv.inventory("1058") == 0             # buy or sell? ambiguous
    inv2 = InventoryManager(FakeSM(), state_path=None)
    inv2.add_pending(OrderRequest.place("mm", "1058", "no", "buy", 200, 0.25))
    inv2.add_pending(OrderRequest.place("mm", "1058", "yes", "buy", 200, 0.2))
    inv2.on_report(ExecutionReport(None, "unowned_fill", order_id="9", data=_ws_fill("9")))
    assert inv2.inventory("1058") == 0            # YES or NO? the fill doesn't say


async def test_executor_holds_fills_for_slow_replies_and_tells_listeners():
    import asyncio
    import executor as ex_mod
    from executor import Executor
    from supermarket_realtime import Event

    assert ex_mod.UNMATCHED_TTL >= 120             # live replies came ~100 s after fills

    class SM:
        def place_order(self, *a, **kw):
            return {"orderId": "871467", "open": True}   # reply predates the fill

    ex = Executor(SM(), realtime=False)
    inbox = ex.register("mm")
    seen = []
    ex.add_listener(seen.append)
    task = asyncio.create_task(ex.run())
    ex.feed_events.put_nowait(Event("account", "user:x", "account_batch", {
        "fills": [_ws_fill()],
        "orderUpdates": [{"orderId": "871467", "open": False, "exchangeId": "1058"}]}))
    await asyncio.sleep(0.05)
    assert [r.kind for r in seen] == ["unowned_fill"] and inbox.empty()
    ex.submit_nowait(OrderRequest.place("mm", "1058", "no", "buy", 200, 0.25, urgent=True))
    await asyncio.sleep(0.2)
    kinds = []
    while not inbox.empty():
        kinds.append(inbox.get_nowait().kind)
    assert kinds == ["accepted", "fill", "order_update"]
    assert "871467" not in ex.open_orders          # the buffered update wins over the reply
    await ex.stop()
    await asyncio.wait_for(task, 5)
