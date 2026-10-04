"""Capital rotation (TICKET-069): hold rate, eligibility, the plan, RotationBot and the
demands the fair-value and arb bots register."""
import asyncio
import math
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from capital import (CapitalManager, Holding, captured, hold_rate, rotation_eligible,
                     rotation_plan)
from executor import ExecutionReport
from inventory import InventoryManager
from rotation_bot import RotationBot

NOW = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()


def h(ex, cost, r, bid=None, ask=None, side="yes", shares=1000):
    return Holding(ex, side, shares, cost, r, r, bid, ask, None, False, None)


def demand(key, gain, capital):
    return SimpleNamespace(key=key, gain=gain, capital=capital)


# ---------------------------------------------------------------------- pure rule

def test_hold_rate_and_captured_share():
    conv = h("a", 0.40, 0.60, bid=0.596)               # bought 40c, fv 60c, bid 59.6c
    assert hold_rate(conv) == pytest.approx(0.004 / 0.596)
    assert captured(conv) == pytest.approx(0.196 / 0.20)
    no = h("n", 0.68, 0.30, ask=0.305, side="no")      # NO worth 0.70, exit 0.695
    assert hold_rate(no) == pytest.approx(0.005 / 0.695)
    assert captured(no) == pytest.approx(0.015 / 0.02)


def test_eligible_only_when_cheap_to_let_go():
    assert rotation_eligible(h("conv", 0.40, 0.60, bid=0.596))       # gives up 0.67%
    assert rotation_eligible(h("small", 0.50, 0.497, bid=0.496))     # 0.8% under cost
    assert not rotation_eligible(h("loser", 0.60, 0.50, bid=0.48))   # 20% under cost
    assert not rotation_eligible(h("open", 0.40, 0.60, bid=0.58))    # gives up 3.4%
    assert not rotation_eligible(h("early", 0.495, 0.50, bid=0.497)) # 40% captured
    assert not rotation_eligible(h("nobid", 0.40, 0.60))


def test_almost_sure_winners_are_never_sold():
    assert not rotation_eligible(h("sure", 0.90, 0.95, bid=0.948))   # fv 95% for us
    assert not rotation_eligible(h("sure_no", 0.88, 0.08, ask=0.081, side="no"))
    assert rotation_eligible(h("no", 0.68, 0.30, ask=0.305, side="no"))   # 70% for us


def test_plan_needs_a_1pct_better_trade():
    book = [h("conv", 0.40, 0.60, bid=0.596),           # hold 0.67%
            h("small", 0.50, 0.497, bid=0.496),         # hold 0.20%
            h("loser", 0.60, 0.50, bid=0.48)]           # not eligible
    orders, _ = rotation_plan(book, [demand("arb:r", 0.015, 1000.0)], 1000.0)
    assert [o.exchange_id for o in orders] == ["small"]   # 1.5% - 0.67% < 1%
    assert orders[0].quantity == 1000 and orders[0].price == pytest.approx(0.496)
    orders, info = rotation_plan(book, [demand("mm:9", 0.05, 700.0)], 700.0)
    by = {o.exchange_id: o for o in orders}
    assert set(by) == {"small", "conv"}                # lowest hold rate first
    assert by["small"].quantity == 1000
    assert by["conv"].quantity == math.ceil((700 - 496) / 0.596 - 1e-9)
    assert info["freed"] == pytest.approx(496 + by["conv"].quantity * 0.596)


def test_two_demands_on_the_same_position_add_up():
    book = [h("small", 0.50, 0.497, bid=0.496, shares=2000)]
    orders, info = rotation_plan(book, [demand("mm:9", 0.05, 200.0),
                                        demand("arb:r", 0.02, 300.0)], 500.0)
    assert len(orders) == 1 and orders[0].exchange_id == "small"
    assert orders[0].quantity == math.ceil(200 / 0.496) + math.ceil((300) / 0.496)
    assert orders[0].price == pytest.approx(0.496) and len(info["swaps"]) == 2


def test_need_caps_the_sale_and_no_sells_at_the_ask():
    book = [h("n", 0.68, 0.30, ask=0.305, side="no")]  # NO: sold at YES price 0.305
    orders, _ = rotation_plan(book, [demand("mm:9", 0.20, 10000.0)], 69.5)
    assert len(orders) == 1 and orders[0].side == "no"
    assert orders[0].price == pytest.approx(0.305) and orders[0].quantity == 100


def test_demands_expire_and_clear():
    cap = CapitalManager(InventoryManager(None, state_path=None), None, clock=lambda: NOW)
    cap.demand("mm:1:yes:buy", 0.1, 500.0, NOW)
    cap.demand("arb:r", 0.02, 300.0, NOW, ttl=75.0)
    assert {d.key for d in cap.open_demands(NOW + 31)} == {"arb:r"}
    cap.demand("arb:r", 0.02, 0.0, NOW + 31)
    assert cap.open_demands(NOW + 31) == []


def test_cash_is_held_back_for_demands_only_takes_use_it():
    from executor import OrderRequest
    inv = InventoryManager(None, state_path=None, default_limit=100000)
    cap = CapitalManager(inv, None, clock=lambda: NOW)
    cap.set_cash(5000.0 + 1000.0)                          # 1,000 spendable
    cap.demand("arb:r", 0.03, 800.0, NOW, ttl=75.0)
    assert cap.spendable() == pytest.approx(200.0)         # 800 held for the arb
    assert cap.spendable(demand=True) == pytest.approx(1000.0)
    quote = OrderRequest.place("mm", "1", "yes", "buy", 1000, 0.5)
    take = OrderRequest.place("mm", "1", "yes", "buy", 1000, 0.5, urgent=True)
    assert cap.check(quote, NOW)["max_quantity"] == 400    # 200 / 0.5
    assert cap.check(take, NOW)["max_quantity"] == 1000
    cap.clear_demand("arb:r")
    assert cap.spendable() == pytest.approx(1000.0)


async def test_arb_gone_on_the_live_book_clears_its_demand():
    from test_arb_offline import NOW as ANOW, rig
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495},
                                    live={"1": (0.50, 500), "2": (0.49, 500)})
    cap.demand("arb:house:PA-07", 0.02, 500.0, ANOW, ttl=75.0)
    await bot.step(ANOW)
    assert "arb:house:PA-07" not in cap.demands


# ---------------------------------------------------------------------- RotationBot

class FakeEx:
    def __init__(self):
        self.inboxes, self.sent = {}, []
        self.sm = SimpleNamespace()

    def register(self, bot_id):
        return self.inboxes.setdefault(bot_id, asyncio.Queue())

    def submit_nowait(self, r):
        self.sent.append(r)


def rot_rig(cash=5000.0):
    inv = InventoryManager(None, state_path=None)
    inv._pos["1"] = {"yes": 1000.0, "no": 0.0}
    inv._cost["1"] = {"yes": 400.0, "no": 0.0}             # bought at 0.40, now ~0.60
    inv._pos["2"] = {"yes": 1000.0, "no": 0.0}
    inv._cost["2"] = {"yes": 800.0, "no": 0.0}             # fv 0.95: never sold
    books = {"1": (0.596, 0.60), "2": (0.948, 0.95)}
    fvs = {"1": 0.60, "2": 0.95}
    inv.attach_market(lambda e: books.get(e, (None, None)), lambda e: fvs.get(e))
    cap = CapitalManager(inv, None, clock=lambda: NOW)
    cap.set_cash(cash)                                     # spendable 0
    ex = FakeEx()
    return RotationBot(ex, inv, cap, clock=lambda: NOW), ex, inv, cap


async def test_rotation_bot_sells_for_a_blocked_trade_then_cancels():
    bot, ex, inv, cap = rot_rig()
    assert await bot.step(NOW) == []                       # no demand: nothing sold
    cap.demand("mm:9:yes:buy", 0.10, 500.0, NOW)
    sent = await bot.step(NOW)
    assert len(sent) == 1 and sent[0].op == "place"
    p = sent[0].params
    assert (p["exchange_id"], p["side"], p["action"]) == ("1", "yes", "sell")
    assert p["price"] == pytest.approx(0.596) and p["quantity"] == 839   # 500 / 0.596
    inv.on_report(ExecutionReport("rot", "accepted", order_id="r1", request=sent[0],
                                  data={"open": True}))
    assert await bot.step(NOW) == []                       # same plan: kept
    cap.clear_demand("mm:9:yes:buy")
    sent = await bot.step(NOW)
    assert [r.op for r in sent] == ["cancel"] and sent[0].params["order_id"] == "r1"


async def test_rotation_bot_skips_reserved_arb_shares():
    bot, ex, inv, cap = rot_rig()
    bot.reserved = lambda e, side: 1000.0 if e == "1" else 0.0
    cap.demand("mm:9:yes:buy", 0.10, 500.0, NOW)
    assert await bot.step(NOW) == []                       # "2" is protected (fv 95%)


async def test_cash_already_back_is_used_first():
    bot, ex, inv, cap = rot_rig(cash=5000.0 + 600.0)
    cap.demand("mm:9:yes:buy", 0.10, 500.0, NOW)
    assert await bot.step(NOW) == []


# ---------------------------------------------------------------------- demands from the bots

async def test_fair_value_bot_registers_blocked_takes_only(tmp_path):
    from test_bots_offline import fv_bot
    fv = {"1": 0.50}
    sig = {"1": (0.30, 0.40)}                              # ask 0.40 < r - 0.02: take
    b, ex, inv, books, clock, fetched = fv_bot(tmp_path, fv, sig)
    b.cap.set_cash(5000.0 + 100.0)                         # 100 spendable
    await b.step(now=b.clock())
    keys = set(b.cap.demands)
    assert keys == {"mm:1:yes:buy"}
    d = b.cap.demands["mm:1:yes:buy"]
    assert d.gain == pytest.approx((0.50 - 0.40) / 0.40, abs=0.02) and d.capital > 0
    # the take is gone from the book: cleared when the market is processed again
    sig["1"] = (0.45, 0.55)
    books.mark_dirty(["1"])
    clock[0] += 5
    await b.step(now=b.clock())
    assert "mm:1:yes:buy" not in b.cap.demands


async def test_arb_registers_the_cash_shortfall():
    from test_arb_offline import NOW as ANOW, rig
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495}, cash=5000.0 + 50.0,
                                    live={"1": (0.52, 5000), "2": (0.495, 5000)})
    await bot.step(ANOW)
    d = cap.demands["arb:house:PA-07"]
    assert d.gain == pytest.approx(0.015 / 0.985)
    assert d.capital == pytest.approx(2000 * 0.985 - 50.0)
