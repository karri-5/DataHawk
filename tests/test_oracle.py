from datetime import timedelta

from conftest import TODAY, use_session
from fakes import FakeResp, FakeSession, desc
from jobmon import pipeline
from jobmon.config import Company, detect_ats, load_companies
from jobmon.fetchers import Ctx, fetch_oracle
from jobmon.netutil import Gate, Metrics

OR = Company("Big Bank", ats="oracle", host="bank.fa.us2.oraclecloud.com", site="CX_1001", key="big-bank")


def req(i, days_old=0, title="Data Engineer", country="US"):
    return {"Id": str(1000 + i), "Title": title, "PostedDate": str(TODAY - timedelta(days=days_old)),
            "PrimaryLocation": "New York, NY, United States", "PrimaryLocationCountry": country,
            "secondaryLocations": [{"Name": "Dallas, TX, United States"}]}


class FakeOracle:
    def __init__(self, reqs, page=25):
        self.reqs, self.page, self.offsets, self.details = reqs, page, [], []

    def routes(self):
        return [(r"GET .*recruitingCEJobRequisitions$", self._list), (r"GET .*recruitingCEJobRequisitionDetails$", self._detail)]

    def _list(self, method, url, kw):
        finder = kw["params"]["finder"]
        off = int(finder.split("offset=")[1].split(",")[0])
        assert "siteNumber=CX_1001" in finder and "sortBy=POSTING_DATES_DESC" in finder
        self.offsets.append(off)
        return FakeResp({"items": [{"TotalJobsCount": len(self.reqs), "requisitionList": self.reqs[off: off + self.page]}]})

    def _detail(self, method, url, kw):
        rid = kw["params"]["finder"].split('Id="')[1].split('"')[0]
        self.details.append(rid)
        return FakeResp({"items": [{"ExternalDescriptionStr": "<p>" + desc().replace("\n", "</p><p>") + "</p>",
                                    "JobSchedule": "Full time"}]})


def ctx_for(server, rules):
    s = FakeSession(server.routes())
    return Ctx(s, Gate("oracle", 1, 0), Metrics(), rules), s


def test_urls_are_detected_as_oracle_hcm():
    for url, host, site in [
        ("https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/jobs", "jpmc.fa.oraclecloud.com", "CX_1001"),
        ("https://hdpc.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/LATERALHIRING", "hdpc.fa.us2.oraclecloud.com", "LATERALHIRING"),
        ("https://jobs.navyfederal.org/hcmUI/CandidateExperience/en/sites/nfcu", "jobs.navyfederal.org", "nfcu"),
    ]:
        info = detect_ats(url)
        assert info == {"ats": "oracle", "host": host, "site": site}


def test_list_fields_are_read(rules):
    server = FakeOracle([req(1)])
    ctx, _ = ctx_for(server, rules)
    fr = fetch_oracle(OR, ctx)
    j = fr.jobs[0]
    assert fr.complete and j.country_hint == "US" and j.posted == TODAY and j.req_id == "1001"
    assert j.locations == ["New York, NY, United States", "Dallas, TX, United States"] or len(j.locations) >= 2
    assert j.url == "https://bank.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/1001"
    assert j.job_id == "big-bank:oracle:1001"


def test_stops_early_on_a_newest_first_list(rules):
    rules.max_age_days = 2
    server = FakeOracle([req(i) for i in range(5)] + [req(100 + i, days_old=30) for i in range(500)])
    ctx, _ = ctx_for(server, rules)
    fr = fetch_oracle(OR, ctx)
    assert fr.complete and fr.close_since == TODAY - timedelta(days=2)
    assert len(server.offsets) <= 4 and "stopped early" in " ".join(fr.notes)


def test_unsorted_list_is_read_in_full(rules):
    rules.max_age_days = 2
    server = FakeOracle([req(1), req(2, days_old=30), req(3), req(4, days_old=30), req(5)], page=1)
    ctx, _ = ctx_for(server, rules)
    fr = fetch_oracle(OR, ctx)
    assert len(fr.jobs) == 5 and fr.close_since is None


def test_end_to_end_description_is_loaded_and_job_is_kept(rules, store, monkeypatch):
    server = FakeOracle([req(1, title="Senior Data Engineer")])
    use_session(monkeypatch, FakeSession(server.routes()))
    res = pipeline.run([OR], rules, store, log=lambda m: None)
    assert res.outcomes[0].status == "ok" and len(res.rows) == 1 and server.details == ["1001"]
    assert res.rows[0].employment.lower().startswith("full")


def test_company_file_with_oracle_url_loads_without_error(tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("companies:\n  - name: JPM\n    url: https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/jobs\n")
    c = load_companies(f)[0]
    assert c.ats == "oracle" and c.site == "CX_1001" and not c.error
