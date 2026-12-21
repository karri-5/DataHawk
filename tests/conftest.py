import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from jobmon import filters, netutil, pipeline          # noqa: E402
from jobmon.config import load_rules                   # noqa: E402
from jobmon.netutil import PlatformLimit               # noqa: E402
from jobmon.store import Store                         # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 12, 21)


class Clock:
    """Fake time: sleeping just moves the clock forward, so backoff tests run instantly."""

    def __init__(self):
        self.t, self.sleeps = 1000.0, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


@pytest.fixture()
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(netutil, "_clock", c.now)
    monkeypatch.setattr(netutil, "_sleep", c.sleep)
    monkeypatch.setattr(netutil, "_uniform", lambda a, b: a)        # deterministic: jitter at its minimum
    return c


@pytest.fixture()
def rules(clock):
    r = load_rules(ROOT / "rules.yml")
    r.max_age_days = 0                       # most tests use fixed old dates; freshness has its own tests
    r.sponsor_exclude = set()
    r.platform_limits = {"default": PlatformLimit(parallel_companies=1, max_concurrent_requests=1, min_interval_seconds=0)}
    return r


@pytest.fixture(autouse=True)
def pin_today(monkeypatch):
    monkeypatch.setattr(filters, "today", lambda: TODAY)


@pytest.fixture()
def store():
    s = Store(":memory:")
    yield s
    s.db.close()


def use_session(monkeypatch, session):
    monkeypatch.setattr(pipeline, "make_session", lambda: session)
