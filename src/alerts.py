"""Phone alerts (TICKET-038): ntfy.sh push + healthchecks.io dead-man switch.

.env (project root) or environment:
    NTFY_TOPIC        ntfy topic the phone app subscribes to (a long random name: anyone
                      who knows it can read the alerts)
    NTFY_SERVER       optional, default https://ntfy.sh
    HEALTHCHECK_URL   healthchecks.io ping URL (https://hc-ping.com/<uuid>); the bot pings it
                      every minute while healthy, the service alerts when the pings stop
                      (crash, PC asleep, network down)
A missing key disables that channel. Sending never raises and never blocks the loop for
long (5 s timeout, called through asyncio.to_thread from async code).

    python -m src.alerts test      send a test notification and a ping
"""
import asyncio
import logging
import os
import sys
import time
import urllib.request
from pathlib import Path

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from supermarket_client import load_env  # noqa: E402

log = logging.getLogger("supermarket.alerts")

DEFAULT_SERVER = "https://ntfy.sh"
TIMEOUT = 5.0
DEDUP_SECONDS = 600.0        # the same key alerts at most this often
PRIORITIES = ("min", "low", "default", "high", "urgent")


def http_post(url, data=None, headers=None, timeout=TIMEOUT):
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def _header(text):
    """HTTP header values must be latin-1; keep titles plain ASCII."""
    return str(text).encode("ascii", "replace").decode("ascii")


class Alerter:
    def __init__(self, topic=None, server=None, hc_url=None, enabled=True, prefix="",
                 post=None, clock=time.time, dedup=DEDUP_SECONDS):
        self.topic = topic or None
        self.server = (server or DEFAULT_SERVER).rstrip("/")
        self.hc_url = (hc_url or "").rstrip("/") or None
        self.enabled = enabled
        self.prefix = prefix
        self.post = post if post is not None else http_post
        self.clock = clock
        self.dedup = dedup
        self.last_sent = {}      # key -> time of the last alert
        self.sent = 0
        self.failed = 0
        if enabled and not self.topic:
            log.warning("alerts: NTFY_TOPIC not set, no phone notifications")
        if enabled and not self.hc_url:
            log.warning("alerts: HEALTHCHECK_URL not set, no dead-man switch")

    @classmethod
    def from_env(cls, enabled=True, prefix="", **kw):
        load_env()
        return cls(os.environ.get("NTFY_TOPIC"), os.environ.get("NTFY_SERVER"),
                   os.environ.get("HEALTHCHECK_URL"), enabled=enabled, prefix=prefix, **kw)

    def describe(self):
        if not self.enabled:
            return "alerts off"
        return (f"alerts: ntfy {'on' if self.topic else 'OFF'}, "
                f"healthchecks {'on' if self.hc_url else 'OFF'}")

    def send(self, title, message="", priority="default", key=None, tags=None):
        """Push a notification. `key`: at most one alert per key every `dedup` s.
        Returns True if it was sent."""
        log.log(logging.WARNING if priority in ("high", "urgent") else logging.INFO,
                "alert [%s] %s: %s", priority, title, message)
        if not self.enabled or not self.topic:
            return False
        if key is not None:
            now = self.clock()
            last = self.last_sent.get(key)
            if last is not None and now - last < self.dedup:
                return False
            self.last_sent[key] = now
        headers = {"Title": _header(self.prefix + title),
                   "Priority": priority if priority in PRIORITIES else "default"}
        if tags:
            headers["Tags"] = _header(",".join(tags))
        try:
            self.post(f"{self.server}/{self.topic}", (message or title).encode("utf-8"),
                      headers)
            self.sent += 1
            return True
        except Exception as e:
            self.failed += 1
            log.error("alert not sent (%s): %s", title, e)
            return False

    def ping(self, kind=""):
        """healthchecks.io: "" = alive, "start", "fail". Returns True if it went out."""
        if not self.enabled or not self.hc_url:
            return False
        try:
            self.post(f"{self.hc_url}/{kind}" if kind else self.hc_url, None, {})
            return True
        except Exception as e:
            log.warning("healthcheck ping%s failed: %s", f" ({kind})" if kind else "", e)
            return False

    async def asend(self, *a, **kw):
        return await asyncio.to_thread(self.send, *a, **kw)

    async def aping(self, kind=""):
        return await asyncio.to_thread(self.ping, kind)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] != ["test"]:
        print(__doc__)
        return
    logging.basicConfig(level=logging.INFO)
    a = Alerter.from_env()
    print(a.describe())
    print("notification sent:", a.send("test alert", "SIG trading bot: alerts work",
                                       priority="high", tags=["white_check_mark"]))
    print("healthcheck ping:", a.ping())


if __name__ == "__main__":
    main()
