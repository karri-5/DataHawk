"""Loads companies.yml and rules.yml, and works out each company's job platform from its URL."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import yaml

SUPPORTED_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday")
_LOCALE = re.compile(r"^[a-z]{2}([-_][A-Za-z]{2})?$")


class ConfigError(ValueError):
    pass


@dataclass
class Company:
    name: str
    ats: str = ""
    slug: str = ""
    host: str = ""        # workday
    tenant: str = ""      # workday
    site: str = ""        # workday
    region: str = ""      # lever: "eu" for api.eu.lever.co
    enabled: bool = True
    error: str = ""       # set when the entry can't be understood (shown in the Run Summary)


def detect_ats(url: str) -> dict:
    """Map an official careers URL to {ats, slug, ...}. Raises ConfigError if unrecognised."""
    u = urlparse(url if "//" in url else "https://" + url)
    host = (u.netloc or "").lower()
    parts = [p for p in u.path.split("/") if p]

    if host.endswith("greenhouse.io"):
        slug = (parse_qs(u.query).get("for") or [""])[0] or (parts[0] if parts else "")
        if slug and slug not in ("embed",):
            return {"ats": "greenhouse", "slug": slug}
    elif host.endswith("lever.co"):
        if parts:
            return {"ats": "lever", "slug": parts[0], "region": "eu" if ".eu." in host else ""}
    elif host.endswith("ashbyhq.com"):
        if parts:
            return {"ats": "ashby", "slug": parts[0]}
    elif host.endswith("smartrecruiters.com"):
        if parts:
            return {"ats": "smartrecruiters", "slug": parts[0]}
    elif host.endswith("myworkdayjobs.com"):
        site = next((p for p in parts if not _LOCALE.match(p) and p.lower() not in ("job", "jobs")), "")
        if site:
            return {"ats": "workday", "host": host, "tenant": host.split(".")[0], "site": site}
    raise ConfigError(
        f"can't tell which job platform '{host}' uses. Supported: Greenhouse, Lever, Ashby, "
        f"SmartRecruiters, Workday. Use one of those URLs, or set ats/slug (or host/tenant/site) explicitly."
    )


def load_companies(path: str | Path) -> list[Company]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    entries = data.get("companies") if isinstance(data, dict) else data
    out: list[Company] = []
    for i, e in enumerate(entries or [], start=1):
        if not isinstance(e, dict) or not e.get("name"):
            out.append(Company(name=f"(entry {i})", error="each entry needs at least a 'name'"))
            continue
        c = Company(name=str(e["name"]).strip(), enabled=bool(e.get("enabled", True)))
        try:
            info: dict = {}
            if e.get("url"):
                info = detect_ats(str(e["url"]))
            for key in ("ats", "slug", "host", "tenant", "site", "region"):
                if e.get(key):
                    info[key] = str(e[key]).strip()
            c.ats = info.get("ats", "").lower()
            c.slug = info.get("slug", "")
            c.host = info.get("host", "")
            c.tenant = info.get("tenant", "") or (c.host.split(".")[0] if c.host else "")
            c.site = info.get("site", "")
            c.region = info.get("region", "")
            if c.ats not in SUPPORTED_ATS:
                raise ConfigError(f"set 'url' or 'ats' (one of {', '.join(SUPPORTED_ATS)})")
            if c.ats == "workday" and not (c.host and c.tenant and c.site):
                raise ConfigError("Workday needs host, tenant and site (or just the careers url)")
            if c.ats != "workday" and not c.slug:
                raise ConfigError("missing slug")
        except ConfigError as ex:
            c.error = str(ex)
        out.append(c)
    return out


# ------------------------------------------------------------------ rules ---
def _rx(pattern: str) -> re.Pattern:
    try:
        return re.compile(pattern, re.I)
    except re.error as ex:
        raise ConfigError(f"bad regex in rules.yml: {pattern!r} ({ex})") from ex


@dataclass
class Keyword:
    label: str
    weight: int
    rx: re.Pattern


@dataclass
class Rules:
    # settings
    workers: int = 6
    http_timeout: int = 25
    max_detail_fetches: int = 150
    detail_delay: float = 0.4
    workday_delay: float = 1.0
    workday_max_jobs: int = 100
    workday_terms: list[str] = field(default_factory=list)
    posted_within_days: Optional[int] = 2
    # location / employment
    include_unknown_location: bool = True
    blocked_employment: list[re.Pattern] = field(default_factory=list)
    exclude_title: list[re.Pattern] = field(default_factory=list)
    # relevance
    min_score: int = 6
    candidate_title: list[re.Pattern] = field(default_factory=list)
    title_match: list[re.Pattern] = field(default_factory=list)
    keywords: list[Keyword] = field(default_factory=list)
    title_boost: list[tuple[re.Pattern, int]] = field(default_factory=list)
    # experience
    min_years: int = 1
    max_years: int = 6
    include_unspecified: bool = True
    # sponsorship
    sponsor_exclude: set[str] = field(default_factory=set)
    no_sponsor: list[re.Pattern] = field(default_factory=list)
    citizen_only: list[re.Pattern] = field(default_factory=list)
    sponsor_available: list[re.Pattern] = field(default_factory=list)


def load_rules(path: str | Path) -> Rules:
    d = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    s = d.get("settings") or {}
    rel = d.get("relevance") or {}
    exp = d.get("experience") or {}
    sp = d.get("sponsorship") or {}
    emp = d.get("employment") or {}
    loc = d.get("location") or {}

    posted_within_days = s.get("posted_within_days", 2)
    if posted_within_days is not None:
        posted_within_days = int(posted_within_days)
        if posted_within_days < 0:
            raise ConfigError("settings.posted_within_days must be >= 0 or null")

    r = Rules(
        workers=int(s.get("workers", 6)),
        http_timeout=int(s.get("http_timeout", 25)),
        max_detail_fetches=int(s.get("max_detail_fetches_per_company", 150)),
        detail_delay=float(s.get("detail_delay_seconds", 0.4)),
        workday_delay=float(s.get("workday_delay_seconds", 1.0)),
        workday_max_jobs=int(s.get("workday_max_jobs_per_search", 100)),
        workday_terms=[str(t) for t in (s.get("workday_search_terms") or ["data"])],
        posted_within_days=posted_within_days,
        include_unknown_location=bool(loc.get("include_unknown_location", True)),
        blocked_employment=[_rx(p) for p in emp.get("blocked_employment_types") or []],
        exclude_title=[_rx(p) for p in d.get("exclude_title_patterns") or []],
        min_score=int(rel.get("min_score", 6)),
        candidate_title=[_rx(p) for p in rel.get("candidate_title_patterns") or []],
        title_match=[_rx(p) for p in rel.get("title_match_patterns") or []],
        keywords=[Keyword(str(k["label"]), int(k["weight"]), _rx(k["pattern"]))
                  for k in rel.get("keywords") or []],
        title_boost=[(_rx(k["pattern"]), int(k["weight"])) for k in rel.get("title_boost") or []],
        min_years=int(exp.get("min_years", 1)),
        max_years=int(exp.get("max_years", 6)),
        include_unspecified=bool(exp.get("include_unspecified", True)),
        sponsor_exclude={str(x) for x in sp.get("exclude_labels") or []},
        no_sponsor=[_rx(p) for p in sp.get("no_sponsorship_patterns") or []],
        citizen_only=[_rx(p) for p in sp.get("citizen_only_patterns") or []],
        sponsor_available=[_rx(p) for p in sp.get("available_patterns") or []],
    )
    return r
