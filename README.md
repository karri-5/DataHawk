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
   The default window is 1 day (today and yesterday, about 24 hours), so the first run only shows very recent jobs. For a one-off backlog fill in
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

0. **Fresh** - posted within `max_age_days` (default 1: today and yesterday). No date on the posting: kept (`include_unknown_date`).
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

* **One request at a time, 2.5 s apart, for each Workday site** (`platform_limits`). When one request is throttled,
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

## Speed vs. politeness

Workday is read four companies at a time, but each company's own site still sees at most one request every 2.5
seconds (`per_host: true` under `platform_limits.workday` in `rules.yml`). Raise `parallel_companies` to go faster;
lower it, or raise `min_interval_seconds`, if the Run Summary shows more HTTP 429s. A site that throttles is paused
on its own and does not slow the others.

## When Workday blocks GitHub ("Security Check", Cloudflare)

Many Workday sites sit behind Cloudflare, which shows a "Security Check - Enable JavaScript and cookies" page to
requests from cloud datacenters such as GitHub Actions. That is a block, not a rate limit: waiting does not help.
DataHawk now recognizes it, stops after one request per company (status `error`, message `BLOCKED ...`) and moves on,
so a blocked Workday no longer slows the run. Greenhouse, Ashby and SmartRecruiters are unaffected.

**Test whether your own network is allowed** (one command, from your laptop; `200` means yes):

    curl -s -o /dev/null -w "%{http_code}\n" -X POST -H "Content-Type: application/json" -H "Accept: application/json" \
      -d '{"appliedFacets":{},"limit":1,"offset":0,"searchText":""}' \
      https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs

**If it prints 200, run DataHawk from your own computer** (home IPs are trusted far more than cloud IPs):

    pip install -r requirements.txt
    python -m jobmon            # writes output/jobs.xlsx, remembers history in data/datahawk.db

Schedule that line with cron (Linux/macOS) or Task Scheduler (Windows), or install a GitHub *self-hosted runner* on
that machine and change `runs-on: ubuntu-latest` to `runs-on: self-hosted` in `.github/workflows/job_monitor.yml`.
Keep the GitHub schedule for Greenhouse/Ashby/SmartRecruiters if you like; the two can share the same database file
only if you commit it, so pick one place to run everything.

## Tuning what counts as "data-related" (the description decides)

Companies call data engineers many things, so a job is judged mainly by what its **description** says:

* **Title match** (`title_match_patterns`): clearly data titles ("Data Engineer", "Analytics Engineer" ...) pass at once.
* **Description match, any title**: total score >= `min_score` (6) **and** at least `min_core_hits` (2) keywords marked
  `core: true` (ETL, data pipelines, data warehouse, data modeling, Airflow/dbt, data governance ...). Naming tools such
  as SQL, Snowflake or Spark is not core, so a job that only lists tools does not qualify.
* **`min_strong_hits` (1)**: at least one of the core keywords must be a *strong* one (pipelines, ETL, warehouse,
  modeling, Airflow/dbt ...). Governance-style phrases alone ("data quality") are not enough.
* **`vetoes`**: pre-sales / quota / account-executive language blocks the description path entirely (a clear data title
  still passes), which removes pitch-style "Solutions Engineer" postings.
* **`stack_searches`**: boolean searches over the description, any title. Each search is groups joined by AND, phrases
  inside a group joined by OR, e.g. `(dbt OR Airflow OR Databricks OR Snowflake) AND (pipelines OR ETL)`. Three are
  included (modern data stack, governance as engineering, Microsoft data ecosystem); add your own in `rules.yml`.
  Vetoes still apply, so pre-sales text cannot qualify. The matching search is shown in *Matched Keywords*.
* **`penalties`**: sales / pre-sales / demo / proof-of-concept language subtracts from the score, which filters
  customer-facing "Solutions Engineer" roles without banning their titles.
* `exclude_title_patterns`: only clearly non-data jobs (internships, directors, marketing, sales, recruiting).
* `description_title_patterns`: optional; leave empty so any title can qualify. `experience.max_years` (5) and
  `freshness.max_age_days` (1 = today and yesterday; most sites give a date without a time) are set in the same file.
* To see why a job was kept or dropped, check the "Dropped because..." column in the Run Summary.


## Supported platforms and finding the others

Greenhouse, Lever, Ashby, SmartRecruiters, Workday and **Oracle HCM** ("Candidate Experience" sites such as JPMorgan,
Goldman Sachs, BNY). The Oracle reader is built from Oracle's public job-board interface but has **not been verified
against the live sites** - confirm each with `python -m jobmon --check --only "JPMorgan"` before trusting it.

For companies still `enabled: false`, run (on your own computer):

    python -m jobmon.discover            # dry run: which of them use a supported platform, and what else they use
    python -m jobmon.discover --write    # enable the confirmed ones in companies.yml

It tries the public APIs of the supported platforms under likely names and reads each careers page for platform
links. A board found under a guessed name can belong to a different company, so check the job count and sample title
it prints before using `--write`.
