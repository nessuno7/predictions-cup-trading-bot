"""Capital management (TICKET-033): cash, committed capital, phase limits.

    committed = positions at cost (YES longs + NO longs) + collateral of resting orders
    free cash = cash balance (REST) - collateral of resting orders
                (cash_excludes_resting = True if the exchange already holds it back)

Cap on committed capital, as a share of the starting balance (100,000), by time
(TICKET-035):
    until deleverage_start (2026-11-01 00:00 ET)         80%          phase "before"
    deleverage_start .. phase_switch (11-03 18:00 ET)    80% -> 60%   phase "ramp" (linear)
    phase_switch .. trading_close (11-04 12:00 ET)       95%          phase "night"
    after trading_close                                  nothing new  phase "closed"
    always                                               free cash >= 5,000 after the order

Deleveraging when committed capital is above the cap (deleverage_plan, DeleverageBot):
    1. converged positions (|SIG mid - fv| < 0.01) with positive unrealized P&L;
    2. then the lowest remaining edge per SUSQie committed (edge_per_capital at r);
    a tier-2 position whose edge is above the median of the book is never sold just to
    free cash (logged if that keeps us above the cap). Resting sell limits at the
    reservation price that never cross the SIG spread; only in the last
    deleverage_cross_hours before phase_switch, marketable limits at fv -+ 0.02 at worst.
Rotation (TICKET-069, rotation_plan, RotationBot): a near-certain trade that free cash
blocks registers a demand (CapitalManager.demand); held positions cheap to let go (sold
at most 1% below cost, under 1% of expected profit given up per SUSQie freed, our side's
fv under 90%) whose hold rate is at least `margin` (1%) below the trade's gain are sold
at the bid to fund it.
liquidity(): what each held position could sell within liquidity_band of fv given the
SIG depth, against what the schedule needs freed by phase_switch.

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
from statistics import median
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


class Demand(NamedTuple):
    key: str             # one per opportunity ("mm:<ex>:<side>", "arb:<race>")
    gain: float          # edge per capital, fill taken as certain
    capital: float       # cash it could not get
    t: float             # when registered
    ttl: float           # s it stays open without being registered again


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
        self.share_cap = None         # go-live ramp cap on the schedule share (TICKET-043)
        # capital with its own budget, outside the caps here (arb pairs, TICKET-066)
        self.excluded = None          # () -> SUSQies
        self.demands = {}             # key -> Demand: trades free cash blocked (TICKET-069)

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
        """Committed capital under this manager's caps: everything minus `excluded`."""
        out = self.inv.committed_capital()
        if self.excluded is not None:
            out = max(out - self.excluded(), 0.0)
        return out

    def free_cash(self):
        if self.cash is None:
            return None
        if self.cfg["cash_excludes_resting"]:
            return self.cash
        return self.cash - self.resting_collateral()

    def phase(self, now=None):
        """"before" | "ramp" | "night" | "closed"."""
        return schedule_phase(self.clock() if now is None else now, self.cfg)

    def cap_share(self, now=None):
        """Committed-capital cap as a share of the starting balance: the schedule, or
        the go-live ramp's share_cap if lower."""
        share = cap_share(self.clock() if now is None else now, self.cfg)
        return share if self.share_cap is None else min(share, self.share_cap)

    def phase_limit(self, now=None):
        """Committed-capital cap in SUSQies now."""
        return self.cap_share(now) * self.cfg["starting_balance"]

    def schedule_limit(self, now=None):
        """The schedule's cap alone, without the go-live ramp's share_cap."""
        now = self.clock() if now is None else now
        return cap_share(now, self.cfg) * self.cfg["starting_balance"]

    def excess(self, now=None):
        """Committed capital above the schedule's cap (0 if under it). The go-live ramp's
        share_cap only stops new buys (headroom); it never makes the bots sell what is
        already held (TICKET-058)."""
        return max(self.committed() - self.schedule_limit(now), 0.0)

    def schedule_text(self, now=None):
        now = self.clock() if now is None else now
        c = self.cfg
        return (f"phase {self.phase(now)}, cap {self.cap_share(now):.1%} = "
                f"{self.phase_limit(now):,.0f} (committed {self.committed():,.0f}, cash "
                f"{self.cash if self.cash is None else f'{self.cash:,.0f}'}); schedule "
                f"{c['committed_share_early']:.0%} until {c['deleverage_start']:%m-%d %H:%M} ET, "
                f"linear to {c['committed_share_before']:.0%} at {c['phase_switch']:%m-%d %H:%M} ET, "
                f"{c['committed_share_night']:.0%} to {c['trading_close']:%m-%d %H:%M} ET; "
                f"min free cash {c['min_free_cash']:,.0f}")

    def headroom(self, now=None):
        """Capital the phase limit still allows."""
        return max(self.phase_limit(now) - self.committed(), 0.0)

    def spendable(self, demand=False):
        """Cash that can be committed without going under min_free_cash. Cash up to the
        open rotation demands is held back for them (TICKET-069): only the near-certain
        trades (`demand`: takes, arb, the rotation itself) may use it, so what a rotation
        sale frees isn't taken by ordinary quotes first."""
        free = self.free_cash()
        if free is None:
            return None
        held = 0.0 if demand else self.earmarked()
        return max(free - self.cfg["min_free_cash"] - held, 0.0)

    def cash_bound(self, now=None):
        """True when free cash, not the phase limit, is what stops new orders."""
        s = self.spendable()
        return s is not None and s < self.headroom(now)

    def summary(self, now=None):
        return {"phase": self.phase(now), "cap_share": self.cap_share(now),
                "cash": self.cash, "committed": self.committed(),
                "resting_collateral": self.resting_collateral(), "free_cash": self.free_cash(),
                "phase_limit": self.phase_limit(now), "headroom": self.headroom(now)}

    # ---- rotation demands (TICKET-069)

    def demand(self, key, gain, capital, now=None, ttl=None):
        """Register (or refresh) a trade free cash blocked; capital <= 0 clears it."""
        if capital <= 0:
            self.demands.pop(key, None)
            return
        now = self.clock() if now is None else now
        ttl = self.cfg["rotation"]["demand_ttl"] if ttl is None else ttl
        self.demands[key] = Demand(key, gain, capital, now, ttl)

    def earmarked(self, now=None):
        """Cash held back for the open demands (their total capital)."""
        return sum(d.capital for d in self.open_demands(now))

    def clear_demand(self, key):
        self.demands.pop(key, None)

    def open_demands(self, now=None):
        """The demands registered within their ttl (expired ones dropped)."""
        now = self.clock() if now is None else now
        self.demands = {k: d for k, d in self.demands.items() if now - d.t <= d.ttl}
        return list(self.demands.values())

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
        spend = self.spendable(demand=order.urgent)    # takes may use the held-back cash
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


# ---------------------------------------------------------------------- schedule (TICKET-035)

def schedule_phase(now, cfg=CONFIG):
    """"before" | "ramp" | "night" | "closed" at time.time() `now`."""
    if now >= cfg["trading_close"].timestamp():
        return "closed"
    if now >= cfg["phase_switch"].timestamp():
        return "night"
    return "ramp" if now >= cfg["deleverage_start"].timestamp() else "before"


def cap_share(now, cfg=CONFIG):
    """80% before deleverage_start, linear to 60% at phase_switch, 95% to the close, 0 after."""
    ph = schedule_phase(now, cfg)
    if ph == "closed":
        return 0.0
    if ph == "night":
        return cfg["committed_share_night"]
    if ph == "before":
        return cfg["committed_share_early"]
    t0, t1 = cfg["deleverage_start"].timestamp(), cfg["phase_switch"].timestamp()
    x = (now - t0) / (t1 - t0)
    return cfg["committed_share_early"] + x * (cfg["committed_share_before"]
                                               - cfg["committed_share_early"])


def may_cross(now, cfg=CONFIG):
    """True in the last deleverage_cross_hours before phase_switch."""
    switch = cfg["phase_switch"].timestamp()
    return switch - cfg["deleverage_cross_hours"] * 3600 <= now < switch


# ---------------------------------------------------------------------- deleveraging

class Holding(NamedTuple):
    """One held side of a contract, as the deleveraging sees it."""
    exchange_id: str
    side: str                # "yes" | "no": the side held (and sold)
    shares: float            # sellable: held minus shares already in resting sells
    cost_per_share: float    # capital each share sold frees
    r: float | None          # reservation price (YES)
    fv: float | None
    bid: float | None        # SIG best YES bid / ask
    ask: float | None
    edge: float | None       # remaining edge per SUSQie committed
    converged: bool | None
    unrealized: float | None


class SellOrder(NamedTuple):
    exchange_id: str
    side: str
    quantity: int
    price: float             # YES price
    reason: str              # "converged" | "low_edge"
    crossing: bool
    capital: float           # capital it frees if it fills


def _up(p, tick):
    return round(math.ceil(p / tick - 1e-9) * tick, 6)


def _down(p, tick):
    return round(math.floor(p / tick + 1e-9) * tick, 6)


def sell_price(h, crossing, cfg=CONFIG):
    """YES limit price to sell h's side, or None.
    Resting (no cross): YES sell at r, never at or below the best bid; NO sell (= YES buy
    at q, receives 1 - q) at r, never at or above the best ask.
    Crossing: the worst price allowed, fv -+ deleverage_max_slippage, so the order takes
    whatever the book has inside that and rests the rest."""
    tick = cfg["tick"]
    lo, hi = tick, 1 - tick
    if crossing:
        if h.fv is None:
            return None
        slip = cfg["deleverage_max_slippage"]
        q = _up(h.fv - slip, tick) if h.side == "yes" else _down(h.fv + slip, tick)
    else:
        ref = h.r if h.r is not None else h.fv
        if ref is None:
            return None
        if h.side == "yes":
            q = _up(ref, tick)
            if h.bid is not None:
                q = max(q, round(h.bid + tick, 6))
        else:
            q = _down(ref, tick)
            if h.ask is not None:
                q = min(q, round(h.ask - tick, 6))
    return q if lo <= q <= hi else None


def deleverage_plan(holdings, excess, now, cfg=CONFIG):
    """(orders, info) freeing `excess` capital. info: freed, left, median, blocked."""
    info = {"excess": excess, "freed": 0.0, "left": excess, "median": None, "blocked": []}
    if excess <= 0:
        return [], info
    edges = [h.edge for h in holdings if h.edge is not None]
    med = median(edges) if edges else None
    info["median"] = med
    crossing = may_cross(now, cfg)
    tier1 = [h for h in holdings if h.converged and (h.unrealized or 0) > 0]
    rest = [h for h in holdings if h not in tier1]
    tier2 = sorted(rest, key=lambda h: (h.edge is None, h.edge if h.edge is not None else 0))
    orders, left = [], excess
    for reason, group in (("converged", tier1), ("low_edge", tier2)):
        for h in group:
            if left <= 1e-9:
                break
            if h.shares < 1 or h.cost_per_share <= 0:
                continue
            if reason == "low_edge" and (h.edge is None or (med is not None and h.edge > med)):
                info["blocked"].append(h.exchange_id)
                continue
            price = sell_price(h, crossing, cfg)
            if price is None:
                continue
            qty = int(min(math.floor(h.shares), math.ceil(left / h.cost_per_share - 1e-9)))
            if qty < 1:
                continue
            freed = qty * h.cost_per_share
            orders.append(SellOrder(h.exchange_id, h.side, qty, price, reason, crossing, freed))
            left -= freed
    info["freed"], info["left"] = excess - max(left, 0.0), max(left, 0.0)
    if info["left"] > 0 and info["blocked"]:
        log.warning("deleveraging: %.0f still above the cap; not selling %d position(s) with "
                    "edge per SUSQie above the median %.4f: %s", info["left"],
                    len(info["blocked"]), med if med is not None else float("nan"),
                    ", ".join(info["blocked"]))
    return orders, info


# ---------------------------------------------------------------------- rotation (TICKET-069)

def exit_price(h):
    """(YES limit price of a sell now, cash per share it frees) or (None, None)."""
    if h.side == "yes":
        return (h.bid, h.bid) if h.bid is not None and h.bid > 0 else (None, None)
    return (h.ask, 1 - h.ask) if h.ask is not None and h.ask < 1 else (None, None)


def hold_value(h):
    """Value per share at settlement: r (fv if no r) for YES, 1 - r for NO."""
    v = h.r if h.r is not None else h.fv
    if v is None:
        return None
    return v if h.side == "yes" else 1 - v


def hold_rate(h):
    """What a held share still earns per SUSQie its sale frees now: (v - x) / x."""
    _, x = exit_price(h)
    v = hold_value(h)
    return None if x is None or v is None else (v - x) / x


def captured(h):
    """Share of the expected profit (v - cost) a sale now realises: (x - cost) / (v - cost);
    None when nothing was expected (v <= cost)."""
    _, x = exit_price(h)
    v = hold_value(h)
    if x is None or v is None or v <= h.cost_per_share + 1e-9:
        return None
    return (x - h.cost_per_share) / (v - h.cost_per_share)


def rotation_eligible(h, cfg=CONFIG):
    """Cheap to let go: our side's fv under protect_fv (almost sure winners are never
    sold), sold at most max_loss below cost, under max_hold_rate of expected profit given
    up per SUSQie freed, and a winner only once it made min_captured of its profit."""
    rc = cfg["rotation"]
    _, x = exit_price(h)
    rate = hold_rate(h)
    if x is None or h.shares < 1 or rate is None:
        return False
    if h.fv is None or (h.fv if h.side == "yes" else 1 - h.fv) >= rc["protect_fv"] - 1e-9:
        return False
    if x < h.cost_per_share * (1 - rc["max_loss"]) - 1e-9:
        return False
    if rate >= rc["max_hold_rate"] - 1e-9:
        return False
    if x < h.cost_per_share - 1e-9:
        return True                        # small loss, within max_loss
    c = captured(h)
    return c is None or c >= rc["min_captured"] - 1e-9


def rotation_plan(holdings, demands, need, cfg=CONFIG):
    """(sell orders, info) freeing up to `need` cash for `demands`, best gain first, each
    from the positions with the lowest hold rate whose hold rate + margin <= its gain.
    Sells cross at the bid (YES) / ask (NO): the spread is in the hold rate already."""
    margin = cfg["rotation"]["margin"]
    pool = sorted((h for h in holdings if rotation_eligible(h, cfg)),
                  key=lambda h: (hold_rate(h), -h.shares * exit_price(h)[1]))
    left = {(h.exchange_id, h.side): math.floor(h.shares) for h in pool}
    sold, freed_by = {}, {}
    info = {"need": need, "freed": 0.0, "demands": len(demands), "swaps": []}
    budget = need
    for d in sorted(demands, key=lambda d: -d.gain):
        want = min(d.capital, budget)
        for h in pool:
            if want <= 1e-9:
                break
            key = (h.exchange_id, h.side)
            if left[key] < 1:
                continue
            rate = hold_rate(h)
            if d.gain - rate < margin - 1e-9:
                break                      # sorted by hold rate: none further qualifies
            price, x = exit_price(h)
            qty = int(min(left[key], math.ceil(want / x - 1e-9)))
            left[key] -= qty
            sold[key] = sold.get(key, 0) + qty
            freed_by[key] = freed_by.get(key, 0.0) + qty * x
            want -= qty * x
            budget -= qty * x
            info["swaps"].append((d.key, h.exchange_id, h.side, qty, round(d.gain, 4),
                                  round(rate, 4)))
        if budget <= 1e-9:
            break
    price_of = {(h.exchange_id, h.side): exit_price(h)[0] for h in pool}
    orders = [SellOrder(ex, side, qty, price_of[(ex, side)], "rotation", True,
                        freed_by[(ex, side)])
              for (ex, side), qty in sold.items()]
    info["freed"] = sum(o.capital for o in orders)
    return orders, info


# ---------------------------------------------------------------------- liquidity

def sellable_within(book, side, shares, fv, band):
    """(shares, proceeds) of `side` sellable now at prices within `band` of fv, walking
    the SIG depth: YES hits YES bids >= fv - band; NO lifts YES asks <= fv + band and
    earns 1 - ask per share."""
    if side == "yes":
        levels = sorted((l for l in book.get("bids") or [] if l["price"] >= fv - band - 1e-9),
                        key=lambda l: -l["price"])
        unit = lambda p: p
    else:
        levels = sorted((l for l in book.get("asks") or [] if l["price"] <= fv + band + 1e-9),
                        key=lambda l: l["price"])
        unit = lambda p: 1 - p
    left, proceeds = shares, 0.0
    for lvl in levels:
        take = min(left, lvl.get("quantity") or 0)
        proceeds += take * unit(lvl["price"])
        left -= take
        if left <= 0:
            break
    return shares - left, proceeds


def required_by_switch(committed, cfg=CONFIG):
    """Capital the schedule needs freed by phase_switch (cap 60% there)."""
    return max(committed - cfg["committed_share_before"] * cfg["starting_balance"], 0.0)
