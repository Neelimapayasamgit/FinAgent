"""Savings Plans + Reserved Instances: inventory, utilization, coverage - org wide.

Two sources, merged:
  * CUR (always available): fee rows give inventory, end dates and cost-based
    utilization for every SP/RI in every linked account.
  * Cost Explorer (if permitted): authoritative org-wide utilization and
    expiry attributes. Overrides CUR numbers where both exist.
"""
from __future__ import annotations

import calendar
import logging
from datetime import date, datetime, timedelta
from typing import Optional

from finagent.aws.cost_explorer import CostExplorer
from finagent.aws.cur import CurDataset
from finagent.models import Commitment

log = logging.getLogger(__name__)

SERVICE_LABEL = {
    "AmazonEC2": "EC2", "AmazonRDS": "RDS", "AmazonElastiCache": "ElastiCache", "AmazonES": "OpenSearch",
    "AmazonRedshift": "Redshift", "AmazonMemoryDB": "MemoryDB",
    "Amazon Elastic Compute Cloud - Compute": "EC2", "Amazon Relational Database Service": "RDS",
    "Amazon ElastiCache": "ElastiCache", "Amazon OpenSearch Service": "OpenSearch",
    "Amazon Redshift": "Redshift", "Amazon MemoryDB": "MemoryDB",
}


def _parse_dt(v) -> Optional[date]:
    if v is None or v == "" or (isinstance(v, float) and v != v):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).replace("Z", "").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:26], fmt).date()
        except ValueError:
            continue
    return None


def _f(v, default=0.0) -> float:
    try:
        x = float(v)
        return default if x != x else x
    except (TypeError, ValueError):
        return default


def _ci(d: dict, *keys):
    """case-insensitive get from CE attribute dicts"""
    low = {k.lower(): v for k, v in (d or {}).items()}
    for k in keys:
        if k.lower() in low:
            return low[k.lower()]
    return None


def _window_hours(ws: date, we: date, start: Optional[date], end: Optional[date]) -> float:
    s = max(ws, start) if start else ws
    e = min(we, end - timedelta(days=1)) if end else we
    return max(0, (e - s).days + 1) * 24.0


class CommitmentMonitor:
    def __init__(self, cfg: dict, cur: CurDataset, ce: Optional[CostExplorer], asof: date):
        self.cfg = cfg
        self.cur = cur
        self.ce = ce
        self.asof = asof
        w = int(cfg["commitments"]["utilization"]["evaluation_window_days"])
        self.win_end = asof
        self.win_start = asof - timedelta(days=w - 1)
        self.coverage: dict[str, Optional[float]] = {}

    # ------------------------------------------------------------------ CUR
    def _savings_plans_from_cur(self) -> dict[str, Commitment]:
        df = self.cur.q("""
            WITH fee AS (
              SELECT savings_plan_savings_plan_a_r_n AS arn,
                     any_value(line_item_usage_account_id) AS account_id,
                     any_value(account_name) AS account_name,
                     any_value(savings_plan_offering_type) AS offering,
                     any_value(savings_plan_region) AS region,
                     any_value(savings_plan_purchase_term) AS term,
                     any_value(savings_plan_payment_option) AS payment,
                     max(savings_plan_start_time) AS start_time,
                     max(savings_plan_end_time) AS end_time,
                     sum(CASE WHEN CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ? THEN savings_plan_total_commitment_to_date END) AS win_commit,
                     sum(CASE WHEN CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ? THEN savings_plan_used_commitment END) AS win_used,
                     sum(CASE WHEN date_trunc('month', line_item_usage_start_date) = date_trunc('month', CAST(? AS DATE)) AND CAST(line_item_usage_start_date AS DATE) <= CAST(? AS DATE) THEN savings_plan_total_commitment_to_date END) AS mtd_commit,
                     sum(CASE WHEN date_trunc('month', line_item_usage_start_date) = date_trunc('month', CAST(? AS DATE)) AND CAST(line_item_usage_start_date AS DATE) <= CAST(? AS DATE) THEN savings_plan_used_commitment END) AS mtd_used,
                     avg(savings_plan_total_commitment_to_date) AS hourly_commit
              FROM cur
              WHERE line_item_line_item_type = 'SavingsPlanRecurringFee' AND savings_plan_savings_plan_a_r_n IS NOT NULL
                AND CAST(line_item_usage_start_date AS DATE) <= CAST(? AS DATE)   -- the CUR pre-lists the whole month's fee rows
              GROUP BY 1
            ), cov AS (
              SELECT savings_plan_savings_plan_a_r_n AS arn,
                     sum(line_item_unblended_cost - savings_plan_savings_plan_effective_cost) AS win_gross_savings
              FROM cur
              WHERE line_item_line_item_type = 'SavingsPlanCoveredUsage'
                AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
              GROUP BY 1
            )
            SELECT fee.*, COALESCE(cov.win_gross_savings, 0) AS win_gross_savings FROM fee LEFT JOIN cov USING (arn)
        """, [self.win_start, self.win_end, self.win_start, self.win_end, self.asof, self.asof, self.asof, self.asof, self.asof, self.win_start, self.win_end])
        out: dict[str, Commitment] = {}
        days = (self.win_end - self.win_start).days + 1
        for r in df.to_dict("records"):
            commit, used = _f(r["win_commit"]), _f(r["win_used"])
            util = (used / commit * 100) if commit > 0 else None
            mtd_c, mtd_u = _f(r["mtd_commit"]), _f(r["mtd_used"])
            # CUR can be hourly or daily granularity: derive $/hr from the window total
            hourly = commit / (days * 24) if commit > 0 else (mtd_c / (self.asof.day * 24) if mtd_c > 0 else 0.0)
            unused = commit - used
            c = Commitment(
                id=r["arn"], cloud="aws", kind="SavingsPlan",
                service=f"{r['offering'] or 'Savings Plan'}", account_id=str(r["account_id"]), account_name=str(r["account_name"] or ""),
                region=r["region"] or "any", description=f"${hourly:,.3f}/hr · {r['term'] or ''} {r['payment'] or ''}".strip(),
                start_date=_parse_dt(r["start_time"]), end_date=_parse_dt(r["end_time"]),
                utilization_pct=util, utilization_mtd_pct=(mtd_u / mtd_c * 100) if mtd_c > 0 else None,
                unused_cost=unused, net_savings=_f(r["win_gross_savings"]) - unused,
                commitment_monthly=hourly * 730,
            )
            c.monthly_savings_est = c.net_savings / days * 30 if days else 0
            out[c.id] = c
        return out

    def _reserved_from_cur(self) -> dict[str, Commitment]:
        df = self.cur.q("""
            WITH fee AS (
              SELECT reservation_reservation_a_r_n AS arn,
                     any_value(line_item_usage_account_id) AS account_id,
                     any_value(account_name) AS account_name,
                     any_value(line_item_product_code) AS product,
                     any_value(region) AS region,
                     any_value(line_item_usage_type) AS usage_type,
                     max(reservation_number_of_reservations) AS n,
                     max(reservation_start_time) AS start_time,
                     max(reservation_end_time) AS end_time,
                     -- latest billing period's monthly commitment (recurring + amortized upfront)
                     arg_max(COALESCE(line_item_unblended_cost,0) + COALESCE(reservation_amortized_upfront_fee_for_billing_period,0), line_item_usage_start_date) AS monthly_commit,
                     arg_max(line_item_usage_start_date, line_item_usage_start_date) AS period_start,
                     arg_max(COALESCE(reservation_unused_quantity,0), line_item_usage_start_date) AS unused_qty,
                     arg_max(COALESCE(reservation_total_reserved_units,0), line_item_usage_start_date) AS total_units
              FROM cur
              WHERE line_item_line_item_type = 'RIFee' AND reservation_reservation_a_r_n IS NOT NULL
              GROUP BY 1
            ), used AS (
              SELECT reservation_reservation_a_r_n AS arn,
                     any_value(product_instance_type) AS instance_type,
                     sum(CASE WHEN CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ? THEN reservation_effective_cost END) AS win_used,
                     sum(CASE WHEN CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ? THEN COALESCE(pricing_public_on_demand_cost, line_item_unblended_cost) END) AS win_od,
                     sum(CASE WHEN date_trunc('month', line_item_usage_start_date) = date_trunc('month', CAST(? AS DATE)) THEN reservation_effective_cost END) AS mtd_used
              FROM cur WHERE line_item_line_item_type = 'DiscountedUsage' AND reservation_reservation_a_r_n IS NOT NULL
              GROUP BY 1
            )
            SELECT fee.*, used.instance_type, COALESCE(win_used,0) AS win_used, COALESCE(win_od,0) AS win_od, COALESCE(mtd_used,0) AS mtd_used
            FROM fee LEFT JOIN used USING (arn)
        """, [self.win_start, self.win_end, self.win_start, self.win_end, self.asof])
        out: dict[str, Commitment] = {}
        for r in df.to_dict("records"):
            ps = _parse_dt(r["period_start"]) or self.asof.replace(day=1)
            dim = calendar.monthrange(ps.year, ps.month)[1]
            hourly = _f(r["monthly_commit"]) / (dim * 24) if dim else 0
            start, end = _parse_dt(r["start_time"]), _parse_dt(r["end_time"])
            win_commit = hourly * _window_hours(self.win_start, self.win_end, start, end)
            used = _f(r["win_used"])
            util = min(100.0, used / win_commit * 100) if win_commit > 0 else None
            mtd_hours = _window_hours(self.asof.replace(day=1), self.asof, start, end)
            mtd_commit = hourly * mtd_hours
            itype = r["instance_type"] or (str(r["usage_type"]).split(":")[-1] if r["usage_type"] else "")
            n = r["n"] or ""
            c = Commitment(
                id=r["arn"], cloud="aws", kind="ReservedInstance",
                service=SERVICE_LABEL.get(r["product"], r["product"] or "RI"),
                account_id=str(r["account_id"]), account_name=str(r["account_name"] or ""), region=r["region"] or "",
                description=f"{itype} x{n}".strip(" x") if itype else f"x{n}",
                start_date=start, end_date=end, utilization_pct=util,
                utilization_mtd_pct=min(100.0, _f(r["mtd_used"]) / mtd_commit * 100) if mtd_commit > 0 else None,
                unused_cost=max(0.0, win_commit - used), net_savings=_f(r["win_od"]) - win_commit,
                commitment_monthly=hourly * 730,
            )
            days = (self.win_end - self.win_start).days + 1
            c.monthly_savings_est = c.net_savings / days * 30
            out[c.id] = c
        return out

    def _coverage_from_cur(self) -> dict[str, Optional[float]]:
        df = self.cur.q("""
            SELECT CASE
                     WHEN line_item_product_code IN ('AmazonEC2','AWSLambda','AmazonECS','AmazonEKS') THEN 'Compute (SP)'
                     WHEN line_item_product_code = 'AmazonRDS' THEN 'RDS'
                     WHEN line_item_product_code = 'AmazonElastiCache' THEN 'ElastiCache'
                     WHEN line_item_product_code = 'AmazonES' THEN 'OpenSearch'
                     WHEN line_item_product_code = 'AmazonRedshift' THEN 'Redshift'
                   END AS bucket,
                   sum(CASE WHEN line_item_line_item_type IN ('SavingsPlanCoveredUsage','DiscountedUsage')
                            THEN COALESCE(pricing_public_on_demand_cost, line_item_unblended_cost) ELSE 0 END) AS covered,
                   sum(CASE WHEN line_item_line_item_type = 'Usage' THEN line_item_unblended_cost ELSE 0 END) AS on_demand
            FROM cur
            WHERE CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
              AND (regexp_matches(line_item_usage_type, '(BoxUsage|InstanceUsage|NodeUsage|Multi-AZUsage|Fargate|Lambda-GB-Second|DedicatedUsage|HeavyUsage)')
                   OR line_item_line_item_type IN ('SavingsPlanCoveredUsage','DiscountedUsage'))
            GROUP BY 1 HAVING bucket IS NOT NULL
        """, [self.win_start, self.win_end])
        out = {}
        for r in df.to_dict("records"):
            tot = _f(r["covered"]) + _f(r["on_demand"])
            if tot > 1:
                out[r["bucket"]] = _f(r["covered"]) / tot * 100
        return out

    # ------------------------------------------------------------- Cost Explorer
    def _merge_ce(self, inv: dict[str, Commitment]) -> None:
        if not self.ce or not self.ce.enabled:
            return
        end_ex = self.win_end + timedelta(days=1)
        for d in self.ce.sp_utilization_details(self.win_start, end_ex):
            arn = d.get("SavingsPlanArn")
            a = d.get("Attributes", {})
            u = d.get("Utilization", {})
            s = d.get("Savings", {})
            c = inv.get(arn) or Commitment(id=arn, cloud="aws", kind="SavingsPlan", service="Savings Plan", account_id="")
            c.account_id = str(_ci(a, "AccountId") or c.account_id)
            c.account_name = str(_ci(a, "AccountName") or c.account_name)
            c.service = str(_ci(a, "SavingsPlansType") or c.service)
            c.region = str(_ci(a, "Region") or c.region or "any")
            c.start_date = _parse_dt(_ci(a, "StartDateTime")) or c.start_date
            c.end_date = _parse_dt(_ci(a, "EndDateTime")) or c.end_date
            fee = _ci(a, "RecurringHourlyFee")
            if fee:
                c.description = f"${_f(fee):,.3f}/hr · {_ci(a, 'PurchaseTerm') or ''} {_ci(a, 'PaymentOption') or ''}".strip()
            if u.get("UtilizationPercentage") not in (None, ""):
                c.utilization_pct = _f(u["UtilizationPercentage"])
            c.unused_cost = _f(u.get("UnusedCommitment"), c.unused_cost)
            c.net_savings = _f(s.get("NetSavings"), c.net_savings)
            c.monthly_savings_est = c.net_savings / ((self.win_end - self.win_start).days + 1) * 30
            c.source = "merged" if arn in inv else "cost_explorer"
            inv[arn] = c

        for g in self.ce.ri_utilization_by_subscription(self.win_start, end_ex):
            a = g.get("Attributes", {})
            u = g.get("Utilization", {})
            lease = str(_ci(a, "leaseId") or g.get("Value") or "")
            match = next((k for k in inv if inv[k].kind == "ReservedInstance" and lease and k.endswith(lease)), None)
            c = inv.get(match) if match else Commitment(id=lease or str(g.get("Value")), cloud="aws", kind="ReservedInstance",
                                                         service=SERVICE_LABEL.get(g.get("_service"), g.get("_service", "RI")), account_id="")
            c.account_id = str(_ci(a, "accountId") or c.account_id)
            c.account_name = str(_ci(a, "accountName") or c.account_name)
            c.region = str(_ci(a, "region") or c.region)
            c.start_date = _parse_dt(_ci(a, "startDateTime")) or c.start_date
            c.end_date = _parse_dt(_ci(a, "endDateTime")) or c.end_date
            it, n = _ci(a, "instanceType"), _ci(a, "numberOfInstances")
            if it:
                c.description = f"{it} x{n}" if n else str(it)
            if u.get("UtilizationPercentage") not in (None, ""):
                c.utilization_pct = _f(u["UtilizationPercentage"])
            c.net_savings = _f(u.get("NetRISavings"), c.net_savings)
            purchased, unused_h = _f(u.get("PurchasedHours")), _f(u.get("UnusedHours"))
            amort = _f(u.get("TotalAmortizedFee"))
            if purchased > 0 and amort > 0:
                c.unused_cost = amort * unused_h / purchased
            c.monthly_savings_est = c.net_savings / ((self.win_end - self.win_start).days + 1) * 30
            c.source = "merged" if match else "cost_explorer"
            inv[c.id] = c

        sp_cov = self.ce.sp_coverage(self.win_start, end_ex)
        if sp_cov is not None:
            self.coverage["Compute (SP)"] = sp_cov
        for svc, label in (("Amazon Relational Database Service", "RDS"), ("Amazon ElastiCache", "ElastiCache")):
            v = self.ce.ri_coverage(svc, self.win_start, end_ex)
            if v is not None:
                self.coverage[label] = v

    # ------------------------------------------------------------------ public
    def inventory(self) -> list[Commitment]:
        inv: dict[str, Commitment] = {}
        inv.update(self._savings_plans_from_cur())
        inv.update(self._reserved_from_cur())
        self.coverage = self._coverage_from_cur()
        self._merge_ce(inv)
        # drop commitments that ended before the evaluation window
        items = [c for c in inv.values() if not c.end_date or c.end_date >= self.win_start - timedelta(days=1)]
        return sorted(items, key=lambda c: (c.end_date or date.max))
