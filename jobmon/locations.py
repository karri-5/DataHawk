"""Decide whether a posting is in the United States.

Each location string is classified as "us", "non_us" or "unknown". A job is kept when at
least one location is US, or when nothing is known to be non-US and the rules allow unknowns.
"""
from __future__ import annotations

import re

US_STATE_ABBR = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)
US_STATE_NAMES = [
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
    "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico",
    "new york", "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming", "district of columbia",
    "puerto rico",
]
US_CITIES = [
    "san francisco", "nyc", "seattle", "austin", "boston", "chicago", "los angeles", "san jose",
    "mountain view", "sunnyvale", "palo alto", "menlo park", "redwood city", "san mateo",
    "santa clara", "cupertino", "denver", "atlanta", "dallas", "houston", "mclean", "reston",
    "arlington", "raleigh", "durham", "charlotte", "phoenix", "tempe", "scottsdale", "salt lake city",
    "portland", "san diego", "irvine", "miami", "philadelphia", "pittsburgh", "minneapolis", "detroit",
    "columbus", "nashville", "plano", "bellevue", "kirkland", "redmond", "cambridge", "brooklyn",
    "oakland", "boulder", "madison", "st. louis", "saint louis", "kansas city", "omaha", "richmond",
    "baltimore", "cary", "bentonville", "memphis", "san antonio", "tampa", "orlando", "jersey city",
    "stamford", "wilmington", "lehi", "draper", "frisco", "chandler", "mesa", "milpitas", "fremont",
]
NON_US_COUNTRIES = [
    "canada", "india", "united kingdom", "uk", "england", "scotland", "wales", "ireland", "germany",
    "france", "spain", "italy", "netherlands", "poland", "sweden", "norway", "denmark", "finland",
    "switzerland", "austria", "belgium", "portugal", "israel", "japan", "china", "korea", "singapore",
    "australia", "new zealand", "brazil", "mexico", "argentina", "colombia", "chile", "philippines",
    "malaysia", "indonesia", "thailand", "vietnam", "taiwan", "uae", "united arab emirates", "saudi",
    "egypt", "nigeria", "kenya", "south africa", "turkey", "romania", "bulgaria", "czech", "hungary",
    "ukraine", "greece", "emea", "apac", "latam", "europe", "asia", "costa rica", "peru", "pakistan",
    "bangladesh", "sri lanka", "hong kong", "morocco", "estonia", "lithuania", "latvia", "croatia",
    "serbia", "slovakia", "slovenia",
]
NON_US_CITIES = [
    "london", "toronto", "vancouver", "montreal", "montréal", "ottawa", "calgary", "bengaluru",
    "bangalore", "hyderabad", "pune", "mumbai", "delhi", "gurgaon", "gurugram", "chennai", "noida",
    "kolkata", "dublin", "cork", "berlin", "munich", "paris", "madrid", "barcelona", "amsterdam",
    "stockholm", "zurich", "warsaw", "krakow", "tel aviv", "tokyo", "seoul", "sydney", "melbourne",
    "shanghai", "beijing", "shenzhen", "dubai", "sao paulo", "são paulo", "mexico city",
    "buenos aires", "manila", "kuala lumpur", "jakarta", "bangkok", "taipei", "lisbon", "prague",
    "budapest", "bucharest", "tallinn", "vilnius", "helsinki", "copenhagen", "oslo", "brussels",
    "milan", "rome", "edinburgh", "manchester", "belfast", "hamburg", "vienna", "geneva", "lagos",
    "nairobi", "cairo", "istanbul", "athens", "riga", "bogota", "bogotá", "lima", "santiago",
    "guadalajara", "monterrey", "kyiv", "kiev",
]


def _words(items: list[str]) -> re.Pattern:
    return re.compile(r"\b(?:" + "|".join(re.escape(i) for i in items) + r")\b", re.I)


_STRONG_US = re.compile(r"\bUS\b|\bUSA\b|\bU\.S\.A?\.?|united\s+states|\bamerica\b", re.I)
# "us" in lowercase is a pronoun, so only accept the capitalised/abbreviated forms for the bare token
_STRONG_US_CASED = re.compile(r"\bUS\b|\bUSA\b|\bU\.S\.A?\.?")
_STATE_NAME = _words(US_STATE_NAMES)
_NON_US = _words(NON_US_COUNTRIES + NON_US_CITIES)
_US_CITY = _words(US_CITIES)
_STATE_ABBR = re.compile(r",\s*([A-Z]{2})\b")


def classify(token: str) -> str:
    """Prefer explicit country/state qualifiers to ambiguous city names."""
    t = (token or "").strip()
    if not t:
        return "unknown"
    if re.search(r"\b(?:latin|south|central) america\b|\blatam\b", t, re.I):
        return "non_us"
    if re.search(r"\bnorth america\b|\bamericas\b|\bglobal\b|\bworldwide\b", t, re.I):
        return "unknown"
    if re.search(r"\bgeorgia\s*\(country\)|\btbilisi\b", t, re.I):
        return "non_us"
    if _STRONG_US_CASED.search(t) or re.search(r"united\s+states", t, re.I):
        return "us"
    # Country qualifiers override city guesses; "New Mexico" must not become Mexico.
    without_nm = re.sub(r"\bnew mexico\b", "", t, flags=re.I)
    country = _words(NON_US_COUNTRIES).search(without_nm)
    state = _STATE_ABBR.search(t)
    if state and state.group(1) in US_STATE_ABBR:
        if country and not (country.group().lower() == "mexico" and t.lower().startswith("mexico,")):
            return "non_us"
        # Toronto, CA is commonly ambiguous; require structured country for it.
        if state.group(1) == "CA" and re.search(r"\btoronto\b", t, re.I):
            return "non_us"
        return "us"
    if country:
        return "non_us"
    if _STATE_NAME.search(t):
        return "us"
    if _NON_US.search(t):
        return "non_us"
    if _US_CITY.search(t):
        return "us"
    return "unknown"


def split_locations(raw: str) -> list[str]:
    """'Austin, TX; New York, NY | Remote' -> ['Austin, TX', 'New York, NY', 'Remote']."""
    if not raw:
        return []
    parts = re.split(r"\s*[;|\n]\s*|\s+/\s+|\s{2,}", raw)
    return [p.strip() for p in parts if p and p.strip()]


def country_hint_from_code(value: str) -> str:
    """Platform-reported country (name or ISO code) -> 'US' | 'non-US' | ''."""
    v = (value or "").strip()
    if not v:
        return ""
    if re.fullmatch(r"(?i)us|usa|u\.s\.a?\.?|united states( of america)?", v):
        return "US"
    return "non-US"


def evaluate_locations(locations: list[str], country_hint: str, include_unknown: bool):
    """Returns (keep, us_locations_to_display)."""
    verdicts = [(loc, classify(loc)) for loc in locations]
    us = [loc for loc, v in verdicts if v == "us"]
    unknown = [loc for loc, v in verdicts if v == "unknown"]
    has_non_us = any(v == "non_us" for _, v in verdicts)

    # Explicit location evidence can identify a US secondary location on a
    # multi-location posting. A non-US structured country overrides ambiguous
    # single-city guesses (e.g. Cambridge, Vancouver).
    if country_hint == "non-US":
        explicit = [l for l in us if _STRONG_US_CASED.search(l) or re.search(r"united states", l, re.I)
                    or ((_STATE_ABBR.search(l) and _STATE_ABBR.search(l).group(1) in US_STATE_ABBR))]
        if explicit and len(locations) > 1:
            return True, explicit
        return False, []
    if us:
        return True, us
    if country_hint == "US":
        return True, (unknown or ["United States (location requires review)"])
    if has_non_us:
        return False, []
    if include_unknown:
        return True, unknown
    return False, []
