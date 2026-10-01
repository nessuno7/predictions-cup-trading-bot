"""Client-side rate limiter for the Super Market API (TICKET-025).

Server behaviour measured on 2026-09-30: 100 requests per FIXED 60 s window per API key;
the window starts at the first request and resets all at once (~60.2 s later); no
X-RateLimit headers on 200s. The key is shared by everything that uses it, so every API
caller (inventory sync, capital, executor, bots, realtime token) must live in ONE process
and share ONE limiter (src/main.py). The dashboard reads state files, never the API.

The limiter mirrors that window locally and makes requests wait BEFORE the limit:

    usable = limit - margin = 95 per window, split into pools
        cancel   reserve 20; may also borrow whatever the other pools leave unused
        sync     10   (positions, open orders, balance, account, realtime token)
        books    the rest (65): order books / prices AND new orders (batch, multi-leg)
    a non-cancel pool can never eat into the part of the cancel reserve still unused.

On a 429 anyway (another process, a restart mid-window, clock drift): every non-cancel
pool pauses until the window resets; cancels keep their reserve.

    lim = RateLimiter()
    sm = SuperMarket(..., limiter=lim)        # every HTTP attempt goes through lim
    lim.available("books")                    # how many more this window, without waiting
    with use_pool("cancel"): sm.get_order(x)  # override the pool picked from the path
"""
import contextlib
import contextvars
import logging
import re
import threading
import time
from collections import deque

from config import CONFIG

log = logging.getLogger("supermarket.ratelimit")

CANCEL, SYNC, BOOKS = "cancel", "sync", "books"
POOLS = (CANCEL, SYNC, BOOKS)

_pool_override = contextvars.ContextVar("rate_pool", default=None)

_CANCEL_PATH = re.compile(r"^/orders/(cancel-all|[^/]+)$")
_BOOK_PATH = re.compile(r"^/(exchanges|markets)(/|$)|^/tournaments/[^/]+/markets(/|$)")


@contextlib.contextmanager
def use_pool(pool):
    """Count the requests made inside the block against `pool` (thread / task local;
    asyncio.to_thread copies it into the worker thread)."""
    token = _pool_override.set(pool)
    try:
        yield
    finally:
        _pool_override.reset(token)


def pool_for(method, path):
    """Pool of one request: the override if set, else from the method and path."""
    forced = _pool_override.get()
    if forced is not None:
        return forced
    method = method.upper()
    path = path.split("?", 1)[0]
    if method == "DELETE" and _CANCEL_PATH.match(path):
        return CANCEL
    if method == "POST" and path == "/orders/cancel-all":
        return CANCEL
    if method == "POST" and path.startswith("/orders"):
        return BOOKS          # new orders share the books pool
    if method == "GET" and _BOOK_PATH.match(path):
        return BOOKS
    return SYNC


class RateLimiter:
    def __init__(self, limit=None, margin=None, window=None, cancel_reserve=None,
                 sync_cap=None, clock=time.monotonic, sleep=time.sleep,
                 warn_windows=None):
        cfg = CONFIG["rate_limit"]
        self.limit = cfg["limit"] if limit is None else limit
        self.margin = cfg["margin"] if margin is None else margin
        self.window = cfg["window_seconds"] if window is None else window
        self.usable = self.limit - self.margin
        cancel = cfg["cancel_reserve"] if cancel_reserve is None else cancel_reserve
        sync = cfg["sync_cap"] if sync_cap is None else sync_cap
        self.caps = {CANCEL: cancel, SYNC: sync, BOOKS: self.usable - cancel - sync}
        self.sync_floor = min(cfg.get("sync_floor", 0), sync)
        if self.caps[BOOKS] <= 0:
            raise ValueError("cancel reserve + sync cap leave nothing for books / orders")
        self.clock, self._sleep = clock, sleep
        # warn when a pool ran dry in at least k of the last n windows
        self.warn_k, self.warn_n = warn_windows or cfg["warn_exhausted"]
        self._lock = threading.Lock()
        self.window_start = None
        self.window_end = None
        self.used = dict.fromkeys(POOLS, 0)
        self.denied = dict.fromkeys(POOLS, 0)     # attempts that had to wait this window
        self.blocked_until = 0.0                  # non-cancel pools paused (after a 429)
        self.rate_limited = 0                     # 429s seen in total
        self.waits = dict.fromkeys(POOLS, 0)      # acquire() calls that slept, in total
        self.history = deque(maxlen=max(self.warn_n, 10))   # closed windows
        self.total = dict.fromkeys(POOLS, 0)

    # ------------------------------------------------------------------ window

    def _roll(self, now):
        if self.window_end is not None and now < self.window_end:
            return
        if self.window_start is not None:
            self._close_window()
        self.window_start = self.window_end = None
        self.used = dict.fromkeys(POOLS, 0)
        self.denied = dict.fromkeys(POOLS, 0)

    def _open_if_needed(self, now):
        if self.window_start is None:
            self.window_start, self.window_end = now, now + self.window

    def _close_window(self):
        rec = {"start": self.window_start, "used": dict(self.used),
               "exhausted": [p for p in POOLS if self.denied[p]]}
        self.history.append(rec)
        log.info("rate budget window: %s total %d/%d%s",
                 " ".join(f"{p} {self.used[p]}/{self.caps[p]}" for p in POOLS),
                 sum(self.used.values()), self.usable,
                 f"; exhausted: {', '.join(rec['exhausted'])}" if rec["exhausted"] else "")
        recent = list(self.history)[-self.warn_n:]
        for p in POOLS:
            n = sum(p in w["exhausted"] for w in recent)
            if len(recent) >= self.warn_n and n >= self.warn_k and p in rec["exhausted"]:
                log.warning("rate pool %r exhausted in %d of the last %d windows", p, n,
                            len(recent))

    # ------------------------------------------------------------------ budget

    def _room(self, pool, now, used=None):
        """Requests `pool` can still make in this window (0 if it must wait)."""
        used = self.used if used is None else used
        left = self.usable - sum(used.values())
        if pool == CANCEL:
            if now < self.blocked_until:   # after a 429: only the cancel reserve
                return max(min(self.caps[CANCEL] - used[CANCEL], left), 0)
            # reserve + borrow from the others, except the sync floor (TICKET-044): the
            # REST sync must still get through when cancels are heavy
            reserve_left = max(self.caps[CANCEL] - used[CANCEL], 0)
            floor_left = max(self.sync_floor - used[SYNC], 0)
            return max(min(left, max(reserve_left, left - floor_left)), 0)
        if now < self.blocked_until:
            return 0
        reserve_left = max(self.caps[CANCEL] - used[CANCEL], 0)
        return max(min(self.caps[pool] - used[pool], left - reserve_left), 0)

    def fits(self, cancel=0, sync=0, books=0, now=None):
        """True if this many requests per pool can all go in the current window
        together (cancels first: what they borrow is no longer there for the others)."""
        with self._lock:
            now = self.clock() if now is None else now
            self._roll(now)
            used = dict(self.used)
            for pool, n in ((CANCEL, cancel), (SYNC, sync), (BOOKS, books)):
                if n > self._room(pool, now, used):
                    return False
                used[pool] += n
            return True

    def available(self, pool, now=None):
        """How many more `pool` requests fit in the current window without waiting."""
        with self._lock:
            now = self.clock() if now is None else now
            self._roll(now)
            return self._room(pool, now)

    def try_acquire(self, pool, now=None):
        """Take one slot if there is room; never waits."""
        if pool not in self.caps:
            raise ValueError(f"unknown pool {pool!r}")
        with self._lock:
            now = self.clock() if now is None else now
            self._roll(now)
            if self._room(pool, now) <= 0:
                self.denied[pool] += 1
                return False
            self._open_if_needed(now)
            self.used[pool] += 1
            self.total[pool] += 1
            return True

    def wait_time(self, pool, now=None):
        """Seconds until `pool` may have room again (0 if it has room now)."""
        with self._lock:
            now = self.clock() if now is None else now
            self._roll(now)
            if self._room(pool, now) > 0:
                return 0.0
            ends = [t for t in (self.window_end, self.blocked_until) if t and t > now]
            return max(max(ends) - now, 0.0) if ends else 0.0

    def acquire(self, pool, timeout=None):
        """Wait until `pool` has room, then take one slot. Returns the seconds waited.
        Raises TimeoutError if `timeout` passes first."""
        start = self.clock()
        waited = False
        while not self.try_acquire(pool):
            if not waited:
                waited = True
                with self._lock:
                    self.waits[pool] += 1
            wait = self.wait_time(pool)
            if timeout is not None and self.clock() - start + wait > timeout:
                raise TimeoutError(f"rate pool {pool!r}: no room within {timeout}s")
            self._sleep(min(max(wait, 0.01), 1.0))
        return self.clock() - start

    def on_429(self, retry_after=None, pool=None):
        """The server refused a request: pause every non-cancel pool until the window
        resets. If our own count says the window still had room, our window is not the
        server's (restart, another process): trust Retry-After and treat the window as
        full until then."""
        with self._lock:
            now = self.clock()
            self.rate_limited += 1
            self._roll(now)
            self._open_if_needed(now)
            if sum(self.used.values()) < self.usable:
                wait = self.window if retry_after is None else min(retry_after, self.window)
                self.window_end = max(now + wait, now + 0.5)
                # stop the others; the cancel reserve stays as it was
                for p in (SYNC, BOOKS):
                    self.used[p] = max(self.used[p], self.caps[p])
            self.blocked_until = max(self.blocked_until, self.window_end)
            log.warning("429 from the server (%s pool, Retry-After %s): non-cancel pools "
                        "paused for %.1f s", pool, retry_after, self.blocked_until - now)

    # ------------------------------------------------------------------ reporting

    def stats(self, now=None):
        """Budget use for the state file / dashboard."""
        with self._lock:
            now = self.clock() if now is None else now
            self._roll(now)
            return {
                "usable": self.usable, "caps": dict(self.caps), "used": dict(self.used),
                "available": {p: self._room(p, now) for p in POOLS},
                "window_left": (max(self.window_end - now, 0.0)
                                if self.window_end is not None else None),
                "blocked_for": max(self.blocked_until - now, 0.0),
                "rate_limited": self.rate_limited, "waits": dict(self.waits),
                "total": dict(self.total),
                "last_windows": [{"used": w["used"], "exhausted": w["exhausted"]}
                                 for w in list(self.history)[-5:]],
            }
