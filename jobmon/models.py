from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import urlsplit, urlunsplit
from typing import Optional


def canonical_url(url: str) -> str:
    """Keep query parameters (some career sites use them as job identifiers)."""
    u = urlsplit(url)
    return urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path.rstrip("/"), u.query, ""))


@dataclass
class Job:
    company: str
    ats: str
    title: str
    url: str
    locations: list[str] = field(default_factory=list)
    posted: Optional[date] = None
    description: Optional[str] = None
    employment: str = ""
    country_hint: str = ""
    detail_ref: Optional[dict] = None
    company_id: str = ""
    source_id: str = ""
    published_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    date_source: str = ""
    date_precision: str = "unknown"
    first_seen_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    detail_fetched_at: Optional[datetime] = None
    detail_status: str = "pending"
    listing_fingerprint: str = ""
    availability: str = "observed"
    previous_restriction: str = ""
    all_urls: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.company_id or self.company.casefold()}:{self.ats}:{self.source_id or canonical_url(self.url)}"


@dataclass
class Row:
    company: str
    title: str
    posted: Optional[date]
    locations: list[str]
    experience: str
    sponsorship: str
    sponsorship_note: str
    employment: str
    score: int
    matched: str
    url: str
    all_urls: list[str]
    ats: str
    sponsorship_rank: int = 0
    job_key: str = ""
    source_id: str = ""
    published_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    date_source: str = ""
    date_confidence: str = "unknown"
    first_seen_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    availability: str = "observed"
    detail_status: str = ""
    role_family: str = ""
    experience_fit: str = ""
    location_fit: str = ""
    candidate_score: int = 0
    matched_skills: str = ""
    review_reason: str = ""
