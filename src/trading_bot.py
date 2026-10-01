"""Trading rule (TICKET-023 / TICKET-034): take mispriced SIG quotes, make markets around r.

Per market, r = reservation price (inventory.reservation_price, p = blended fv) and the
SIG best bid / ask:
    threshold = max(take_threshold_min, fv_sigma)       h = max(make_half_spread_min, fv_sigma)
    take:  buy YES at the ask if ask < r - threshold; sell YES (none held: buy NO) at the
           bid if bid > r + threshold; max_take_size shares, repeated on the next loop
    make:  bid r - h, ask r + h, quote_size per side. A quote never crosses the SIG book (it
           would be a take inside the threshold): bid <= ask - tick, ask >= bid + tick;
           no quote on a side that is taking this loop
    half size on disagreement or fv outside half_size_band
    skip (and cancel our quotes) without a fair value or with stale external books
Every order is shrunk by max_exposure (class / national / capital_class) and the capital
check; when free cash is what binds, CapitalManager.plan funds the best edge per capital
and cancels the worst resting orders.

Election night (phase_switch .. trading_close): external staleness limit night_stale_after;
on a Kalman jump all orders in that market are cancelled, then requoted; called races
(fv outside called_band): capital cap called_class_capital_cap, beta 0, no half size.
After trading_close: cancel everything, stop.

Kill switch (cancels every open order in the tournament and pauses any running bot):
    python src/trading_bot.py kill        |  python src/trading_bot.py resume
"""
import asyncio
import logging
import math
import sys
import time
from pathlib import Path
from typing import NamedTuple

from capital import Candidate, Resting, edge_per_capital, order_capital
from config import CONFIG
from executor import OrderRequest
from inventory import NATIONAL, PENDING

log = logging.getLogger("supermarket.bot")

PAUSE_PATH = Path(__file__).resolve().parent / "files" / "PAUSED"


class Order(NamedTuple):
    side: str
    action: str
    quantity: int
    price: float      # YES price
    kind: str         # "take" | "quote"


# ---------------------------------------------------------------------- pure rule

def mode(now, cfg=CONFIG):
    """"day" | "night" | "closed" for a time.time() value."""
    if now >= cfg["trading_close"].timestamp():
        return "closed"
    return "night" if now >= cfg["phase_switch"].timestamp() else "day"


def is_called(fv, cfg=CONFIG):
    lo, hi = cfg["called_band"]
    return fv is not None and (fv < lo or fv > hi)


def size_factor(m, night, cfg=CONFIG):
    """0.5 on disagreement or fv outside half_size_band; 1 for called races at night."""
    if night and is_called(m.fv, cfg):
        return 1.0
    lo, hi = cfg["half_size_band"]
    return 0.5 if m.disagreement or not lo <= m.fv <= hi else 1.0


def thresholds(fv_sigma, cfg=CONFIG):
    """(take threshold, make half-spread)."""
    s = fv_sigma or 0.0
    return max(cfg["take_threshold_min"], s), max(cfg["make_half_spread_min"], s)


def _tick_down(p, tick):
    return math.floor(p / tick + 1e-9) * tick


def _tick_up(p, tick):
    return math.ceil(p / tick - 1e-9) * tick


def _sell(held_yes, qty, price, kind):
    """Sell YES we hold, else buy NO (both at YES price `price`)."""
    if held_yes >= 1:
        return Order("yes", "sell", int(min(qty, math.floor(held_yes))), price, kind)
    return Order("no", "buy", qty, price, kind)


def market_plan(m, r, sig_bid, sig_ask, held_yes=0.0, night=False, cfg=CONFIG):
    """(skip reason or None, cancel everything in this market first?, [Order]) for one
    market. m: fair_value.MarketFV; r: reservation price or None."""
    if m.fv is None:
        return "no_fv", False, []
    if m.stale:
        return "stale", False, []
    if r is None:
        return "no_reservation", False, []
    thr, h = thresholds(m.fv_sigma, cfg)
    k = size_factor(m, night, cfg)
    tick = cfg["tick"]
    lo, hi = tick, 1 - tick
    orders = []
    take_buy = sig_ask is not None and sig_ask < r - thr
    take_sell = sig_bid is not None and sig_bid > r + thr
    take_qty = int(cfg["max_take_size"] * k)
    if take_buy:
        orders.append(Order("yes", "buy", take_qty, sig_ask, "take"))
    if take_sell:
        orders.append(_sell(held_yes, take_qty, sig_bid, "take"))
    quote_qty = int(cfg["quote_size"] * k)
    if not take_buy:
        bid = _tick_down(r - h, tick)
        if sig_ask is not None:
            bid = min(bid, round(sig_ask - tick, 6))
        if bid >= lo:
            orders.append(Order("yes", "buy", quote_qty, round(bid, 6), "quote"))
    if not take_sell:
        ask = _tick_up(r + h, tick)
        if sig_bid is not None:
            ask = max(ask, round(sig_bid + tick, 6))
        if ask <= hi:
            orders.append(_sell(held_yes, quote_qty, round(ask, 6), "quote"))
    return None, night and m.jump, [o for o in orders if o.quantity >= 1]


def implied_target_sizes(gamma, edges=(0.02, 0.05, 0.10), probs=(0.5, 0.2)):
    """[(edge, p, shares)] with target position ~ edge / (gamma p (1 - p))."""
    return [(e, p, e / (gamma * p * (1 - p))) for p in probs for e in edges]


# ---------------------------------------------------------------------- kill switch

def is_paused(path=PAUSE_PATH):
    return Path(path).exists()


def kill(client=None, path=PAUSE_PATH):
    """Pause every bot (pause file) and cancel every open order in the tournament."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    if client is None:
        from supermarket_client import SuperMarket
        client = SuperMarket()
    return client.cancel_everything()


def resume(path=PAUSE_PATH):
    Path(path).unlink(missing_ok=True)


# ---------------------------------------------------------------------- bot

class TradingBot:
    """One loop over the markets: fair values -> reservation prices -> orders.

    fvs: fair_value.BlendedFairValue; factor: factor_exposure.FactorModel (the one attached
    to `inventory`); sig_book(exchange_id) -> (best bid, best ask) YES on Super Market, None
    for an empty side (default: client.get_best_bid_ask, one REST call per market:
    TICKET-025 rate limit)."""

    def __init__(self, executor, inventory, capital, fvs, factor, exchange_ids,
                 sig_book=None, bot_id="mm", config=None, clock=time.time,
                 pause_path=PAUSE_PATH):
        self.ex, self.inv, self.cap, self.fvs, self.factor = executor, inventory, capital, fvs, factor
        self.ids = [str(e) for e in exchange_ids]
        self.cfg = dict(CONFIG, **(config or {}))
        self.sig_book = sig_book or (lambda e: executor.sm.get_best_bid_ask(e))
        self.bot_id = bot_id
        self.clock = clock
        self.pause_path = pause_path
        self.paused = False
        self.closed = False
        self.inbox = executor.register(bot_id)
        factor.gamma = self.cfg["gamma"]
        inventory.attach_factor(factor)
        inventory.set_limit(NATIONAL, self.cfg["national_limit"])
        inventory.set_capital_caps(self.cfg["class_capital_cap"],
                                   self.cfg["control_class_capital_cap"],
                                   self.cfg["called_class_capital_cap"])

    def startup_report(self):
        lines = [f"gamma = {self.cfg['gamma']:.2e}; implied target size edge / (gamma p(1-p)):"]
        for e, p, n in implied_target_sizes(self.cfg["gamma"]):
            lines.append(f"  edge {e:.2f} at p = {p:.1f}: {n:,.0f} shares")
        text = "\n".join(lines)
        print(text)
        return text

    # ---- controls

    def kill(self):
        """Pause this bot (and, via the pause file, every other) and cancel all orders."""
        self.paused = True
        Path(self.pause_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.pause_path).write_text("killed by bot", encoding="utf-8")
        self._send([OrderRequest.cancel_everything(self.bot_id)])

    def _check_pause(self):
        if is_paused(self.pause_path):
            if not self.paused:
                log.warning("pause file %s found: cancelling everything, trading paused",
                            self.pause_path)
                self.paused = True
                self._send([OrderRequest.cancel_everything(self.bot_id)])
            return True
        self.paused = False
        return False

    # ---- loop

    async def run(self):
        self.startup_report()
        while True:
            try:
                await self.step()
            except Exception:
                log.exception("trading loop step failed")
            while not self.inbox.empty():   # reports are tracked by the inventory listener
                self.inbox.get_nowait()
            await asyncio.sleep(self.cfg["loop_seconds"])

    async def step(self, now=None):
        """One pass. Returns the OrderRequests sent."""
        now = self.clock() if now is None else now
        if self._check_pause():   # the pause file decides: `resume` restarts every bot
            return []
        md = mode(now, self.cfg)
        if md == "closed":
            if self.closed:
                return []
            self.closed = True
            return self._send([OrderRequest.cancel_everything(self.bot_id)])
        night = md == "night"
        self.fvs.params.stale_after = self.cfg["night_stale_after" if night else "stale_after"]
        markets = await asyncio.to_thread(self.fvs.markets, self.ids)
        called = {e for e, m in markets.items() if night and is_called(m.fv, self.cfg)}
        self.factor.called = called
        self.inv.called = called
        self.factor.update_prices({e: m.fv for e, m in markets.items() if m.fv is not None})
        books = {}
        for e, m in markets.items():
            if m.fv is not None and not m.stale:
                books[e] = await asyncio.to_thread(self._book, e)
        return self.decide(markets, books, night, now)

    def _book(self, e):
        try:
            return self.sig_book(e)
        except Exception as err:
            log.warning("SIG book for %s failed: %s", e, err)
            return None, None

    def decide(self, markets, books, night, now=None):
        """Orders for one loop from fair values and SIG books (no I/O except submitting)."""
        cancels, places, rs = [], [], {}
        for e, m in markets.items():
            res = self.inv.reservation_price(e) if m.fv is not None else None
            r = rs[e] = res.r if res else None
            bid, ask = books.get(e, (None, None))
            skip, cancel_market, orders = market_plan(
                m, r, bid, ask, self.inv.shares(e, "yes"), night, self.cfg)
            mine = self.inv.orders(e, bot_id=self.bot_id)   # pending ones match, can't cancel
            if skip:
                cancels += _cancels(self.bot_id, mine)
                continue
            if cancel_market:
                cancels.append(OrderRequest.cancel_all(self.bot_id, exchange_id=e))
                mine = []
            for o in orders:
                same = next((x for x in mine if o.kind == "quote" and x.side == o.side
                             and x.action == o.action and x.price is not None
                             and abs(x.price - o.price) < 1e-9), None)
                if same is not None:
                    mine.remove(same)       # quote already resting at this price
                else:
                    places.append((e, o, r))
            cancels += _cancels(self.bot_id, mine)

        # Best edge per capital first, so when cash binds it goes to the best orders; each
        # sized order is added as pending, so the checks after it see the capital it uses.
        places.sort(key=lambda p: -_edge(p[2], p[1]))
        out, short = [], []
        for e, o, r in places:
            req = OrderRequest.place(self.bot_id, e, o.side, o.action, o.quantity, o.price,
                                     urgent=o.kind == "take")
            room = min(o.quantity, self.inv.max_exposure(req)["max_quantity"])
            qty = int(math.floor(min(room, self.cap.check(req, now)["max_quantity"]) + 1e-9))
            held = self.inv.shares(e, o.side)
            if qty < room:       # the capital check cut it: candidate for freeing capital
                short.append(Candidate(req.request_id, _edge(r, o),
                                       order_capital(o.side, o.action, room - qty, o.price, held)))
            if qty < 1:
                continue
            req.params["quantity"] = qty
            self.inv.add_pending(req)
            out.append(req)

        if short:   # cancel lower-edge resting orders so these go out on a later loop
            resting = [Resting(o.order_id, _edge(rs[o.exchange_id], o), self.inv.order_collateral(o))
                       for o in self.inv.orders(bot_id=self.bot_id)
                       if not o.order_id.startswith(PENDING) and rs.get(o.exchange_id) is not None
                       and o.price is not None and self.inv.order_collateral(o) > 0]
            _, cancel_ids = self.cap.plan(short, resting, now)
            sent = {r.params.get("order_id") for r in cancels}
            cancels += [OrderRequest.cancel(self.bot_id, oid) for oid in cancel_ids
                        if oid not in sent]
        return self._send(cancels + out)

    def _send(self, requests):
        for r in requests:
            self.ex.submit_nowait(r)
        return requests


def _edge(r, o):
    """Edge per capital of an order (Order or OrderRecord); a sell is the opposite buy."""
    side = o.side if o.action == "buy" else ("no" if o.side == "yes" else "yes")
    return edge_per_capital(r, o.price, side)


def _cancels(bot_id, orders):
    """Cancel requests for orders the exchange has acknowledged (pending ones have no id)."""
    return [OrderRequest.cancel(bot_id, o.order_id) for o in orders
            if not o.order_id.startswith(PENDING)]


# ---------------------------------------------------------------------- CLI

def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else ""
    if cmd == "kill":
        print("cancel-all:", kill())
        print(f"trading paused ({PAUSE_PATH}); `python src/trading_bot.py resume` to restart")
    elif cmd == "resume":
        resume()
        print("pause file removed; running bots resume on their next loop")
    elif cmd == "sizes":
        for e, p, n in implied_target_sizes(CONFIG["gamma"]):
            print(f"edge {e:.2f} at p = {p:.1f}: {n:,.0f} shares")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
