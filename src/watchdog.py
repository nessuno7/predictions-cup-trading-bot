"""Task watchdog (TICKET-037) and the alerts it raises (TICKET-038).

Every CONFIG["watchdog"]["interval"] s, for the tasks main.run() started:
    - a task that ended (exception, or returned) -> failure
    - a loop whose heartbeat (`last_beat`, time.monotonic()) is older than max_age[name]
      -> failure ("hung"); no heartbeat yet counts from start-up + grace
On failure: app["failed"] = True, app["exit_reason"], urgent alert, stop set. main.run()
then shuts down with cancel-all (even with --keep-orders) and the process exits with 2.

Alerts without stopping (halting on them is TICKET-015): the pause file / kill switch
(bot.paused goes True), almost every market with stale external books, new 429s. While
healthy it pings healthchecks.io every ping_seconds (dead-man switch).
"""
import asyncio
import logging
import time

from config import CONFIG

log = logging.getLogger("supermarket.watchdog")

# task name -> app key of the object holding last_beat
BEAT_OWNERS = {"executor": "executor", "inventory": "inventory", "bot": "bot",
               "delev": "delev", "recorder": "recorder", "arb": "arb"}


class Watchdog:
    def __init__(self, app, tasks, stop, alerter, cfg=None, clock=time.monotonic):
        self.app, self.tasks, self.stop = app, tasks, stop
        self.alerter = alerter
        self.cfg = cfg or CONFIG["watchdog"]
        self.clock = clock
        self.started = clock()
        self.last_ping = None
        self.was_paused = False
        self.seen_429 = app["limiter"].rate_limited if "limiter" in app else 0
        self.tripped = None

    # ---- checks

    def failures(self):
        """[reason] for every dead or hung task."""
        now, out = self.clock(), []
        for t in self.tasks:
            name = t.get_name()
            if t.done():
                exc = None if t.cancelled() else t.exception()
                out.append(f"task {name} ended"
                           + (f": {type(exc).__name__}: {exc}" if exc is not None
                              else " (cancelled)" if t.cancelled() else ""))
                continue
            limit = self.cfg["max_age"].get(name)
            if limit is None:
                continue
            owner = self.app.get(BEAT_OWNERS.get(name, name))
            beat = getattr(owner, "last_beat", None)
            age = now - beat if beat is not None else now - self.started - self.cfg["grace"]
            if age > limit:
                out.append(f"task {name} hung: no heartbeat for "
                           f"{now - (beat if beat is not None else self.started):.0f} s "
                           f"(max {limit:.0f})")
        return out

    def warnings(self):
        """[(key, title, message)] for conditions worth a phone alert but not a stop."""
        out = []
        bot = self.app.get("bot")
        paused = bool(getattr(bot, "paused", False))
        if paused and not self.was_paused:
            out.append(("paused", "trading paused",
                        "pause file / kill switch: every order cancelled, bots paused"))
        self.was_paused = paused
        markets = getattr(bot, "last_markets", None) or {}
        if markets:
            stale = sum(1 for m in markets.values() if getattr(m, "stale", False))
            if stale >= self.cfg["stale_share"] * len(markets):
                out.append(("stale", "external feeds stale",
                            f"{stale} of {len(markets)} markets have no fresh "
                            "Kalshi/Polymarket book: those markets are not traded"))
        lim = self.app.get("limiter")
        if lim is not None and lim.rate_limited > self.seen_429:
            out.append(("429", "rate limited (429)",
                        f"{lim.rate_limited - self.seen_429} new 429s, "
                        f"{lim.rate_limited} in total"))
            self.seen_429 = lim.rate_limited
        return out

    # ---- loop

    async def check(self):
        """One pass. Returns the failures (empty when healthy)."""
        bad = self.failures()
        if bad:
            reason = "; ".join(bad)
            self.tripped = reason
            log.critical("watchdog: %s -> cancel-all and exit", reason)
            self.app["failed"] = True
            self.app["exit_reason"] = f"watchdog: {reason}"
            await self.alerter.asend("WATCHDOG: bot stopped",
                                     f"{reason}. Cancelling every order and exiting.",
                                     priority="urgent", tags=["rotating_light"])
            self.stop.set()
            return bad
        for key, title, msg in self.warnings():
            await self.alerter.asend(title, msg, priority="high", key=key, tags=["warning"])
        now = self.clock()
        if self.last_ping is None or now - self.last_ping >= self.cfg["ping_seconds"]:
            self.last_ping = now
            await self.alerter.aping()
        return bad

    async def run(self):
        while not self.stop.is_set():
            try:
                if await self.check():
                    return
            except Exception:
                log.exception("watchdog check failed")
            await asyncio.sleep(self.cfg["interval"])
