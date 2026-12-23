from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

from .config import ConfigError, load_companies, load_rules
from .excel import write_workbook
from .fetchers import FETCHERS, Ctx, make_session
from .netutil import Gates, Metrics
from .pipeline import run
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
TRACK_STATUSES = {"applied", "rejected", "skip", "saved"}


def load_tracking(path: Path) -> dict[str, tuple[str, str]]:
    """tracking.csv: job_id,status,note  (status: applied | rejected | skip | saved)."""
    out: dict[str, tuple[str, str]] = {}
    if not path.exists():
        return out
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            job_id = (row.get("job_id") or "").strip()
            status = (row.get("status") or "").strip().lower()
            if job_id and not job_id.startswith("#"):
                if status not in TRACK_STATUSES:
                    print(f"::warning::tracking.csv: unknown status '{status}' for {job_id} "
                          f"(use one of {', '.join(sorted(TRACK_STATUSES))})")
                    continue
                out[job_id] = (status, (row.get("note") or "").strip())
    return out


def _check(companies, rules) -> int:
    """Validates companies.yml: detects the platform and counts raw postings. No filtering, no database."""
    bad = 0
    gates, session = Gates(rules.platform_limits), make_session()
    for c in companies:
        if not c.enabled:
            print(f"  -        {c.name}: disabled")
            continue
        if c.error:
            print(f"  FAIL     {c.name}: {c.error}")
            bad += 1
            continue
        m = Metrics()
        try:
            fr = FETCHERS[c.ats](c, Ctx(session, gates.get(c.ats, c.host), m, rules))
            tail = "" if fr.complete else f"  [INCOMPLETE: {'; '.join(fr.notes)}]"
            print(f"  OK       {c.name}: {c.ats}, {len(fr.jobs)} postings ({m.requests} requests, "
                  f"{m.rate_limited} throttled){tail}")
        except Exception as ex:                                # noqa: BLE001
            print(f"  FAIL     {c.name}: {c.ats} -> {type(ex).__name__}: {ex}  (last: {m.last_error or 'n/a'})")
            bad += 1
    print(f"\n{bad} problem(s)." if bad else "\nAll companies look good.")
    return 1 if bad else 0


def _step_summary(result) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## DataHawk run", "",
             f"**{len(result.rows)}** jobs - {len(result.excluded)} excluded for sponsorship - {len(result.closed)} recently closed", "",
             "| Company | Status | Read | Matches | Requests | 429s | Note |", "|---|---|---|---|---|---|---|"]
    for o in result.outcomes:
        lines.append(f"| {o.company.name} | {o.status} | {o.fetched} | {o.matches} | {o.metrics.requests} | "
                     f"{o.metrics.rate_limited} | {(o.message or o.metrics.last_error)[:120]} |")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="jobmon", description="DataHawk: US full-time data-job monitor -> Excel")
    p.add_argument("--companies", default=str(ROOT / "companies.yml"))
    p.add_argument("--rules", default=str(ROOT / "rules.yml"))
    p.add_argument("--output", default=None, help="Excel file to write (default output/jobs.xlsx)")
    p.add_argument("--db", default=str(ROOT / "data" / "datahawk.db"), help="SQLite history file")
    p.add_argument("--tracking", default=str(ROOT / "tracking.csv"), help="your applied/rejected/skip marks")
    p.add_argument("--only", help="run just companies whose name contains this text (case-insensitive); "
                                  "writes output/jobs_partial.xlsx so the full workbook is never overwritten")
    p.add_argument("--max-age-days", type=int, default=None,
                   help="override the freshness window in rules.yml (0 = no limit); "
                        "also read from the JOBMON_MAX_AGE_DAYS environment variable")
    p.add_argument("--check", action="store_true", help="validate companies.yml and count postings, then exit")
    args = p.parse_args(argv)

    try:
        companies = load_companies(args.companies)
        rules = load_rules(args.rules)
    except (ConfigError, OSError, ValueError) as ex:
        print(f"::error::{ex}")
        return 2
    override = args.max_age_days
    if override is None and os.environ.get("JOBMON_MAX_AGE_DAYS", "").strip().isdigit():
        override = int(os.environ["JOBMON_MAX_AGE_DAYS"].strip())
    if override is not None:
        rules.max_age_days = max(0, override)
        print(f"Freshness window overridden: {'no limit' if rules.max_age_days == 0 else str(rules.max_age_days) + ' days'}")
    if args.only:
        companies = [c for c in companies if args.only.lower() in c.name.lower()]
    if not companies:
        print("::error::no companies to run (is companies.yml empty?)")
        return 2

    if args.check:
        return _check(companies, rules)

    output = args.output or str(ROOT / "output" / ("jobs_partial.xlsx" if args.only else "jobs.xlsx"))
    store = Store(args.db)
    try:
        n = store.apply_tracking(load_tracking(Path(args.tracking)))
        if n:
            print(f"tracking.csv: {n} job(s) marked")
        result = run(companies, rules, store)

        for o in result.outcomes:
            tag = {"ok": "ok", "partial": "PARTIAL", "error": "ERROR", "unsupported": "ERROR",
                   "deferred": "deferred", "disabled": "skip"}[o.status]
            line = (f"{o.company.name:<22} {tag:<9} read={o.fetched:<5} matches={o.matches:<4} "
                    f"req={o.metrics.requests:<4} 429s={o.metrics.rate_limited:<3} {o.message}")
            print(("::warning::" if tag in ("ERROR", "PARTIAL") else "") + line)

        out = write_workbook(output, result)
        print(f"\nWrote {len(result.rows)} jobs ({len(result.excluded)} excluded, {len(result.closed)} recently closed) to {out}")
        _step_summary(result)

        pruned = store.prune(rules.cache_ttl_days, rules.prune_days)
        store.finish_run({"companies": len(result.outcomes), "jobs": len(result.rows), **pruned})
        active = [o for o in result.outcomes if o.status not in ("disabled", "unsupported")]
        if active and all(o.status in ("error", "deferred") for o in active):
            print("::error::every company failed or was deferred - the workbook only shows carried-over results")
            return 1
        return 0
    finally:
        store.close(vacuum=True)


if __name__ == "__main__":
    sys.exit(main())
