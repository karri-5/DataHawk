"""SQLite persistence: what has been seen, when, and what happened to it.

Why it exists
  * A company that fails today keeps its previously found jobs in the report (flagged "Carried over").
  * Jobs get a history: New / Updated / Reposted / Seen before / Closed.
  * Workday and SmartRecruiters descriptions are cached, so unchanged postings cost no extra request.
  * Work that couldn't finish (rate limited, over budget) is remembered and picked up next run.
  * You can mark jobs applied / rejected / skip (tracking.csv) and they stay marked.

The database file is committed back to the repo by the workflow (see README), so it survives the
temporary GitHub runners. Only worker-free code touches it: fetching happens in threads, saving happens
in the main thread.
"""
from __future__ import annotations

import json
import sqlite3
import zlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

from .models import Evaluation, Job, Row
from .similarity import similarity
from .textutil import normalize_title

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS companies(
  company_key TEXT PRIMARY KEY, name TEXT, ats TEXT,
  last_attempt_at TEXT, last_success_at TEXT, last_status TEXT, last_message TEXT,
  consecutive_failures INTEGER DEFAULT 0, last_metrics TEXT);
CREATE TABLE IF NOT EXISTS jobs(
  job_id TEXT PRIMARY KEY, company_key TEXT, company TEXT, ats TEXT, native_id TEXT, req_id TEXT,
  title TEXT, title_norm TEXT, url TEXT, locations TEXT, posted TEXT, employment TEXT,
  fingerprint TEXT, desc_z BLOB, desc_fetched_at TEXT, desc_state TEXT,
  eval_status TEXT, drop_reason TEXT, exp_label TEXT,
  sponsor_label TEXT, sponsor_action TEXT, sponsor_note TEXT, sponsor_rank INTEGER,
  score INTEGER, matched TEXT, sig TEXT,
  first_seen TEXT, last_seen TEXT, last_changed TEXT, closed_at TEXT, reposted_of TEXT,
  user_status TEXT, user_note TEXT);
CREATE INDEX IF NOT EXISTS ix_jobs_company ON jobs(company_key);
CREATE TABLE IF NOT EXISTS runs(
  run_id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, finished_at TEXT, summary TEXT);
"""


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")      # fixed width: sorts as text


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Known:
    """What the database remembers about a job, handed to the (database-free) fetch worker."""
    job_id: str
    fingerprint: str
    desc_z: Optional[bytes]
    desc_fetched_at: str
    desc_state: str
    eval_status: str

    def description(self) -> Optional[str]:
        return zlib.decompress(self.desc_z).decode("utf-8") if self.desc_z else None


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=DELETE")          # one plain file: easy to commit
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
        self.db.commit()
        self.run_id: Optional[int] = None
        self.run_start = iso(now_utc())

    # ------------------------------------------------------------------ runs ---
    def start_run(self, when: Optional[datetime] = None) -> str:
        self.run_start = iso(when or now_utc())
        cur = self.db.execute("INSERT INTO runs(started_at) VALUES(?)", (self.run_start,))
        self.run_id = cur.lastrowid
        self.db.commit()
        return self.run_start

    def finish_run(self, summary: dict) -> None:
        if self.run_id is not None:
            self.db.execute("UPDATE runs SET finished_at=?, summary=? WHERE run_id=?",
                            (iso(now_utc()), json.dumps(summary), self.run_id))
            self.db.commit()

    # ----------------------------------------------------------- company state ---
    def company_states(self) -> dict[str, sqlite3.Row]:
        return {r["company_key"]: r for r in self.db.execute("SELECT * FROM companies")}

    def load_known(self, company_key: str) -> dict[str, Known]:
        out = {}
        for r in self.db.execute(
                "SELECT job_id, fingerprint, desc_z, desc_fetched_at, desc_state, eval_status FROM jobs "
                "WHERE company_key=? AND closed_at IS NULL", (company_key,)):
            out[r["job_id"]] = Known(r["job_id"], r["fingerprint"] or "", r["desc_z"], r["desc_fetched_at"] or "",
                                     r["desc_state"] or "", r["eval_status"] or "")
        return out

    # ------------------------------------------------------------ persistence ---
    def save_outcome(self, outcome) -> None:
        """Writes one company's results in a single transaction (all or nothing)."""
        now = self.run_start
        c = outcome.company
        with self.db:
            for job, ev in outcome.records:
                self._upsert(job, ev, now)
            closed = 0
            if outcome.seen_ids is not None:          # only a COMPLETE list may close jobs
                since = outcome.close_since.isoformat() if outcome.close_since else None
                open_jobs = list(self.db.execute(
                    "SELECT job_id, posted FROM jobs WHERE company_key=? AND closed_at IS NULL", (c.key,)))
                # an early-stopped list only proves absence for jobs posted inside the range it read
                gone = [r["job_id"] for r in open_jobs if r["job_id"] not in outcome.seen_ids
                        and (since is None or (r["posted"] and r["posted"] >= since))]
                self.db.executemany("UPDATE jobs SET closed_at=? WHERE job_id=?", [(now, j) for j in gone])
                closed = len(gone)
            outcome.closed = closed
            prev = self.db.execute("SELECT consecutive_failures FROM companies WHERE company_key=?",
                                   (c.key,)).fetchone()
            fails = (prev["consecutive_failures"] if prev else 0)
            failed = outcome.status in ("error",)
            fails = fails + 1 if failed else (0 if outcome.status in ("ok", "partial") else fails)
            self.db.execute(
                "INSERT INTO companies(company_key, name, ats, last_attempt_at, last_success_at, last_status, "
                "last_message, consecutive_failures, last_metrics) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(company_key) DO UPDATE SET name=excluded.name, ats=excluded.ats, "
                "last_attempt_at=excluded.last_attempt_at, "
                "last_success_at=CASE WHEN excluded.last_status IN ('ok') THEN excluded.last_attempt_at "
                "                    ELSE companies.last_success_at END, "
                "last_status=excluded.last_status, last_message=excluded.last_message, "
                "consecutive_failures=excluded.consecutive_failures, last_metrics=excluded.last_metrics",
                (c.key, c.name, c.ats, now, now if outcome.status == "ok" else None, outcome.status,
                 outcome.message, fails, json.dumps(outcome.metrics.as_dict() if outcome.metrics else {})))
            outcome.consecutive_failures = fails

    def _upsert(self, job: Job, ev: Evaluation, now: str) -> None:
        old = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job.job_id,)).fetchone()
        locs = json.dumps(ev.locations or job.locations)
        title_norm = normalize_title(job.title)

        desc_z, fetched = None, ""
        if job.needs_detail or job.detail_state in ("loaded", "cached"):     # only cached for platforms that need a request
            if job.description:
                desc_z = zlib.compress(job.description.encode("utf-8"), 6)
            if job.detail_state == "cached" and old is not None:
                fetched = old["desc_fetched_at"] or now
            elif job.detail_state == "loaded":
                fetched = now

        if old is None:
            first_seen, last_changed, reposted_of = now, now, self._find_repost(job, ev, title_norm)
            user_status, user_note = None, None
        else:
            first_seen, reposted_of = old["first_seen"], old["reposted_of"]
            user_status, user_note = old["user_status"], old["user_note"]
            changed = (old["eval_status"] != "pending"
                       and (old["title"] != job.title
                            or old["locations"] != locs
                            or (old["sig"] and ev.sig and similarity(old["sig"], ev.sig) < 0.9)))
            last_changed = now if changed else (old["last_changed"] or first_seen)

        self.db.execute(
            "INSERT OR REPLACE INTO jobs(job_id, company_key, company, ats, native_id, req_id, title, title_norm, "
            "url, locations, posted, employment, fingerprint, desc_z, desc_fetched_at, desc_state, eval_status, "
            "drop_reason, exp_label, sponsor_label, sponsor_action, sponsor_note, sponsor_rank, score, matched, sig, "
            "first_seen, last_seen, last_changed, closed_at, reposted_of, user_status, user_note) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?)",
            (job.job_id, job.company_key, job.company, job.ats, job.native_id, job.req_id, job.title, title_norm,
             job.url, locs, job.posted.isoformat() if job.posted else None, job.employment, job.fingerprint,
             desc_z, fetched, ev.desc_state or job.detail_state, ev.status, ev.reason, ev.exp_label,
             ev.sponsor_label, ev.sponsor_action, ev.sponsor_note, ev.sponsor_rank, ev.score, ev.matched, ev.sig,
             first_seen, now, last_changed, reposted_of, user_status, user_note))

    def _find_repost(self, job: Job, ev: Evaluation, title_norm: str) -> Optional[str]:
        """A new posting that looks like one that closed earlier is a repost, not a brand-new role."""
        if not ev.sig:
            return None
        for r in self.db.execute(
                "SELECT job_id, sig FROM jobs WHERE company_key=? AND title_norm=? AND closed_at IS NOT NULL AND sig!=''",
                (job.company_key, title_norm)):
            if similarity(r["sig"], ev.sig) >= 0.85:
                return r["job_id"]
        return None

    # --------------------------------------------------------------- tracking ---
    def apply_tracking(self, entries: dict[str, tuple[str, str]]) -> int:
        """tracking.csv is the source of truth for applied / rejected / skip / saved."""
        with self.db:
            self.db.execute("UPDATE jobs SET user_status=NULL, user_note=NULL")
            n = 0
            for job_id, (status, note) in entries.items():
                n += self.db.execute("UPDATE jobs SET user_status=?, user_note=? WHERE job_id=?",
                                     (status, note, job_id)).rowcount
        return n

    # -------------------------------------------------------------- reporting ---
    def report(self, company_keys: Iterable[str], today: date, max_age_days: int, include_unknown_date: bool,
               employer: dict[str, tuple[str, str]], closed_days: int = 7):
        """Returns (rows, excluded_rows, closed_rows) built from the database - so a company that
        failed or was skipped this run still shows what we last knew about it."""
        keys = list(company_keys)
        if not keys:
            return [], [], []
        marks = ",".join("?" * len(keys))
        rows, excluded, closed = [], [], []
        cutoff_closed = iso(datetime.fromisoformat(self.run_start.replace("Z", "+00:00")) - timedelta(days=closed_days))
        for r in self.db.execute(
                f"SELECT * FROM jobs WHERE company_key IN ({marks}) AND eval_status IN ('match','excluded') "
                f"AND (closed_at IS NULL OR closed_at >= ?)", (*keys, cutoff_closed)):
            posted = date.fromisoformat(r["posted"]) if r["posted"] else None
            if r["closed_at"] is None:
                if max_age_days > 0:
                    if posted is None and not include_unknown_date:
                        continue
                    if posted is not None and (today - posted).days > max_age_days:
                        continue
            row = self._row(r, employer.get(r["company_key"], ("", "")))
            if r["closed_at"] is not None:
                if r["eval_status"] == "match":
                    closed.append(row)
            elif r["eval_status"] == "match":
                rows.append(row)
            else:
                excluded.append(row)
        return rows, excluded, closed

    def _row(self, r: sqlite3.Row, employer: tuple[str, str]) -> Row:
        if r["closed_at"] is not None:
            status = "Closed"
        elif r["last_seen"] < self.run_start:
            status = "Carried over"
        elif r["reposted_of"]:
            status = "Reposted"
        elif r["first_seen"] >= self.run_start:
            status = "New"
        elif (r["last_changed"] or "") >= self.run_start:
            status = "Updated"
        else:
            status = "Seen before"
        h1b, note = employer
        return Row(
            company=r["company"], title=r["title"], posted=date.fromisoformat(r["posted"]) if r["posted"] else None,
            locations=json.loads(r["locations"] or "[]"), experience=r["exp_label"] or "", sponsorship=r["sponsor_label"] or "",
            sponsor_action=r["sponsor_action"] or "", sponsorship_note=r["sponsor_note"] or "",
            employment=r["employment"] or "Not specified", score=r["score"] or 0, matched=r["matched"] or "",
            url=r["url"] or "", all_urls=[r["url"] or ""], ats=r["ats"], job_ids=[r["job_id"]],
            req_ids=[r["req_id"]] if r["req_id"] else [], sponsorship_rank=r["sponsor_rank"] or 0, status=status,
            first_seen=(r["first_seen"] or "")[:10], last_checked=(r["last_seen"] or "")[:10],
            employer_h1b=(h1b + (f" - {note}" if note else "")).strip(" -"), my_status=r["user_status"] or "",
            sig=r["sig"] or "", title_norm=r["title_norm"] or normalize_title(r["title"]), company_key=r["company_key"])

    # ------------------------------------------------------------ housekeeping ---
    def prune(self, cache_ttl_days: int, prune_days: int) -> dict:
        now = datetime.fromisoformat(self.run_start.replace("Z", "+00:00"))
        with self.db:
            a = self.db.execute("UPDATE jobs SET desc_z=NULL WHERE desc_z IS NOT NULL AND last_seen < ?",
                                (iso(now - timedelta(days=cache_ttl_days * 2)),)).rowcount
            b = self.db.execute("DELETE FROM jobs WHERE (closed_at IS NOT NULL AND closed_at < ?) OR last_seen < ?",
                                (iso(now - timedelta(days=prune_days)), iso(now - timedelta(days=prune_days)))).rowcount
        return {"descriptions_dropped": a, "jobs_deleted": b}

    def close(self, vacuum: bool = False) -> None:
        self.db.commit()
        if vacuum and self.path != ":memory:":
            self.db.execute("VACUUM")
        self.db.close()
