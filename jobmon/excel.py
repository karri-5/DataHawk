from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import filters as F
from .models import Row

# (header, width, getter)
JOB_COLUMNS = [
    ("Company", 20, lambda r: r.company),
    ("Role", 46, lambda r: r.title),
    ("Date Posted", 13, lambda r: r.posted),
    ("Location", 38, lambda r: "; ".join(r.locations) or "United States (location not listed)"),
    ("Experience Required", 24, lambda r: r.experience),
    ("Job Link", 60, lambda r: r.url),
    ("Sponsorship", 24, lambda r: r.sponsorship),
    ("Action", 26, lambda r: r.sponsor_action),
    ("Sponsorship Note", 50, lambda r: r.sponsorship_note),
    ("Status", 13, lambda r: r.status),
    ("Employer H-1B History", 28, lambda r: r.employer_h1b),
    ("My Status", 12, lambda r: r.my_status),
    ("Employment Type", 16, lambda r: r.employment),
    ("Similar Openings", 11, lambda r: r.similar_openings or ""),
    ("Requisition(s)", 20, lambda r: ", ".join(r.req_ids)),
    ("Job ID(s)", 40, lambda r: "\n".join(r.job_ids)),
    ("First Seen", 12, lambda r: r.first_seen),
    ("Last Checked", 12, lambda r: r.last_checked),
    ("Relevance Score", 11, lambda r: r.score),
    ("Matched Keywords", 40, lambda r: r.matched),
    ("# Locations", 10, lambda r: len(r.locations)),
    ("All Job Links", 40, lambda r: "\n".join(r.all_urls) if len(r.all_urls) > 1 else ""),
    ("Source", 14, lambda r: r.ats),
]
_COL = {h: i for i, (h, _, _) in enumerate(JOB_COLUMNS, start=1)}
_WRAP = {"Role", "Location", "Sponsorship Note", "Matched Keywords", "Job ID(s)", "All Job Links", "Employer H-1B History"}

_HEAD = PatternFill("solid", start_color="1F3864")
_RED = PatternFill("solid", start_color="F8D7DA")
_AMBER = PatternFill("solid", start_color="FFE8CC")
_YELLOW = PatternFill("solid", start_color="FFF6C7")
_GREEN = PatternFill("solid", start_color="D4EDDA")
_STRONG = PatternFill("solid", start_color="9BE3A8")
_GREY = PatternFill("solid", start_color="E6E6E6")


def _sponsor_fill(label: str):
    if F.NO_SPONSOR in label:
        return _RED
    if F.CITIZEN_ONLY in label:
        return _AMBER
    return {F.H1B_TRANSFER: _STRONG, F.AVAILABLE: _GREEN, F.AMBIGUOUS: _YELLOW, F.UNAVAILABLE: _GREY}.get(label)


def _jobs_sheet(ws, rows: list[Row]) -> None:
    ws.append([h for h, _, _ in JOB_COLUMNS])
    for i, (_, width, _) in enumerate(JOB_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
        c = ws.cell(row=1, column=i)
        c.font, c.fill = Font(bold=True, color="FFFFFF"), _HEAD
        c.alignment = Alignment(vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 30
    for r in rows:
        ws.append([get(r) for _, _, get in JOB_COLUMNS])
        n = ws.max_row
        ws.cell(row=n, column=_COL["Date Posted"]).number_format = "yyyy-mm-dd"
        if r.url:
            link = ws.cell(row=n, column=_COL["Job Link"])
            link.hyperlink = r.url
            link.style = "Hyperlink"
        fill = _sponsor_fill(r.sponsorship)
        if fill:
            ws.cell(row=n, column=_COL["Sponsorship"]).fill = fill
        if r.status == "Carried over":
            for col in (_COL["Status"], _COL["Last Checked"]):
                ws.cell(row=n, column=col).fill = _GREY
        elif r.status in ("New", "Reposted"):
            ws.cell(row=n, column=_COL["Status"]).font = Font(bold=True, color="1F6F3F")
        for h, col in _COL.items():
            ws.cell(row=n, column=col).alignment = Alignment(wrap_text=h in _WRAP, vertical="top")
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(JOB_COLUMNS))}{max(ws.max_row, 2)}"


def _summary_sheet(wb: Workbook, result, generated: str) -> None:
    sm = wb.create_sheet("Run Summary")
    outs = result.outcomes
    not_full = [o for o in outs if o.status in ("partial", "error", "deferred")]
    sm.append(["Generated", generated])
    sm.append(["Jobs in the Jobs sheet (after merging look-alike postings)", len(result.rows)])
    sm.append(["Excluded for sponsorship / citizenship (see that sheet)", len(result.excluded)])
    sm.append(["Recently closed", len(result.closed)])
    sm.append(["Hidden because you marked them rejected / skip in tracking.csv", result.hidden_by_tracking])
    sm.append(["Companies", len(outs)])
    sm.append(["Companies NOT fully covered this run", f"{len(not_full)}  (their earlier results are kept, marked 'Carried over')"])
    for r in range(1, sm.max_row + 1):
        sm.cell(row=r, column=1).font = Font(bold=True)
    sm.append([])
    header = ["Company", "Platform", "Status", "Postings read", "Matches", "Excluded (sponsorship)", "Closed",
              "Requests", "Retries", "HTTP 429", "Waited (s)", "Time (s)", "Cache hits", "Descriptions loaded",
              "Descriptions pending", "Last error seen", "Notes", "Dropped because..."]
    sm.append(header)
    hdr_row = sm.max_row
    for c in sm[hdr_row]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), _HEAD
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for o in outs:
        m = o.metrics
        dropped = "; ".join(f"{k}: {v}" for k, v in sorted(o.dropped.items(), key=lambda kv: -kv[1]))
        sm.append([o.company.name, o.company.ats or "?", o.status, o.fetched, o.matches, o.excluded, o.closed,
                   m.requests, m.retries, m.rate_limited, round(m.wait_seconds, 1), m.elapsed, m.cache_hits,
                   m.details_loaded, m.details_pending, m.last_error, o.message, dropped])
        fill = {"error": _RED, "unsupported": _RED, "partial": _AMBER, "deferred": _AMBER}.get(o.status)
        if fill:
            for c in sm[sm.max_row]:
                c.fill = fill
    for i, w in enumerate((24, 15, 11, 12, 10, 14, 9, 10, 9, 10, 11, 10, 10, 13, 13, 44, 60, 70), start=1):
        sm.column_dimensions[get_column_letter(i)].width = w
    sm.column_dimensions["A"].width = 24
    sm.freeze_panes = sm.cell(row=hdr_row + 1, column=2)


def write_workbook(path: str | Path, result) -> Path:
    """Writes the Excel file, replacing any existing one atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    wb = Workbook()
    _jobs_sheet(wb.active, result.rows)
    wb.active.title = "Jobs"
    _jobs_sheet(wb.create_sheet("Excluded (sponsorship)"), result.excluded)
    _jobs_sheet(wb.create_sheet("Recently Closed"), result.closed)
    _summary_sheet(wb, result, generated)

    fd, tmp = tempfile.mkstemp(suffix=".xlsx", dir=str(path.parent))
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp, path)          # atomic: the old file is replaced only once the new one is complete
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return path
