"""Generate a synthetic multi-account CUR 2.0 export (Parquet) for local testing.

Scenario (as of 2026-12-13):
  * management account 100000000001 owns a Compute Savings Plan ($1.50/hr, ends 2027-02-11)
    - utilization drops to ~80% from 4 Dec when staging EC2 is scaled down
  * data-platform 300000000003 owns an RDS RI db.r6g.large x2 (ends 2027-01-05 -> 30-day reminder)
  * prod 200000000002 owns an ElastiCache RI cache.r6g.large x3, only 2 nodes run since 20 Nov (~67%)
  * staging runs an on-demand db.m5.large, gp2 volumes, idle EIPs, a t2.large
  * a new SageMaker spend appears in data-platform on 10-12 Dec

Usage:  python tests/make_sample_cur.py [out_dir]
"""
from __future__ import annotations

import calendar
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "sample_data/cur")
END = date(2026, 12, 13)          # data available through 12 Dec (13th partial)
START = date(2026, 6, 1)
random.seed(7)

MGMT, PROD, DATA, STG = "100000000001", "200000000002", "300000000003", "400000000004"
NAMES = {MGMT: "management", PROD: "prod", DATA: "data-platform", STG: "staging"}
SP_ARN = f"arn:aws:savingsplans::{MGMT}:savingsplan/7f3c1d2e-aaaa-bbbb-cccc-1234567890ab"
RDS_RI = f"arn:aws:rds:us-east-1:{DATA}:ri:dp-r6g-large-2025"
EC_RI = f"arn:aws:elasticache:us-east-1:{PROD}:reserved-instance:prod-cache-r6g-2026"
OS_RI = f"arn:aws:es:us-east-1:{DATA}:reserved-instance/7c1e0b2a-search-r6g-2026"
UAT_RI = f"arn:aws:rds:us-east-1:{STG}:ri:uat-db-r5-xlarge-2026"   # r5 RI left idle by an upgrade to r7g on 4 Dec

rows: list[dict] = []


def add(d: date, acct: str, product: str, usage_type: str, cost: float, lit: str = "Usage", od: float | None = None,
        itype: str | None = None, rid: str | None = None, region: str = "us-east-1", tags: dict | None = None, **extra):
    r = {
        "bill_billing_period_start_date": datetime(d.year, d.month, 1),
        "bill_payer_account_id": MGMT,
        "line_item_usage_start_date": datetime(d.year, d.month, d.day),
        "line_item_usage_account_id": acct,
        "line_item_usage_account_name": NAMES[acct],
        "line_item_product_code": product,
        "product_region_code": region,
        "product_instance_type": itype,
        "line_item_usage_type": usage_type,
        "line_item_resource_id": rid,
        "line_item_line_item_type": lit,
        "line_item_currency_code": "USD",
        "line_item_usage_amount": 24.0,
        "line_item_unblended_cost": round(cost, 6),
        "pricing_public_on_demand_cost": round(od if od is not None else cost, 6),
        "resource_tags": list((tags or {}).items()),
    }
    r.update(extra)
    rows.append(r)


def days():
    d = START
    while d < END:
        yield d
        d += timedelta(days=1)


growth = lambda d: 1 + (d - START).days * 0.0012  # ~25% growth over the period

for d in days():
    g = growth(d)
    dim = calendar.monthrange(d.year, d.month)[1]
    # ---------------- EC2 eligible for the Compute SP
    prod_ec2 = 30.0 * g
    stg_ec2 = (25.0 if d < date(2026, 12, 4) else 3.0) * g
    sp_commit_day = 1.50 * 24
    sp_rate = 0.72
    remaining = sp_commit_day
    for acct, od, it, team in ((PROD, prod_ec2, "m6i.xlarge", "payments"), (STG, stg_ec2, "m6i.large", "platform")):
        cover_od = min(od, remaining / sp_rate)
        remaining -= cover_od * sp_rate
        if cover_od > 0:
            add(d, acct, "AmazonEC2", "BoxUsage:" + it, cover_od, "SavingsPlanCoveredUsage", od=cover_od, itype=it, rid=("i-0prod00001" if acct == PROD else "i-0stg00001"),
                tags={"user_team": team, "user_env": "prod" if acct == PROD else "staging"},
                savings_plan_savings_plan_a_r_n=SP_ARN, savings_plan_savings_plan_effective_cost=cover_od * sp_rate)
            add(d, acct, "AmazonEC2", "BoxUsage:" + it, -cover_od, "SavingsPlanNegation", od=0, itype=it, savings_plan_savings_plan_a_r_n=SP_ARN)
        if od - cover_od > 0.01:
            add(d, acct, "AmazonEC2", "BoxUsage:" + it, od - cover_od, itype=it, rid=("i-0prod00001" if acct == PROD else "i-0stg00001"), tags={"user_team": team})
    used = sp_commit_day - remaining
    add(d, MGMT, "ComputeSavingsPlans", "ComputeSP:1yrNoUpfront", sp_commit_day, "SavingsPlanRecurringFee", od=0,
        savings_plan_savings_plan_a_r_n=SP_ARN, savings_plan_total_commitment_to_date=sp_commit_day, savings_plan_used_commitment=used,
        savings_plan_start_time="2026-02-11T00:00:00Z", savings_plan_end_time="2027-02-11T00:00:00Z", savings_plan_offering_type="ComputeSavingsPlans",
        savings_plan_region="Any", savings_plan_purchase_term="1yr", savings_plan_payment_option="No Upfront")
    # ---------------- RDS RI (data-platform) fully used
    add(d, DATA, "AmazonRDS", "InstanceUsage:db.r6g.large", 0.0, "DiscountedUsage", od=0.26 * 24 * 2, itype="db.r6g.large",
        tags={"user_team": "data"}, reservation_reservation_a_r_n=RDS_RI, reservation_effective_cost=0.17 * 24 * 2)
    # ---------------- ElastiCache RI (prod): 3 reserved, 2 running since 20 Nov
    nodes = 3 if d < date(2026, 11, 20) else 2
    add(d, PROD, "AmazonElastiCache", "NodeUsage:cache.r6g.large", 0.0, "DiscountedUsage", od=0.206 * 24 * nodes, itype="cache.r6g.large",
        tags={"user_team": "payments"}, reservation_reservation_a_r_n=EC_RI, reservation_effective_cost=0.13 * 24 * nodes)
    # ---------------- OpenSearch RI (data-platform): 2 nodes, fully used
    add(d, DATA, "AmazonES", "ESInstance:r6g.large.search", 0.0, "DiscountedUsage", od=0.167 * 24 * 2, itype="r6g.large.search",
        tags={"user_team": "data"}, reservation_reservation_a_r_n=OS_RI, reservation_effective_cost=0.112 * 24 * 2)
    # ---------------- staging RDS: r5.xlarge on its RI until 3 Dec, then upgraded to an on-demand r7g.xlarge
    if d < date(2026, 12, 4):
        add(d, STG, "AmazonRDS", "InstanceUsage:db.r5.xlarge", 0.0, "DiscountedUsage", od=0.50 * 24, itype="db.r5.xlarge", rid=f"arn:aws:rds:us-east-1:{STG}:db:uat-db",
            reservation_reservation_a_r_n=UAT_RI, reservation_effective_cost=0.315 * 24, product_database_engine="PostgreSQL")
    else:
        add(d, STG, "AmazonRDS", "InstanceUsage:db.r7g.xlarge", 0.478 * 24, itype="db.r7g.xlarge", product_database_engine="PostgreSQL", rid=f"arn:aws:rds:us-east-1:{STG}:db:uat-db",
            product_deployment_option="Single-AZ")
    # ---------------- other on-demand spend
    add(d, STG, "AmazonRDS", "InstanceUsage:db.m5.large", 0.171 * 24, itype="db.m5.large", rid=f"arn:aws:rds:us-east-1:{STG}:db:staging-app", tags={"user_team": "platform"})
    add(d, STG, "AmazonEC2", "BoxUsage:t2.large", 0.0928 * 24, itype="t2.large", rid="i-0stg00002")
    # ---------------- resource changes for the tracker
    if d >= date(2026, 12, 8):      # two new on-demand instances in staging
        for rid in ("i-0new00001", "i-0new00002"):
            add(d, STG, "AmazonEC2", "BoxUsage:t3.large", 0.0832 * 24, itype="t3.large", rid=rid)
    if d >= date(2026, 12, 9):      # a new RDS database in prod
        add(d, PROD, "AmazonRDS", "InstanceUsage:db.t4g.medium", 0.065 * 24, itype="db.t4g.medium", rid=f"arn:aws:rds:us-east-1:{PROD}:db:reports-db",
            product_database_engine="PostgreSQL")
    if d >= date(2026, 11, 10):     # new ETL box in November
        add(d, DATA, "AmazonEC2", "BoxUsage:m5.2xlarge", 0.384 * 24, itype="m5.2xlarge", rid="i-0etl00001")
    if d <= date(2026, 10, 31):     # retired at the end of October
        add(d, STG, "AmazonEC2", "BoxUsage:t3.medium", 0.0416 * 24, itype="t3.medium", rid="i-0old00001")
    if d >= date(2026, 12, 1):      # auto-scaling churn: a fresh 6-hour instance every day
        add(d, PROD, "AmazonEC2", "BoxUsage:c6i.large", 0.085 * 6, itype="c6i.large", rid=f"i-0asg{d:%m%d}", line_item_usage_amount=6.0)
    add(d, STG, "AmazonEC2", "EBS:VolumeUsage.gp2", 9.5 * g, rid="vol-0aa11")
    add(d, STG, "AmazonEC2", "EBS:VolumeUsage.gp2", 4.0 * g, rid="vol-0bb22")
    for i in range(10):
        add(d, STG, "AmazonVPC", "PublicIPv4:IdleAddress", 0.12, rid=f"eipalloc-{i:04d}")
    add(d, PROD, "AmazonS3", "TimedStorage-ByteHrs", 15 * g, tags={"user_team": "payments"})
    add(d, PROD, "AmazonEC2", "NatGateway-Bytes", 7.5 * g * random.uniform(0.85, 1.15), rid="nat-0prod1")
    add(d, PROD, "AmazonEC2", "EBS:SnapshotUsage", 4.2 * g)
    add(d, DATA, "AmazonCloudWatch", "DataProcessing-Bytes", 9 * g * random.uniform(0.9, 1.1), tags={"user_team": "data"})
    add(d, DATA, "AmazonS3", "TimedStorage-ByteHrs", 22 * g, tags={"user_team": "data"})
    add(d, DATA, "AWSGlue", "Crawler-DPU-Hour", 6 * random.uniform(0.6, 1.4), tags={"user_team": "data"})
    add(d, MGMT, "AWSCloudTrail", "PaidEventsRecorded", 1.1)
    add(d, PROD, "AWSDataTransfer", "DataTransfer-Out-Bytes", 5.5 * g * random.uniform(0.8, 1.2))
    if date(2026, 12, 10) <= d <= date(2026, 12, 12):
        add(d, DATA, "AmazonSageMaker", "ml.g5.2xlarge-Training", 180.0 * random.uniform(0.9, 1.1), itype="ml.g5.2xlarge", tags={"user_team": "data"})

# ---------------- monthly RIFee rows (one per reservation per billing period)
m = date(START.year, START.month, 1)
while m < END:
    dim = calendar.monthrange(m.year, m.month)[1]
    last = min(date(m.year, m.month, dim), END - timedelta(days=1))
    elapsed = (last - m).days + 1
    # RDS: 2 reserved, all used
    add(m, DATA, "AmazonRDS", "HeavyUsage:db.r6g.large", 0.17 * 24 * 2 * dim, "RIFee", od=0,
        reservation_reservation_a_r_n=RDS_RI, reservation_number_of_reservations="2", reservation_total_reserved_units=2 * 24 * dim,
        reservation_unused_quantity=0.0, reservation_unused_recurring_fee=0.0, reservation_amortized_upfront_fee_for_billing_period=0.0,
        reservation_unused_amortized_upfront_fee_for_billing_period=0.0,
        reservation_start_time="2025-01-05T00:00:00Z", reservation_end_time="2027-01-05T00:00:00Z")
    # ElastiCache: 3 reserved, 1 idle since 20 Nov
    idle_days = sum(1 for i in range(elapsed) if m + timedelta(days=i) >= date(2026, 11, 20))
    unused_h = idle_days * 24
    add(m, PROD, "AmazonElastiCache", "HeavyUsage:cache.r6g.large", 0.13 * 24 * 3 * dim, "RIFee", od=0,
        reservation_reservation_a_r_n=EC_RI, reservation_number_of_reservations="3", reservation_total_reserved_units=3 * 24 * dim,
        reservation_unused_quantity=float(unused_h), reservation_unused_recurring_fee=0.13 * unused_h,
        reservation_amortized_upfront_fee_for_billing_period=0.0, reservation_unused_amortized_upfront_fee_for_billing_period=0.0,
        reservation_start_time="2026-08-01T00:00:00Z", reservation_end_time="2027-08-01T00:00:00Z")
    # OpenSearch: 2 reserved, all used
    add(m, DATA, "AmazonES", "HeavyUsage:r6g.large.search", 0.112 * 24 * 2 * dim, "RIFee", od=0,
        reservation_reservation_a_r_n=OS_RI, reservation_number_of_reservations="2", reservation_total_reserved_units=2 * 24 * dim,
        reservation_unused_quantity=0.0, reservation_unused_recurring_fee=0.0, reservation_amortized_upfront_fee_for_billing_period=0.0,
        reservation_unused_amortized_upfront_fee_for_billing_period=0.0,
        reservation_start_time="2026-03-01T00:00:00Z", reservation_end_time="2027-03-01T00:00:00Z")
    # staging r5 RI: unused from 4 Dec
    idle_uat = sum(1 for i in range(elapsed) if m + timedelta(days=i) >= date(2026, 12, 4)) * 24
    add(m, STG, "AmazonRDS", "HeavyUsage:db.r5.xlarge", 0.315 * 24 * dim, "RIFee", od=0,
        reservation_reservation_a_r_n=UAT_RI, reservation_number_of_reservations="1", reservation_total_reserved_units=24 * dim,
        reservation_unused_quantity=float(idle_uat), reservation_unused_recurring_fee=0.315 * idle_uat, reservation_amortized_upfront_fee_for_billing_period=0.0,
        reservation_unused_amortized_upfront_fee_for_billing_period=0.0,
        reservation_start_time="2026-07-07T00:00:00Z", reservation_end_time="2027-07-07T00:00:00Z")
    # Support + tax
    add(m, MGMT, "AWSSupportBusiness", "Dollar", 100.0, "Fee")
    m = date(m.year + (m.month // 12), m.month % 12 + 1, 1)

# ---------------- write one Parquet file per billing period (CUR 2.0 layout)
cols = sorted({k for r in rows for k in r})
schema_fields = []
for c in cols:
    if c == "resource_tags":
        schema_fields.append(pa.field(c, pa.map_(pa.string(), pa.string())))
    elif c in ("bill_billing_period_start_date", "line_item_usage_start_date"):
        schema_fields.append(pa.field(c, pa.timestamp("ms")))
    elif any(isinstance(r.get(c), (int, float)) and not isinstance(r.get(c), bool) for r in rows) and c not in ("product_instance_type",):
        schema_fields.append(pa.field(c, pa.float64()))
    else:
        schema_fields.append(pa.field(c, pa.string()))
schema = pa.schema(schema_fields)
by_period: dict[str, list[dict]] = {}
for r in rows:
    by_period.setdefault(r["bill_billing_period_start_date"].strftime("%Y-%m"), []).append(r)
for period, rs in by_period.items():
    d = OUT / "finagent-export" / "data" / f"BILLING_PERIOD={period}"
    d.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist([{c: r.get(c) for c in cols} for r in rs], schema=schema)
    pq.write_table(table, d / f"finagent-export-00001.snappy.parquet")
print(f"wrote {len(rows)} rows across {len(by_period)} billing periods to {OUT}")
