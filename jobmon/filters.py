from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from .config import Rules


# ============================================================ title / type ===
def title_excluded(title: str, rules: Rules) -> bool:
    return any(rx.search(title) for rx in rules.exclude_title)


def employment_blocked(employment: str, rules: Rules) -> bool:
    return bool(employment) and any(rx.search(employment) for rx in rules.blocked_employment)


def title_is_candidate(title: str, rules: Rules) -> bool:
    return any(rx.search(title) for rx in rules.candidate_title + rules.title_match)


def posted_within_days(posted: Optional[date], rules: Rules, today: Optional[date] = None) -> bool:
    """Legacy calendar date helper used for approximate-date checks only.

    Production reporting uses dates.recent_status with timestamp provenance.

    A missing date cannot be verified as recent, so it is rejected when this filter is enabled.
    Set ``settings.posted_within_days`` to ``null`` to disable the filter.
    """
    if rules.posted_within_days is None:
        return True
    if posted is None:
        return False
    today = today or date.today()
    return today - timedelta(days=rules.posted_within_days) <= posted <= today


# ================================================================ relevance ===
@dataclass
class Relevance:
    relevant: bool
    score: int
    matched: list[str]
    by_title: bool


def assess_relevance(title: str, description: Optional[str], rules: Rules) -> Relevance:
    matched: list[str] = []
    score = 0
    by_title = any(rx.search(title) for rx in rules.title_match)
    if by_title:
        matched.append("title")
    for rx, weight in rules.title_boost:
        if rx.search(title):
            score += weight
    text = description or ""
    for kw in rules.keywords:
        if kw.rx.search(text):
            score += kw.weight
            matched.append(kw.label)
    relevant = by_title or score >= rules.min_score
    return Relevance(relevant, score, matched, by_title)


# =============================================================== experience ===
_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
              "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
_WORD_NUM = re.compile(r"\b(" + "|".join(_NUM_WORDS) + r")\b(?:\s*\(\s*\d+\s*\))?", re.I)

# "3+ years", "3 or more years", "at least 3 years", "3-5 years", "3 to 5 years", "5 yrs"
_YEARS = re.compile(
    r"(?<![\d.])(\d{1,2}(?:\.\d+)?)\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*(\d{1,2}(?:\.\d+)?))?\s*(?:\+|plus)?\s*"
    r"(?:or\s+more\s+)?(?:years?|yrs?)\b",
    re.I,
)
_OPTIONAL_WORDS = re.compile(
    r"prefer|nice[\s-]to[\s-]have|bonus|a\s+plus|\bplus\b|desirable|good\s+to\s+have|added\s+advantage|"
    r"ideal(ly)?|extra\s+credit|not\s+required|optional",
    re.I,
)
_PREF_HDR = re.compile(
    r"\b(preferred|desired|nice[\s-]to[\s-]have|bonus|good\s+to\s+have|extra\s+credit|ideal(ly)?|a\s+plus|plus)\b", re.I)
_REQ_HDR = re.compile(
    r"\b(required|requirements?|minimum|basic\s+qualifications?|must[\s-]have|what\s+you['’]?ll\s+need|"
    r"what\s+you\s+bring|you\s+have|you['’]?ll\s+have|who\s+you\s+are|about\s+you|qualifications?|"
    r"skills?\s*(and|&)\s*experience)\b", re.I)
_OTHER_HDR = re.compile(
    r"\b(about\s+(us|the\s+company|our)|who\s+we\s+are|benefits|perks|compensation|salary|pay\s+range|"
    r"equal\s+opportunity|eeo|our\s+(mission|values|culture)|why\s+(join|work))\b", re.I)
_VERBISH = re.compile(r"\b(is|are|will|with|have|has|must|can)\b", re.I)


def _header_kind(line: str) -> Optional[str]:
    """'req' | 'pref' | 'other' when the line is a section header, else None."""
    if line.startswith("•") or len(line) > 90 or re.search(r"\d\s*\+?\s*(years?|yrs?)", line, re.I):
        return None
    low = line.lower().strip(" :-–*•")
    words = low.split()
    if len(words) > 9:
        return None
    # "You have:" / "What you'll need:" are headers; "Experience with X is a plus" is not.
    if _VERBISH.search(low) and not line.rstrip().endswith(":") and not _REQ_HDR.search(low):
        return None
    if _PREF_HDR.search(low):
        return "pref"
    if _REQ_HDR.search(low):
        return "req"
    if _OTHER_HDR.search(low):
        return "other"
    return None


def _looks_like_heading(line: str) -> bool:
    return (not line.startswith("•") and len(line.split()) <= 6 and not line.rstrip().endswith((".", ","))
            and not re.search(r"\d\s*\+?\s*(years?|yrs?)", line, re.I))


@dataclass
class Experience:
    status: str                 # "ok" | "skip"
    label: str                  # text for the Excel column
    required: Optional[tuple[float, float]] = None
    fit: str = "Unknown"


def _optional_in_line(line: str, m: re.Match) -> bool:
    before = re.split(r"[.;•|]", line[max(0, m.start() - 70): m.start()])[-1]
    after = re.split(r"[.;,•|]", line[m.end(): m.end() + 45])[0]
    return bool(_OPTIONAL_WORDS.search(before) or _OPTIONAL_WORDS.search(after))


def parse_experience(text: Optional[str]):
    """Returns (required, preferred): each a list of (low, high) year mentions.
    Mentions under 'Preferred / Nice to have / Bonus' headers, or marked 'a plus', are preferred."""
    required: list[tuple[float, float]] = []
    preferred: list[tuple[float, float]] = []
    if not text:
        return required, preferred
    state, explicit_req = "req", False
    for raw in text.split("\n"):
        line = _WORD_NUM.sub(lambda m: str(_NUM_WORDS[m.group(1).lower()]), raw)
        kind = _header_kind(line)
        if kind:
            state, explicit_req = kind, kind == "req"
            continue
        if state == "other":
            if _looks_like_heading(line):          # e.g. "The role", "What you'll do" ends the blurb section
                state, explicit_req = "req", False
            continue
        for m in _YEARS.finditer(line):
            window = line[max(0, m.start() - 110): m.end() + 110].lower()
            if "experience" not in window and "exp." not in window and not explicit_req:
                continue
            lo = float(m.group(1))
            hi = float(m.group(2)) if m.group(2) else lo
            if hi < lo or lo > 15:               # "25 years in business" style blurbs
                continue
            if re.search(r"\b(within|after|every|last|past|next|over\s+the)\s*$", line[max(0, m.start() - 12): m.start()], re.I):
                continue                          # "within 2 years" isn't a requirement
            is_pref = state == "pref" or _optional_in_line(line, m)
            (preferred if is_pref else required).append((lo, hi))
    return required, preferred


def _fmt(lo: int, hi: int) -> str:
    return f"{lo:g}-{hi:g} years" if hi > lo else f"{lo:g}+ years"


def check_experience(text: Optional[str], rules: Rules) -> Experience:
    required, preferred = parse_experience(text)
    # Alternatives must be grounded in an explicit education/experience clause.
    # Keep conditional roles for manual review rather than equating degrees.
    conditional = []
    if text:
        for line in text.splitlines():
            if re.search(r"\bor\b", line, re.I) and re.search(r"bachelor|master|ph\.?d|degree|equivalent", line, re.I):
                vals, _ = parse_experience("Requirements:\n" + line)
                if len(vals) >= 2 and all(v in required for v in vals):
                    for v in vals:
                        required.remove(v)
                    best = min(vals, key=lambda v: v[0])
                    conditional.append((best, " or ".join(_fmt(*v) for v in vals)))
    if required or conditional:
        pairs = required + [v for v, _ in conditional]
        lo, hi = max(pairs, key=lambda r: (r[0], r[1]))
        label = _fmt(lo, hi)
        if conditional:
            label = "; ".join([_fmt(*v) for v in required] + [label for _, label in conditional])
        if lo > rules.max_years + rules.stretch_years or hi < rules.min_years:
            return Experience("skip", label, (lo, hi), "Not a fit")
        if conditional:
            return Experience("ok", label, (lo, hi), "Conditional fit")
        fit = "Stretch opportunity" if lo > rules.max_years else "Strong fit"
        return Experience("ok", label, (lo, hi), fit)
    label = "Not specified"
    if preferred:
        lo, hi = max(preferred, key=lambda r: (r[0], r[1]))
        label += f" (preferred: {_fmt(lo, hi)})"
    return Experience("ok" if rules.include_unspecified else "skip", label, None, "Unknown")


# ============================================================== sponsorship ===
NO_SPONSOR = "No sponsorship"
CITIZEN_ONLY = "US citizen / PR only"
AVAILABLE = "Sponsorship available"
NOT_MENTIONED = "Not mentioned"
TRANSFER = "H-1B transfer mentioned"
CONDITIONAL = "Eligibility review"
UNAVAILABLE = "Description unavailable"

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_SPONSOR_WORD = re.compile(r"sponsor|citizen|permanent\s+resident|green\s+card|clearance|export\s+control|h-?1b|visa", re.I)
_VISA_CONTEXT = re.compile(r"visa|sponsorship|immigration|h-?1b|work\s+(authori|permit)|employment", re.I)


@dataclass
class Sponsorship:
    label: str
    note: str
    rank: int      # 0 not mentioned, 1 available, 2 one restriction, 3 both; the highest wins when merging


def detect_sponsorship(text: Optional[str], rules: Rules) -> Sponsorship:
    if not text:
        return Sponsorship(NOT_MENTIONED, "", 0)
    found: dict[str, str] = {}
    text = re.sub(r"\bU\.S\.(A\.)?", "US", text)          # "U.S." must not end a sentence
    for sent in _SENTENCE_SPLIT.split(text):
        sent = sent.strip()
        if not sent or not _SPONSOR_WORD.search(sent):
            continue
        low = sent.lower()
        if re.search(r"\b(?:event|conference|charity|sports|marketing)\b", low) and not re.search(r"visa|h-?1b|immigration|work authori|work permit", low):
            continue
        negated_requirement = re.search(r"\b(?:no (?:visa )?sponsorship (?:is )?(?:needed|required)|sponsorship (?:is )?not (?:needed|required)|(?:do not|does not|will not) require (?:visa )?sponsorship)\b", low)
        if not negated_requirement and any(rx.search(low) for rx in rules.no_sponsor):
            found.setdefault(NO_SPONSOR, sent)
        if not re.search(r"citizen(?:ship)? (?:is )?not (?:required|necessary)", low) and any(rx.search(low) for rx in rules.citizen_only):
            found.setdefault(CITIZEN_ONLY, sent)
        if re.search(r"\bh-?1b\b.{0,35}\btransfer|\btransfer\w*\b.{0,35}\bh-?1b\b", low) and re.search(r"\b(sponsor|support|accept|consider|offer|available)\w*\b", low):
            found.setdefault(TRANSFER, sent)
        if re.search(r"\b(clearance|export control|unrestricted work authori[sz]ation)\b", low):
            found.setdefault(CONDITIONAL, sent)
        if _VISA_CONTEXT.search(low) and any(rx.search(low) for rx in rules.sponsor_available):
            if not any(rx.search(low) for rx in rules.no_sponsor):
                found.setdefault(AVAILABLE, sent)

    restrictive = [k for k in (NO_SPONSOR, CITIZEN_ONLY) if k in found]
    if restrictive:
        note = found[restrictive[0]]
        return Sponsorship(" + ".join(restrictive), note[:500], 2 + len(restrictive) - 1)
    if TRANSFER in found:
        return Sponsorship(TRANSFER, found[TRANSFER][:500], 1)
    if AVAILABLE in found:
        return Sponsorship(AVAILABLE, found[AVAILABLE][:500], 1)
    if CONDITIONAL in found:
        return Sponsorship(CONDITIONAL, found[CONDITIONAL][:500], 0)
    return Sponsorship(NOT_MENTIONED, "", 0)


def sponsorship_excluded(sp: Sponsorship, rules: Rules) -> bool:
    return bool(rules.sponsor_exclude) and any(part in rules.sponsor_exclude for part in sp.label.split(" + "))
