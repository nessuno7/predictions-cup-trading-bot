"""Phone alerts: ntfy.sh + healthchecks.io (TICKET-038). No network: `post` is injected."""
import alerts
from alerts import Alerter


class Post:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, url, data=None, headers=None):
        self.calls.append((url, data, headers))
        if self.fail:
            raise OSError("network down")
        return 200


def test_send_posts_to_the_topic_with_title_and_priority():
    post = Post()
    a = Alerter("my-topic", hc_url="https://hc-ping.com/abc/", post=post, prefix="[dry run] ")
    assert a.send("bot stopped — now", "reason", priority="urgent", tags=["warning"])
    url, data, headers = post.calls[0]
    assert url == "https://ntfy.sh/my-topic" and data == b"reason"
    assert headers["Priority"] == "urgent" and headers["Tags"] == "warning"
    assert headers["Title"].startswith("[dry run] bot stopped") and headers["Title"].isascii()


def test_ping_kinds():
    post = Post()
    a = Alerter(None, hc_url="https://hc-ping.com/abc", post=post)
    assert a.ping() and a.ping("start") and a.ping("fail")
    assert [c[0] for c in post.calls] == ["https://hc-ping.com/abc",
                                          "https://hc-ping.com/abc/start",
                                          "https://hc-ping.com/abc/fail"]
    assert post.calls[0][1] is None


def test_missing_keys_or_disabled_send_nothing():
    post = Post()
    assert not Alerter(None, None, None, post=post).send("x")
    assert not Alerter(None, None, None, post=post).ping()
    off = Alerter("t", hc_url="https://hc", enabled=False, post=post)
    assert not off.send("x") and not off.ping()
    assert post.calls == []


def test_from_env(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "t1")
    monkeypatch.setenv("NTFY_SERVER", "https://ntfy.example/")
    monkeypatch.setenv("HEALTHCHECK_URL", "https://hc-ping.com/u")
    post = Post()
    a = Alerter.from_env(post=post)
    a.send("hi")
    assert post.calls[0][0] == "https://ntfy.example/t1" and a.hc_url == "https://hc-ping.com/u"


def test_errors_never_propagate():
    a = Alerter("t", hc_url="https://hc", post=Post(fail=True))
    assert a.send("x") is False and a.ping() is False and a.failed == 1


def test_same_key_is_deduplicated():
    post, now = Post(), [0.0]
    a = Alerter("t", post=post, clock=lambda: now[0], dedup=600)
    assert a.send("stale", key="stale")
    now[0] = 300
    assert not a.send("stale", key="stale")
    assert a.send("other", key="429")
    now[0] = 601
    assert a.send("stale", key="stale")
    assert len(post.calls) == 3


async def test_async_versions():
    post = Post()
    a = Alerter("t", hc_url="https://hc", post=post)
    assert await a.asend("x") and await a.aping("start")
    assert len(post.calls) == 2


def test_offline_tests_never_reach_the_network(no_real_alerts):
    a = Alerter("t")                       # default post = alerts.http_post, patched
    a.send("x")
    assert no_real_alerts and no_real_alerts[0][0] == "https://ntfy.sh/t"
    assert alerts.http_post is not None
