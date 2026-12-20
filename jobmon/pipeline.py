from __future__ import annotations

import copy
import hashlib
import json
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Optional
import requests

from . import filters as F
from .config import Company, Rules
from .dates import recent_status, utcnow
from .fetchers import FETCHERS, RateLimited, load_detail, make_session, fetch_workday
from .locations import evaluate_locations
from .models import Job, Row
from .profile import classify_role, rank


@dataclass
class CompanyResult:
    company: Company
    fetched: int = 0
    kept: int = 0
    status: str = "ok"
    message: str = ""
    rows: list[Row] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)
    jobs: list[Job] = field(default_factory=list)
    full_board: bool = False
    cache_hits: int = 0
    next_search_index: Optional[int] = None
    next_search_offsets: dict | None = None


def _drop(res, why):
    res.dropped[why] = res.dropped.get(why, 0) + 1


def _restriction(job, rules):
    if job.previous_restriction and job.detail_status != "loaded":
        return job.previous_restriction
    sp = F.detect_sponsorship(job.description, rules)
    return sp.label if F.sponsorship_excluded(sp, rules) else ""


def evaluate_job(job: Job, rules: Rules, company: Company | None = None) -> tuple[Optional[Row], str]:
    now = rules.now or utcnow()
    when = recent_status(job, rules, now)
    if when in ("old", "future", "unknown"):
        return None, "outside recent publication/discovery window"
    if not job.title or not job.url:
        return None, "missing title or URL"
    if F.title_excluded(job.title, rules):
        return None, "excluded title / not full-time"
    family = classify_role(job.title, rules)
    if family == "Excluded":
        return None, "excluded role family"
    keep, us_locs = evaluate_locations(job.locations, job.country_hint, rules.include_unknown_location)
    if not keep:
        return None, "not US"
    if F.employment_blocked(job.employment, rules):
        return None, "not full-time"
    restriction = _restriction(job, rules)
    if restriction:
        return None, "sponsorship restriction: " + restriction
    rel = F.assess_relevance(job.title, job.description, rules)
    if family == "Related engineering" and (not F.title_is_candidate(job.title, rules) or not rel.relevant):
        return None, "not data-related"
    exp = F.check_experience(job.description, rules)
    if exp.status == "skip":
        return None, "experience out of range"
    sp = F.detect_sponsorship(job.description, rules)
    if not (job.description or "").strip() or job.detail_status in ("pending", "unavailable", "failed", "deferred"):
        sp = F.Sponsorship(F.UNAVAILABLE, "Description not verified; eligibility requires review.", 0)
    if F.sponsorship_excluded(sp, rules):
        return None, "sponsorship restriction: " + sp.label
    candidate_score, skills, loc_fit = rank(job, family, exp, sp, us_locs, company, rules)
    reviews = []
    if when == "review":
        reviews.append("publication date unknown or window boundary")
    if job.date_precision == "relative_lower_bound":
        reviews.append("relative lower-bound date")
    if sp.label == F.UNAVAILABLE:
        reviews.append("description unavailable")
    if job.detail_status == "stale_cache":
        reviews.append("cached description; refresh failed")
    if not job.employment:
        reviews.append("employment type not verified")
    # Only date and detail uncertainty route a job away from the primary Jobs sheet.
    route = ("; ".join(reviews) if when == "review" or job.date_precision == "relative_lower_bound"
             or sp.label == F.UNAVAILABLE or job.detail_status == "stale_cache" else "")
    return Row(
        company=job.company, title=job.title, posted=job.posted, locations=us_locs,
        experience=exp.label, sponsorship=sp.label, sponsorship_note=sp.note,
        employment=job.employment or "Not specified", score=rel.score,
        matched=", ".join(rel.matched), url=job.url, all_urls=job.all_urls or [job.url], ats=job.ats,
        sponsorship_rank=sp.rank, job_key=job.key, source_id=job.source_id,
        published_at=job.published_at, updated_at=job.updated_at, created_at=job.created_at, date_source=job.date_source,
        date_confidence=job.date_precision if job.posted or job.published_at else "unknown",
        first_seen_at=job.first_seen_at, last_seen_at=job.last_seen_at, availability=job.availability,
        detail_status=job.detail_status, role_family=family, experience_fit=exp.fit,
        location_fit=loc_fit, candidate_score=candidate_score, matched_skills=skills, review_reason=route,
    ), ""


def fingerprint(job):
    payload = [job.title, job.locations, job.employment, job.source_id, job.url,
               job.posted.isoformat() if job.posted else None,
               job.updated_at.isoformat() if job.updated_at else None,
               job.created_at.isoformat() if job.created_at else None]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _restore_detail(job, old):
    job.description = old.description
    job.locations = old.locations
    job.employment = old.employment or job.employment
    job.country_hint = old.country_hint or job.country_hint
    job.detail_fetched_at = old.detail_fetched_at
    job.detail_ref = None
    if old.date_source == "workday.startDate":
        job.posted, job.published_at = old.posted, old.published_at
        job.date_source, job.date_precision = old.date_source, old.date_precision


def _consolidate(jobs, rules):
    """Only consolidate identical source identities; retain all locations/links.
    If variants of a requisition disagree about restrictions, keep the restrictive evidence."""
    groups = {}
    for job in jobs:
        groups.setdefault(job.key, []).append(job)
    out = []
    for group in groups.values():
        # Prioritize verified details, then a restrictive variant, never a title-only guess.
        chosen = copy.deepcopy(max(group, key=lambda j: (bool(_restriction(j, rules)), j.detail_status == "loaded", bool(j.description))))
        chosen.all_urls = list(dict.fromkeys(u for j in group for u in [j.url, *j.all_urls] if u))
        chosen.locations = list(dict.fromkeys(loc for j in group for loc in j.locations))
        dates = [j.first_seen_at for j in group if j.first_seen_at]
        if dates:
            chosen.first_seen_at = min(dates)
        out.append(chosen)
    return out


def process_company(company: Company, rules: Rules, log: Callable[[str], None], cached=None, search_start=0, search_offsets=None) -> CompanyResult:
    res = CompanyResult(company)
    if not company.enabled:
        res.status, res.message = "disabled", "enabled: false"
        return res
    if company.error:
        res.status, res.message = "unsupported", company.error
        return res
    now = rules.now or utcnow()
    cached = cached or {}
    session = make_session()
    notes = []
    try:
        if company.ats == "workday" and FETCHERS["workday"] is fetch_workday:
            jobs = fetch_workday(company, session, rules, search_start, search_offsets)
        else:
            jobs = FETCHERS[company.ats](company, session, rules)
        res.fetched = len(jobs)
        res.full_board = getattr(jobs, "full_board", False)
        res.next_search_index = getattr(jobs, "next_search_index", None)
        res.next_search_offsets = getattr(jobs, "next_search_offsets", None)
        notes.extend(getattr(jobs, "notes", []))
    except Exception as ex:
        res.status, res.message = "error", f"{type(ex).__name__}: {str(ex)[:220]}"
        if isinstance(ex, requests.HTTPError) and ex.response is not None:
            res.message = f"HTTP {ex.response.status_code}: {str(ex)[:180]}"
        if not isinstance(ex, (requests.RequestException, RateLimited)):
            log(traceback.format_exc(limit=3))
        if hasattr(session, "close"):
            session.close()
        return res

    pending = []
    for job in jobs:
        job.company_id = company.company_id or company.name.casefold()
        if not job.title or not job.url:
            _drop(res, "missing title or URL")
            res.full_board = False
            notes.append("invalid listing omitted")
            continue
        old = cached.get(job.key)
        job.first_seen_at = old.first_seen_at if old and old.first_seen_at else now
        job.last_seen_at = now
        job.availability = "observed"
        job.listing_fingerprint = fingerprint(job)
        if old:
            job.previous_restriction = _restriction(old, rules)
        if (job.description or "").strip():
            job.detail_status = "loaded"
            job.detail_fetched_at = now
            job.previous_restriction = ""
        elif job.detail_ref:
            # Only use unexpired cached details for an unchanged listing. Pending
            # candidates from earlier runs get priority when the cap is reached.
            if (old and old.description and old.detail_status in ("loaded", "cached") and old.detail_fetched_at
                and old.listing_fingerprint == job.listing_fingerprint
                and now - old.detail_fetched_at < timedelta(hours=rules.detail_cache_hours)):
                _restore_detail(job, old)
                job.detail_status = "cached"
                job.previous_restriction = ""
                res.cache_hits += 1
            else:
                job.detail_status = "pending"
                if (recent_status(job, rules, now) not in ("old", "future", "unknown")
                    and not F.title_excluded(job.title, rules) and not F.employment_blocked(job.employment, rules)
                    and classify_role(job.title, rules) != "Excluded"
                    and (F.title_is_candidate(job.title, rules) or classify_role(job.title, rules) != "Related engineering")
                    and (evaluate_locations(job.locations, job.country_hint, True)[0] or len(job.locations) > 1)):
                    pending.append((job, old))
        else:
            job.detail_status = "unavailable"
        res.jobs.append(job)

    # Resume recent unfinished Workday detail work even when a capped search
    # no longer returns the posting this run. Never advance last_seen on a cache read.
    if company.ats == "workday" and res.status != "error":
        seen_keys = {j.key for j in res.jobs}
        for old in cached.values():
            if (old.key not in seen_keys and old.availability != "not_observed_full_board"
                and old.detail_status in ("pending", "deferred", "failed") and old.detail_ref
                and old.last_seen_at and now - old.last_seen_at <= timedelta(days=rules.max_unseen_days)
                and recent_status(old, rules, now) not in ("old", "future", "unknown")
                and not F.title_excluded(old.title, rules)
                and classify_role(old.title, rules) != "Excluded"
                and (F.title_is_candidate(old.title, rules) or classify_role(old.title, rules) != "Related engineering")):
                j = copy.deepcopy(old)
                j.availability = "not_rechecked"
                res.jobs.append(j)
                pending.append((j, old))

    pending.sort(key=lambda x: (
        not (x[1] and x[1].detail_status in ("pending", "failed", "deferred")),
        not bool(F.assess_relevance(x[0].title, "", rules).by_title),
        -(x[0].posted or date.min).toordinal()))
    detail_failures = 0
    deferred = 0
    stop = False
    try:
        for i, (job, old) in enumerate(pending):
            if stop or i >= rules.max_detail_fetches:
                job.detail_status = "deferred"
                deferred += 1
                continue
            try:
                load_detail(job, session, rules)
                if job.detail_status == "loaded":
                    job.previous_restriction = ""
                else:
                    detail_failures += 1
            except Exception as ex:
                detail_failures += 1
                job.detail_status = "failed"
                if old and old.description and old.listing_fingerprint == job.listing_fingerprint:
                    _restore_detail(job, old)
                    job.detail_status = "stale_cache"
                else:
                    job.description = None
                if isinstance(ex, RateLimited):
                    stop = True
                    notes.append("detail requests rate limited; remaining candidates deferred")
    finally:
        if hasattr(session, "close"):
            session.close()
    if deferred:
        notes.append(f"{deferred} description(s) deferred (cap or rate limit)")
    if detail_failures:
        notes.append(f"{detail_failures} description(s) unavailable or failed")
    res.jobs = _consolidate(res.jobs, rules)
    for job in res.jobs:
        row, why = evaluate_job(job, rules, company)
        if row is None:
            _drop(res, why)
        else:
            res.rows.append(row)
    res.kept = len(res.rows)
    if notes:
        res.status, res.message = "partial", "; ".join(dict.fromkeys(notes))
    return res


def merge_rows(rows: list[Row]) -> list[Row]:
    """Exact identity only; different requisitions with the same title remain distinct."""
    groups = {}
    for r in rows:
        key = r.job_key or (r.company.casefold(), r.ats, r.source_id or r.url)
        groups.setdefault(key, []).append(r)
    merged = []
    for g in groups.values():
        r = copy.deepcopy(max(g, key=lambda x: (x.sponsorship_rank, x.candidate_score)))
        r.locations = list(dict.fromkeys(l for x in g for l in x.locations))
        r.all_urls = list(dict.fromkeys(u for x in g for u in x.all_urls if u))
        merged.append(r)
    return sorted(merged, key=lambda r: (r.candidate_score, r.posted or date.min, r.company.casefold()), reverse=True)


def run(companies: list[Company], rules: Rules, log: Callable[[str], None] = print, state=None):
    rules.now = rules.now or utcnow()
    snapshots = {c.company_id or c.name.casefold(): state.jobs_for(c) if state else {} for c in companies}
    cursors = {c.company_id or c.name.casefold(): state.search_index(c) if state else 0 for c in companies}
    offsets = {c.company_id or c.name.casefold(): state.search_offsets(c) if state else {} for c in companies}
    workday_slots = threading.Semaphore(rules.workday_workers)

    def one(c):
        key = c.company_id or c.name.casefold()
        # Workday-specific concurrency limit independently of other providers.
        if c.ats == "workday":
            with workday_slots:
                return process_company(c, rules, log, snapshots[key], cursors[key], offsets[key])
        return process_company(c, rules, log, snapshots[key], cursors[key], offsets[key])

    with ThreadPoolExecutor(max_workers=rules.workers) as pool:
        results = list(pool.map(one, companies))
    if state:
        state.record_run(results, rules.now)
    return merge_rows([row for r in results for row in r.rows]), results
