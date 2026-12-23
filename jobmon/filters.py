from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional

from .config import Rules


# ============================================================ title / type ===
def title_excluded(title: str, rules: Rules) -> bool:
    return any(rx.search(title) for rx in rules.exclude_title)


def employment_blocked(employment: str, rules: Rules) -> bool:
    return bool(employment) and any(rx.search(employment) for rx in rules.blocked_employment)


def title_is_candidate(title: str, rules: Rules) -> bool:
    return any(rx.search(title) for rx in rules.candidate_title)


# ================================================================ freshness ===
def today() -> date:
    """Today's date in UTC (GitHub runners are UTC). Separate function so tests can pin it."""
    return datetime.now(timezone.utc).date()


def is_fresh(posted: Optional[date], rules: Rules, slack: int = 0) -> bool:
    """True when the posting is no older than rules.max_age_days (0 = filter off).
    `slack` widens the window for early checks that rest on approximate dates."""
    if rules.max_age_days <= 0:
        return True
    if posted is None:
        return rules.include_unknown_date
    return (today() - posted).days <= rules.max_age_days + slack


# ================================================================ relevance ===
@dataclass
class Relevance:
    relevant: bool
    score: int
    matched: list[str]
    by_title: bool


def assess_relevance(title: str, description: Optional[str], rules: Rules) -> Relevance:
    """A job is relevant when its title clearly says so, OR when its description describes data-engineering work:
    enough total score, enough *core* signals, at least one *strong* one (pipelines, ETL, warehouse, modeling ...),
    and no veto phrase (pre-sales / quota language). Merely naming tools (SQL, Snowflake, Spark) is not core."""
    matched: list[str] = []
    score = core = strong = 0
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
            core += 1 if kw.core else 0
            strong += 1 if kw.strong else 0
            matched.append(kw.label)
    for kw in rules.penalties:
        if kw.rx.search(text):
            score += kw.weight                      # weights are negative
            matched.append("-" + kw.label)
    title_ok = (not rules.description_title) or any(rx.search(title) for rx in rules.description_title)
    vetoed = next((v.label for v in rules.vetoes if v.rx.search(text)), None)
    if vetoed and not by_title:
        matched.append("VETO:" + vetoed)
    stack = None
    if not by_title and title_ok and not vetoed:
        stack = next((st.name for st in rules.stacks if all(any(rx.search(text) for rx in g) for g in st.groups)), None)
        if stack:
            matched.append("stack: " + stack)
    relevant = by_title or bool(stack) or (title_ok and not vetoed and score >= rules.min_score
                                           and core >= rules.min_core and strong >= rules.min_strong)
    return Relevance(relevant, score, matched, by_title)


# =============================================================== experience ===
_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
              "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}
_WORD_NUM = re.compile(r"\b(" + "|".join(_NUM_WORDS) + r")\b(?:\s*\(\s*\d+\s*\))?", re.I)

# "3+ years", "3 or more years", "at least 3 years", "3-5 years", "3 to 5 years", "5 yrs"
_YEARS = re.compile(
    r"(?<![\d.])(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*(\d{1,2}))?\s*(?:\+|plus)?\s*"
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
    required: Optional[tuple[int, int]] = None


def _optional_in_line(line: str, m: re.Match) -> bool:
    before = re.split(r"[.;•|]", line[max(0, m.start() - 70): m.start()])[-1]
    after = re.split(r"[.;,•|]", line[m.end(): m.end() + 45])[0]
    return bool(_OPTIONAL_WORDS.search(before) or _OPTIONAL_WORDS.search(after))


def parse_experience(text: Optional[str]):
    """Returns (required, preferred): each a list of (low, high) year mentions.
    Mentions under 'Preferred / Nice to have / Bonus' headers, or marked 'a plus', are preferred."""
    required: list[tuple[int, int]] = []
    preferred: list[tuple[int, int]] = []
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
            lo = int(m.group(1))
            hi = int(m.group(2)) if m.group(2) else lo
            if hi < lo or lo > 15:               # "25 years in business" style blurbs
                continue
            if re.search(r"\b(within|after|every|last|past|next|over\s+the)\s*$", line[max(0, m.start() - 12): m.start()], re.I):
                continue                          # "within 2 years" isn't a requirement
            is_pref = state == "pref" or _optional_in_line(line, m)
            (preferred if is_pref else required).append((lo, hi))
    return required, preferred


def _fmt(lo: int, hi: int) -> str:
    return f"{lo}-{hi} years" if hi > lo else f"{lo}+ years"


def check_experience(text: Optional[str], rules: Rules) -> Experience:
    required, preferred = parse_experience(text)
    if required:
        lo, hi = max(required, key=lambda r: (r[0], r[1]))   # the most demanding required mention
        label = _fmt(lo, hi)
        if lo > rules.max_years or hi < rules.min_years:
            return Experience("skip", label, (lo, hi))
        return Experience("ok", label, (lo, hi))
    if preferred:
        lo, hi = max(preferred, key=lambda r: (r[0], r[1]))
        label = f"Not specified (preferred: {_fmt(lo, hi)})"
    else:
        label = "Not specified"
    return Experience("ok" if rules.include_unspecified else "skip", label, None)


# ============================================================== sponsorship ===
H1B_TRANSFER = "H-1B transfer supported"
AVAILABLE = "Sponsorship available"
NOT_MENTIONED = "Not mentioned"
AMBIGUOUS = "Ambiguous / conditional"
NO_SPONSOR = "No sponsorship"
CITIZEN_ONLY = "US citizen / PR only"
UNAVAILABLE = "Description unavailable"

ACTIONS = {
    H1B_TRANSFER: "High priority",
    AVAILABLE: "Verify (confirm H-1B transfer)",
    NOT_MENTIONED: "Consider applying",
    AMBIGUOUS: "Manual review",
    NO_SPONSOR: "Low priority",
    CITIZEN_ONLY: "Review eligibility",
    UNAVAILABLE: "Verify manually",
}

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|;\s*|,\s+(?:but|however|although|though|yet)\s+", re.I)   # one clause at a time
_SPONSOR_WORD = re.compile(r"sponsor|citizen|permanent\s+resident|green\s+card|clearance|export\s+control|transfer", re.I)
_NEGATION = re.compile(r"\b(not|never|unable|cannot|no|without|neither|nor)\b|n't\b", re.I)
_VISA_CONTEXT = re.compile(r"visa|sponsorship|immigration|h-?1b|work\s+(authori|permit)|employment", re.I)


@dataclass
class Sponsorship:
    label: str
    note: str
    rank: int      # 0 neutral/positive, 1 ambiguous, 2 one restriction, 3 both; the most restrictive wins when merging

    @property
    def action(self) -> str:
        return ACTIONS.get(self.label, ACTIONS.get(self.label.split(" + ")[0], ""))


def detect_sponsorship(text: Optional[str], rules: Rules) -> Sponsorship:
    """Classifies what the posting itself says about visa sponsorship (job-level policy only;
    employer-level history lives in a separate column).
    A description that could not be loaded is 'Description unavailable', never 'Not mentioned'."""
    if text is None or not text.strip():
        return Sponsorship(UNAVAILABLE, "Description could not be loaded - verify on the job page.", 0)
    found: dict[str, str] = {}
    text = re.sub(r"\bU\.S\.(A\.)?", "US", text)          # "U.S." must not end a sentence
    for sent in _SENTENCE_SPLIT.split(text):
        sent = sent.strip()
        if not sent or not _SPONSOR_WORD.search(sent):
            continue
        low = sent.lower()
        negative = any(rx.search(low) for rx in rules.no_sponsor)
        if negative:
            found.setdefault(NO_SPONSOR, sent)
        if any(rx.search(low) for rx in rules.citizen_only):
            found.setdefault(CITIZEN_ONLY, sent)
        if negative or not _VISA_CONTEXT.search(low):
            continue                                        # a "no" sentence never also counts as a "yes"
        positive_hit = (any(rx.search(low) for rx in rules.h1b_transfer)
                        or any(rx.search(low) for rx in rules.sponsor_available))
        if positive_hit and _NEGATION.search(low):
            found.setdefault(AMBIGUOUS, sent)               # a negated "yes" is never trusted as a "yes"
        elif any(rx.search(low) for rx in rules.sponsor_conditional):
            found.setdefault(AMBIGUOUS, sent)
        elif any(rx.search(low) for rx in rules.h1b_transfer):
            found.setdefault(H1B_TRANSFER, sent)
        elif any(rx.search(low) for rx in rules.sponsor_available):
            found.setdefault(AVAILABLE, sent)

    restrictive = [k for k in (NO_SPONSOR, CITIZEN_ONLY) if k in found]
    positive = [k for k in (H1B_TRANSFER, AVAILABLE) if k in found]
    if restrictive and (positive or AMBIGUOUS in found):
        both = " | ".join(found[k] for k in restrictive + positive + ([AMBIGUOUS] if AMBIGUOUS in found else []))
        return Sponsorship(AMBIGUOUS, ("Conflicting statements: " + both)[:300], 1)
    if restrictive:
        return Sponsorship(" + ".join(restrictive), found[restrictive[0]][:220], 2 + len(restrictive) - 1)
    if AMBIGUOUS in found:
        return Sponsorship(AMBIGUOUS, found[AMBIGUOUS][:220], 1)
    if H1B_TRANSFER in found:
        return Sponsorship(H1B_TRANSFER, found[H1B_TRANSFER][:220], 0)
    if AVAILABLE in found:
        return Sponsorship(AVAILABLE, found[AVAILABLE][:220], 0)
    return Sponsorship(NOT_MENTIONED, "", 0)


def sponsorship_excluded(sp: Sponsorship, rules: Rules) -> bool:
    return bool(rules.sponsor_exclude) and any(part in rules.sponsor_exclude for part in sp.label.split(" + "))
