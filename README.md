# DataHawk

Reads the **official career-site job feeds** of a list of companies you choose, keeps only
**US, full-time, data-related** roles **posted in the last 2 days** that fit your **experience range**
and don't rule you out on **sponsorship**, merges the same role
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
3. Run it once: **Actions tab -> DataHawk -> Run workflow**. No secrets are needed.
   Because the default window is 2 days, the first run only shows very recent jobs. For a one-off
   backlog, fill in **max_age_days** (e.g. `30`) when you click *Run workflow*; scheduled runs go back to 2 days.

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
| Sponsorship | `Sponsorship available` or `Not mentioned` (jobs labelled `No sponsorship` / `US citizen / PR only` are excluded by default - see below) |
| Sponsorship Note | The exact sentence the label came from, so you can verify it |
| Employment Type | Platform's value, or `Not specified` |
| Relevance Score / Matched Keywords | Why it was judged data-related (`title`, or the description keywords found) |
| # Locations, Job Link, All Job Links, Source | `All Job Links` holds every city's link when rows were merged |

**Run Summary** sheet: per-company counts, errors, and a "Dropped because..." breakdown - the
first place to look if a company seems to return too few (or too many) jobs.

## How filtering works (all editable in `rules.yml`)

0. **Fresh** - only jobs posted in the last `max_age_days` (default **2**; `freshness` in `rules.yml`, `0` = no limit).
   Jobs whose platform gives no date are kept (`include_unknown_date`) and show an empty Date Posted. When one role is
   posted in several cities, only the cities posted within the window are kept.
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
5. **Sponsorship** - jobs labelled `No sponsorship` or `US citizen / PR only` (clearance requirements count) are
   **dropped** (`exclude_labels` in `rules.yml`). Jobs that don't mention sponsorship stay, labelled `Not mentioned`.
   Set `exclude_labels: []` to keep everything and use the column as a flag instead. If the Run Summary's
   "excluded: no sponsorship / citizen only" count looks too high for a company, adjust the patterns.

## Schedule

`.github/workflows/job_monitor.yml` (named **DataHawk** in the Actions tab) runs at 13:17, 18:17 and 23:17 UTC and on manual dispatch.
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

## Using an AI agent instead (or as well)

`agent_prompt.md` has a ready-to-paste prompt that asks a general AI agent (ChatGPT scheduled tasks, Meta Muse, etc.)
to do the same job with the same rules - handy for companies on custom career sites that the code can't read.

## Tests

```
pip install pytest
python -m pytest tests -q
```
