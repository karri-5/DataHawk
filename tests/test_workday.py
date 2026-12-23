import pytest

from jobmon.netutil import PlatformLimit
from conftest import TODAY, use_session
from fakes import FakeResp, FakeSession, FakeWorkday, wd_posting
from jobmon import pipeline
from jobmon.config import Company
from jobmon.fetchers import Ctx, fetch_workday
from jobmon.netutil import Gate, Metrics, RateLimited

WD = Company("Acme", ats="workday", host="acme.wd1.myworkdayjobs.com", tenant="acme", site="Careers", key="acme")


def ctx_for(server, rules):
    s = FakeSession(server.routes())
    return Ctx(s, Gate("workday", 1, 0), Metrics(), rules), s


def newest_first(n_fresh, n_old):
    return ([wd_posting(i, posted="Posted Today") for i in range(n_fresh)]
            + [wd_posting(100 + i, posted="Posted 30+ Days Ago") for i in range(n_old)])


# ------------------------------------------------------- list crawling ---
def test_us_filter_is_applied_and_posting_fields_are_read(rules):
    server = FakeWorkday([wd_posting(1)])
    ctx, s = ctx_for(server, rules)
    fr = fetch_workday(WD, ctx)
    job = fr.jobs[0]
    assert fr.complete and job.country_hint == "US" and job.req_id == "R1001"
    assert job.job_id.startswith("acme:workday:/job/Austin/Data-Engineer_R1001")
    # the country filter went into every list request
    assert all(c[2]["json"]["appliedFacets"] == {"locationCountry": ["US-ID"]} for c in s.calls if c[0] == "POST" and c[2]["json"]["limit"] == 20)


def test_stops_early_on_a_newest_first_list(rules):
    rules.max_age_days = 2
    server = FakeWorkday(newest_first(5, 400))                  # 405 postings, only 5 fresh
    ctx, s = ctx_for(server, rules)
    fr = fetch_workday(WD, ctx)
    assert fr.complete and fr.close_since is not None
    assert server.offsets == [0, 20, 40]                        # 3 pages of 21 needed, not 21 pages
    assert ctx.metrics.requests == 1 + 3                        # probe + 3 pages
    assert "stopped early" in "; ".join(fr.notes)
    assert sum(1 for j in fr.jobs if j.posted == TODAY) == 5


def test_reads_everything_when_freshness_filter_is_off(rules):
    rules.max_age_days = 0
    server = FakeWorkday(newest_first(5, 55))
    fr = fetch_workday(WD, ctx_for(server, rules)[0])
    assert len(fr.jobs) == 60 and fr.complete and fr.close_since is None


def test_quiet_list_is_read_in_full_because_its_order_is_unproven(rules):
    """Head of the list is all old (nothing fresh at the top): we can't prove it is newest-first,
    so a fresh job sitting deeper must still be found."""
    rules.max_age_days = 2
    quiet = ([wd_posting(i, posted="Posted 30+ Days Ago") for i in range(40)] + [wd_posting(200, posted="Posted Today")]
             + [wd_posting(300 + i, posted="Posted 30+ Days Ago") for i in range(40)])
    server = FakeWorkday(quiet)
    fr = fetch_workday(WD, ctx_for(server, rules)[0])
    assert fr.complete and fr.close_since is None and len(fr.jobs) == 81
    assert any(j.posted == TODAY for j in fr.jobs)


def test_unsorted_list_is_never_trusted_for_early_stop(rules):
    rules.max_age_days = 2
    mixed = [wd_posting(0, posted="Posted 5 Days Ago"), wd_posting(1, posted="Posted Today")] + \
            [wd_posting(10 + i, posted="Posted 30+ Days Ago") for i in range(100)]
    server = FakeWorkday(mixed)
    fr = fetch_workday(WD, ctx_for(server, rules)[0])
    assert fr.complete and fr.close_since is None and len(fr.jobs) == 102      # whole list read: order wasn't newest-first


def test_cap_marks_the_result_incomplete(rules):
    rules.max_age_days = 0
    rules.workday_max_list_jobs = 40
    rules.workday_fallback_terms = []
    server = FakeWorkday(newest_first(100, 0))
    fr = fetch_workday(WD, ctx_for(server, rules)[0])
    assert not fr.complete and len(fr.jobs) == 40 and "first 40 of 100" in "; ".join(fr.notes)


def test_rate_limited_mid_crawl_keeps_results_but_is_incomplete(rules):
    rules.max_age_days = 0
    server = FakeWorkday(newest_first(100, 0), fail_list_at=4)       # probe + 2 pages OK, then 429 forever
    fr = fetch_workday(WD, ctx_for(server, rules)[0])
    assert not fr.complete and len(fr.jobs) == 40
    assert "rate limited after 40 postings" in "; ".join(fr.notes)


def test_rate_limited_on_first_request_raises(rules):
    server = FakeWorkday([wd_posting(1)], fail_list_at=1)
    with pytest.raises(RateLimited):
        fetch_workday(WD, ctx_for(server, rules)[0])


# ---------------------------------- the bug that was reproduced locally ---
def test_company_status_is_partial_not_ok_after_a_midway_429(rules, store, monkeypatch):
    rules.max_age_days = 0
    server = FakeWorkday([wd_posting(i) for i in range(60)], fail_list_at=3)    # probe + page 1 OK, then 429
    use_session(monkeypatch, FakeSession(server.routes()))
    res = pipeline.run([WD], rules, store, log=lambda m: None)
    o = res.outcomes[0]
    assert o.status == "partial"                                # previously reported as 'ok'
    assert "rate limited" in o.message and o.seen_ids is None   # incomplete list: nothing may be closed
    assert o.matches > 0                                        # what was read is still kept


def test_first_request_429_is_an_error_with_diagnostics(rules, store, monkeypatch):
    rules.throttle_rounds = 0
    server = FakeWorkday([wd_posting(1)], fail_list_at=1)
    use_session(monkeypatch, FakeSession(server.routes()))
    o = pipeline.run([WD], rules, store, log=lambda m: None).outcomes[0]
    assert o.status == "error" and "rate limited" in o.message
    assert o.metrics.rate_limited == rules.retry.max_attempts and "Too many requests" in o.metrics.last_error
    assert o.metrics.retries == rules.retry.max_attempts - 1


# ------------------------------------------- second try after a cooldown ---
def test_throttled_site_is_tried_again_after_a_pause_and_recovers(rules, store, clock, monkeypatch):
    server = FakeWorkday([wd_posting(i) for i in range(3)], fail_list_until=rules.retry.max_attempts)
    use_session(monkeypatch, FakeSession(server.routes()))
    o = pipeline.run([WD], rules, store, log=lambda m: None).outcomes[0]
    assert o.status == "ok" and o.matches == 3
    assert rules.throttle_cooldown in clock.sleeps                       # it really paused before trying again
    assert o.metrics.rate_limited == rules.retry.max_attempts            # first-try 429s stay in the numbers
    assert "second try" in o.message


def test_still_throttled_after_the_second_try_stays_an_error(rules, store, clock, monkeypatch):
    server = FakeWorkday([wd_posting(1)], fail_list_at=1)
    use_session(monkeypatch, FakeSession(server.routes()))
    o = pipeline.run([WD], rules, store, log=lambda m: None).outcomes[0]
    assert o.status == "error" and o.metrics.rate_limited == 2 * rules.retry.max_attempts
    assert store.company_states()[o.company.key]["consecutive_failures"] == 1   # one failed RUN, not two


def test_no_second_try_when_the_time_budget_would_run_out(rules, store, clock, monkeypatch):
    rules.platform_limits["workday"] = PlatformLimit(parallel_companies=1, max_concurrent_requests=1,
                                                     min_interval_seconds=0, time_budget_seconds=100)   # 240s cooldown cannot fit
    server = FakeWorkday([wd_posting(1)], fail_list_at=1)
    use_session(monkeypatch, FakeSession(server.routes()))
    o = pipeline.run([WD], rules, store, log=lambda m: None).outcomes[0]
    assert o.status == "error" and rules.throttle_cooldown not in clock.sleeps


def test_bot_protection_page_is_reported_as_blocked_without_retries_or_waiting(rules, store, clock, monkeypatch):
    server = FakeWorkday([wd_posting(1)], fail_list_at=1, challenge=True)
    use_session(monkeypatch, FakeSession(server.routes()))
    o = pipeline.run([WD], rules, store, log=lambda m: None).outcomes[0]
    assert o.status == "error" and o.message.startswith("BLOCKED") and "Security Check" in o.message
    assert o.metrics.requests == 1 and o.metrics.retries == 0 and o.metrics.blocked == 1
    assert clock.sleeps == []                                   # no backoff and no second-try pause


# ------------------------------------------------------ descriptions ---
def test_descriptions_are_cached_between_runs(rules, store, monkeypatch):
    server = FakeWorkday([wd_posting(i) for i in range(3)])
    use_session(monkeypatch, FakeSession(server.routes()))
    r1 = pipeline.run([WD], rules, store, log=lambda m: None)
    assert len(server.detail_calls) == 3 and r1.outcomes[0].metrics.details_loaded == 3
    server.detail_calls.clear()
    r2 = pipeline.run([WD], rules, store, log=lambda m: None)
    assert server.detail_calls == [] and r2.outcomes[0].metrics.cache_hits == 3      # no description requests at all
    assert len(r2.rows) == len(r1.rows)


def test_changed_posting_downloads_its_description_again(rules, store, monkeypatch):
    server = FakeWorkday([wd_posting(1), wd_posting(2)])
    use_session(monkeypatch, FakeSession(server.routes()))
    pipeline.run([WD], rules, store, log=lambda m: None)
    server.detail_calls.clear()
    server.postings[0] = {**server.postings[0], "locationsText": "Seattle, WA"}     # fingerprint changes
    pipeline.run([WD], rules, store, log=lambda m: None)
    assert server.detail_calls == [server.postings[0]["externalPath"]]


def test_unfinished_descriptions_are_remembered_and_finished_next_run(rules, store, monkeypatch):
    server = FakeWorkday([wd_posting(i) for i in range(4)], fail_detail=lambda p: FakeResp({}, 429, {"Retry-After": "1"}))
    use_session(monkeypatch, FakeSession(server.routes()))
    r1 = pipeline.run([WD], rules, store, log=lambda m: None)
    o = r1.outcomes[0]
    assert o.status == "partial" and o.metrics.details_pending == 4 and "retried next run" in o.message
    # titles clearly match, so the jobs are listed - but honestly labelled
    assert {r.sponsorship for r in r1.rows} == {"Description unavailable"}
    assert {r.experience for r in r1.rows} == {"Unknown (description unavailable)"}
    # next run: Workday cooperates
    server.fail_detail = lambda p: None
    server.detail_calls.clear()
    r2 = pipeline.run([WD], rules, store, log=lambda m: None)
    assert len(server.detail_calls) == 4 and r2.outcomes[0].status == "ok"
    assert {r.sponsorship for r in r2.rows} == {"Not mentioned"}


def test_per_company_description_limit_leaves_the_rest_pending(rules, store, monkeypatch):
    rules.max_detail_fetches = 2
    server = FakeWorkday([wd_posting(i) for i in range(5)])
    use_session(monkeypatch, FakeSession(server.routes()))
    o = pipeline.run([WD], rules, store, log=lambda m: None).outcomes[0]
    assert len(server.detail_calls) == 2 and o.status == "partial" and o.metrics.details_pending == 3


def test_gone_posting_is_dropped_not_retried_forever(rules, store, monkeypatch):
    server = FakeWorkday([wd_posting(1)], fail_detail=lambda p: FakeResp({}, 404))
    use_session(monkeypatch, FakeSession(server.routes()))
    o = pipeline.run([WD], rules, store, log=lambda m: None).outcomes[0]
    assert o.status == "ok" and o.dropped.get("posting removed") == 1


def test_non_us_job_found_in_detail_is_dropped(rules, store, monkeypatch):
    server = FakeWorkday([wd_posting(1)], details={"/job/Austin/Data-Engineer_R1001": {
        "location": "Toronto, ON, Canada", "country": {"descriptor": "Canada"}, "additionalLocations": []}})
    use_session(monkeypatch, FakeSession(server.routes()))
    res = pipeline.run([WD], rules, store, log=lambda m: None)
    assert res.rows == [] and res.outcomes[0].dropped.get("not US") == 1


# --------------------------------------------------- platform budget ---
def test_platform_time_budget_defers_remaining_companies(rules, store, monkeypatch, clock):
    from jobmon.netutil import PlatformLimit
    rules.platform_limits["workday"] = PlatformLimit(parallel_companies=1, max_concurrent_requests=1,
                                                     min_interval_seconds=0, time_budget_seconds=5)
    server = FakeWorkday([wd_posting(1)])

    def slow_list(method, url, kw):                     # list requests take 1 fake second ...
        clock.t += 1
        return server._list(method, url, kw)

    def slow_detail(method, url, kw):                   # ... the description 4 more: the budget runs out AFTER company 1
        clock.t += 4
        return server._detail(method, url, kw)
    routes = [(r"POST .*/jobs$", slow_list), (r"GET .*/wday/cxs/.*/job/", slow_detail)]
    use_session(monkeypatch, FakeSession(routes))
    second = Company("Beta", ats="workday", host="beta.wd1.myworkdayjobs.com", tenant="beta", site="B", key="beta")
    res = pipeline.run([WD, second], rules, store, log=lambda m: None)
    assert [o.status for o in res.outcomes] == ["ok", "deferred"]
    assert "time budget" in res.outcomes[1].message


# ------------------------------------------- per-platform concurrency ---
def test_workday_requests_are_serialised_even_when_companies_run_in_parallel(rules, store, monkeypatch):
    import threading, time
    from jobmon.netutil import PlatformLimit
    rules.platform_limits["workday"] = PlatformLimit(parallel_companies=3, max_concurrent_requests=1, min_interval_seconds=0)
    servers = {k: FakeWorkday([wd_posting(1)]) for k in ("a", "b", "c")}
    state = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def guarded(fn):
        def run(method, url, kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.01)
            try:
                return fn(method, url, kw)
            finally:
                with lock:
                    state["now"] -= 1
        return run

    def route(method, url, kw):
        key = url.split("//")[1][0]
        srv = servers[key]
        return guarded(srv._list if method == "POST" else srv._detail)(method, url, kw)

    use_session(monkeypatch, FakeSession([(r".*/wday/", route)]))
    comps = [Company(k.upper(), ats="workday", host=f"{k}.wd1.myworkdayjobs.com", tenant=k, site="Careers", key=k) for k in servers]
    res = pipeline.run(comps, rules, store, log=lambda m: None)
    assert [o.status for o in res.outcomes] == ["ok", "ok", "ok"]
    assert state["peak"] == 1                                  # three companies in flight, one Workday request at a time
