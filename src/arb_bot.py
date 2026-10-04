"""Race arbitrage bot (TICKET-066; skeleton from TICKET-004).

At most one party wins a race, so its markets (D, R, sometimes I) are mutually exclusive.
When the YES bids of a race sum above 1, buying NO on every market at those bids costs
n - Σbid and pays at least n - 1: a locked-in profit of Σbid - 1 per unit (one share of
every leg), whoever wins and with no assumption about third parties. The reverse (asks
summing below 1, buy YES everywhere) needs the race to be exhaustive and is not traded.

Rate budget (100 requests / 60 s per key, shared, RateLimiter):
    detection     0 requests: reads the SigBooks cache the fair-value loop refreshes;
                  races near a violation get book-refresh priority (book_boost)
    confirmation  one GET /exchanges/{id}/orderbook per leg (books pool): real bid + size
    order         one POST /orders/multi-leg (books pool), all legs atomically
    leftovers     one DELETE per leg still resting (cancel pool)
    at most CONFIG["arb"]["max_attempts_per_window"] attempts per window, only when the
    books pool still has room for the attempt plus the books order_reserve.

Capital: own budget (budget_share of the starting balance), kept apart from the stage /
schedule cap of the other bots: CapitalManager.excluded and the reserved() shares, which
the fair-value, deleverage and rotation bots don't sell. The pairs are in a JSON ledger.
When free cash alone cuts a confirmed race, the shortfall is a rotation demand (TICKET-069)
at gain edge / cost per unit.
Orders only where the go-live stage lists "arb" (stage 2 and 3).

The relationship-violation channel stays subscribed: no ALL relationship exists in the
tournament (GET /relationships empty on 2026-10-03), so its events are only logged
(TICKET-002: payload format unknown).
"""
import asyncio
import json
import logging
import math
import os
import time
from collections import deque
from pathlib import Path

from capital import order_capital
from config import CONFIG
from executor import OrderRequest
from rate_limiter import BOOKS
from strategy_bot import StrategyBot

log = logging.getLogger("supermarket.arb")

ROOT = Path(__file__).resolve().parents[1]
VIOLATION_EVENT = None   # TODO TICKET-002: event name not verified ("violation" in the docs table)


def top_bid(book):
    """(best YES bid, quantity at it) from a GET /exchanges/{id}/orderbook reply."""
    book = book.get("data", book) if isinstance(book, dict) else {}
    best, qty = None, 0.0
    for lvl in book.get("bids") or []:
        try:
            p, q = float(lvl["price"]), float(lvl.get("quantity") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if q <= 0:
            continue
        if best is None or p > best + 1e-9:
            best, qty = p, q
        elif abs(p - best) <= 1e-9:
            qty += q
    return best, qty


def leg_results(data, n):
    """Per leg, in order: {order_id, open, filled} from a multi-leg reply, or None when
    the reply doesn't show n legs. filled is None when the reply has no fill count."""
    items = None
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        rows = sorted(data["results"], key=lambda r: r.get("index", 0) if isinstance(r, dict) else 0)
        items = [r.get("data", r) if isinstance(r, dict) else None for r in rows]
    elif isinstance(data, list):
        items = data
    if not items or len(items) != n:
        return None
    out = []
    for it in items:
        if not isinstance(it, dict):
            return None
        traded = it.get("quantityTraded")
        out.append({"order_id": None if it.get("orderId") is None else str(it["orderId"]),
                    "open": it.get("open"),
                    "filled": abs(float(traded)) if isinstance(traded, (int, float)) else None})
    return out


class RelationshipArbBot(StrategyBot):
    wants = frozenset({"violation"})

    def __init__(self, executor, inventory, capital, tournament_id=None, bot_id="arb",
                 limiter=None, books=None, groups=None, client=None, cfg=None,
                 ledger_path="default", **kw):
        super().__init__(bot_id, executor, inventory, capital, limiter, **kw)
        self.tournament_id = tournament_id
        self.cfg = dict(CONFIG["arb"], **(cfg or {}))
        self.books = books
        self.sm = client
        self.groups = {}              # race -> [exchange ids]
        self.race_of = {}             # exchange id -> race
        self.set_groups(groups or {})
        self.seen = 0
        self.attempts = deque()       # times of the attempts in the current window
        self.cooldown = {}            # race -> time before which it is not retried
        self.stats = {"candidates": 0, "attempts": 0, "fired": 0, "units": 0.0,
                      "locked_profit": 0.0, "unmatched_legs": 0}
        if ledger_path == "default":
            ledger_path = ROOT / self.cfg["ledger_path"]
        self.ledger_path = Path(ledger_path) if ledger_path else None
        self.pairs = self._load()     # [{race, legs: [{exchange_id, price}], units, cost, edge, t}]

    def set_groups(self, groups):
        self.groups = {r: [str(e) for e in exs] for r, exs in groups.items()}
        self.race_of = {e: r for r, exs in self.groups.items() for e in exs}

    def subscribe(self, feed):
        """Join the tournament-scoped violation channel on the shared RealtimeFeed."""
        feed.subscribe_violations(self.tournament_id)

    def attach_books(self, books):
        """Use `books` and give races near a violation refresh priority there."""
        self.books = books
        inner = books.priority

        def priority(e):
            pos, orders, edge = inner(e) if inner is not None else (0.0, 0, None)
            boost = self.book_boost(e)
            if boost is not None:
                edge = max(abs(edge or 0.0), boost)
            return pos, orders, edge
        books.priority = priority

    # ---- ledger

    def _load(self):
        if self.ledger_path is None or not self.ledger_path.exists():
            return []
        try:
            return json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("arb ledger %s not readable (%s); starting empty", self.ledger_path, e)
            return []

    def _save(self):
        if self.ledger_path is None:
            return
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ledger_path.with_name(self.ledger_path.name + ".tmp")
        tmp.write_text(json.dumps(self.pairs, indent=1), encoding="utf-8")
        os.replace(tmp, self.ledger_path)

    def prune(self, now=None):
        """Drop the pairs whose NO shares are all gone (settled or sold by hand); a new
        pair is kept prune_after s, while its WebSocket fills reach the inventory."""
        now = self.clock() if now is None else now
        keep = [p for p in self.pairs if now - p["t"] < self.cfg["prune_after"]
                or any(self.inv.shares(l["exchange_id"], "no") > 0 for l in p["legs"])]
        if len(keep) != len(self.pairs):
            log.info("arb: %d pair record(s) closed", len(self.pairs) - len(keep))
            self.pairs = keep
            self._save()

    def reserved(self, exchange_id, side):
        """Shares of (exchange, side) held for open arb pairs (never more than held)."""
        if side != "no":
            return 0.0
        e = str(exchange_id)
        units = sum(p["units"] for p in self.pairs
                    if any(l["exchange_id"] == e for l in p["legs"]))
        return min(units, max(self.inv.shares(e, "no"), 0.0)) if units else 0.0

    def committed(self):
        return sum(p["cost"] for p in self.pairs)

    def budget(self):
        return self.cfg["budget_share"] * self.cap.cfg["starting_balance"]

    def room(self):
        return max(self.budget() - self.committed(), 0.0)

    # ---- detection (no requests)

    def quotes(self, race, now):
        """[(exchange id, cached bid)] for the legs of `race` with a fresh bid."""
        out = []
        for e in self.groups.get(race, []):
            bid, _ = self.books.get(e)
            at = self.books.refreshed_at.get(e)
            if bid is None or at is None or now - at > self.cfg["max_quote_age"]:
                continue
            out.append((e, bid))
        return out

    def scan(self, now=None):
        """[(edge, race, [(exchange id, bid)])] of the races whose fresh cached bids sum
        to at least 1 + min_edge, best first."""
        now = self.clock() if now is None else now
        out = []
        for race in self.groups:
            legs = self.quotes(race, now)
            if len(legs) < 2:
                continue
            edge = sum(b for _, b in legs) - 1
            if edge >= self.cfg["min_edge"] - 1e-9:
                out.append((edge, race, legs))
        out.sort(key=lambda t: (-t[0], t[1]))
        return out

    def book_boost(self, e):
        """Refresh priority (as an edge) for a market whose race's cached bids are within
        min_edge of a violation, so both legs are refreshed in the same pass."""
        race = self.race_of.get(str(e))
        if race is None or self.books is None:
            return None
        bids = [self.books.get(x)[0] for x in self.groups[race]]
        bids = [b for b in bids if b is not None]
        if len(bids) < 2 or sum(bids) - 1 < -self.cfg["min_edge"] - 1e-9:
            return None
        return self.cfg["min_edge"]

    # ---- budget

    def attempts_left(self, now):
        while self.attempts and now - self.attempts[0] > self.cfg["window_seconds"]:
            self.attempts.popleft()
        return self.cfg["max_attempts_per_window"] - len(self.attempts)

    def requests_fit(self, n_legs):
        """The books pool has room for the orderbooks + the order + the order reserve."""
        if self.limiter is None:
            return True
        need = n_legs + 1 + CONFIG["books"]["order_reserve"]
        return self.limiter.available(BOOKS) >= need

    # ---- sizing

    def size_legs(self, legs, now=None, key=None):
        """The multi-leg OrderRequest scaled to fit max_exposure, free cash and the arb
        budget, or None if not even one unit of every leg fits. With `key`, the capital
        free cash alone kept out is registered as a rotation demand (TICKET-069)."""
        req = OrderRequest.multi_leg(self.bot_id, legs, self.tournament_id)
        scale = min(self.inv.max_exposure(req)["max_scale"], 1.0)
        need = sum(order_capital(l["side"], l["action"], l["quantity"], l.get("price"),
                                 self.inv.shares(l["exchange_id"], l["side"])) for l in legs)
        if need > 0:
            spend = self.cap.spendable(demand=True)     # may use cash held back for demands
            spend = spend if spend is not None else 0.0
            wanted = min(need * scale, self.room())     # what the other limits allow
            if key is not None:
                n, total = len(legs), sum(l["price"] for l in legs)
                gain = (total - 1) / (n - total) if n > total else 0.0
                self.cap.demand(key, gain, wanted - spend, now,
                                ttl=self.cfg["cooldown_seconds"] + 15.0)
            scale = min(scale, min(spend, self.room()) / need)
        sized = [dict(l, quantity=int(math.floor(l["quantity"] * scale + 1e-9))) for l in legs]
        if any(l["quantity"] < 1 for l in sized):
            return None
        req.params["legs"] = sized
        return req

    # ---- confirmation (one orderbook request per leg)

    async def confirm(self, legs):
        """[(exchange id, live best bid, size at it)] or None if a book can't be read."""
        out = []
        for e, _ in legs:
            try:
                book = await asyncio.to_thread(self.sm.get_orderbook, e)
            except Exception as err:
                log.warning("arb: orderbook of %s failed: %s", e, err)
                return None
            bid, qty = top_bid(book)
            if bid is None:
                return None
            out.append((e, bid, qty))
        return out

    # ---- loop

    def _drain_violations(self):
        while not self.events.empty():
            ev = self.events.get_nowait()
            self.seen += 1
            log.info("violation %s on %s not traded (format unverified, TICKET-002): %.300s",
                     ev.event, ev.topic, ev.payload)

    async def step(self, now=None):
        self._drain_violations()
        if self.books is None or not self.groups:
            return []
        if self.ramp is not None and not self.ramp.allows(self.bot_id):
            return []                       # no orderbook requests either below stage 2
        now = self.clock() if now is None else now
        self.prune(now)
        for edge, race, legs in self.scan(now):
            if self.cooldown.get(race, 0.0) > now:
                continue
            self.stats["candidates"] += 1
            log.info("ARB candidate %s: bids %s, edge %.3f", race,
                     " + ".join(f"{e}@{b:g}" for e, b in legs), edge)
            if self.attempts_left(now) <= 0 or not self.requests_fit(len(legs)):
                log.info("arb: no request budget for %s this window", race)
                return []
            if self.room() < 1.0:
                log.info("arb: budget used (%.0f of %.0f)", self.committed(), self.budget())
                return []
            self.attempts.append(now)
            self.cooldown[race] = now + self.cfg["cooldown_seconds"]
            self.stats["attempts"] += 1
            await self.attempt(race, legs, now)
            return []                       # one attempt per step
        return []

    async def attempt(self, race, legs, now):
        live = await self.confirm(legs)
        if live is None:
            return None
        edge = sum(b for _, b, _ in live) - 1
        if edge < self.cfg["min_edge"] - 1e-9:
            log.info("ARB %s gone on the live books (edge %.3f)", race, edge)
            self.cap.clear_demand(f"arb:{race}")
            return None
        units = min(min(q for _, _, q in live), self.cfg["max_unit_qty"])
        order_legs = [{"exchange_id": e, "side": "no", "action": "buy",
                       "quantity": int(units), "price": b} for e, b, _ in live]
        req = self.size_legs(order_legs, now, key=f"arb:{race}")
        if req is None:
            log.info("ARB %s: no room under the caps", race)
            return None
        before = {e: self.inv.shares(e, "no") for e, _, _ in live}
        replies = await self.send_and_wait([req])
        rep = replies.get(req.request_id)
        if rep is None or rep.kind != "accepted":
            log.warning("ARB %s not placed: %s", race, None if rep is None else rep.error)
            return None
        sized = req.params["legs"]
        log.info("ARB fired %s: %s, edge %.3f", race,
                 ", ".join(f"buy {l['quantity']} no @ {l['price']:g} on {l['exchange_id']}"
                           for l in sized), edge)
        self.stats["fired"] += 1
        filled = await self.settle_legs(sized, rep.data, before)
        self.record(race, sized, filled, edge, now)
        return filled

    async def settle_legs(self, legs, data, before):
        """Cancel what still rests; per leg, the quantity filled."""
        res = leg_results(data, len(legs))
        cancels = [OrderRequest.cancel(self.bot_id, r["order_id"]) for r in res or []
                   if r["open"] and r["order_id"] is not None]
        if cancels:
            log.info("ARB leg unfilled: cancelling %d resting leg(s)", len(cancels))
            await self.send_and_wait(cancels)
        if res is not None and all(r["filled"] is not None for r in res):
            return [min(r["filled"], l["quantity"]) for r, l in zip(res, legs)]
        await asyncio.sleep(self.cfg["fill_wait_seconds"])   # fills come over the WebSocket
        self._take_inbox()
        return [min(max(self.inv.shares(l["exchange_id"], "no") - before[l["exchange_id"]], 0.0),
                    l["quantity"]) for l in legs]

    def record(self, race, legs, filled, edge, now):
        units = min(filled) if filled else 0.0
        extra = [(l["exchange_id"], f - units) for l, f in zip(legs, filled) if f - units > 0]
        if extra:
            self.stats["unmatched_legs"] += len(extra)
            log.warning("ARB %s: unmatched NO left as normal positions: %s", race,
                        ", ".join(f"{q:g} on {e}" for e, q in extra))
        if units <= 0:
            return
        cost = units * sum(1 - l["price"] for l in legs)
        self.pairs.append({"race": race, "units": units, "cost": cost, "edge": edge,
                           "t": now, "legs": [{"exchange_id": l["exchange_id"],
                                               "price": l["price"]} for l in legs]})
        self.stats["units"] += units
        self.stats["locked_profit"] += units * edge
        self._save()

    def summary(self, now=None):
        now = self.clock() if now is None else now
        return dict(self.stats, open_pairs=len(self.pairs), committed=self.committed(),
                    budget=self.budget(), room=self.room(),
                    attempts_left=self.attempts_left(now),
                    locked_open=sum(p["units"] * p["edge"] for p in self.pairs))

    async def run(self, interval=None):
        await super().run(self.cfg["loop_seconds"] if interval is None else interval)
