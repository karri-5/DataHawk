# Job Monitor

Reads the **official career-site job feeds** of a list of companies you choose, keeps only
**US, full-time, data-related** roles that fit your **experience range**, merges the same role
posted in several cities into one row, and writes everything to **`output/jobs.xlsx`**.
It runs on GitHub Actions three times a day (and on demand) and commits the refreshed Excel file
back to the repo, replacing the previous one.

```
companies.yml   <- the companies to check (edit / append any time)
rules.yml       <- every filter: roles, keywords, experience range, sponsorship patterns
output/jobs.xlsx  <- regenerated on every run
```

## Setup (once)

1. Put these files in your GitHub repo (replace the old `monitor.py`, `check_slugs.py`,
   `export_jobs.py`, `seen_jobs.json` and the old workflow - they are not used any more).
2. Repo **Settings -> Actions -> General -> Workflow permissions -> Read and write permissions**.
3. Run it once: **Actions tab -> Job Monitor -> Run workflow**. No secrets are needed.

## Adding companies

Open `companies.yml` and add a line with the company name and the URL of its **official careers
page** (the address you see after clicking any job):

```yaml
  - {name: Stripe,     url: "https://boards.greenhouse.io/stripe"}
  - {name: NVIDIA,     url: "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"}
  - {name: Some Co,    url: "https://jobs.lever.co/someco", enabled: false}   # paused
```

Supported career platforms: **Greenhouse, Lever, Ashby, SmartRecruiters, Workday.** The platform is
detected from the URL. Check your list locally or in a Codespace with:

```
pip install -r requirements.txt
python -m jobmon --check          # shows which companies work and how many postings each has
python -m jobmon --only stripe    # run a single company
```

A company whose careers site is fully custom (not one of the five platforms) can't be read; it is
listed as **unsupported** on the *Run Summary* sheet so you know.

## What the Excel file contains

**Jobs** sheet (newest first; filters and frozen header are on):

| Column | Meaning |
|---|---|
| Company, Role | |
| Date Posted | Platform's publish date. Merged cities show the **most recent** one. Greenhouse falls back to "last updated" if no publish date. |
| Location | US locations only. Same role in several cities -> one row, locations joined with `;` |
| Experience Required | From the **required** section only, e.g. `3-5 years`, `5+ years`, or `Not specified (preferred: 8+ years)` |
| Sponsorship | `No sponsorship`, `US citizen / PR only`, `Sponsorship available`, or `Not mentioned` (colour-coded). Clearance requirements count as citizen-only. |
| Sponsorship Note | The exact sentence the label came from, so you can verify it |
| Employment Type | Platform's value, or `Not specified` |
| Relevance Score / Matched Keywords | Why it was judged data-related (`title`, or the description keywords found) |
| # Locations, Job Link, All Job Links, Source | `All Job Links` holds every city's link when rows were merged |

**Run Summary** sheet: per-company counts, errors, and a "Dropped because..." breakdown - the
first place to look if a company seems to return too few (or too many) jobs.

## How filtering works (all editable in `rules.yml`)

1. **US only** - each location is classified as US / non-US / unknown. Roles with *only* non-US
   locations are dropped; a multi-location role keeps its US locations. Bare "Remote" is kept
   (`include_unknown_location`), unless the platform reports a non-US country.
2. **Full-time only** - interns, co-ops, contract, part-time, temporary are dropped (structured
   employment-type field when the platform gives one, plus title patterns). Director/VP/head-of titles are dropped too.
3. **Data-related** - kept if the **title** matches `title_match_patterns` (e.g. *Data Engineer,
   Metadata Analyst, Data Steward, Senior Associate - Data Governance, Software Engineer - Data*), **or**
   the **description** scores at least `min_score` from weighted keywords (ETL, data pipelines,
   Snowflake, Airflow, dbt, data governance ...). So a "Software Engineer" role whose description is
   really about pipelines and warehouses is included. Lower `min_score` for more, raise for fewer.
4. **Experience** - years are read from the *required* part of the description. Anything under
   "Preferred / Nice to have / Bonus" or marked "a plus" is ignored, so "Preferred: 8+ years" never hides a job.
   Kept when the required minimum is <= `max_years` (6) and the range reaches `min_years` (1).
   Postings that state no years are kept and flagged `Not specified` (`include_unspecified`).
5. **Recent postings** - by default, only jobs posted today, yesterday, or two calendar days ago are kept. Change `settings.posted_within_days` in `rules.yml`; use `null` to disable the filter. Postings without a date are dropped while the filter is enabled.
6. **Sponsorship** is a column, not a filter. To also drop some, set e.g. `exclude_labels: ["No sponsorship"]`.

## Schedule

`.github/workflows/job_monitor.yml` runs at 13:17, 18:17 and 23:17 UTC and on manual dispatch.
GitHub cron is UTC and doesn't follow daylight saving; edit the three `cron:` lines to move them.

## Good to know

- Everything comes from each company's official public job-board feed - the same data its careers page shows.
  Workday's feed is not an official documented API, so it is the platform most likely to need tweaks.
- Workday only lists titles, so descriptions are loaded one by one (capped by `max_detail_fetches_per_company`)
  and Workday companies are searched by the words in `workday_search_terms`. Check the *Notes* column of
  the Run Summary for "not read (cap or rate limit)".
- Experience and sponsorship detection is text matching. It is good, not perfect - use the *Sponsorship Note*
  column and the job link to confirm before applying.
- Each run commits a fresh `jobs.xlsx`, so the repo history grows by one small file per run.

## Tests

```
pip install pytest
python -m pytest tests -q
```
