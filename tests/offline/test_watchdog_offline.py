"""Task watchdog (TICKET-037) and its alerts (TICKET-038)."""
import asyncio
from types import SimpleNamespace

from watchdog import Watchdog

CFG = {"interval": 10.0, "grace": 120.0, "max_age": {"executor": 30.0, "bot": 180.0},
       "ping_seconds": 60.0, "stale_share": 0.9}


class FakeTask:
    def __init__(self, name, done=False, exc=None, cancelled=False):
        self.name, self._done, self.exc, self._cancelled = name, done, exc, cancelled

    def get_name(self):
        return self.name

    def done(self):
        return self._done

    def cancelled(self):
        return self._cancelled

    def exception(self):
        return self.exc


class FakeAlerter:
    def __init__(self):
        self.sent, self.pings = [], []

    async def asend(self, title, message="", priority="default", key=None, tags=None):
        self.sent.append((title, priority, key))
        return True

    async def aping(self, kind=""):
        self.pings.append(kind)
        return True


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(tasks, t=1000.0, beats=None, **app):
    clock = Clock(t)
    beats = beats or {}
    base = {"executor": SimpleNamespace(last_beat=beats.get("executor")),
            "bot": SimpleNamespace(last_beat=beats.get("bot"), paused=False, last_markets={}),
            "limiter": SimpleNamespace(rate_limited=0)}
    base.update(app)
    stop, alerter = asyncio.Event(), FakeAlerter()
    return Watchdog(base, tasks, stop, alerter, cfg=CFG, clock=clock), base, stop, alerter, clock


async def test_dead_task_trips_with_its_exception():
    w, app, stop, al, _ = make([FakeTask("executor", done=True, exc=RuntimeError("boom")),
                                FakeTask("bot")], beats={"executor": 1000, "bot": 1000})
    bad = await w.check()
    assert bad and "executor ended: RuntimeError: boom" in bad[0]
    assert stop.is_set() and app["failed"] and "watchdog" in app["exit_reason"]
    assert al.sent[0][1] == "urgent" and al.pings == []


async def test_task_that_returned_or_was_cancelled_trips_too():
    w, *_ = make([FakeTask("state", done=True)])
    assert "state ended" in (await w.check())[0]
    w, *_ = make([FakeTask("cash", done=True, cancelled=True)])
    assert "cancelled" in (await w.check())[0]


async def test_stale_heartbeat_trips_and_fresh_one_does_not():
    w, app, stop, al, clock = make([FakeTask("executor"), FakeTask("bot")],
                                   beats={"executor": 1000.0, "bot": 1000.0})
    clock.t = 1025.0
    assert await w.check() == [] and not stop.is_set()
    clock.t = 1031.0                       # executor max 30 s
    bad = await w.check()
    assert len(bad) == 1 and "executor hung" in bad[0] and stop.is_set()


async def test_no_heartbeat_yet_counts_from_start_plus_grace():
    w, app, stop, al, clock = make([FakeTask("executor")])
    clock.t = 1000.0 + 120 + 29
    assert await w.check() == []
    clock.t = 1000.0 + 120 + 31
    assert await w.check() and stop.is_set()


async def test_tasks_without_max_age_are_only_checked_for_done():
    w, *_ = make([FakeTask("arb"), FakeTask("cash")], t=1000.0)
    w.clock.t = 1e6
    assert await w.check() == []


async def test_healthy_pings_at_most_every_ping_seconds():
    w, app, stop, al, clock = make([FakeTask("cash")])
    await w.check()
    clock.t += 30
    await w.check()
    clock.t += 31
    await w.check()
    assert al.pings == ["", ""] and al.sent == []


async def test_warnings_alert_without_stopping():
    stale = {str(i): SimpleNamespace(stale=i < 19) for i in range(20)}   # 19 of 20 stale
    w, app, stop, al, _ = make([FakeTask("cash")])
    app["bot"].paused = True
    app["bot"].last_markets = stale
    app["limiter"].rate_limited = 2
    assert await w.check() == [] and not stop.is_set() and not app.get("failed")
    assert {k for _, _, k in al.sent} == {"paused", "stale", "429"}
    al.sent.clear()
    await w.check()                        # pause and 429 alert on change only
    assert {k for _, _, k in al.sent} == {"stale"}


async def test_run_returns_after_a_trip():
    w, app, stop, al, _ = make([FakeTask("executor", done=True)])
    await asyncio.wait_for(w.run(), 1)
    assert stop.is_set() and w.tripped
