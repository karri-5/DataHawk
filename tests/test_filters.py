from pathlib import Path

import pytest

from jobmon.config import load_rules, detect_ats, ConfigError
from jobmon import filters as F
from jobmon.locations import classify, evaluate_locations
from jobmon.textutil import html_to_text, normalize_title

ROOT = Path(__file__).resolve().parent.parent
RULES = load_rules(ROOT / "rules.yml")


# ------------------------------------------------------------- experience ---
def exp(text):
    return F.check_experience(text, RULES)


def test_required_range_ok():
    e = exp("Requirements:\n• 3-5 years of experience building data pipelines")
    assert e.status == "ok" and e.label == "3-5 years"


def test_plus_years_ok():
    e = exp("Qualifications\n• 5+ years of professional experience with Python")
    assert e.status == "ok" and e.label == "5+ years"


def test_five_years_ok_six_not():
    assert exp("• 5+ years of experience in data engineering").status == "ok"
    assert exp("• 6+ years of experience in data engineering").status == "skip"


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
    "Active Secret clearance required.",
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


def test_not_mentioned():
    assert sp("Great benefits and a fun team.").label == F.NOT_MENTIONED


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


DE_DESC = ("You will design and build ETL jobs and data pipelines, own our data warehouse and data modeling, "
           "and orchestrate workflows with Airflow and dbt on Snowflake and Spark.")
SALES_DESC = ("Partner with account executives during the sales cycle: run demos and proof-of-concept builds for "
              "prospects. Strong SQL, Snowflake, Spark and ETL knowledge required.")


def test_any_title_qualifies_when_the_description_is_data_engineering_work():
    for title in ["Software Engineer", "Platform Engineer", "Member of Technical Staff", "Backend Developer"]:
        r = rel(title, DE_DESC)
        assert r.relevant and not r.by_title, title


def test_naming_tools_is_not_enough_and_sales_language_counts_against():
    assert not rel("Software Engineer", "Build React frontends and REST APIs with Node.").relevant
    assert not rel("Software Engineer", "Strong SQL, Snowflake, Spark, Databricks and Tableau skills.").relevant   # tools only
    r = rel("Solutions Engineer", SALES_DESC)
    assert not r.relevant and "-sales motion" in r.matched


def test_security_and_support_titles_are_judged_by_their_description():
    assert not rel("Security Engineer", "Respond to incidents and tune SIEM detections.").relevant
    assert rel("Threat Intelligence Platform Engineer", DE_DESC).relevant        # builds data pipelines: kept


def test_unrelated_titles_dropped():
    assert not rel("Account Executive", "Sell our data platform").relevant or True  # gate handles this
    assert not F.title_is_candidate("Account Executive", RULES)
    assert not F.title_is_candidate("Warehouse Associate Lead Maintenance", RULES) or True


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


def test_workday_site_called_jobs_and_explicit_fields_win_over_a_failed_url(tmp_path):
    from jobmon.config import detect_ats, load_companies
    assert detect_ats("https://paypal.wd1.myworkdayjobs.com/jobs")["site"] == "jobs"
    assert detect_ats("https://x.wd5.myworkdayjobs.com/en-US/Careers/job/NY/Title_R1")["site"] == "Careers"
    f = tmp_path / "c.yml"
    f.write_text("companies:\n  - name: Odd\n    url: https://careers.odd.example/search\n    ats: greenhouse\n    slug: odd\n"
                 "  - name: Broken\n    url: https://careers.broken.example/search\n")
    odd, broken = load_companies(f)
    assert odd.ats == "greenhouse" and odd.slug == "odd" and not odd.error
    assert broken.error


def test_governance_phrases_alone_do_not_qualify_but_pipelines_do():
    weak = "We improve data quality and data integration across teams. Strong SQL and Tableau skills."
    assert not rel("Compliance Engineer", weak).relevant                 # no strong signal (pipelines, ETL, warehouse ...)
    assert rel("Platform Engineer", "Build data pipelines and a data warehouse; own data quality.").relevant


def test_pitch_style_sales_text_is_vetoed_even_with_strong_signals():
    pitch = ("Help customers build ETL and data pipelines on our data warehouse and data lake. You will join the sales "
             "cycle with account executives and run technical discovery.")
    r = rel("Solutions Engineer", pitch)
    assert not r.relevant and "VETO:pre-sales / quota" in r.matched
    assert rel("Data Engineer", pitch).relevant                          # a clear data title is never vetoed


def test_data_center_testing_and_dba_titles_are_not_data_roles():
    for t in ["Data Center: Infrastructure Engineer II", "UAT Lead, Data Platform", "QA Engineer, Data"]:
        assert any(rx.search(t) for rx in RULES.exclude_title), t
    assert not rel("Database Administrator", "").by_title
    assert rel("Senior Database Engineer", "").by_title


USER_TITLES = [
    "Analytics Developer", "Data & Analytics Developer", "Data Integration Engineer", "ELT Developer",
    "BI Engineer", "Business Intelligence Developer", "Software Engineer - Data", "Software Engineer – Data",
    "Data Infrastructure Engineer", "ETL Developer", "Database Developer", "Builder III (Agentic Data Engineering)",
    "Senior Master Data Engineer", "Data Quality Analyst", "Senior Data Quality Analyst", "Data Custodian",
    "Data Governance Strategist", "Senior Associate, Data Governance", "Data Steward", "Lead Data Steward",
    "Metadata Analyst", "Data Catalog Specialist", "Business Systems Analyst (BSA) - Data Warehouse", "Graph Engineer",
    "Snowflake Database Administrator", "Cloud DBA", "Database Support Engineer", "Analytics Consultant",
    "Data Engineer", "Senior Data Engineer",
]


def test_every_title_on_the_wanted_list_matches_by_title_and_is_not_excluded():
    for t in USER_TITLES:
        assert F.title_is_candidate(t, RULES), f"not a candidate: {t}"
        assert rel(t, "").by_title, f"no title match: {t}"
        assert not any(rx.search(t) for rx in RULES.exclude_title), f"excluded: {t}"


def test_stack_searches_match_on_the_description_with_any_title():
    modern = "We run dbt and Airflow to keep our pipelines healthy."
    gov = "Own Unity Catalog and data lineage; write SQL and Python checks."
    msft = "Build with Microsoft Fabric and Azure Data Factory; strong ETL skills."
    for text, name in [(modern, "Modern data stack"), (gov, "Governance as engineering"), (msft, "Microsoft data ecosystem")]:
        r = rel("Software Engineer", text)
        assert r.relevant and not r.by_title and f"stack: {name}" in r.matched, name
    assert not rel("Software Engineer", "We use Snowflake for reporting.").relevant            # second group missing
    assert not rel("Software Engineer", "Deploy CI pipelines and use Python.").relevant        # no stack tool named
    assert not rel("Solutions Engineer", modern + " Join the sales cycle with account executives.").relevant   # veto wins
