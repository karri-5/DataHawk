from __future__ import annotations
import argparse
from pathlib import Path
import sqlite3

from .config import ConfigError, load_companies, load_rules, load_profile
from .dates import utcnow
from .excel import write_workbook
from .fetchers import FETCHERS, make_session
from .pipeline import run
from .state import StateStore

ROOT = Path(__file__).resolve().parent.parent


def _check(companies, rules):
    bad = 0
    session = make_session()
    try:
        for c in companies:
            if not c.enabled:
                print(f"  -       {c.name}: disabled")
                continue
            if c.error:
                print(f"  FAIL    {c.name}: {c.error}")
                bad += 1
                continue
            try:
                batch = FETCHERS[c.ats](c,session,rules)
                notes = getattr(batch,"notes",[])
                print(f"  {'PARTIAL' if notes else 'OK':7} {c.name}: {c.ats}, {len(batch)} postings {'; '.join(notes)}")
                bad += bool(notes)
            except Exception as ex:
                print(f"  FAIL    {c.name}: {c.ats} -> {type(ex).__name__}: {ex}")
                bad += 1
    finally:
        if hasattr(session,"close"):
            session.close()
    return 1 if bad else 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="jobmon", description="Stateful US data-job monitor")
    p.add_argument("--companies",default=str(ROOT/"companies.yml"))
    p.add_argument("--rules",default=str(ROOT/"rules.yml"))
    p.add_argument("--profile",default=str(ROOT/"profile.yml"))
    p.add_argument("--output",default=str(ROOT/"output"/"jobs.xlsx"))
    p.add_argument("--state",default=str(ROOT/"state"/"datahawk.sqlite3"))
    p.add_argument("--only",help="refresh matching companies; report retains all enabled companies from state")
    p.add_argument("--check",action="store_true",help="check endpoints without modifying state")
    p.add_argument("--report-only",action="store_true",help="regenerate from stored records without HTTP")
    p.add_argument("--application",nargs=2,metavar=("JOB_KEY","STATUS"),help="track an application: saved/applied/interview/rejected/offer/withdrawn")
    p.add_argument("--notes",default="",help="optional private application notes")
    args=p.parse_args(argv)
    try:
        all_companies=load_companies(args.companies)
        rules=load_rules(args.rules)
        rules.profile=load_profile(args.profile)
        rules.max_years=rules.profile.get("experience_years",rules.max_years)
        if rules.max_years < rules.min_years:
            raise ConfigError("profile experience_years is below experience.min_years")
        rules.now=utcnow()
    except (ConfigError,OSError,ValueError) as ex:
        print(f"::error::{ex}")
        return 2
    companies=[c for c in all_companies if not args.only or args.only.casefold() in c.name.casefold()]
    if not companies:
        print("::error::no companies selected")
        return 2
    if args.check:
        return _check(companies,rules)
    try:
        with StateStore(args.state) as state:
            if args.application:
                key,status=args.application
                if status not in ("saved","applied","interview","rejected","offer","withdrawn"):
                    print("::error::unknown application status")
                    return 2
                state.set_application(key,status,rules.now,args.notes)
                results=[]
            elif args.report_only:
                results=[]
            else:
                _,results=run(companies,rules,state=state)
            for r in results:
                prefix="::warning::" if r.status in ("error","unsupported","partial") else ""
                print(f"{prefix}{r.company.name:<22} {r.status:<12} read={r.fetched:<5} matches={r.kept:<4} {r.message}")
            # State is already committed even on failure, so the report consistently
            # re-evaluates stale observations and excludes expired/restricted results.
            active=[r for r in results if r.company.enabled]
            rows=state.report(all_companies,rules)
            out=write_workbook(args.output,rows,results,state.application_statuses(),rules.now)
            print(f"Wrote {len(rows)} recent/review jobs to {out}; state: {args.state}")
            if active and all(r.status in ("error","unsupported") for r in active):
                print("::error::every selected company failed; report only contains eligible stored observations")
                return 1
            return 0
    except (sqlite3.Error,OSError,ValueError) as ex:
        print(f"::error::{ex}")
        return 2


if __name__=="__main__":
    raise SystemExit(main())
