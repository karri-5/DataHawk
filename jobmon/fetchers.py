"""One fetcher per hiring platform. Each reads the company's OFFICIAL public job-board feed
(the same data its careers page displays) and returns a FetchResult of normalised Jobs.

Greenhouse, Lever and Ashby return full descriptions in one call. SmartRecruiters and Workday
only list titles/locations, so their descriptions are loaded later (load_detail) - and only for
jobs that survive the cheap title/location/date filters and aren't already cached in the database.

Every request goes through the politeness layer in netutil (per-platform gate, backoff, Retry-After).
A fetcher never reports a list as complete unless it really reached the end of it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import filters as F
from .config import Company, Rules
from .locations import country_hint_from_code, split_locations
from .models import FetchResult, Job, fingerprint
from .netutil import Gate, Metrics, RateLimited, request_with_backoff
from .textutil import html_to_text, parse_date

# Looks like an ordinary browser. Some tenants' firewalls answer 429 to obvious bot signatures.
UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/131.0.0.0 Safari/537.36"),
      "Accept": "application/json", "Accept-Language": "en-US,en;q=0.9"}


def make_session() -> requests.Session:
    """Connection-level retries only. Throttling and 5xx are handled (with backoff) in netutil."""
    s = requests.Session()
    s.headers.update(UA)
    s.mount("https://", HTTPAdapter(max_retries=Retry(total=2, connect=2, read=0, status=0, backoff_factor=1)))
    return s


@dataclass
class Ctx:
    """Everything a fetcher needs: a session, the platform's gate, and where to count requests."""
    session: requests.Session
    gate: Gate
    metrics: Metrics
    rules: Rules

    def get(self, url: str, **kw) -> requests.Response:
        return request_with_backoff(self.session, self.gate, self.metrics, "GET", url,
                                    timeout=self.rules.http_timeout, policy=self.rules.retry, **kw)

    def post(self, url: str, **kw) -> requests.Response:
        return request_with_backoff(self.session, self.gate, self.metrics, "POST", url,
                                    timeout=self.rules.http_timeout, policy=self.rules.retry, **kw)


def _job(c: Company, ats: str, native_id, title, url, locations, posted, **kw) -> Job:
    return Job(company=c.name, company_key=c.key, ats=ats, native_id=str(native_id), title=title or "",
               url=url or "", locations=locations, posted=posted,
               fingerprint=kw.pop("fingerprint", "") or fingerprint(title or "", "|".join(locations), kw.get("req_id", "")),
               **kw)


# -------------------------------------------------------------- Greenhouse ---
def fetch_greenhouse(c: Company, ctx: Ctx) -> FetchResult:
    r = ctx.get(f"https://boards-api.greenhouse.io/v1/boards/{c.slug}/jobs", params={"content": "true"})
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        employment = ""
        for m in j.get("metadata") or []:
            if re.search(r"employment|job\s*type|worker\s*type", str(m.get("name", "")), re.I):
                val = m.get("value")
                employment = ", ".join(val) if isinstance(val, list) else str(val or "")
        out.append(_job(
            c, "greenhouse", j["id"], j.get("title"), j.get("absolute_url"),
            split_locations((j.get("location") or {}).get("name") or ""),
            parse_date(j.get("first_published") or j.get("updated_at")),
            description=html_to_text(j.get("content")), employment=employment,
            req_id=str(j.get("requisition_id") or ""), detail_state="inline"))
    return FetchResult(out)


# ------------------------------------------------------------------- Lever ---
def fetch_lever(c: Company, ctx: Ctx) -> FetchResult:
    host = "api.eu.lever.co" if c.region == "eu" else "api.lever.co"
    r = ctx.get(f"https://{host}/v0/postings/{c.slug}", params={"mode": "json"})
    r.raise_for_status()
    out = []
    for j in r.json():
        cats = j.get("categories") or {}
        locs = cats.get("allLocations") or ([cats["location"]] if cats.get("location") else [])
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts.append(lst.get("text") or "")                 # section title, e.g. "Preferred qualifications"
            parts.append(html_to_text(lst.get("content")))
        parts.append(j.get("additionalPlain") or "")
        out.append(_job(
            c, "lever", j["id"], j.get("text"), j.get("hostedUrl"),
            [loc for l in locs for loc in split_locations(l)], parse_date(j.get("createdAt")),
            description="\n".join(p for p in parts if p), employment=cats.get("commitment") or "",
            country_hint=country_hint_from_code(j.get("country") or ""), detail_state="inline"))
    return FetchResult(out)


# ------------------------------------------------------------------- Ashby ---
def fetch_ashby(c: Company, ctx: Ctx) -> FetchResult:
    r = ctx.get(f"https://api.ashbyhq.com/posting-api/job-board/{c.slug}")
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location")] + [(x or {}).get("location") for x in (j.get("secondaryLocations") or [])]
        country = (((j.get("address") or {}).get("postalAddress")) or {}).get("addressCountry") or ""
        out.append(_job(
            c, "ashby", j["id"], j.get("title"), j.get("jobUrl"),
            [loc for l in locs if l for loc in split_locations(l)], parse_date(j.get("publishedAt")),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            employment=j.get("employmentType") or "", country_hint=country_hint_from_code(country),
            detail_state="inline"))
    return FetchResult(out)


# --------------------------------------------------------- SmartRecruiters ---
def fetch_smartrecruiters(c: Company, ctx: Ctx) -> FetchResult:
    out: list[Job] = []
    notes: list[str] = []
    offset, complete = 0, True
    while True:
        try:
            r = ctx.get(f"https://api.smartrecruiters.com/v1/companies/{c.slug}/postings",
                        params={"limit": 100, "offset": offset, "country": "us"})
            r.raise_for_status()
        except RateLimited as ex:
            if not out:
                raise
            complete, notes = False, [f"rate limited after {len(out)} postings ({ex})"]
            break
        data = r.json()
        content = data.get("content", [])
        for j in content:
            loc = j.get("location") or {}
            region = loc.get("region") or ""
            loc_str = ", ".join(p for p in (loc.get("city"), region.upper() if len(region) == 2 else region,
                                            (loc.get("country") or "").upper()) if p)
            out.append(_job(
                c, "smartrecruiters", j["id"], j.get("name"),
                f"https://jobs.smartrecruiters.com/{c.slug}/{j['id']}",
                [loc_str] if loc_str else [], parse_date(j.get("releasedDate")),
                employment=(j.get("typeOfEmployment") or {}).get("label") or "",
                country_hint=country_hint_from_code(loc.get("country") or ""),
                req_id=str(j.get("refNumber") or ""),
                detail_ref={"slug": c.slug, "id": j["id"]}))
        offset += 100
        if not content or offset >= data.get("totalFound", 0):
            break
        if offset >= 2000:
            complete, notes = False, [f"read the first 2000 of {data.get('totalFound')} postings"]
            break
    return FetchResult(out, complete, notes)


# ----------------------------------------------------------------- Workday ---
_US_COUNTRY = re.compile(r"united\s+states|^usa?$|^u\.s", re.I)
_REQ_IN_BULLET = re.compile(r"^[A-Za-z]{0,5}[-_ ]?\d{3,}")
_REQ_IN_PATH = re.compile(r"_([A-Za-z]{0,4}-?\d{3,})(?:-\d+)?$")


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


def wd_age_days(text: str) -> Optional[int]:
    """'Posted Today' -> 0, 'Posted 3 Days Ago' -> 3, 'Posted 30+ Days Ago' -> 30. None if unreadable."""
    t = (text or "").lower()
    if "today" in t:
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)\+?\s*day", t)
    return int(m.group(1)) if m else None


@dataclass
class _Crawl:
    jobs: dict = field(default_factory=dict)        # externalPath -> Job (insertion = list order)
    complete: bool = True
    note: str = ""
    sorted_ok: bool = True                          # list looked newest-first
    capped: bool = False                            # stopped because of the posting cap
    stopped_early: bool = False                     # stopped because the rest is older than the freshness window


def fetch_workday(c: Company, ctx: Ctx) -> FetchResult:
    rules = ctx.rules
    base = f"https://{c.host}/wday/cxs/{c.tenant}/{c.site}"
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "Origin": f"https://{c.host}", "Referer": f"https://{c.host}/{c.site}"}   # what the careers page itself sends

    def post(body: dict) -> dict:
        r = ctx.post(f"{base}/jobs", json=body, headers=headers)
        r.raise_for_status()
        return r.json()

    notes: list[str] = []
    # Probe once for the "United States" country filter (not every tenant has one).
    facets: dict = {}
    try:
        ids = _wd_us_facet_ids(post({"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""}).get("facets"))
        if ids:
            facets = {"locationCountry": ids}
        else:
            notes.append("no United States filter on this site; filtering by location text")
    except requests.HTTPError as ex:
        notes.append(f"country filter unavailable ({ex})")

    cutoff = rules.max_age_days + 1 if rules.max_age_days > 0 else None    # +1: list ages are approximate
    today = F.today()

    def crawl(search: str, max_jobs: int, early_stop: bool, into: Optional[_Crawl] = None) -> _Crawl:
        cr = into or _Crawl()
        offset, total, stale, last_age = 0, None, 0, -1
        head_fresh = False       # did the FIRST page contain a fresh posting? (proof the list starts at "now")
        while offset < max_jobs:
            try:
                data = post({"appliedFacets": facets, "limit": 20, "offset": offset, "searchText": search})
            except RateLimited as ex:
                if not cr.jobs:
                    raise
                cr.complete, cr.note = False, f"rate limited after {len(cr.jobs)} postings ({ex}); the rest is read next run"
                return cr
            postings = data.get("jobPostings") or []
            if total is None:                       # Workday only reports a reliable total on the first page
                total = data.get("total", 0)
            ages: list[Optional[int]] = []
            for j in postings:
                path = j.get("externalPath") or ""
                age = wd_age_days(j.get("postedOn") or "")
                ages.append(age)
                if age is not None:
                    if age < last_age:
                        cr.sorted_ok = False
                    last_age = max(last_age, age)
                if not path or path in cr.jobs:
                    continue
                bullets = [str(b) for b in (j.get("bulletFields") or [])]
                req = next((b for b in bullets if _REQ_IN_BULLET.match(b)), "")
                if not req:
                    m = _REQ_IN_PATH.search(path)
                    req = m.group(1) if m else ""
                cr.jobs[path] = Job(
                    company=c.name, company_key=c.key, ats="workday", native_id=path,
                    title=j.get("title") or "", url=f"https://{c.host}/{c.site}{path}",
                    locations=split_locations(j.get("locationsText") or ""),
                    posted=(today - timedelta(days=age)) if age is not None else None,
                    country_hint="US" if facets else "", req_id=req,
                    fingerprint=fingerprint(j.get("title") or "", j.get("locationsText") or "", req),
                    detail_ref={"base": base, "path": path})
            if offset == 0 and cutoff is not None:
                head_fresh = any(a is not None and a <= cutoff for a in ages)
            offset += 20
            # Early stop is only trusted on a list that demonstrably starts with the newest postings and has
            # stayed in order; otherwise old-looking pages could hide fresh jobs further down.
            if (early_stop and cutoff is not None and cr.sorted_ok and head_fresh
                    and ages and all(a is not None and a > cutoff for a in ages)):
                stale += 1
                if stale >= rules.workday_stale_pages:
                    cr.stopped_early = True
                    cr.note = "stopped early: list is newest-first and the rest is older than the freshness window"
                    return cr
            else:
                stale = 0
            if not postings or offset >= (total or 0):
                return cr
        cr.complete, cr.capped = False, True
        cr.note = f"read the first {max_jobs} of {total} postings"
        return cr

    main = crawl("", rules.workday_max_list_jobs, early_stop=True)
    result = main
    if main.capped and not main.sorted_ok and rules.workday_fallback_terms:
        # Big list that is NOT newest-first: sample it by keyword instead, and say so.
        for term in rules.workday_fallback_terms:
            sub = crawl(term, 100, early_stop=False, into=_Crawl(jobs=result.jobs, sorted_ok=False))
            if not sub.complete and not sub.capped:
                result.complete, result.note = False, sub.note
                break
        else:
            result.complete = False
            result.note = (f"list too large ({main.note}) and not newest-first; searched by keyword instead, "
                           f"so coverage is limited")
    if result.note:
        notes.append(result.note)
    close_since = (today - timedelta(days=max(rules.max_age_days, 0))) if result.stopped_early else None
    return FetchResult(list(result.jobs.values()), result.complete, notes, close_since)


# --------------------------------------------------------- Oracle HCM (CE) ---
_ORACLE_PAGE = 25
_ORACLE_API = "https://{host}/hcmRestApi/resources/latest"


def fetch_oracle(c: Company, ctx: Ctx) -> FetchResult:
    """Oracle Recruiting Cloud 'Candidate Experience' sites (JPMorgan, Goldman Sachs, BNY ...). The list is requested
    newest-first with an exact posting date per job, so we stop once whole pages are older than the freshness window."""
    rules = ctx.rules
    api = _ORACLE_API.format(host=c.host)
    out: dict[str, Job] = {}
    notes: list[str] = []
    offset, total, stale, last_date, sorted_ok, head_fresh = 0, None, 0, None, True, False
    complete, stopped_early, cap = True, False, rules.workday_max_list_jobs
    while offset < cap:
        try:
            r = ctx.get(f"{api}/recruitingCEJobRequisitions", params={
                "onlyData": "true", "expand": "requisitionList.secondaryLocations",
                "finder": f"findReqs;siteNumber={c.site},limit={_ORACLE_PAGE},offset={offset},sortBy=POSTING_DATES_DESC"},
                headers={"Accept": "application/json"})
            r.raise_for_status()
        except RateLimited as ex:
            if not out:
                raise
            complete, notes = False, [f"rate limited after {len(out)} postings ({ex}); the rest is read next run"]
            break
        item = ((r.json().get("items")) or [{}])[0]
        reqs = item.get("requisitionList") or []
        if total is None:
            total = item.get("TotalJobsCount") or 0
        fresh_on_page = 0
        for j in reqs:
            jid = str(j.get("Id") or "")
            posted = parse_date(j.get("PostedDate") or j.get("PostingStartDate"))
            if posted is not None:
                if last_date is not None and posted > last_date:
                    sorted_ok = False
                last_date = posted if last_date is None else min(last_date, posted)
            if F.is_fresh(posted, rules):
                fresh_on_page += 1
            if not jid or jid in out:
                continue
            locs = [j.get("PrimaryLocation") or ""] + [(l or {}).get("Name") or "" for l in (j.get("secondaryLocations") or [])]
            locs = [loc for l in locs if l for loc in split_locations(l)]
            out[jid] = _job(c, "oracle", jid, j.get("Title"),
                            f"https://{c.host}/hcmUI/CandidateExperience/en/sites/{c.site}/job/{jid}",
                            list(dict.fromkeys(locs)), posted, req_id=jid,
                            country_hint=country_hint_from_code(j.get("PrimaryLocationCountry") or ""),
                            detail_ref={"host": c.host, "site": c.site, "id": jid})
        if offset == 0:
            head_fresh = fresh_on_page > 0
        offset += len(reqs)                        # advance by what the site really returned (it may cap page size)
        if rules.max_age_days > 0 and sorted_ok and head_fresh and reqs and fresh_on_page == 0:
            stale += 1
            if stale >= rules.workday_stale_pages:
                stopped_early, notes = True, ["stopped early: list is newest-first and the rest is older than the freshness window"]
                break
        else:
            stale = 0
        if not reqs or offset >= (total or 0):
            break
    else:
        complete = False
        notes = [f"read the first {cap} of {total} postings"]
    close_since = (F.today() - timedelta(days=max(rules.max_age_days, 0))) if stopped_early else None
    return FetchResult(list(out.values()), complete, notes, close_since)


# -------------------------------------------------------------- detail load ---
def load_detail(job: Job, ctx: Ctx) -> None:
    """Fills description / location / employment for SmartRecruiters, Workday and Oracle HCM jobs.
    Sets job.detail_state to 'loaded', or 'gone' when the posting no longer exists."""
    ref = job.detail_ref or {}
    if job.ats == "smartrecruiters":
        r = ctx.get(f"https://api.smartrecruiters.com/v1/companies/{ref['slug']}/postings/{ref['id']}")
        if r.status_code in (404, 410):
            job.detail_state = "gone"
            return
        r.raise_for_status()
        data = r.json()
        sections = (data.get("jobAd") or {}).get("sections") or {}
        parts = []
        for key in ("jobDescription", "qualifications", "additionalInformation", "companyDescription"):
            sec = sections.get(key) or {}
            if sec.get("text"):
                parts.append((sec.get("title") or "") + "\n" + html_to_text(sec["text"]))
        job.description = "\n".join(parts)
        job.url = data.get("postingUrl") or job.url
        if not job.employment:
            job.employment = (data.get("typeOfEmployment") or {}).get("label") or ""
    elif job.ats == "oracle":
        r = ctx.get(f"{_ORACLE_API.format(host=ref['host'])}/recruitingCEJobRequisitionDetails", params={
            "onlyData": "true", "expand": "all", "finder": f'ById;Id="{ref["id"]}",siteNumber={ref["site"]}'},
            headers={"Accept": "application/json"})
        if r.status_code in (404, 410):
            job.detail_state = "gone"
            return
        r.raise_for_status()
        items = r.json().get("items") or []
        if not items:
            job.detail_state = "gone"
            return
        d = items[0]
        parts = [html_to_text(d.get(k)) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                                  "ExternalQualificationsStr") if d.get(k)]
        job.description = "\n".join(p for p in parts if p)
        job.employment = str(d.get("JobSchedule") or d.get("FullTimePartTime") or job.employment or "")
    elif job.ats == "workday":
        r = ctx.get(f"{ref['base']}{ref['path']}", headers={"Accept": "application/json"})
        if r.status_code in (404, 410):
            job.detail_state = "gone"
            return
        r.raise_for_status()
        info = r.json().get("jobPostingInfo") or {}
        job.description = html_to_text(info.get("jobDescription"))
        locs = [info.get("location")] + list(info.get("additionalLocations") or [])
        locs = [loc for l in locs if l for loc in split_locations(l)]
        if locs:
            job.locations = locs
        country = (info.get("country") or {}).get("descriptor") or ""
        if country:
            job.country_hint = country_hint_from_code(country)
        job.employment = info.get("timeType") or job.employment
        job.posted = parse_date(info.get("startDate")) or job.posted
        job.url = info.get("externalUrl") or job.url
        job.req_id = str(info.get("jobReqId") or job.req_id or "")
    job.detail_state = "loaded"


FETCHERS: dict[str, Callable[[Company, Ctx], FetchResult]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "workday": fetch_workday,
    "oracle": fetch_oracle,
}
