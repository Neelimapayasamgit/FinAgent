"""Resource change tracking: what was added, removed or scaled between two periods.

Source: the CUR's line_item_resource_id (every billed resource in every linked account), so it
covers history without extra AWS permissions. Per period we build an *inventory*: one row per
resource with its type, account, region, instance type, first/last day seen, instance hours and cost.

Comparisons (this period vs the previous one):
  * fleet   - average running instances by account x type x instance type (EC2, RDS, ElastiCache,
              OpenSearch). Averages make auto-scaling churn neutral: 10 short-lived nodes that
              replace each other are still "1 instance on average".
  * counts  - number of billed resources per type (load balancers, NAT gateways, volumes, buckets...)
  * new     - resources seen now but not in the previous period (short-lived EC2 summarized, not listed)
  * removed - resources billed before but not any more
Monthly inventories are saved in the history store so months stay comparable after raw CUR is pruned.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Optional

import pandas as pd

RTYPE_SQL = """
CASE
  WHEN line_item_resource_id LIKE 'i-%' THEN 'EC2 instance'
  WHEN line_item_resource_id LIKE 'vol-%' THEN 'EBS volume'
  WHEN line_item_resource_id LIKE 'snap-%' OR line_item_resource_id LIKE '%:snapshot/snap-%' THEN 'EBS snapshot'
  WHEN line_item_product_code = 'AmazonRDS' AND line_item_resource_id LIKE '%:db:%' THEN 'RDS instance'
  WHEN line_item_product_code = 'AmazonRDS' AND line_item_resource_id LIKE '%:cluster:%' THEN 'Aurora cluster'
  WHEN line_item_product_code = 'AmazonElastiCache' THEN 'ElastiCache node'
  WHEN line_item_product_code = 'AmazonES' THEN 'OpenSearch domain'
  WHEN line_item_resource_id LIKE '%:loadbalancer/%' THEN 'Load balancer'
  WHEN line_item_resource_id LIKE '%natgateway%' OR line_item_resource_id LIKE 'nat-%' THEN 'NAT gateway'
  WHEN line_item_product_code = 'AmazonEKS' THEN 'EKS cluster'
  WHEN line_item_product_code = 'AWSLambda' THEN 'Lambda function'
  WHEN line_item_product_code = 'AmazonDynamoDB' THEN 'DynamoDB table'
  WHEN line_item_product_code = 'AmazonS3' THEN 'S3 bucket'
  WHEN line_item_product_code = 'AmazonEFS' THEN 'EFS file system'
  WHEN line_item_product_code = 'AmazonMSK' THEN 'MSK cluster'
  WHEN line_item_product_code = 'AmazonRedshift' THEN 'Redshift cluster'
  WHEN line_item_product_code = 'AmazonDocDB' THEN 'DocumentDB cluster'
  WHEN line_item_product_code = 'AmazonSageMaker' THEN 'SageMaker resource'
  WHEN line_item_resource_id LIKE 'eipalloc-%' OR line_item_usage_type LIKE '%PublicIPv4%' THEN 'Public IPv4 / EIP'
  ELSE NULL
END"""

FLEET_TYPES = ("EC2 instance", "RDS instance", "ElastiCache node", "OpenSearch domain")
INSTANCE_USAGE = "regexp_matches(line_item_usage_type, '(BoxUsage|SpotUsage|DedicatedUsage|HostUsage|InstanceUsage|Multi-AZUsage|NodeUsage|ESInstance)')"


INVENTORY_SCHEMA = 2


def inventory(cur, start: date, end: date) -> pd.DataFrame:
    """One row per billed resource x instance type in [start, end].

    Instance hours are capped at 24 per resource per day (a day split across Savings Plan /
    RI / on-demand line items is still one instance-day). Keeping instance type in the key
    makes class changes visible (e.g. the same RDS database moving db.r5 -> db.r7g)."""
    if cur is None or not cur.loaded:
        return pd.DataFrame()
    return cur.q(f"""
        WITH base AS (
            SELECT line_item_resource_id AS resource_id, line_item_usage_account_id AS account_id, account_name, region,
                   {RTYPE_SQL} AS rtype, CAST(line_item_usage_start_date AS DATE) AS d,
                   CASE WHEN {INSTANCE_USAGE} THEN product_instance_type END AS itype,
                   CASE WHEN {INSTANCE_USAGE} THEN line_item_usage_amount ELSE 0 END AS hours,
                   effective_cost AS cost
            FROM cur
            WHERE CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
              AND line_item_resource_id IS NOT NULL AND line_item_resource_id <> ''
              AND line_item_line_item_type IN ('Usage', 'SavingsPlanCoveredUsage', 'DiscountedUsage')
        ), daily AS (
            SELECT resource_id, account_id, itype, d, any_value(rtype) AS rtype, any_value(account_name) AS account_name,
                   any_value(region) AS region, least(sum(hours), 24) AS hours, sum(cost) AS cost
            FROM base WHERE rtype IS NOT NULL
            GROUP BY resource_id, account_id, itype, d
        )
        SELECT resource_id, account_id, itype AS instance_type, any_value(rtype) AS rtype, any_value(account_name) AS account_name,
               any_value(region) AS region, min(d) AS first_seen, max(d) AS last_seen, sum(hours) AS instance_hours, sum(cost) AS cost
        FROM daily GROUP BY resource_id, account_id, itype
    """, [start, end])


def _resources(df: pd.DataFrame) -> pd.DataFrame:
    """Collapse resource x instance-type rows to one row per resource (instance type = the most-used one)."""
    if df.empty:
        return df
    d = df.copy()
    d["_h"] = d["instance_hours"].fillna(0)
    top = d.sort_values("_h", ascending=False).drop_duplicates(["account_id", "resource_id"])[["account_id", "resource_id", "instance_type"]]
    g = d.groupby(["account_id", "resource_id"]).agg(rtype=("rtype", "first"), account_name=("account_name", "first"), region=("region", "first"),
                                                       first_seen=("first_seen", "min"), last_seen=("last_seen", "max"),
                                                       instance_hours=("instance_hours", "sum"), cost=("cost", "sum")).reset_index()
    return g.merge(top, on=["account_id", "resource_id"], how="left")


def _short(rid: str) -> str:
    rid = str(rid)
    if rid.startswith("arn:"):
        tail = rid.split(":", 5)[-1]
        return tail.split("/", 1)[-1] if "/" in tail else tail.split(":")[-1]
    return rid


def compare(now: pd.DataFrame, prev: pd.DataFrame, start: date, end: date, prev_start: date, prev_end: date,
            min_cost: float = 1.0, label: str = "", prev_label: str = "") -> dict[str, Any]:
    hours_now = ((end - start).days + 1) * 24
    hours_prev = ((prev_end - prev_start).days + 1) * 24
    for df in (now, prev):
        if not df.empty:
            df["first_seen"] = pd.to_datetime(df["first_seen"]).dt.date
            df["last_seen"] = pd.to_datetime(df["last_seen"]).dt.date
    raw_now, raw_prev = now, prev
    now, prev = _resources(raw_now), _resources(raw_prev)
    now_c = now[now["cost"] >= min_cost] if not now.empty else now
    prev_c = prev[prev["cost"] >= min_cost] if not prev.empty else prev

    # ---- fleet: average running instances by account x type x instance type
    def fleet(df, hours):
        if df.empty:
            return pd.DataFrame(columns=["account_name", "rtype", "instance_type", "avg", "cost"])
        f = df[df["rtype"].isin(FLEET_TYPES) & (df["instance_hours"] > 0)].copy()
        f["instance_type"] = f["instance_type"].fillna("(unknown)")
        g = f.groupby(["account_name", "rtype", "instance_type"]).agg(hours=("instance_hours", "sum"), cost=("cost", "sum")).reset_index()
        g["avg"] = g["hours"] / hours
        return g
    fn, fp = fleet(raw_now, hours_now), fleet(raw_prev, hours_prev)
    fm = fn.merge(fp, on=["account_name", "rtype", "instance_type"], how="outer", suffixes=("_now", "_prev")).fillna(0)
    days_now, days_prev = hours_now / 24, hours_prev / 24
    fleet_rows = []
    for r in fm.itertuples():
        delta = r.avg_now - r.avg_prev
        if abs(delta) < 0.25:
            continue
        cost_delta_month = (r.cost_now / days_now - r.cost_prev / days_prev) * 30
        fleet_rows.append({"account_name": r.account_name, "rtype": r.rtype, "instance_type": r.instance_type,
                           "avg_prev": round(r.avg_prev, 1), "avg_now": round(r.avg_now, 1), "delta": round(delta, 1),
                           "monthly_cost_change": round(cost_delta_month, 2)})
    fleet_rows.sort(key=lambda x: -abs(x["monthly_cost_change"]))

    # ---- counts per type (resources with >= min_cost in the period)
    cn = now_c.groupby("rtype")["resource_id"].nunique() if not now_c.empty else pd.Series(dtype=int)
    cp = prev_c.groupby("rtype")["resource_id"].nunique() if not prev_c.empty else pd.Series(dtype=int)
    ids_now = set(zip(now_c["account_id"], now_c["resource_id"])) if not now_c.empty else set()
    ids_prev_all = set(zip(prev["account_id"], prev["resource_id"])) if not prev.empty else set()
    ids_prev = set(zip(prev_c["account_id"], prev_c["resource_id"])) if not prev_c.empty else set()
    ids_now_all = set(zip(now["account_id"], now["resource_id"])) if not now.empty else set()

    new_df = now_c[[k not in ids_prev_all for k in zip(now_c["account_id"], now_c["resource_id"])]] if not now_c.empty else now_c
    rem_df = prev_c[[k not in ids_now_all for k in zip(prev_c["account_id"], prev_c["resource_id"])]] if not prev_c.empty else prev_c

    # short-lived EC2 (auto scaling / spot / CI): < 3 days in the period or gone before the end -> summarize only
    if not new_df.empty:
        ec2 = new_df["rtype"] == "EC2 instance"
        short = ec2 & ((new_df["instance_hours"] < 72) | (new_df["last_seen"] < end - timedelta(days=1)))
        short_lived = int(short.sum())
        new_list = new_df[~short]
    else:
        short_lived, new_list = 0, new_df

    types = sorted(set(cn.index) | set(cp.index), key=lambda t: (t not in FLEET_TYPES, t))
    counts = []
    for t in types:
        nn, pp = int(cn.get(t, 0)), int(cp.get(t, 0))
        nw = int((new_df["rtype"] == t).sum()) if not new_df.empty else 0
        rm = int((rem_df["rtype"] == t).sum()) if not rem_df.empty else 0
        counts.append({"rtype": t, "prev": pp, "now": nn, "delta": nn - pp, "new": nw, "removed": rm})

    def runrate(r):
        days = max(1, (end - r.first_seen).days + 1)
        return float(r.cost) / days * 30

    new_rows = [{"account_name": r.account_name, "account_id": r.account_id, "region": r.region, "rtype": r.rtype, "resource": _short(r.resource_id),
                 "resource_id": r.resource_id, "instance_type": None if pd.isna(r.instance_type) else r.instance_type,
                 "first_seen": r.first_seen.isoformat(), "cost_period": round(float(r.cost), 2), "monthly_run_rate": round(runrate(r), 2)}
                for r in new_list.itertuples()]
    new_rows.sort(key=lambda x: -x["monthly_run_rate"])
    rem_rows = [{"account_name": r.account_name, "account_id": r.account_id, "region": r.region, "rtype": r.rtype, "resource": _short(r.resource_id),
                 "resource_id": r.resource_id, "instance_type": None if pd.isna(r.instance_type) else r.instance_type,
                 "last_seen": r.last_seen.isoformat(), "cost_prev_period": round(float(r.cost), 2),
                 "monthly_cost_prev": round(float(r.cost) / days_prev * 30, 2)} for r in rem_df.itertuples()]
    rem_rows.sort(key=lambda x: -x["monthly_cost_prev"])

    return {
        "period": {"label": label, "start": start.isoformat(), "end": end.isoformat(),
                   "prev_label": prev_label, "prev_start": prev_start.isoformat(), "prev_end": prev_end.isoformat()},
        "fleet": fleet_rows[:30],
        "counts": counts,
        "new": new_rows[:30], "removed": rem_rows[:20],
        "totals": {"new": len(new_rows), "removed": len(rem_rows), "short_lived_ec2": short_lived,
                   "new_monthly_run_rate": round(sum(x["monthly_run_rate"] for x in new_rows), 2),
                   "removed_monthly_cost": round(sum(x["monthly_cost_prev"] for x in rem_rows), 2),
                   "fleet_monthly_cost_change": round(sum(x["monthly_cost_change"] for x in fleet_rows), 2)},
        "min_cost": min_cost,
    }


def headline(rc: dict) -> str:
    """One-line summary for Chat cards, e.g. 'EC2 +2.5 avg (m5.xlarge +2), RDS +1 · 7 new / 3 removed'."""
    if not rc:
        return ""
    parts = []
    by_type: dict[str, float] = {}
    for f in rc.get("fleet", []):
        by_type[f["rtype"]] = by_type.get(f["rtype"], 0) + f["delta"]
    for t, d in sorted(by_type.items(), key=lambda x: -abs(x[1]))[:3]:
        parts.append(f"{t.split()[0]} {d:+.1f} avg")
    t = rc.get("totals", {})
    tail = f"{t.get('new', 0)} new / {t.get('removed', 0)} removed resources"
    return (", ".join(parts) + " · " if parts else "") + tail
