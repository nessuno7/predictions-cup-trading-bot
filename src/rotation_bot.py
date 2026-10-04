"""Capital rotation (TICKET-069): sell what earns least to fund a better near-certain trade.

Holding a position until settlement has an opportunity cost: the cash it ties up could
fund another trade. The fair-value bot (blocked takes) and the arb bot (confirmed races)
register what free cash kept them from doing as demands (CapitalManager.demand: gain =
edge per SUSQie, fill taken as certain; quotes never count, their fill is a guess).
Every loop_seconds this bot:

    need       = open demands' capital - spendable cash (cash already back is used first)
    hold rate  = (v - x) / x per held position: v = r (1 - r for NO), x = cash a share
                 frees selling now (YES bid, 1 - NO's ask): what holding still earns on
                 the cash its sale frees. A large position has a lower r, so ranks first.
    eligible   = cheap to let go: our side's fv under protect_fv (90%: almost sure
                 winners are never sold), sale at most max_loss (1%) below cost, hold rate
                 under max_hold_rate (1%), and a winner only once it made min_captured
                 (half) of its profit, (x - cost) / (v - cost)
    swap       = demand gain - hold rate >= margin (1%): sold at the bid, lowest hold rate
                 first, only as much as the demands need; the trade goes out on its bot's
                 next loop once the cash is back

The cash it frees is held back for the demands (CapitalManager.spendable): ordinary
quotes can't use it, only takes and the arb. Arb pairs are never sold (their shares are
reserved). Its sells are kept
while the plan wants them at the same price and cancelled once the demands are gone.
"""
import logging
import math
import time

from capital import rotation_plan, schedule_phase
from config import CONFIG
from deleverage_bot import held_positions, replace_sells
from strategy_bot import StrategyBot

log = logging.getLogger("supermarket.rotation")


class RotationBot(StrategyBot):
    def __init__(self, executor, inventory, capital, bot_id="rot", limiter=None,
                 clock=time.time, config=None):
        super().__init__(bot_id, executor, inventory, capital, limiter, clock)
        self.cfg = dict(CONFIG, **(config or {}))
        self.reserved = None             # (ex, side) -> shares held for arb pairs
        self.last_plan = None

    async def step(self, now=None):
        now = self.clock() if now is None else now
        if schedule_phase(now, self.cfg) == "closed":
            return []
        demands = self.cap.open_demands(now)
        spend = self.cap.spendable(demand=True) or 0.0
        need = max(sum(d.capital for d in demands) - spend, 0.0)
        orders, info = [], {"need": need, "freed": 0.0, "demands": len(demands), "swaps": []}
        if need > 0:
            holdings = held_positions(self.inv, self.cfg, self.reserved, self.bot_id)
            orders, info = rotation_plan(holdings, demands, need, self.cfg)
        self.last_plan = info
        cancels, places = replace_sells(self.bot_id, self.inv.orders(bot_id=self.bot_id),
                                        orders)
        if places:
            log.info("rotation: %.0f cash short for %d trade(s); selling %s",
                     need, len(demands), "; ".join(
                         f"{o.quantity} {o.side} on {o.exchange_id} @ {o.price:g}"
                         for o in orders))
            for d_key, ex, side, qty, gain, rate in info["swaps"]:
                log.info("rotation: %s (gain %.2f%%) <- %d %s on %s (hold rate %.2f%%)",
                         d_key, gain * 100, qty, side, ex, rate * 100)
        if self.limiter is not None:
            while cancels and not self.limiter.fits(cancel=len(cancels)):
                cancels.pop()
            n_books = math.ceil(len(places) / 50) + 1 if places else 0
            if places and not self.limiter.fits(cancel=len(cancels), books=n_books):
                places = []
        return self.send(cancels + places)

    async def run(self, interval=None):
        await super().run(self.cfg["rotation"]["loop_seconds"] if interval is None
                          else interval)
