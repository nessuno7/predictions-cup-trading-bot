"""Relationship-arbitrage bot: SKELETON (TICKET-004).

Subscribes to the relationship-violation channel, turns a violation into the legs of a
multi-leg order, sizes it with max_exposure (largest common multiple of the legs that fits
the class / national / capital-class caps) and the capital check, sends it; run() waits
for the executor's reply before the next violation.

Not tradable yet: the violation event name and payload have not been seen live, so
`legs_from_violation` returns None and the bot only logs what arrives.
TODO TICKET-002: verify on the live feed
    - the event name on relationships:violations:{tournamentId} (VIOLATION_EVENT);
    - the payload: which exchanges, which side to buy / sell, prices, the relationship id
      (for relationshipConstraint, TICKET-010);
then implement legs_from_violation. Don't guess the format.
"""
import logging
import math

from capital import order_capital
from executor import OrderRequest
from strategy_bot import StrategyBot

log = logging.getLogger("supermarket.arb")

VIOLATION_EVENT = None   # TODO TICKET-002: event name not verified ("violation" in the docs table)


class RelationshipArbBot(StrategyBot):
    wants = frozenset({"violation"})

    def __init__(self, executor, inventory, capital, tournament_id=None, bot_id="arb",
                 limiter=None, **kw):
        super().__init__(bot_id, executor, inventory, capital, limiter, **kw)
        self.tournament_id = tournament_id
        self.seen = 0

    def subscribe(self, feed):
        """Join the tournament-scoped violation channel on the shared RealtimeFeed."""
        feed.subscribe_violations(self.tournament_id)

    # ---- parsing (TODO TICKET-002)

    def legs_from_violation(self, ev):
        """[{exchange_id, side, action, quantity, price}] for one violation, or None.
        TODO TICKET-002: payload format unknown; nothing is traded until it is verified."""
        if VIOLATION_EVENT is None or ev.event != VIOLATION_EVENT:
            return None
        return None

    # ---- sizing

    def size_legs(self, legs, now=None):
        """The multi-leg OrderRequest scaled to fit max_exposure and the capital check,
        or None if not even one unit of every leg fits."""
        req = OrderRequest.multi_leg(self.bot_id, legs, self.tournament_id)
        scale = min(self.inv.max_exposure(req)["max_scale"], 1.0)
        need = sum(order_capital(l["side"], l["action"], l["quantity"], l.get("price"),
                                 self.inv.shares(l["exchange_id"], l["side"])) for l in legs)
        if need > 0:
            spend = self.cap.spendable()
            room = min(spend if spend is not None else 0.0, self.cap.headroom(now))
            scale = min(scale, room / need)
        sized = [dict(l, quantity=int(math.floor(l["quantity"] * scale + 1e-9))) for l in legs]
        if any(l["quantity"] < 1 for l in sized):
            return None
        req.params["legs"] = sized
        return req

    # ---- loop

    async def step(self, now=None):
        ev = await self.events.get()
        self.seen += 1
        legs = self.legs_from_violation(ev)
        if not legs:
            log.info("violation %s on %s not traded (format unverified, TICKET-002): %.300s",
                     ev.event, ev.topic, ev.payload)
            return []
        req = self.size_legs(legs, now)
        if req is None:
            log.info("violation skipped: no room under the caps")
            return []
        return self.send([req])          # run() waits for the reply before the next step

    async def run(self, interval=0.0):
        await super().run(interval)
