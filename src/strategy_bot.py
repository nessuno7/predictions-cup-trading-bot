"""Strategy bot base class and the realtime router (TICKET-004).

A bot reads market data and fair values, builds complete OrderRequests, passes each
through the caps and waits for the executor's reply before deciding its next step:

    size(req)           max_exposure (class, national, capital class) then the capital
                        check; returns the quantity that fits, 0 if none
    send(reqs)          submit; a sized place is counted as pending in the inventory
    wait_replies(reqs)  await the accepted / rejected report of each (other reports -
                        fills, order updates - go to on_report on the way)

Market data reaches the bots through ONE RealtimeFeed (the executor only forwards orders
and their reports):

    router = FeedRouter(loop)
    feed = RealtimeFeed(client, sink=router.sink)
    router.add(executor.feed_events.put_nowait, kinds={"account", "resync"})
    router.add(books.on_event, kinds={"market", "resync"})
    router.add(bot.on_event, kinds=bot.wants)
"""
import asyncio
import logging
import math
import time

log = logging.getLogger("supermarket.strategy")

REPLY_KINDS = ("accepted", "rejected")
CANCEL_OPS = ("cancel", "cancel_all", "cancel_everything")


class FeedRouter:
    """Fan realtime Events out to whoever wants them, on the asyncio loop."""

    def __init__(self, loop=None):
        self.loop = loop
        self.routes = []      # (kinds, fn)

    def add(self, fn, kinds):
        self.routes.append((frozenset(kinds), fn))

    def sink(self, ev):
        """Called from the feed thread."""
        if self.loop is None:
            self.dispatch(ev)
        else:
            self.loop.call_soon_threadsafe(self.dispatch, ev)

    def dispatch(self, ev):
        for kinds, fn in self.routes:
            if ev.kind in kinds:
                try:
                    fn(ev)
                except Exception:
                    log.exception("route %r failed on %s", fn, ev.kind)


class StrategyBot:
    wants = frozenset()          # realtime Event kinds this bot reads (FeedRouter)

    def __init__(self, bot_id, executor, inventory, capital, limiter=None,
                 clock=time.time, reply_timeout=15.0):
        self.bot_id = bot_id
        self.ex, self.inv, self.cap = executor, inventory, capital
        self.limiter = limiter
        self.clock = clock
        self.reply_timeout = reply_timeout
        self.inbox = executor.register(bot_id)
        self.events = asyncio.Queue()
        self.replies = {}            # request_id -> accepted / rejected report
        self.ramp = None             # ramp.Ramp: go-live stage gate (TICKET-043), set by main
        self.last_beat = None        # time.monotonic() of the last loop pass (watchdog)
        # Skip steps until the inventory has synced once in this process: the state
        # loaded from disk can list orders that no longer exist (set by main).
        self.wait_first_sync = False

    # ---- market data

    def on_event(self, ev):
        if ev.kind in self.wants:
            self.events.put_nowait(ev)

    # ---- sizing

    def size(self, req, now=None):
        """(quantity that fits, binding) for a place OrderRequest: the smaller of
        max_exposure and the capital check, floored to whole shares."""
        qty = float(req.params["quantity"])
        room = self.inv.max_exposure(req)
        capital = self.cap.check(req, now)
        fit = min(qty, room["max_quantity"], capital["max_quantity"])
        binding = (room["binding"] if room["max_quantity"] <= capital["max_quantity"]
                   else capital["binding"])
        return int(math.floor(fit + 1e-9)), (binding if fit < qty else None)

    def sized(self, req, now=None):
        """The request shrunk to fit (quantity set), or None if nothing fits."""
        qty, _ = self.size(req, now)
        if qty < 1:
            return None
        req.params["quantity"] = qty
        return req

    # ---- sending

    def gate(self, requests):
        """Drop placements when the go-live stage doesn't allow this bot to place orders
        (cancels always pass)."""
        if self.ramp is None or self.ramp.allows(self.bot_id):
            return list(requests)
        dropped = [r for r in requests if r.op not in CANCEL_OPS]
        if dropped:
            log.info("%s: stage %s, %d placement(s) not sent", self.bot_id,
                     self.ramp.stage().stage, len(dropped))
        return [r for r in requests if r.op in CANCEL_OPS]

    def send(self, requests):
        requests = self.gate(requests)
        for r in requests:
            if r.op == "place":
                self.inv.add_pending(r)
            self.ex.submit_nowait(r)
        return requests

    def on_report(self, report):
        """Fill / order update / settlement for one of this bot's orders (the inventory
        tracks positions already; override to react)."""

    def _take_inbox(self):
        while not self.inbox.empty():
            rep = self.inbox.get_nowait()
            if rep.kind in REPLY_KINDS and rep.request_id is not None:
                self.replies[rep.request_id] = rep
            else:
                self.on_report(rep)

    async def wait_replies(self, requests, timeout=None):
        """{request_id: report} once every request has its accepted / rejected reply, or
        what arrived before `timeout` (missing ones are logged)."""
        want = {r.request_id for r in requests}
        timeout = self.reply_timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout
        while True:
            self._take_inbox()
            if want <= self.replies.keys():
                break
            left = deadline - time.monotonic()
            if left <= 0:
                log.warning("%s: %d of %d replies missing after %.0f s", self.bot_id,
                            len(want - self.replies.keys()), len(want), timeout)
                break
            try:
                rep = await asyncio.wait_for(self.inbox.get(), left)
            except asyncio.TimeoutError:
                continue
            if rep.kind in REPLY_KINDS and rep.request_id is not None:
                self.replies[rep.request_id] = rep
            else:
                self.on_report(rep)
        return {rid: self.replies.pop(rid) for rid in want if rid in self.replies}

    async def send_and_wait(self, requests, timeout=None):
        self.send(requests)
        return await self.wait_replies(requests, timeout)

    # ---- loop

    async def step(self, now=None):
        """One decision; returns the requests sent. Subclasses implement it."""
        raise NotImplementedError

    async def run(self, interval=5.0):
        while True:
            self.last_beat = time.monotonic()
            if self.wait_first_sync and not getattr(self.inv, "synced_this_run", True):
                await asyncio.sleep(min(interval, 1.0))
                continue
            try:
                sent = await self.step()
                if sent:
                    await self.wait_replies(sent)
            except Exception:
                log.exception("%s: step failed", self.bot_id)
            self._take_inbox()
            await asyncio.sleep(interval)
