"""One fetcher per hiring platform. Each reads the company's OFFICIAL public job-board feed
(the same data the company's careers page displays) and returns normalised Job objects.

Greenhouse, Lever and Ashby return full descriptions in one call. SmartRecruiters and Workday
only list titles/locations, so their descriptions are loaded later (load_detail) and only for
jobs that survive the cheap title/location filters.
"""
from __future__ import annotations

import re
import time
from datetime import date, timedelta
from typing import Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import Company, Rules
from .locations import country_hint_from_code, split_locations
from .models import Job
from .textutil import html_to_text, parse_date

UA = {"User-Agent": "Mozilla/5.0 (compatible; PersonalJobMonitor/2.0; +official-career-feeds)"}


class RateLimited(Exception):
    """The site answered 429 repeatedly. Partial results are kept; the next run tries again."""


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(UA)
    retry = Retry(total=3, backoff_factor=2, status_forcelist=[500, 502, 503, 504],
                  allowed_methods=frozenset(["GET", "POST"]))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


# -------------------------------------------------------------- Greenhouse ---
def fetch_greenhouse(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    r = s.get(f"https://boards-api.greenhouse.io/v1/boards/{c.slug}/jobs",
              params={"content": "true"}, timeout=rules.http_timeout)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        employment = ""
        for m in j.get("metadata") or []:
            if re.search(r"employment|job\s*type|worker\s*type", str(m.get("name", "")), re.I):
                val = m.get("value")
                employment = ", ".join(val) if isinstance(val, list) else str(val or "")
        out.append(Job(
            company=c.name, ats="greenhouse",
            title=j.get("title") or "",
            url=j.get("absolute_url") or "",
            locations=split_locations((j.get("location") or {}).get("name") or ""),
            posted=parse_date(j.get("first_published") or j.get("updated_at")),
            description=html_to_text(j.get("content")),
            employment=employment,
        ))
    return out


# ------------------------------------------------------------------- Lever ---
def fetch_lever(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    host = "api.eu.lever.co" if c.region == "eu" else "api.lever.co"
    r = s.get(f"https://{host}/v0/postings/{c.slug}", params={"mode": "json"}, timeout=rules.http_timeout)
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
        out.append(Job(
            company=c.name, ats="lever",
            title=j.get("text") or "",
            url=j.get("hostedUrl") or "",
            locations=[loc for l in locs for loc in split_locations(l)],
            posted=parse_date(j.get("createdAt")),
            description="\n".join(p for p in parts if p),
            employment=cats.get("commitment") or "",
            country_hint=country_hint_from_code(j.get("country") or ""),
        ))
    return out


# ------------------------------------------------------------------- Ashby ---
def fetch_ashby(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    r = s.get(f"https://api.ashbyhq.com/posting-api/job-board/{c.slug}", timeout=rules.http_timeout)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location")] + [(x or {}).get("location") for x in (j.get("secondaryLocations") or [])]
        country = (((j.get("address") or {}).get("postalAddress")) or {}).get("addressCountry") or ""
        out.append(Job(
            company=c.name, ats="ashby",
            title=j.get("title") or "",
            url=j.get("jobUrl") or "",
            locations=[loc for l in locs if l for loc in split_locations(l)],
            posted=parse_date(j.get("publishedAt")),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            employment=j.get("employmentType") or "",
            country_hint=country_hint_from_code(country),
        ))
    return out


# --------------------------------------------------------- SmartRecruiters ---
def fetch_smartrecruiters(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    out, offset = [], 0
    while offset < 1000:
        r = s.get(f"https://api.smartrecruiters.com/v1/companies/{c.slug}/postings",
                  params={"limit": 100, "offset": offset, "country": "us"}, timeout=rules.http_timeout)
        r.raise_for_status()
        data = r.json()
        content = data.get("content", [])
        for j in content:
            loc = j.get("location") or {}
            loc_str = ", ".join(p for p in (loc.get("city"), (loc.get("region") or "").upper()
                                            if len(loc.get("region") or "") == 2 else loc.get("region"),
                                            (loc.get("country") or "").upper()) if p)
            out.append(Job(
                company=c.name, ats="smartrecruiters",
                title=j.get("name") or "",
                url=f"https://jobs.smartrecruiters.com/{c.slug}/{j['id']}",
                locations=[loc_str] if loc_str else [],
                posted=parse_date(j.get("releasedDate")),
                employment=(j.get("typeOfEmployment") or {}).get("label") or "",
                country_hint=country_hint_from_code((loc.get("country") or "")),
                detail_ref={"slug": c.slug, "id": j["id"]},
            ))
        offset += 100
        if not content or offset >= data.get("totalFound", 0):
            break
    return out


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


def _wd_posted_on(text: str):
    """'Posted Today' / 'Posted 3 Days Ago' / 'Posted 30+ Days Ago' -> date."""
    t = (text or "").lower()
    if "today" in t:
        return date.today()
    if "yesterday" in t:
        return date.today() - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*day", t)
    return date.today() - timedelta(days=int(m.group(1))) if m else None


def fetch_workday(c: Company, s: requests.Session, rules: Rules) -> list[Job]:
    base = f"https://{c.host}/wday/cxs/{c.tenant}/{c.site}"

    def post(body: dict) -> dict:
        for attempt in range(2):
            time.sleep(rules.workday_delay)
            r = s.post(f"{base}/jobs", json=body, timeout=rules.http_timeout)
            if r.status_code != 429:
                r.raise_for_status()
                return r.json()
            if attempt == 0:
                try:
                    wait = int(r.headers.get("Retry-After", ""))
                except ValueError:
                    wait = 20
                time.sleep(min(wait, 30))
        raise RateLimited(f"{c.name}: Workday answered 429")

    # Probe once to discover the "United States" country filter (not every tenant has one).
    facets: dict = {}
    try:
        probe = post({"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        ids = _wd_us_facet_ids(probe.get("facets"))
        if ids:
            facets = {"locationCountry": ids}
    except RateLimited:
        raise
    except requests.RequestException:
        pass

    seen: dict[str, Job] = {}
    for term in rules.workday_terms:
        offset, total = 0, None
        while offset < rules.workday_max_jobs:
            try:
                data = post({"appliedFacets": facets, "limit": 20, "offset": offset, "searchText": term})
            except RateLimited:
                if seen:
                    return list(seen.values())     # keep what we have; the next run continues
                raise
            postings = data.get("jobPostings") or []
            if total is None:
                total = data.get("total", 0)
            for j in postings:
                path = j.get("externalPath") or ""
                if not path or path in seen:
                    continue
                seen[path] = Job(
                    company=c.name, ats="workday",
                    title=j.get("title") or "",
                    url=f"https://{c.host}/{c.site}{path}",
                    locations=split_locations(j.get("locationsText") or ""),
                    posted=_wd_posted_on(j.get("postedOn") or ""),
                    country_hint="US" if facets else "",
                    detail_ref={"base": base, "path": path},
                )
            offset += 20
            if not postings or offset >= (total or 0):
                break
    return list(seen.values())


# -------------------------------------------------------------- detail load ---
def load_detail(job: Job, s: requests.Session, rules: Rules) -> None:
    """Fills description / location / employment for SmartRecruiters and Workday jobs."""
    ref = job.detail_ref or {}
    time.sleep(rules.detail_delay)
    if job.ats == "smartrecruiters":
        r = s.get(f"https://api.smartrecruiters.com/v1/companies/{ref['slug']}/postings/{ref['id']}",
                  timeout=rules.http_timeout)
        r.raise_for_status()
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
        r = s.get(f"{ref['base']}{ref['path']}", timeout=rules.http_timeout)
        if r.status_code == 429:
            raise RateLimited("Workday answered 429 while loading a job")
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
    job.detail_ref = None


FETCHERS: dict[str, Callable[[Company, requests.Session, Rules], list[Job]]] = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "workday": fetch_workday,
}
