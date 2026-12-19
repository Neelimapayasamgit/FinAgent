# finAgent: AWS cloud cost and commitment monitoring

finAgent reads the AWS Cost and Usage Report (CUR) of your **management (payer) account**, which covers every linked account in the AWS Organization. From it, finAgent:

| Output | What leadership / the team gets | How |
|---|---|---|
| **Leadership dashboard** | One HTML page: Savings Plan and RI utilization, consolidated commitments across all accounts, buy/renew/don't-renew recommendations, spend trend, unused resources | `run --job dashboard` |
| **6-month history (Excel)** | All comparisons on one sheet, with live Excel formulas | `run --job history` |
| **Weekly report email** | Last Mon–Sun: spend, movers, spikes, commitments, top recommendations | `run --job weekly` |
| **Monthly report email** | Last month, plus the Excel and the dashboard as attachments | `run --job monthly` |
| **Daily alerts** | SP/RI utilization alarms, coverage, budget, cost spikes; expiry reminders at 90/60/30/14/7/1 days | `run --job daily` |
| **Resource changes** | What was added, removed or resized compared with the previous week / month: EC2 instances, RDS databases, ElastiCache, OpenSearch, load balancers, NAT gateways, EKS, volumes and more, in every account | in `weekly` and `dashboard` |
| **Unused resources** | Idle/orphaned resources in every account, with their real monthly cost and a suggested cleanup command | `unused` |

finAgent is **read-only**. It never buys, changes or deletes anything in AWS.

**To use it for your organization:** copy `config.example.yaml` to `config.yaml` and replace the `<placeholders>`
(`<your-cur-bucket>`, `<management-account-id>`, `<Your Org>`, recipients), and do the same in `aws-sso-config.example`
and the `k8s/*.json|yaml` files you deploy. `finagent-instructions.md` §12 is the setup checklist. Secrets (AWS keys,
Chat webhook, Google service-account key) are read from environment variables and never go into files.

---

## 1. Quick start (Windows laptop, AWS SSO)

### 1.1 One-time setup
```powershell
cd <path-to>\finAgent
copy config.example.yaml config.yaml          # then fill in the <placeholders> (see §5)
pip install -r requirements.txt
aws configure sso --profile finagent
```
Answer the `aws configure sso` prompts:
- session name: `finagent-sso`
- start URL: `https://<your-sso-portal>.awsapps.com/start`
- SSO region: the Identity Center region
- account: your **management account ID** (`<management-account-id>`), with the read-only finAgent permission set (§6)
- default region: `us-east-1`

`aws-sso-config.example` shows the resulting `%USERPROFILE%\.aws\config`. If you picked the wrong account, run `aws configure set sso_account_id <management-account-id> --profile finagent`.

In `config.yaml` set `aws.cur.bucket` (`<your-cur-bucket>`), `aws.cur.prefix` (e.g. `<management-account-id>/cur/<report-name>/`; run `discover` to find it) and `resource_scan.sso.profile: finagent`.

### 1.2 Every session (SSO logins expire after ~8–12 h)
```powershell
aws sso login --profile finagent       # browser opens: sign in as the finAgent SSO user
python -m finagent.main discover       # check: lists the billing months found
```
Don't set `$env:AWS_ACCESS_KEY_ID` in the same window, because keys override SSO. If you set them earlier, clear them:
```powershell
Remove-Item Env:AWS_ACCESS_KEY_ID, Env:AWS_SECRET_ACCESS_KEY, Env:AWS_SESSION_TOKEN -ErrorAction SilentlyContinue
```
Every run logs `AWS credentials: sso (profile finagent)`. If it says `env` instead, old keys are still being used.

### 1.3 Produce the outputs
```powershell
python -m finagent.main run --job dashboard --dry-run    # out\finops_dashboard_YYYYMMDD.html + out\finops_data_YYYYMMDD.json
python -m finagent.main run --job history --dry-run      # out\cost_history_6_months_YYYYMM_YYYYMM.xlsx
python -m finagent.main run --job weekly --dry-run       # out\weekly_*.html (email preview, nothing sent)
python -m finagent.main run --job all --dry-run          # daily + weekly + monthly
```
`--dry-run` writes everything to `.\out` and sends no email. Open the HTML files in any browser.

---

## 2. Monthly routine

**Every month (on or after the 3rd):** open PowerShell in the finAgent folder and run

```powershell
.\run_monthly.ps1          # add -Weekly for the weekly preview too
```

The script does four things:
1. clears stray access keys
2. signs in with SSO only if the session has expired
3. runs the dashboard and the 6-month Excel
4. lists the saved months and opens the new dashboard

Then send `out\finops_dashboard_YYYYMMDD.html` (plus the Excel if needed). If PowerShell refuses to run scripts, run this once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.

| When | Run | Why |
|---|---|---|
| 3rd of each month, or later | `run --job dashboard` and `run --job history` | AWS finalizes the previous month in the first ~2 days |
| Mondays/Tuesdays | `run --job weekly --dry-run` (or let Kubernetes email it) | weekly review |
| Any time | `commitments`, `recommendations`, `unused` | quick console checks |
| Before a renewal decision | open the dashboard → **Recommendations → Renewals due** | utilization-based renew/resize advice |

### History is reused and appended every month
- **First run:** each closed month is reduced to a small summary and saved in `cache\aggregates\aws_YYYY-MM.parquet` (plus a `.json` with its signature).
- **Every later run:** saved months are **reused without downloading**. Only the previous and current month are read from the CUR, because commitments and recommendations need line-item detail.
- **Restated months:** if AWS changes a closed month's files (late credits, refunds), finAgent notices the changed ETag and rebuilds **that month only**.
- **History keeps growing:** January adds December, February adds January, and so on. The dashboard's trend charts and the JSON snapshot include **every saved month**, so history keeps growing. The Excel workbook always shows the latest 6 complete months.
- **Check what's saved:** `python -m finagent.main history-status`.
- **Keep the folder:** don't delete `cache\aggregates`. It is the history. Raw CUR downloads in `cache\cur` can be deleted at any time, and old months' raw files are pruned automatically.
- **Kubernetes / shared:** the store lives on the PVC (`/data/cache/aggregates`), or in S3 with `history_store.backend: s3`.

### Re-render the dashboard without AWS
The JSON snapshot holds every number shown on the page:
```powershell
python -m finagent.main dashboard --from-json out\finops_data_20261216.json
```

---

## 2b. Weekly leadership report, Google Chat and scheduling

### Weekly leadership report
`run --job weekly` (or `.\run_report.ps1 -Kind weekly`) writes `out\finops_weekly_YYYYMMDD.html`. It is a one-page, self-contained report for last Mon–Sun with:
- headline numbers and the "What needs attention" list
- the daily spend trend over 4 weeks
- spend by account (week vs week)
- the biggest changes and cost spikes
- commitment utilization and expiries
- the top recommendations

Its JSON is `finops_weekly_data_YYYYMMDD.json`.

### Google Chat
1. In the Chat space, open **Apps & integrations → Webhooks → Add webhook** and copy the URL.
2. Store the URL (never put it in config or git): `setx FINAGENT_GCHAT_WEBHOOK "https://chat.googleapis.com/v1/spaces/..."`, then open a new PowerShell window.
3. In `config.yaml`, set `notify.google_chat.enabled: true`.
4. Test it: `python -m finagent.main chat --message "hello from finAgent"`.

Weekly runs post a **weekly card** and monthly runs (`dashboard`) post a **monthly card**. Each card carries the key numbers, the attention list and buttons to open the reports. Runs with `--dry-run` never post; they write the card JSON to `out\*_googlechat.json`.

### Google Drive (links for the card buttons)

Each run is saved in its own sub-folder named `<run date>_<weekly|monthly>` (e.g. `2026-12-19_monthly`, `2026-12-15_weekly`) with the HTML, PDF and, for monthly, the 6-month Excel. Set `notify.publish.subfolders: false` to keep everything in one folder.
Chat webhooks can't attach files, so reports are published to Google Drive. Drive doesn't preview HTML, so a **PDF copy** is also created (headless Edge/Chrome) and the main button opens it.
- **Laptop (Google Drive for desktop):** set `notify.publish.drive_folder` to `path:` (the synced folder, e.g. `G:\Shared drives\FinOps\finAgent reports`) and `url:` (that folder's Drive link). Files are copied there, and the card shows **Open in Google Drive**.
- **Kubernetes/servers:** set `notify.publish.drive_api: {folder_id: <id>}` and create a Google service account. Add it as **Content manager** on a folder in a *Shared drive*, and point `GOOGLE_APPLICATION_CREDENTIALS` at its JSON key. Each file is uploaded and linked individually.

### Scheduling on the laptop (Windows Task Scheduler)
```powershell
.\schedule_tasks.ps1          # weekly: Tuesdays 09:30 · monthly: 3rd 09:30   (-Remove to delete)
schtasks /Run /TN "finAgent\Weekly report"   # test now; log in out\logs\
```
- The tasks run `run_report.ps1 -Unattended` as you, while you're signed in to Windows.
- They need a valid AWS SSO login, but can't open a browser. If the login has expired, the task posts "SSO login expired, run `aws sso login --profile finagent`" to the Chat space and stops.
- How long a login lasts depends on the session duration set in IAM Identity Center (ask your admin to raise it for this user).
- For fully hands-off runs, use the Kubernetes CronJobs (§7), which use an IAM role instead of SSO.

## 3. What the dashboard shows

1. **Savings Plans & Reserved Instances: are they being used?** Every active commitment in every account: monthly commitment, 7-day utilization meter (warning < 90%, critical < 80%), net savings per month, expiry with days left. Monthly utilization and net-savings trends follow.
2. **Consolidated view across accounts.** A matrix of accounts × commitment types (e.g. a Compute/EC2 Savings Plan in the management account; RDS and OpenSearch RIs in member accounts), with commitment and savings per account. Coverage by service is plotted against the 80% target.
3. **Recommendations.**
   - **Buy:** Cost Explorer Savings Plan and RI purchase recommendations (org-wide), or CUR-based estimates when Cost Explorer isn't available.
   - **Renewals due:** expiring in ≤ 120 days, with renew / resize / lapse advice.
   - **Do not renew / resize:** underused commitments.
   - **Other optimizations:** gp2→gp3, NAT, snapshots, logs, previous-gen instances.
4. **Spend:** monthly trend, spend by account, top services.
4b. **Resource changes (last full month vs the month before):** see below.
5. **Unused resources:** totals per account and the most expensive items.

**Resource changes** (monthly dashboard § 4b, and the weekly page, last Mon–Sun vs the week before):
- **Fleet size:** average running instances per account × type × instance class (EC2, RDS, ElastiCache, OpenSearch, …), before → now, with the monthly cost impact. A class change on the same database (e.g. db.r5 → db.r7g) shows as one line going down and one going up.
- **New resources** (first billed this period, with the monthly run-rate) and **removed resources** (billed last period, not this one). Auto-scaling instances that lived < 72 h are folded into one "short-lived EC2" line instead of flooding the list.
- **Counts by type** (before, now, +new / −removed).
- Growth ≥ $300/mo or new resources ≥ $300/mo also go into "What needs attention" and the Google Chat card.
- Built from the CUR resource IDs, so it covers every linked account and needs **no extra permissions**. Only resources costing ≥ $1 in the period are listed.
- Each month's resource inventory is saved next to the history (`cache/aggregates/aws_YYYY-MM.inventory.parquet`), so older months stay comparable after the raw CUR is pruned. **The first monthly run after this update downloads the month before last once (≈ the size of one month of CUR) to build its inventory;** later runs reuse it.

**★ This month so far** (below "What needs attention"):
- **Month-to-date spend** compared with the same days last month, the month-end forecast, and the on-demand database run-rate.
- **"Should we commit?" cards** for each database workload that changed this month. Example: an RDS **db.r5 RI left idle after an upgrade to an on-demand db.r7** in the same account and region. Each card shows:
  - the facts: first seen, % of time running, $/hr, monthly run-rate
  - the idle commitment and its remaining waste (an r5 RI can't cover r7)
  - an option table: **stay on-demand vs 1-year RI for the new type vs Database Savings Plan**, with the source of each figure
  - a verdict. Database Savings Plans (AWS, Dec 2025) cover RDS, Aurora, ElastiCache, DynamoDB and OpenSearch across engines, families, sizes and regions, so they survive the next upgrade. They can't be combined with RIs on the same usage.
- **On-demand database instances** running this month.
- **AWS recommendations with a 7-day vs 30-day lookback** for Database and Compute Savings Plans. The 7-day view reflects this month's changes.
- Month-to-date utilization appears under every commitment's 7-day meter.

Database Savings Plan recommendations need `boto3>=1.42`: `pip install -U -r requirements.txt`.

KPI tiles at the top: last month's spend vs the month before, this month's forecast, commitment savings, weighted utilization, unused commitment per month, and total savings opportunity per month.

All money figures are **amortized cost**, the same as Cost Explorer → *Amortized costs*. Compare in that view.

---

## 4. Command reference

```powershell
python -m finagent.main discover                     # billing periods, export folder, latest files
python -m finagent.main run --job <job> [--dry-run] [--asof YYYY-MM-DD]
       # jobs: daily | weekly | monthly | history | dashboard | all
python -m finagent.main dashboard --from-json <file> # re-render a saved snapshot
python -m finagent.main history-status               # months saved for history
python -m finagent.main commitments                  # SP / RI inventory, all accounts
python -m finagent.main recommendations              # ranked savings recommendations
python -m finagent.main unused                       # unused resources, all accounts
```
Options and environment: `--config <file>` (default `config.yaml`), `FINAGENT_CONFIG`, `FINAGENT_JOB`, `FINAGENT_DRY_RUN=1`, `FINAGENT_LOG_FORMAT=json|text`, `FINAGENT_LOG_LEVEL`.

---

## 5. Configuration (`config.yaml`)

| Section | Key settings |
|---|---|
| `aws.cur` | `bucket`, `prefix` (set the prefix on large buckets: only the needed month folders are then listed) |
| `aws` | `use_cost_explorer`, `account_names` (optional; names come from AWS Organizations), `tag_keys` |
| `resource_scan` | `sso.profile` (laptop), `role_name` (Kubernetes), `regions: auto`, thresholds, `disabled_checks`, `ignore_tag` |
| `commitments` | utilization warning/critical %, evaluation window, coverage target, expiry reminder days |
| `budgets` | `monthly_total`, `per_cloud`, `per_account`, alert thresholds |
| `dashboard` | `title`, `organization`, `email` (also email it to the monthly recipients) |
| `history_store` | `local` (`./cache/aggregates`) or `s3` |
| `email` | `provider: ses|smtp`, `from`, recipients for `weekly`, `monthly`, `alerts`, `reminders` |
| `state` | alert de-duplication store: `sqlite` (default), `s3`, `dynamodb` |

`config.yaml` is git-ignored. Commit changes to `config.example.yaml` instead.

---

## 6. Permissions (read-only)

Paste **`k8s/sso-permission-set-policy.json`** as the inline policy of the FinAgent permission set (IAM Identity Center in the management account), then assign the permission set to the FinAgent user or group in **all accounts**. Identity Center creates the same read-only role in each account. It contains no account IDs, so one policy fits every account.
- **CUR:** `s3:ListBucket` on the bucket; **`s3:GetObject`** on `…/<management-account-id>/cur/*`. Add `kms:Decrypt` if the bucket uses SSE-KMS.
- **Cost Explorer** (called in the management account, covers all accounts): `ce:GetSavingsPlansUtilizationDetails`, `ce:GetSavingsPlansCoverage`, `ce:GetSavingsPlansPurchaseRecommendation`, `ce:GetReservationUtilization`, `ce:GetReservationCoverage`, `ce:GetReservationPurchaseRecommendation`, `ce:GetRightsizingRecommendation`.
- **Organizations:** `organizations:ListAccounts`.
- **Unused-resource scan (every account):** EC2/EBS/EIP/NAT describes, ELB describes, `rds:DescribeDBInstances`, `elasticache:DescribeCacheClusters`, `dynamodb:ListTables`/`DescribeTable`, `lambda:ListFunctions`, `logs:DescribeLogGroups`, `cloudwatch:GetMetricData`.

No write permissions are needed. Email goes through SMTP or `ses:SendRawEmail` (optional).

---

## 7. Deploy on Kubernetes (later)

```bash
docker build -t <REGISTRY>/finagent:0.1.0 . && docker push <REGISTRY>/finagent:0.1.0
kubectl apply -f k8s/finagent.yaml        # Namespace, ServiceAccount, ConfigMap, PVC, CronJobs
kubectl -n finagent create job --from=cronjob/finagent-daily finagent-test-1
```
- **CronJobs (Asia/Kolkata):** daily 08:30, weekly Tue 09:00 (`weekly`: leadership page + Chat card), monthly on the 3rd at 09:00 (`monthly,history,dashboard`: Excel + dashboard + Chat card).
- **Secrets:** `finagent-secrets` holds `FINAGENT_GCHAT_WEBHOOK`. `finagent-google` holds the Drive service-account key (`sa.json`), mounted for `notify.publish.drive_api`.
- **Access:** pods use an IAM role (IRSA / EKS Pod Identity) in the management account with `k8s/iam-policy.json`, plus the `FinAgentReadOnly` role in each member account (`k8s/child-account-role.yaml`, deployed as a StackSet). SSO is for people at a browser, not pods.
- **Persistent volume:** `/data` holds the CUR cache, the history store and the alert state.

---

## 8. Troubleshooting

| Message | Fix |
|---|---|
| `AWS credentials: env` but you meant SSO | clear the `$env:AWS_*` keys (§1.2) |
| `SignatureDoesNotMatch` / `InvalidAccessKeyId` | stale keys in the shell; clear them and use SSO |
| `Token has expired` / SSO errors | `aws sso login --profile finagent` |
| `No permission to download … (s3:GetObject)` | add `s3:GetObject` on `…/<management-account-id>/cur/*` to the permission set |
| `Cost Explorer API not reachable` banner | add the `ce:Get*` actions in §6; reports still work from the CUR alone |
| Unused scan: `cannot assume role` / SSO error for an account | assign the permission set in that account, or deploy `FinAgentReadOnly` |
| Slow listing | keep `aws.cur.prefix` set; only the needed month folders are listed |
| Numbers differ from the console | use Cost Explorer → **Amortized costs**, same dates, group by Linked account |

---

## 9. Development

```powershell
python tests\make_sample_cur.py sample_data\cur        # synthetic 4-account CUR (SP + RDS/ElastiCache/OpenSearch RIs)
python -m finagent.main --config config.sample-data.yaml run --job dashboard --dry-run --asof 2026-12-14
pytest -q                                              # 17 tests
```
Project layout and design rules: `finagent-instructions.md` (`SPEC.md` is a copy).
