from pathlib import Path

import pytest
from datetime import date, timedelta

from jobmon.config import load_rules, detect_ats, ConfigError
from jobmon import filters as F
from jobmon.locations import classify, evaluate_locations
from jobmon.textutil import html_to_text, normalize_title

ROOT = Path(__file__).resolve().parent.parent
RULES = load_rules(ROOT / "rules.yml")


# ------------------------------------------------------------- experience ---
def exp(text):
    return F.check_experience(text, RULES)


def test_posted_within_two_days_is_inclusive():
    today = date(2026, 12, 20)
    assert F.posted_within_days(today, RULES, today)
    assert F.posted_within_days(today - timedelta(days=2), RULES, today)
    assert not F.posted_within_days(today - timedelta(days=3), RULES, today)


def test_posted_within_two_days_rejects_missing_date():
    assert not F.posted_within_days(None, RULES, date(2026, 12, 20))


def test_posted_filter_can_be_disabled():
    RULES.posted_within_days = None
    try:
        assert F.posted_within_days(None, RULES, date(2026, 12, 20))
    finally:
        RULES.posted_within_days = 2


def test_required_range_ok():
    e = exp("Requirements:\n• 3-5 years of experience building data pipelines")
    assert e.status == "ok" and e.label == "3-5 years"


def test_plus_years_ok():
    e = exp("Qualifications\n• 5+ years of professional experience with Python")
    assert e.status == "ok" and e.label == "5+ years"


def test_six_years_strong_seven_stretch_eight_rejected():
    assert exp("• 6+ years of experience in data engineering").status == "ok"
    assert exp("• 7+ years of experience in data engineering").fit == "Stretch opportunity"
    assert exp("• 8+ years of experience in data engineering").status == "skip"


def test_preferred_section_is_ignored():
    text = ("Minimum Qualifications:\n• 3+ years of experience with SQL\n"
            "Preferred Qualifications:\n• 8+ years of experience leading teams")
    e = exp(text)
    assert e.status == "ok" and e.label == "3+ years"


def test_only_preferred_years_is_not_a_blocker():
    e = exp("What you'll do\n• Build ETL\nNice to have:\n• 10+ years of experience")
    assert e.status == "ok" and e.label.startswith("Not specified (preferred: 10+ years")


def test_inline_preferred_marker():
    e = exp("• 2+ years of experience required; 7+ years of experience preferred")
    assert e.status == "ok" and e.label == "2+ years"
    e = exp("• 8+ years of experience is a plus")
    assert e.label.startswith("Not specified")


def test_unspecified_included_by_default():
    assert exp("We are looking for a data engineer to build pipelines.").label == "Not specified"


def test_zero_to_one_year_passes_lower_bound():
    assert exp("• 0-1 years of experience").status == "ok"


def test_zero_years_only_fails_lower_bound():
    assert exp("• 0 years of experience required").status == "skip"


def test_word_numbers_and_parenthetical():
    assert exp("• Five (5) years of experience in ETL").label == "5+ years"
    assert exp("• at least three years of relevant experience").label == "3+ years"


def test_company_blurb_years_ignored():
    text = ("About us\nWe have been in business for 25 years of experience in payments.\n"
            "What you'll do\n• Build pipelines\n• 3+ years of experience in SQL")
    assert exp(text).label == "3+ years"


def test_highest_required_mention_wins():
    e = exp("• 3+ years of experience with Python\n• 8+ years of experience overall")
    assert e.status == "skip"


# ------------------------------------------------------------- sponsorship ---
def sp(text):
    return F.detect_sponsorship(text, RULES)


@pytest.mark.parametrize("text", [
    "We are unable to sponsor work visas for this role.",
    "This position does not offer visa sponsorship.",
    "Candidates must be authorized to work in the US without sponsorship.",
    "Sponsorship is not available for this role.",
    "No visa sponsorship will be provided.",
    "Applicants must not require sponsorship now or in the future.",
])
def test_no_sponsorship(text):
    assert sp(text).label == F.NO_SPONSOR


@pytest.mark.parametrize("text", [
    "Must be a U.S. citizen to be considered.",
    "U.S. citizenship is required for this position.",
    "This role is open to US citizens or permanent residents only.",
])
def test_citizen_only(text):
    assert "citizen" in sp(text).label.lower()


@pytest.mark.parametrize("text", [
    "Visa sponsorship is available for qualified candidates.",
    "We will provide visa sponsorship for this role.",
    "We sponsor H-1B visas for eligible hires.",
    "We offer visa sponsorship for eligible candidates.",
])
def test_available(text):
    assert sp(text).label == F.AVAILABLE


def test_not_mentioned_and_restriction_beats_available():
    assert sp("Great benefits and a fun team.").label == F.NOT_MENTIONED
    mixed = "We sponsor visas for some roles. This role is unable to sponsor."
    assert sp(mixed).label == F.NO_SPONSOR


def test_note_contains_the_sentence():
    r = sp("Intro text.\nWe cannot sponsor visas for this position.\nOther text.")
    assert "cannot sponsor" in r.note


# --------------------------------------------------------------- relevance ---
def rel(title, desc=""):
    return F.assess_relevance(title, desc, RULES)


@pytest.mark.parametrize("title", [
    "Data Engineer", "Senior Data Engineer", "Metadata Analyst", "Meta Data Analyst",
    "Data Governance Analyst", "Data Steward", "Senior Associate, Data Governance",
    "Software Engineer, Data", "Software Engineer - Data Platform", "ETL Developer",
    "Analytics Engineer", "AI/ML Data Engineer", "Big Data Engineer", "Data Analyst II",
])
def test_title_matches(title):
    assert rel(title).by_title, title


def test_generic_software_engineer_needs_description():
    assert not rel("Software Engineer", "Build React frontends and REST APIs with Node.").relevant
    desc = "You will design ETL jobs and data pipelines on Snowflake and Airflow with dbt."
    r = rel("Software Engineer", desc)
    assert r.relevant and r.score >= 6 and not r.by_title


def test_unrelated_titles_dropped():
    assert not rel("Account Executive", "Sell our data platform").relevant
    assert not F.title_is_candidate("Account Executive", RULES)
    assert not rel("Warehouse Associate Lead Maintenance", "Load trucks").relevant


def test_exclusions():
    for t in ["Data Engineering Intern", "Data Engineer (Contract)", "Director, Data Engineering",
              "Summer Internship - Data", "Part-time Data Analyst"]:
        assert F.title_excluded(t, RULES), t
    assert not F.title_excluded("Senior Data Engineer", RULES)
    assert F.employment_blocked("Intern", RULES) and F.employment_blocked("Part time", RULES)
    assert not F.employment_blocked("Full-time", RULES) and not F.employment_blocked("FullTime", RULES)


# --------------------------------------------------------------- locations ---
@pytest.mark.parametrize("loc,expected", [
    ("Austin, TX", "us"), ("New York, NY", "us"), ("San Francisco", "us"),
    ("Remote - US", "us"), ("United States", "us"), ("Seattle, Washington", "us"),
    ("New Mexico", "us"), ("US-Remote", "us"), ("Remote (USA)", "us"),
    ("Toronto, ON, Canada", "non_us"), ("Toronto, CA", "non_us"), ("Bengaluru, India", "non_us"),
    ("London, UK", "non_us"), ("Mexico City", "non_us"), ("Remote - Germany", "non_us"),
    ("Remote", "unknown"), ("3 Locations", "unknown"),
    ("Cambridge, MA", "us"),
])
def test_classify(loc, expected):
    assert classify(loc) == expected


def test_evaluate_locations():
    assert evaluate_locations(["London, UK", "Austin, TX"], "", True) == (True, ["Austin, TX"])
    assert evaluate_locations(["London, UK"], "", True)[0] is False
    assert evaluate_locations(["Remote"], "", True) == (True, ["Remote"])
    assert evaluate_locations(["Remote"], "", False)[0] is False
    assert evaluate_locations(["Remote"], "non-US", True)[0] is False
    assert evaluate_locations(["3 Locations"], "US", False)[0] is True


# ------------------------------------------------------------------- text ---
def test_html_to_text_keeps_lines_and_decodes_greenhouse_escaping():
    raw = "&lt;p&gt;&lt;strong&gt;Preferred Qualifications&lt;/strong&gt;&lt;/p&gt;&lt;ul&gt;&lt;li&gt;7+ years&lt;/li&gt;&lt;/ul&gt;"
    assert html_to_text(raw).split("\n") == ["Preferred Qualifications", "• 7+ years"]


@pytest.mark.parametrize("a,b", [
    ("Data Engineer - Austin, TX", "Data Engineer - Seattle, WA"),
    ("Data Engineer (Remote)", "Data Engineer"),
    ("Data Engineer (R12345)", "Data Engineer (R99887)"),
    ("Data Engineer – Austin, Texas", "Data Engineer"),
    ("Data Engineer | Remote - US", "Data Engineer"),
])
def test_same_title_normalises_equal(a, b):
    assert normalize_title(a) == normalize_title(b)


def test_different_roles_stay_different():
    assert normalize_title("Data Engineer (Payments)") != normalize_title("Data Engineer (Ads)")
    assert normalize_title("Data Engineer") != normalize_title("Senior Data Engineer")


# --------------------------------------------------------------- config ----
@pytest.mark.parametrize("url,ats,key,val", [
    ("https://boards.greenhouse.io/stripe", "greenhouse", "slug", "stripe"),
    ("https://job-boards.greenhouse.io/anthropic/jobs/123", "greenhouse", "slug", "anthropic"),
    ("https://jobs.lever.co/palantir", "lever", "slug", "palantir"),
    ("https://jobs.eu.lever.co/foo", "lever", "region", "eu"),
    ("https://jobs.ashbyhq.com/snowflake", "ashby", "slug", "snowflake"),
    ("https://jobs.smartrecruiters.com/Bosch", "smartrecruiters", "slug", "Bosch"),
    ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/x", "workday", "site", "NVIDIAExternalCareerSite"),
    ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", "workday", "tenant", "nvidia"),
])
def test_detect_ats(url, ats, key, val):
    info = detect_ats(url)
    assert info["ats"] == ats and info[key] == val


def test_detect_ats_unsupported():
    with pytest.raises(ConfigError):
        detect_ats("https://careers.example.com/jobs")
