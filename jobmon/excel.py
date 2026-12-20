from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import Row
from .pipeline import CompanyResult

HEADERS = [
    ("Company", 20), ("Role", 46), ("Date Posted", 13), ("Location", 38), ("Experience Required", 22),
    ("Sponsorship", 24), ("Sponsorship Note", 50), ("Employment Type", 16), ("Relevance Score", 11),
    ("Matched Keywords", 40), ("# Locations", 10), ("Job Link", 60), ("All Job Links", 40), ("Source", 14),
]
_RED = PatternFill("solid", start_color="F8D7DA")
_AMBER = PatternFill("solid", start_color="FFE8CC")
_GREEN = PatternFill("solid", start_color="D4EDDA")
_HEAD = PatternFill("solid", start_color="1F3864")


def _sponsor_fill(label: str):
    if "No sponsorship" in label:
        return _RED
    if "citizen" in label.lower():
        return _AMBER
    if label == "Sponsorship available":
        return _GREEN
    return None


def write_workbook(path: str | Path, rows: list[Row], results: list[CompanyResult]) -> Path:
    """Writes the Excel file, replacing any existing one atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Jobs"
    ws.append([h for h, _ in HEADERS])
    for i, (_, width) in enumerate(HEADERS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
        c = ws.cell(row=1, column=i)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = _HEAD
        c.alignment = Alignment(vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 30

    for r in rows:
        ws.append([
            r.company, r.title, r.posted, "; ".join(r.locations) or "United States (location not listed)",
            r.experience, r.sponsorship, r.sponsorship_note, r.employment, r.score, r.matched,
            len(r.locations), r.url, "\n".join(r.all_urls) if len(r.all_urls) > 1 else "", r.ats,
        ])
        n = ws.max_row
        ws.cell(row=n, column=3).number_format = "yyyy-mm-dd"
        link = ws.cell(row=n, column=12)
        if r.url:
            link.hyperlink = r.url
            link.style = "Hyperlink"
        fill = _sponsor_fill(r.sponsorship)
        if fill:
            ws.cell(row=n, column=6).fill = fill
        for col in (2, 4, 7, 10, 13):
            ws.cell(row=n, column=col).alignment = Alignment(wrap_text=True, vertical="top")
        for col in (1, 3, 5, 6, 8, 9, 11, 12, 14):
            ws.cell(row=n, column=col).alignment = Alignment(vertical="top")
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(HEADERS))}{max(ws.max_row, 2)}"

    # ---- run summary ----
    sm = wb.create_sheet("Run Summary")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    sm.append(["Generated", now])
    sm.append(["Jobs in output (after merging cities)", len(rows)])
    sm.append(["Companies", len(results)])
    sm.append([])
    sm.append(["Company", "Platform", "Postings read", "Matches (before merge)", "Status", "Notes", "Dropped because..."])
    for c in sm[5]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = _HEAD
    for res in results:
        dropped = "; ".join(f"{k}: {v}" for k, v in sorted(res.dropped.items(), key=lambda kv: -kv[1]))
        sm.append([res.company.name, res.company.ats or "?", res.fetched, res.kept, res.status, res.message, dropped])
        if res.status in ("error", "unsupported"):
            for c in sm[sm.max_row]:
                c.fill = _RED
        elif res.status == "partial":
            for c in sm[sm.max_row]:
                c.fill = _AMBER
    for col, w in zip("ABCDEFG", (24, 16, 14, 22, 13, 60, 70)):
        sm.column_dimensions[col].width = w
    sm["A1"].font = sm["A2"].font = sm["A3"].font = Font(bold=True)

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
