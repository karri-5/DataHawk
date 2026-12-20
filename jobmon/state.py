"""SQLite state store. Writers run only on the coordinating thread."""
from __future__ import annotations
from dataclasses import asdict
from datetime import date, datetime, timedelta
import json
import hashlib
from pathlib import Path
import sqlite3
from uuid import uuid4

from .models import Job
from .pipeline import evaluate_job, merge_rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  job_key TEXT PRIMARY KEY, company_id TEXT NOT NULL, payload TEXT NOT NULL,
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, availability TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_company ON jobs(company_id);
CREATE TABLE IF NOT EXISTS job_versions(
  version_id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT NOT NULL REFERENCES jobs(job_key),
  changed_at TEXT NOT NULL, content_hash TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS job_versions_key ON job_versions(job_key,version_id);
CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS company_runs(
  run_id TEXT NOT NULL REFERENCES runs(run_id), company_id TEXT NOT NULL,
  name TEXT NOT NULL, status TEXT NOT NULL, fetched INTEGER NOT NULL, kept INTEGER NOT NULL,
  notes TEXT NOT NULL, dropped TEXT NOT NULL, cache_hits INTEGER NOT NULL,
  PRIMARY KEY(run_id, company_id)
);
CREATE TABLE IF NOT EXISTS company_state(
  company_id TEXT PRIMARY KEY, search_index INTEGER NOT NULL DEFAULT 0,
  last_status TEXT NOT NULL, last_run_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workday_progress(company_id TEXT PRIMARY KEY, offsets TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS applications(
  job_key TEXT PRIMARY KEY REFERENCES jobs(job_key), status TEXT NOT NULL,
  updated_at TEXT NOT NULL, notes TEXT NOT NULL DEFAULT ''
);
"""

def _key(company):
    return company.company_id or company.name.casefold()


def _dump(job):
    return json.dumps(asdict(job), default=lambda x: x.isoformat(), ensure_ascii=False)


def _content_hash(job):
    # Track substantive changes, not observations or cache bookkeeping.
    p = {k: v for k, v in asdict(job).items()
         if k not in {"first_seen_at","last_seen_at","availability","detail_fetched_at",
                      "detail_status","detail_ref","listing_fingerprint","previous_restriction"}}
    return hashlib.sha256(json.dumps(p,default=str,sort_keys=True).encode()).hexdigest()


def _load(raw):
    p = json.loads(raw)
    if p.get("posted"):
        p["posted"] = date.fromisoformat(p["posted"])
    for f in ("published_at", "updated_at", "created_at", "first_seen_at", "last_seen_at", "detail_fetched_at"):
        if p.get(f):
            p[f] = datetime.fromisoformat(p[f])
    return Job(**p)


class StateStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def jobs_for(self, company):
        out = {}
        for r in self.db.execute("SELECT job_key,payload,availability FROM jobs WHERE company_id=?", (_key(company),)):
            job = _load(r["payload"])
            job.availability = r["availability"]
            out[r["job_key"]] = job
        return out

    def search_index(self, company):
        r = self.db.execute("SELECT search_index FROM company_state WHERE company_id=?", (_key(company),)).fetchone()
        return r[0] if r else 0

    def search_offsets(self, company):
        r = self.db.execute("SELECT offsets FROM workday_progress WHERE company_id=?", (_key(company),)).fetchone()
        return json.loads(r[0]) if r else {}

    def record_run(self, results, now):
        run_id = uuid4().hex
        at = now.isoformat()
        with self.db:
            self.db.execute("INSERT INTO runs VALUES(?,?)", (run_id,at))
            for r in results:
                c = _key(r.company)
                self.db.execute("INSERT INTO company_runs VALUES(?,?,?,?,?,?,?,?,?)",
                                (run_id,c,r.company.name,r.status,r.fetched,r.kept,r.message,json.dumps(r.dropped),r.cache_hits))
                idx = r.next_search_index if r.next_search_index is not None else self.search_index(r.company)
                self.db.execute("INSERT INTO company_state VALUES(?,?,?,?) ON CONFLICT(company_id) DO UPDATE SET search_index=excluded.search_index,last_status=excluded.last_status,last_run_at=excluded.last_run_at", (c,idx,r.status,at))
                if r.next_search_offsets is not None:
                    self.db.execute("INSERT INTO workday_progress VALUES(?,?) ON CONFLICT(company_id) DO UPDATE SET offsets=excluded.offsets",(c,json.dumps(r.next_search_offsets)))
                if r.status == "disabled":
                    continue
                # Missing records are NOT proven closed on a scoped or failed run.
                mark = "not_observed_full_board" if r.status == "ok" and r.full_board else "not_rechecked"
                self.db.execute("UPDATE jobs SET availability=? WHERE company_id=? AND availability!='not_observed_full_board'", (mark,c))
                for j in r.jobs:
                    prior = self.db.execute("SELECT first_seen_at FROM jobs WHERE job_key=?", (j.key,)).fetchone()
                    first = datetime.fromisoformat(prior[0]) if prior else j.first_seen_at or now
                    j.first_seen_at = first
                    last = j.last_seen_at or now
                    self.db.execute("""INSERT INTO jobs VALUES(?,?,?,?,?,?)
                        ON CONFLICT(job_key) DO UPDATE SET payload=excluded.payload,last_seen_at=excluded.last_seen_at,availability=excluded.availability""",
                                    (j.key,c,_dump(j),first.isoformat(),last.isoformat(),j.availability))
                    digest = _content_hash(j)
                    latest = self.db.execute("SELECT content_hash FROM job_versions WHERE job_key=? ORDER BY version_id DESC LIMIT 1",(j.key,)).fetchone()
                    if not latest or latest[0] != digest:
                        self.db.execute("INSERT INTO job_versions(job_key,changed_at,content_hash,payload) VALUES(?,?,?,?)",(j.key,at,digest,_dump(j)))
        return run_id

    def report(self, companies, rules):
        rows = []
        now = rules.now
        for c in companies:
            if not c.enabled:
                continue
            for job in self.jobs_for(c).values():
                if job.availability == "not_observed_full_board":
                    continue
                if job.last_seen_at and now - job.last_seen_at > timedelta(days=rules.max_unseen_days):
                    continue
                if job.availability=="observed" and job.last_seen_at and job.last_seen_at < now:
                    job.availability="not_rechecked"
                row, _ = evaluate_job(job, rules, c)
                if row:
                    rows.append(row)
        return merge_rows(rows)

    def set_application(self, job_key, status, now, notes=""):
        with self.db:
            self.db.execute("""INSERT INTO applications VALUES(?,?,?,?)
             ON CONFLICT(job_key) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at,notes=excluded.notes""",
                            (job_key,status,now.isoformat(),notes))

    def application_statuses(self):
        return {r["job_key"]: (r["status"],r["updated_at"],r["notes"]) for r in self.db.execute("SELECT * FROM applications")}
