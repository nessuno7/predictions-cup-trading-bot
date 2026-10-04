"""Deleveraging and the daily liquidity check (TICKET-035).

Every deleverage_seconds: if committed capital is above the schedule's cap
(capital.cap_share), sell down with capital.deleverage_plan (converged winners first, then
the lowest remaining edge per SUSQie; resting limits at r that never cross the SIG spread;
marketable limits within 0.02 of fv only in the last 6 hours before 2026-11-03 18:00 ET).
Its own sell orders are replaced when the plan's price changes and cancelled once the
capital is back under the cap. Shares already offered by other resting sells are not
offered again.

Once a day (and at start): for each held position, how much could be sold within
liquidity_band of fv given the SIG depth (GET /exchanges/{id}/orderbook, one books-pool
request per position, spread over loops so the budget is never exceeded), the total,
and a warning if that frees less capital than the schedule needs by phase_switch.
"""
import asyncio
import logging
import math
import time

from capital import (Holding, deleverage_plan, edge_per_capital, required_by_switch,
                     schedule_phase, sellable_within)
from config import CONFIG
from executor import OrderRequest
from inventory import PENDING
from rate_limiter import BOOKS
from strategy_bot import StrategyBot

log = logging.getLogger("supermarket.deleverage")

DAY = 24 * 3600.0


def held_positions(inv, cfg=CONFIG, reserved=None, bot_id=None):
    """capital.Holding per held side: shares minus those reserved for arb pairs and those
    already offered by other bots' resting sells (`bot_id`'s own don't count)."""
    out = []
    for ex, sides in inv._pos.items():
        bid, ask = inv.book(ex) if inv.book else (None, None)
        fv = inv.fv(ex) if inv.fv else None
        res = inv.reservation_price(ex) if fv is not None else None
        r = res.r if res else fv
        mid = None if bid is None or ask is None else (bid + ask) / 2
        conv = inv.converged(ex, cfg["converged_tol"])
        for side in ("yes", "no"):
            held = sides.get(side, 0.0)
            shares = held
            if reserved is not None:      # arb pairs: own budget (TICKET-066)
                shares = max(held - reserved(ex, side), 0.0)
            if shares <= 0:
                continue
            offered = sum(o.remaining for o in inv.orders(ex)
                          if o.side == side and o.action == "sell"
                          and o.bot_id != bot_id)
            cost = inv._cost.get(ex, {}).get(side, 0.0) * shares / held
            exit_price = bid if side == "yes" else (None if ask is None else 1 - ask)
            unreal = None if exit_price is None else shares * exit_price - cost
            edge = None
            if r is not None and mid is not None:
                edge = edge_per_capital(r, mid, side)
            out.append(Holding(ex, side, max(shares - offered, 0.0), cost / shares,
                               r, fv, bid, ask, edge, conv, unreal))
    return out


def replace_sells(bot_id, mine, orders):
    """(cancels, places) turning `bot_id`'s resting orders `mine` into the SellOrders
    `orders`: one kept when its price matches and it still covers the quantity, the rest
    cancelled (pending ones are left to their reply)."""
    want = {(o.exchange_id, o.side): o for o in orders}
    cancels, keep = [], set()
    for o in mine:
        w = want.get((o.exchange_id, o.side))
        if (w is not None and o.price is not None and abs(o.price - w.price) < 1e-9
                and o.remaining >= w.quantity):
            keep.add((o.exchange_id, o.side))
        elif not o.order_id.startswith(PENDING):
            cancels.append(OrderRequest.cancel(bot_id, o.order_id))
    places = []
    for key, w in want.items():
        if key in keep or any(o.exchange_id == key[0] and o.side == key[1]
                              and o.order_id.startswith(PENDING) for o in mine):
            continue
        places.append(OrderRequest.place(bot_id, w.exchange_id, w.side, "sell",
                                         w.quantity, w.price, urgent=w.crossing))
    return cancels, places


class DeleverageBot(StrategyBot):
    def __init__(self, executor, inventory, capital, client=None, bot_id="delev",
                 limiter=None, clock=time.time, config=None, depth=200):
        super().__init__(bot_id, executor, inventory, capital, limiter, clock)
        self.sm = client
        self.cfg = dict(CONFIG, **(config or {}))
        self.depth = depth
        self.last_plan = None
        self.liquidity = None            # last completed check
        self._liq_partial = None         # {ex: (side, shares, cost/share, fv, result)}
        self._liq_due = 0.0
        self.reserved = None             # (ex, side) -> shares held for arb pairs

    # ---- holdings

    def holdings(self):
        return held_positions(self.inv, self.cfg, self.reserved, self.bot_id)

    # ---- loop

    async def step(self, now=None):
        now = self.clock() if now is None else now
        sent = []
        if schedule_phase(now, self.cfg) == "closed":
            return sent
        excess = self.cap.excess(now)
        # TICKET-058: resting buys go first; positions are sold only for the part of the
        # excess that cancelling every resting order could not free.
        resting_cancels = self.resting_cancels(excess)
        sell_excess = max(excess - self.cap.resting_collateral(), 0.0)
        orders, info = deleverage_plan(self.holdings(), sell_excess, now, self.cfg)
        self.last_plan = dict(info, excess=excess, resting_cancels=len(resting_cancels))
        if excess > 0:
            log.info("committed %.0f above the cap %.0f by %.0f: %d resting buy(s) to "
                     "cancel, %d sell order(s) planned for %.0f, %.0f freed if filled, "
                     "%.0f left", self.cap.committed(), self.cap.schedule_limit(now), excess,
                     len(resting_cancels), len(orders), sell_excess, info["freed"],
                     info["left"])
        cancels, places = replace_sells(self.bot_id, self.inv.orders(bot_id=self.bot_id),
                                        orders)
        cancels = list(resting_cancels) + cancels
        if self.limiter is not None:
            while cancels and not self.limiter.fits(cancel=len(cancels)):
                cancels.pop()
            n_books = math.ceil(len(places) / 50) + 1 if places else 0
            if places and not self.limiter.fits(cancel=len(cancels), books=n_books):
                places = []
        sent = self.send(cancels + places)
        await self.liquidity_step(now)
        return sent

    def resting_cancels(self, excess):
        """Cancels for other bots' resting buys, largest collateral first, until they free
        `excess` (orders still on their way are left to their reply)."""
        out, freed = [], 0.0
        if excess <= 0:
            return out
        buys = sorted((o for o in self.inv.orders()
                       if o.action == "buy" and o.bot_id != self.bot_id
                       and not o.order_id.startswith(PENDING)),
                      key=lambda o: -self.inv.order_collateral(o))
        for o in buys:
            if freed >= excess - 1e-9:
                break
            out.append(OrderRequest.cancel(self.bot_id, o.order_id))
            freed += self.inv.order_collateral(o)
        return out

    async def run(self, interval=None):
        await super().run(self.cfg["deleverage_seconds"] if interval is None else interval)

    # ---- liquidity check

    async def liquidity_step(self, now=None):
        """Advance the daily liquidity check by as many books as the budget allows."""
        now = self.clock() if now is None else now
        if self.sm is None:
            return None
        if self._liq_partial is None:
            if now < self._liq_due:
                return None
            self._liq_partial = {}
            self._liq_todo = [(ex, side) for ex, sides in self.inv._pos.items()
                              for side in ("yes", "no") if sides.get(side, 0.0) > 0]
            self._liq_started = now
        room = len(self._liq_todo)
        if self.limiter is not None:
            room = max(self.limiter.available(BOOKS) - CONFIG["books"]["order_reserve"] - 5, 0)
        while self._liq_todo and room > 0:
            ex, side = self._liq_todo.pop(0)
            room -= 1
            try:
                book = await asyncio.to_thread(self.sm.get_orderbook, ex, depth=self.depth)
            except Exception as e:
                log.warning("liquidity check: book of %s not read: %s", ex, e)
                continue
            book = book.get("data", book) if isinstance(book, dict) else {}
            self._liq_partial[(ex, side)] = book
        if self._liq_todo:
            return None
        report = self.liquidity_report(self._liq_partial, now)
        self._liq_partial = None
        self._liq_due = now + DAY
        return report

    def liquidity_report(self, books, now=None):
        """Per held position: shares and capital sellable within the band of fv."""
        band = self.cfg["liquidity_band"]
        rows, total_cap, total_proceeds = [], 0.0, 0.0
        for (ex, side), book in books.items():
            shares = self.inv.shares(ex, side)
            fv = self.inv.fv(ex) if self.inv.fv else None
            if shares <= 0:
                continue
            if fv is None:
                rows.append((ex, side, shares, 0.0, 0.0, 0.0, "no fv"))
                continue
            sold, proceeds = sellable_within(book, side, shares, fv, band)
            cost_ps = self.inv._cost.get(ex, {}).get(side, 0.0) / shares
            freed = sold * cost_ps
            total_cap += freed
            total_proceeds += proceeds
            rows.append((ex, side, shares, sold, freed, proceeds, ""))
        need = required_by_switch(self.cap.committed(), self.cfg)
        lines = [f"liquidity check (within {band} of fv): {len(rows)} position(s), "
                 f"capital freed {total_cap:,.0f}, proceeds {total_proceeds:,.0f}; the "
                 f"schedule needs {need:,.0f} freed by the 60% cap"]
        for ex, side, shares, sold, freed, proceeds, note in sorted(rows, key=lambda r: -r[4]):
            lines.append(f"  {ex} {side}: {sold:,.0f}/{shares:,.0f} shares, capital "
                         f"{freed:,.0f}, proceeds {proceeds:,.0f} {note}".rstrip())
        log.info("\n".join(lines))
        if total_cap < need:
            log.warning("liquidity check: only %.0f of capital sellable within %.2f of fv, "
                        "the schedule needs %.0f freed by 2026-11-03 18:00 ET",
                        total_cap, band, need)
        self.liquidity = {"time": now, "capital": total_cap, "proceeds": total_proceeds,
                          "needed": need, "positions": len(rows), "short": total_cap < need}
        return self.liquidity
