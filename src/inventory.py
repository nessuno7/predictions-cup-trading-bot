"""Inventory manager: positions and orders, verified against REST, plus exposure limits.

Inventory is in YES-equivalent shares per contract (exchange):
    inventory = shares_yes - shares_no
    buy YES +q | sell YES -q | buy NO -q | sell NO +q

Contracts are grouped into relationship classes whose risk adds up, each member with a
sign (+1 if its YES means the same thing for the class, -1 if the opposite, 0 if it
doesn't net with the others: an Independent in a D / R race). A sign-0 member is capped
alone with the class limit, but its capital counts toward the class capital cap. The hard cap
from text-files/ideas.txt is applied per class (and optionally per contract):

    abs(class_inventory + resting + proposed_fill) <= MAX_POSITION

    inv = InventoryManager(sm, default_limit=300)
    inv.assign_class("PA_dem", {"36": +1, "41": +1, "42": -1})
    inv.set_limit("PA_dem", 500)
    inv.attach(executor)
    asyncio.create_task(inv.run())
    check = inv.max_exposure(OrderRequest.place("arb", "36", "yes", "buy", 400, 0.42))
    if not check["allowed"]: shrink to check["max_quantity"]

A second layer sits on top of the class caps once a factor_exposure.FactorModel is attached
(attach_factor): every contract has a beta to the national environment, E = sum q_j beta_j,
and set_limit("NATIONAL", E_MAX) adds abs(E + resting + beta * proposed_fill) <= E_MAX.
reservation_price(exchange_id) prices around the fair value with that model (TICKET-007).

Capital per class (TICKET-033): set_capital_caps(default, control, called) adds
    committed capital of the class (positions at cost + resting collateral + this order)
    <= cap (control: a class holding a chamber-control market; called: the order's contract
    is in `called`, election night), binding "capital_class".
Cost basis and P&L (TICKET-003), per contract and per side (YES and NO kept apart):
shares and total cost; a buy adds qty x the fill's own price (our limit price only if the
fill has none), a sell removes cost in proportion to the shares sold (not the proceeds)
and books realized P&L = proceeds - cost removed. On sync the cost comes from the REST
Position (lots, costBasis, avgCost: supermarket_client.position_costs_by_side, field
names in POSITION_FIELDS, TICKET-002). With attach_market(book, fv):
    pnl(ex)              realized, unrealized at the best bid (NO: 1 - best YES ask),
                         locked = min(YES, NO) pairs x (1 - average cost of a pair)
    remaining_edge(ex)   (fv - SIG mid) in the position's direction
    converged(ex)        |SIG mid - fv| < 0.01
add_pending() counts an order that is on its way to the exchange until its accepted /
rejected report. A websocket fill that arrives before that report (seen live: replies up to
~100 s late) is booked at once against the matching pending order (TICKET-061).

REST is the source of truth: sync() replaces local state; executor reports (fills, order
updates) keep it current in between.

State (positions, orders, classes, limits) is also kept on disk in src/files/inventory.pkl
(pickle: the fastest of the formats tried to read back as Python objects). It is loaded at
start-up and rewritten after every report and sync, so a restart begins from the last known
state instead of empty; the first sync() then corrects it from REST.
"""
import asyncio
import logging
import math
import os
import pickle
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from capital import edge_per_capital, order_capital
from config import CONFIG
from executor import OrderRequest, _item_order_id, _order_ids_in
from factor_exposure import (factor_penalties, national_exposure, quotes, Reservation,
                             simulation_penalties)
from supermarket_client import (FILL_FIELDS, field as row_field, position_costs_by_side, wire_price,
                                position_rows, position_side_qty)

log = logging.getLogger("supermarket.inventory")

UNLIMITED = math.inf
NATIONAL = "NATIONAL"   # set_limit(NATIONAL, E_MAX): cap on |E|, $ per point of national swing
PENDING = "pending:"    # order_id prefix of add_pending() records
# TICKET-059: a pending order is kept (counted as resting) while its request is in flight,
# at most PENDING_MAX_AGE s, and for UNCERTAIN_TTL s after a reply that leaves its fate
# unknown; a REST order that matches it takes its place.
PENDING_MAX_AGE = 300.0
UNCERTAIN_TTL = 120.0
STATE_PATH = Path(__file__).resolve().parent / "files" / "inventory.pkl"
STATE_VERSION = 1
_DEFAULT = object()


def order_sign(side, action):
    """+1 if the order adds YES-equivalent shares, -1 if it removes them."""
    s = 1 if str(side).lower() == "yes" else -1
    return s if str(action).lower() == "buy" else -s


@dataclass
class OrderRecord:
    order_id: str
    exchange_id: str
    side: str
    action: str
    quantity: float
    price: Optional[float] = None
    bot_id: Optional[str] = None
    filled: float = 0.0
    status: str = "open"
    verified: bool = False
    verified_at: Optional[float] = None
    created_at: float = field(default_factory=time.time)
    uncertain_until: Optional[float] = None   # pending whose placement may have landed

    @property
    def remaining(self):
        return max(self.quantity - self.filled, 0.0)

    @property
    def is_open(self):
        return self.status == "open" and self.remaining > 0

    @property
    def delta(self):
        """Signed YES-equivalent shares this order adds if the rest of it fills."""
        return order_sign(self.side, self.action) * self.remaining


class InventoryManager:
    def __init__(self, client, tournament_id=None, slug=None, sync_interval=None,
                 default_limit=None, csv_path=None, state_path=_DEFAULT):
        """
        client:        SuperMarket (sync; called via asyncio.to_thread)
        tournament_id: context for open-order reads
        slug:          tournament slug for portfolio reads (None = key's default tournament)
        default_limit: MAX_POSITION for classes / unclassed contracts without their own
                       limit; None = no cap
        csv_path:      if set, the per-contract table is written here after updates
        state_path:    pickle file for the state (default STATE_PATH); None = memory only
        """
        self.sm = client
        self.tournament_id = tournament_id
        self.slug = slug
        scfg = CONFIG["sync"]
        self.sync_interval = scfg["interval"] if sync_interval is None else sync_interval
        self.event_gap = scfg["event_gap"]                    # soft requests: at most this often
        self.discrepancy_recheck = scfg["discrepancy_recheck"]
        self.default_limit = default_limit
        self.csv_path = csv_path

        self._pos = {}               # exchange_id -> {"yes": float, "no": float}
        self._cost = {}              # exchange_id -> {"yes": $, "no": $} paid for those shares
        self._realized = {}          # exchange_id -> realized P&L $ (sells: proceeds - cost)
        self.book = None             # fn(ex) -> (best bid, best ask) YES (attach_market)
        self.fv = None               # fn(ex) -> fair value or None
        self._verified_at = {}       # exchange_id -> time of last REST confirmation
        self._orders = {}            # order_id -> OrderRecord
        self._class_of = {}          # exchange_id -> class name
        self._members = {}           # class name -> {exchange_id: sign}
        self.limits = {}             # class name or exchange_id -> MAX_POSITION

        self.last_sync_at = None
        self.synced_this_run = False  # not saved: the state loaded from disk may be stale
        self.last_discrepancies = []
        self._seen_fills = deque(maxlen=10000)
        self._seen_fill_set = set()
        self._early_fills = set()    # fill keys booked before their order's reply (TICKET-061)
        self._syncing = False
        self._dirty_during_sync = False
        self._sync_wanted = None
        self._urgent = self._soft = False
        self._last_sync_mono = None
        self.discrepant_syncs = 0    # consecutive syncs that found a discrepancy
        self.sync_reasons = {}       # why syncs ran: {"interval": n, "resync": n, ...}
        self._reason = "start"
        self._last_csv = 0.0
        self._executor = None
        self.factor = None           # factor_exposure.FactorModel (attach_factor)
        self.capital_caps = None     # {"default", "control", "called"} (set_capital_caps)
        self.called = set()          # contracts using the "called" capital cap
        self._warned_no_factor = False

        self.state_path = Path(STATE_PATH if state_path is _DEFAULT else state_path)             if state_path is not None else None
        if self.state_path is not None and self.state_path.exists():
            self.load()

    # ------------------------------------------------------------------ config

    def assign_class(self, name, members):
        """members: {exchange_id: +1 | -1 | 0}. A contract belongs to at most one class.
        Sign 0: in the class for its capital cap, not for netting (relationship_classes)."""
        for ex, sign in members.items():
            ex = str(ex)
            if sign not in (1, -1, 0):
                raise ValueError(f"sign for {ex} must be +1, -1 or 0")
            old = self._class_of.get(ex)
            if old and old != name:
                log.warning("contract %s moved from class %s to %s", ex, old, name)
                self._members[old].pop(ex, None)
            self._class_of[ex] = name
            self._members.setdefault(name, {})[ex] = sign

    def set_limit(self, key, max_position):
        """Cap for a class name, or for a single contract (exchange_id)."""
        self.limits[str(key)] = max_position

    def set_capital_caps(self, default=None, control=None, called=None):
        """Committed-capital cap per class (TICKET-033); config values by default."""
        self.capital_caps = {
            "default": CONFIG["class_capital_cap"] if default is None else default,
            "control": CONFIG["control_class_capital_cap"] if control is None else control,
            "called": CONFIG["called_class_capital_cap"] if called is None else called}

    def attach(self, executor):
        self._executor = executor
        executor.add_listener(self.on_report)

    def attach_market(self, book, fv):
        """book(ex) -> (best bid, best ask) YES on Super Market; fv(ex) -> fair value."""
        self.book, self.fv = book, fv

    def attach_factor(self, model):
        """National-factor model (betas, sigma_N, gamma) for the NATIONAL cap and
        reservation_price."""
        self.factor = model

    # ------------------------------------------------------------------ reads

    def inventory(self, exchange_id):
        p = self._pos.get(str(exchange_id))
        return p["yes"] - p["no"] if p else 0.0

    def shares(self, exchange_id, side):
        p = self._pos.get(str(exchange_id))
        return p[str(side).lower()] if p else 0.0

    def net_positions(self):
        """{exchange_id: YES-equivalent inventory} of the contracts held."""
        return {ex: p["yes"] - p["no"] for ex, p in self._pos.items() if p["yes"] - p["no"]}

    def national_exposure(self, include_resting=False):
        """E = sum q_j beta_j ($ per point toward D); None without a factor model."""
        if self.factor is None:
            return None
        return national_exposure(self, self.factor, include_resting=include_resting)

    def position_cost(self, exchange_id):
        """$ paid for the YES and NO shares held (positions at cost)."""
        c = self._cost.get(str(exchange_id))
        return c["yes"] + c["no"] if c else 0.0

    # ---- P&L (TICKET-003)

    def realized_pnl(self, exchange_id=None):
        if exchange_id is None:
            return sum(self._realized.values())
        return self._realized.get(str(exchange_id), 0.0)

    def pnl(self, exchange_id, book=None):
        """{yes, no, cost_yes, cost_no, realized, unrealized, locked, bid, ask} for one
        contract. unrealized = shares at the best exit price - cost, per side (None for a
        held side without a book); locked = min(YES, NO) x (1 - cost of one pair)."""
        ex = str(exchange_id)
        p = self._pos.get(ex, {"yes": 0.0, "no": 0.0})
        c = self._cost.get(ex, {"yes": 0.0, "no": 0.0})
        bid, ask = (book or self.book or (lambda e: (None, None)))(ex)
        unreal = 0.0
        for side, exit_price in (("yes", bid), ("no", None if ask is None else 1 - ask)):
            if p[side] <= 0:
                continue
            if exit_price is None:
                unreal = None
                break
            unreal += p[side] * exit_price - c[side]
        pairs = min(p["yes"], p["no"])
        locked = 0.0
        if pairs > 0:
            avg = c["yes"] / p["yes"] + c["no"] / p["no"]
            locked = pairs * (1 - avg)
        return {"yes": p["yes"], "no": p["no"], "cost_yes": c["yes"], "cost_no": c["no"],
                "realized": self.realized_pnl(ex), "unrealized": unreal, "locked": locked,
                "bid": bid, "ask": ask}

    def mid(self, exchange_id):
        if self.book is None:
            return None
        bid, ask = self.book(str(exchange_id))
        return None if bid is None or ask is None else (bid + ask) / 2

    def remaining_edge(self, exchange_id, fv=None, price=None):
        """(fv - current price) in the position's direction: + if still worth holding.
        Current price = SIG mid. None when flat or without fv / book."""
        ex = str(exchange_id)
        q = self.inventory(ex)
        fv = self.fv(ex) if fv is None and self.fv is not None else fv
        price = self.mid(ex) if price is None else price
        if not q or fv is None or price is None:
            return None
        return (fv - price) if q > 0 else (price - fv)

    def remaining_edge_per_capital(self, exchange_id, r=None, price=None):
        """Edge per SUSQie committed of holding the position: edge_per_capital(r, price,
        side held) (NO: (price - r) / (1 - price)); r defaults to the fair value."""
        ex = str(exchange_id)
        q = self.inventory(ex)
        r = self.fv(ex) if r is None and self.fv is not None else r
        price = self.mid(ex) if price is None else price
        if not q or r is None or price is None:
            return None
        return edge_per_capital(r, price, "yes" if q > 0 else "no")

    def converged(self, exchange_id, tol=0.01):
        """|SIG mid - fv| < tol; None without both."""
        ex = str(exchange_id)
        fv = self.fv(ex) if self.fv is not None else None
        mid = self.mid(ex)
        if fv is None or mid is None:
            return None
        return abs(mid - fv) < tol

    def order_collateral(self, o):
        """Capital a resting order ties up: its cost if it fills (covered sells: 0)."""
        return order_capital(o.side, o.action, o.remaining, o.price,
                             self.shares(o.exchange_id, o.side))

    def resting_collateral(self, members=None, exclude=None):
        return sum(self.order_collateral(o) for o in self._orders.values()
                   if o.is_open and o.order_id != exclude
                   and (members is None or o.exchange_id in members))

    def committed_capital(self, members=None, exclude=None):
        """Positions at cost + resting collateral, of `members` (None = everything)."""
        exs = self._cost if members is None else members
        return (sum(self.position_cost(ex) for ex in exs)
                + self.resting_collateral(members, exclude))

    def class_of(self, exchange_id):
        return self._class_of.get(str(exchange_id))

    def class_inventory(self, name):
        return sum(sign * self.inventory(ex) for ex, sign in self._members.get(name, {}).items())

    def orders(self, exchange_id=None, bot_id=None, open_only=True):
        return [o for o in self._orders.values()
                if (not open_only or o.is_open)
                and (exchange_id is None or o.exchange_id == str(exchange_id))
                and (bot_id is None or o.bot_id == bot_id)]

    def contract(self, exchange_id):
        ex = str(exchange_id)
        p = self._pos.get(ex, {"yes": 0.0, "no": 0.0})
        resting = [o.delta for o in self.orders(ex)]
        return {
            "exchange_id": ex,
            "class": self._class_of.get(ex),
            "yes": p["yes"], "no": p["no"], "net": p["yes"] - p["no"],
            "resting_buy_net": sum(d for d in resting if d > 0),
            "resting_sell_net": sum(d for d in resting if d < 0),
            "open_orders": len(resting),
            "limit": self._contract_limit(ex),
            "verified_at": self._verified_at.get(ex),
        }

    def to_dataframe(self):
        import pandas as pd
        exs = sorted(set(self._pos) | {o.exchange_id for o in self.orders()} | set(self._class_of))
        return pd.DataFrame([self.contract(ex) for ex in exs])

    def orders_dataframe(self, open_only=False):
        import pandas as pd
        return pd.DataFrame([asdict(o) for o in self.orders(open_only=open_only)])

    # ------------------------------------------------------------------ exposure

    def max_exposure(self, order, include_resting=True):
        """Room left under the caps for an order.

        order: an OrderRequest ("place" or "multi_leg") for a prospective order, or an
               order_id of an order already tracked (its remaining quantity is evaluated
               and it is left out of `resting`).

        Single order returns: class, limit, class_inventory, resting, direction,
        max_quantity, allowed, binding ("class" | "contract" | "national" |
        "capital_class"), national
        (E, resting, limit, delta of the NATIONAL cap, or None when it is not set). Multi-leg returns legs, buckets, max_scale
        (largest multiple of all legs that fits) and allowed. The legs are evaluated
        together, so a hedged pair inside one class nets out.
        """
        exclude = None
        if isinstance(order, OrderRequest):
            if order.op == "place":
                p = order.params
                legs = [(str(p["exchange_id"]), p["side"], p["action"], float(p["quantity"]))]
                prices = [p.get("price")]
            elif order.op == "multi_leg":
                legs = [(str(l["exchange_id"]), l["side"], l["action"], float(l["quantity"]))
                        for l in order.params["legs"]]
                prices = [l.get("price") for l in order.params["legs"]]
            else:
                raise ValueError(f"max_exposure needs a place / multi_leg request, not {order.op}")
            multi = order.op == "multi_leg"
        else:
            rec = self._orders.get(str(order))
            if rec is None:
                raise KeyError(f"unknown order {order}")
            legs = [(rec.exchange_id, rec.side, rec.action, rec.remaining)]
            prices = [rec.price]
            exclude, multi = rec.order_id, False

        buckets = self._evaluate(legs, exclude, include_resting)
        buckets += self._capital_buckets(legs, prices, exclude)
        scale = min((b["max_scale"] for b in buckets), default=UNLIMITED)

        if multi:
            return {"legs": [{"exchange_id": ex, "side": s, "action": a, "quantity": q}
                             for ex, s, a, q in legs],
                    "buckets": buckets, "max_scale": scale, "allowed": scale >= 1 - 1e-9}

        ex, side, action, qty = legs[0]
        cls = next(b for b in buckets if b["kind"] == "class")
        binding = min(buckets, key=lambda b: b["max_scale"])
        max_qty = round(scale * qty, 9) if qty > 0 else (UNLIMITED if scale == UNLIMITED else 0.0)
        return {
            "class": cls["name"],
            "limit": cls["limit"],
            "class_inventory": cls["inventory"],
            "resting": cls["resting"],
            "direction": cls["direction"],
            "max_quantity": max_qty,
            "allowed": qty <= max_qty + 1e-9,
            "binding": binding["kind"],
            "national": next(({"exposure": b["inventory"], "resting": b["resting"],
                               "limit": b["limit"], "delta": b["delta"]}
                              for b in buckets if b["kind"] == "national"), None),
        }

    def _evaluate(self, legs, exclude, include_resting):
        """Each cap ("bucket") the legs touch, with the largest multiple of the legs that
        keeps abs(base + k * delta) <= limit, where base is inventory plus resting orders
        pushing the same way (worst case)."""
        buckets = {}
        for ex, side, action, qty in legs:
            d = order_sign(side, action) * qty
            cls = self._class_of.get(ex)
            if cls is not None:
                key = ("class", cls)
                buckets.setdefault(key, {"members": self._members[cls],
                                         "limit": self._limit_for(cls), "delta": 0.0})
                buckets[key]["delta"] += self._members[cls][ex] * d
                if ex in self.limits or self._members[cls][ex] == 0:
                    # explicit per-contract cap, or a sign-0 member capped on its own
                    ckey = ("contract", ex)
                    buckets.setdefault(ckey, {"members": {ex: 1},
                                              "limit": self.limits.get(ex, self._limit_for(cls)),
                                              "delta": 0.0})
                    buckets[ckey]["delta"] += d
            else:  # unclassed contract is its own class
                key = ("class", ex)
                buckets.setdefault(key, {"members": {ex: 1},
                                         "limit": self._limit_for(ex), "delta": 0.0})
                buckets[key]["delta"] += d

        out = []
        for (kind, name), b in buckets.items():
            members, limit, delta = b["members"], b["limit"], b["delta"]
            inv = sum(s * self.inventory(ex) for ex, s in members.items())
            resting = 0.0
            if include_resting and delta != 0:
                for o in self._orders.values():
                    if o.is_open and o.order_id != exclude and o.exchange_id in members:
                        r = members[o.exchange_id] * o.delta
                        if r * delta > 0:  # only orders pushing the same way
                            resting += r
            out.append(_bucket(kind, name, limit, inv, resting, delta))
        national = self._national_bucket(legs, exclude, include_resting)
        if national is not None:
            out.append(national)
        return out

    def _national_bucket(self, legs, exclude, include_resting):
        """abs(E + resting + sum beta * signed qty) <= limits["NATIONAL"]; None if no cap.
        Same worst case as the classes: resting orders pushing E the same way count."""
        limit = self.limits.get(NATIONAL)
        if limit is None:
            return None
        if self.factor is None:
            if not self._warned_no_factor:
                self._warned_no_factor = True
                log.warning("NATIONAL limit set but no factor model attached; cap not applied")
            return None
        beta = self.factor.beta
        delta = sum(beta(ex) * order_sign(side, action) * qty for ex, side, action, qty in legs)
        e = national_exposure(self, self.factor, include_resting=False)
        resting = 0.0
        if include_resting and delta != 0:
            for o in self._orders.values():
                if o.is_open and o.order_id != exclude:
                    r = beta(o.exchange_id) * o.delta
                    if r * delta > 0:
                        resting += r
        return _bucket("national", NATIONAL, limit, e, resting, delta)

    def _capital_buckets(self, legs, prices, exclude):
        """Per class: committed capital + k * capital of the legs <= class capital cap."""
        if self.capital_caps is None:
            return []
        buckets = {}
        for (ex, side, action, qty), price in zip(legs, prices):
            cls = self._class_of.get(ex)
            members = self._members[cls] if cls is not None else {ex: 1}
            b = buckets.setdefault(cls if cls is not None else ex,
                                   {"members": members, "capital": 0.0, "called": False})
            b["capital"] += order_capital(side, action, qty, price, self.shares(ex, side))
            b["called"] = b["called"] or ex in self.called
        out = []
        for name, b in buckets.items():
            cap = self.capital_caps["called" if b["called"] else
                                    "control" if self._is_control(b["members"]) else "default"]
            used = self.committed_capital(b["members"], exclude)
            out.append(_bucket("capital_class", name, cap, used, 0.0, b["capital"]))
        return out

    def _is_control(self, members):
        if self.factor is None:
            return False
        races = (self.factor.race_of(ex) for ex in members)
        return any(r is not None and str(r[0]).endswith("_control") for r in races)

    def _limit_for(self, key):
        lim = self.limits.get(key, self.default_limit)
        return UNLIMITED if lim is None else lim

    def _contract_limit(self, ex):
        cls = self._class_of.get(ex)
        return self._limit_for(cls if cls is not None else ex)

    # ------------------------------------------------------------------ pricing

    def reservation_price(self, exchange_id, spread=None):
        """Inventory-adjusted fair value to quote around: r_i = p_i - gamma * (C q)_i.

        p_i = fv_prob from the factor model. C from the House simulation when it covers
        this contract and every contract held ("simulation"), else the factor model
        r_i = p_i - gamma * (beta_i E sigma_N^2 + q_i v_i) ("factor").
        bid / ask = r -+ spread / 2, clipped; spread defaults to config quote_spread
        (constant until TICKET-023). gamma: the model's, else derived from this contract's
        cap. Returns a factor_exposure.Reservation, or None without a model or an fv.
        """
        if self.factor is None:
            return None
        ex = str(exchange_id)
        p = self.factor.prob(ex)
        if p is None:
            return None
        cfg = self.factor.config
        gamma = self.factor.gamma_for(self._contract_limit(ex))
        positions = self.net_positions()
        sim = self.factor.sim
        if sim is not None and sim.covers(ex) and all(sim.covers(j) for j in positions):
            shared, idio = simulation_penalties(ex, positions, sim, gamma)
            method = "simulation"
        else:
            e = national_exposure(positions, self.factor, include_resting=False)
            shared, idio = factor_penalties(p, self.factor.beta(ex), positions.get(ex, 0.0), e,
                                            self.factor.sigma_n, gamma, cfg["v_floor"],
                                            self.factor.same_race(ex, positions))
            method = "factor"
        r = p - shared - idio
        bid, ask = quotes(r, cfg["quote_spread"] if spread is None else spread, cfg["clip"])
        return Reservation(r, p, shared, idio, method, bid, ask, gamma)

    def _log_national(self, why):
        if self.factor is None:
            return
        try:
            log.info("national exposure E = %+.3f $/pt toward D (%s)",
                     national_exposure(self, self.factor, include_resting=False), why)
        except Exception as e:
            log.warning("national exposure not computed (%s): %s", why, e)

    # ------------------------------------------------------------------ executor reports

    def add_pending(self, request):
        """Count a place request as a resting order until the exchange answers for it."""
        p = request.params
        self._orders[PENDING + request.request_id] = OrderRecord(
            PENDING + request.request_id, str(p["exchange_id"]), str(p["side"]).lower(),
            str(p["action"]).lower(), float(p["quantity"]), p.get("price"), request.bot_id)

    def on_report(self, report):
        kind, req = report.kind, report.request
        if (kind == "rejected" and req is not None and req.op == "place"
                and getattr(report.error, "uncertain", False)
                and PENDING + req.request_id in self._orders):
            rec = self._orders[PENDING + req.request_id]
            rec.uncertain_until = time.time() + UNCERTAIN_TTL
            log.warning("order outcome unknown (%s): %s %s %s on %s kept as pending for "
                        "%.0f s; syncing", report.error.code, rec.action, rec.quantity,
                        rec.side, rec.exchange_id, UNCERTAIN_TTL)
            self.request_sync()
            self.save()
            return
        if kind == "unowned_fill":
            self._apply_early_fill(report.order_id, report.data or {})
            self.save()
            return
        pend = None
        if req is not None and kind in ("accepted", "rejected"):
            pend = self._orders.pop(PENDING + req.request_id, None)
        if kind == "accepted" and req is not None:
            if req.op == "place":
                self._record_order(report.order_id, req.params, req.bot_id, report.data)
                rec = self._orders.get(str(report.order_id))
                if pend is not None and pend.filled and rec is not None:
                    rec.filled = max(rec.filled, pend.filled)   # fills booked early
                    if rec.remaining <= 0:
                        rec.status = "filled"
            elif req.op == "multi_leg":
                ids = [oid for oid, _ in _order_ids_in(report.data)]
                legs = req.params["legs"]
                if len(ids) == len(legs):
                    for oid, leg in zip(ids, legs):
                        self._record_order(oid, leg, req.bot_id, None)
                else:
                    log.info("multi-leg reply had %d ids for %d legs; syncing", len(ids), len(legs))
                    self.request_sync()
            elif req.op == "cancel":
                rec = self._orders.get(str(req.params["order_id"]))
                if rec:
                    rec.status = "cancelled"
            elif req.op == "cancel_all":
                ex = req.params.get("exchange_id")
                errors = isinstance(report.data, dict) and report.data.get("errors")
                if ex is not None and not errors:
                    # one exchange, all cancelled: no REST sync needed (TICKET-025 budget)
                    for o in self.orders(ex):
                        if not o.order_id.startswith(PENDING):
                            o.status = "cancelled"
                else:
                    self.request_sync()
        elif kind == "fill":
            key = _fill_key(report.order_id, report.data or {})
            if key in self._early_fills:
                self._early_fills.discard(key)   # position already booked (TICKET-061)
            else:
                self._apply_fill(report.order_id, report.data or {})
        elif kind in ("order_update", "reconciled"):
            data = report.data or {}
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                data = data["data"]
            self._update_order(report.order_id, data, verified=(kind == "reconciled"))
        elif kind in ("settlement", "refund"):
            self.request_sync()
        self.save()

    def _record_order(self, order_id, params, bot_id, reply):
        if order_id is None:
            self.request_sync()
            return
        oid = str(order_id)
        rec = self._orders.get(oid)
        if rec is None:
            rec = OrderRecord(oid, str(params["exchange_id"]), str(params["side"]).lower(),
                              str(params["action"]).lower(), float(params["quantity"]),
                              params.get("price"), bot_id)
            self._orders[oid] = rec
        if isinstance(reply, dict) and reply.get("open") is False:
            rec.status = "done"  # filled or killed at once; fills still arrive by websocket

    def _apply_early_fill(self, order_id, item):
        """A fill for an order whose reply has not arrived: book it against the oldest
        pending order on the same exchange, if all of them there share side and action.
        Otherwise leave it to the executor's buffer and the next REST sync.
        Websocket fills carry no side and a positive quantity even for NO (seen live on
        2026-10-01), so the side comes from the pending order, not from the fill."""
        qty = row_field(item, "quantity", FILL_FIELDS, numeric=True)
        ex = item.get("exchangeId", item.get("exchange_id"))
        if qty is None or ex is None:
            return
        side = str(item.get("side") or "").lower()
        pend = [r for r in self._orders.values()
                if r.order_id.startswith(PENDING) and r.exchange_id == str(ex)
                and (not side or r.side == side) and r.remaining > 0]
        if not pend or len({(r.side, r.action) for r in pend}) > 1:
            log.info("early fill on %s for unknown order %s: no single pending match; "
                     "waiting for the reply", ex, order_id)
            return
        rec = min(pend, key=lambda r: r.created_at)
        key = _fill_key(order_id, item)
        if key in self._early_fills:
            return
        self._early_fills.add(key)
        log.info("early fill on %s (order %s) booked against %s before its reply",
                 ex, order_id, rec.order_id)
        self._apply_fill(rec.order_id, dict(item, action=item.get("action") or rec.action))

    def _apply_fill(self, order_id, item):
        fid = row_field(item, "id", FILL_FIELDS)
        if fid is not None:
            key = (str(order_id), str(fid))
            if key in self._seen_fill_set:
                return
            if len(self._seen_fills) == self._seen_fills.maxlen:
                self._seen_fill_set.discard(self._seen_fills[0])
            self._seen_fills.append(key)
            self._seen_fill_set.add(key)

        rec = self._orders.get(str(order_id)) if order_id is not None else None
        qty = row_field(item, "quantity", FILL_FIELDS, numeric=True)
        qty = None if qty is None else float(qty)
        # Docs: Fill.quantity is negative for NO. The direction comes from `action`,
        # so use the magnitude, and the sign only when nothing else names the side.
        sign_side = "no" if qty is not None and qty < 0 else ""
        side = str(item.get("side") or (rec.side if rec else "") or sign_side).lower()
        action = str(item.get("action") or (rec.action if rec else "")).lower()
        ex = item.get("exchangeId", item.get("exchange_id")) or (rec.exchange_id if rec else None)
        qty = abs(qty) if qty is not None else None
        if not ex or side not in ("yes", "no") or action not in ("buy", "sell") or qty is None:
            log.info("fill for unknown order %s; syncing from REST", order_id)
            self.request_sync()
            return

        p = self._pos.setdefault(str(ex), {"yes": 0.0, "no": 0.0})
        price = row_field(item, "price", FILL_FIELDS, numeric=True)   # the fill's own price
        price = wire_price(price, side)                             # NO fills: per NO share
        if price is None:
            price = rec.price if rec else None                      # else our limit
        self._apply_cost(str(ex), side, action, qty, price)
        p[side] += qty if action == "buy" else -qty
        if rec:
            rec.filled += qty
            if rec.remaining <= 0:
                rec.status = "filled"
        if self._syncing:
            self._dirty_during_sync = True
        self._log_national(f"fill on {ex}")
        self._maybe_write_csv()

    def _apply_cost(self, ex, side, action, qty, price):
        """Buys add qty x the YES-denominated fill price (NO: 1 - price); sells remove cost
        in proportion to the shares sold and book proceeds - cost removed as realized."""
        c = self._cost.setdefault(ex, {"yes": 0.0, "no": 0.0})
        if action == "buy":
            c[side] += order_capital(side, "buy", qty, price)
            return
        held = self.shares(ex, side)
        sold = min(qty, held) if held > 0 else 0.0
        removed = c[side] * sold / held if held > 0 else 0.0
        c[side] -= removed
        if price is None:
            log.info("sell fill on %s without a price: realized P&L not booked", ex)
            return
        per_share = price if side == "yes" else 1 - price
        self._realized[ex] = self._realized.get(ex, 0.0) + sold * per_share - removed

    def _update_order(self, order_id, item, verified=False):
        if order_id is None:
            return
        rec = self._orders.get(str(order_id))
        if rec is None:
            self.request_sync()
            return
        status = item.get("status")
        filled = _num(item, "filledQuantity", "quantityFilled", "quantityTraded", "filled")
        remaining = _num(item, "remainingQuantity", "quantityRemaining", "remaining")
        if filled is not None:
            rec.filled = max(rec.filled, filled)
        elif remaining is not None:
            rec.filled = max(rec.filled, rec.quantity - remaining)
        if status:
            status = str(status).lower()
            rec.status = "open" if status in ("open", "partial", "partially_filled", "resting") else status
        if item.get("open") is False and rec.status == "open":
            rec.status = "closed"
        if verified:
            rec.verified, rec.verified_at = True, time.time()

    # ------------------------------------------------------------------ REST sync

    def request_sync(self, urgent=False, reason="event"):
        """Ask for a REST sync. urgent (WebSocket reconnect / gap): as soon as possible;
        otherwise at most every event_gap s, so a busy trading period can't turn into a
        stream of syncs (TICKET-044)."""
        if urgent:
            self._urgent = True
        else:
            self._soft = True
        if urgent or self._reason in ("interval", None):
            self._reason = reason
        if self._sync_wanted is not None:
            self._sync_wanted.set()

    async def run(self, min_gap=1.0):
        """Sync now, then every sync_interval, `discrepancy_recheck` s after a sync with a
        discrepancy (once), at once on an urgent request, and at most every event_gap s
        on other requests."""
        self._sync_wanted = asyncio.Event()
        recheck = False
        while True:
            self.last_beat = time.monotonic()
            self._urgent = self._soft = False
            reason, self._reason = self._reason, "interval"
            self.sync_reasons[reason] = self.sync_reasons.get(reason, 0) + 1
            self._last_sync_mono = time.monotonic()
            try:
                found = await self.sync()
            except Exception as e:
                log.warning("inventory sync failed: %s", e)
                found = None
            self.discrepant_syncs = self.discrepant_syncs + 1 if found else 0
            next_at = self._last_sync_mono + self.sync_interval
            if found and not recheck:     # confirm a discrepancy soon, once
                recheck = True
                next_at = self._last_sync_mono + self.discrepancy_recheck
                self._reason = "discrepancy"
            else:
                recheck = False
            while not self._urgent:
                if self._soft:
                    next_at = min(next_at, self._last_sync_mono + self.event_gap)
                left = next_at - time.monotonic()
                if left <= 0:
                    break
                try:
                    await asyncio.wait_for(self._sync_wanted.wait(), left)
                except asyncio.TimeoutError:
                    pass
                self._sync_wanted.clear()
                self.last_beat = time.monotonic()
            await asyncio.sleep(min_gap)  # coalesce bursts of requests

    async def sync(self):
        """Replace positions and open orders with REST data. Returns the discrepancies."""
        started = time.time()
        self._syncing, self._dirty_during_sync = True, False
        try:
            pos_raw, orders_raw = await asyncio.gather(
                asyncio.to_thread(self.sm.get_positions, self.slug),
                asyncio.to_thread(self.sm.get_open_orders, tournament_id=self.tournament_id))
        finally:
            self._syncing = False

        discrepancies = []
        new_pos = _parse_positions(pos_raw)
        for ex in set(new_pos) | set(self._pos):
            local = self.inventory(ex)
            rest = new_pos.get(ex, {"yes": 0.0, "no": 0.0})
            rest_net = rest["yes"] - rest["no"]
            if abs(local - rest_net) > 1e-9:
                discrepancies.append({"type": "position", "exchange_id": ex,
                                      "local": local, "rest": rest_net})
        self._cost = self._merge_costs(new_pos, _parse_position_costs(pos_raw))
        self._pos = new_pos
        now = time.time()
        for ex in new_pos:
            self._verified_at[ex] = now

        rest_ids = set()
        for raw in orders_raw or []:
            parsed = _parse_order(raw)
            if parsed is None:
                continue
            oid = parsed["order_id"]
            rest_ids.add(oid)
            rec = self._orders.get(oid)
            if rec is None:
                owner = self._executor.order_owner.get(oid) if self._executor else None
                pend = self._match_pending(parsed)
                if pend is not None:
                    # the order of an in-flight / uncertain request: it replaces the pending
                    del self._orders[pend.order_id]
                    owner = owner or pend.bot_id
                    if self._executor is not None and owner:
                        self._executor._track(oid, owner, True)
                rec = OrderRecord(**parsed, bot_id=owner, created_at=started)
                self._orders[oid] = rec
                d = {"type": "order_missing_locally", "order_id": oid}
                if pend is not None:
                    d["matched_pending"] = pend.order_id
                discrepancies.append(d)
            else:
                if abs(rec.filled - parsed["filled"]) > 1e-9:
                    discrepancies.append({"type": "order_filled", "order_id": oid,
                                          "local": rec.filled, "rest": parsed["filled"]})
                rec.filled, rec.quantity = parsed["filled"], parsed["quantity"]
                rec.status = "open"
            rec.verified, rec.verified_at = True, now

        for oid in [o for o in self._orders if o.startswith(PENDING)]:
            rec = self._orders[oid]
            until = getattr(rec, "uncertain_until", None)
            if (until is not None and now > until) or now - rec.created_at > PENDING_MAX_AGE:
                del self._orders[oid]
                discrepancies.append({"type": "pending_expired", "order_id": oid})
        for rec in self._orders.values():
            # Orders created after this sync began may not be in the snapshot yet; pending
            # records wait for their reply (TICKET-059).
            if rec.order_id.startswith(PENDING):
                continue
            if rec.is_open and rec.order_id not in rest_ids and rec.created_at < started:
                rec.status = "closed"
                discrepancies.append({"type": "order_not_open_on_rest", "order_id": rec.order_id})

        self.last_sync_at = now
        self.synced_this_run = True
        self.last_discrepancies = discrepancies
        for d in discrepancies:
            log.info("inventory discrepancy: %s", d)
        self._log_national("sync")
        if self._dirty_during_sync:
            # a fill landed mid-sync; the snapshot may predate it (soft: under heavy
            # trading this would otherwise chain syncs back to back)
            self.request_sync(reason="fill_during_sync")
        self._maybe_write_csv(force=True)
        self.save()
        return discrepancies

    def _match_pending(self, parsed):
        """The oldest pending record with the same exchange, side, action, quantity and
        limit as a REST order we don't know, or None."""
        best = None
        for rec in self._orders.values():
            if (rec.order_id.startswith(PENDING) and rec.exchange_id == parsed["exchange_id"]
                    and rec.side == parsed["side"] and rec.action == parsed["action"]
                    and abs(rec.quantity - parsed["quantity"]) < 1e-9
                    and rec.price is not None and parsed["price"] is not None
                    and abs(rec.price - float(parsed["price"])) < 1e-9
                    and (best is None or rec.created_at < best.created_at)):
                best = rec
        return best

    def _merge_costs(self, new_pos, rest_costs):
        """Cost per side: REST if it says, else our average cost x new shares, else the
        worst case unknown_cost_per_share."""
        out = {}
        for ex, sides in new_pos.items():
            out[ex] = {}
            for side, q in sides.items():
                rest = rest_costs.get((ex, side))
                held = self.shares(ex, side)
                local = self._cost.get(ex, {}).get(side)
                if rest is not None:
                    out[ex][side] = rest
                elif local is not None and held > 0:
                    out[ex][side] = local / held * q
                else:
                    out[ex][side] = q * CONFIG["unknown_cost_per_share"]
                    if q > 0:
                        log.warning("cost of %s %s unknown; counted at %s per share", ex, side,
                                    CONFIG["unknown_cost_per_share"])
        return out

    # ------------------------------------------------------------------ disk state

    def save(self):
        """Write the state to state_path (atomically: temp file, then rename)."""
        if self.state_path is None:
            return
        state = {
            "version": STATE_VERSION,
            "saved_at": time.time(),
            "positions": self._pos,
            "costs": self._cost,
            "realized": self._realized,
            "verified_at": self._verified_at,
            "orders": [asdict(o) for o in self._orders.values()],
            "classes": self._members,
            "limits": self.limits,
            "last_sync_at": self.last_sync_at,
            "seen_fills": list(self._seen_fills),
        }
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as f:
                pickle.dump(state, f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, self.state_path)
        except Exception as e:
            log.warning("could not write %s: %s", self.state_path, e)

    def load(self):
        """Replace the state with the one in state_path. Only load files this class wrote:
        unpickling runs code. Returns False (state untouched) if it can't be read."""
        try:
            with open(self.state_path, "rb") as f:
                state = pickle.load(f)
            if state.get("version") != STATE_VERSION:
                raise ValueError(f"unknown state version {state.get('version')}")
            orders = {o["order_id"]: OrderRecord(**o) for o in state["orders"]}
        except Exception as e:
            log.warning("could not load %s, starting empty: %s", self.state_path, e)
            return False
        self._pos = state["positions"]
        self._cost = state.get("costs", {})
        self._realized = state.get("realized", {})
        self._verified_at = state["verified_at"]
        self._orders = orders
        self._members, self._class_of = {}, {}
        for name, members in state["classes"].items():
            self.assign_class(name, members)
        self.limits = state["limits"]
        self.last_sync_at = state["last_sync_at"]
        self._seen_fills.clear()
        self._seen_fills.extend(tuple(k) for k in state["seen_fills"])
        self._seen_fill_set = set(self._seen_fills)
        return True

    def _maybe_write_csv(self, force=False):
        if not self.csv_path:
            return
        now = time.monotonic()
        if not force and now - self._last_csv < 1.0:
            return
        self._last_csv = now
        try:
            self.to_dataframe().to_csv(self.csv_path, index=False)
        except Exception as e:
            log.warning("could not write %s: %s", self.csv_path, e)


def _bucket(kind, name, limit, inv, resting, delta):
    """Cap bucket with max_scale = largest k keeping abs(inv + resting + k * delta) <= limit."""
    base = inv + resting
    if delta == 0 or limit == UNLIMITED:
        k = UNLIMITED
    elif delta > 0:
        k = max((limit - base) / delta, 0.0)
    else:
        k = max((limit + base) / -delta, 0.0)
    return {"kind": kind, "name": name, "limit": limit, "inventory": inv,
            "resting": resting, "delta": delta,
            "direction": (delta > 0) - (delta < 0), "max_scale": k}


# ---------------------------------------------------------------------- parsing
# Positions / orders schemas aren't documented: these accept the common field names.
# Fix them once real payloads have been seen.

def _num(d, *keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _fill_key(order_id, item):
    """Identity of a websocket fill: its id, else order + time + quantity + price."""
    fid = row_field(item, "id", FILL_FIELDS)
    if fid is not None:
        return (str(order_id), str(fid))
    return (str(order_id), str(item.get("executedAt")),
            str(row_field(item, "quantity", FILL_FIELDS)), str(row_field(item, "price", FILL_FIELDS)))


def _parse_positions(resp):
    """Docs: {positions: [{exchangeId, quantity (+YES / -NO), ...}], summary}."""
    out = {}
    for row in position_rows(resp):
        ex = row_field(row, "exchange_id")
        if ex is None:
            continue
        p = out.setdefault(str(ex), {"yes": 0.0, "no": 0.0})
        yes = _num(row, "yesShares", "yesQuantity", "sharesYes")
        no = _num(row, "noShares", "noQuantity", "sharesNo")
        if yes is not None or no is not None:
            p["yes"] += yes or 0.0
            p["no"] += no or 0.0
            continue
        side, qty = position_side_qty(row)
        p[side] += qty
    return out


def _parse_position_costs(resp):
    """{(exchange_id, side): $ paid} for the rows that report a cost (lots / costBasis /
    avgCost, supermarket_client.position_costs_by_side)."""
    out = {}
    for row in position_rows(resp):
        ex = row_field(row, "exchange_id")
        costs = position_costs_by_side(row)
        if ex is None or costs is None:
            continue
        for side, cost in costs.items():
            out[(str(ex), side)] = out.get((str(ex), side), 0.0) + cost
    return out


def _yes_limit(price, side):
    """Order.priceLimit as a YES price (a NO order's limit is per NO share, TICKET-056)."""
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return price
    return wire_price(price, side)


def _parse_order(raw):
    if not isinstance(raw, dict):
        return None
    oid = _item_order_id(raw, allow_id=True)
    ex = raw.get("exchangeId", raw.get("exchange_id"))
    side, action = raw.get("side"), raw.get("action")
    qty = _num(raw, "quantity", "originalQuantity", "size")
    if oid is None or ex is None or side is None or action is None or qty is None:
        log.warning("unparseable order from REST: %s", raw)
        return None
    filled = _num(raw, "filledQuantity", "quantityFilled", "quantityTraded", "filled")
    if filled is None:
        remaining = _num(raw, "remainingQuantity", "quantityRemaining", "remaining")
        filled = qty - remaining if remaining is not None else 0.0
    return {"order_id": oid, "exchange_id": str(ex), "side": str(side).lower(),
            "action": str(action).lower(), "quantity": qty,
            "price": _yes_limit(raw.get("priceLimit", raw.get("price")), side),
            "filled": filled}
