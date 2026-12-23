from __future__ import annotations

import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

import requests

from . import filters as F
from . import netutil
from .config import Company, Rules
from .fetchers import FETCHERS, Ctx, load_detail, make_session
from .locations import evaluate_locations
from .models import Evaluation, FetchResult, Job, Row
from .netutil import Blocked, Gates, Metrics, RateLimited
from .similarity import sketch, similarity
from .store import Known, Store

MERGE_SIMILARITY = 0.80        # how alike two descriptions must be to share an Excel row
HIDE_STATUSES = {"rejected", "skip"}


@dataclass
class CompanyOutcome:
    company: Company
    status: str = "ok"                    # ok | partial | error | deferred | unsupported | disabled
    message: str = ""
    fetched: int = 0
    matches: int = 0                      # jobs kept (before merging look-alikes)
    excluded: int = 0                     # jobs removed by the sponsorship rule
    records: list = field(default_factory=list)          # (Job, Evaluation) to persist
    seen_ids: Optional[set] = None        # every job id on a COMPLETE list; None = can't close anything
    close_since: Optional[date] = None    # list read only back to this date (newest-first early stop)
    dropped: dict = field(default_factory=dict)
    metrics: Metrics = field(default_factory=Metrics)
    closed: int = 0
    consecutive_failures: int = 0


@dataclass
class RunResult:
    rows: list[Row]
    excluded: list[Row]
    closed: list[Row]
    outcomes: list[CompanyOutcome]
    hidden_by_tracking: int = 0


def _drop(out: CompanyOutcome, why: str) -> None:
    out.dropped[why] = out.dropped.get(why, 0) + 1


# ------------------------------------------------------------ one job -> verdict ---
def evaluate_job(job: Job, rules: Rules) -> Evaluation:
    """Runs a job (with its description loaded, if it could be) through every rule."""
    ev = Evaluation(status="dropped", desc_state=job.detail_state)
    keep, us_locs = evaluate_locations(job.locations, job.country_hint, rules.include_unknown_location)
    if not keep:
        ev.reason = "not US"
        return ev
    ev.locations = us_locs
    if job.detail_state == "gone":
        ev.reason = "posting removed"
        return ev
    if F.employment_blocked(job.employment, rules):
        ev.reason = "not full-time"
        return ev
    if not F.is_fresh(job.posted, rules):
        ev.reason = f"older than {rules.max_age_days} days"
        return ev

    desc = job.description
    has_desc = bool(desc and desc.strip())
    rel = F.assess_relevance(job.title, desc if has_desc else None, rules)
    if not has_desc:
        if not rel.by_title:
            # can't judge relevance without the text: keep it for the next run instead of guessing
            ev.status, ev.reason = "pending", "description unavailable (retried next run)"
            return ev
    elif not rel.relevant:
        ev.reason = "not data-related"
        return ev

    exp = F.check_experience(desc, rules) if has_desc else F.Experience("ok", "Unknown (description unavailable)")
    if exp.status == "skip":
        ev.reason = "experience out of range"
        return ev
    sp = F.detect_sponsorship(desc if has_desc else None, rules)
    ev.exp_label, ev.score, ev.matched = exp.label, rel.score, ", ".join(rel.matched)
    ev.sponsor_label, ev.sponsor_action, ev.sponsor_note, ev.sponsor_rank = sp.label, sp.action, sp.note, sp.rank
    ev.sig = sketch(desc) if has_desc else ""
    if F.sponsorship_excluded(sp, rules):
        ev.status, ev.reason = "excluded", "excluded: no sponsorship / citizen only"
    else:
        ev.status = "match"
    return ev


# ------------------------------------------------------------ one company ---
def _cheap_filter(job: Job, rules: Rules) -> str:
    """'' if the job deserves a closer look, otherwise why not. No extra requests are spent on rejects."""
    if not job.title or not job.url:
        return "incomplete posting"
    if F.title_excluded(job.title, rules):
        return "excluded title / not full-time"
    if F.employment_blocked(job.employment, rules):
        return "not full-time"
    keep, _ = evaluate_locations(job.locations, job.country_hint, rules.include_unknown_location)
    if not keep:
        return "not US"
    if not F.is_fresh(job.posted, rules, slack=1):           # slack: list dates can be approximate
        return f"older than {rules.max_age_days} days"
    if not F.title_is_candidate(job.title, rules):
        return "not data-related"
    return ""


def _cache_ok(k: Known, job: Job, rules: Rules) -> bool:
    if not (k.desc_z and k.fingerprint == job.fingerprint and k.desc_fetched_at):
        return False
    try:
        fetched = datetime.fromisoformat(k.desc_fetched_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - fetched <= timedelta(days=rules.cache_ttl_days)


def process_company(company: Company, rules: Rules, gates: Gates, known: dict[str, Known],
                    deadline: Optional[float], log: Callable[[str], None]) -> CompanyOutcome:
    out = CompanyOutcome(company)
    if not company.enabled:
        out.status, out.message = "disabled", "enabled: false"
        return out
    if company.error:
        out.status, out.message = "unsupported", company.error
        return out
    if deadline is not None and netutil._clock() > deadline:
        out.status = "deferred"
        out.message = "skipped: this platform's time budget for the run was used up (goes first next run)"
        return out

    ctx = Ctx(make_session(), gates.get(company.ats, company.host), out.metrics, rules)
    try:
        fr: FetchResult = FETCHERS[company.ats](company, ctx)
    except Blocked as ex:
        out.status, out.message = "error", f"BLOCKED, nothing read: {ex}"
        out.metrics.finish()
        return out
    except RateLimited as ex:
        out.status, out.message = "error", f"rate limited, nothing read ({ex}); will retry next run"
        out.metrics.finish()
        return out
    except requests.HTTPError as ex:
        code = ex.response.status_code if ex.response is not None else "?"
        hint = " (board not found - check the slug/URL)" if code in (404, 422) else ""
        out.status, out.message = "error", f"HTTP {code}{hint}"
        out.metrics.last_error = out.metrics.last_error or out.message
        out.metrics.finish()
        return out
    except Exception as ex:                                    # noqa: BLE001 - one bad company must not stop the run
        out.status, out.message = "error", f"{type(ex).__name__}: {str(ex)[:160]}"
        if not isinstance(ex, requests.RequestException):
            log(traceback.format_exc(limit=3))
        out.metrics.finish()
        return out

    out.fetched = len(fr.jobs)
    notes = list(fr.notes)

    # ---- cheap filters first (no extra requests) ----
    survivors: list[Job] = []
    for job in fr.jobs:
        why = _cheap_filter(job, rules)
        if not why:
            survivors.append(job)
            continue
        _drop(out, why)
        if job.job_id in known and known[job.job_id].eval_status in ("match", "excluded", "pending"):
            # a job we reported before no longer qualifies (title edited, aged out, ...): update it
            out.records.append((job, Evaluation(status="dropped", reason=why, desc_state=job.detail_state)))

    # ---- descriptions: inline, cached, or loaded now (strongest candidates first, within limits) ----
    todo: list[Job] = []
    for job in survivors:
        if job.description is not None:
            continue
        k = known.get(job.job_id)
        if k and _cache_ok(k, job, rules):
            job.description, job.detail_state = k.description(), "cached"
            out.metrics.cache_hits += 1
        else:
            todo.append(job)
    todo.sort(key=lambda j: (not any(rx.search(j.title) for rx in rules.title_match),
                             -(j.posted.toordinal() if j.posted else 0)))
    failed = 0
    stop_reason = ""
    for i, job in enumerate(todo):
        if not stop_reason and i >= rules.max_detail_fetches:
            stop_reason = f"per-company limit of {rules.max_detail_fetches} description downloads reached"
        if not stop_reason and deadline is not None and netutil._clock() > deadline:
            stop_reason = "platform time budget used up"
        if stop_reason:
            job.detail_state = "pending"
            continue
        try:
            load_detail(job, ctx)
            out.metrics.details_loaded += job.detail_state == "loaded"
        except RateLimited as ex:
            stop_reason = f"rate limited while loading descriptions ({ex})"
            job.detail_state = "pending"
        except requests.RequestException as ex:
            failed += 1
            job.detail_state = "failed"
            out.metrics.last_error = out.metrics.last_error or f"{type(ex).__name__}: {str(ex)[:100]}"
    pending = sum(1 for j in todo if j.detail_state in ("pending", "failed"))
    out.metrics.details_pending = pending
    if stop_reason:
        notes.append(stop_reason)
    if pending:
        notes.append(f"{pending} description(s) not loaded - kept in the database and retried next run")

    # ---- full evaluation ----
    for job in survivors:
        ev = evaluate_job(job, rules)
        out.records.append((job, ev))
        if ev.status == "match":
            out.matches += 1
        elif ev.status == "excluded":
            out.excluded += 1
            _drop(out, ev.reason)
        else:
            _drop(out, ev.reason)

    out.status = "ok" if (fr.complete and not pending) else "partial"
    out.message = "; ".join(notes)
    out.seen_ids = {j.job_id for j in fr.jobs} if fr.complete else None
    out.close_since = fr.close_since
    out.metrics.finish()
    return out


# ----------------------------------------------------------------- merging ---
_STATUS_ORDER = ["New", "Updated", "Reposted", "Seen before", "Carried over", "Closed"]


def _same_requisition_evidence(a: Row, b: Row) -> bool:
    """Two postings share one Excel row only with positive evidence they are the same role:
    same company + title, same experience, same sponsorship statement, near-identical description."""
    return (a.company_key == b.company_key and a.title_norm == b.title_norm
            and a.experience == b.experience and a.sponsorship == b.sponsorship
            and a.employment == b.employment
            and similarity(a.sig, b.sig) >= MERGE_SIMILARITY)


def _combine(cluster: list[Row]) -> Row:
    first = cluster[0]
    if len(cluster) == 1:
        return first
    locs, urls, ids, reqs = [], [], [], []
    for r in cluster:
        for loc in r.locations:
            if loc not in locs:
                locs.append(loc)
        for u in r.all_urls:
            if u and u not in urls:
                urls.append(u)
        ids += [i for i in r.job_ids if i not in ids]
        reqs += [q for q in r.req_ids if q not in reqs]
    dates = [r.posted for r in cluster if r.posted]
    best = max(cluster, key=lambda r: r.score)
    status = min((r.status for r in cluster), key=lambda s: _STATUS_ORDER.index(s) if s in _STATUS_ORDER else 99)
    return Row(
        company=first.company, title=first.title, posted=max(dates) if dates else None, locations=locs,
        experience=first.experience, sponsorship=first.sponsorship, sponsor_action=first.sponsor_action,
        sponsorship_note=first.sponsorship_note, employment=first.employment, score=best.score,
        matched=best.matched, url=urls[0] if urls else first.url, all_urls=urls, ats=first.ats, job_ids=ids,
        req_ids=reqs, sponsorship_rank=first.sponsorship_rank, status=status,
        first_seen=min((r.first_seen for r in cluster if r.first_seen), default=""),
        last_checked=max((r.last_checked for r in cluster if r.last_checked), default=""),
        employer_h1b=first.employer_h1b, my_status=next((r.my_status for r in cluster if r.my_status), ""),
        sig=first.sig, title_norm=first.title_norm, company_key=first.company_key)


def merge_rows(rows: list[Row]) -> list[Row]:
    """The same role listed in several cities becomes one row - but only on evidence (see
    _same_requisition_evidence). Look-alikes that differ in requirements stay separate rows and each
    reports how many other openings share its title."""
    groups: dict[tuple[str, str], list[Row]] = {}
    for r in rows:
        groups.setdefault((r.company_key, r.title_norm), []).append(r)

    merged: list[Row] = []
    for group in groups.values():
        clusters: list[list[Row]] = []
        for r in sorted(group, key=lambda r: (r.posted or date.min, r.job_ids), reverse=True):
            for cl in clusters:
                if _same_requisition_evidence(cl[0], r):
                    cl.append(r)
                    break
            else:
                clusters.append([r])
        for cl in clusters:
            row = _combine(cl)
            row.similar_openings = len(clusters) - 1
            merged.append(row)
    merged.sort(key=lambda r: (r.posted or date.min, r.company.lower()), reverse=True)
    return merged


# --------------------------------------------------------------------- run ---
def _worth_second_try(out: CompanyOutcome) -> bool:
    """Throttled (HTTP 429) and left with little or nothing: error, or partial with unread postings."""
    return out.status in ("error", "partial") and out.metrics.rate_limited > 0 and out.metrics.blocked == 0


def _better(new: CompanyOutcome, old: CompanyOutcome) -> bool:
    rank = {"ok": 3, "partial": 2, "error": 1}
    return (rank.get(new.status, 0), new.fetched) >= (rank.get(old.status, 0), old.fetched)


def run(companies: list[Company], rules: Rules, store: Store, log: Callable[[str], None] = print,
        now: Optional[datetime] = None) -> RunResult:
    store.start_run(now)
    states = store.company_states()
    gates = Gates(rules.platform_limits)
    today = F.today()

    outcomes: list[CompanyOutcome] = []
    work: dict[str, list[Company]] = {}
    for c in companies:
        if not c.enabled or c.error:
            outcomes.append(process_company(c, rules, gates, {}, None, log))     # reported, nothing fetched
        else:
            work.setdefault(c.ats, []).append(c)

    # oldest-checked first, so a platform that runs out of time catches up on the next run
    for group in work.values():
        group.sort(key=lambda c: (states[c.key]["last_attempt_at"] or "") if c.key in states else "")

    pools: list[ThreadPoolExecutor] = []
    futures = {}
    deadlines: dict[str, Optional[float]] = {}
    try:
        for ats, group in work.items():
            lim = gates.limit(ats)
            deadline = netutil._clock() + lim.time_budget_seconds if lim.time_budget_seconds > 0 else None
            deadlines[ats] = deadline
            pool = ThreadPoolExecutor(max_workers=max(1, lim.parallel_companies), thread_name_prefix=ats)
            pools.append(pool)
            for c in group:
                known = store.load_known(c.key)
                futures[pool.submit(process_company, c, rules, gates, known, deadline, log)] = c
        throttled: list[tuple[Company, CompanyOutcome]] = []
        for fut in as_completed(futures):
            c = futures[fut]
            try:
                out = fut.result()
            except Exception as ex:                                            # noqa: BLE001
                out = CompanyOutcome(c, status="error", message=f"{type(ex).__name__}: {str(ex)[:160]}")
            if _worth_second_try(out) and rules.throttle_rounds > 0:
                throttled.append((c, out))                                     # decided after the first pass
                continue
            if out.status in ("ok", "partial", "error"):
                store.save_outcome(out)
            outcomes.append(out)

        # ---- second try: leave throttled sites alone for a while, then ask again (same run) ----
        for rnd in range(rules.throttle_rounds):
            if not throttled:
                break
            soonest = min((deadlines[c.ats] for c, _ in throttled if deadlines.get(c.ats)), default=None)
            if soonest is not None and netutil._clock() + rules.throttle_cooldown > soonest:
                break                                                          # no time left: keep the first result
            log(f"{len(throttled)} site(s) throttled - waiting {int(rules.throttle_cooldown)}s, then trying again")
            netutil._sleep(rules.throttle_cooldown)
            still: list[tuple[Company, CompanyOutcome]] = []
            for c, first in throttled:
                dl = deadlines.get(c.ats)
                if dl is not None and netutil._clock() > dl:
                    still.append((c, first))
                    continue
                again = process_company(c, rules, gates, store.load_known(c.key), dl, log)
                again.message = (f"{again.message + '; ' if again.message else ''}"
                                 f"second try after a {int(rules.throttle_cooldown)}s pause "
                                 f"(first try: {first.metrics.rate_limited} x HTTP 429)")
                again.metrics.rate_limited += first.metrics.rate_limited
                again.metrics.requests += first.metrics.requests
                again.metrics.retries += first.metrics.retries
                again.metrics.wait_seconds += first.metrics.wait_seconds
                again.metrics.last_error = again.metrics.last_error or first.metrics.last_error
                if _better(again, first):
                    if _worth_second_try(again):
                        still.append((c, again))
                    else:
                        store.save_outcome(again) if again.status in ("ok", "partial", "error") else None
                        outcomes.append(again)
                else:
                    still.append((c, first))
            throttled = still
        for c, out in throttled:                                               # whatever is left: record as-is
            if out.status in ("ok", "partial", "error"):
                store.save_outcome(out)
            outcomes.append(out)
    finally:
        for p in pools:
            p.shutdown(wait=True)

    order = {c.key: i for i, c in enumerate(companies)}
    outcomes.sort(key=lambda o: order.get(o.company.key, 0))

    employer = {c.key: (c.h1b_history, c.h1b_note) for c in companies}
    keys = [c.key for c in companies if c.enabled and not c.error]
    rows, excluded, closed = store.report(keys, today, rules.max_age_days, rules.include_unknown_date, employer)
    hidden = [r for r in rows if r.my_status in HIDE_STATUSES]
    rows = [r for r in rows if r.my_status not in HIDE_STATUSES]
    return RunResult(merge_rows(rows), merge_rows(excluded), sorted(closed, key=lambda r: r.company.lower()),
                     outcomes, hidden_by_tracking=len(hidden))
