"""Dry-run client: every read goes to the real API, no order is ever sent (TICKET-005).

    client = DryRunClient(SuperMarket(..., limiter=lim), lim)

place / batch / multi-leg / cancel / cancel-all are logged ("would send ...") and answered
with fake replies in the API's shapes. Each still takes its slot from the rate limiter, so
the budget a dry run reports is the one the live run would use. Fake resting orders are
kept here and merged into get_open_orders(), so the inventory sees the quotes it "placed"
(a sync would otherwise close them every 30 s and the bot would re-place them).
"""
import itertools
import time
import logging

from rate_limiter import BOOKS, CANCEL
from supermarket_client import wire_price

log = logging.getLogger("supermarket.dryrun")


class DryRunClient:
    dry_run = True

    def __init__(self, client, limiter=None):
        self.real = client
        self.limiter = limiter
        self.open = {}                  # fake order id -> order row (GET /orders shape)
        self.sent = []                  # (kind, payload) of everything that would be sent
        self._ids = itertools.count(1)
        # unique per run: the dry-run inventory state keeps the closed orders of earlier
        # runs, and a reused id would hit one of them and stay invisible to the bots
        self._run = format(int(time.time() * 1000), "x")

    def __getattr__(self, name):        # reads: the real client
        return getattr(self.real, name)

    # ---- helpers

    def _slot(self, pool):
        if self.limiter is not None:
            self.limiter.acquire(pool)

    def _order(self, exchange_id, side, action, quantity, price):
        oid = f"dry-{self._run}-{next(self._ids)}"
        resting = price is not None
        row = {"id": oid, "exchangeId": str(exchange_id), "side": side, "action": action,
               "quantity": quantity, "priceLimit": wire_price(price, side, action),
               "open": resting}
        if resting:
            self.open[oid] = row
        return {"orderId": oid, "exchangeId": str(exchange_id), "open": resting,
                "quantityTraded": 0, "fillPrice": None}

    # ---- writes (never sent)

    def place_order(self, exchange_id, side, action, quantity, price=None, **kw):
        self._slot(BOOKS)
        log.info("DRY RUN would send POST /orders %s %s %s @ %s on %s", action, quantity,
                 side, price if price is not None else "MKT", exchange_id)
        self.sent.append(("place", (exchange_id, side, action, quantity, price)))
        return self._order(exchange_id, side, action, quantity, price)

    def place_batch(self, orders, **kw):
        self._slot(BOOKS)
        log.info("DRY RUN would send POST /orders/batch (%d orders): %s", len(orders),
                 "; ".join(f"{o['action']} {o['quantity']} {o['side']} @ {o.get('price')} "
                           f"on {o['exchange_id']}" for o in orders))
        self.sent.append(("batch", list(orders)))
        return {"results": [
            {"index": i, "ok": True, "status": 201,
             "data": self._order(o["exchange_id"], o["side"], o["action"], o["quantity"],
                                 o.get("price"))}
            for i, o in enumerate(orders)]}

    def place_multi_leg(self, legs, **kw):
        self._slot(BOOKS)
        log.info("DRY RUN would send POST /orders/multi-leg (%d legs)", len(legs))
        self.sent.append(("multi_leg", list(legs)))
        return {"results": [
            {"index": i, "data": self._order(o["exchange_id"], o["side"], o["action"],
                                             o["quantity"], o.get("price"))}
            for i, o in enumerate(legs)]}

    def cancel_order(self, order_id):
        self._slot(CANCEL)
        log.info("DRY RUN would send DELETE /orders/%s", order_id)
        self.sent.append(("cancel", order_id))
        self.open.pop(str(order_id), None)
        return {"orderId": str(order_id), "tournamentId": None, "message": "dry run"}

    def cancel_all(self, exchange_id=None, market_id=None, tournament_id=None,
                   verify=True, everything=False):
        self._slot(CANCEL)
        log.info("DRY RUN would send POST /orders/cancel-all exchange=%s market=%s "
                 "everything=%s", exchange_id, market_id, everything)
        self.sent.append(("cancel_all", (exchange_id, market_id, everything)))
        gone = [oid for oid, o in self.open.items()
                if everything or (exchange_id is not None
                                  and o["exchangeId"] == str(exchange_id))]
        for oid in gone:
            del self.open[oid]
        return {"cancelled": len(gone), "errors": []}

    def cancel_everything(self, tournament_id=None, verify=True):
        return self.cancel_all(tournament_id=tournament_id, everything=True)

    # ---- reads that must see the fake orders

    def get_open_orders(self, exchange_id=None, market_id=None, tournament_id=None):
        rows = list(self.real.get_open_orders(exchange_id=exchange_id, market_id=market_id,
                                              tournament_id=tournament_id))
        rows += [dict(o) for o in self.open.values()
                 if exchange_id is None or o["exchangeId"] == str(exchange_id)]
        return rows

    def get_order(self, order_id):
        if str(order_id) in self.open:
            return dict(self.open[str(order_id)])
        if str(order_id).startswith("dry-"):
            return {"id": str(order_id), "open": False, "status": "cancelled"}
        return self.real.get_order(order_id)
