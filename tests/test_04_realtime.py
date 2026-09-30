"""Realtime feed against the real WebSocket service."""
import logging
import queue
import time

import pytest

from supermarket_realtime import RealtimeFeed

pytestmark = pytest.mark.realtime


def _wait_joined(feed, channels, timeout=20):
    joined, deadline = set(), time.time() + timeout
    while time.time() < deadline and not channels <= joined:
        try:
            ev = feed.events.get(timeout=0.5)
        except queue.Empty:
            continue
        if ev.kind == "resync" and ev.reason == "joined":
            joined.add(ev.topic)
    return joined


def test_feed_joins_private_channels(sm, ctx, caplog):
    caplog.set_level(logging.WARNING, logger="supermarket.realtime")
    feed = RealtimeFeed(sm)
    feed.subscribe_user()
    feed.subscribe_market(ctx.exchange_id)
    feed.subscribe_violations(ctx.tournament_id)
    user = feed._token_info["channels"]["user"]
    want = {user, f"market:{ctx.exchange_id}",
            f"relationships:violations:{ctx.tournament_id}" if ctx.tournament_id
            else "relationships:violations"}
    feed.start()
    try:
        joined = _wait_joined(feed, want)
    finally:
        feed.stop()
    assert joined == want, f"not joined: {want - joined}; log: {caplog.text}"
    assert "join/reply error" not in caplog.text


def test_token_refresh_mints_new_token(sm):
    feed = RealtimeFeed(sm)
    feed._ensure_token()
    first, expiry = feed._token, feed._token_expiry
    assert expiry > time.time() + 60
    time.sleep(1.1)  # tokens carry second-resolution iat/exp: same second -> same token
    feed._ensure_token(force=True)
    assert feed._token and feed._token_expiry >= expiry - 5
    assert feed._token != first or feed._token_expiry != expiry
