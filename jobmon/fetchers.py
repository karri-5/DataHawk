"""One fetcher per hiring platform. Each reads the company's OFFICIAL public job-board feed
(the same data the company's careers page displays) and returns normalised Job objects.

Greenhouse, Lever and Ashby return full descriptions in one call. SmartRecruiters and Workday
only list titles/locations, so their descriptions are loaded later (load_detail) and only for
jobs that survive the cheap title/location filters.
"""
from __future__ import annotations

import re
import time
import random
import threading
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from datetime import date, timedelta, timezone
from typing import Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import Company, Rules
from .locations import country_hint_from_code, split_locations
from .models import Job
from .textutil import html_to_text, parse_date
from .dates import apply_publication, parse_timestamp, utcnow

UA = {"User-Agent": "Mozilla/5.0 (compatible; PersonalJobMonitor/2.0; +official-career-feeds)"}


class RateLimited(Exception):
    """The site answered 429 repeatedly. Partial results are kept; the next run tries again."""


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(UA)
    retry = Retry(total=2, connect=2, read=1, status=0, backoff_factor=1,
                  allowed_methods=frozenset(["GET", "POST"]), respect_retry_after_header=False, backoff_jitter=0.5)
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s



class FetchBatch(list):
    """Normalized postings plus explicit completeness and diagnostics."""
    def __init__(self, jobs=(), *, notes=(), full_board=True):
        super().__init__(jobs)
        self.notes = list(notes)
        self.full_board = full_board
        self.next_search_index = None
        self.next_search_offsets = None


_HOSTS = {}
_HOSTS_LOCK = threading.Lock()


def request(s, method, url, rules, **kw):
    """Bound host concurrency, respect Retry-After on transient responses,
    and defer when the requested wait exceeds the configured budget."""
    host = url.split("/")[2]
    with _HOSTS_LOCK:
        slots = _HOSTS.setdefault(host, threading.BoundedSemaphore(1 if "myworkdayjobs.com" in host else 2))
    transient = {429, 500, 502, 503, 504}
    for attempt in range(3):
        with slots:
            r = getattr(s, method)(url, timeout=rules.http_timeout, **kw)
        if r.status_code not in transient:
            r.raise_for_status()
            return r
        raw = (r.headers or {}).get("Retry-After", "")
        try:
            wait = max(0.0, float(raw))
        except (ValueError, TypeError):
            try:
                wait = max(0.0, (parsedate_to_datetime(raw) - utcnow()).total_seconds())
            except (ValueError, TypeError, OverflowError):
                wait = 5 * (2 ** attempt)
        if wait > rules.max_retry_wait or attempt == 2:
            if r.status_code == 429 or raw:
                raise RateLimited(f"HTTP {r.status_code} from {host}; retry deferred")
            r.raise_for_status()
            raise requests.HTTPError(f"HTTP {r.status_code} from {host}", response=r)
        time.sleep(wait + random.uniform(0, 0.5))
    raise RateLimited("transient response; retry deferred")


def stamp(job, c, source_id, value, source, rules, updated=None):
    job.company_id = c.company_id or c.name.casefold()
    job.source_id = str(source_id or "")
    job.updated_at = parse_timestamp(updated)
    apply_publication(job, value, source, rules.timezone)
    if not job.date_source and updated:
        job.date_source = "updated only (publication unknown)"
    if job.description is not None:
        job.detail_status = "loaded" if job.description.strip() else "unavailable"
        if job.detail_status == "loaded":
            job.detail_fetched_at = rules.now or utcnow()
    return job

# -------------------------------------------------------------- Greenhouse ---
def fetch_greenhouse(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    r = request(s, "get", f"https://boards-api.greenhouse.io/v1/boards/{c.slug}/jobs", rules,
              params={"content": "true"})
    out = []
    data = r.json()
    if not isinstance(data.get("jobs"), list):
        raise ValueError("expected jobs array")
    for j in data["jobs"]:
        employment = ""
        for m in j.get("metadata") or []:
            if re.search(r"employment|job\s*type|worker\s*type", str(m.get("name", "")), re.I):
                val = m.get("value")
                employment = ", ".join(val) if isinstance(val, list) else str(val or "")
        out.append(stamp(Job(
            company=c.name, ats="greenhouse",
            title=j.get("title") or "",
            url=j.get("absolute_url") or "",
            locations=split_locations((j.get("location") or {}).get("name") or ""),
            description=html_to_text(j.get("content")),
            employment=employment,
        ), c, j.get("id"), j.get("first_published"), "greenhouse.first_published", rules, j.get("updated_at")))
    return FetchBatch(out)


# ------------------------------------------------------------------- Lever ---
def fetch_lever(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    host = "api.eu.lever.co" if c.region == "eu" else "api.lever.co"
    r = request(s, "get", f"https://{host}/v0/postings/{c.slug}", rules, params={"mode": "json"})
    out = []
    for j in r.json():
        cats = j.get("categories") or {}
        locs = cats.get("allLocations") or ([cats["location"]] if cats.get("location") else [])
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts.append(lst.get("text") or "")                 # section title, e.g. "Preferred qualifications"
            parts.append(html_to_text(lst.get("content")))
        parts.append(j.get("additionalPlain") or "")
        out.append(stamp(Job(
            company=c.name, ats="lever",
            title=j.get("text") or "",
            url=j.get("hostedUrl") or "",
            locations=[loc for l in locs for loc in split_locations(l)],
            description="\n".join(p for p in parts if p),
            employment=cats.get("commitment") or "",
            country_hint=country_hint_from_code(j.get("country") or ""),
        ), c, j.get("id"), j.get("publishedAt"), "lever.publishedAt", rules, j.get("updatedAt")))
        out[-1].created_at = parse_timestamp(j.get("createdAt"))
        if not out[-1].posted and j.get("createdAt"):
            out[-1].date_source = "lever.createdAt only (publication unknown)"
    return FetchBatch(out)


# ------------------------------------------------------------------- Ashby ---
def fetch_ashby(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    r = request(s, "get", f"https://api.ashbyhq.com/posting-api/job-board/{c.slug}", rules)
    out = []
    data = r.json()
    if not isinstance(data.get("jobs"), list):
        raise ValueError("expected jobs array")
    for j in data["jobs"]:
        if j.get("isListed") is False:
            continue
        locs = [j.get("location")] + [(x or {}).get("location") for x in (j.get("secondaryLocations") or [])]
        country = (((j.get("address") or {}).get("postalAddress")) or {}).get("addressCountry") or ""
        out.append(stamp(Job(
            company=c.name, ats="ashby",
            title=j.get("title") or "",
            url=j.get("jobUrl") or "",
            locations=[loc for l in locs if l for loc in split_locations(l)],
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            employment=j.get("employmentType") or "",
            country_hint=country_hint_from_code(country),
        ), c, j.get("id"), j.get("publishedAt"), "ashby.publishedAt", rules, j.get("updatedAt")))
    return FetchBatch(out)


# --------------------------------------------------------- SmartRecruiters ---
def fetch_smartrecruiters(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    out, offset, notes = [], 0, []
    while offset < 1000:
        try:
            r = request(s, "get", f"https://api.smartrecruiters.com/v1/companies/{c.slug}/postings", rules,
                        params={"limit": 100, "offset": offset, "country": "us"})
        except (RateLimited, requests.RequestException) as ex:
            if not out:
                raise
            notes.append(f"listing interrupted: {ex}")
            break
        data = r.json()
        content = data.get("content")
        if not isinstance(content, list):
            raise ValueError("expected content array")
        for j in content:
            loc = j.get("location") or {}
            loc_str = ", ".join(p for p in (loc.get("city"), (loc.get("region") or "").upper()
                                            if len(loc.get("region") or "") == 2 else loc.get("region"),
                                            (loc.get("country") or "").upper()) if p)
            out.append(stamp(Job(
                company=c.name, ats="smartrecruiters",
                title=j.get("name") or "",
                url=f"https://jobs.smartrecruiters.com/{c.slug}/{j['id']}",
                locations=[loc_str] if loc_str else [],
                employment=(j.get("typeOfEmployment") or {}).get("label") or "",
                country_hint=country_hint_from_code((loc.get("country") or "")),
                detail_ref={"slug": c.slug, "id": j["id"]},
            ), c, j["id"], j.get("releasedDate"), "smartrecruiters.releasedDate", rules))
        offset += 100
        if not content or offset >= data.get("totalFound", 0):
            break
    if offset >= 1000 and offset < data.get("totalFound", 0):
        notes.append("SmartRecruiters pagination capped at 1000")
    return FetchBatch(out, notes=notes, full_board=False)


# ----------------------------------------------------------------- Workday ---
_US_COUNTRY = re.compile(r"united\s+states|^usa?$|^u\.s", re.I)


def _wd_us_facet_ids(facets) -> list[str]:
    """Finds the 'United States' value ids inside Workday's (nested) location-country facet."""
    found: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("facetParameter") == "locationCountry":
                for v in node.get("values") or []:
                    if _US_COUNTRY.search(str(v.get("descriptor", ""))) and v.get("id"):
                        found.append(v["id"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(facets)
    return found


def _wd_posted_on(text: str, today=None):
    """Interpret relative day labels, not exact publication timestamps."""
    t = (text or "").lower()
    today = today or date.today()
    if "today" in t:
        return today
    if "yesterday" in t:
        return today - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*day", t)
    return today - timedelta(days=int(m.group(1))) if m else None


def fetch_workday(c: Company, s: requests.Session, rules: Rules, search_start=0, search_offsets=None) -> FetchBatch:
    base = f"https://{c.host}/wday/cxs/{c.tenant}/{c.site}"
    notes, seen = [], {}
    now = rules.now or utcnow()
    today = now.astimezone(ZoneInfo(rules.timezone)).date()

    def post(body):
        time.sleep(rules.workday_delay)
        return request(s, "post", f"{base}/jobs", rules, json=body).json()

    facets = {}
    try:
        probe = post({"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        ids = _wd_us_facet_ids(probe.get("facets"))
        if ids:
            facets = {"locationCountry": ids}
    except RateLimited:
        raise
    except requests.RequestException as ex:
        notes.append(f"country facet probe failed: {type(ex).__name__}")

    terms = list(dict.fromkeys(rules.workday_terms or ["data"]))
    start = search_start % len(terms)
    next_index = (start + 1) % len(terms)
    progress = dict(search_offsets or {})
    for index in [(start + i) % len(terms) for i in range(len(terms))]:
        term = terms[index]
        offset, total, read = 0, None, 0
        resume_at = int(progress.get(term, 0) or 0)
        while read < rules.workday_max_jobs:
            try:
                page_limit = min(20, rules.workday_max_jobs - read)
                data = post({"appliedFacets": facets, "limit": page_limit, "offset": offset, "searchText": term})
                postings = data.get("jobPostings")
                if not isinstance(postings, list):
                    raise ValueError("expected Workday jobPostings array")
                total = int(data.get("total", len(postings)))
            except (RateLimited, requests.RequestException, ValueError) as ex:
                if not seen:
                    raise
                notes.append(f"search '{term}' interrupted at offset {offset}: {type(ex).__name__}: {ex}")
                batch = FetchBatch(seen.values(), notes=notes, full_board=False)
                batch.next_search_index = (index + 1) % len(terms)
                progress[term] = offset or resume_at
                batch.next_search_offsets = progress
                return batch
            new_count = 0
            for j in postings:
                path = j.get("externalPath") or ""
                if not path.startswith("/job/") or path in seen:
                    continue
                new_count += 1
                # Workday detail IDs are not available on every tenant.
                req = j.get("jobReqId") or j.get("requisitionId")
                if not req:
                    suffix = re.search(r"_((?:R|JR|REQ)[-_]?\d[\w-]*)$", path, re.I)
                    req = suffix.group(1) if suffix else path
                job = Job(company=c.name, ats="workday", title=j.get("title") or "",
                          url=f"https://{c.host}/{c.site}{path}", locations=split_locations(j.get("locationsText") or ""),
                          country_hint="US" if facets else "", detail_ref={"base": base, "path": path})
                stamp(job, c, req, None, "", rules)
                relative = _wd_posted_on(j.get("postedOn"), today)
                if relative:
                    job.posted = relative
                    job.date_source = "workday.relative"
                    job.date_precision = "relative_lower_bound" if "+" in str(j.get("postedOn")) else "relative_day"
                seen[path] = job
            read += len(postings)
            offset += len(postings)
            if not postings or offset >= total:
                if not postings and offset < total:
                    notes.append(f"search '{term}' ended early ({offset}/{total})")
                progress[term] = 0 if offset >= total else offset
                break
            if len(postings) < page_limit:
                notes.append(f"search '{term}' returned short page ({offset}/{total})")
                progress[term] = offset
                break
            if read == len(postings) and resume_at > offset and resume_at < total:
                offset = resume_at
                notes.append(f"search '{term}' resumed at offset {resume_at}; earlier pages not fully rechecked")
        if total is not None and offset < total and read >= rules.workday_max_jobs:
            progress[term] = offset
            notes.append(f"search '{term}' capped (next offset {offset}/{total})")
    batch = FetchBatch(seen.values(), notes=notes, full_board=False)
    batch.next_search_index = next_index
    batch.next_search_offsets = progress
    return batch


# -------------------------------------------------------------- detail load ---
def load_detail(job: Job, s: requests.Session, rules: Rules) -> None:
    """Fills description / location / employment for SmartRecruiters and Workday jobs."""
    ref = job.detail_ref or {}
    time.sleep(rules.detail_delay)
    if job.ats == "smartrecruiters":
        r = request(s, "get", f"https://api.smartrecruiters.com/v1/companies/{ref['slug']}/postings/{ref['id']}", rules)
        data = r.json()
        sections = (data.get("jobAd") or {}).get("sections") or {}
        order = ("jobDescription", "qualifications", "additionalInformation", "companyDescription")
        parts = []
        for key in order:
            sec = sections.get(key) or {}
            if sec.get("text"):
                parts.append((sec.get("title") or "") + "\n" + html_to_text(sec["text"]))
        job.description = "\n".join(parts)
        job.url = data.get("postingUrl") or job.url
        if not job.employment:
            job.employment = (data.get("typeOfEmployment") or {}).get("label") or ""
    elif job.ats == "workday":
        r = request(s, "get", f"{ref['base']}{ref['path']}", rules)
        info = r.json().get("jobPostingInfo") or {}
        if not isinstance(info, dict) or not info:
            raise ValueError("missing Workday detail object")
        job.description = html_to_text(info.get("jobDescription"))
        additional = info.get("additionalLocations") or []
        if isinstance(additional, str):
            additional = [additional]
        locs = [info.get("location")] + list(additional)
        locs = [loc for l in locs if isinstance(l, str) for loc in split_locations(l)]
        if locs:
            job.locations = locs
        country = (info.get("country") or {}).get("descriptor") or ""
        if country:
            job.country_hint = country_hint_from_code(country)
        job.employment = info.get("timeType") or job.employment
        apply_publication(job, info.get("startDate"), "workday.startDate", rules.timezone)
        job.url = info.get("externalUrl") or job.url
    job.detail_ref = None
    job.detail_status = "loaded" if (job.description or "").strip() else "unavailable"
    if job.detail_status == "loaded":
        job.detail_fetched_at = rules.now or utcnow()


FETCHERS: dict[str, Callable[[Company, requests.Session, Rules], list[Job]]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "workday": fetch_workday,
}
