"""Find out which platform a disabled company's careers site really uses.

    python -m jobmon.discover                # dry run: prints what it finds for every disabled company
    python -m jobmon.discover --write        # also turns the confirmed ones on in companies.yml
    python -m jobmon.discover --only Brex    # one company

For each disabled company it (1) asks the public job-board APIs of Greenhouse, Lever, Ashby and SmartRecruiters
whether a board exists under likely names, and (2) reads the careers page for links to a known platform. A board
found under a guessed name can belong to a different company with the same name, so the output shows the number of
jobs and a sample title - check it before using --write.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import requests
import yaml

from .config import ConfigError, detect_ats
from .fetchers import make_session

ROOT = Path(__file__).resolve().parent.parent

PROBES = {
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", lambda d: d.get("jobs"), lambda j: j.get("title")),
    "lever": ("https://api.lever.co/v0/postings/{slug}?mode=json", lambda d: d if isinstance(d, list) else None, lambda j: j.get("text")),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{slug}", lambda d: d.get("jobs"), lambda j: j.get("title")),
    "smartrecruiters": ("https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=5",
                        lambda d: d.get("content") if d.get("totalFound") else None, lambda j: j.get("name")),
}

# platform names found in page source, so you know WHY a site is not supported yet
HINTS = [("workday", r"myworkdayjobs\.com"), ("oracle", r"oraclecloud\.com/hcmUI"), ("greenhouse", r"greenhouse\.io"),
         ("lever", r"jobs\.lever\.co"), ("ashby", r"ashbyhq\.com"), ("smartrecruiters", r"smartrecruiters\.com"),
         ("icims (not supported)", r"icims\.com"), ("taleo (not supported)", r"taleo\.net"),
         ("successfactors (not supported)", r"successfactors\.(com|eu)"), ("jobvite (not supported)", r"jobvite\.com"),
         ("phenom (not supported)", r"phenompeople|phenom\.com"), ("avature (not supported)", r"avature\.net"),
         ("radancy/talentbrew (not supported)", r"tmpwebeng|radancy|talentbrew"), ("silkroad (not supported)", r"silkroad\.com")]
_SUFFIX = re.compile(r"\b(inc|llc|llp|corp|corporation|company|co|group|financial|bank|us|usa|holdings|services|the)\b", re.I)


def slug_candidates(name: str, url: str = "", ident: str = "") -> list[str]:
    base = re.sub(r"\(.*?\)", " ", name)
    words = re.sub(r"[^a-z0-9 ]+", " ", base.lower().replace("&", " and ")).split()
    core = [w for w in words if not _SUFFIX.fullmatch(w) and w != "and"]
    out = []
    for parts in (words, core, core[:1]):
        if parts:
            out += ["".join(parts), "-".join(parts)]
    host = urlparse(url if "//" in (url or "") else "https://" + (url or "")).netloc.lower().split(":")[0]
    labels = [p for p in host.split(".") if p not in ("www", "jobs", "careers", "career", "com", "org", "net", "us", "io", "co")]
    out += labels[:1] + ([ident] if ident else [])
    seen, res = set(), []
    for s in out:
        if s and s not in seen:
            seen.add(s)
            res.append(s)
    return res


def probe(session, platform: str, slug: str):
    url, jobs_of, title_of = PROBES[platform]
    try:
        r = session.request("GET", url.format(slug=slug), timeout=15, headers={"Accept": "application/json"})
        if r.status_code != 200:
            return None
        jobs = jobs_of(r.json())
    except (requests.RequestException, ValueError):
        return None
    return (len(jobs), title_of(jobs[0])) if jobs else None


def page_hints(session, url: str) -> list[str]:
    if not url:
        return []
    try:
        text = session.request("GET", url, timeout=20, headers={"Accept": "text/html"}).text[:400_000]
    except requests.RequestException:
        return []
    return [name for name, pat in HINTS if re.search(pat, text, re.I)]


def discover(entry: dict, session) -> dict:
    """Returns {'ats', 'slug', 'jobs', 'sample', 'hints'} - ats/slug only when a board was confirmed."""
    name, url = entry["name"], entry.get("url") or ""
    for platform in PROBES:
        for slug in slug_candidates(name, url, str(entry.get("id") or "")):
            hit = probe(session, platform, slug)
            if hit:
                return {"ats": platform, "slug": slug, "jobs": hit[0], "sample": hit[1], "hints": []}
    return {"ats": "", "slug": "", "jobs": 0, "sample": "", "hints": page_hints(session, url)}


def apply_to_file(path: Path, found: dict[str, dict]) -> int:
    """Turns confirmed companies on by editing the text (comments and layout stay as they are)."""
    lines = path.read_text(encoding="utf-8").split("\n")
    starts = [i for i, l in enumerate(lines) if l.startswith("  - name:")] + [len(lines)]
    changed = 0
    for a, b in reversed(list(zip(starts, starts[1:]))):
        name = yaml.safe_load("\n".join(lines[a:b]))[0].get("name")
        hit = found.get(name)
        if not hit or not hit["ats"]:
            continue
        for k in range(a, b):
            if lines[k].strip() == "enabled: false":
                lines[k] = lines[k].replace("false", "true")
        lines.insert(a + 1, f"    ats: {hit['ats']}\n    slug: {hit['slug']}")
        changed += 1
    path.write_text("\n".join(lines), encoding="utf-8")
    return changed


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="jobmon.discover", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--companies", default=str(ROOT / "companies.yml"))
    p.add_argument("--only")
    p.add_argument("--write", action="store_true", help="enable the confirmed companies in companies.yml")
    a = p.parse_args(argv)
    data = yaml.safe_load(Path(a.companies).read_text(encoding="utf-8"))
    session = make_session()
    found: dict[str, dict] = {}
    for e in data.get("companies") or []:
        if e.get("enabled", True) or not e.get("name"):
            continue
        if a.only and a.only.lower() not in e["name"].lower():
            continue
        try:                                     # already readable? (e.g. a recognised URL that was just switched off)
            detect_ats(e.get("url") or "")
            print(f"  READY   {e['name']}: URL is a supported platform - just set enabled: true")
            continue
        except ConfigError:
            pass
        res = discover(e, session)
        found[e["name"]] = res
        if res["ats"]:
            print(f"  FOUND   {e['name']}: {res['ats']} slug '{res['slug']}' - {res['jobs']} jobs, e.g. \"{res['sample']}\"")
        else:
            print(f"  -       {e['name']}: no public board found" + (f"; page mentions: {', '.join(res['hints'])}" if res["hints"] else ""))
    hits = {k: v for k, v in found.items() if v["ats"]}
    print(f"\n{len(hits)} of {len(found)} companies matched a supported platform.")
    if a.write and hits:
        print(f"companies.yml updated for {apply_to_file(Path(a.companies), hits)} company(ies).")
    elif hits:
        print("Check the samples above, then re-run with --write to enable them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
