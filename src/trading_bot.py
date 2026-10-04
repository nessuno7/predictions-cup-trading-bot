"""Trading rule (TICKET-023 / TICKET-034): take mispriced SIG quotes, make markets around r.

Per market, r = reservation price (inventory.reservation_price, p = blended fv) and the
SIG best bid / ask:
    threshold = max(take_threshold_min, fv_sigma)       h = max(make_half_spread_min, fv_sigma)
    fv outside tail_band (0.08, 0.92): both at least tail_min_edge (0.03), because
    Kalshi / Polymarket overprice longshots (favourite-longshot bias)
    take:  buy YES (NO held: sell NO) at the ask if ask < r - threshold; sell YES (none
           held: buy NO) at the bid if bid > r + threshold; max_take_size shares, repeated
           on the next loop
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

Rate budget (TICKET-025), when built with books=SigBooks and limiter=RateLimiter: each loop
refreshes only the SIG books SigBooks plans inside the books pool, and processes only the
markets whose book was refreshed since the last loop, plus those whose fair value moved by
requote_fv_move or changed state (no fv / stale), plus those deferred last loop. Cancels
are capped by what the cancel pool has left and placements by the books pool (50 per
batch request); a market that doesn't fit is deferred whole to the next loop. Two or more
cancels in a market holding only this bot's acknowledged orders go as one cancel_all.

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
from executor import BATCH_LIMIT, OrderRequest
from inventory import NATIONAL, PENDING
from rate_limiter import CANCEL
from strategy_bot import StrategyBot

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


def thresholds(fv_sigma, cfg=CONFIG, fv=None):
    """(take threshold, make half-spread). fv outside tail_band (longshot bias of the
    external venues, TICKET-053): both at least tail_min_edge."""
    s = fv_sigma or 0.0
    thr, h = max(cfg["take_threshold_min"], s), max(cfg["make_half_spread_min"], s)
    lo, hi = cfg["tail_band"]
    if fv is not None and not lo <= fv <= hi:
        thr, h = max(thr, cfg["tail_min_edge"]), max(h, cfg["tail_min_edge"])
    return thr, h


def _tick_down(p, tick):
    return math.floor(p / tick + 1e-9) * tick


def _tick_up(p, tick):
    return math.ceil(p / tick - 1e-9) * tick


def _sell(held_yes, qty, price, kind):
    """Sell YES we hold, else buy NO (both at YES price `price`)."""
    if held_yes >= 1:
        return Order("yes", "sell", int(min(qty, math.floor(held_yes))), price, kind)
    return Order("no", "buy", qty, price, kind)


def _buy(held_no, qty, price, kind):
    """Sell NO we hold, else buy YES (both at YES price `price`). Buying YES on top of
    held NO would make a YES + NO pair that ties up capital until settlement for nothing
    (TICKET-051)."""
    if held_no >= 1:
        return Order("no", "sell", int(min(qty, math.floor(held_no))), price, kind)
    return Order("yes", "buy", qty, price, kind)


def market_plan(m, r, sig_bid, sig_ask, held_yes=0.0, night=False, cfg=CONFIG, held_no=0.0):
    """(skip reason or None, cancel everything in this market first?, [Order]) for one
    market. m: fair_value.MarketFV; r: reservation price or None. Held shares are sold
    before taking the opposite side: held YES on the sell side, held NO on the buy side."""
    if m.fv is None:
        return "no_fv", False, []
    if m.stale:
        return "stale", False, []
    if r is None:
        return "no_reservation", False, []
    thr, h = thresholds(m.fv_sigma, cfg, m.fv)
    k = size_factor(m, night, cfg)
    tick = cfg["tick"]
    lo, hi = tick, 1 - tick
    orders = []
    take_buy = sig_ask is not None and sig_ask < r - thr
    take_sell = sig_bid is not None and sig_bid > r + thr
    take_qty = int(cfg["max_take_size"] * k)
    if take_buy:
        orders.append(_buy(held_no, take_qty, sig_ask, "take"))
    if take_sell:
        orders.append(_sell(held_yes, take_qty, sig_bid, "take"))
    quote_qty = int(cfg["quote_size"] * k)
    if not take_buy:
        bid = _tick_down(r - h, tick)
        if sig_ask is not None:
            bid = min(bid, round(sig_ask - tick, 6))
        if bid >= lo:
            orders.append(_buy(held_no, quote_qty, round(bid, 6), "quote"))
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

class FairValueBot(StrategyBot):
    """One loop over the markets: fair values -> reservation prices -> orders (TICKET-004:
    the fair-value strategy on the StrategyBot base; TradingBot is the same class).

    fvs: fair_value.BlendedFairValue; factor: factor_exposure.FactorModel (the one attached
    to `inventory`); books: sig_books.SigBooks + limiter for the budget-aware loop
    (TICKET-025). Without books, sig_book(exchange_id) -> (best bid, best ask) per market
    (default client.get_best_bid_ask: one REST call per market, tests / tools only)."""

    def __init__(self, executor, inventory, capital, fvs, factor, exchange_ids,
                 sig_book=None, bot_id="mm", config=None, clock=time.time,
                 pause_path=PAUSE_PATH, books=None, limiter=None):
        super().__init__(bot_id, executor, inventory, capital, limiter, clock)
        self.fvs, self.factor = fvs, factor
        self.ids = [str(e) for e in exchange_ids]
        self.cfg = dict(CONFIG, **(config or {}))
        self.sig_book = sig_book or (lambda e: executor.sm.get_best_bid_ask(e))
        self.pause_path = pause_path
        self.paused = False
        self.closed = False
        self.books = books              # sig_books.SigBooks: budget-aware book source
        if books is not None and books.priority is None:
            books.priority = self.book_priority
        self.last_fv = {}               # exchange_id -> last blended fv seen
        self.last_markets = {}          # exchange_id -> last MarketFV (book recorder)
        self._done = {}                 # exchange_id -> (fv, stale) when last processed
        self._carry = set()             # markets deferred by the budget
        self.stage = None               # ramp.Stage of the current loop (TICKET-043)
        self.reserved = None            # (ex, side) -> shares held for arb pairs, not sold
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

    async def run(self, interval=None, report=True):
        """Loop: step, wait for the executor's replies to what it sent, sleep."""
        if report:
            self.startup_report()
        await super().run(self.cfg["loop_seconds"] if interval is None else interval)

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
        self.stage = self.ramp.stage() if self.ramp is not None else None
        self.cap.share_cap = self.stage.committed_share if self.stage is not None else None
        self.fvs.params.stale_after = self.cfg["night_stale_after" if night else "stale_after"]
        markets = await asyncio.to_thread(self.fvs.markets, self.ids)
        called = {e for e, m in markets.items() if night and is_called(m.fv, self.cfg)}
        self.factor.called = called
        self.inv.called = called
        self.factor.update_prices({e: m.fv for e, m in markets.items() if m.fv is not None})
        self.last_fv.update({e: m.fv for e, m in markets.items()})
        self.last_markets.update(markets)
        if self.books is not None:
            refreshed = await asyncio.to_thread(self.books.refresh)
            todo = self.to_process(markets, refreshed)
            books = {e: self.books.get(e) for e in todo}
            return self.decide({e: markets[e] for e in todo}, books, night, now)
        books = {}
        for e, m in markets.items():
            if m.fv is not None and not m.stale:
                books[e] = await asyncio.to_thread(self._book, e)
        return self.decide(markets, books, night, now)

    def free_shares(self, e, side):
        """Held shares this bot may sell: minus those reserved for arb pairs (TICKET-066)."""
        held = self.inv.shares(e, side)
        if self.reserved is not None:
            held = max(held - self.reserved(e, side), 0.0)
        return held

    def book_priority(self, e):
        """(|position|, open orders, |fv - SIG mid|) for SigBooks' refresh order."""
        fv = self.last_fv.get(e)
        mid = self.books.mid(e) if self.books is not None else None
        edge = abs(fv - mid) if fv is not None and mid is not None else None
        return abs(self.inv.inventory(e)), len(self.inv.orders(e)), edge

    def to_process(self, markets, refreshed):
        """Markets to process this loop: book refreshed in this loop (`refreshed`), fv
        moved by requote_fv_move or changed state since last processed, or deferred last
        loop."""
        move = CONFIG["books"]["requote_fv_move"]
        out = set(self._carry) | set(refreshed)
        for e, m in markets.items():
            if e in out or e not in self.books.refreshed_at:
                continue     # already in, or no SIG book yet: wait for it
            done = self._done.get(e)
            if done is None or done[1] != m.stale or (done[0] is None) != (m.fv is None):
                out.add(e)
            elif m.fv is not None and abs(m.fv - done[0]) >= move - 1e-12:
                out.add(e)
        return {e for e in out if e in markets}

    def _book(self, e):
        try:
            return self.sig_book(e)
        except Exception as err:
            log.warning("SIG book for %s failed: %s", e, err)
            return None, None

    def decide(self, markets, books, night, now=None):
        """Orders for one loop from fair values and SIG books (no I/O except submitting)."""
        groups, rs = [], {}
        for e, m in markets.items():
            res = self.inv.reservation_price(e) if m.fv is not None else None
            r = rs[e] = res.r if res else None
            bid, ask = books.get(e, (None, None))
            skip, cancel_market, orders = market_plan(
                m, r, bid, ask, self.free_shares(e, "yes"), night, self.cfg,
                held_no=self.free_shares(e, "no"))
            if not skip:
                skip, orders = self._ramp_filter(m, orders)
            mine = self.inv.orders(e, bot_id=self.bot_id)   # pending ones match, can't cancel
            if skip:
                groups.append((e, self._market_cancels(e, mine), []))
                continue
            g_cancels, g_places = [], []
            if cancel_market:
                g_cancels.append(OrderRequest.cancel_all(self.bot_id, exchange_id=e))
                mine = []
            for o in orders:
                same = next((x for x in mine if o.kind == "quote" and x.side == o.side
                             and x.action == o.action and x.price is not None
                             and abs(x.price - o.price) < 1e-9), None)
                if same is not None:
                    mine.remove(same)       # quote already resting at this price
                else:
                    g_places.append((e, o, r))
            groups.append((e, g_cancels + self._market_cancels(e, mine), g_places))

        groups = self._ramp_markets(groups)
        cancels, places = self._fit_budget(groups)
        for e, m in markets.items():
            if e not in self._carry:
                self._done[e] = (m.fv, m.stale)

        # Best edge per capital first, so when cash binds it goes to the best orders; each
        # sized order is added as pending, so the checks after it see the capital it uses.
        places.sort(key=lambda p: -_edge(p[2], p[1]))
        allow = self._warm_allowance(len(places))
        out, short, blocked = [], [], set()
        for e, o, r in places:
            if len(out) >= allow:      # start-up warm-up: the rest waits for later loops
                self._carry.add(e)
                continue
            req = OrderRequest.place(self.bot_id, e, o.side, o.action, o.quantity, o.price,
                                     urgent=o.kind == "take")
            room = min(o.quantity, self.inv.max_exposure(req)["max_quantity"])
            check = self.cap.check(req, now)
            qty = int(math.floor(min(room, check["max_quantity"]) + 1e-9))
            held = self.inv.shares(e, o.side)
            if qty < room:       # the capital check cut it: candidate for freeing capital
                missing = order_capital(o.side, o.action, room - qty, o.price, held)
                short.append(Candidate(req.request_id, _edge(r, o), missing))
                if o.kind == "take" and check["binding"] == "cash_floor":
                    # a near-certain fill free cash blocks: RotationBot may sell for it
                    key = f"mm:{e}:{o.side}:{o.action}"
                    self.cap.demand(key, _edge(r, o), missing, now)
                    blocked.add(key)
            if qty < 1:
                continue
            req.params["quantity"] = qty
            self.inv.add_pending(req)
            out.append(req)
        if self.ramp is not None and out:
            self.ramp.warm_sent(len(out))
        for e in markets:    # takes no longer blocked in the markets just processed
            for key in [k for k in self.cap.demands if k.startswith(f"mm:{e}:")]:
                if key not in blocked and e not in self._carry:
                    self.cap.clear_demand(key)

        if short:   # cancel lower-edge resting orders so these go out on a later loop
            resting = [Resting(o.order_id, _edge(rs[o.exchange_id], o), self.inv.order_collateral(o))
                       for o in self.inv.orders(bot_id=self.bot_id)
                       if not o.order_id.startswith(PENDING) and rs.get(o.exchange_id) is not None
                       and o.price is not None and self.inv.order_collateral(o) > 0]
            _, cancel_ids = self.cap.plan(short, resting, now)
            sent = {r.params.get("order_id") for r in cancels}
            extra = [OrderRequest.cancel(self.bot_id, oid) for oid in cancel_ids
                     if oid not in sent]
            if self.limiter is not None:
                n_books = math.ceil(len(out) / BATCH_LIMIT) + 1 if out else 0
                while extra and not self.limiter.fits(cancel=len(cancels) + len(extra),
                                                      books=n_books):
                    extra.pop()
            cancels += extra
        return self._send(cancels + out)

    def _market_cancels(self, e, mine):
        """Cancel requests for `mine`; one cancel_all for the exchange when that covers
        two or more of them and every open order there is this bot's and acknowledged."""
        reqs = _cancels(self.bot_id, mine)
        if len(reqs) >= 2:
            every = self.inv.orders(e)
            if (len(every) == len(reqs) and all(o.bot_id == self.bot_id for o in every)
                    and not any(o.order_id.startswith(PENDING) for o in every)):
                return [OrderRequest.cancel_all(self.bot_id, exchange_id=e)]
        return reqs

    def _fit_budget(self, groups):
        """(cancels, places) that fit the rate budget left in this window. Risk-reducing
        groups (cancels only) first, then by best edge. A group whose cancels don't fit is
        deferred whole; one whose placements don't fit keeps its cancels and defers the
        rest. Deferred markets are processed again next loop."""
        self._carry = set()
        if self.limiter is None:
            return ([c for _, cs, _ in groups for c in cs],
                    [p for _, _, ps in groups for p in ps])

        def best_edge(g):
            return max((_edge(r, o) for _, o, r in g[2] if r is not None), default=-math.inf)
        groups = sorted(groups, key=lambda g: (bool(g[2]), -best_edge(g)))

        def batches(n):   # 50 per batch request, plus one for a separate urgent batch
            return math.ceil(n / BATCH_LIMIT) + 1 if n else 0
        cancels, places = [], []
        for e, cs, ps in groups:
            if not self.limiter.fits(cancel=len(cancels) + len(cs), books=batches(len(places))):
                self._carry.add(e)
                continue
            cancels += cs
            if not self.limiter.fits(cancel=len(cancels), books=batches(len(places) + len(ps))):
                self._carry.add(e)
                continue
            places += ps
        if self._carry:
            log.info("rate budget: %d market(s) deferred to the next loop", len(self._carry))
        return cancels, places

    def _send(self, requests):
        requests = self.gate(requests)
        for r in requests:
            self.ex.submit_nowait(r)
        return requests

    # ---- go-live ramp (TICKET-043)

    def _ramp_filter(self, m, orders):
        """(skip reason or None, orders) for one market under the current stage: markets
        without fresh quotes on both venues or with the disagreement flag are skipped
        (our orders there cancelled); quotes dropped when takes only; sizes multiplied."""
        st = self.stage
        if st is None:
            return None, orders
        if not st.orders:
            return None, []
        if st.both_venues and len(set(m.fresh_venues) & {"kalshi", "polymarket"}) < 2:
            return "ramp_one_venue", []
        if st.no_disagreement and m.disagreement:
            return "ramp_disagreement", []
        out = []
        for o in orders:
            if o.kind == "quote" and not st.quotes:
                continue
            q = int(math.floor(o.quantity * st.size_mult + 1e-9))
            if q >= 1:
                out.append(o._replace(quantity=q))
        return None, out

    def _active(self, e):
        return (self.inv.shares(e, "yes") > 0 or self.inv.shares(e, "no") > 0
                or bool(self.inv.orders(e, bot_id=self.bot_id)))

    def _ramp_markets(self, groups):
        """At most max_markets markets with a position or orders: new markets are let in
        best edge first; the others keep their cancels and lose their placements."""
        st = self.stage
        if st is None or not st.max_markets:
            return groups
        active = {e for e in self.ids if self._active(e)}
        new = [g for g in groups if g[2] and g[0] not in active]
        room = max(st.max_markets - len(active), 0)
        new.sort(key=lambda g: -max(_edge(r, o) for _, o, r in g[2]))
        keep = {g[0] for g in new[:room]}
        out = []
        for g in groups:
            if g[2] and g[0] not in active and g[0] not in keep:
                g = (g[0], g[1], [])
            out.append(g)
        return out

    def _warm_allowance(self, wanted):
        if self.ramp is None or not wanted:
            return wanted
        return self.ramp.warm_allowance(wanted)    # wall clock, not the schedule's `now`


TradingBot = FairValueBot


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
        res = kill()
        print("cancel-all:", res)
        print(f"trading paused ({PAUSE_PATH}); `python src/trading_bot.py resume` to restart")
        from alerts import Alerter
        Alerter.from_env().send("KILL SWITCH", f"manual kill: cancel-all {res}; trading paused",
                                priority="urgent", tags=["octagonal_sign"])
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
