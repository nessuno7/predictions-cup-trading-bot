"""Go-live ramp (TICKET-043): what the bots may do at each stage.

    stage 0  verification: no bot order at all (cancels still go out)
    stage 1  first live hour: sizes x0.10, at most 20 markets, only markets with fresh
             quotes on BOTH external venues and no disagreement flag, takes only (no
             quoting), committed capital <= 25% of the starting balance (new buys only, TICKET-058)
    stage 2  sizes x0.5, quoting, every eligible market, normal capital schedule
    stage 3  full size

The stage lives in a file (CONFIG["ramp"]["stage_path"], default src/files/STAGE) that only
the command writes:

    python -m src.main --stage N            set the stage (a running bot reads it each loop)
    python -m src.main --live --stage N     set it and start trading

Nothing in the bot ever advances it. A missing or unreadable file means stage 0. A dry run
uses a fixed in-memory stage (--stage N, default 3) and never touches the file.

Start-up warm-up (every stage): the first loop's orders are not fired in one burst. The
number of new placements allowed by time t after the first planned placement is
N0 * t / warmup_seconds (N0 = placements the first loop wanted, at least one per loop),
highest edge first; the rest are deferred to later loops. Cancels are never held back.
"""
import logging
import math
import time
from pathlib import Path
from typing import NamedTuple

from config import CONFIG

log = logging.getLogger("supermarket.ramp")

ROOT = Path(__file__).resolve().parents[1]
STAGES = (0, 1, 2, 3)


class Stage(NamedTuple):
    stage: int
    orders: bool                 # may the bots place orders at all
    size_mult: float             # multiplies every fair-value order size
    max_markets: int | None      # markets the fair-value bot may be active in
    both_venues: bool            # require fresh Kalshi AND Polymarket quotes
    no_disagreement: bool        # skip markets with the model disagreement flag
    quotes: bool                 # resting quotes allowed (False: takes only)
    committed_share: float | None   # committed capital cap (share of starting balance)
    bots: tuple                  # bot ids allowed to place orders


def stage_params(n, cfg=None):
    cfg = cfg or CONFIG["ramp"]
    s = cfg["stages"][int(n)]
    return Stage(int(n), s["orders"], s["size_mult"], s["max_markets"], s["both_venues"],
                 s["no_disagreement"], s["quotes"], s["committed_share"], tuple(s["bots"]))


def stage_path(cfg=None):
    return ROOT / (cfg or CONFIG["ramp"])["stage_path"]


def read_stage(path=None):
    """Stage in the file; 0 if missing or invalid (never more permissive by accident)."""
    path = Path(path or stage_path())
    try:
        n = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0
    return n if n in STAGES else 0


def write_stage(n, path=None):
    """Only the `--stage N` command calls this."""
    n = int(n)
    if n not in STAGES:
        raise ValueError(f"stage must be one of {STAGES}, got {n}")
    path = Path(path or stage_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(f"{n}\n", encoding="utf-8")
    tmp.replace(path)
    return n


class Ramp:
    """Current stage for the bots. fixed: a stage that ignores the file (dry run, tests)."""

    def __init__(self, path=None, fixed=None, cfg=None, clock=time.time, pause_path=None):
        self.cfg = cfg or CONFIG["ramp"]
        self.path = Path(path) if path else stage_path(self.cfg)
        self.fixed = fixed
        self.pause_path = Path(pause_path) if pause_path else None   # kill switch file
        self.clock = clock
        self._last = None
        # warm-up
        self.warmup_seconds = float(self.cfg["warmup_seconds"])
        self.warm_start = None       # time of the first loop that wanted placements
        self.warm_n0 = 0
        self.warm_placed = 0

    def stage(self):
        n = self.fixed if self.fixed is not None else read_stage(self.path)
        if n != self._last:
            p = stage_params(n, self.cfg)
            log.warning("ramp: stage %s (%s)", n, describe(p))
            self._last = n
        return stage_params(n, self.cfg)

    def paused(self):
        return self.pause_path is not None and self.pause_path.exists()

    def allows(self, bot_id):
        s = self.stage()
        return s.orders and bot_id in s.bots and not self.paused()

    def halted(self):
        """No bot may place orders: pause file present or a stage without orders. Checked
        again by the client right before a placement goes on the wire (TICKET-057)."""
        return self.paused() or not self.stage().orders

    # ---- start-up warm-up

    def warm_allowance(self, wanted, now=None):
        """How many of `wanted` new placements (sorted best edge first) may go out now."""
        if wanted <= 0:
            return 0
        now = self.clock() if now is None else now
        if self.warm_start is None:
            self.warm_start, self.warm_n0 = now, wanted
            log.warning("ramp: start-up warm-up, %d placements spread over %.0f s",
                        wanted, self.warmup_seconds)
        t = now - self.warm_start
        if t >= self.warmup_seconds:
            return wanted
        allowed = max(math.floor(self.warm_n0 * t / self.warmup_seconds) - self.warm_placed, 0)
        if self.warm_placed == 0:
            allowed = max(allowed, 1)
        return min(wanted, allowed)

    def warm_sent(self, n):
        self.warm_placed += n

    def warming(self, now=None):
        now = self.clock() if now is None else now
        return self.warm_start is None or now - self.warm_start < self.warmup_seconds


def describe(s):
    if not s.orders:
        return "no bot orders"
    parts = [f"size x{s.size_mult:g}",
             f"max {s.max_markets} markets" if s.max_markets else "all eligible markets",
             "both venues fresh" if s.both_venues else None,
             "no disagreement" if s.no_disagreement else None,
             "quotes" if s.quotes else "takes only",
             f"committed <= {s.committed_share:.0%}" if s.committed_share is not None
             else "normal capital schedule",
             "bots " + ",".join(s.bots)]
    return ", ".join(p for p in parts if p)
