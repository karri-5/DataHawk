# DataHawk

Reads the **official career-site job feeds** of the companies you list, keeps only **US, full-time,
data-related** roles **posted recently** that fit your **experience range**, and writes them to
**`output/jobs.xlsx`**. It runs on GitHub Actions once a day at 4:07 PM Arizona time (and on demand), remembers what it has
seen in a small database, and commits both files back to the repo.

```
companies.yml        <- the companies to check (edit / append any time)
rules.yml            <- every filter + how politely each site is called
tracking.csv         <- (optional) jobs you applied to / rejected
output/jobs.xlsx     <- regenerated on every run
data/datahawk.db     <- DataHawk's memory (committed by the workflow - don't delete it)
```

## Setup (once)

1. Put these files in your GitHub repo (replace the old ones).
2. Repo **Settings -> Actions -> General -> Workflow permissions -> Read and write permissions**.
3. **Actions tab -> DataHawk -> Run workflow.** No secrets are needed.
   The default window is 2 days, so the first run only shows very recent jobs. For a one-off backlog fill in
   **max_age_days** (e.g. `30`) when you click *Run workflow*.

## Adding companies

Add a line to `companies.yml` with the name and the URL of the company's **official careers page**
(the address you see after clicking any job). Supported platforms: **Greenhouse, Lever, Ashby,
SmartRecruiters, Workday** - detected from the URL.

```yaml
  - {name: Stripe, url: "https://boards.greenhouse.io/stripe"}
  - {name: NVIDIA, url: "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
     h1b_history: "Files H-1B petitions", h1b_note: "my note"}      # employer-level notes, own column
```

```
python -m jobmon --check          # does every company work? how many postings, requests, throttles?
python -m jobmon --only stripe    # one company; writes output/jobs_partial.xlsx (never touches jobs.xlsx)
```

A company on a fully custom careers site can't be read; it shows as **unsupported** in the Run Summary.

## The workbook

**Jobs** (newest first, filters on, header frozen). The first six columns are the core:
Company, Role, Date Posted, Location, Experience Required, Job Link. Then:

| Column | Meaning |
|---|---|
| Sponsorship / Action / Sponsorship Note | what the posting says about visas, what to do about it, and the exact sentence it came from |
| Status | `New`, `Updated`, `Reposted`, `Seen before`, or `Carried over` (see below) |
| Employer H-1B History | your own employer-level notes from `companies.yml` - kept apart from the job's own policy |
| My Status | `applied` / `saved` from `tracking.csv` |
| Similar Openings | other rows from the same company with the same title but different requirements (kept separate on purpose) |
| Requisition(s), Job ID(s) | the platform's requisition numbers and DataHawk's stable ids (use these in `tracking.csv`) |
| First Seen, Last Checked | when DataHawk first saw the job / last confirmed it. **Last Checked is old = that company wasn't reachable.** |
| Relevance Score, Matched Keywords | why it was judged data-related |

**Excluded (sponsorship)** - jobs removed by your sponsorship rule, with the sentence that triggered it, so you can audit it.
**Recently Closed** - jobs that disappeared from a *complete* listing in the last 7 days.
**Run Summary** - per company: status, postings read, matches, requests, retries, HTTP 429 count, seconds waited,
cache hits, descriptions loaded/pending, the last error seen, notes, and why jobs were dropped.

### Company status
`ok` complete - `partial` something is missing (rate-limited part-way, a cap was hit, descriptions still pending) -
`error` nothing could be read - `deferred` the platform's time budget ran out, this company goes first next run.
**A company is only `ok` if its whole list was read.** For anything else its earlier results stay in the
workbook, marked **Carried over**, and nothing is marked closed on the strength of an incomplete list.

## Sponsorship labels

| Label | Action |
|---|---|
| H-1B transfer supported | High priority |
| Sponsorship available (visa type not stated) | Verify |
| Not mentioned | Consider applying |
| Ambiguous / conditional ("may sponsor", "case by case", or the posting contradicts itself) | Manual review |
| No sponsorship | Low priority |
| US citizen / PR only (also security clearance) | Review eligibility |
| Description unavailable | Verify manually |

A negated statement ("we do **not** accept H-1B transfers") is never read as support. Statements are judged
one clause at a time. By default `No sponsorship` and `US citizen / PR only` go to the *Excluded* sheet
(`exclude_labels` in `rules.yml`; set it to `[]` to keep them inline).

## How filtering works (all in `rules.yml`)

0. **Fresh** - posted within `max_age_days` (default 2). No date on the posting: kept (`include_unknown_date`).
1. **US only** - roles with only non-US locations are dropped; a multi-location role keeps its US cities.
2. **Full-time only** - no intern / co-op / contract / part-time / temporary; no director / VP titles.
3. **Data-related** - the title matches `title_match_patterns`, or the description scores at least `min_score`.
4. **Experience** - only the *required* section counts; "Preferred / Nice to have / a plus" years are ignored.
   Kept when the required minimum is <= `max_years` (6) and the range reaches `min_years` (1).
5. **Sponsorship** - see above.

### Same role in several cities
Postings are merged into one row **only with evidence they are the same role**: same company and title, same
experience, same sponsorship statement, same employment type **and** near-identical description text. Anything that
differs - e.g. one requisition offers sponsorship and another doesn't - stays a separate row, each with its own link.
Postings with too little text to compare are never merged. Every posting remains its own record in the database.

## How Workday is read (and why it used to fail)

Workday rate-limits shared cloud addresses such as GitHub's, and it answers HTTP **429**. Earlier versions called
every Workday company at the same moment, retried once, and gave up. Now:

* **One request at a time, 2.5 s apart, for all of Workday** (`platform_limits`). When one request is throttled,
  the *whole platform* pauses - not just that request.
* **Exponential backoff with random jitter** (4 s, 8 s, 16 s ... up to 60 s), up to 5 tries. A server's
  **`Retry-After`** header always wins; if it asks for more than 2 minutes, DataHawk stops for this run rather than hanging.
* **One pass over the US list instead of ten overlapping keyword searches** with a 100-job cap each. When the list is
  newest-first (checked, not assumed - the head of the list must be fresh and stay in order) it stops as soon as the
  rest is older than your freshness window. Otherwise it reads on, up to `workday_max_list_jobs`; if that cap is hit the
  company is reported `partial`, never `ok`.
* **Descriptions are cached** in the database and re-downloaded only when a posting's title/locations/requisition change
  or after `cache_ttl_days`. Strongest candidates (title match, newest) are downloaded first.
* **Unfinished work is remembered.** Descriptions that couldn't be loaded (throttled, per-company limit, time budget) are
  saved as pending and retried next run. Until then the job is listed only if its *title* clearly matches, and is labelled
  `Description unavailable` - never `Not mentioned`.
* **Time budget:** after 75 minutes (`time_budget_seconds`) remaining Workday companies are `deferred`; the
  longest-unchecked go first next run, so everything gets its turn.

**If a Workday company still fails**, open the Run Summary: *HTTP 429* + *Last error seen* (it records the status,
`Retry-After` and the start of the response body) tell you whether it's throttling (raise `min_interval_seconds`),
a hard block (a 403 or an HTML page - then that site refuses cloud IPs and only an agent or a different runner will
reach it), or a wrong URL (404).

## The database

`data/datahawk.db` (SQLite) holds every job's history: first seen, last seen, changes, closed date, reposts, cached
descriptions, per-company status, and your tracking marks. The workflow commits it after each run - **a runner is
temporary, so without the commit DataHawk would forget everything**. It stays small (descriptions are stored only for
Workday / SmartRecruiters candidates, compressed, and pruned), but each commit adds a few KB to the repo history.
It is plain SQLite: `sqlite3 data/datahawk.db "select company, title, first_seen from jobs where eval_status='match'"`.

## tracking.csv

```
job_id,status,note
example-bank:greenhouse:12345,applied,sent resume 12/21
other-co:lever:abc-123,rejected,wrong level
```
`applied` / `saved` show in **My Status**; `rejected` / `skip` hide the job from the Jobs sheet.

## Schedule

`.github/workflows/job_monitor.yml` runs at 23:07 UTC (4:07 PM Arizona time) and on manual dispatch (GitHub cron is UTC and
ignores daylight saving). The commit step runs even when the run fails, so carried-over results and failure counts are kept.

## Using an AI agent as well

`agent_prompt.md` is a ready-to-paste prompt for a general agent (ChatGPT scheduled tasks, Meta Muse, ...) - handy for
companies on custom sites that this code can't read.

## Tests

```
pip install pytest
python -m pytest tests -q
```

## When a site keeps answering HTTP 429

Workday tenants differ a lot in how strict they are (in one real run Salesforce answered 104 requests without a single
429 while others refused the very first one). DataHawk therefore:

1. retries each request with exponential backoff and honors `Retry-After`;
2. leaves a still-throttled company alone, carries on with the others, and after `retry.second_try_after_seconds`
   (default 240s) tries it **once more in the same run** (`second_try_rounds: 0` turns this off);
3. keeps what it already read and finishes the rest next run (status `partial`, earlier jobs "Carried over").

The Run Summary's *Last error seen* column now shows the block page's title and the answering server's headers
(for example `Server=AkamaiGHost`). If a tenant never works from GitHub Actions, that text tells you whether it is a
rate limit or an outright block - an outright block needs a different IP (a self-hosted runner), not more retries.
