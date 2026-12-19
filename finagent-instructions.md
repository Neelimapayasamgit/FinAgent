# finAgent: Cloud Cost Monitoring Agent (AWS + GCP)

Build and operating instructions. This file is the single source of truth for what the agent does, how it is built, and the rules any future change must follow.

> Status: AWS implemented and tested on synthetic multi-account data and mocked AWS (`pytest -q`). GCP reader built but disabled until a billing export is available in S3.

---

## 1. Goal

A Python agent that:

1. Reads cost and usage reports (AWS CUR; later GCP billing export) from S3.
2. Analyzes cost: trends, top spenders, movers, anomalies, and breakdowns by account, service, region and tag.
3. Emails **weekly** and **monthly** cost reports, and produces a **6-month historical comparison in Excel**.
4. Monitors **Savings Plans and Reserved Instances in every linked account**. It sends utilization and coverage alarms and expiry/renewal reminders.
5. Detects **unused and idle resources** in every linked account, with real monthly cost and a suggested cleanup command.
7. Produces a **leadership dashboard** (one self-contained HTML page + JSON snapshot) that answers: are our Savings Plans/RIs used, what should we buy/renew/not renew, and where do commitments live across accounts.
6. Sends **savings recommendations** and **budget** alerts.

Runs from a laptop (Windows, AWS SSO) or as **Kubernetes CronJobs**. Code lives in one folder / git repository.

---

## 2. Environment facts (fill in for your organization)

| Item | Value |
|---|---|
| Management (payer) account | `<management-account-id>`, with `<n>` linked accounts |
| CUR bucket | `<your-cur-bucket>` (`<region>`) |
| CUR format / prefix | CUR 2.0 (Data Exports) or legacy CUR (CSV.gz / Parquet). `prefix` = the folder above the billing periods, e.g. `<management-account-id>/cur/<report-name>/`; `python -m finagent.main discover` lists what it finds |
| Linked accounts | from AWS Organizations (`ListAccounts`), or `aws.account_names` in config |
| SSO start URL (laptop) | `https://<your-sso-portal>.awsapps.com/start` |
| Service user (laptop) | an SSO user with the read-only finAgent permission set in every account (§9). Sign-in happens in the user's own browser via `aws sso login`; passwords are never stored in config or code |
| Savings Plans / RIs | wherever they were bought: management account and/or linked accounts (all are read from the payer CUR) |
| Access model | Read-only credentials in the management account. A read-only role (`FinAgentReadOnly`) in each linked account, needed only for the unused-resource scan |

---

## 3. Tech stack

| Concern | Choice |
|---|---|
| Language | Python 3.11+ (tested on 3.12/3.13, Windows and Linux) |
| Data | `duckdb` (SQL over Parquet/CSV), `pandas`, `pyarrow` |
| AWS | `boto3` (S3, Cost Explorer, Organizations, STS, EC2, ELB, RDS, ElastiCache, DynamoDB, Lambda, Logs, CloudWatch) |
| Reports | `jinja2` HTML email + `matplotlib` PNG charts (inline CID), `openpyxl` Excel |
| Email | AWS SES (default) or SMTP |
| State | Alert dedup: SQLite (on PVC) / S3 JSON / DynamoDB. History aggregates: local folder (on PVC) or S3 |
| Packaging | `requirements.txt`, `pyproject.toml`, `Dockerfile` (non-root, no runtime downloads) |
| Deploy | Kubernetes CronJobs (`k8s/finagent.yaml`) with IRSA / Pod Identity |
| Tests | `pytest`, synthetic multi-account CUR generator, `moto` for mocked AWS |

---

## 4. Data sources and multi-account rules

### 4.1 AWS CUR (primary source)
- The **payer CUR contains every linked account's line items**, including RIs bought in child accounts. One reader covers the whole organization. Group by `line_item_usage_account_id`.
- Supports **CUR 2.0** (Data Exports, `BILLING_PERIOD=YYYY-MM/`) and **legacy CUR** (CSV.gz or Parquet, `YYYYMMDD-YYYYMMDD/` or `year=/month=` folders). Legacy column names (`lineItem/UnblendedCost`) are normalized to CUR 2.0 names (`line_item_unblended_cost`).
- **Use only the latest version of each billing period.** Read the newest manifest's file list. Without a manifest, use the newest assembly folder. Never append versions (that double-counts).
- `prefix` may be empty: the agent then lists the whole bucket to auto-discover export folders (slow on big buckets). **With `prefix` set it lists only the folders of the needed billing periods** (CUR 2.0 `BILLING_PERIOD=`, legacy Parquet `year=/month=`, legacy CSV/manifest `YYYYMMDD-YYYYMMDD/`).
- Legacy CUR has no account names. Names come from `aws.account_names`, else from AWS Organizations (`ListAccounts`).
- **Missing data never produces a report.** If CUR files can't be read (e.g. no `s3:GetObject`), daily/weekly/monthly/history jobs stop with a clear message naming the missing permission, and the job exits non-zero.
- Files are downloaded to `./cache/cur` with short hashed names (Windows path-length safe) and reused while the S3 ETag is unchanged.

**Amortized (effective) cost rule.** All reported money uses this rule, matching Cost Explorer's "Amortized costs" view:

| line_item_line_item_type | counted as |
|---|---|
| Usage, Tax, Credit, Refund, Fee | `line_item_unblended_cost` |
| SavingsPlanCoveredUsage | `savings_plan_savings_plan_effective_cost` |
| DiscountedUsage | `reservation_effective_cost` |
| SavingsPlanNegation, SavingsPlanUpfrontFee, RI upfront Fee | 0 |
| SavingsPlanRecurringFee | unused part: `total_commitment_to_date − used_commitment` |
| RIFee | unused part: `unused_amortized_upfront_fee + unused_recurring_fee` |

> When comparing with the console, use Cost Explorer → **Amortized costs**. Unblended numbers will differ.

### 4.2 Cost Explorer (from the payer account = org-wide)
SP utilization details, RI utilization by subscription (EC2, RDS, ElastiCache, OpenSearch, Redshift, MemoryDB), SP/RI coverage, SP and RI purchase recommendations, and EC2 rightsizing. Each request costs **$0.01**, and responses are cached per day. If CE fails, the agent falls back to CUR-only numbers and shows a banner.

### 4.3 Live AWS APIs (unused-resource scan)
Organizations `ListAccounts` → `sts:AssumeRole` into `FinAgentReadOnly` in each linked account → paginated describe calls + CloudWatch `GetMetricData` (batches of 500). The management account is scanned with the agent's own credentials.

### 4.4 GCP (disabled until data is available)
Detailed billing export (BigQuery → GCS → S3) as Parquet/JSONL. Net cost = `cost + SUM(credits.amount)`. CUD utilization is estimated per project and region as `|CUD credits| ÷ commitment fees`. CUD expiry dates still need the Compute API (`regionCommitments.aggregatedList`), which is not built yet.

---

## 5. Project layout (one folder / git repository)

```
finAgent/
├── finagent/
│   ├── main.py              # CLI entrypoint (also the container ENTRYPOINT)
│   ├── jobs.py              # Agent: data loading, daily / weekly / monthly / history jobs
│   ├── config.py, models.py
│   ├── aws/
│   │   ├── cur.py           # CUR discovery, latest-version selection, download cache, DuckDB view, effective cost
│   │   ├── aggregates.py    # incremental monthly aggregate store (history reuse)
│   │   ├── cost_explorer.py # failure-tolerant, cached CE wrapper
│   │   ├── commitments.py   # SP/RI inventory, utilization, coverage (CUR + CE merged)
│   │   ├── recommendations.py
│   │   └── resources.py     # unused / idle resource scanner (all accounts)
│   ├── gcp/billing.py
│   ├── analysis/            # summary.py (periods, movers, forecast), anomalies.py, current_month.py (MTD + commit decisions)
│   ├── alerts/              # rules.py, state.py (dedup)
│   ├── reporting/           # charts.py, render.py, excel.py, dashboard.py, weekly_leadership.py, svg.py, pdf.py, templates/*.j2
│   └── notify/              # email.py (SES/SMTP, off unless enabled), google_chat.py, publish.py (Drive / S3 / link)
├── tests/                   # make_sample_cur.py, test_agent.py, test_resources.py
├── k8s/finagent.yaml        # Namespace, ServiceAccount, ConfigMap, PVC, 3 CronJobs
├── k8s/iam-policy.json      # management-account role policy
├── k8s/child-account-role.yaml  # CloudFormation StackSet: FinAgentReadOnly in linked accounts
├── config.example.yaml      # template (committed)
├── config.yaml              # real config (git-ignored)
├── config.sample-data.yaml  # offline sample run
├── aws-sso-config.example   # AWS CLI SSO profile template (start URL filled in)
├── run_report.ps1 / run_monthly.ps1 / schedule_tasks.ps1   # laptop runs + Windows Task Scheduler
├── Dockerfile, requirements.txt, pyproject.toml, README.md
└── finagent-instructions.md # this file (SPEC.md is a copy)
```

Git ignores `cache/`, `out/`, `state/`, `sample_data/`, `config.yaml`, `.env`.

---

## 6. Features

### 6.1 Cost analysis
For any period vs. the previous one: total, change ($ and %), by cloud, by account, by service, by region, by tag (`aws.tag_keys`), top movers up and down, daily series, untagged share, realized commitment savings, month-to-date spend and an end-of-month forecast (last-7-day run-rate).

### 6.2 Weekly report: Tuesday 09:00 IST
Previous Mon–Sun (Tuesday, so Sunday is fully in the CUR). KPIs, narrative bullets, 4-week daily chart, accounts, services, movers, spikes, SP/RI table (utilization pill, savings, expiry), unused resources, top 10 recommendations, tag showback. Attachments: account×service CSV and `unused_resources.csv`.

### 6.3 Monthly report: 3rd of the month 09:00 IST
Previous calendar month (AWS keeps adjusting month-end data for about 2 days). Same sections plus a 6-month trend chart and up to 30 recommendations. Attachments: CSV, `commitments.csv`, `recommendations.csv`, **the 6-month history workbook**.

### 6.4 6-month historical comparison (Excel)
- `run --job history` (on demand) or attached to every monthly email.
- **Sheet "6-Month Comparison"**: every comparison on one sheet, covering totals by cloud, accounts, services (top 20 + Other), regions, each tag key, and SP/RI savings (on-demand value, cost at commitment rates, unused commitment, net savings, savings rate, utilization). Month columns hold values. Change vs previous month ($, %), 6-month change and monthly average are **live Excel formulas**. Includes a stacked chart and is set to print landscape, fit to width.
- **Sheet "Monthly Data"**: raw monthly rows for pivots. **Sheet "Unused Resources"** when the scan ran.
- Covers the **6 complete months before the run month**.

**Incremental rule (required):** history must reuse months already processed and only add new ones.
- Each month is reduced once to a daily aggregate and saved in the **history store** with a signature: SHA-1 of every CUR file's key + ETag, plus the tag keys and account-name config.
- Next run: signature unchanged → reuse the saved aggregate (no download). Signature changed (AWS restated the month: credits, refunds, late adjustments) → rebuild that month only. Month missing → build once.
- Only the **previous + current month** are loaded from raw CUR on each run, because commitments, recommendations and resource pricing need line-item detail. The previous month is saved to the store too, so next month's history reuses it.
- After a month's aggregate is saved, its raw CUR files are deleted from `./cache/cur`.
- `python -m finagent.main history-status` lists saved months (total, rows, source files, saved time).
- Store backend: `history_store.backend: local` (`./cache/aggregates`; on Kubernetes `/data/cache/aggregates` on the PVC) or `s3` (`s3_bucket`, `s3_prefix`; needs `s3:GetObject`/`s3:PutObject`).
- Steady state: a history or monthly run downloads only about 2 months instead of 7.

### 6.4b History is append-only (every month)
- The history store is permanent and grows each month. Months are never recomputed from scratch unless AWS changed their CUR files.
- `Agent.full_history()` = every month in the store + the months loaded this run (fresh data wins). The dashboard trend charts and the JSON snapshot use the full history. The Excel workbook shows the latest 6 complete months.
- Never delete `cache/aggregates` (or the S3 prefix). It is the history.

### 6.5 Commitment monitoring (daily 08:30 IST)
- Inventory from CUR fee rows (every account) merged with Cost Explorer (authoritative utilization and end dates). Unmatched CE items are added.
- Utilization over a 7-day window: **WARNING < 90%**, **CRITICAL < 80%**. Skipped for commitments that started inside the window.
- Coverage alerts below 80% (Compute SP, RDS, ElastiCache).
- Expiry reminders at **90/60/30/14/7/1 days**, once per threshold, with renewal advice based on utilization (renew / resize / switch to Compute SP / let lapse). There is also an "expired" notice within 3 days after expiry.
- RI utilization from CUR is cost-based (RI effective cost used ÷ hourly commitment × hours), which handles size flexibility.

### 6.6 Other alerts (daily)
Budget (actual and forecast at 50/80/100%, total / per cloud / per account) and cost spikes (account+service day cost > baseline +30% and +$50; new services flagged). Alerts go out as one digest email per run (`alerts` recipients). Expiry reminders are a separate digest (`reminders`). Cooldowns: utilization 7 days, budget once per threshold per month, expiry once per threshold.

### 6.7 Savings recommendations
Sources, ranked by estimated monthly savings (min $25):
- Cost Explorer: Compute SP purchase, RDS/ElastiCache/OpenSearch/Redshift RI purchase, EC2 rightsizing/terminate.
- CUR heuristics: gp2→gp3 (~20%), idle public IPv4, previous-gen instances (~15%), NAT data-processing hotspots, EBS snapshot spend, CloudWatch Logs ingestion, steady on-demand RDS/ElastiCache (when CE is unavailable), SP coverage gap.
- Commitment hygiene: underutilized SP/RI (do not renew / exchange / shift workloads).
- Unused-resource findings (6.8).
- Savings are flagged as not fully additive.

### 6.8 Unused / idle resource detection (all linked accounts)
Read-only. Commands are suggestions; **the agent never deletes anything**.

| Check | Default rule | Cost shown |
|---|---|---|
| EBS volume | unattached ≥ 7 days | CUR, else GiB × list price |
| EBS snapshot | ≥ 90 days, source volume gone, not used by an AMI | CUR, else GiB × $0.05 (upper bound) |
| EC2 stopped | stopped ≥ 14 days | its attached EBS volumes |
| EC2 idle | running, max CPU < 2% and < 5 MB/day network out for 14 days | CUR |
| Elastic IP | not associated | CUR, else $3.65/month |
| Load balancer (ALB/NLB/CLB) | no requests/flows in 14 days, or no healthy targets | CUR, else ~$16–18/month |
| NAT gateway | < 1 MB out in 14 days | CUR, else ~$33/month |
| RDS | stopped (AWS restarts after 7 days), or zero connections for 14 days | CUR |
| ElastiCache | ≤ 2 connections (internal) for 14 days | CUR |
| DynamoDB | provisioned table, zero reads/writes for 14 days | CUR, else RCU/WCU price |
| Lambda | zero invocations for 14 days (review item) | CUR |
| CloudWatch Logs | no retention and > 50 GB stored (review item) | CUR, else $0.03/GB |

Rules:
- **Access per linked account:**
  - Laptop (recommended): **SSO mode**. The finAgent SSO user has one read-only permission set assigned in every account. Configure an AWS CLI SSO profile `finagent` (template: `aws-sso-config.example`), run `aws sso login --profile finagent` once per session, and set `resource_scan.sso.profile: finagent`. The agent then uses that profile for the management account (CUR, Cost Explorer, Organizations) and fetches credentials for every linked account with `sso:GetRoleCredentials` from the cached login. No keys, no per-account profiles.
  - Kubernetes/production: assume `FinAgentReadOnly` (StackSet role). SSO is for interactive users and is not used by pods.
  - Alternative: one CLI profile per account in `resource_scan.profiles`.
- **Accounts:** all ACTIVE Organization accounts (or `resource_scan.accounts`), minus `exclude_accounts`. If `ListAccounts` is denied, use the accounts seen in the CUR.
- **Regions:** `auto` = regions where that account had spend in the CUR over the last 30 days. Otherwise a configured list.
- **Every list call is paginated.** Resources younger than the lookback window are skipped by metric-based checks.
- **Pricing priority:** actual last-30-day cost of the resource ID from the CUR, then a labelled list-price estimate.
- Tag `finagent:ignore=true` excludes a resource. Individual checks can be turned off with `disabled_checks`.
- Failures (role missing, API denied) are collected and shown as a report banner. They never stop the job.
- Output appears in: `python -m finagent.main unused`, the weekly/monthly email section, `unused_resources.csv`, and the Excel "Unused Resources" sheet.

### 6.9 Leadership dashboard
- `run --job dashboard` writes `out/finops_dashboard_YYYYMMDD.html` and `out/finops_data_YYYYMMDD.json`. It is also attached to the monthly email. With `dashboard.email: true`, it is also emailed on its own.
- **The JSON snapshot is the contract.** `render_dashboard(snapshot)` needs nothing else, and `python -m finagent.main dashboard --from-json <file>` re-renders without AWS.
- **Self-contained:** inline CSS, inline SVG charts and a tiny hover-tooltip script. No CDN or external requests, so it works offline, as an email attachment and on locked-down clusters. Light/dark themes; print-friendly.
- **Layout (leadership first):**
  - KPI tiles: last-month spend vs previous, month forecast (vs budget), commitment net savings and savings rate, weighted utilization, unused commitment per month, total savings opportunity per month.
  - § Savings Plans & RIs: every commitment in every account, with commitment per month, a 7-day utilization meter with 80/90% ticks, net savings per month, expiry and days left (status icon + label, never color alone). Monthly utilization line (90% target) and monthly net-savings columns.
  - § Consolidated view: accounts × commitment types matrix (e.g. Compute SP in the management account; RDS, OpenSearch and ElastiCache RIs in member accounts), with commitment and savings per account, plus coverage by service vs the 80% target.
  - § Recommendations: Buy (Cost Explorer SP/RI purchase recommendations, or CUR estimates), Renewals due ≤ 120 days with renew/resize/lapse advice, Do not renew / resize (underused), Other optimizations.
  - § Spend: monthly trend, spend by account, top services (friendly names).
  - § Unused resources: total per month, per account, top items.
- **★ This month so far** (`finagent/analysis/current_month.py`):
  - MTD spend vs the same days of last month, forecast, per-account pace.
  - On-demand RDS/ElastiCache/OpenSearch instance usage this month: first seen, average instances running over the last 7 days, $/hr, run-rate.
  - **Mismatch rule:** an RI below the warning threshold plus on-demand usage of the same service in the same account and region means "family/size changed". It produces a decision card.
  - **Decision options:** stay on-demand vs 1-year RI for the new type (Cost Explorer RI recommendation for that instance type, 7-day lookback first, else a ~30% labelled estimate) vs Database Savings Plan (Cost Explorer `DATABASE_SP`, 7-day lookback, else a labelled estimate).
  - **Verdict rules:** no commitment unless the workload ran ≥ 90% of the last 7 days. Prefer the Database SP when it gives ≥ 80% of the RI saving (flexibility). Add a scheduling check for non-production accounts (uat/dev/qa/staging). Always state the sunk cost of the idle RI and "don't renew".
  - New steady on-demand database usage without an idle RI also gets a card.
  - Cost Explorer is called with SEVEN_DAYS and THIRTY_DAYS lookbacks for Database and Compute SPs and for RDS/ElastiCache/OpenSearch RIs (about 10 extra calls, $0.10 per run).
  - Database Savings Plans: AWS, launched Dec 2025. 1-year term, up to 35% off. They cover Aurora, RDS, DynamoDB, ElastiCache, DocumentDB, Neptune, Keyspaces, Timestream and DMS, plus OpenSearch since Mar 2026. They apply across engine, family, size and region, and can't be combined with RIs on the same usage. Requires `boto3>=1.42`.
- Charts follow the dataviz rules: one axis, thin marks with rounded data ends, recessive grid, selective direct labels, hover tooltips, and the reference palette (blue/aqua series, reserved status colors).

### 6.10 Weekly leadership report, Google Chat, Google Drive, scheduling
- **Weekly leadership page** (`finagent/reporting/weekly_leadership.py`): built by `run --job weekly` next to the weekly email preview. It shares the page shell with the dashboard.
  - Content: KPIs (week vs prior week, MTD/forecast, commitment savings this week, weighted utilization, opportunity), attention list, 4-week daily chart, accounts week-vs-week, movers, spikes, commitments by soonest expiry, top 6 recommendations.
  - Output: `out/finops_weekly_YYYYMMDD.html` + `finops_weekly_data_YYYYMMDD.json`.
- **Google Chat** (`finagent/notify/google_chat.py`): incoming webhook, cardsV2. The URL lives in env `FINAGENT_GCHAT_WEBHOOK` (never in config or git).
  - Weekly card from `weekly`, monthly card from `dashboard`. Each has key numbers, attention (max 6), biggest increases and link buttons.
  - Threads: one per year per report type (`threadKey`).
  - `--dry-run` or `enabled: false` never posts; the card JSON goes to `out/*_googlechat.json`.
  - `python -m finagent.main chat --message` tests the webhook.
- **Publishing** (`finagent/notify/publish.py`), first configured backend wins:
  - `drive_folder`: copy into a Google Drive for desktop synced folder; the card links the folder. No credentials.
  - `drive_api`: service-account upload to a Shared drive folder; the card links each file. Needs google-auth.
  - `link_base_url`: out/ is served somewhere.
  - `s3`: needs s3:PutObject.
- **Folders:** every run goes into a sub-folder `<run date>_<weekly|monthly>` (drive_folder, drive_api: found or created under `folder_id`, s3: key prefix). `notify.publish.subfolders: false` turns it off.
- **PDF copy:** Drive can't preview HTML, so Drive backends also get a PDF (`finagent/reporting/pdf.py`, headless Edge/Chrome, A4 landscape print CSS). The main card button opens the PDF and the HTML is offered as a download.
- **Email** is off unless `email.enabled: true`, so runs without `--dry-run` only post to Chat and write files.
- **Jobs** accept comma lists (`--job monthly,history,dashboard`). Kubernetes monthly CronJob = `monthly,history,dashboard`, weekly = `weekly`.
- **Laptop scheduling:**
  - `run_report.ps1 -Kind weekly|monthly [-DryRun] [-Unattended]`: clears stray keys, checks SSO, runs, logs to `out/logs/`. Unattended runs never open a browser; on expired SSO or failure they post a short note to Chat.
  - `schedule_tasks.ps1` registers the Windows tasks "finAgent\Weekly report" (Tue 09:30) and "finAgent\Monthly report" (3rd 09:30).

### 6.11 Resource change tracking (weekly + monthly)
- **Why:** growth in EC2 instances, new RDS databases etc. was hard to spot from cost alone.
- **Module:** `finagent/analysis/resource_changes.py`, from CUR resource IDs (all linked accounts, no extra AWS permissions).
  - `inventory(cur, start, end)`: one row per resource × instance type: type (EC2 instance, EBS volume/snapshot, RDS instance, Aurora cluster, ElastiCache node, OpenSearch domain, load balancer, NAT gateway, EKS, Lambda, DynamoDB, S3 bucket, EFS, MSK, Redshift, DocumentDB, SageMaker, public IPv4/EIP), account, region, first/last seen, instance hours (capped at 24 per resource per day, so SP/RI/on-demand split lines aren't double counted), effective cost.
  - `compare(now, prev, ...)`: fleet (average running instances by account × type × class, |Δ| ≥ 0.25, monthly cost impact), new / removed resources (≥ $1 in the period), counts by type, totals. EC2 instances living < 72 h are summarized as "short-lived EC2".
- **Periods:** weekly = last Mon–Sun vs the week before; monthly = last full month vs the month before.
- **Storage:** monthly inventories are saved as `cache/aggregates/aws_YYYY-MM.inventory.parquet` + `.inventory.json` (signature + schema version) and reused, like the history aggregates. A missing month is built once from its CUR, then the raw files are pruned.
- **Outputs:** monthly dashboard § 4b, weekly leadership page section ↻, attention bullets (fleet growth or new resources ≥ $300/mo), one line on the Google Chat cards, snapshot JSON key `resource_changes`.

---

## 7. Configuration (`config.yaml`)

Copy `config.example.yaml`. Main keys:

```yaml
aws:
  cur: {source: s3, bucket: <your-cur-bucket>, prefix: ""}
  use_cost_explorer: true
  account_names: {"<management-account-id>": management}   # add linked accounts if the CUR has no names
  tag_keys: [team, env, project]
resource_scan: {enabled: true, role_name: FinAgentReadOnly, regions: auto, lookback_days: 14, ...}
history_store: {backend: local, path: ./cache/aggregates}
dashboard: {title: "Cloud Cost & Commitments", organization: "<Your Org>", email: false}
budgets: {monthly_total: 0, per_cloud: {}, per_account: {}, alert_thresholds_pct: [50, 80, 100]}
commitments: {utilization: {warning_pct: 90, critical_pct: 80, evaluation_window_days: 7}, coverage: {target_pct: 80}, expiry_reminder_days: [90, 60, 30, 14, 7, 1]}
anomalies: {daily_spike_pct: 30, min_abs_increase: 50, baseline_days: 14}
recommendations: {min_monthly_savings: 25, sp_term: ONE_YEAR, sp_payment_option: NO_UPFRONT, lookback_days: THIRTY_DAYS}
email: {provider: ses, from: ..., recipients: {weekly: [], monthly: [], alerts: [], reminders: []}}
state: {backend: sqlite, sqlite_path: ./state/finagent.db}
output_dir: ./out
```

Secrets never go in config: AWS credentials come from an SSO login, env vars, a profile, or IRSA, and the SMTP password from env vars named in `email.smtp`.

---

## 8. CLI

```powershell
python -m finagent.main discover                      # periods, export folders, latest-version files
python -m finagent.main run --job daily               # alerts + reminders (add --dry-run to only write ./out)
python -m finagent.main run --job weekly --dry-run
python -m finagent.main run --job monthly --dry-run
python -m finagent.main run --job history --dry-run   # 6-month Excel (incremental)
python -m finagent.main run --job dashboard --dry-run # leadership dashboard HTML + JSON snapshot
python -m finagent.main dashboard --from-json out/finops_data_YYYYMMDD.json   # re-render, no AWS
python -m finagent.main history-status                # months saved in the history store
python -m finagent.main commitments                   # SP/RI inventory, all accounts
python -m finagent.main recommendations
python -m finagent.main unused                        # unused resources, all accounts
```

Options: `--config path`, `--asof YYYY-MM-DD`. Environment equivalents: `FINAGENT_CONFIG`, `FINAGENT_JOB`, `FINAGENT_DRY_RUN`, `FINAGENT_LOG_FORMAT=json|text`, `FINAGENT_LOG_LEVEL`.

On Windows PowerShell, set credentials with `$env:AWS_ACCESS_KEY_ID="..."` (not `export`). Temporary session keys expire, so refresh them before a run.

Runs log progress: objects listed, total download MB, files ready, months reused or rebuilt.

---

## 9. Deployment (Kubernetes)

| CronJob | Schedule (Asia/Kolkata) | Job |
|---|---|---|
| finagent-daily | 08:30 every day | `run --job daily` |
| finagent-weekly | Tue 09:00 | `run --job weekly` |
| finagent-monthly | 3rd 09:00 | `run --job monthly` (includes history workbook) |

- One image (`Dockerfile`), config from ConfigMap at `/etc/finagent/config.yaml`, PVC at `/data` (CUR cache, history aggregates, alert state, dry-run output). Logs are JSON on stdout. A job exits non-zero if any step fails.
- AWS access: IRSA / EKS Pod Identity role in the management account with `k8s/iam-policy.json`. On non-EKS clusters, use the `finagent-aws` secret.
- Linked accounts: deploy `k8s/child-account-role.yaml` once as a service-managed StackSet (auto-deploys to new accounts).
- Stateless pods: set `state.backend: s3` and `history_store.backend: s3`.

### SSO permission set (laptop; same set in all accounts, read-only)
File: `k8s/sso-permission-set-policy.json` (generic: no account IDs). It is created once in IAM Identity Center (management account) and **assigned to all accounts**. Permission sets are not inherited automatically; each account needs the assignment, but all accounts can be selected in one step.
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Sid": "CurBucketList", "Effect": "Allow", "Action": "s3:ListBucket",
     "Resource": "arn:aws:s3:::<your-cur-bucket>"},
    {"Sid": "CurBucketRead", "Effect": "Allow", "Action": "s3:GetObject",
     "Resource": "arn:aws:s3:::<your-cur-bucket>/<management-account-id>/cur/*"},
    {"Sid": "CostExplorerRead", "Effect": "Allow", "Resource": "*", "Action": [
      "ce:GetSavingsPlansUtilizationDetails", "ce:GetSavingsPlansCoverage", "ce:GetSavingsPlansPurchaseRecommendation",
      "ce:GetReservationUtilization", "ce:GetReservationCoverage", "ce:GetReservationPurchaseRecommendation",
      "ce:GetRightsizingRecommendation"]},
    {"Sid": "OrganizationsRead", "Effect": "Allow", "Action": "organizations:ListAccounts", "Resource": "*"},
    {"Sid": "UnusedResourceScanRead", "Effect": "Allow", "Resource": "*", "Action": [
      "ec2:DescribeInstances", "ec2:DescribeVolumes", "ec2:DescribeSnapshots", "ec2:DescribeImages", "ec2:DescribeAddresses",
      "ec2:DescribeNatGateways", "elasticloadbalancing:DescribeLoadBalancers", "elasticloadbalancing:DescribeTargetGroups",
      "elasticloadbalancing:DescribeTargetHealth", "rds:DescribeDBInstances", "elasticache:DescribeCacheClusters",
      "dynamodb:ListTables", "dynamodb:DescribeTable", "lambda:ListFunctions", "logs:DescribeLogGroups", "cloudwatch:GetMetricData"]}
  ]
}
```
Add `kms:Decrypt` on the bucket key if the CUR bucket uses SSE-KMS.

### IAM summary
- Management role: S3 read on the CUR bucket. `ce:Get*` (utilization, coverage, recommendations, rightsizing). `savingsplans:Describe*`, `organizations:ListAccounts`. `sts:AssumeRole` on `arn:aws:iam::*:role/FinAgentReadOnly`. Read-only describe actions + `cloudwatch:GetMetricData` for its own scan. `ses:SendRawEmail`. Add `s3:PutObject` if the s3 state/history backend is used.
- Linked-account role `FinAgentReadOnly`: describe/list actions for EC2, ELB, RDS, ElastiCache, DynamoDB, Lambda, Logs + `cloudwatch:GetMetricData`. It trusts only the management-account finAgent role (optional ExternalId).

---

## 10. Non-functional rules

- Read-only towards AWS. Never modify, buy or delete resources.
- Idempotent: re-running a job gives the same report and does not resend alerts inside their cooldown.
- One failing source (CE, a linked account, GCP) must not block the rest. Show a banner instead.
- Money is rounded only at display time. Dates are UTC internally and displayed in Asia/Kolkata.
- Analyse up to yesterday (or the newest day in the CUR if it lags).
- Keep history incremental (6.4). Never reprocess closed months whose CUR files are unchanged.
- Excel output: Arial, formulas for derived columns, zero formula errors (checked with LibreOffice recalculation in tests/dev).

---

## 11. Testing

- `python tests/make_sample_cur.py sample_data/cur` generates a 4-account CUR 2.0 sample (Jun–Dec 2026), with the SP in the management account, RDS/ElastiCache RIs in child accounts, an underused SP and RI, expiries at 60/30 days, a SageMaker spike, and resource IDs with added/removed EC2 and RDS resources for the change tracker.
- `pytest -q` runs 34 tests: column normalization, multi-account commitments, effective cost, alert thresholds and dedup, report rendering, recommendations, history workbook, **incremental history reuse/rebuild**, **period-targeted S3 listing on a legacy-Parquet payer layout and a clear AccessDenied error**, **SSO mode fetching per-account credentials from one cached login**, **dashboard snapshot/render (SP in management account, RDS/OpenSearch/ElastiCache RIs in member accounts, self-contained HTML)**, **history that keeps growing across runs**, **current-month mismatch detection (r5 RI idle after an r7 upgrade) with the option table**, **weekly leadership page, Google Chat cards/posting (mocked webhook), Drive folder copy, Drive API multipart upload (mocked), PDF export via headless Chrome, email switch, job lists**, the **unused-resource scan across a management + linked account with mocked AWS (moto)**, and **resource-change tracking (new staging EC2s and a new prod RDS week-over-week, an RDS r5→r7g class change, a new/retired EC2 month-over-month, inventory store reuse, no double counting of split instance hours)**.
- Verified: weekly total matches an independent recalculation to the cent, the legacy CSV CUR gives identical results, and the history workbook recalculates with 0 errors.

---

## 12. Setup checklist for a new organization

1. Enable a CUR export (CUR 2.0 Data Export or legacy CUR, Parquet recommended) in the management account to an S3 bucket.
2. Copy `config.example.yaml` to `config.yaml` and fill in the `<placeholders>` (bucket, prefix, organization name, recipients, budgets).
3. Grant read access: `s3:ListBucket` + `s3:GetObject` on the CUR prefix (plus `kms:Decrypt` if SSE-KMS), Cost Explorer read, `organizations:ListAccounts` (§9).
4. Run `python -m finagent.main discover`, then `run --job weekly --dry-run`, and compare with the Cost Explorer amortized view.
5. Optional: fill `account_names` if the CUR has no account names (legacy CUR) and Organizations is not readable.
6. Optional: deploy the `FinAgentReadOnly` StackSet (`k8s/child-account-role.yaml`) so the unused-resource scan covers all linked accounts.
7. Optional: email (SES sender/domain verified, or SMTP), Google Chat webhook (env var), Google Drive publishing.
8. GCP: enable once the billing export is in S3.
9. Build and push the image, and apply `k8s/finagent.yaml`.
