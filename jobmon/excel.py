from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import Row
from .pipeline import CompanyResult

HEADERS = [
    ("Company", 20), ("Role", 46), ("Date Posted", 13), ("Location", 38), ("Experience Required", 26),
    ("Sponsorship", 25), ("Sponsorship Note", 55), ("Employment Type", 19), ("Relevance Score", 12),
    ("Matched Keywords", 40), ("# Locations", 10), ("Job Link", 65), ("All Job Links", 45), ("Source", 14),
    ("Candidate Match (0-100)", 17), ("Role Family", 26), ("Matched Skills", 42), ("Experience Fit", 22),
    ("Location Fit", 22), ("Published At (UTC)", 26), ("Updated At (UTC)", 26), ("Created At (UTC)", 26), ("Date Source", 30),
    ("Date Confidence", 20), ("First Seen (UTC)", 26), ("Last Seen (UTC)", 26), ("Observation Status", 27),
    ("Description Status", 23), ("Requisition ID", 30), ("Job Key", 60), ("Review Reason", 52),
    ("Application Status", 20), ("Application Updated (UTC)", 26), ("Application Notes", 42),
]
_RED = PatternFill("solid", fgColor="F8D7DA")
_AMBER = PatternFill("solid", fgColor="FFE8CC")
_GREEN = PatternFill("solid", fgColor="D4EDDA")
_HEAD = PatternFill("solid", fgColor="1F3864")


def _stamp(t):
    return t.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if t else ""


def _safe_append(ws, values):
    # Treat all feed-provided strings as literal text (including strings starting with "=").
    ws.append(values)
    for c in ws[ws.max_row]:
        if c.data_type == "f":
            c.data_type = "s"


def _http_url(url):
    try:
        u = urlsplit(url)
        return u.scheme in ("https","http") and bool(u.hostname) and not u.username and not u.password
    except ValueError:
        return False


def _headers(ws):
    _safe_append(ws, [h for h, _ in HEADERS])
    for i, (_, width) in enumerate(HEADERS, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
        c = ws.cell(1,i)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = _HEAD
        c.alignment = Alignment(vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 32
    ws.freeze_panes = "C2"


def _add_rows(ws, rows, applications):
    _headers(ws)
    for r in rows:
        app = applications.get(r.job_key, ("Not applied","",""))
        locs = "; ".join(r.locations) or "Location unspecified"
        _safe_append(ws, [
            r.company, r.title, r.posted, locs, r.experience, r.sponsorship, r.sponsorship_note,
            r.employment, r.score, r.matched, len(r.locations), r.url, "\n".join(r.all_urls) if len(r.all_urls)>1 else "",
            r.ats, r.candidate_score, r.role_family, r.matched_skills, r.experience_fit, r.location_fit,
            _stamp(r.published_at), _stamp(r.updated_at), _stamp(r.created_at), r.date_source, r.date_confidence, _stamp(r.first_seen_at),
            _stamp(r.last_seen_at), r.availability, r.detail_status, r.source_id, r.job_key, r.review_reason, *app])
        n = ws.max_row
        ws.cell(n,3).number_format = "yyyy-mm-dd"
        link = ws.cell(n,12)
        if _http_url(r.url):
            link.hyperlink = r.url
            link.style = "Hyperlink"
        if r.sponsorship in ("Sponsorship available","H-1B transfer mentioned"):
            ws.cell(n,6).fill = _GREEN
        else:
            ws.cell(n,6).fill = _AMBER
        if r.availability != "observed":
            ws.cell(n,27).fill = _AMBER
        if r.review_reason:
            ws.cell(n,31).fill = _AMBER
        for col in (2,4,5,7,10,13,17,31,34):
            ws.cell(n,col).alignment = Alignment(wrap_text=True, vertical="top")
    ws.auto_filter.ref = f"A1:{get_column_letter(len(HEADERS))}{max(ws.max_row,2)}"


def write_workbook(path: str | Path, rows: list[Row], results: list[CompanyResult], applications=None, now=None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    main = wb.active
    main.title = "Jobs"
    # Defense in depth: a restricted row must never escape into any job sheet.
    rows = [r for r in rows if "No sponsorship" not in r.sponsorship and "US citizen / PR only" not in r.sponsorship]
    apps = applications or {}
    recent = [r for r in rows if not r.review_reason]
    review = [r for r in rows if r.review_reason]
    # Keep newest first (score within date); separate ranked view for convenience.
    from datetime import date
    by_date = lambda r: (r.posted or date.min, r.candidate_score)
    _add_rows(main, sorted(recent,key=by_date,reverse=True),apps)
    _add_rows(wb.create_sheet("Top Matches"), sorted([r for r in recent if r.candidate_score>=80],
                                                    key=lambda r:r.candidate_score,reverse=True),apps)
    sm = wb.create_sheet("Run Summary")
    for values in [
        ["Generated",_stamp(now or datetime.now(timezone.utc))],
        ["Jobs in output (recent + review)",len(rows)],
        ["Companies checked in this run",len(results)],
        ["Date / detail review count",len(review)],
        ["Company","Platform","Postings read","Matches (before report)","Status","Notes","Dropped because...","Cache hits","Coverage"],
    ]:
        _safe_append(sm,values)
    for c in sm[5]:
        c.font = Font(bold=True,color="FFFFFF")
        c.fill = _HEAD
    for res in results:
        dropped = "; ".join(f"{k}: {v}" for k,v in sorted(res.dropped.items(), key=lambda kv:-kv[1]))
        _safe_append(sm,[res.company.name,res.company.ats or "?",res.fetched,res.kept,res.status,res.message,dropped,res.cache_hits,
                         "Complete board" if res.full_board and res.status=="ok" else "Scoped / incomplete"])
        if res.status in ("error","unsupported","partial"):
            for c in sm[sm.max_row]:
                c.fill = _AMBER if res.status=="partial" else _RED
    for col,w in zip("ABCDEFGHI",(25,16,15,23,13,60,75,13,24)):
        sm.column_dimensions[col].width = w
    sm.freeze_panes="C6"
    _add_rows(wb.create_sheet("Date & Detail Review"),sorted(review,key=by_date,reverse=True),apps)
    fd,tmp = tempfile.mkstemp(suffix=".xlsx",dir=str(path.parent))
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp,path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return path
