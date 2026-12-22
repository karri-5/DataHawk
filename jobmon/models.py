from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from typing import Optional


def fingerprint(*parts: str) -> str:
    """Short stable hash of the fields that tell us a posting changed (used to decide whether a
    cached description can be trusted)."""
    return hashlib.sha1("\x1f".join(p or "" for p in parts).encode("utf-8")).hexdigest()[:16]


@dataclass
class Job:
    """One posting as read from a careers site (before filtering)."""
    company: str
    company_key: str
    ats: str
    native_id: str                         # the platform's own id for this posting
    title: str
    url: str
    locations: list[str] = field(default_factory=list)
    posted: Optional[date] = None
    description: Optional[str] = None      # plain text, one line per bullet/paragraph; None = not loaded
    employment: str = ""                   # structured value from the platform, if any
    country_hint: str = ""                 # "US", "non-US" or "" (platform-reported country)
    req_id: str = ""                       # requisition / reference number when the platform exposes one
    fingerprint: str = ""
    detail_ref: Optional[dict] = None      # set when the description needs an extra request
    detail_state: str = ""                 # inline | cached | loaded | pending | failed | gone

    @property
    def job_id(self) -> str:
        """Stable id across runs: company:platform:platform-id."""
        return f"{self.company_key}:{self.ats}:{self.native_id}"

    @property
    def needs_detail(self) -> bool:
        return self.detail_ref is not None


@dataclass
class FetchResult:
    """What a fetcher got. `complete` is False whenever the list may be missing postings
    (rate limited half-way, hit a cap, ...) - the company is then reported as 'partial', and
    nothing is marked closed on the strength of an incomplete list."""
    jobs: list[Job]
    complete: bool = True
    notes: list[str] = field(default_factory=list)
    close_since: Optional[date] = None     # set when the list was read only back to this date (newest-first early stop)


@dataclass
class Evaluation:
    """The verdict on one job after every rule has run."""
    status: str                            # match | excluded | dropped | pending
    reason: str = ""                       # why dropped / excluded
    locations: list[str] = field(default_factory=list)   # US locations to display
    exp_label: str = ""
    sponsor_label: str = ""
    sponsor_action: str = ""
    sponsor_note: str = ""
    sponsor_rank: int = 0
    score: int = 0
    matched: str = ""
    sig: str = ""                          # description sketch used to match the same role across cities
    desc_state: str = ""                   # inline | cached | loaded | pending | failed


@dataclass
class Row:
    """One line of the Excel output (after merging look-alike postings)."""
    company: str
    title: str
    posted: Optional[date]
    locations: list[str]
    experience: str
    sponsorship: str
    sponsor_action: str
    sponsorship_note: str
    employment: str
    score: int
    matched: str
    url: str
    all_urls: list[str]
    ats: str
    job_ids: list[str] = field(default_factory=list)
    req_ids: list[str] = field(default_factory=list)
    sponsorship_rank: int = 0
    status: str = ""                       # New | Updated | Reposted | Seen before | Carried over
    first_seen: str = ""
    last_checked: str = ""
    similar_openings: int = 0              # other rows with the same company + title (kept separate on purpose)
    employer_h1b: str = ""                 # employer-level history, deliberately separate from the job's own policy
    my_status: str = ""
    sig: str = ""
    title_norm: str = ""
    company_key: str = ""
