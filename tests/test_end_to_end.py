"""Runs the whole pipeline against fake platform APIs (no network) and checks the Excel output."""
import re
from pathlib import Path

import pytest
from openpyxl import load_workbook

from jobmon import fetchers, pipeline
from jobmon.cli import main
from jobmon.config import Company, load_rules
from jobmon.excel import write_workbook

ROOT = Path(__file__).resolve().parent.parent


class FakeResp:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.headers = data, status, {}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(response=self)


def gh_content(required, preferred="", extra=""):
    html = (f"<p>We build data tools.</p><p><strong>Requirements</strong></p><ul><li>{required}</li></ul>"
            + (f"<p><strong>Preferred Qualifications</strong></p><ul><li>{preferred}</li></ul>" if preferred else "")
            + f"<p>{extra}</p>")
    return html.replace("<", "&lt;").replace(">", "&gt;")      # Greenhouse sends escaped HTML


GREENHOUSE = {"jobs": [
    {"title": "Data Engineer", "location": {"name": "Austin, TX"}, "absolute_url": "https://x/gh/1",
     "first_published": "2026-12-18T10:00:00-05:00",
     "content": gh_content("3+ years of experience building data pipelines", "8+ years of experience leading teams",
                           "We are unable to sponsor work visas.")},
    {"title": "Data Engineer", "location": {"name": "Seattle, WA"}, "absolute_url": "https://x/gh/2",
     "first_published": "2026-12-10T10:00:00-05:00",
     "content": gh_content("3+ years of experience building data pipelines", "8+ years of experience leading teams",
                           "We are unable to sponsor work visas.")},
    {"title": "Data Engineer - London", "location": {"name": "London, UK"}, "absolute_url": "https://x/gh/3",
     "content": gh_content("3+ years of experience in ETL")},
    {"title": "Data Engineering Intern", "location": {"name": "Austin, TX"}, "absolute_url": "https://x/gh/4",
     "content": gh_content("pursuing a degree")},
    {"title": "Software Engineer", "location": {"name": "Remote - US"}, "absolute_url": "https://x/gh/5",
     "first_published": "2026-12-17T00:00:00Z",
     "content": gh_content("4 years of experience with Python, building ETL and data pipelines on Snowflake with dbt and Airflow")},
    {"title": "Software Engineer, Frontend", "location": {"name": "Remote - US"}, "absolute_url": "https://x/gh/6",
     "content": gh_content("3+ years of experience with React and TypeScript")},
    {"title": "Senior Data Engineer", "location": {"name": "Austin, TX"}, "absolute_url": "https://x/gh/7",
     "content": gh_content("8+ years of experience in data engineering")},
    {"title": "Data Steward", "location": {"name": "New York, NY"}, "absolute_url": "https://x/gh/8",
     "first_published": "2026-12-15T00:00:00Z",
     "content": gh_content("2+ years of experience in data governance", extra="Must be a U.S. citizen.")},
    {"title": "Account Executive", "location": {"name": "New York, NY"}, "absolute_url": "https://x/gh/9",
     "content": gh_content("5+ years of sales experience")},
]}

LEVER = [
    {"id": "a1", "text": "Data Analyst", "hostedUrl": "https://x/lv/1", "createdAt": 1766000000000,
     "categories": {"commitment": "Full-time", "allLocations": ["Austin, TX", "Remote - US"]},
     "country": "US", "descriptionPlain": "Analyze data with SQL and Tableau.",
     "lists": [{"text": "Requirements", "content": "<li>1-3 years of experience in analytics</li>"}],
     "additionalPlain": "We offer visa sponsorship for eligible candidates."},
    {"id": "a2", "text": "Data Analyst (Contract)", "hostedUrl": "https://x/lv/2", "createdAt": 1766000000000,
     "categories": {"commitment": "Contract", "allLocations": ["Austin, TX"]}, "descriptionPlain": "SQL",
     "lists": [], "additionalPlain": ""},
]

ASHBY = {"jobs": [
    {"id": "b1", "title": "Data Governance Analyst", "jobUrl": "https://x/as/1", "location": "Remote",
     "employmentType": "FullTime", "publishedAt": "2026-12-19T00:00:00Z",
     "address": {"postalAddress": {"addressCountry": "United States"}},
     "descriptionPlain": "Own data governance and metadata standards.\nQualifications\n• 4 years of experience in data governance"},
    {"id": "b2", "title": "Data Analyst", "jobUrl": "https://x/as/2", "location": "Remote", "employmentType": "Intern",
     "address": {"postalAddress": {"addressCountry": "United States"}}, "descriptionPlain": "SQL"},
    {"id": "b3", "title": "Data Engineer", "jobUrl": "https://x/as/3", "location": "Berlin, Germany", "employmentType": "FullTime",
     "address": {"postalAddress": {"addressCountry": "Germany"}}, "descriptionPlain": "ETL"},
]}

SR_LIST = {"totalFound": 2, "content": [
    {"id": "s1", "name": "Data Engineer II", "releasedDate": "2026-12-12T00:00:00Z",
     "location": {"city": "Chicago", "region": "IL", "country": "us"}, "typeOfEmployment": {"label": "Full-time"}},
    {"id": "s2", "name": "Marketing Manager", "releasedDate": "2026-12-12T00:00:00Z",
     "location": {"city": "Chicago", "region": "IL", "country": "us"}},
]}
SR_DETAIL = {"postingUrl": "https://jobs.smartrecruiters.com/acme/s1", "jobAd": {"sections": {
    "companyDescription": {"title": "Company", "text": "We have 30 years of experience in logistics."},
    "jobDescription": {"title": "Job", "text": "<p>Build data pipelines.</p>"},
    "qualifications": {"title": "Qualifications", "text": "<ul><li>2+ years of experience with SQL</li></ul>"},
}}}

WD_LIST = {"total": 2, "facets": [{"facetParameter": "locationMainGroup", "values": [
    {"facetParameter": "locationCountry", "descriptor": "Country",
     "values": [{"descriptor": "United States of America", "id": "US-ID", "count": 10},
                {"descriptor": "India", "id": "IN-ID", "count": 5}]}]}],
    "jobPostings": [
        {"title": "Data Engineer", "externalPath": "/job/Santa-Clara/Data-Engineer_R1", "locationsText": "2 Locations",
         "postedOn": "Posted 3 Days Ago"},
        {"title": "Cook", "externalPath": "/job/x/Cook_R2", "locationsText": "Dallas, TX", "postedOn": "Posted Today"},
    ]}
WD_DETAIL = {"jobPostingInfo": {"jobDescription": "<p>Design ETL and data warehouse solutions.</p><ul><li>5+ years of experience</li></ul>",
                                "location": "Santa Clara, CA", "additionalLocations": ["Austin, TX"],
                                "country": {"descriptor": "United States of America"}, "timeType": "Full time",
                                "startDate": "2026-12-14", "externalUrl": "https://wd.example/job/R1"}}


class FakeSession:
    headers = {}

    def get(self, url, params=None, timeout=None, **kw):
        if "/nope" in url:
            return FakeResp({}, 404)
        if "boards-api.greenhouse.io" in url:
            return FakeResp(GREENHOUSE)
        if "api.lever.co" in url:
            return FakeResp(LEVER)
        if "api.ashbyhq.com" in url:
            return FakeResp(ASHBY)
        if re.search(r"smartrecruiters.com/v1/companies/\w+/postings/s1", url):
            return FakeResp(SR_DETAIL)
        if "smartrecruiters.com/v1/companies" in url:
            return FakeResp(SR_LIST)
        if "/wday/cxs/" in url and "Data-Engineer_R1" in url:
            return FakeResp(WD_DETAIL)
        if "nope" in url:
            return FakeResp({}, 404)
        return FakeResp({}, 404)

    def post(self, url, json=None, timeout=None, **kw):
        # first search term returns the postings; the rest return nothing new
        if json and json.get("searchText") in ("", "data engineer"):
            self.last_facets = json.get("appliedFacets")
            return FakeResp(WD_LIST)
        return FakeResp({"total": 0, "jobPostings": []})


@pytest.fixture()
def rules():
    r = load_rules(ROOT / "rules.yml")
    r.detail_delay = 0
    r.workday_delay = 0
    r.workday_terms = ["data engineer", "etl"]
    r.max_age_days = 0            # these tests use fixed dates; freshness/sponsorship drops are tested below
    r.sponsor_exclude = set()
    return r


@pytest.fixture(autouse=True)
def fake_http(monkeypatch):
    monkeypatch.setattr(pipeline, "make_session", lambda: FakeSession())


COMPANIES = [
    Company("GH Co", ats="greenhouse", slug="gh"),
    Company("Lever Co", ats="lever", slug="lv"),
    Company("Ashby Co", ats="ashby", slug="as"),
    Company("SR Co", ats="smartrecruiters", slug="acme"),
    Company("WD Co", ats="workday", host="x.wd1.myworkdayjobs.com", tenant="x", site="Careers"),
]


def rows_by_company(rows):
    out = {}
    for r in rows:
        out.setdefault(r.company, []).append(r)
    return out


def test_pipeline_results(rules):
    rows, results = pipeline.run(COMPANIES, rules, log=lambda m: None)
    by = rows_by_company(rows)

    # Greenhouse: merged Austin+Seattle, intern/London/senior/frontend/sales dropped
    titles = sorted(r.title for r in by["GH Co"])
    assert titles == ["Data Engineer", "Data Steward", "Software Engineer"]
    de = next(r for r in by["GH Co"] if r.title == "Data Engineer")
    assert de.locations == ["Austin, TX", "Seattle, WA"]            # req 7: merged into one row
    assert de.experience == "3+ years"                              # preferred 8+ ignored (req 9)
    assert de.sponsorship == "No sponsorship"                        # req 8
    assert len(de.all_urls) == 2 and de.posted.isoformat() == "2026-12-18"
    swe = next(r for r in by["GH Co"] if r.title == "Software Engineer")
    assert swe.experience == "4+ years" and "dbt" in swe.matched     # relevant by description (req 6)
    steward = next(r for r in by["GH Co"] if r.title == "Data Steward")
    assert "citizen" in steward.sponsorship.lower()

    # Lever: contract role excluded, structured fields used, sponsorship available
    assert [r.title for r in by["Lever Co"]] == ["Data Analyst"]
    assert by["Lever Co"][0].sponsorship == "Sponsorship available"
    assert by["Lever Co"][0].experience == "1-3 years"

    # Ashby: intern + Berlin dropped, bare "Remote" accepted because platform says United States
    assert [r.title for r in by["Ashby Co"]] == ["Data Governance Analyst"]

    # SmartRecruiters: detail loaded only for the candidate title
    assert [r.title for r in by["SR Co"]] == ["Data Engineer II"]
    assert by["SR Co"][0].experience == "2+ years"                   # company-blurb "30 years" ignored

    # Workday: US facet applied, detail provides locations/date
    wd = by["WD Co"][0]
    assert wd.title == "Data Engineer" and wd.locations == ["Santa Clara, CA", "Austin, TX"]
    assert wd.experience == "5+ years" and wd.posted.isoformat() == "2026-12-14"

    assert all(r.status == "ok" for r in results), [(r.company.name, r.status, r.message) for r in results]


def test_excel_written_and_replaced(rules, tmp_path):
    rows, results = pipeline.run(COMPANIES, rules, log=lambda m: None)
    out = tmp_path / "output" / "jobs.xlsx"
    write_workbook(out, rows, results)
    write_workbook(out, rows[:1], results)                           # second run replaces the file
    wb = load_workbook(out)
    ws = wb["Jobs"]
    header = [c.value for c in ws[1]]
    for col in ("Company", "Role", "Date Posted", "Location", "Experience Required", "Job Link", "Sponsorship"):
        assert col in header
    assert ws.max_row == 2                                            # header + 1 row (replaced, not appended)
    assert "Run Summary" in wb.sheetnames
    assert [p.name for p in out.parent.iterdir()] == ["jobs.xlsx"]   # no temp files left behind


def test_excel_content_and_sort(rules, tmp_path):
    rows, results = pipeline.run(COMPANIES, rules, log=lambda m: None)
    out = write_workbook(tmp_path / "jobs.xlsx", rows, results)
    ws = load_workbook(out)["Jobs"]
    dates = [ws.cell(row=i, column=3).value for i in range(2, ws.max_row + 1)]
    dated = [d for d in dates if d]
    assert dated == sorted(dated, reverse=True)                       # newest first
    link = ws.cell(row=2, column=12)
    assert link.hyperlink is not None and link.value.startswith("http")


def test_failure_isolation_and_all_failed_keeps_file(rules, tmp_path, monkeypatch):
    bad = [Company("Broken", ats="greenhouse", slug="nope"), Company("Typo Co", error="can't tell which job platform")]
    rows, results = pipeline.run(bad, rules, log=lambda m: None)
    assert rows == [] and [r.status for r in results] == ["error", "unsupported"]
    assert "404" in results[0].message

    # CLI: when every company fails, the previous Excel file must stay untouched
    out = tmp_path / "jobs.xlsx"
    out.write_bytes(b"previous")
    cfg = tmp_path / "companies.yml"
    cfg.write_text("companies:\n  - {name: Broken, ats: greenhouse, slug: nope}\n")
    code = main(["--companies", str(cfg), "--rules", str(ROOT / "rules.yml"), "--output", str(out)])
    assert code == 1 and out.read_bytes() == b"previous"


def test_cli_end_to_end(rules, tmp_path, monkeypatch):
    monkeypatch.setattr("jobmon.cli.run", lambda c, r: pipeline.run(c, rules, log=lambda m: None))
    cfg = tmp_path / "companies.yml"
    cfg.write_text("companies:\n"
                   "  - {name: GH Co, url: 'https://boards.greenhouse.io/gh'}\n"
                   "  - {name: Skip Me, url: 'https://jobs.lever.co/lv', enabled: false}\n"
                   "  - {name: Custom, url: 'https://careers.example.com'}\n")
    out = tmp_path / "out" / "jobs.xlsx"
    code = main(["--companies", str(cfg), "--rules", str(ROOT / "rules.yml"), "--output", str(out)])
    assert code == 0 and out.exists()
    ws = load_workbook(out)["Run Summary"]
    statuses = {ws.cell(row=i, column=1).value: ws.cell(row=i, column=5).value for i in range(6, ws.max_row + 1)}
    assert statuses == {"GH Co": "ok", "Skip Me": "disabled", "Custom": "unsupported"}


# ---------------------------------------------------- freshness (2 days) ---
def _pin_today(monkeypatch, y=2026, m=12, d=20):
    from datetime import date
    from jobmon import filters
    monkeypatch.setattr(filters, "today", lambda: date(y, m, d))


def test_freshness_window(rules, monkeypatch):
    _pin_today(monkeypatch)
    rules.max_age_days = 2
    rows, results = pipeline.run(COMPANIES, rules, log=lambda m: None)
    got = {(r.company, r.title): r for r in rows}

    # only these two fixtures were posted within 2 days of 2026-12-20
    assert set(got) == {("GH Co", "Data Engineer"), ("Ashby Co", "Data Governance Analyst")}
    # the same role posted in two cities: only the recent city (Austin 12-18) survives, Seattle (12-10) is too old
    assert got[("GH Co", "Data Engineer")].locations == ["Austin, TX"]
    gh = next(r for r in results if r.company.name == "GH Co")
    assert gh.dropped.get("older than 2 days", 0) >= 3


def test_freshness_boundary_and_unknown_date(rules, monkeypatch):
    from datetime import date
    from jobmon import filters
    _pin_today(monkeypatch)
    rules.max_age_days = 2
    assert filters.is_fresh(date(2026, 12, 18), rules)           # exactly 2 days old -> kept
    assert not filters.is_fresh(date(2026, 12, 17), rules)       # 3 days old -> dropped
    assert filters.is_fresh(None, rules)                          # unknown date kept by default
    rules.include_unknown_date = False
    assert not filters.is_fresh(None, rules)
    rules.max_age_days = 0
    assert filters.is_fresh(date(2020, 1, 1), rules)              # 0 = filter off


# ------------------------------------------------ sponsorship exclusion ---
def test_sponsorship_exclusion_defaults_from_rules_yml(rules):
    shipped = load_rules(ROOT / "rules.yml")
    assert shipped.max_age_days == 2
    assert shipped.sponsor_exclude == {"No sponsorship", "US citizen / PR only"}

    rules.sponsor_exclude = shipped.sponsor_exclude
    rows, results = pipeline.run(COMPANIES, rules, log=lambda m: None)
    by = rows_by_company(rows)
    # "No sponsorship" Data Engineer and the citizen-only Data Steward are gone; others remain
    assert sorted(r.title for r in by["GH Co"]) == ["Software Engineer"]
    assert by["GH Co"][0].sponsorship == "Not mentioned"          # no mention -> still included
    assert by["Lever Co"][0].sponsorship == "Sponsorship available"
    gh = next(r for r in results if r.company.name == "GH Co")
    assert gh.dropped.get("excluded: no sponsorship / citizen only") == 3   # 2 cities of Data Engineer + Steward


def test_cli_freshness_override_via_env(rules, tmp_path, monkeypatch):
    _pin_today(monkeypatch)
    seen = {}

    def fake_run(c, r):
        seen["age"] = r.max_age_days
        return pipeline.run(c, rules, log=lambda m: None)

    monkeypatch.setattr("jobmon.cli.run", fake_run)
    cfg = tmp_path / "companies.yml"
    cfg.write_text("companies:\n  - {name: GH Co, url: 'https://boards.greenhouse.io/gh'}\n")
    args = ["--companies", str(cfg), "--rules", str(ROOT / "rules.yml"), "--output", str(tmp_path / "o.xlsx")]

    main(args)
    assert seen["age"] == 2                                       # rules.yml default
    monkeypatch.setenv("JOBMON_MAX_AGE_DAYS", "30")
    main(args)
    assert seen["age"] == 30                                      # workflow input
    monkeypatch.setenv("JOBMON_MAX_AGE_DAYS", "")
    main(args + ["--max-age-days", "0"])
    assert seen["age"] == 0                                       # CLI flag, 0 = no limit
