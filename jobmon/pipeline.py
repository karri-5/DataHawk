from __future__ import annotations

import re
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Optional

import requests

from . import filters as F
from .config import Company, Rules
from .fetchers import FETCHERS, RateLimited, load_detail, make_session
from .locations import evaluate_locations
from .models import Job, Row
from .textutil import normalize_title


@dataclass
class CompanyResult:
    company: Company
    fetched: int = 0
    kept: int = 0
    status: str = "ok"                    # ok | partial | error | unsupported | disabled
    message: str = ""
    rows: list[Row] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)


def _drop(res: CompanyResult, why: str) -> None:
    res.dropped[why] = res.dropped.get(why, 0) + 1


# ----------------------------------------------------------- one job -> row ---
def evaluate_job(job: Job, rules: Rules) -> tuple[Optional[Row], str]:
    """Runs a job (with description loaded) through every rule. Returns (row, '') or (None, why)."""
    keep, us_locs = evaluate_locations(job.locations, job.country_hint, rules.include_unknown_location)
    if not keep:
        return None, "not US"
    if F.employment_blocked(job.employment, rules):
        return None, "not full-time"
    if not F.is_fresh(job.posted, rules):
        return None, f"older than {rules.max_age_days} days"
    rel = F.assess_relevance(job.title, job.description, rules)
    if not rel.relevant:
        return None, "not data-related"
    exp = F.check_experience(job.description, rules)
    if exp.status == "skip":
        return None, "experience out of range"
    sp = F.detect_sponsorship(job.description, rules)
    if F.sponsorship_excluded(sp, rules):
        return None, "excluded: no sponsorship / citizen only"
    return Row(
        company=job.company, title=job.title, posted=job.posted, locations=us_locs,
        experience=exp.label, sponsorship=sp.label, sponsorship_note=sp.note,
        employment=job.employment or "Not specified", score=rel.score,
        matched=", ".join(rel.matched), url=job.url, all_urls=[job.url], ats=job.ats,
        sponsorship_rank=sp.rank,
    ), ""


def process_company(company: Company, rules: Rules, log: Callable[[str], None]) -> CompanyResult:
    res = CompanyResult(company)
    if not company.enabled:
        res.status, res.message = "disabled", "enabled: false"
        return res
    if company.error:
        res.status, res.message = "unsupported", company.error
        return res

    session = make_session()
    try:
        jobs = FETCHERS[company.ats](company, session, rules)
    except RateLimited as ex:
        res.status, res.message = "error", f"rate limited ({ex}); will work on the next run"
        return res
    except requests.HTTPError as ex:
        code = ex.response.status_code if ex.response is not None else "?"
        hint = " (board not found - check the slug/URL)" if code == 404 else ""
        res.status, res.message = "error", f"HTTP {code}{hint}"
        return res
    except Exception as ex:                                    # noqa: BLE001 - one bad company must not stop the run
        res.status, res.message = "error", f"{type(ex).__name__}: {str(ex)[:160]}"
        if not isinstance(ex, requests.RequestException):      # network errors need no stack trace
            log(traceback.format_exc(limit=3))
        return res

    res.fetched = len(jobs)

    # ---- cheap filters first (no extra requests) ----
    survivors: list[tuple[Job, bool]] = []     # (job, title_is_strong)
    for job in jobs:
        if not job.title or not job.url:
            continue
        if F.title_excluded(job.title, rules):
            _drop(res, "excluded title / not full-time")
            continue
        if F.employment_blocked(job.employment, rules):
            _drop(res, "not full-time")
            continue
        keep, _ = evaluate_locations(job.locations, job.country_hint, rules.include_unknown_location)
        if not keep:
            _drop(res, "not US")
            continue
        if not F.is_fresh(job.posted, rules, slack=1):          # slack: list dates can be approximate
            _drop(res, f"older than {rules.max_age_days} days")
            continue
        if not F.title_is_candidate(job.title, rules):
            _drop(res, "not data-related")
            continue
        strong = any(rx.search(job.title) for rx in rules.title_match)
        survivors.append((job, strong))

    # ---- load descriptions that need an extra request, strongest titles first, capped ----
    needs_detail = [(j, s) for j, s in survivors if j.description is None and j.detail_ref]
    needs_detail.sort(key=lambda js: not js[1])
    skipped_cap = 0
    failed_detail = 0
    rate_limited = False
    for i, (job, _) in enumerate(needs_detail):
        if i >= rules.max_detail_fetches:
            skipped_cap = len(needs_detail) - i
            break
        try:
            load_detail(job, session, rules)
        except RateLimited:
            rate_limited = True
            skipped_cap += len(needs_detail) - i
            break
        except Exception:                                      # noqa: BLE001
            failed_detail += 1
            job.description = ""                               # keep going without a description
            job.detail_ref = None

    # ---- full evaluation ----
    for job, _ in survivors:
        if job.description is None and job.detail_ref:         # never loaded (cap / rate limit)
            _drop(res, "description not loaded")
            continue
        row, why = evaluate_job(job, rules)
        if row is None:
            _drop(res, why)
        else:
            res.rows.append(row)

    res.kept = len(res.rows)
    notes = []
    if skipped_cap:
        notes.append(f"{skipped_cap} job(s) not read (cap or rate limit)")
    if failed_detail:
        notes.append(f"{failed_detail} description(s) failed to load")
    if rate_limited:
        res.status = "partial"
    if notes:
        res.message = "; ".join(notes)
        res.status = "partial" if res.status == "ok" else res.status
    return res


# ----------------------------------------------------------------- merging ---
def merge_rows(rows: list[Row]) -> list[Row]:
    """Same company + same normalised title in several cities -> one row."""
    groups: dict[tuple[str, str], list[Row]] = {}
    for r in rows:
        groups.setdefault((r.company, normalize_title(r.title)), []).append(r)

    merged: list[Row] = []
    for group in groups.values():
        first = group[0]
        if len(group) == 1:
            merged.append(first)
            continue
        locs: list[str] = []
        urls: list[str] = []
        for g in group:
            for loc in g.locations:
                if loc not in locs:
                    locs.append(loc)
            for u in g.all_urls:
                if u and u not in urls:
                    urls.append(u)
        dates = [g.posted for g in group if g.posted]
        strictest = max(group, key=lambda g: g.sponsorship_rank)
        best = max(group, key=lambda g: g.score)
        merged.append(Row(
            company=first.company, title=first.title,
            posted=max(dates) if dates else None,
            locations=locs, experience=first.experience,
            sponsorship=strictest.sponsorship, sponsorship_note=strictest.sponsorship_note,
            employment=first.employment, score=best.score, matched=best.matched,
            url=urls[0] if urls else first.url, all_urls=urls, ats=first.ats,
            sponsorship_rank=strictest.sponsorship_rank,
        ))
    merged.sort(key=lambda r: (r.posted or date.min, r.company.lower()), reverse=True)
    return merged


def run(companies: list[Company], rules: Rules, log: Callable[[str], None] = print):
    with ThreadPoolExecutor(max_workers=max(1, rules.workers)) as pool:
        results = list(pool.map(lambda c: process_company(c, rules, log), companies))
    all_rows = [row for r in results for row in r.rows]
    return merge_rows(all_rows), results
