"""Capital schedule, deleveraging and the liquidity check (TICKET-035)."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from capital import (CapitalManager, Holding, cap_share, deleverage_plan, may_cross,
                     schedule_phase, sell_price, sellable_within)
from config import CONFIG
from deleverage_bot import DeleverageBot
from executor import ExecutionReport, OrderRequest
from inventory import InventoryManager


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc).timestamp()


RAMP_START = utc(2026, 11, 1, 4, 0)          # 00:00 ET, still EDT (UTC-4)
SWITCH = utc(2026, 11, 3, 23, 0)             # 18:00 ET (EST, UTC-5)
CLOSE = utc(2026, 11, 4, 17, 0)              # 12:00 ET
OCT = utc(2026, 10, 15, 12, 0)


# ---------------------------------------------------------------------- schedule

@pytest.mark.parametrize("t, phase, share", [
    (OCT, "before", 0.80),
    (RAMP_START - 1, "before", 0.80),
    (RAMP_START, "ramp", 0.80),
    ((RAMP_START + SWITCH) / 2, "ramp", 0.70),
    (SWITCH - 1, "ramp", 0.60),
    (SWITCH, "night", 0.95),
    (CLOSE - 1, "night", 0.95),
    (CLOSE, "closed", 0.0),
])
def test_schedule_at_key_timestamps(t, phase, share):
    assert schedule_phase(t) == phase
    assert cap_share(t) == pytest.approx(share, abs=1e-6)


def test_cap_in_capital_manager_and_min_free_cash():
    inv = InventoryManager(None, state_path=None)
    inv._pos["1"] = {"yes": 100000.0, "no": 0.0}
    inv._cost["1"] = {"yes": 70000.0, "no": 0.0}
    cap = CapitalManager(inv, None, clock=lambda: OCT)
    cap.set_cash(30000.0)
    assert cap.phase_limit() == pytest.approx(80000)
    assert cap.excess() == 0
    assert cap.excess(SWITCH - 1) == pytest.approx(10000, abs=1)
    c = cap.check(OrderRequest.place("b", "2", "yes", "buy", 100000, 0.5))
    assert c["binding"] == "phase" and c["max_quantity"] == 20000    # 10,000 left / 0.5
    cap.set_cash(12000.0)                                             # 5,000 must stay free
    c = cap.check(OrderRequest.place("b", "2", "yes", "buy", 100000, 0.5))
    assert c["binding"] == "cash_floor" and c["max_quantity"] == 14000
    assert "80% until 11-01 00:00 ET" in cap.schedule_text()


def test_crossing_window_is_the_last_6_hours():
    assert not may_cross(SWITCH - 6 * 3600 - 1)
    assert may_cross(SWITCH - 6 * 3600) and may_cross(SWITCH - 1)
    assert not may_cross(SWITCH)


# ---------------------------------------------------------------------- deleveraging

def h(ex, edge, conv=False, unreal=0.0, shares=1000, cps=0.5, side="yes", r=0.5, fv=0.5,
      bid=0.45, ask=0.55):
    return Holding(ex, side, shares, cps, r, fv, bid, ask, edge, conv, unreal)


def test_deleveraging_order_converged_winners_then_lowest_edge():
    book = [h("high", 0.30), h("low", 0.02), h("mid", 0.08), h("conv", 0.0, True, 50.0),
            h("conv_loser", 0.0, True, -5.0), h("top", 0.50)]
    orders, info = deleverage_plan(book, 1100.0, OCT)
    assert [o.exchange_id for o in orders] == ["conv", "conv_loser", "low"]
    assert [o.reason for o in orders] == ["converged", "low_edge", "low_edge"]
    assert [o.quantity for o in orders] == [1000, 1000, 200]          # 500 + 500 + 100
    assert info["freed"] == pytest.approx(1100) and info["left"] == 0


def test_median_edge_protection_blocks_and_logs(caplog):
    book = [h("a", 0.01), h("b", 0.02), h("c", 0.10), h("d", 0.20)]   # median 0.06
    with caplog.at_level(logging.WARNING, "supermarket.capital"):
        orders, info = deleverage_plan(book, 5000.0, OCT)
    assert [o.exchange_id for o in orders] == ["a", "b"]
    assert info["left"] == pytest.approx(4000) and set(info["blocked"]) == {"c", "d"}
    assert "above the median" in caplog.text


def test_no_cross_before_the_last_6_hours():
    yes = h("y", 0.0, r=0.42, bid=0.45, ask=0.55)                     # r below the bid
    assert sell_price(yes, crossing=False) == pytest.approx(0.455)   # never hits the bid
    yes = h("y", 0.0, r=0.503, bid=0.45, ask=0.55)
    assert sell_price(yes, crossing=False) == pytest.approx(0.505)   # at r, on the tick
    no = h("n", 0.0, side="no", r=0.60, bid=0.45, ask=0.55)          # r above the ask
    assert sell_price(no, crossing=False) == pytest.approx(0.545)    # never lifts the ask
    orders, _ = deleverage_plan([h("y", 0.0, True, 10.0, r=0.40, bid=0.45)], 100, SWITCH - 7 * 3600)
    assert not orders[0].crossing and orders[0].price > 0.45


def test_slippage_cap_in_the_last_6_hours():
    t = SWITCH - 3 * 3600
    yes = h("y", 0.0, True, 10.0, fv=0.50, r=0.48, bid=0.30, ask=0.55)
    no = h("n", 0.0, True, 10.0, side="no", fv=0.50, r=0.52, bid=0.45, ask=0.70)
    orders, _ = deleverage_plan([yes, no], 1000, t)
    by = {o.exchange_id: o for o in orders}
    assert by["y"].crossing and by["y"].price == pytest.approx(0.48)  # fv - 0.02, no lower
    assert by["n"].crossing and by["n"].price == pytest.approx(0.52)  # fv + 0.02, no higher


def test_nothing_to_do_under_the_cap():
    assert deleverage_plan([h("a", 0.01)], 0.0, OCT) == ([], {
        "excess": 0.0, "freed": 0.0, "left": 0.0, "median": None, "blocked": []})


# ---------------------------------------------------------------------- liquidity

BOOK = {"bids": [{"price": 0.48, "quantity": 100}, {"price": 0.47, "quantity": 50},
                 {"price": 0.40, "quantity": 1000}],
        "asks": [{"price": 0.52, "quantity": 30}, {"price": 0.60, "quantity": 1000}]}


def test_sellable_within_band_walks_the_depth():
    shares, proceeds = sellable_within(BOOK, "yes", 500, 0.50, 0.02)
    assert shares == 100 and proceeds == pytest.approx(100 * 0.48)   # 0.47 is 0.03 away
    assert sellable_within(BOOK, "yes", 500, 0.50, 0.03)[0] == 150
    shares, proceeds = sellable_within(BOOK, "no", 500, 0.50, 0.02)
    assert shares == 30 and proceeds == pytest.approx(30 * 0.48)


class FakeEx:
    def __init__(self):
        self.inboxes, self.sent = {}, []
        self.sm = SimpleNamespace()

    def register(self, bot_id):
        return self.inboxes.setdefault(bot_id, asyncio.Queue())

    def submit_nowait(self, r):
        self.sent.append(r)


def delev_rig(now, cost=70000.0, cash=40000.0):
    inv = InventoryManager(None, state_path=None)
    inv._pos["1"] = {"yes": 100000.0, "no": 0.0}
    inv._cost["1"] = {"yes": cost, "no": 0.0}
    inv.attach_market(lambda e: (0.69, 0.71), lambda e: 0.70)
    cap = CapitalManager(inv, None, clock=lambda: now)
    cap.set_cash(cash)
    client = SimpleNamespace(get_orderbook=lambda ex, depth=None: {"data": BOOK})
    ex = FakeEx()
    return DeleverageBot(ex, inv, cap, client=client, clock=lambda: now), ex, inv, cap


async def test_deleverage_bot_sells_down_and_cancels_when_back_under(caplog):
    t = SWITCH - 12 * 3600                                         # ramp, cap ~64%
    bot, ex, inv, cap = delev_rig(t)
    assert cap.excess(t) > 0
    sent = await bot.step(t)
    sells = [r for r in sent if r.op == "place"]
    assert len(sells) == 1 and sells[0].params["action"] == "sell"
    assert sells[0].params["price"] >= 0.695                       # resting above the bid
    freed = sells[0].params["quantity"] * 0.70
    assert freed == pytest.approx(cap.excess(t), abs=1)
    # the exchange acknowledges it; nothing new next loop
    inv.on_report(ExecutionReport("delev", "accepted", order_id="d1", request=sells[0],
                                  data={"open": True}))
    assert await bot.step(t) == []
    # capital back under the cap (position sold elsewhere): the sell is cancelled
    inv._pos["1"]["yes"] = 50000.0
    inv._cost["1"]["yes"] = 35000.0
    sent = await bot.step(t)
    assert [r.op for r in sent] == ["cancel"] and sent[0].params["order_id"] == "d1"


async def test_daily_liquidity_check_warns_when_short(caplog):
    t = OCT
    bot, ex, inv, cap = delev_rig(t)
    with caplog.at_level(logging.INFO, "supermarket.deleverage"):
        rep = await bot.liquidity_step(t)
    # within 0.02 of fv 0.70 only... none of BOOK's bids (0.48 max): nothing sellable
    assert rep["capital"] == 0 and rep["needed"] == pytest.approx(10000) and rep["short"]
    assert "liquidity check" in caplog.text and "the schedule needs" in caplog.text
    assert await bot.liquidity_step(t + 3600) is None              # once a day
    assert await bot.liquidity_step(t + 24 * 3600) is not None
