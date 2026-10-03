"""Race arbitrage bot (TICKET-066): detection from cached books, request budget, stage gate,
sizing, multi-leg reply handling, ledger and reserved shares."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import arb_bot
from arb_bot import RelationshipArbBot, leg_results, top_bid
from capital import CapitalManager
from executor import ExecutionReport
from inventory import InventoryManager
from ramp import Ramp
from rate_limiter import BOOKS, RateLimiter
from relationship_classes import apply_classes, race_groups
from sig_books import SigBooks
from supermarket_realtime import Event

NOW = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
GROUPS = {"house:PA-07": ["1", "2"], "senate:NE": ["3", "4", "5"]}
FAST = {"fill_wait_seconds": 0.0}


class FakeExecutor:
    """multi_leg -> accepted with `leg_data` per leg; cancel -> accepted."""

    def __init__(self, leg_data=None):
        self.inboxes, self.sent, self.listeners = {}, [], []
        self.leg_data = leg_data
        self.sm = SimpleNamespace()

    def register(self, bot_id):
        return self.inboxes.setdefault(bot_id, asyncio.Queue())

    def add_listener(self, fn):
        self.listeners.append(fn)

    def submit_nowait(self, r):
        self.sent.append(r)
        asyncio.get_running_loop().call_soon(self._answer, r)

    def _answer(self, r):
        data = {}
        if r.op == "multi_leg":
            legs = r.params["legs"]
            rows = self.leg_data or [{"open": False, "quantityTraded": -l["quantity"]}
                                     for l in legs]
            data = {"results": [{"index": i, "data": dict(row, orderId=f"L{i}")}
                                for i, row in enumerate(rows)]}
        rep = ExecutionReport(r.bot_id, "accepted", request_id=r.request_id, data=data,
                              request=r)
        self.inboxes[r.bot_id].put_nowait(rep)
        for fn in self.listeners:
            fn(rep)


class FakeClient:
    def __init__(self, books):
        self.books = books           # ex -> (bid, qty)
        self.calls = []

    def get_orderbook(self, ex):
        self.calls.append(ex)
        bid, qty = self.books[ex]
        return {"data": {"bids": [{"price": bid, "quantity": qty},
                                  {"price": round(bid - 0.01, 3), "quantity": 999}],
                         "asks": []}}


def rig(bids, live=None, stage=2, leg_data=None, cash=100000.0, limiter=None, cfg=None):
    """bids: cached {ex: bid} (refreshed at NOW); live: {ex: (bid, qty)} for orderbooks."""
    inv = InventoryManager(None, state_path=None, default_limit=100000)
    apply_classes(inv, {"house:PA-07": {"1": 1, "2": -1}})
    cap = CapitalManager(inv, None, clock=lambda: NOW)
    cap.set_cash(cash)
    ex = FakeExecutor(leg_data)
    inv.attach(ex)
    books = SigBooks(None, None, ["1", "2", "3", "4", "5"], fetch=lambda ids: {},
                     clock=lambda: NOW)
    for e, b in bids.items():
        books.books[e] = (b, None if b is None else min(b + 0.01, 0.995))
        books.refreshed_at[e] = NOW
    client = FakeClient(live or {e: (b, 500) for e, b in bids.items() if b is not None})
    bot = RelationshipArbBot(ex, inv, cap, tournament_id="T1", limiter=limiter,
                             books=books, groups=GROUPS, client=client,
                             cfg=dict(FAST, **(cfg or {})), ledger_path=None,
                             clock=lambda: NOW)
    bot.ramp = Ramp(fixed=stage)
    return bot, inv, cap, ex, client


def touch(bot, t):
    """The fair-value loop refreshed every cached book at t."""
    for e in bot.books.books:
        bot.books.refreshed_at[e] = t


# ---------------------------------------------------------------------- parsing

def test_top_bid_sums_the_best_level():
    book = {"data": {"bids": [{"price": 0.4, "quantity": 10}, {"price": 0.45, "quantity": 5},
                              {"price": 0.45, "quantity": 7}, {"price": 0.5, "quantity": 0}]}}
    assert top_bid(book) == (0.45, 12)
    assert top_bid({"bids": []}) == (None, 0.0)


def test_leg_results_reads_the_multi_leg_reply():
    data = {"results": [{"index": 1, "data": {"orderId": 8, "open": True, "quantityTraded": 0}},
                        {"index": 0, "data": {"orderId": 7, "open": False,
                                              "quantityTraded": -30}}]}
    assert leg_results(data, 2) == [{"order_id": "7", "open": False, "filled": 30.0},
                                    {"order_id": "8", "open": True, "filled": 0.0}]
    assert leg_results(data, 3) is None
    assert leg_results({"results": [{"data": {"orderId": 1}}]}, 1)[0]["filled"] is None


def test_race_groups_from_the_market_map():
    groups = race_groups()
    assert len(groups) >= 100
    assert all(len(exs) >= 2 for exs in groups.values())
    assert "1058" in groups["governor:AK"]


# ---------------------------------------------------------------------- detection

def test_scan_needs_fresh_bids_summing_above_one_plus_min_edge():
    bot, *_ = rig({"1": 0.52, "2": 0.495})                     # 1.015
    assert [(round(e, 3), r) for e, r, _ in bot.scan(NOW)] == [(0.015, "house:PA-07")]
    bot, *_ = rig({"1": 0.51, "2": 0.495})                     # 1.005 < 1.01
    assert bot.scan(NOW) == []
    bot, *_ = rig({"1": 0.52, "2": 0.495})
    bot.books.refreshed_at["2"] = NOW - 120                    # stale leg
    assert bot.scan(NOW) == []
    bot, *_ = rig({"1": 0.52, "2": None})                      # no bid
    assert bot.scan(NOW) == []


def test_scan_uses_every_leg_of_a_three_party_race():
    bot, *_ = rig({"3": 0.5, "4": 0.45, "5": 0.08})            # 1.03, at most one wins
    (edge, race, legs), = bot.scan(NOW)
    assert race == "senate:NE" and round(edge, 3) == 0.03 and len(legs) == 3


def test_book_boost_only_near_a_violation():
    bot, *_ = rig({"1": 0.5, "2": 0.495, "3": 0.3, "4": 0.3})
    assert bot.book_boost("1") == bot.cfg["min_edge"]          # 0.995: within 1 cent
    assert bot.book_boost("3") is None                         # 0.6
    assert bot.book_boost("99") is None
    bot.books.priority = lambda e: (0.0, 0, 0.002)
    bot.attach_books(bot.books)
    assert bot.books.priority("1") == (0.0, 0, 0.01)
    assert bot.books.priority("3") == (0.0, 0, 0.002)


# ---------------------------------------------------------------------- trading

async def test_fires_one_multi_leg_buying_no_at_the_live_bids():
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495},
                                    live={"1": (0.52, 300), "2": (0.495, 200)})
    assert await bot.step(NOW) == []
    assert client.calls == ["1", "2"]                          # 2 orderbook requests
    (req,) = ex.sent
    assert req.op == "multi_leg"
    assert req.params["legs"] == [
        {"exchange_id": "1", "side": "no", "action": "buy", "quantity": 200, "price": 0.52},
        {"exchange_id": "2", "side": "no", "action": "buy", "quantity": 200, "price": 0.495}]
    (pair,) = bot.pairs
    assert pair["units"] == 200 and pair["cost"] == pytest.approx(200 * (0.48 + 0.505))
    assert bot.stats["locked_profit"] == pytest.approx(200 * 0.015)


async def test_nothing_below_stage_two_not_even_orderbooks():
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495}, stage=1)
    assert await bot.step(NOW) == []
    assert ex.sent == [] and client.calls == []


async def test_gone_on_the_live_book_no_order_and_cooldown():
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495},
                                    live={"1": (0.51, 300), "2": (0.495, 200)})
    await bot.step(NOW)
    assert ex.sent == [] and len(client.calls) == 2
    await bot.step(NOW + 1)                                    # race in cooldown
    assert len(client.calls) == 2
    touch(bot, NOW + 61)
    await bot.step(NOW + 61)
    assert len(client.calls) == 4


async def test_attempts_per_window_and_books_pool_budget():
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495},
                                    live={"1": (0.51, 300), "2": (0.495, 200)},
                                    cfg={"cooldown_seconds": 0.0, "max_attempts_per_window": 2})
    for t in range(4):
        await bot.step(NOW + t)
    assert len(client.calls) == 4                              # 2 attempts x 2 legs
    touch(bot, NOW + 62)
    await bot.step(NOW + 62)                                   # new window
    assert len(client.calls) == 6

    lim = RateLimiter(clock=lambda: 0.0)
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495}, limiter=lim)
    while lim.available(BOOKS) >= 3 + 10:                      # leave less than 2 + 1 + reserve
        assert lim.try_acquire(BOOKS)
    await bot.step(NOW)
    assert client.calls == [] and ex.sent == []


async def test_size_limited_by_book_budget_cash_and_max_units():
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495},
                                    live={"1": (0.52, 5000), "2": (0.495, 5000)})
    await bot.step(NOW)
    assert ex.sent[0].params["legs"][0]["quantity"] == 2000    # max_unit_qty
    # budget: 25% of 100,000 = 25,000; 24,900 used -> 100 / 0.985 = 101 units
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495},
                                    live={"1": (0.52, 5000), "2": (0.495, 5000)})
    bot.pairs = [{"race": "x", "units": 1, "cost": 24900.0, "edge": 0.01, "t": NOW,
                  "legs": [{"exchange_id": "3", "price": 0.5}]}]
    await bot.step(NOW)
    assert ex.sent[0].params["legs"][0]["quantity"] == 101
    # cash: 5,000 floor + 50 spendable -> 50 units
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495}, cash=5000.0 + 50.0,
                                    live={"1": (0.52, 5000), "2": (0.495, 5000)})
    await bot.step(NOW)
    assert ex.sent[0].params["legs"][0]["quantity"] == 50


async def test_resting_leg_is_cancelled_and_only_matched_units_recorded():
    bot, inv, cap, ex, client = rig(
        {"1": 0.52, "2": 0.495}, live={"1": (0.52, 100), "2": (0.495, 100)},
        leg_data=[{"open": False, "quantityTraded": -100},
                  {"open": True, "quantityTraded": -40}])
    await bot.step(NOW)
    ops = [r.op for r in ex.sent]
    assert ops == ["multi_leg", "cancel"] and ex.sent[1].params["order_id"] == "L1"
    assert bot.pairs[0]["units"] == 40 and bot.stats["unmatched_legs"] == 1


async def test_reply_without_fill_counts_falls_back_to_inventory():
    bot, inv, cap, ex, client = rig(
        {"1": 0.52, "2": 0.495}, live={"1": (0.52, 100), "2": (0.495, 100)},
        leg_data=[{"open": False}, {"open": False}])
    orig = ex._answer

    def answer(r):
        orig(r)
        if r.op == "multi_leg":                                 # fills booked over WS
            inv._pos["1"] = {"yes": 0.0, "no": 100.0}
            inv._pos["2"] = {"yes": 0.0, "no": 70.0}
    ex._answer = answer
    await bot.step(NOW)
    assert bot.pairs[0]["units"] == 70


# ---------------------------------------------------------------------- ledger / other bots

async def test_reserved_shares_and_capital_kept_apart(tmp_path):
    bot, inv, cap, ex, client = rig({"1": 0.52, "2": 0.495},
                                    live={"1": (0.52, 100), "2": (0.495, 100)})
    bot.ledger_path = tmp_path / "arb_pairs.json"
    await bot.step(NOW)
    inv._pos["1"] = {"yes": 0.0, "no": 130.0}                   # 30 more from another bot
    inv._cost["1"] = {"yes": 0.0, "no": 130 * 0.48}
    assert bot.reserved("1", "no") == 100 and bot.reserved("1", "yes") == 0
    assert bot.reserved("2", "no") == 0                         # nothing held yet: min(.., 0)
    before = cap.committed()
    cap.excluded = bot.committed
    assert cap.committed() == pytest.approx(max(before - bot.committed(), 0.0))
    again = RelationshipArbBot(ex, inv, cap, books=bot.books, groups=GROUPS,
                               ledger_path=bot.ledger_path, clock=lambda: NOW)
    assert again.pairs == bot.pairs                             # ledger survives a restart
    # settled / sold everywhere: pruned after prune_after
    inv._pos["1"] = {"yes": 0.0, "no": 0.0}
    again.prune(NOW + 10)
    assert len(again.pairs) == 1
    again.prune(NOW + 301)
    assert again.pairs == []


def test_fair_value_bot_does_not_sell_reserved_shares():
    import trading_bot as tb
    fake = SimpleNamespace(inv=SimpleNamespace(shares=lambda e, s: 100.0),
                           reserved=lambda e, s: 60.0 if s == "no" else 0.0)
    assert tb.FairValueBot.free_shares(fake, "1", "no") == 40.0
    assert tb.FairValueBot.free_shares(fake, "1", "yes") == 100.0
    fake.reserved = None
    assert tb.FairValueBot.free_shares(fake, "1", "no") == 100.0


async def test_violation_events_are_logged_not_traded():
    bot, inv, cap, ex, client = rig({})
    feed = SimpleNamespace(subs=[], subscribe_violations=lambda t: feed.subs.append(t))
    bot.subscribe(feed)
    assert feed.subs == ["T1"]
    bot.on_event(Event("market", "tournament:T1", "market_batch"))   # not wanted
    bot.on_event(Event("violation", "relationships:violations:T1", "violation", {"x": 1}))
    assert bot.events.qsize() == 1
    assert await bot.step(NOW) == [] and ex.sent == []
    assert bot.seen == 1 and arb_bot.VIOLATION_EVENT is None
