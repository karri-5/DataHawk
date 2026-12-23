"""The HTTP politeness layer.

Every request to a career site goes through request_with_backoff(), which

  * waits its turn at a per-platform Gate (max requests in flight + minimum spacing),
  * on 429 / 5xx / network errors, backs off exponentially with random jitter,
  * obeys a server's Retry-After header (and refuses to hang if it asks for too long),
  * puts the WHOLE platform on cooldown when one request is throttled, so parallel
    workers don't keep hammering a server that just said "slow down",
  * counts requests, retries, throttles and waiting time for the Run Summary.

The clock/sleep/random hooks below exist so tests can run without real waiting.
"""
from __future__ import annotations

import email.utils
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import requests

_clock = time.monotonic
_sleep = time.sleep
_uniform = random.uniform

RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class RateLimited(Exception):
    """The site kept answering 429 (or asked us to wait too long). Not a bug: try again later."""


class Blocked(RateLimited):
    """A bot-protection page (e.g. Cloudflare's 'Security Check') answered instead of the site. Retrying from
    the same IP cannot help, so we stop at once instead of waiting - and say so plainly."""


@dataclass
class RetryPolicy:
    max_attempts: int = 5            # total tries per request
    base_delay: float = 4.0          # first backoff (seconds); doubles each retry
    max_delay: float = 60.0          # cap for a single backoff
    max_retry_after: float = 120.0   # if the server asks for longer than this, give up for this run
    max_total_wait: float = 240.0    # total time one request may spend waiting between tries


@dataclass
class PlatformLimit:
    parallel_companies: int = 4      # companies of this platform processed at once
    max_concurrent_requests: int = 4  # requests in flight at once (across all companies)
    min_interval_seconds: float = 0.2  # spacing between request starts
    time_budget_seconds: float = 0.0   # 0 = unlimited; after this, remaining companies wait for the next run
    per_host: bool = False             # True: the request limits apply to EACH site (host) separately, so different
                                       # companies can be read in parallel without any one site seeing more traffic


@dataclass
class Metrics:
    """Per-company request statistics (shown in the Run Summary)."""
    requests: int = 0
    retries: int = 0
    rate_limited: int = 0           # HTTP 429 answers
    blocked: int = 0                # bot-protection pages (not retryable)
    server_errors: int = 0          # 5xx / network errors
    wait_seconds: float = 0.0
    cache_hits: int = 0             # descriptions reused from the database
    details_loaded: int = 0         # descriptions fetched this run
    details_pending: int = 0        # descriptions still to fetch (picked up next run)
    last_error: str = ""            # last HTTP status / body snippet - tells "throttled" from "blocked"
    started: float = field(default_factory=lambda: _clock())
    elapsed: float = 0.0

    def finish(self) -> "Metrics":
        self.elapsed = round(_clock() - self.started, 1)
        return self

    def as_dict(self) -> dict:
        return {"requests": self.requests, "retries": self.retries, "http_429": self.rate_limited, "blocked": self.blocked,
                "server_errors": self.server_errors, "wait_s": round(self.wait_seconds, 1),
                "cache_hits": self.cache_hits, "details_loaded": self.details_loaded,
                "details_pending": self.details_pending, "elapsed_s": self.elapsed,
                "last_error": self.last_error}


class Gate:
    """Limits how fast one platform (e.g. all of Workday) is called, no matter how many
    threads are working. Thread-safe."""

    def __init__(self, name: str, max_concurrent: int = 1, min_interval: float = 0.0, jitter: float = 0.3):
        self.name = name
        self.min_interval = max(0.0, min_interval)
        self.jitter = max(0.0, jitter)
        self._sem = threading.BoundedSemaphore(max(1, max_concurrent))
        self._lock = threading.Lock()
        self._next = 0.0

    def acquire(self) -> None:
        self._sem.acquire()
        with self._lock:
            now = _clock()
            start = max(now, self._next)
            self._next = start + self.min_interval + (_uniform(0, self.jitter) if self.min_interval else 0.0)
        if start > now:
            _sleep(start - now)

    def release(self) -> None:
        self._sem.release()

    def cooldown(self, seconds: float) -> None:
        """Nobody on this platform starts a request for the next `seconds`."""
        with self._lock:
            self._next = max(self._next, _clock() + seconds)


class Gates:
    def __init__(self, limits: dict[str, PlatformLimit]):
        self.limits = limits
        self._gates: dict[str, Gate] = {}
        self._lock = threading.Lock()

    def limit(self, platform: str) -> PlatformLimit:
        return self.limits.get(platform) or self.limits.get("default") or PlatformLimit()

    def get(self, platform: str, host: str = "") -> Gate:
        lim = self.limit(platform)
        key = f"{platform}@{host}" if (lim.per_host and host) else platform
        with self._lock:
            if key not in self._gates:
                self._gates[key] = Gate(key, lim.max_concurrent_requests, lim.min_interval_seconds)
            return self._gates[key]


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Retry-After is either seconds ('30') or an HTTP date. Returns seconds or None."""
    if not value:
        return None
    v = str(value).strip()
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(v)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def backoff_delay(attempt: int, policy: RetryPolicy) -> float:
    """Exponential backoff with 'equal jitter': half fixed, half random.
    attempt 1 -> ~base, attempt 2 -> ~2*base, ... capped at max_delay."""
    ceiling = min(policy.max_delay, policy.base_delay * (2 ** (attempt - 1)))
    return ceiling / 2 + _uniform(0, ceiling / 2)


_EDGE_HEADERS = ("Server", "Via", "CF-RAY", "X-Cache", "Akamai-GRN", "X-Akamai-Request-ID", "X-Request-Id", "X-RateLimit-Remaining")


def _snippet(r: requests.Response, n: int = 140) -> str:
    """Short, readable description of an error body. HTML block pages are reduced to their <title>/text."""
    try:
        text = r.text or ""
        m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        if m:
            return "page title: " + " ".join(m.group(1).split())[:n]
        if "<" in text[:200]:
            text = re.sub(r"(?is)<(style|script).*?</\1>|<[^>]+>", " ", text)
        return " ".join(text.split())[:n]
    except Exception:                                          # noqa: BLE001
        return ""


_CHALLENGE = re.compile(r"enable javascript and cookies|security check|just a moment|attention required|cf-chl|"
                        r"checking your browser|access denied|errors\.edgesuite\.net|request blocked", re.I)


def is_challenge(r: requests.Response) -> bool:
    """True for a bot-protection page (as opposed to the site's own JSON rate-limit answer)."""
    if r.status_code not in (403, 429, 503):
        return False
    ctype = (r.headers.get("Content-Type") or "").lower()
    if "json" in ctype:
        return False
    try:
        return bool(_CHALLENGE.search((r.text or "")[:3000]))
    except Exception:                                          # noqa: BLE001
        return False


def _edge(r: requests.Response) -> str:
    """Response headers that reveal WHO answered (CDN / WAF / app) - tells a block from a rate limit."""
    got = [f"{h}={r.headers.get(h)[:40]}" for h in _EDGE_HEADERS if r.headers.get(h)]
    return ", ".join(got)


def request_with_backoff(session: requests.Session, gate: Gate, metrics: Metrics, method: str, url: str,
                         *, timeout: float, policy: RetryPolicy, **kwargs) -> requests.Response:
    """Returns the response for any non-retryable status (the caller decides what 404 etc. mean).
    Raises RateLimited when throttling persists, or the last network/HTTP error for other failures."""
    attempt, waited = 0, 0.0
    while True:
        gate.acquire()
        resp, error = None, None
        try:
            resp = session.request(method, url, timeout=timeout, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as ex:
            error = ex
        finally:
            gate.release()
        metrics.requests += 1

        if resp is not None and is_challenge(resp):
            metrics.blocked += 1
            metrics.rate_limited += resp.status_code == 429
            metrics.last_error = (f"HTTP {resp.status_code}, body: {_snippet(resp)}"
                                  + (f", headers: {_edge(resp)}" if _edge(resp) else ""))
            raise Blocked("blocked by bot protection - this IP is refused, retrying will not help "
                          f"({metrics.last_error})")
        if resp is not None and resp.status_code not in RETRY_STATUS:
            return resp

        attempt += 1
        retry_after = None
        if resp is not None:
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            throttled = resp.status_code == 429
            metrics.rate_limited += throttled
            metrics.server_errors += not throttled
            metrics.last_error = (f"HTTP {resp.status_code}"
                                  + (f", Retry-After {resp.headers.get('Retry-After')}" if retry_after is not None else "")
                                  + (f", body: {_snippet(resp)}" if _snippet(resp) else "")
                                  + (f", headers: {_edge(resp)}" if _edge(resp) else ""))
        else:
            metrics.server_errors += 1
            metrics.last_error = f"{type(error).__name__}: {str(error)[:120]}"

        def give_up(why: str):
            if resp is not None and resp.status_code == 429:
                raise RateLimited(f"{why} ({metrics.last_error})")
            if resp is not None:
                resp.raise_for_status()
                raise RateLimited(f"{why} ({metrics.last_error})")
            raise error

        if attempt >= policy.max_attempts:
            give_up(f"still throttled after {attempt} attempts")
        if retry_after is not None and retry_after > policy.max_retry_after:
            give_up(f"server asked us to wait {int(retry_after)}s")

        wait = (retry_after + _uniform(0, 1.0)) if retry_after is not None else backoff_delay(attempt, policy)
        if waited + wait > policy.max_total_wait:
            give_up("gave up waiting")
        gate.cooldown(wait)                       # the whole platform pauses, not just this thread
        _sleep(wait)
        waited += wait
        metrics.retries += 1
        metrics.wait_seconds += wait
