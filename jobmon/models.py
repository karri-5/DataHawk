from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional


@dataclass
class Job:
    """One posting as read from a careers site (before filtering)."""
    company: str
    ats: str
    title: str
    url: str
    locations: list[str] = field(default_factory=list)
    posted: Optional[date] = None
    description: Optional[str] = None      # plain text, one line per bullet/paragraph
    employment: str = ""                   # structured value from the platform, if any
    country_hint: str = ""                 # "US", "non-US" or "" (platform-reported country)
    detail_ref: Optional[dict] = None      # set when the description needs an extra request


@dataclass
class Row:
    """One line of the Excel output (after filtering and merging)."""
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
