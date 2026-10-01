"""Offline tests: no network except a local fake WebSocket server. No API key needed.

Run only these: python -m pytest -m offline
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import FakeRealtimeServer  # noqa: E402


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "offline" in item.nodeid.replace("\\", "/").split("/"):
            item.add_marker(pytest.mark.offline)


@pytest.fixture
def fake_server():
    servers = []

    def make(on_join=None):
        s = FakeRealtimeServer(on_join).start()
        servers.append(s)
        return s
    yield make
    for s in servers:
        s.stop()


@pytest.fixture(autouse=True)
def no_real_alerts(monkeypatch):
    """No test ever sends a phone alert or a healthcheck ping (TICKET-038)."""
    import alerts
    sent = []
    monkeypatch.setattr(alerts, "load_env", lambda *a, **k: None)
    monkeypatch.setattr(alerts, "http_post", lambda url, data=None, headers=None, **k:
                        sent.append((url, data, headers)) or 200)
    for k in ("NTFY_TOPIC", "NTFY_SERVER", "HEALTHCHECK_URL"):
        monkeypatch.delenv(k, raising=False)
    return sent
