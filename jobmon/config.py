"""Loads companies.yml and rules.yml, and works out each company's job platform from its URL."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

from .netutil import PlatformLimit, RetryPolicy

SUPPORTED_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday", "oracle")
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
    key: str = ""         # stable id used in job ids (defaults to the name, lower-cased)
    h1b_history: str = ""  # employer-level, set by you in companies.yml (kept apart from each job's own policy)
    h1b_note: str = ""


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
        # the site is the first path part after an optional locale (en-US); a site may itself be called "jobs"
        site = next((p for p in parts if not _LOCALE.match(p)), "")
        if site and site.lower() != "job":
            return {"ats": "workday", "host": host, "tenant": host.split(".")[0], "site": site}
    # Oracle Recruiting Cloud ("Candidate Experience"): .../hcmUI/CandidateExperience/en/sites/<SITE>[/jobs]
    low = [p.lower() for p in parts]
    if "sites" in low and low.index("sites") + 1 < len(parts) and ("hcmui" in low or host.endswith("oraclecloud.com")):
        return {"ats": "oracle", "host": host, "site": parts[low.index("sites") + 1]}
    raise ConfigError(
        f"can't tell which job platform '{host}' uses. Supported: Greenhouse, Lever, Ashby, "
        f"SmartRecruiters, Workday, Oracle HCM. Use one of those URLs, or set ats/slug (or host/tenant/site) explicitly."
    )


def make_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "company"


def load_companies(path: str | Path) -> list[Company]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    entries = data.get("companies") if isinstance(data, dict) else data
    out: list[Company] = []
    for i, e in enumerate(entries or [], start=1):
        if not isinstance(e, dict) or not e.get("name"):
            out.append(Company(name=f"(entry {i})", error="each entry needs at least a 'name'"))
            continue
        c = Company(name=str(e["name"]).strip(), enabled=bool(e.get("enabled", True)))
        c.key = make_key(str(e.get("id") or c.name))
        c.h1b_history = str(e.get("h1b_history") or "").strip()
        c.h1b_note = str(e.get("h1b_note") or "").strip()
        try:
            info: dict = {}
            if e.get("url"):
                try:
                    info = detect_ats(str(e["url"]))
                except ConfigError:
                    if not (e.get("ats") or e.get("slug")):      # explicit fields below can still describe the board
                        raise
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
            if c.ats == "oracle" and not (c.host and c.site):
                raise ConfigError("Oracle HCM needs host and site (or just the careers url)")
            if c.ats not in ("workday", "oracle") and not c.slug:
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
    core: bool = False       # counts toward min_core_hits (real data-engineering work, not just a tool name)
    strong: bool = False     # builds / runs data systems (pipelines, ETL, warehouse ...); min_strong_hits of these needed


@dataclass
class Stack:
    """A boolean stack search over the DESCRIPTION: every group needs at least one of its phrases (AND of ORs)."""
    name: str
    groups: list[list[re.Pattern]]


def _phrase(text: str) -> re.Pattern:
    words = [re.escape(w) for w in str(text).split()]
    return re.compile(r"(?<![\w])" + r"\s+".join(words) + r"(?![\w])", re.I)


@dataclass
class Rules:
    # settings
    http_timeout: int = 25
    max_detail_fetches: int = 150
    cache_ttl_days: int = 14                 # re-download a cached description after this long
    prune_days: int = 60                     # forget closed jobs after this long
    platform_limits: dict[str, PlatformLimit] = field(default_factory=dict)
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    throttle_cooldown: float = 240.0         # wait this long, then give throttled companies a second try in the same run
    throttle_rounds: int = 1                 # how many second tries (0 = off)
    workday_max_list_jobs: int = 2000        # most postings read from one Workday list
    workday_stale_pages: int = 2             # stop after this many all-old pages (list is newest-first)
    workday_fallback_terms: list[str] = field(default_factory=list)
    # location / employment
    include_unknown_location: bool = True
    blocked_employment: list[re.Pattern] = field(default_factory=list)
    exclude_title: list[re.Pattern] = field(default_factory=list)
    # relevance
    min_score: int = 6
    min_core: int = 0
    min_strong: int = 0
    stacks: list[Stack] = field(default_factory=list)       # boolean stack searches (description path)
    vetoes: list[Keyword] = field(default_factory=list)   # phrases that stop the DESCRIPTION path (sales / pre-sales)
    penalties: list[Keyword] = field(default_factory=list)
    candidate_title: list[re.Pattern] = field(default_factory=list)
    title_match: list[re.Pattern] = field(default_factory=list)
    description_title: list[re.Pattern] = field(default_factory=list)   # titles allowed to qualify by description score
    keywords: list[Keyword] = field(default_factory=list)
    title_boost: list[tuple[re.Pattern, int]] = field(default_factory=list)
    # freshness (0 = off)
    max_age_days: int = 0
    include_unknown_date: bool = True
    # experience
    min_years: int = 1
    max_years: int = 5
    include_unspecified: bool = True
    # sponsorship
    sponsor_exclude: set[str] = field(default_factory=set)
    no_sponsor: list[re.Pattern] = field(default_factory=list)
    citizen_only: list[re.Pattern] = field(default_factory=list)
    sponsor_available: list[re.Pattern] = field(default_factory=list)
    h1b_transfer: list[re.Pattern] = field(default_factory=list)
    sponsor_conditional: list[re.Pattern] = field(default_factory=list)


def _load_limits(raw) -> dict[str, PlatformLimit]:
    out: dict[str, PlatformLimit] = {"default": PlatformLimit()}
    for name, v in (raw or {}).items():
        v = v or {}
        base = out.get("default", PlatformLimit())
        out[str(name)] = PlatformLimit(
            parallel_companies=int(v.get("parallel_companies", base.parallel_companies)),
            max_concurrent_requests=int(v.get("max_concurrent_requests", base.max_concurrent_requests)),
            min_interval_seconds=float(v.get("min_interval_seconds", base.min_interval_seconds)),
            time_budget_seconds=float(v.get("time_budget_seconds", base.time_budget_seconds)),
            per_host=bool(v.get("per_host", base.per_host)),
        )
    return out


def _load_retry(raw) -> RetryPolicy:
    r = raw or {}
    d = RetryPolicy()
    return RetryPolicy(
        max_attempts=int(r.get("max_attempts", d.max_attempts)),
        base_delay=float(r.get("base_delay_seconds", d.base_delay)),
        max_delay=float(r.get("max_delay_seconds", d.max_delay)),
        max_retry_after=float(r.get("max_retry_after_seconds", d.max_retry_after)),
        max_total_wait=float(r.get("max_total_wait_seconds", d.max_total_wait)),
    )


def load_rules(path: str | Path) -> Rules:
    d = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    s = d.get("settings") or {}
    rel = d.get("relevance") or {}
    exp = d.get("experience") or {}
    sp = d.get("sponsorship") or {}
    emp = d.get("employment") or {}
    loc = d.get("location") or {}
    fresh = d.get("freshness") or {}

    r = Rules(
        http_timeout=int(s.get("http_timeout", 25)),
        max_detail_fetches=int(s.get("max_detail_fetches_per_company", 150)),
        cache_ttl_days=int(s.get("cache_ttl_days", 14)),
        prune_days=int(s.get("prune_closed_after_days", 60)),
        platform_limits=_load_limits(d.get("platform_limits")),
        retry=_load_retry(d.get("retry")),
        throttle_cooldown=float((d.get("retry") or {}).get("second_try_after_seconds", 240)),
        throttle_rounds=int((d.get("retry") or {}).get("second_try_rounds", 1)),
        workday_max_list_jobs=int(s.get("workday_max_list_jobs", 2000)),
        workday_stale_pages=int(s.get("workday_stale_pages", 2)),
        workday_fallback_terms=[str(t) for t in (s.get("workday_fallback_terms") or [])],
        include_unknown_location=bool(loc.get("include_unknown_location", True)),
        blocked_employment=[_rx(p) for p in emp.get("blocked_employment_types") or []],
        exclude_title=[_rx(p) for p in d.get("exclude_title_patterns") or []],
        min_score=int(rel.get("min_score", 6)),
        min_core=int(rel.get("min_core_hits", 0)),
        min_strong=int(rel.get("min_strong_hits", 0)),
        stacks=[Stack(str(st["name"]), [[_phrase(p) for p in grp] for grp in st["all_of"]])
                for st in rel.get("stack_searches") or []],
        vetoes=[Keyword(str(k["label"]), 0, _rx(k["pattern"])) for k in rel.get("vetoes") or []],
        penalties=[Keyword(str(k["label"]), -abs(int(k["weight"])), _rx(k["pattern"])) for k in rel.get("penalties") or []],
        candidate_title=[_rx(p) for p in rel.get("candidate_title_patterns") or []],
        title_match=[_rx(p) for p in rel.get("title_match_patterns") or []],
        description_title=[_rx(p) for p in rel.get("description_title_patterns") or []],
        keywords=[Keyword(str(k["label"]), int(k["weight"]), _rx(k["pattern"]), bool(k.get("core")), bool(k.get("strong")))
                  for k in rel.get("keywords") or []],
        title_boost=[(_rx(k["pattern"]), int(k["weight"])) for k in rel.get("title_boost") or []],
        max_age_days=int(fresh.get("max_age_days", 0)),
        include_unknown_date=bool(fresh.get("include_unknown_date", True)),
        min_years=int(exp.get("min_years", 1)),
        max_years=int(exp.get("max_years", 5)),
        include_unspecified=bool(exp.get("include_unspecified", True)),
        sponsor_exclude={str(x) for x in sp.get("exclude_labels") or []},
        no_sponsor=[_rx(p) for p in sp.get("no_sponsorship_patterns") or []],
        citizen_only=[_rx(p) for p in sp.get("citizen_only_patterns") or []],
        sponsor_available=[_rx(p) for p in sp.get("available_patterns") or []],
        h1b_transfer=[_rx(p) for p in sp.get("h1b_transfer_patterns") or []],
        sponsor_conditional=[_rx(p) for p in sp.get("conditional_patterns") or []],
    )
    return r
