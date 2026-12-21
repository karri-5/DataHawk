from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .config import ConfigError, load_companies, load_rules
from .excel import write_workbook
from .fetchers import FETCHERS, make_session
from .pipeline import process_company, run

ROOT = Path(__file__).resolve().parent.parent


def _check(companies, rules) -> int:
    """Validates companies.yml: detects the platform and counts raw postings. No filtering."""
    bad = 0
    session = make_session()
    for c in companies:
        if not c.enabled:
            print(f"  -        {c.name}: disabled")
            continue
        if c.error:
            print(f"  FAIL     {c.name}: {c.error}")
            bad += 1
            continue
        try:
            n = len(FETCHERS[c.ats](c, session, rules))
            print(f"  OK       {c.name}: {c.ats}, {n} postings")
        except Exception as ex:                                # noqa: BLE001
            print(f"  FAIL     {c.name}: {c.ats} -> {type(ex).__name__}: {ex}")
            bad += 1
    print(f"\n{bad} problem(s)." if bad else "\nAll companies look good.")
    return 1 if bad else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="jobmon", description="US full-time data-job monitor -> Excel")
    p.add_argument("--companies", default=str(ROOT / "companies.yml"))
    p.add_argument("--rules", default=str(ROOT / "rules.yml"))
    p.add_argument("--output", default=str(ROOT / "output" / "jobs.xlsx"))
    p.add_argument("--only", help="run just companies whose name contains this text (case-insensitive)")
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

    rows, results = run(companies, rules)

    active = [r for r in results if r.company.enabled]
    for r in results:
        tag = {"ok": "ok", "partial": "partial", "error": "ERROR", "unsupported": "ERROR", "disabled": "skip"}[r.status]
        line = f"{r.company.name:<22} {tag:<8} read={r.fetched:<5} matches={r.kept:<4} {r.message}"
        print(("::warning::" if tag in ("ERROR", "partial") else "") + line)

    if active and all(r.status in ("error", "unsupported") for r in active):
        print("::error::every company failed - keeping the previous Excel file untouched")
        return 1

    out = write_workbook(args.output, rows, results)
    print(f"\nWrote {len(rows)} jobs to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
