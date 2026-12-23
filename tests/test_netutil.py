import threading

import pytest
import requests

from fakes import FakeResp, FakeSession, seq
from jobmon import netutil
from jobmon.netutil import Gate, Metrics, RateLimited, RetryPolicy, backoff_delay, parse_retry_after, request_with_backoff

URL = "https://x.example/api"


def call(session, policy=None, gate=None):
    m = Metrics()
    r = request_with_backoff(session, gate or Gate("t", 1, 0), m, "GET", URL, timeout=5, policy=policy or RetryPolicy())
    return r, m


def test_success_needs_one_request(clock):
    s = FakeSession([("GET", seq(FakeResp({"ok": 1})))])
    r, m = call(s)
    assert r.status_code == 200 and m.requests == 1 and m.retries == 0 and clock.sleeps == []


def test_429_then_success_backs_off_and_counts(clock):
    s = FakeSession([("GET", seq(FakeResp({}, 429), FakeResp({}, 429), FakeResp({"ok": 1})))])
    r, m = call(s)
    assert r.status_code == 200
    assert (m.requests, m.retries, m.rate_limited) == (3, 2, 2)
    assert len(clock.sleeps) == 2 and clock.sleeps[1] > clock.sleeps[0]        # exponential: each wait is longer
    assert m.wait_seconds == pytest.approx(sum(clock.sleeps))


def test_backoff_grows_exponentially_and_is_capped_with_jitter(monkeypatch):
    p = RetryPolicy(base_delay=4, max_delay=30)
    monkeypatch.setattr(netutil, "_uniform", lambda a, b: a)        # minimum jitter = half the ceiling
    assert [backoff_delay(n, p) for n in (1, 2, 3, 4, 5)] == [2, 4, 8, 15, 15]
    monkeypatch.setattr(netutil, "_uniform", lambda a, b: b)        # maximum jitter = the ceiling
    assert [backoff_delay(n, p) for n in (1, 2, 3, 4, 5)] == [4, 8, 16, 30, 30]


def test_jitter_is_actually_random():
    p = RetryPolicy()
    assert len({backoff_delay(2, p) for _ in range(30)}) > 5


def test_retry_after_is_obeyed(clock):
    s = FakeSession([("GET", seq(FakeResp({}, 429, {"Retry-After": "17"}), FakeResp({"ok": 1})))])
    r, m = call(s)
    assert r.status_code == 200 and clock.sleeps[0] >= 17 and clock.sleeps[0] < 19


def test_retry_after_too_long_gives_up_immediately(clock):
    s = FakeSession([("GET", seq(FakeResp({}, 429, {"Retry-After": "900"}, text="slow down")))])
    with pytest.raises(RateLimited) as ei:
        call(s, RetryPolicy(max_retry_after=120))
    assert "900" in str(ei.value) and clock.sleeps == []                # didn't sit and wait 15 minutes


def test_persistent_429_raises_rate_limited_with_diagnostics(clock):
    s = FakeSession([("GET", seq(FakeResp({}, 429, {"Retry-After": "2"}, text="Too many requests, bot check")))])
    m = Metrics()
    with pytest.raises(RateLimited) as ei:
        request_with_backoff(s, Gate("t"), m, "GET", URL, timeout=5, policy=RetryPolicy(max_attempts=3))
    assert m.requests == 3 and m.rate_limited == 3
    assert "HTTP 429" in m.last_error and "bot check" in m.last_error and "Retry-After 2" in m.last_error
    assert "HTTP 429" in str(ei.value)


def test_total_wait_budget_stops_retrying(clock):
    s = FakeSession([("GET", seq(FakeResp({}, 429, {"Retry-After": "100"})))])
    with pytest.raises(RateLimited):
        call(s, RetryPolicy(max_attempts=10, max_total_wait=150))
    assert len(clock.sleeps) == 1


def test_non_retryable_status_is_returned_not_retried(clock):
    s = FakeSession([("GET", seq(FakeResp({}, 404)))])
    r, m = call(s)
    assert r.status_code == 404 and m.requests == 1


def test_5xx_retried_then_raised_as_http_error(clock):
    s = FakeSession([("GET", seq(FakeResp({}, 503)))])
    with pytest.raises(requests.HTTPError):
        call(s, RetryPolicy(max_attempts=3))
    assert len(s.calls) == 3


def test_network_error_is_retried_then_raised(clock):
    boom = requests.ConnectionError("dns")
    s = FakeSession([("GET", seq(boom))])
    with pytest.raises(requests.ConnectionError):
        call(s, RetryPolicy(max_attempts=2))
    assert len(s.calls) == 2


def test_parse_retry_after_forms():
    assert parse_retry_after("30") == 30
    assert parse_retry_after(None) is None and parse_retry_after("soon") is None
    future = "Wed, 01 Jan 2200 00:00:00 GMT"
    assert parse_retry_after(future) > 1000
    assert parse_retry_after("Wed, 01 Jan 2020 00:00:00 GMT") == 0


def test_gate_spaces_requests(clock):
    g = Gate("t", max_concurrent=1, min_interval=2.0, jitter=0)
    for _ in range(3):
        g.acquire(); g.release()
    assert clock.sleeps == [2.0, 2.0]                                   # first is free, then 2s apart


def test_throttle_puts_the_whole_platform_on_cooldown(clock):
    g = Gate("t", max_concurrent=1, min_interval=0, jitter=0)
    s = FakeSession([("GET", seq(FakeResp({}, 429, {"Retry-After": "10"}), FakeResp({"ok": 1})))])
    call(s, gate=g)
    t0 = clock.t
    g.acquire(); g.release()                                            # another worker arriving right after
    assert clock.t >= t0                                                # (cooldown already served by the retry wait)
    g.cooldown(30)
    t1 = clock.t
    g.acquire(); g.release()
    assert clock.t - t1 == pytest.approx(30)


def test_gate_limits_concurrency():
    g = Gate("t", max_concurrent=2, min_interval=0)
    active, peak, lock = [0], [0], threading.Lock()

    def worker():
        g.acquire()
        with lock:
            active[0] += 1; peak[0] = max(peak[0], active[0])
        import time as _t; _t.sleep(0.02)
        with lock:
            active[0] -= 1
        g.release()

    ts = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert peak[0] <= 2


def test_per_host_gates_are_separate_so_one_throttled_site_does_not_pause_the_others():
    from jobmon.netutil import Gates, PlatformLimit
    g = Gates({"default": PlatformLimit(), "workday": PlatformLimit(per_host=True, max_concurrent_requests=1)})
    a, b = g.get("workday", "a.example"), g.get("workday", "b.example")
    assert a is not b and a is g.get("workday", "a.example")
    assert g.get("greenhouse", "x") is g.get("greenhouse", "y")        # platforms without per_host still share one gate
