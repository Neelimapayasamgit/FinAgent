"""Savings recommendations: Cost Explorer APIs + CUR heuristics (org wide)."""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Optional

from finagent.aws.cost_explorer import CostExplorer
from finagent.aws.cur import CurDataset
from finagent.models import Commitment, Recommendation

log = logging.getLogger(__name__)

PREV_GEN = ("t2.", "m3.", "m4.", "c3.", "c4.", "r3.", "r4.", "i2.", "d2.", "x1.", "db.m4.", "db.r4.", "db.t2.", "db.m3.", "db.r3.",
            "cache.m4.", "cache.r4.", "cache.t2.", "cache.m3.", "cache.r3.")


def _f(v) -> float:
    try:
        x = float(v)
        return 0.0 if x != x else x
    except (TypeError, ValueError):
        return 0.0


class AwsRecommender:
    def __init__(self, cfg: dict, cur: CurDataset, ce: Optional[CostExplorer], asof: date):
        self.cfg = cfg
        self.cur = cur
        self.ce = ce
        self.asof = asof
        self.start = asof - timedelta(days=29)  # last 30 days of CUR
        self.days = 30

    def _monthly(self, cost_in_window: float) -> float:
        return cost_in_window / self.days * 30

    # --------------------------------------------------------- Cost Explorer
    def from_cost_explorer(self) -> list[Recommendation]:
        recs: list[Recommendation] = []
        if not self.ce or not self.ce.enabled:
            return recs
        for sp_type, label in (("COMPUTE_SP", "Compute Savings Plan"),):
            r = self.ce.sp_purchase_recommendation(sp_type)
            s = (r or {}).get("SavingsPlansPurchaseRecommendationSummary") or {}
            if _f(s.get("EstimatedMonthlySavingsAmount")) > 0:
                recs.append(Recommendation(
                    cloud="aws", category="commitment", source="cost_explorer",
                    title=f"Buy {label}: ${_f(s.get('HourlyCommitmentToPurchase')):,.2f}/hr",
                    description=(f"{self.cfg['recommendations']['sp_term'].replace('_', ' ').title()}, {self.cfg['recommendations']['sp_payment_option'].replace('_', ' ').title()}, "
                                 f"from AWS Cost Explorer (all accounts, last {self.cfg['recommendations']['lookback_days'].replace('_DAYS', '').replace('_', ' ').lower()} days). "
                                 f"About {_f(s.get('EstimatedSavingsPercentage')):.0f}% off the on-demand usage it would cover"
                                 + (f"; expected utilization {_f(s.get('EstimatedAverageUtilization')):.0f}%." if s.get("EstimatedAverageUtilization") else ".")
                                 + " Compute SPs apply to any EC2 family/region, Fargate and Lambda."),
                    estimated_monthly_savings=_f(s.get("EstimatedMonthlySavingsAmount")), effort="low", risk="medium"))
        for svc in ("Amazon Relational Database Service", "Amazon ElastiCache", "Amazon OpenSearch Service", "Amazon Redshift"):
            for d in self.ce.ri_purchase_recommendations(svc):
                inst = d.get("InstanceDetails", {})
                det = next(iter(inst.values()), {}) if inst else {}
                itype = det.get("InstanceType") or det.get("NodeType") or det.get("InstanceClass") or "?"
                engine = det.get("DatabaseEngine") or det.get("ProductDescription") or ""
                n = d.get("RecommendedNumberOfInstancesToPurchase", "?")
                recs.append(Recommendation(
                    cloud="aws", category="commitment", source="cost_explorer", account_id=str(d.get("AccountId", "")),
                    region=det.get("Region", ""),
                    title=f"Buy {svc.replace('Amazon ', '')} RI: {itype} x{n} {engine}".strip(),
                    description=f"Average utilization in lookback {_f(d.get('AverageUtilization')):.0f}%. Break-even in {_f(d.get('EstimatedBreakEvenInMonths')):.1f} months.",
                    estimated_monthly_savings=_f(d.get("EstimatedMonthlySavingsAmount")), effort="low", risk="medium"))
            if not self.ce.enabled:
                break
        for r in self.ce.rightsizing():
            cur = r.get("CurrentInstance", {})
            det = cur.get("ResourceDetails", {}).get("EC2ResourceDetails", {})
            if r.get("RightsizingType") == "TERMINATE":
                sav = _f(r.get("TerminateRecommendationDetail", {}).get("EstimatedMonthlySavings"))
                title = f"Terminate idle EC2 {cur.get('ResourceId')} ({det.get('InstanceType')})"
                cat = "idle"
            else:
                tgts = r.get("ModifyRecommendationDetail", {}).get("TargetInstances", [])
                t = next((x for x in tgts if x.get("DefaultTargetInstance")), tgts[0] if tgts else {})
                sav = _f(t.get("EstimatedMonthlySavings"))
                tt = t.get("ResourceDetails", {}).get("EC2ResourceDetails", {}).get("InstanceType", "?")
                title = f"Rightsize EC2 {cur.get('ResourceId')}: {det.get('InstanceType')} → {tt}"
                cat = "rightsizing"
            recs.append(Recommendation(cloud="aws", category=cat, source="cost_explorer", title=title,
                                       description=f"Instance '{cur.get('InstanceName') or ''}' costs ${_f(cur.get('MonthlyCost')):,.0f}/month.",
                                       estimated_monthly_savings=sav, account_id=str(r.get("AccountId", "")),
                                       resource_id=str(cur.get("ResourceId", "")), region=det.get("Region", ""), effort="medium", risk="medium"))
        return recs

    # --------------------------------------------------------- CUR heuristics
    def from_cur(self) -> list[Recommendation]:
        recs: list[Recommendation] = []
        p = [self.start, self.asof]

        # 1. gp2 -> gp3 (gp3 is ~20% cheaper per GB, same or better baseline perf)
        df = self.cur.q("""
            SELECT line_item_usage_account_id a, any_value(account_name) n, region, count(DISTINCT line_item_resource_id) vols, sum(line_item_unblended_cost) c
            FROM cur WHERE line_item_usage_type LIKE '%EBS:VolumeUsage.gp2%' AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
            GROUP BY 1,3 ORDER BY c DESC""", p)
        for r in df.to_dict("records"):
            recs.append(Recommendation("aws", "storage", f"Migrate {int(r['vols'])} gp2 volumes to gp3 ({r['n']}, {r['region']})",
                                       "gp3 costs ~20% less per GB with 3,000 IOPS baseline. Online change via ModifyVolume, no downtime.",
                                       self._monthly(_f(r["c"])) * 0.20, account_id=r["a"], region=r["region"]))

        # 2. idle Elastic IPs / public IPv4
        df = self.cur.q("""
            SELECT line_item_usage_account_id a, any_value(account_name) n, region, count(DISTINCT line_item_resource_id) ips, sum(line_item_unblended_cost) c
            FROM cur WHERE (line_item_usage_type LIKE '%ElasticIP:IdleAddress%' OR line_item_usage_type LIKE '%PublicIPv4:IdleAddress%')
              AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
            GROUP BY 1,3 ORDER BY c DESC""", p)
        for r in df.to_dict("records"):
            recs.append(Recommendation("aws", "idle", f"Release {int(r['ips'])} idle Elastic IPs ({r['n']}, {r['region']})",
                                       "Unattached public IPv4 addresses are billed hourly.", self._monthly(_f(r["c"])), account_id=r["a"], region=r["region"]))

        # 3. previous-generation instance families
        df = self.cur.q("""
            SELECT line_item_usage_account_id a, any_value(account_name) n, line_item_product_code svc, product_instance_type it, region,
                   sum(effective_cost) c
            FROM cur WHERE product_instance_type IS NOT NULL AND line_item_line_item_type IN ('Usage','SavingsPlanCoveredUsage','DiscountedUsage')
              AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
            GROUP BY 1,3,4,5 ORDER BY c DESC""", p)
        for r in df.to_dict("records"):
            if str(r["it"]).startswith(PREV_GEN):
                recs.append(Recommendation("aws", "modernize", f"Upgrade previous-gen {r['it']} ({r['svc']}, {r['n']})",
                                           "Current generation (m7g/r7g/t4g or m7i) is typically 10-20% cheaper for the same or better performance; Graviton saves more.",
                                           self._monthly(_f(r["c"])) * 0.15, account_id=r["a"], region=r["region"], effort="medium", risk="medium"))

        # 4. NAT gateway data processing hot spots (review: savings depend on VPC endpoints adoption)
        df = self.cur.q("""
            SELECT line_item_usage_account_id a, any_value(account_name) n, region, line_item_resource_id rid, sum(line_item_unblended_cost) c
            FROM cur WHERE line_item_usage_type LIKE '%NatGateway-Bytes%' AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
            GROUP BY 1,3,4 HAVING sum(line_item_unblended_cost) > 0 ORDER BY c DESC LIMIT 5""", p)
        for r in df.to_dict("records"):
            m = self._monthly(_f(r["c"]))
            if m >= 100:
                recs.append(Recommendation("aws", "network", f"High NAT Gateway data processing: ${m:,.0f}/mo ({r['n']}, {r['region']})",
                                           "Add S3/DynamoDB gateway endpoints (free) and interface endpoints for ECR/STS/CloudWatch to stop routing AWS traffic through NAT.",
                                           None, account_id=r["a"], resource_id=str(r["rid"] or ""), region=r["region"], effort="medium"))

        # 5. EBS snapshots
        df = self.cur.q("""
            SELECT line_item_usage_account_id a, any_value(account_name) n, sum(line_item_unblended_cost) c
            FROM cur WHERE line_item_usage_type LIKE '%EBS:SnapshotUsage%' AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
            GROUP BY 1 ORDER BY c DESC""", p)
        for r in df.to_dict("records"):
            m = self._monthly(_f(r["c"]))
            if m >= 100:
                recs.append(Recommendation("aws", "storage", f"Review EBS snapshots: ${m:,.0f}/mo ({r['n']})",
                                           "Apply Data Lifecycle Manager retention, delete orphaned snapshots, archive long-term ones (75% cheaper).",
                                           None, account_id=r["a"], effort="low"))

        # 6. CloudWatch Logs ingestion
        df = self.cur.q("""
            SELECT line_item_usage_account_id a, any_value(account_name) n, sum(line_item_unblended_cost) c
            FROM cur WHERE line_item_product_code = 'AmazonCloudWatch' AND line_item_usage_type LIKE '%DataProcessing-Bytes%'
              AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
            GROUP BY 1 ORDER BY c DESC""", p)
        for r in df.to_dict("records"):
            m = self._monthly(_f(r["c"]))
            if m >= 200:
                recs.append(Recommendation("aws", "hygiene", f"Reduce CloudWatch Logs ingestion: ${m:,.0f}/mo ({r['n']})",
                                           "Lower log levels, drop debug logs in prod, use the Infrequent Access log class (50% cheaper ingestion).",
                                           None, account_id=r["a"]))

        # 7. on-demand RDS / ElastiCache that RIs could cover (fallback when CE recs unavailable)
        if not self.ce or not self.ce.enabled:
            df = self.cur.q("""
                SELECT line_item_usage_account_id a, any_value(account_name) n, line_item_product_code svc, product_instance_type it, region,
                       sum(line_item_unblended_cost) c, count(DISTINCT CAST(line_item_usage_start_date AS DATE)) d
                FROM cur WHERE line_item_line_item_type = 'Usage' AND line_item_product_code IN ('AmazonRDS','AmazonElastiCache','AmazonES','AmazonRedshift')
                  AND regexp_matches(line_item_usage_type, '(InstanceUsage|NodeUsage|Multi-AZUsage)')
                  AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
                GROUP BY 1,3,4,5 ORDER BY c DESC""", p)
            for r in df.to_dict("records"):
                if int(r["d"]) >= 25:  # steady state for most of the month
                    recs.append(Recommendation("aws", "commitment", f"Reserve steady on-demand {r['it']} ({r['svc'].replace('Amazon', '')}, {r['n']}, {r['region']})",
                                               "Running on-demand almost every day for 30 days. A 1-year no-upfront RI typically saves ~30%.",
                                               self._monthly(_f(r["c"])) * 0.30, account_id=r["a"], region=r["region"], risk="medium"))
            df = self.cur.q("""
                SELECT sum(line_item_unblended_cost) c FROM cur
                WHERE line_item_line_item_type = 'Usage' AND line_item_product_code IN ('AmazonEC2','AWSLambda','AmazonECS')
                  AND regexp_matches(line_item_usage_type, '(BoxUsage|Fargate|Lambda-GB-Second)') AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?""", p)
            c = _f(df["c"].iloc[0]) if not df.empty else 0
            if c > 0:
                recs.append(Recommendation("aws", "commitment", "Extend Compute Savings Plan coverage",
                                           f"${self._monthly(c):,.0f}/month of EC2/Fargate/Lambda still runs on-demand. Covering the steady baseline (~60%) with a Compute SP saves ~25% of it. Validate in the Cost Explorer SP recommendations page.",
                                           self._monthly(c) * 0.6 * 0.25, risk="medium"))
        return recs

    # --------------------------------------------------------- commitment hygiene
    @staticmethod
    def from_commitments(items: list[Commitment], warn_pct: float) -> list[Recommendation]:
        recs = []
        for c in items:
            if c.utilization_pct is not None and c.utilization_pct < warn_pct and c.unused_cost > 0:
                dl = c.days_left
                end = c.end_date.isoformat() if c.end_date else "its end date"
                if dl is not None and dl <= 120:
                    tail = f" It expires in {dl} days: do not renew at the same size."
                elif c.kind == "ReservedInstance" and c.service in ("EC2", "AmazonEC2"):
                    tail = " Move matching workloads onto it, exchange it (convertible RI) or sell it on the RI Marketplace (standard RI)."
                elif c.kind == "ReservedInstance":
                    tail = (f" {c.service} reservations can't be exchanged or sold: either run a matching instance in this account and region "
                            f"(size-flexible within the family where the engine allows it) or accept the cost until {end}, and do not renew it.")
                else:
                    tail = " Shift eligible workloads onto it (Compute SPs cover any EC2 family/region, Fargate, Lambda); avoid new purchases until utilization recovers."
                waste = c.unused_cost / 7 * 30   # unused cost is measured over the 7-day evaluation window
                label = ({"ComputeSavingsPlans": "Compute Savings Plan", "EC2InstanceSavingsPlans": "EC2 Instance Savings Plan"}.get(c.service, c.service)
                         if c.kind == "SavingsPlan" else f"{c.service} Reserved Instance")
                recs.append(Recommendation(c.cloud, "commitment", f"Underutilized {label} {c.description} ({c.account_name}, {c.region})",
                                           f"Utilization {c.utilization_pct:.0f}% over the last 7 days, about ${waste:,.0f}/month paid for unused capacity.{tail}",
                                           None, account_id=c.account_id, resource_id=c.id, region=c.region, effort="medium"))
        return recs

    def all(self, commitments: list[Commitment]) -> list[Recommendation]:
        recs = self.from_cost_explorer() + self.from_cur() + self.from_commitments(commitments, self.cfg["commitments"]["utilization"]["warning_pct"])
        min_s = float(self.cfg["recommendations"]["min_monthly_savings"])
        recs = [r for r in recs if r.estimated_monthly_savings is None or r.estimated_monthly_savings >= min_s]
        return sorted(recs, key=lambda r: (r.estimated_monthly_savings is None, -(r.estimated_monthly_savings or 0)))
