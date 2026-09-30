"""Fair value of a Super Market exchange from the Kalshi and Polymarket books.

The one place strategies ask for it:

    from fair_value import FairValue
    fv = FairValue()
    est = fv.estimate("959")          # Estimate(fv_prob, fv_logit, uncertainty, diagnostics)
    fv("959")                         # just fv_prob (YES, in [0, 1]) or None
    fv.many(["959", "1077"])          # {exchange_id: fv_prob}, one bulk fetch per venue

    # or one exchange with a state you keep yourself:
    from fair_value import FilterState, fair_value
    state = FilterState()
    fv_prob, fv_logit, uncertainty, diagnostics = fair_value("959", state)

Per call, for each venue (order_books.py gives the YES bid / ask and sizes):
  1. drop the venue if its book is older than stale_after or not 0 < bid < ask < 1;
  2. microprice = (bid·ask_size + ask·bid_size) / (bid_size + ask_size): the heavier
     side pushes the price towards the other one;
  3. clip bid, ask, micro to [clip, 1 - clip], go to logit space:
     x = logit(micro), spread = logit(ask) - logit(bid);
  4. weight w = trust[venue] · depth_factor / spread² (tighter book, more weight).
Venues are averaged: z = Σw·x / Σw, with observation variance R = r_scale / Σw.
z then goes through a 1-D Kalman filter in logit space (state = FilterState):
  predict P += q·dt; innovation v = z - x; if v² > k²(P + R) it is news: P += v²
  so the estimate jumps to the new level; K = P / (P + R); x += K·v; P *= 1 - K.
With no valid venue the previous estimate is returned, P grown by q·dt, flagged stale.

fv_prob = sigmoid(x); uncertainty = (sigmoid(x - 2√P), sigmoid(x + 2√P)).
The default Params are a first guess, not tuned yet (TICKET-023).
"""
import math
import time
from dataclasses import dataclass, field
from typing import NamedTuple

from order_books import OrderBooks


@dataclass
class Params:
    q: float = 1e-6                 # logit variance added per second (drift)
    r_scale: float = 1.0            # R = r_scale / Σw
    k: float = 3.0                  # jump if |innovation| > k standard deviations
    stale_after: float = 60.0       # seconds; older books are dropped
    clip: float = 0.01              # probabilities clipped to [clip, 1 - clip]
    min_logit_spread: float = 0.04  # ~1¢ at 0.50; caps the weight of a clipped book
    depth_target: float | None = None  # contracts near the top for full weight; None = off
    trust: dict = field(default_factory=lambda: {"kalshi": 1.0, "polymarket": 1.0})


@dataclass
class FilterState:
    x: float | None = None   # logit estimate
    P: float | None = None   # its variance
    t: float | None = None   # time.time() of the last update


class Estimate(NamedTuple):
    fv_prob: float | None          # YES fair value in [0, 1]
    fv_logit: float | None
    uncertainty: tuple | None      # (low, high) probability band, ±2 sd
    diagnostics: dict


def logit(p):
    return math.log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + math.exp(-x))


def venue_observation(book, now, params):
    """(x, logit_spread, weight, micro) of one venue's book, or a string saying why not."""
    if now - book.timestamp > params.stale_after:
        return f"stale ({now - book.timestamp:.0f}s)"
    if not (0 < book.bid < book.ask < 1) or book.bid_size <= 0 or book.ask_size <= 0:
        return "bad book"
    lo, hi = params.clip, 1 - params.clip
    clip = lambda p: min(max(p, lo), hi)
    micro = (book.bid * book.ask_size + book.ask * book.bid_size) / (book.bid_size + book.ask_size)
    spread = max(logit(clip(book.ask)) - logit(clip(book.bid)), params.min_logit_spread)
    weight = params.trust.get(book.venue, 1.0) / spread ** 2
    if params.depth_target:
        weight *= min(1.0, book.near_size / params.depth_target)
    return logit(clip(micro)), spread, weight, micro


def estimate(books, state, now=None, params=None):
    """Update `state` in place with the venue books of one exchange; return the Estimate."""
    params = params or Params()
    now = time.time() if now is None else now
    dt = 0.0 if state.t is None else max(0.0, now - state.t)
    diag = {"venues": {}, "z": None, "R": None, "innovation": None,
            "jump": False, "stale": False, "dt": dt}

    num = den = 0.0
    for book in books:
        obs = venue_observation(book, now, params)
        if isinstance(obs, str):
            diag["venues"][book.venue] = {"dropped": obs}
            continue
        x, spread, w, micro = obs
        diag["venues"][book.venue] = {"bid": book.bid, "ask": book.ask, "micro": micro,
                                      "logit": x, "logit_spread": spread, "weight": w}
        num += w * x
        den += w

    if den == 0:  # no valid venue: keep the old estimate, less sure of it
        diag["stale"] = True
        if state.x is None:
            return Estimate(None, None, None, diag)
        state.P += params.q * dt
        state.t = now
        return _output(state, diag)

    z, R = num / den, params.r_scale / den
    diag.update(z=z, R=R)
    if state.x is None:  # first observation: start from it
        state.x, state.P = z, R
    else:
        P = state.P + params.q * dt
        v = z - state.x
        diag["innovation"] = v
        if v * v > params.k ** 2 * (P + R):
            diag["jump"] = True
            P += v * v
        K = P / (P + R)
        state.x += K * v
        state.P = (1 - K) * P
    state.t = now
    return _output(state, diag)


def _output(state, diag):
    sd = math.sqrt(state.P)
    diag["P"] = state.P
    band = (sigmoid(state.x - 2 * sd), sigmoid(state.x + 2 * sd))
    return Estimate(sigmoid(state.x), state.x, band, diag)


class FairValue:
    """Keeps one FilterState per exchange between calls."""

    def __init__(self, books=None, params=None):
        self.books = books or OrderBooks()
        self.params = params or Params()
        self.states = {}  # exchange_id -> FilterState

    def estimate(self, exchange_id):
        return self.estimates([exchange_id])[str(exchange_id)]

    def estimates(self, exchange_ids):
        """{exchange_id: Estimate}, one bulk book fetch per venue."""
        books = self.books.many(exchange_ids)
        out = {}
        for e in map(str, exchange_ids):
            state = self.states.setdefault(e, FilterState())
            out[e] = estimate(books.get(e, []), state, params=self.params)
        return out

    def __call__(self, exchange_id):
        """YES fair value of a Super Market exchange, or None if unknown."""
        return self.estimate(exchange_id).fv_prob

    def many(self, exchange_ids):
        """{exchange_id: YES fair value or None}."""
        return {e: est.fv_prob for e, est in self.estimates(exchange_ids).items()}


_books = None


def fair_value(exchange_id, state, books=None, params=None):
    """(fv_prob, fv_logit, uncertainty, diagnostics) of one exchange; updates `state`."""
    global _books
    if books is None:
        _books = _books or OrderBooks()
        books = _books
    return estimate(books.for_exchange(exchange_id), state, params=params)


if __name__ == "__main__":
    fv = FairValue()
    ests = fv.estimates(list(fv.books.by_exchange))
    print(f"{'exch':>5}  {'fv':>6}  {'band':<13}  {'kalshi':>6} {'poly':>6}  title")
    for e in sorted(ests, key=int):
        est = ests[e]
        micro = {v: d.get("micro") for v, d in est.diagnostics["venues"].items()}
        fmt = lambda p: "  -   " if p is None else f"{p:6.3f}"
        band = "" if est.uncertainty is None else f"{est.uncertainty[0]:.3f}-{est.uncertainty[1]:.3f}"
        print(f"{e:>5}  {fmt(est.fv_prob)}  {band:<13}  {fmt(micro.get('kalshi'))} "
              f"{fmt(micro.get('polymarket'))}  {fv.books.by_exchange[e]['title']}")
