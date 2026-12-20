"""Publication timestamps, date provenance, and a rolling recent-job window."""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc

def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_timestamp(value) -> datetime | None:
    """Parse timezone-aware timestamps and epoch seconds/milliseconds.
    A naive timestamp or date alone cannot establish an exact instant."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value / 1000 if abs(value) >= 1e11 else value, UTC)
        except (ValueError, OverflowError, OSError):
            return None
    if not value or len(str(value)) <= 10:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t.astimezone(UTC) if t.tzinfo else None
    except ValueError:
        return None


def apply_publication(job, value, source: str, zone: str):
    from .textutil import parse_date
    instant = parse_timestamp(value)
    day = instant.astimezone(ZoneInfo(zone)).date() if instant else parse_date(value)
    if day:
        job.published_at = instant
        job.posted = day
        job.date_source = source
        job.date_precision = "exact" if instant else "date_only"


def recent_status(job, rules, now: datetime) -> str:
    """recent | approximate | review | old | future | unknown | unrestricted.
    Calendar dates are treated as a whole local day, never as exact midnight."""
    if rules.posted_within_days is None:
        return "unrestricted"
    cutoff = now - timedelta(days=rules.posted_within_days)
    if job.published_at:
        if job.published_at > now:
            return "future"
        return "recent" if job.published_at >= cutoff else "old"
    if job.posted:
        local = ZoneInfo(rules.timezone)
        start = datetime.combine(job.posted, time.min, local).astimezone(UTC)
        end = datetime.combine(job.posted + timedelta(days=1), time.min, local).astimezone(UTC)
        if start > now:
            return "future"
        if end <= cutoff:
            return "old"
        # Relative labels such as Workday "Today" use an approximate calendar
        # date in our configured timezone; exact hour is never assumed.
        return "approximate" if start >= cutoff else "review"
    first_seen = job.first_seen_at or now
    return "review" if cutoff <= first_seen <= now else "unknown"
