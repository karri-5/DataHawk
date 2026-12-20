from __future__ import annotations

import html
import re
from datetime import date, datetime, timezone
from typing import Optional


def html_to_text(raw: Optional[str]) -> str:
    """HTML (possibly entity-escaped, as Greenhouse sends it) -> text with one line per
    paragraph / bullet. Line structure matters: the experience parser reads section headers."""
    if not raw:
        return ""
    s = html.unescape(raw)
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<\s*li[^>]*>", "\n• ", s)
    s = re.sub(r"(?i)<\s*br\s*/?\s*>|</\s*(p|div|h[1-6]|ul|ol|tr|section|table)\s*>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    lines = [re.sub(r"[ \t\u00a0\u200b]+", " ", ln).strip() for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def parse_date(value) -> Optional[date]:
    """ISO strings ('2025-01-31', '2025-01-31T10:00:00Z') or epoch milliseconds -> date."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(value))
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


_PAREN_NOISE = re.compile(
    r"remote|hybrid|on-?site|\bus\b|\busa\b|u\.s\.|united states|locations?|\breq\b|^\s*[a-z]{0,3}-?\d+\s*$"
    r"|,\s*[a-z]{2}\b|\bnyc\b|\bsf\b",
    re.I,
)


def normalize_title(title: str) -> str:
    """Key used to merge 'the same role in several cities'. Strips location/remote suffixes,
    requisition numbers and punctuation, but keeps team names like '(Data Platform)'."""
    t = title or ""
    t = re.sub(r"\(([^)]*)\)", lambda m: " " if _PAREN_NOISE.search(m.group(1)) else f" {m.group(1)} ", t)
    t = re.sub(r"\s[-–—|]\s*(remote|hybrid|on-?site)\b.*$", "", t, flags=re.I)
    t = re.sub(r"\s[-–—|]\s*(us|usa|u\.s\.|united states)\s*$", "", t, flags=re.I)
    t = re.sub(r"\s[-–—|]\s*[A-Z][A-Za-z .'’]+,\s*[A-Za-z][A-Za-z .]*$", "", t)   # "- Austin, TX" / "- Austin, Texas"
    t = re.sub(r"[\s,#-]*\b(r|req|jr|id)?[-_ ]?\d{4,}\s*$", "", t, flags=re.I)  # trailing req id
    t = t.lower()
    t = re.sub(r"[^a-z0-9+#& ]", " ", t)
    return " ".join(t.split())
