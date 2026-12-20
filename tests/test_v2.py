from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

import pytest
from openpyxl import load_workbook

from jobmon.config import Company, load_rules, load_profile, detect_ats, ConfigError
from jobmon.dates import apply_publication, recent_status
from jobmon.models import Job
from jobmon.filters import detect_sponsorship, check_experience, title_excluded, title_is_candidate
from jobmon.locations import classify, evaluate_locations
from jobmon import pipeline, fetchers
from jobmon.fetchers import FetchBatch
from jobmon.state import StateStore
from jobmon.excel import write_workbook
from jobmon.cli import main

ROOT=Path(__file__).resolve().parents[1]
NOW=datetime(2026,12,20,19,0,tzinfo=timezone.utc)
BANK=Company("Bank",ats="greenhouse",slug="bank",company_id="bank",industry="banking")

@pytest.fixture
def rules():
    r=load_rules(ROOT/"rules.yml")
    r.profile=load_profile(ROOT/"profile.yml")
    r.now=NOW
    r.detail_delay=r.workday_delay=0
    r.max_retry_wait=0
    return r

def job(id="1", **kw):
    d=dict(company="Bank",ats="greenhouse",title="Senior Data Engineer",url=f"https://example.com/jobs/{id}",
           locations=["Phoenix, AZ"],company_id="bank",source_id=id,published_at=NOW-timedelta(hours=1),
           posted=NOW.date(),date_precision="exact",date_source="test.published",employment="Full time",
           description="Required qualifications:\n• 5 years of experience in Python, Spark, SQL and Databricks.",
           detail_status="loaded",detail_fetched_at=NOW,first_seen_at=NOW,last_seen_at=NOW)
    d.update(kw)
    return Job(**d)

def test_rolling_window(rules):
    j=job(published_at=NOW-timedelta(hours=48))
    assert recent_status(j,rules,NOW)=="recent"
    j.published_at-=timedelta(seconds=1)
    assert recent_status(j,rules,NOW)=="old"
    j.published_at=NOW+timedelta(seconds=1)
    assert recent_status(j,rules,NOW)=="future"

def test_date_only_and_unknown(rules):
    j=job(published_at=None,posted=date(2026,12,18),date_precision="date_only")
    assert recent_status(j,rules,NOW)=="review"
    j.posted=date(2026,12,19)
    assert recent_status(j,rules,NOW)=="approximate"
    j.posted=None
    assert recent_status(j,rules,NOW)=="review"
    j.first_seen_at=NOW-timedelta(days=3)
    assert recent_status(j,rules,NOW)=="unknown"

def test_publish_timezone(rules):
    j=job(published_at=None,posted=None)
    apply_publication(j,"2026-12-20T03:00:00Z","test",rules.timezone)
    assert j.posted==date(2026,12,19) and j.published_at.tzinfo is not None

def test_greenhouse_updated_is_not_published(rules):
    class Resp:
        status_code=200
        def raise_for_status(self): pass
        def json(self): return {"jobs":[{"id":77,"title":"Data Engineer","absolute_url":"https://example.com/77","updated_at":"2026-12-20T12:00:00Z","content":"SQL ETL"}]}
    class Session:
        def get(self,*a,**k): return Resp()
    j=fetchers.fetch_greenhouse(BANK,Session(),rules)[0]
    assert j.posted is None and j.published_at is None and j.updated_at is not None
    assert j.source_id=="77"

@pytest.mark.parametrize("desc",["We are unable to sponsor work visas.","Visa sponsorship is unavailable.","U.S. citizenship is required."])
def test_explicit_restrictions_removed(rules,desc):
    row,why=pipeline.evaluate_job(job(description=desc),rules,BANK)
    assert row is None and "sponsorship restriction" in why

def test_unknown_and_clearance_are_kept(rules):
    row,_=pipeline.evaluate_job(job(),rules,BANK)
    assert row.sponsorship=="Not mentioned"
    assert detect_sponsorship("Active Secret clearance required.",rules).label=="Eligibility review"

def test_unavailable_detail_is_review_and_not_false_unknown(rules):
    row,_=pipeline.evaluate_job(job(description=None,detail_status="failed"),rules,BANK)
    assert row.sponsorship=="Description unavailable" and row.review_reason
    row,_=pipeline.evaluate_job(job(description=None,detail_status="failed",previous_restriction="No sponsorship"),rules,BANK)
    assert row is None

def test_vp_and_platform_role(rules):
    for title in ["Vice President, Data Engineer","AVP, Cloud Platform Engineer","Machine Learning Engineer","DataOps","Metadata"]:
        assert not title_excluded(title,rules)
        assert title_is_candidate(title,rules)
        row,_=pipeline.evaluate_job(job(title=title),rules,BANK)
        assert row
    for title in ["Business Development Representative – Data Foundation","Data Entry Specialist","Senior Product Manager, Data Platform"]:
        assert pipeline.evaluate_job(job(title=title),rules,BANK)[0] is None

def test_education_alternatives(rules):
    e=check_experience("Required qualifications:\n• 8 years with a bachelor's degree or 5 years with a master's degree.",rules)
    assert e.status=="ok" and e.fit=="Conditional fit" and "8+" in e.label and "5+" in e.label

@pytest.mark.parametrize(("loc","verdict"),[("Vancouver, WA","us"),("Dublin, OH","us"),("London, KY","us"),
    ("Remote - Latin America","non_us"),("Remote - South America","non_us"),("Remote - North America","unknown"),
    ("Georgia (country)","non_us"),("Toronto, CA","non_us"),("Cambridge, MA","us")])
def test_location_cases(loc,verdict):
    assert classify(loc)==verdict

def test_country_hint_blocks_ambiguous_city():
    assert not evaluate_locations(["Cambridge"],"non-US",True)[0]

def test_identity_and_same_req_merge(rules):
    a,b=job("A"),job("B",locations=["Seattle, WA"])
    rows=[pipeline.evaluate_job(j,rules,BANK)[0] for j in (a,b)]
    assert len(pipeline.merge_rows(rows))==2
    same=replace(a,url="https://example.com/other-location",locations=["Seattle, WA"])
    grouped=pipeline._consolidate([a,same],rules)
    assert len(grouped)==1 and len(grouped[0].all_urls)==2 and len(grouped[0].locations)==2

def test_restrictive_variant(rules):
    a=job("A")
    b=replace(a,url="https://example.com/other",description="Visa sponsorship is unavailable.")
    assert pipeline.evaluate_job(pipeline._consolidate([a,b],rules)[0],rules,BANK)[0] is None

def test_state_reopen_failed_run_and_sponsor_change(rules,tmp_path):
    path=tmp_path/"state.sqlite3"
    with StateStore(path) as st:
        st.record_run([pipeline.CompanyResult(BANK,jobs=[job()],full_board=True)],NOW)
    with StateStore(path) as st:
        rules.now=NOW+timedelta(hours=1)
        st.record_run([pipeline.CompanyResult(BANK,status="error")],rules.now)
        rows=st.report([BANK],rules)
        assert len(rows)==1 and rows[0].availability=="not_rechecked"
        assert rows[0].first_seen_at==NOW
        j=job(description="We cannot sponsor visas.",last_seen_at=rules.now)
        st.record_run([pipeline.CompanyResult(BANK,jobs=[j],full_board=True)],rules.now)
        assert st.report([BANK],rules)==[]

def test_state_full_board_missing_not_reported(rules,tmp_path):
    with StateStore(tmp_path/"db") as st:
        st.record_run([pipeline.CompanyResult(BANK,jobs=[job()],full_board=True)],NOW)
        st.record_run([pipeline.CompanyResult(BANK,full_board=True)],NOW+timedelta(hours=1))
        assert not st.report([BANK],rules)
        assert st.jobs_for(BANK)[job().key].availability=="not_observed_full_board"

def test_cached_details(rules):
    c=Company("Bank",ats="workday",company_id="bank",host="bank.wd1.myworkdayjobs.com",tenant="bank",site="Careers")
    new=job(ats="workday",description=None,detail_status="pending",detail_ref={"path":"/job/a"})
    old=replace(new,description="5 years of experience building data pipelines.",detail_status="loaded",
                detail_fetched_at=NOW-timedelta(hours=1),listing_fingerprint=pipeline.fingerprint(new))
    with patch.dict(pipeline.FETCHERS,{"workday":lambda *a:FetchBatch([new],full_board=False)}), patch.object(pipeline,"load_detail") as detail:
        res=pipeline.process_company(c,rules,print,{old.key:old})
    assert res.cache_hits==1 and not detail.called and res.rows[0].detail_status=="cached"

class Response:
    def __init__(self,data,status=200,headers=None): self.data=data;self.status_code=status;self.headers=headers or {}
    def json(self): return self.data
    def raise_for_status(self): pass

def test_rate_limit_partial_not_ok(rules):
    c=Company("Bank",ats="workday",company_id="bank",host="bank.wd1.myworkdayjobs.com",tenant="bank",site="Careers")
    rules.workday_terms=["one","two"]
    class Session:
        def post(self,url,json,timeout):
            if json["searchText"]=="two": return Response({},429,{"Retry-After":"120"})
            return Response({"total":1,"jobPostings":[{"externalPath":"/job/X/Cook_R1","title":"Cook","postedOn":"Posted Today","locationsText":"Phoenix, AZ"}]})
    with patch.object(pipeline,"make_session",return_value=Session()):
        res=pipeline.process_company(c,rules,print)
    assert res.status=="partial" and "interrupted" in res.message and res.fetched==1

def test_workday_cap_and_resume(rules):
    c=Company("Bank",ats="workday",host="bank.wd1.myworkdayjobs.com",tenant="bank",site="Careers")
    rules.workday_terms=["data"]; rules.workday_max_jobs=40
    offsets=[]
    class Session:
        def post(self,url,json,timeout):
            if not json["searchText"]: return Response({"facets":[]})
            start=json["offset"]; offsets.append(start)
            return Response({"total":100,"jobPostings":[{"externalPath":f"/job/x/data_R{i}","title":"Data Engineer","postedOn":"Posted Today"} for i in range(start,min(100,start+json["limit"]))]})
    batch=fetchers.fetch_workday(c,Session(),rules)
    assert batch.notes and batch.next_search_offsets["data"]==40
    offsets.clear()
    next_batch=fetchers.fetch_workday(c,Session(),rules,search_offsets=batch.next_search_offsets)
    assert offsets==[0,40] and next_batch.next_search_offsets["data"]==60

def test_workbook_excludes_restrictions_and_escapes_formula(rules,tmp_path):
    good=pipeline.evaluate_job(job(title="=1+1 Data Engineer"),rules,BANK)[0]
    restricted=replace(good,sponsorship="No sponsorship",job_key="other")
    review=pipeline.evaluate_job(job("review",description=None,detail_status="failed"),rules,BANK)[0]
    path=write_workbook(tmp_path/"jobs.xlsx",[good,restricted,review],[],now=NOW)
    w=load_workbook(path)
    assert w["Jobs"].max_row==2 and w["Jobs"]["B2"].data_type=="s"
    assert w["Date & Detail Review"].max_row==2
    for sheet in (w["Jobs"],w["Top Matches"],w["Date & Detail Review"]):
        assert all(row[5]!="No sponsorship" for row in list(sheet.values)[1:])

def test_fake_domain_rejected():
    with pytest.raises(ConfigError):
        detect_ats("https://fakegreenhouse.io/foo")

def test_only_refresh_preserves_other_companies(rules,tmp_path,monkeypatch):
    cfg=tmp_path/"companies.yml"
    cfg.write_text("companies:\n  - {name: Bank, id: bank, ats: greenhouse, slug: bank}\n  - {name: PaymentCo, id: paymentco, ats: greenhouse, slug: paymentco}\n")
    output=tmp_path/"jobs.xlsx"; db=tmp_path/"state.db"
    monkeypatch.setattr("jobmon.cli.utcnow",lambda:NOW)
    def board(c,s,r):
        return FetchBatch([job(company=c.name,company_id=c.company_id,source_id="req",url=f"https://example.com/{c.slug}/req")])
    monkeypatch.setitem(pipeline.FETCHERS,"greenhouse",board)
    base=["--companies",str(cfg),"--state",str(db),"--output",str(output)]
    assert main(base)==0
    assert main(base+["--only","Bank"])==0
    w=load_workbook(output)
    assert {r[0] for r in list(w["Jobs"].values)[1:]}=={"Bank","PaymentCo"}
    assert w["Run Summary"]["A6"].value=="Bank"


def test_explicit_sponsor_and_negative_context(rules):
    assert detect_sponsorship("Only U.S. citizens are eligible.",rules).label=="US citizen / PR only"
    assert detect_sponsorship("U.S. citizenship is not required.",rules).label=="Not mentioned"
    assert detect_sponsorship("We do not sponsor conference events.",rules).label=="Not mentioned"
    assert detect_sponsorship("Visa sponsorship is unavailable.",rules).label=="No sponsorship"
    assert detect_sponsorship("We support H-1B transfers.",rules).label=="H-1B transfer mentioned"


def test_decimal_experience(rules):
    assert check_experience("Required:\n• 1.5 years of experience with SQL.",rules).label=="1.5+ years"


def test_workday_cursor_persists(rules,tmp_path):
    c=Company("Bank",ats="workday",company_id="bank")
    with StateStore(tmp_path/"db") as st:
        st.record_run([pipeline.CompanyResult(c, status="partial",next_search_index=2,next_search_offsets={"data":40})],NOW)
    with StateStore(tmp_path/"db") as st:
        assert st.search_index(c)==2 and st.search_offsets(c)=={"data":40}


def test_revision_history_ignores_repeated_observations(rules,tmp_path):
    with StateStore(tmp_path/"db") as st:
        j=job()
        st.record_run([pipeline.CompanyResult(BANK,jobs=[j])],NOW)
        st.record_run([pipeline.CompanyResult(BANK,jobs=[replace(j,last_seen_at=NOW+timedelta(hours=1))])],NOW+timedelta(hours=1))
        assert st.db.execute("SELECT count(*) FROM job_versions").fetchone()[0]==1
        st.record_run([pipeline.CompanyResult(BANK,jobs=[replace(j,description="Updated requirements")])],NOW+timedelta(hours=2))
        assert st.db.execute("SELECT count(*) FROM job_versions").fetchone()[0]==2
