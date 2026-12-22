from datetime import datetime, timezone

from openpyxl import load_workbook

from conftest import ROOT, use_session
from fakes import FakeResp, FakeSession, FakeWorkday, desc, wd_posting
from jobmon import pipeline
from jobmon.cli import main
from jobmon.config import Company
from jobmon.excel import write_workbook
from jobmon.store import Store

GH = Company("Example Bank", ats="greenhouse", slug="exbank", key="example-bank", h1b_history="Files H-1B petitions", h1b_note="per DOL data")


def esc(html):
    return html.replace("<", "&lt;").replace(">", "&gt;")


def gh_job(jid, title="Senior Data Engineer", loc="Austin, TX", required="5+ years of experience in data engineering",
           extra="", req=None, published="2026-12-20T09:00:00Z"):
    body = f"<p>{desc()}</p><p><strong>Requirements</strong></p><ul><li>{required}</li></ul><p>{extra}</p>"
    return {"id": jid, "title": title, "location": {"name": loc}, "absolute_url": f"https://boards/exbank/{jid}",
            "first_published": published, "requisition_id": req or f"REQ-{jid}", "content": esc(body)}


def serve(jobs):
    return FakeSession([(r"GET .*boards-api.greenhouse.io", lambda m, u, kw: FakeResp({"jobs": jobs}))])


def t(day, hour=9):
    return datetime(2026, 12, day, hour, 0, tzinfo=timezone.utc)


def do_run(companies, rules, store, monkeypatch, session, when):
    use_session(monkeypatch, session)
    return pipeline.run(companies, rules, store, log=lambda m: None, now=when)


# ---------------------------------------------- 3.3 deduplication ---
def test_two_requisitions_with_same_title_are_never_blended(rules, store, monkeypatch):
    """Example Bank, Senior Data Engineer: REQ-101 offers sponsorship, REQ-205 does not."""
    rules.sponsor_exclude = set()
    jobs = [gh_job(101, req="REQ-101", extra="Visa sponsorship is available for qualified candidates."),
            gh_job(205, req="REQ-205", extra="We are unable to sponsor work visas for this role.")]
    res = do_run([GH], rules, store, monkeypatch, serve(jobs), t(20))
    assert len(res.rows) == 2
    by_req = {r.req_ids[0]: r for r in res.rows}
    assert by_req["REQ-101"].sponsorship == "Sponsorship available" and by_req["REQ-101"].url.endswith("/101")
    assert by_req["REQ-205"].sponsorship == "No sponsorship" and by_req["REQ-205"].url.endswith("/205")
    assert all(r.similar_openings == 1 for r in res.rows)        # each tells you the other one exists


def test_different_experience_requirements_stay_separate(rules, store, monkeypatch):
    jobs = [gh_job(1, required="3+ years of experience in data engineering"),
            gh_job(2, required="6+ years of experience in data engineering")]
    res = do_run([GH], rules, store, monkeypatch, serve(jobs), t(20))
    assert sorted(r.experience for r in res.rows) == ["3+ years", "6+ years"]


def test_same_role_in_several_cities_merges_with_all_ids_kept(rules, store, monkeypatch):
    jobs = [gh_job(1, loc="Austin, TX", req="R-1"), gh_job(2, loc="Seattle, WA", req="R-2", published="2026-12-18T00:00:00Z"),
            gh_job(3, loc="London, UK", req="R-3")]
    res = do_run([GH], rules, store, monkeypatch, serve(jobs), t(20))
    assert len(res.rows) == 1
    row = res.rows[0]
    assert row.locations == ["Austin, TX", "Seattle, WA"]
    assert sorted(row.job_ids) == ["example-bank:greenhouse:1", "example-bank:greenhouse:2"]
    assert sorted(row.req_ids) == ["R-1", "R-2"] and len(row.all_urls) == 2
    assert row.posted.isoformat() == "2026-12-20" and row.similar_openings == 0
    # nothing was lost: both postings are still separate records in the database
    assert store.db.execute("SELECT COUNT(*) FROM jobs WHERE eval_status='match'").fetchone()[0] == 2


def test_postings_without_enough_text_to_compare_are_not_merged(rules, store, monkeypatch):
    short = lambda i, loc: {**gh_job(i, loc=loc), "content": esc("<p>Data engineer. 3+ years of experience.</p>")}
    res = do_run([GH], rules, store, monkeypatch, serve([short(1, "Austin, TX"), short(2, "Seattle, WA")]), t(20))
    assert len(res.rows) == 2


# ------------------------------------------------ 3.4 persistence ---
def test_failed_company_keeps_its_previous_jobs_flagged_carried_over(rules, store, monkeypatch):
    r1 = do_run([GH], rules, store, monkeypatch, serve([gh_job(1)]), t(20))
    assert [r.status for r in r1.rows] == ["New"]
    down = FakeSession([(r"GET .*", lambda m, u, kw: FakeResp({}, 500))])
    r2 = do_run([GH], rules, store, monkeypatch, down, t(21))
    assert r2.outcomes[0].status == "error"
    assert len(r2.rows) == 1 and r2.rows[0].status == "Carried over"        # used to vanish from the report
    assert r2.rows[0].last_checked == "2026-12-20" and r2.closed == []
    r3 = do_run([GH], rules, store, monkeypatch, serve([gh_job(1)]), t(21, 15))
    assert r3.rows[0].status == "Seen before"                                # recovered


def test_complete_list_closes_missing_jobs(rules, store, monkeypatch):
    do_run([GH], rules, store, monkeypatch, serve([gh_job(1), gh_job(2, title="Data Analyst", required="2+ years of experience")]), t(20))
    res = do_run([GH], rules, store, monkeypatch, serve([gh_job(1)]), t(21))
    assert [r.title for r in res.rows] == ["Senior Data Engineer"]
    assert [r.title for r in res.closed] == ["Data Analyst"] and res.closed[0].status == "Closed"
    assert res.outcomes[0].closed == 1


def test_incomplete_workday_list_never_closes_jobs(rules, store, monkeypatch):
    WD = Company("Acme", ats="workday", host="acme.wd1.myworkdayjobs.com", tenant="acme", site="Careers", key="acme")
    server = FakeWorkday([wd_posting(i) for i in range(60)])
    do_run([WD], rules, store, monkeypatch, FakeSession(server.routes()), t(20))
    server.list_calls, server.fail_list_at = 0, 3                            # next run: probe + page 1 OK, then 429
    res = do_run([WD], rules, store, monkeypatch, FakeSession(server.routes()), t(21))
    assert res.outcomes[0].status == "partial" and res.closed == []
    assert store.db.execute("SELECT COUNT(*) FROM jobs WHERE closed_at IS NOT NULL").fetchone()[0] == 0
    stale = store.db.execute("SELECT COUNT(*) FROM jobs WHERE closed_at IS NULL AND eval_status='match' AND last_seen < ?",
                             (store.run_start,)).fetchone()[0]
    assert stale == 40                                                       # the unread 40 are kept as they were, not lost


def test_early_stopped_workday_list_only_closes_jobs_inside_the_range_it_read(rules, store, monkeypatch):
    rules.max_age_days = 2
    WD = Company("Acme", ats="workday", host="acme.wd1.myworkdayjobs.com", tenant="acme", site="Careers", key="acme")
    fresh = [wd_posting(i, posted="Posted Today") for i in range(3)]
    old = [wd_posting(100 + i, posted="Posted 30+ Days Ago") for i in range(100)]
    server = FakeWorkday(fresh + old)
    do_run([WD], rules, store, monkeypatch, FakeSession(server.routes()), t(20))
    # fresh job 0 disappears; the old tail is beyond what the early stop reads
    server.postings = server.postings[1:]
    store.db.execute("UPDATE jobs SET posted='2026-11-01', eval_status='match' WHERE job_id LIKE '%R1100'")   # an old open job we know about
    store.db.commit()
    do_run([WD], rules, store, monkeypatch, FakeSession(server.routes()), t(21))
    closed_ids = {r[0] for r in store.db.execute("SELECT job_id FROM jobs WHERE closed_at IS NOT NULL")}
    assert any(j.endswith("R1000") for j in closed_ids)                       # inside the read range: closed
    assert not any(j.endswith("R1100") for j in closed_ids)                   # older than the range: left alone


def test_history_survives_closing_and_reopening_the_database(rules, monkeypatch, tmp_path):
    path = tmp_path / "data" / "hawk.db"
    s1 = Store(path)
    do_run([GH], rules, s1, monkeypatch, serve([gh_job(1)]), t(20))
    s1.close(vacuum=True)
    s2 = Store(path)
    res = do_run([GH], rules, s2, monkeypatch, serve([gh_job(1)]), t(21))
    assert res.rows[0].status == "Seen before" and res.rows[0].first_seen == "2026-12-20"
    s2.close()


def test_job_status_new_updated_seen_and_reposted(rules, store, monkeypatch):
    r1 = do_run([GH], rules, store, monkeypatch, serve([gh_job(1)]), t(20))
    assert r1.rows[0].status == "New"
    r2 = do_run([GH], rules, store, monkeypatch, serve([gh_job(1)]), t(21))
    assert r2.rows[0].status == "Seen before"
    edited = gh_job(1, title="Senior Data Engineer, Platform")
    r3 = do_run([GH], rules, store, monkeypatch, serve([edited]), t(22))
    assert r3.rows[0].status == "Updated"
    # the posting disappears, then the same role comes back under a new id
    do_run([GH], rules, store, monkeypatch, serve([gh_job(9, title="Data Analyst", required="2+ years of experience")]), t(23))
    r5 = do_run([GH], rules, store, monkeypatch,
                serve([gh_job(9, title="Data Analyst", required="2+ years of experience"),
                       gh_job(77, title="Senior Data Engineer, Platform")]), t(24))
    reposted = [r for r in r5.rows if r.job_ids == ["example-bank:greenhouse:77"]]
    assert reposted and reposted[0].status == "Reposted"


# ------------------------------------------------ sponsorship rule ---
def test_excluded_jobs_go_to_their_own_sheet_with_the_reason(rules, store, monkeypatch, tmp_path):
    rules.sponsor_exclude = {"No sponsorship", "US citizen / PR only"}
    jobs = [gh_job(1, title="Data Engineer", extra="We are unable to sponsor work visas."),
            gh_job(2, title="Data Steward", required="2+ years of experience in data governance", extra="Must be a U.S. citizen."),
            gh_job(3, title="Data Analyst", required="2+ years of experience", extra="We accept H-1B transfers.")]
    res = do_run([GH], rules, store, monkeypatch, serve(jobs), t(20))
    assert [r.title for r in res.rows] == ["Data Analyst"] and res.rows[0].sponsorship == "H-1B transfer supported"
    assert res.rows[0].sponsor_action == "High priority"
    assert sorted(r.title for r in res.excluded) == ["Data Engineer", "Data Steward"]
    assert res.outcomes[0].excluded == 2
    wb = load_workbook(write_workbook(tmp_path / "o.xlsx", res))
    assert wb.sheetnames == ["Jobs", "Excluded (sponsorship)", "Recently Closed", "Run Summary"]
    assert wb["Excluded (sponsorship)"].max_row == 3


def test_employer_history_is_a_separate_column_from_the_job_policy(rules, store, monkeypatch, tmp_path):
    res = do_run([GH], rules, store, monkeypatch, serve([gh_job(1, extra="We are unable to sponsor work visas.")]), t(20))
    row = res.rows[0]
    assert row.sponsorship == "No sponsorship" and row.employer_h1b == "Files H-1B petitions - per DOL data"
    ws = load_workbook(write_workbook(tmp_path / "o.xlsx", res))["Jobs"]
    head = [c.value for c in ws[1]]
    assert ws.cell(2, head.index("Sponsorship") + 1).value == "No sponsorship"
    assert ws.cell(2, head.index("Employer H-1B History") + 1).value.startswith("Files H-1B")


# ---------------------------------------------------- Excel + CLI ---
def test_workbook_columns_and_run_summary_metrics(rules, store, monkeypatch, tmp_path):
    res = do_run([GH], rules, store, monkeypatch, serve([gh_job(1)]), t(20))
    wb = load_workbook(write_workbook(tmp_path / "o.xlsx", res))
    head = [c.value for c in wb["Jobs"][1]]
    for col in ("Company", "Role", "Date Posted", "Location", "Experience Required", "Job Link", "Sponsorship", "Action",
                "Status", "Requisition(s)", "Job ID(s)", "First Seen", "Last Checked", "My Status", "Similar Openings"):
        assert col in head
    assert head[:6] == ["Company", "Role", "Date Posted", "Location", "Experience Required", "Job Link"]
    summary = [[c.value for c in row] for row in wb["Run Summary"].iter_rows()]
    hdr = next(r for r in summary if r and r[0] == "Company")
    assert {"Requests", "Retries", "HTTP 429", "Descriptions pending", "Last error seen"} <= set(hdr)


def _cli_setup(tmp_path, monkeypatch, jobs):
    cfg = tmp_path / "companies.yml"
    cfg.write_text("companies:\n  - {name: Example Bank, url: 'https://boards.greenhouse.io/exbank'}\n"
                   "  - {name: Other Co, url: 'https://boards.greenhouse.io/other'}\n")
    session = FakeSession([(r"boards/exbank/jobs|boards/exbank", lambda m, u, kw: FakeResp({"jobs": jobs})),
                           (r"boards/other", lambda m, u, kw: FakeResp({"jobs": [gh_job(50, title="Data Analyst", required="2+ years of experience")]}))])
    use_session(monkeypatch, session)
    return ["--companies", str(cfg), "--rules", str(ROOT / "rules.yml"), "--db", str(tmp_path / "h.db"),
            "--tracking", str(tmp_path / "tracking.csv")]


def test_only_flag_never_overwrites_the_full_workbook(monkeypatch, tmp_path, clock):
    base = _cli_setup(tmp_path, monkeypatch, [gh_job(1)])
    full = tmp_path / "output" / "jobs.xlsx"
    assert main(base + ["--output", str(full), "--max-age-days", "0"]) == 0
    before = load_workbook(full)["Jobs"].max_row
    assert before == 3                                                       # both companies
    assert main(base + ["--only", "example", "--output", str(tmp_path / "output" / "only.xlsx"), "--max-age-days", "0"]) == 0
    assert load_workbook(full)["Jobs"].max_row == before                     # untouched
    assert load_workbook(tmp_path / "output" / "only.xlsx")["Jobs"].max_row == 2
    # and without --output, --only targets jobs_partial.xlsx, not jobs.xlsx
    import jobmon.cli as cli
    captured = {}
    monkeypatch.setattr(cli, "write_workbook", lambda path, result: captured.setdefault("path", str(path)))
    assert main(base + ["--only", "example", "--max-age-days", "0"]) == 0
    assert captured["path"].endswith("jobs_partial.xlsx")


def test_tracking_csv_hides_rejected_and_labels_applied(monkeypatch, tmp_path, clock):
    base = _cli_setup(tmp_path, monkeypatch, [gh_job(1)])
    out = tmp_path / "o.xlsx"
    main(base + ["--output", str(out), "--max-age-days", "0"])
    (tmp_path / "tracking.csv").write_text(
        "job_id,status,note\nexample-bank:greenhouse:1,applied,sent resume\nother-co:greenhouse:50,rejected,no\nx:y:z,bogus,\n")
    main(base + ["--output", str(out), "--max-age-days", "0"])
    ws = load_workbook(out)["Jobs"]
    head = [c.value for c in ws[1]]
    assert ws.max_row == 2                                                   # rejected one is hidden
    assert ws.cell(2, head.index("My Status") + 1).value == "applied"
    summary = {r[0].value: r[1].value for r in load_workbook(out)["Run Summary"].iter_rows(max_row=7) if r[0].value}
    assert summary["Hidden because you marked them rejected / skip in tracking.csv"] == 1


def test_every_company_failing_still_writes_carried_over_results_and_exits_1(monkeypatch, tmp_path, clock):
    base = _cli_setup(tmp_path, monkeypatch, [gh_job(1)])
    out = tmp_path / "o.xlsx"
    assert main(base + ["--output", str(out), "--max-age-days", "0"]) == 0
    use_session(monkeypatch, FakeSession([(r".*", lambda m, u, kw: FakeResp({}, 500))]))
    assert main(base + ["--output", str(out), "--max-age-days", "0"]) == 1
    ws = load_workbook(out)["Jobs"]
    head = [c.value for c in ws[1]]
    assert ws.max_row == 3 and ws.cell(2, head.index("Status") + 1).value == "Carried over"


def test_check_mode_reports_requests_throttling_and_incomplete_lists(monkeypatch, tmp_path, clock, capsys):
    import jobmon.cli as cli
    WDX = FakeWorkday([wd_posting(i) for i in range(100)], fail_list_at=4)           # throttled part-way through
    session = FakeSession([(r"boards-api.greenhouse.io", lambda m, u, kw: FakeResp({"jobs": [gh_job(1)]})),
                           (r"/wday/", lambda m, u, kw: WDX._list(m, u, kw))])
    monkeypatch.setattr(cli, "make_session", lambda: session)
    cfg = tmp_path / "c.yml"
    cfg.write_text("companies:\n  - {name: Example Bank, url: 'https://boards.greenhouse.io/exbank'}\n"
                   "  - {name: Acme, url: 'https://acme.wd1.myworkdayjobs.com/Careers'}\n"
                   "  - {name: Weird, url: 'https://careers.example.com'}\n")
    code = main(["--companies", str(cfg), "--rules", str(ROOT / "rules.yml"), "--check"])
    out = capsys.readouterr().out
    assert code == 1                                                         # 'Weird' can't be detected
    assert "OK       Example Bank: greenhouse, 1 postings" in out
    assert "Acme: workday" in out and "INCOMPLETE" in out and "rate limited after" in out
    assert "FAIL     Weird" in out
