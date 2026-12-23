import yaml

from fakes import FakeResp, FakeSession
from jobmon import discover
from jobmon.config import load_companies


def test_slug_candidates_cover_name_variants_and_the_site_name():
    c = discover.slug_candidates("Kirkland & Ellis", "https://staffjobsus.kirkland.com/jobs/search", "kirkland-ellis")
    assert "kirkland-and-ellis" in c and "kirkland" in c and "kirkland-ellis" in c
    assert "block" in discover.slug_candidates("Block (Square)", "https://block.xyz/careers/jobs")


def test_discover_finds_a_greenhouse_board_and_reports_a_sample_title():
    routes = [(r"GET https://boards-api\.greenhouse\.io/v1/boards/brex/jobs", lambda m, u, kw: FakeResp({"jobs": [{"title": "Data Engineer"}]}))]
    res = discover.discover({"name": "Brex", "url": "https://www.brex.com/careers"}, FakeSession(routes))
    assert res["ats"] == "greenhouse" and res["slug"] == "brex" and res["jobs"] == 1 and res["sample"] == "Data Engineer"


def test_discover_reports_page_hints_when_no_board_is_found():
    routes = [(r"GET https://careers\.x\.com/", lambda m, u, kw: FakeResp(text='<script src="https://x.icims.com/jobs"></script>'))]
    res = discover.discover({"name": "Xco", "url": "https://careers.x.com/"}, FakeSession(routes))
    assert res["ats"] == "" and res["hints"] == ["icims (not supported)"]


def test_write_enables_only_confirmed_companies_and_keeps_comments(tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("# my comment\ncompanies:\n  - name: Brex\n    enabled: false\n    url: https://www.brex.com/careers\n"
                 "  - name: Other\n    enabled: false\n    url: https://other.example/jobs\n")
    n = discover.apply_to_file(f, {"Brex": {"ats": "greenhouse", "slug": "brex"}, "Other": {"ats": "", "slug": ""}})
    assert n == 1 and f.read_text().startswith("# my comment")
    brex, other = load_companies(f)
    assert brex.enabled and brex.ats == "greenhouse" and brex.slug == "brex" and not brex.error
    assert not other.enabled and yaml.safe_load(f.read_text())["companies"][1]["enabled"] is False
