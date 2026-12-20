# DataHawk 2.1 — Personal Job Intelligence Pipeline

DataHawk periodically reads public official company career feeds, normalizes and
filters jobs for a personal US data/cloud engineering search, ranks potential
matches, persists job/run history in SQLite, and generates Excel reports.

This release upgrades the original POC's five core areas: reliable Workday
ingestion, timestamp provenance, requisition-level identity, persistent state,
and profile-aware filtering. It retains all five original connector types and
the original 15-company registry (with industry tags for financial companies).
No paid API, AI model, or cloud database is required.

## Quick start

Python 3.12+ recommended. Extract this ZIP, enter its `DataHawk-v2` directory:

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.txt

python -m jobmon --check --only Mastercard
python -m jobmon --only Mastercard
python -m jobmon
```

Open `output/jobs.xlsx` in Excel. The first actual run automatically creates
`state/datahawk.sqlite3` and the workbook. No old workbook or fake live results
are included in this ZIP.

### Upgrade your existing repository

1. Back up the original repository and any output you want to retain.
2. Copy the contents of the extracted folder into your repository root,
   including the hidden `.github/` directory. Keep your Git metadata.
3. Merge any additional companies or customized rules from your prior
   configuration; do not blindly retain the old VP or sponsorship filters.
4. Install the updated requirements and run the offline test suite below.
5. Run one company first, examine the workbook, then run all companies.
6. Commit the source/config changes to your repository. The workflow can
   persist the new SQLite state and report thereafter.

The old Excel snapshot is not imported as verified posting history; a fresh
ingestion establishes the first-seen timestamps. If you already have a 2.x state
database, retain it when updating source files; the schema adds tables as needed.

## Commands

| Command | Behavior |
|---|---|
| `python -m jobmon` | Refresh all enabled companies, persist state, generate complete report. |
| `python -m jobmon --only Visa` | Refresh selected companies only; report still uses all enabled companies' persisted records. |
| `python -m jobmon --check --only Visa` | Probe the selected career feed without writing state or Excel. Partial feeds are reported. |
| `python -m jobmon --report-only` | Re-evaluate stored records with current date, filters, and profile, without network access. |
| `python -m jobmon --state path/to/state.sqlite3 --output path/to/jobs.xlsx` | Use separate state and report paths. |
| `python -m jobmon --application "JOB_KEY" applied` | Save application status by the Job Key column. Add optional `--notes "text"`. |

Supported application status values: saved, applied, interview, rejected,
offer, withdrawn. The status and optional notes appear on eligible jobs in Excel
and remain in the database even after a job leaves the recent-date window.
Edits made directly in generated Excel files are not synchronized back to SQLite.

## Configuration

- `companies.yml`: official career-board URLs, ATS settings, optional stable
  `id`, `industry`, `priority`, and `enabled`. Industry values in the preferred
  industry list influence candidate scoring; priority is descriptive metadata,
  not a separate dispatch schedule. Use distinct stable IDs, and do not change
  them when a display name changes.
- `rules.yml`: request concurrency, retry ceiling, Workday page/detail budgets,
  timezone, rolling date window, stale observation limits, job/experience and
  sponsorship patterns.
- `profile.yml`: experience years, preferred locations/industries, technical
  skills and six scoring weights. Profile experience overrides the rule's
  preferred maximum; stretch years are controlled in rules.yml.

The supported ATS connectors are Greenhouse, Lever, Ashby, SmartRecruiters,
and Workday. Custom career websites and new ATS integrations are not included.
Verify an actual official board URL for each employer before adding it.
The supplied company URLs are inherited from the POC, not re-verified live.

## Exactly what is included

### Workday reliability

- Company threads are bounded globally and Workday companies have their own
  worker limit. HTTP requests also have per-host slots.
- 429 and retryable 5xx responses retry with backoff/jitter. Both numeric and
  HTTP-date Retry-After values are honored; long waits are deferred instead of
  ignoring server limits. A 429 in the middle of pagination is marked partial.
- Duplicate search terms and external paths are deduplicated. The configured
  limit is a per-search request budget, not a claim of complete coverage.
- Search order rotates between executions. When paginated results hit a cap,
  the next offset persists. The next run checks the first page again and, when
  possible, resumes at that offset. Offsets can shift as employers add/remove
  postings, so this is best-effort continuation, not a complete crawl guarantee.
- Unchanged listings reuse verified details for 24 hours by default. Recently
  deferred/failed Workday descriptions are prioritized; recent pending
  details may be resumed directly from state without claiming a new list hit.
- Scoped Workday and SmartRecruiters searches cannot establish that a missing
  posting is closed. Results from an incomplete run are labeled partial.

### Date policy

The standard window is a rolling 48 hours, based on one UTC run timestamp
and the display timezone `America/Phoenix`. Modify
`settings.posted_within_days` (or set it to null to disable recency filtering).

- Exact, timezone-aware publish timestamps are filtered against the actual
  48-hour cutoff. Date-only or Workday relative-day values within the window
  are labeled approximate. A date-only value that straddles the boundary
  goes to Date & Detail Review.
- Greenhouse updated timestamps and Lever creation timestamps are stored
  separately; they are never presented as publication timestamps. If no
  publication date is supplied, a posting discovered within the last 48
  hours may be shown in Review. On a first run this can include older jobs.
- Workday's relative label and detail startDate are separately identified
  as sources. Never assume an exact time for a date-only or relative label.
- Future-dated and clearly older roles do not appear in the recent report.
- First seen and last seen are separate persistent observations.

### Sponsorship policy (your requested default)

- Explicit no-sponsorship and citizenship/permanent-resident-only
  restrictions: **excluded from every job sheet**.
- No sponsorship statement: **kept**, labeled Not mentioned.
- Explicit support: labeled Sponsorship available or H-1B transfer mentioned.
- Conditional clearance/export requirements: labeled Eligibility review;
  the parser does not assume that every clearance reference means citizenship.
- Failed or missing descriptions: labeled Description unavailable and routed
  to Review instead of incorrectly saying sponsorship was not mentioned.
- Last-known explicit restrictions are retained conservatively when a detail
  refresh fails. Job descriptions may be ambiguous; check the employer's
  policy before applying. This is deterministic text matching, not legal advice.

### Identity and persistence

A job key uses stable company ID + ATS + platform posting/requisition ID.
If an ID is absent, the canonical posting URL (including query parameters)
is used. Different requisitions with the same title stay separate. Identical
requisitions can combine their locations and links; conflicting restrictions
are handled conservatively. Workday uses the explicit requisition field when
available or a recognizable requisition suffix/canonical external path.

SQLite tables:

- jobs: latest normalized record, publication/creation/update and observation
  timestamps, description cache, and availability.
- job_versions: substantive content revisions (unchanged observations do not
  create another revision).
- runs / company_runs: execution diagnostics and drop counts.
- company_state / workday_progress: search rotation and pagination checkpoints.
- applications: application status and optional private notes.

A successful full-board response may mark an absent record as
`not_observed_full_board` (not a proven closure); it does not appear in the
recent report. Scoped/failed runs retain still-recent records with
`not_rechecked`. Unseen records expire from the report after
`max_unseen_days` (history remains). A failed or restricted posting is
re-evaluated under the present rules, not blindly carried into a new Excel.
If every selected company fails, the run exits 1, saves diagnostics and
regenerates the report only from eligible stored observations. It never
fabricates a successful fetch.

### Profile-aware filtering and ranking

Role family classification prefers data engineering, data platform, cloud
platform, AI/ML engineering, and data governance; sales, recruiting, product
management, data entry, and irrelevant support roles are excluded by default.
Banking VP / AVP titles are evaluated by their actual responsibility and
experience rather than rejected by title alone.

The parser recognizes required versus preferred years, decimal years,
ranges, and explicit alternative degree/experience clauses. A seven-year
requirement is kept as a stretch fit by the default six-year profile; a
clearly higher minimum is rejected. Alternative qualification paths are
flagged conditional rather than assumed satisfied.

Country/state qualifiers precede city guesses. Remote North America or
unknown locations are flagged for review; explicit foreign regions are
excluded. The match score prioritizes Arizona and remote-US opportunities.

Candidate score is separate from legacy keyword relevance. Its default
weights are role 30, skills 30, experience 15, industry 10, sponsorship
evidence 10, location 5. Matching skills and fit classifications are shown.
The score is a heuristic priority, not a hiring probability; unknown
sponsorship and unknown qualifications are not treated as affirmative support.
Unknown employment type is retained as Not specified, not assumed full time.

## Excel output

- **Jobs:** verified recent or clearly in-window approximate publication dates;
  newest first. Date source, confidence, last seen, availability, details and
  application status are visible. Unknown employment/location fields are
  identifiable.
- **Top Matches:** Jobs with candidate score at least 80, ranked by score.
- **Run Summary:** per-company run health, partial/failure messages, counts,
  cache hits, listing coverage and exclusion reasons.
- **Date & Detail Review:** recent discoveries with uncertain publication dates,
  boundary dates, lower-bound relative dates, or unverified detail content.
  These are not asserted to have been published within the window.

Job links are official source links, with safe literal text in Excel even if
a source-provided string begins with a formula marker. The workbook is written
atomically. Treat the report as a shortlist and verify each posting before
applying.

## GitHub Actions

The scheduled workflow runs three times per day at 13:17, 18:17 and 23:17 UTC
(06:17, 11:17 and 16:17 in Phoenix). It installs requirements, runs tests,
fetches jobs and commits the workbook plus SQLite state on the current branch.
Run it manually from **Actions → DataHawk Job Monitor → Run workflow**.
Enable Actions read/write permissions if your repository requires that setting.
The separate test workflow runs on pull requests and source changes.

**Privacy:** use a private repository for the scheduled personal monitor.
The persisted database and workbook may contain job descriptions and your
application status/notes. For a public portfolio repository, publish only
source, configuration examples, tests and architecture documentation;
do not commit personal state or reports. Remove or adapt the persistence step
when deploying with a different private storage backend. Git retains binary
history, so consider moving state to private object/database storage when
the registry grows; do not publish descriptions or personal application notes.

## Tests and limitations

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests -q
```

Tests use mocked career feeds and fixed publication timestamps. They cover
recent boundaries, missing publication dates, rate limits and pagination
continuation, cache reuse, persistent recovery, same-title requisition
separation, banking titles, experience alternatives, location conflicts,
sponsorship exclusion, safe Excel output, and `--only` state preservation.

Live endpoints were not exercised while building this release; Workday's
site-specific feed shapes and rate limits may change. The initial company
registry is unchanged in coverage. Expanding to hundreds of employers,
integrating additional ATSs, notifications, semantic/LLM matching and a
dashboard are follow-on work, not implemented features in this release.
