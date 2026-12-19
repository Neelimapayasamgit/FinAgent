"""Current month (month-to-date) metrics and commitment decision support.

Answers "is it worth buying a commitment for what we run *now*?" - e.g. an RDS RI for
db.r5 sits idle because the database was upgraded to db.r7 this month:

  * MTD spend, pace vs the same days last month, per-account pace
  * on-demand database instances (RDS / ElastiCache / OpenSearch) running this month,
    with first-seen date, how much of the time they run, $/hour and monthly run-rate
  * mismatches: an underused RI next to new on-demand usage of the same service in the
    same account + region (the classic "we changed instance family" case)
  * options per mismatch: stay on-demand vs 1-year RI vs Database Savings Plan, using
    AWS Cost Explorer recommendations from the last 7 days (after the change) and 30 days
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any, Optional

import pandas as pd

DB_SERVICES = {"AmazonRDS": "RDS", "AmazonElastiCache": "ElastiCache", "AmazonES": "OpenSearch"}
CE_RI_SERVICE = {"RDS": "Amazon Relational Database Service", "ElastiCache": "Amazon ElastiCache", "OpenSearch": "Amazon OpenSearch Service"}
REGION_NAMES = {
    "us-east-1": "US East (N. Virginia)", "us-east-2": "US East (Ohio)", "us-west-2": "US West (Oregon)", "us-west-1": "US West (N. California)",
    "eu-central-1": "EU (Frankfurt)", "eu-west-1": "EU (Ireland)", "eu-west-2": "EU (London)", "eu-west-3": "EU (Paris)",
    "ap-south-1": "Asia Pacific (Mumbai)", "ap-southeast-1": "Asia Pacific (Singapore)", "ap-southeast-2": "Asia Pacific (Sydney)",
    "ap-northeast-1": "Asia Pacific (Tokyo)",
}
# rough 1-year no-upfront discounts, used only when Cost Explorer has no recommendation for the exact case
FALLBACK_DISCOUNT = {"RI": 0.30, "DBSP": 0.20}


def _f(v, d=0.0) -> float:
    try:
        x = float(v)
        return d if x != x else x
    except (TypeError, ValueError):
        return d


def _sp_summary(rec: Optional[dict]) -> Optional[dict]:
    s = (rec or {}).get("SavingsPlansPurchaseRecommendationSummary") or {}
    if not s or _f(s.get("HourlyCommitmentToPurchase")) <= 0:
        return None
    return {"hourly_commitment": round(_f(s.get("HourlyCommitmentToPurchase")), 3),
            "monthly_savings": round(_f(s.get("EstimatedMonthlySavingsAmount")), 2),
            "savings_pct": round(_f(s.get("EstimatedSavingsPercentage")), 1),
            "current_on_demand_spend": round(_f(s.get("CurrentOnDemandSpend")), 2)}


def _ri_details(details: list[dict]) -> list[dict]:
    out = []
    for d in details:
        inst = d.get("InstanceDetails", {})
        det = next(iter(inst.values()), {}) if inst else {}
        out.append({
            "account_id": str(d.get("AccountId", "")),
            "instance_type": det.get("InstanceType") or det.get("NodeType") or det.get("InstanceClass") or "",
            "region": det.get("Region", ""), "engine": det.get("DatabaseEngine") or det.get("ProductDescription") or "",
            "deployment": det.get("DeploymentOption", ""),
            "count": _f(d.get("RecommendedNumberOfInstancesToPurchase")),
            "monthly_savings": round(_f(d.get("EstimatedMonthlySavingsAmount")), 2),
            "savings_pct": round(_f(d.get("EstimatedMonthlySavingsPercentage")), 1),
            "monthly_ri_cost": round(_f(d.get("RecurringStandardMonthlyCost")) + _f(d.get("UpfrontCost")) / 12, 2),
            "monthly_on_demand": round(_f(d.get("EstimatedMonthlyOnDemandCost")), 2),
            "breakeven_months": round(_f(d.get("EstimatedBreakEvenInMonths")), 1),
            "avg_utilization": round(_f(d.get("AverageUtilization")), 1),
        })
    return out


def cost_explorer_options(agent) -> dict[str, Any]:
    """Purchase recommendations with a 7-day lookback (reflects this month's changes) next to 30 days."""
    ce = agent.ce
    out: dict[str, Any] = {"available": bool(ce and ce.enabled), "savings_plans": [], "ri": {}}
    if not out["available"]:
        return out
    for sp_type, label in (("DATABASE_SP", "Database Savings Plan"), ("COMPUTE_SP", "Compute Savings Plan")):
        for lb in ("SEVEN_DAYS", "THIRTY_DAYS"):
            s = _sp_summary(ce.sp_purchase_recommendation(sp_type, lookback=lb))
            out["savings_plans"].append({"type": label, "lookback": "7 days" if lb == "SEVEN_DAYS" else "30 days", **(s or {"none": True})})
    for svc, ce_name in CE_RI_SERVICE.items():
        out["ri"][svc] = {"7 days": _ri_details(ce.ri_purchase_recommendations(ce_name, lookback="SEVEN_DAYS")),
                          "30 days": _ri_details(ce.ri_purchase_recommendations(ce_name, lookback="THIRTY_DAYS"))}
    out["available"] = ce.enabled
    return out


def on_demand_db_instances(cur, asof: date) -> list[dict]:
    """On-demand (not RI-covered) database instance usage in the current month, per account/region/type."""
    if cur is None or not cur.loaded:
        return []
    first = asof.replace(day=1)
    d7 = asof - timedelta(days=6)
    df = cur.q(f"""
        SELECT line_item_usage_account_id AS account_id, any_value(account_name) AS account_name, region,
               line_item_product_code AS product, product_instance_type AS instance_type,
               any_value(product_database_engine) AS engine, any_value(product_deployment_option) AS deployment,
               min(CAST(line_item_usage_start_date AS DATE)) AS first_seen, max(CAST(line_item_usage_start_date AS DATE)) AS last_seen,
               sum(line_item_usage_amount) AS hours_mtd, sum(line_item_unblended_cost) AS cost_mtd,
               sum(CASE WHEN CAST(line_item_usage_start_date AS DATE) >= ? THEN line_item_usage_amount ELSE 0 END) AS hours_7d,
               sum(CASE WHEN CAST(line_item_usage_start_date AS DATE) >= ? THEN line_item_unblended_cost ELSE 0 END) AS cost_7d
        FROM cur
        WHERE line_item_line_item_type = 'Usage'
          AND line_item_product_code IN ({",".join(f"'{p}'" for p in DB_SERVICES)})
          AND regexp_matches(line_item_usage_type, '(InstanceUsage|NodeUsage|Multi-AZUsage|ESInstance)')
          AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
          AND product_instance_type IS NOT NULL
        GROUP BY 1, 3, 4, 5
        HAVING sum(line_item_unblended_cost) > 1
        ORDER BY cost_7d DESC
    """, [d7, d7, first, asof])
    days_7 = (asof - d7).days + 1
    out = []
    for r in df.to_dict("records"):
        r["first_seen"] = pd.Timestamp(r["first_seen"]).date()
        h7, c7 = _f(r["hours_7d"]), _f(r["cost_7d"])
        avg_inst = h7 / (days_7 * 24) if h7 else 0.0
        out.append({
            "account_id": _s(r["account_id"]), "account_name": _s(r["account_name"]) or _s(r["account_id"]), "region": _s(r["region"]),
            "service": DB_SERVICES.get(r["product"], r["product"]), "instance_type": _s(r["instance_type"]),
            "engine": _s(r["engine"]), "deployment": _s(r["deployment"]),
            "first_seen": str(r["first_seen"]), "new_this_month": r["first_seen"] > first + timedelta(days=1),
            "hours_mtd": round(_f(r["hours_mtd"]), 1), "cost_mtd": round(_f(r["cost_mtd"]), 2),
            "avg_instances_7d": round(avg_inst, 2),
            "running_pct_7d": round(min(100.0, avg_inst / max(1, round(avg_inst)) * 100) if avg_inst >= 0.5 else avg_inst * 100, 1),
            "hourly_rate": round(c7 / h7, 4) if h7 else None,
            "monthly_run_rate": round(c7 / days_7 * 30, 2),
        })
    return out


def _s(v) -> str:
    return "" if v is None or (isinstance(v, float) and v != v) else str(v)


def _family(itype: str) -> str:
    # db.r5.xlarge -> r5 ; r6g.large.search -> r6g ; cache.r6g.large -> r6g
    parts = [p for p in (itype or "").split(".") if p not in ("db", "cache", "search")]
    return parts[0] if parts else ""


def build_current_month(agent) -> dict[str, Any]:
    asof = agent.asof
    first = asof.replace(day=1)
    df = agent.df
    dim = calendar.monthrange(asof.year, asof.month)[1]
    prev_end_day = min(asof.day, calendar.monthrange((first - timedelta(days=1)).year, (first - timedelta(days=1)).month)[1])
    prev_first = (first - timedelta(days=1)).replace(day=1)
    prev_same_end = prev_first.replace(day=prev_end_day)

    def window(d0, d1):
        if df.empty:
            return df
        return df[(df["date"] >= d0) & (df["date"] <= d1)]

    cur_w, prev_w = window(first, asof), window(prev_first, prev_same_end)
    mtd, prev_same = float(cur_w["cost"].sum()), float(prev_w["cost"].sum())
    a = cur_w.groupby(["account_id", "account_name"])["cost"].sum().rename("mtd")
    b = prev_w.groupby(["account_id", "account_name"])["cost"].sum().rename("prev")
    acc = pd.concat([a, b], axis=1).fillna(0).reset_index().sort_values("mtd", ascending=False)
    accounts = [{"account_id": str(r.account_id), "account_name": str(r.account_name), "mtd": round(r.mtd, 2), "prev_same_period": round(r.prev, 2),
                 "change_pct": round((r.mtd - r.prev) / r.prev * 100, 1) if r.prev else None} for r in acc.itertuples()]
    fc = agent.forecasts()[0]

    commitments = agent.commitments()
    cm = [{"type": c.kind, "service": c.service, "account_name": c.account_name, "region": c.region, "description": c.description,
           "utilization_mtd_pct": None if c.utilization_mtd_pct is None else round(c.utilization_mtd_pct, 1),
           "utilization_7d_pct": None if c.utilization_pct is None else round(c.utilization_pct, 1)} for c in commitments]

    od = on_demand_db_instances(agent.cur, asof)
    ce_opts = cost_explorer_options(agent)
    warn = float(agent.cfg["commitments"]["utilization"]["warning_pct"])
    win = int(agent.cfg["commitments"]["utilization"]["evaluation_window_days"])

    # ---- mismatches + decision options
    db_sp_7 = next((s for s in ce_opts["savings_plans"] if s["type"] == "Database Savings Plan" and s["lookback"] == "7 days" and not s.get("none")), None)
    decisions = []
    used_od = set()
    for c in commitments:
        if c.kind != "ReservedInstance" or c.service not in CE_RI_SERVICE or c.utilization_pct is None or c.utilization_pct >= warn:
            continue
        cands = [o for o in od if o["account_id"] == c.account_id and o["region"] == c.region and o["service"] == c.service]
        if not cands:
            continue
        new = max(cands, key=lambda o: (o["new_this_month"], o["monthly_run_rate"]))
        used_od.add((new["account_id"], new["region"], new["instance_type"]))
        decisions.append(_decision(c, new, ce_opts, db_sp_7, win))
    # steady new on-demand DB usage without an idle RI next to it (still worth a decision)
    for o in od:
        if (o["account_id"], o["region"], o["instance_type"]) in used_od:
            continue
        if o["new_this_month"] and o["avg_instances_7d"] >= 0.9 and o["monthly_run_rate"] >= 50:
            decisions.append(_decision(None, o, ce_opts, db_sp_7, win))

    return {"period": {"start": first.isoformat(), "asof": asof.isoformat(), "days": asof.day, "days_in_month": dim,
                       "compare_start": prev_first.isoformat(), "compare_end": prev_same_end.isoformat()},
            "mtd": round(mtd, 2), "prev_same_period": round(prev_same, 2),
            "pace_pct": round((mtd - prev_same) / prev_same * 100, 1) if prev_same else None,
            "forecast": round(fc["forecast"], 2), "run_rate_daily": round(fc["run_rate_daily"], 2),
            "accounts": accounts, "commitments": cm, "on_demand_db": od, "decisions": decisions, "cost_explorer": ce_opts}


def _decision(ri, new: dict, ce_opts: dict, db_sp_7: Optional[dict], win: int) -> dict:
    """Option table for one workload: on-demand vs new RI vs Database Savings Plan."""
    run = new["monthly_run_rate"]
    steady = new["avg_instances_7d"] >= 0.9
    options = [{"option": "Stay on-demand", "monthly_cost": round(run, 2), "monthly_savings": 0.0, "commitment": "none",
                "flexibility": "full", "source": "CUR (last 7 days run-rate)"}]
    # matching RI recommendation (7-day lookback first)
    ri_rec = None
    for lb in ("7 days", "30 days"):
        for r in ce_opts.get("ri", {}).get(new["service"], {}).get(lb, []):
            if r["instance_type"] == new["instance_type"] and (not r["account_id"] or r["account_id"] == new["account_id"]) \
                    and (not r["region"] or r["region"] == REGION_NAMES.get(new["region"], r["region"])):
                ri_rec = {**r, "lookback": lb}
                break
        if ri_rec:
            break
    if ri_rec and ri_rec["count"]:
        per = ri_rec["monthly_savings"] / ri_rec["count"]
        sav = min(per * max(1, round(new["avg_instances_7d"])), run)
        options.append({"option": f"1-year RI for {new['instance_type']}", "monthly_cost": round(run - sav, 2), "monthly_savings": round(sav, 2),
                        "commitment": f"{ri_rec['count']:.0f} × {new['instance_type']}, break-even {ri_rec['breakeven_months']} months",
                        "flexibility": "same family/region/engine only", "source": f"Cost Explorer RI recommendation ({ri_rec['lookback']})"})
    else:
        sav = run * FALLBACK_DISCOUNT["RI"] if steady else 0.0
        options.append({"option": f"1-year RI for {new['instance_type']}", "monthly_cost": round(run - sav, 2), "monthly_savings": round(sav, 2),
                        "commitment": f"{max(1, round(new['avg_instances_7d']))} × {new['instance_type']}",
                        "flexibility": "same family/region/engine only",
                        "source": "estimate (~30% typical, no Cost Explorer recommendation yet: needs more days of history)"})
    if db_sp_7 and db_sp_7.get("savings_pct"):
        pct = db_sp_7["savings_pct"] / 100
        src = "Cost Explorer Database SP recommendation (7 days)"
    else:
        pct = FALLBACK_DISCOUNT["DBSP"]
        src = "estimate (Database SPs save up to 35%; check Cost Explorer → Savings Plans → Recommendations → Database)"
    sav = run * pct if steady else 0.0
    options.append({"option": "Database Savings Plan (1 year)", "monthly_cost": round(run - sav, 2), "monthly_savings": round(sav, 2),
                    "commitment": f"≈ ${(run - sav) / 730:.3f}/hr for this workload",
                    "flexibility": "any DB engine, family, size, region (RDS, Aurora, ElastiCache, OpenSearch …)", "source": src})

    sunk = None
    if ri is not None:
        months_left = max(0.0, (ri.end_date - date.today()).days / 30.4) if ri.end_date else None
        waste_m = ri.unused_cost / win * 30
        sunk = {"description": f"{ri.service} RI {ri.description}", "utilization_pct": ri.utilization_pct, "end_date": ri.end_date.isoformat() if ri.end_date else None,
                "monthly_waste": round(waste_m, 2), "remaining_waste": round(waste_m * months_left, 2) if months_left is not None else None}

    best = max(options[1:], key=lambda o: o["monthly_savings"])
    if not steady:
        verdict = (f"Not yet: {new['instance_type']} ran only {new['running_pct_7d']:.0f}% of the last 7 days. "
                   "Commitments pay off for 24×7 usage; stay on-demand (or schedule UAT off-hours) and re-check next week.")
    else:
        ri_opt, dbsp_opt = options[1], options[2]
        if dbsp_opt["monthly_savings"] >= ri_opt["monthly_savings"] * 0.8:
            verdict = (f"Yes, commit, preferably with a Database Savings Plan: about ${dbsp_opt['monthly_savings']:,.0f}/month saved and it keeps covering "
                       "you if the instance changes family, size or region again (it doesn't stack with RIs on the same usage).")
        else:
            verdict = (f"Yes, commit: a 1-year RI for {new['instance_type']} saves the most (about ${ri_opt['monthly_savings']:,.0f}/month), "
                       "but only if the instance type stays fixed for a year; the Database Savings Plan saves less but survives the next upgrade.")
    import re as _re
    if steady and _re.search(r"(uat|dev|qa|test|stag|sandbox)", new["account_name"], _re.I):
        verdict += (" As a non-production database, first check whether it must run 24×7: if it can be stopped nights/weekends "
                    "(RDS allows stops of up to 7 days at a time), staying on-demand with a schedule usually beats any commitment.")
    if all("estimate" in o["source"] for o in options[1:]):
        verdict += " Both commitment figures are estimates; confirm in Cost Explorer once 7 days of the new usage are recorded."
    if sunk:
        verdict += (f" The old {sunk['description']} can't cover {new['instance_type']} (different family) and keeps costing about "
                    f"${sunk['monthly_waste']:,.0f}/month until {sunk['end_date']} whatever you choose: don't renew it.")
    return {"account_name": new["account_name"], "account_id": new["account_id"], "region": new["region"], "service": new["service"],
            "workload": new, "idle_commitment": sunk, "options": options, "best": best["option"], "verdict": verdict, "steady": steady}
