"""Capital management (TICKET-033): cash, committed capital, phase limits.

    committed = positions at cost (YES longs + NO longs) + collateral of resting orders
    free cash = cash balance (REST) - collateral of resting orders
                (cash_excludes_resting = True if the exchange already holds it back)

Limits, as a share of the starting balance (100,000):
    before phase_switch (2026-11-03 18:00 ET)     committed <= 60%
    phase_switch .. trading_close (11-04 12:00)   committed <= 95%
    always                                        free cash >= 5,000 after the order
    after trading_close                           nothing new

    cap = CapitalManager(inventory, client)
    await cap.refresh()                       # cash from REST
    c = cap.check(OrderRequest.place(...))    # max_quantity, allowed, binding
    funded, cancel = cap.plan(candidates, resting)   # when cash is the binding limit

Prices are YES-denominated (API docs): buy NO at YES price p costs 1 - p per share.
"""
import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from typing import NamedTuple

from config import CONFIG

log = logging.getLogger("supermarket.capital")


# ---------------------------------------------------------------------- per-order capital

def order_capital(side, action, quantity, price, held=0.0, unknown=None):
    """Capital an order commits if it fills: cost for buys, the uncovered part of a sell
    (a short YES is a long NO). price = YES price, None = market order (worst case)."""
    unknown = CONFIG["unknown_cost_per_share"] if unknown is None else unknown
    side, action = str(side).lower(), str(action).lower()
    if action == "sell":
        quantity = max(quantity - max(held, 0.0), 0.0)
        side = "no" if side == "yes" else "yes"   # selling uncovered YES = buying NO
    if price is None:
        return quantity * unknown
    return quantity * (price if side == "yes" else 1 - price)


def edge_per_capital(r, price, side):
    """Edge per SUSQie committed of a buy at YES price `price` given reservation price r.
    YES: (value r - cost price) / price.
    NO:  (value (1 - r) - cost (1 - price)) / (1 - price) = (price - r) / (1 - price).
    (The spec wrote the NO numerator as (1 - price) - (1 - r), which is negative for a
    profitable NO buy; this is value minus cost, as for YES.)"""
    if str(side).lower() == "yes":
        return (r - price) / price if price > 0 else -math.inf
    return ((1 - r) - (1 - price)) / (1 - price) if price < 1 else -math.inf


class Candidate(NamedTuple):
    key: object          # whatever the caller uses to find the order again
    edge: float          # edge per capital (edge_per_capital)
    capital: float       # capital it commits


class Resting(NamedTuple):
    order_id: str
    edge: float          # edge per capital at today's reservation price
    collateral: float


def rest_cash(client):
    """Cash balance from REST, None if it can't be read as a number.
    TICKET-002: the field is not verified; SuperMarket.get_available_balance() is the one
    place that knows the names."""
    v = client.get_available_balance()
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


# ---------------------------------------------------------------------- manager

class CapitalManager:
    def __init__(self, inventory, client=None, config=None, clock=time.time):
        self.inv = inventory
        self.sm = client
        self.cfg = dict(CONFIG, **(config or {}))
        self.clock = clock
        self.cash = None              # last REST cash balance
        self.cash_at = None

    # ---- inputs

    def set_cash(self, cash, at=None):
        self.cash = None if cash is None else float(cash)
        self.cash_at = self.clock() if at is None else at

    async def refresh(self):
        cash = await asyncio.to_thread(rest_cash, self.sm)
        if cash is None:
            log.warning("cash balance not readable from REST; keeping %s", self.cash)
            return self.cash
        self.set_cash(cash)
        return cash

    # ---- state

    def resting_collateral(self):
        return self.inv.resting_collateral()

    def committed(self):
        return self.inv.committed_capital()

    def free_cash(self):
        if self.cash is None:
            return None
        if self.cfg["cash_excludes_resting"]:
            return self.cash
        return self.cash - self.resting_collateral()

    def phase(self, now=None):
        """"before" | "night" | "closed"."""
        t = datetime.fromtimestamp(self.clock() if now is None else now, timezone.utc)
        if t >= self.cfg["trading_close"]:
            return "closed"
        return "night" if t >= self.cfg["phase_switch"] else "before"

    def phase_limit(self, now=None):
        share = {"before": self.cfg["committed_share_before"],
                 "night": self.cfg["committed_share_night"], "closed": 0.0}[self.phase(now)]
        return share * self.cfg["starting_balance"]

    def headroom(self, now=None):
        """Capital the phase limit still allows."""
        return max(self.phase_limit(now) - self.committed(), 0.0)

    def spendable(self):
        """Cash that can be committed without going under min_free_cash."""
        free = self.free_cash()
        return None if free is None else max(free - self.cfg["min_free_cash"], 0.0)

    def cash_bound(self, now=None):
        """True when free cash, not the phase limit, is what stops new orders."""
        s = self.spendable()
        return s is not None and s < self.headroom(now)

    def summary(self, now=None):
        return {"phase": self.phase(now), "cash": self.cash, "committed": self.committed(),
                "resting_collateral": self.resting_collateral(), "free_cash": self.free_cash(),
                "phase_limit": self.phase_limit(now), "headroom": self.headroom(now)}

    # ---- checks

    def check(self, order, now=None):
        """Largest quantity of a place OrderRequest that fits both limits (shrink-to-fit,
        like max_exposure). binding: "phase" | "cash_floor" | "closed" | "no_cash" | None."""
        p = order.params
        qty = float(p["quantity"])
        held = self.inv.shares(p["exchange_id"], p["side"])
        need = order_capital(p["side"], p["action"], qty, p.get("price"), held,
                             self.cfg["unknown_cost_per_share"])
        out = {"phase": self.phase(now), "capital": need, "max_quantity": qty,
               "allowed": True, "binding": None}
        if out["phase"] == "closed":
            return dict(out, max_quantity=0.0, allowed=False, binding="closed")
        if need <= 0:   # covered sell: frees capital
            return out
        spend = self.spendable()
        if spend is None:
            return dict(out, max_quantity=0.0, allowed=False, binding="no_cash")
        room = {"phase": self.headroom(now), "cash_floor": spend}
        binding = min(room, key=room.get)
        if room[binding] >= need - 1e-9:
            return out
        per_share = need / qty
        max_q = math.floor(room[binding] / per_share + 1e-9)
        return dict(out, max_quantity=float(max_q), allowed=False, binding=binding)

    def plan(self, candidates, resting=(), now=None):
        """Which candidate buys to fund and which resting orders to cancel.

        If spendable cash covers the phase headroom, every candidate is funded (check()
        still shrinks each). Otherwise candidates are funded best edge-per-capital first;
        one that doesn't fit cancels resting orders with lower edge per capital (lowest
        first) to make room, and goes out on a later loop once the collateral is back.
        Returns (funded keys, order ids to cancel)."""
        if not self.cash_bound(now):
            return [c.key for c in candidates], []
        budget = min(self.spendable(), self.headroom(now))
        pool = sorted(resting, key=lambda o: o.edge)
        funded, cancel = [], []
        for c in sorted(candidates, key=lambda c: -c.edge):
            if c.capital <= budget + 1e-9:
                funded.append(c.key)
                budget -= c.capital
                continue
            picks, freed = [], 0.0
            for o in pool:
                if o.edge >= c.edge or budget + freed >= c.capital:
                    break
                picks.append(o)
                freed += o.collateral
            if picks and budget + freed >= c.capital - 1e-9:
                cancel += [o.order_id for o in picks]
                pool = [o for o in pool if o not in picks]
                budget += freed - c.capital   # spoken for by this candidate next loop
        return funded, cancel
