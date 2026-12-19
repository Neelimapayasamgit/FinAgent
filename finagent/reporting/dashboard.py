"""Leadership dashboard: one self-contained HTML page + the JSON snapshot behind it.

Built around three questions:
  1. Are our Savings Plans and Reserved Instances being used, and what do they save?
  2. What new commitments should we buy (and which should we not renew)?
  3. One consolidated view of every commitment across all linked accounts
     (EC2 Savings Plan in the management account, RDS / OpenSearch / ElastiCache
     RIs in member accounts).

The snapshot JSON is the contract: `render_dashboard(snapshot)` needs nothing else,
so a page can be re-rendered later from a saved JSON without AWS access.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from html import escape
from pathlib import Path
from typing import Any

import pandas as pd

from finagent.reporting import svg
from finagent.reporting.excel import friendly_service

SP_NAMES = {
    "ComputeSavingsPlans": "Compute Savings Plan", "Compute": "Compute Savings Plan", "COMPUTE_SP": "Compute Savings Plan",
    "EC2InstanceSavingsPlans": "EC2 Instance Savings Plan", "EC2Instance": "EC2 Instance Savings Plan",
    "SageMakerSavingsPlans": "SageMaker Savings Plan", "SageMaker": "SageMaker Savings Plan",
}


SERVICE_NAMES = {
    "AmazonEC2": "EC2 (compute, EBS, NAT)", "AmazonS3": "S3", "AmazonRDS": "RDS", "AmazonES": "OpenSearch", "AmazonElastiCache": "ElastiCache",
    "AmazonCloudWatch": "CloudWatch", "AWSDataTransfer": "Data transfer", "AWSGlue": "Glue", "AmazonVPC": "VPC", "AWSLambda": "Lambda",
    "AmazonEKS": "EKS", "AmazonECS": "ECS", "AmazonDynamoDB": "DynamoDB", "AmazonRedshift": "Redshift", "AWSSupportBusiness": "Support (Business)",
    "AWSSupportEnterprise": "Support (Enterprise)", "ComputeSavingsPlans": "Savings Plans (unused commitment)", "AmazonSageMaker": "SageMaker",
    "AWSELB": "Load balancers", "AmazonRoute53": "Route 53", "AmazonCloudFront": "CloudFront", "AWSCloudTrail": "CloudTrail", "AmazonGuardDuty": "GuardDuty",
    "awskms": "KMS", "AWSSecretsManager": "Secrets Manager", "AmazonMSK": "MSK (Kafka)", "AmazonECR": "ECR", "AWSConfig": "Config", "AmazonSNS": "SNS", "AWSQueueService": "SQS",
}


def _label_month(ym: str) -> str:
    return date(int(ym[:4]), int(ym[5:7]), 1).strftime("%b %y")


def _num(v, default=0.0) -> float:
    try:
        x = float(v)
        return default if x != x else x
    except (TypeError, ValueError):
        return default


def commitment_type(c: dict) -> str:
    if c["kind"] == "SavingsPlan":
        return SP_NAMES.get(c.get("service", ""), c.get("service") or "Savings Plan")
    if c["kind"] == "CUD":
        return "GCP CUD"
    return f"{c.get('service') or 'RI'} Reserved Instance"


def monthly_series(df: pd.DataFrame) -> tuple[list[dict], list[dict]]:
    """Monthly spend per cloud and monthly commitment metrics from a unified daily frame."""
    if df.empty:
        return [], []
    m = df.copy()
    m["month"] = pd.to_datetime(m["date"]).dt.strftime("%Y-%m")
    spend = m.groupby(["month", "cloud"])["cost"].sum().reset_index()
    cov = m[m["line_item_type"].isin(("SavingsPlanCoveredUsage", "DiscountedUsage"))]
    fee = m[m["line_item_type"].isin(("SavingsPlanRecurringFee", "RIFee"))]
    months = sorted(m["month"].unique())
    od = cov.groupby("month")["on_demand_cost"].sum().reindex(months).fillna(0)
    eff = cov.groupby("month")["cost"].sum().reindex(months).fillna(0)
    unused = fee.groupby("month")["cost"].sum().reindex(months).fillna(0)
    commit = []
    for mo in months:
        o, e, u = float(od[mo]), float(eff[mo]), float(unused[mo])
        net = o - e - u
        commit.append({"month": mo, "on_demand_value": round(o, 2), "cost_at_commitment_rates": round(e, 2), "unused_commitment": round(u, 2),
                       "net_savings": round(net, 2), "savings_rate_pct": round(net / o * 100, 2) if o else None,
                       "utilization_pct": round(e / (e + u) * 100, 2) if (e + u) else None})
    return [{"month": r.month, "cloud": r.cloud, "cost": round(float(r.cost), 2)} for r in spend.itertuples()], commit


def build_snapshot(agent) -> dict[str, Any]:
    """Collect every number the dashboard shows from a loaded Agent."""
    from finagent.alerts.rules import renewal_advice
    from finagent.analysis.summary import month_bounds, summarize

    cfg = agent.cfg
    warn = float(cfg["commitments"]["utilization"]["warning_pct"])
    crit = float(cfg["commitments"]["utilization"]["critical_pct"])
    win = int(cfg["commitments"]["utilization"]["evaluation_window_days"])

    # --- full history: every saved month (append-only store) + months loaded this run
    hist = agent.full_history()
    monthly_spend, monthly_commit = monthly_series(hist)
    today = agent.today
    cur_month = today.strftime("%Y-%m")
    monthly_spend_closed = [r for r in monthly_spend if r["month"] < cur_month]
    monthly_commit_closed = [r for r in monthly_commit if r["month"] < cur_month]

    s, e, ps, pe = month_bounds(today)
    last = summarize(agent.df if not agent.df.empty else hist, s, e, ps, pe, cfg["aws"].get("tag_keys", []))
    fc = agent.forecasts()[0]
    items = [c.to_dict() for c in agent.commitments()]
    for c in items:
        c["type"] = commitment_type(c)
        u = c.get("utilization_pct")
        c["status"] = "critical" if (u is not None and u < crit) else ("warning" if (u is not None and u < warn) else "good")
        c["count"] = int(m.group(1)) if (m := re.search(r"x(\d+)", c.get("description") or "")) else None
    recs = agent.recommendations()
    unused = agent.unused_resources()

    # --- consolidated commitments per account
    acct_rows: dict[str, dict] = {}
    for c in items:
        a = acct_rows.setdefault(c["account_id"], {"account_id": c["account_id"], "account_name": c.get("account_name") or c["account_id"],
                                                   "commitments": 0, "monthly_commitment": 0.0, "monthly_savings": 0.0, "unused_window": 0.0, "by_type": {}})
        a["commitments"] += 1
        a["monthly_commitment"] += _num(c.get("commitment_monthly"))
        a["monthly_savings"] += _num(c.get("monthly_savings_est"))
        a["unused_window"] += _num(c.get("unused_cost"))
        t = a["by_type"].setdefault(c["type"], {"count": 0, "units": 0})
        t["count"] += 1
        t["units"] += c["count"] or 0
    by_account = sorted(acct_rows.values(), key=lambda r: -r["monthly_commitment"])
    types = sorted({c["type"] for c in items}, key=lambda t: (0 if "Savings Plan" in t else 1, t))

    weighted = [(c["utilization_pct"], _num(c.get("commitment_monthly")) or 1) for c in items if c.get("utilization_pct") is not None]
    util_w = sum(u * w for u, w in weighted) / sum(w for _, w in weighted) if weighted else None

    purchase = [r.to_dict() for r in recs if r.category == "commitment" and r.title.startswith(("Buy", "Reserve", "Extend"))]
    hygiene = [r.to_dict() for r in recs if r.category == "commitment" and r.title.startswith("Underutilized")]
    other = [r.to_dict() for r in recs if r.category not in ("commitment", "unused")]
    renewals = []
    for c in sorted([c for c in agent.commitments() if c.days_left is not None and 0 < c.days_left <= 120], key=lambda c: c.days_left):
        renewals.append({"id": c.id, "type": commitment_type(c.to_dict()), "account_name": c.account_name, "description": c.description,
                         "end_date": c.end_date.isoformat() if c.end_date else None, "days_left": c.days_left,
                         "utilization_pct": c.utilization_pct, "monthly_savings": round(c.monthly_savings_est, 2),
                         "advice": renewal_advice(c, warn)})

    by_acc_unused: dict[str, dict] = {}
    for u in unused:
        r = by_acc_unused.setdefault(u.account_name, {"account_name": u.account_name, "count": 0, "monthly_cost": 0.0})
        r["count"] += 1
        r["monthly_cost"] += u.monthly_cost or 0 if u.action != "review" else 0
    unused_total = sum(u.monthly_cost or 0 for u in unused if u.action != "review")
    purchase_total = sum(_num(r.get("estimated_monthly_savings")) for r in purchase)
    other_total = sum(_num(r.get("estimated_monthly_savings")) for r in other)
    last_commit = monthly_commit_closed[-1] if monthly_commit_closed else {}

    accounts_seen = sorted(set(hist["account_id"].astype(str)) if not hist.empty else set())

    # ---- current month (MTD) metrics + commitment decisions
    try:
        from finagent.analysis.current_month import build_current_month
        current = build_current_month(agent)
    except Exception as e:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("current-month analysis failed")
        current = {"error": f"{type(e).__name__}: {e}"}

    rchanges = agent.resource_changes("monthly")

    # ---- "what needs attention": the few decisions leadership has to make
    attention: list[dict] = []
    soon = [c for c in items if c.get("days_left") is not None and 0 < c["days_left"] <= 90]
    if soon:
        by_type: dict[str, list] = {}
        for c in soon:
            by_type.setdefault(c["type"], []).append(c)
        for t, lst in by_type.items():
            first_end = min(c["end_date"] for c in lst)
            last_end = max(c["end_date"] for c in lst)
            when = first_end if first_end == last_end else f"{first_end} – {last_end}"
            attention.append({"severity": "critical" if min(c["days_left"] for c in lst) <= 30 else "warning",
                              "text": f"{len(lst)} {t}{'s' if len(lst) > 1 else ''} ({_m(sum(_num(c.get('commitment_monthly')) for c in lst))}/mo commitment, "
                                      f"{_m(sum(_num(c.get('monthly_savings_est')) for c in lst))}/mo savings) expire {when}. Decide renewal before then, or this usage moves to on-demand prices."})
    explained = set()
    for c in items:
        u = c.get("utilization_pct")
        if u is not None and u < crit and (c.get("days_left") or 0) > 0:
            if any(d.get("idle_commitment") and d["account_id"] == c["account_id"] and d["region"] == c.get("region") for d in (current.get("decisions") or [])):
                continue
            waste = _num(c.get("unused_cost")) / win * 30
            attention.append({"severity": "critical",
                              "text": f"{c['type']} {c.get('description')} in {c.get('account_name')} ({c.get('region')}) is {u:.0f}% used: about {_m(waste)}/mo paid for unused capacity until {c.get('end_date')}."})
    for dcs in (current.get("decisions") or []):
        w = dcs["workload"]
        best = next(o for o in dcs["options"] if o["option"] == dcs["best"])
        lead = (f"{dcs['account_name']} ({dcs['region']}): {dcs['idle_commitment']['description']} is idle since moving to on-demand {w['instance_type']}"
                if dcs.get("idle_commitment") else f"{dcs['account_name']} ({dcs['region']}): new on-demand {w['service']} {w['instance_type']} since {w['first_seen']}")
        attention.append({"severity": "warning", "text": lead + (f". Best option: {dcs['best']}, about {_m(best['monthly_savings'])}/mo (see This month)." if dcs["steady"] else ". Not steady yet: wait before committing (see This month).")})
    for r in purchase[:2]:
        if _num(r.get("estimated_monthly_savings")) > 0:
            cov_sp = (agent._coverage or {}).get("Compute (SP)")
            attention.append({"severity": "good", "text": f"{r['title']}: about {_m(r['estimated_monthly_savings'])}/mo savings"
                                                          + (f" (compute coverage is {cov_sp:.0f}% vs {cfg['commitments']['coverage']['target_pct']}% target)."
                                                             if cov_sp is not None and "Savings Plan" in r["title"] else ".")})
    for a in last.by_account:
        if a["prev_cost"] and a["change"] >= 500 and (a["change_pct"] or 0) >= 10:
            attention.append({"severity": "warning", "text": f"{a['account_name']} spend rose {a['change_pct']:.0f}% (+{_m(a['change'])}) in {s.strftime('%B')}."})
    attention += resource_change_attention(rchanges)
    opt = sum(_num(r.get("estimated_monthly_savings")) for r in other) + unused_total
    if opt >= 100:
        attention.append({"severity": "good", "text": f"Rightsizing and cleanup of unused resources can save about {_m(opt)}/mo (details in sections 3 and 5)."})
    return {
        "meta": {
            "title": cfg.get("dashboard", {}).get("title", "Cloud Cost & Commitments"),
            "organization": cfg.get("dashboard", {}).get("organization", ""),
            "generated_at": datetime.now().isoformat(timespec="minutes"),
            "data_through": agent.asof.isoformat(),
            "currency": agent.currency,
            "accounts": len(accounts_seen),
            "history_months": [r["month"] for r in monthly_commit_closed],
            "cost_explorer": bool(agent.ce and agent.ce.calls > 0 and not agent.ce.errors),
            "warnings": list(dict.fromkeys(agent.warnings)),
            "thresholds": {"warning_pct": warn, "critical_pct": crit, "window_days": win,
                           "coverage_target_pct": float(cfg["commitments"]["coverage"]["target_pct"])},
        },
        "attention": attention,
        "current_month": current,
        "resource_changes": rchanges,
        "kpis": {
            "last_month": {"label": s.strftime("%B %Y"), "total": round(last.total, 2), "previous": round(last.prev_total, 2), "change_pct": last.change_pct},
            "month_to_date": {"label": today.strftime("%B %Y"), "mtd": round(fc["mtd"], 2), "forecast": round(fc["forecast"], 2), "budget": fc.get("budget") or None},
            "savings_last_month": last_commit.get("net_savings"),
            "savings_rate_pct": last_commit.get("savings_rate_pct"),
            "utilization_weighted_pct": round(util_w, 1) if util_w is not None else None,
            "unused_commitment_month": round(sum(_num(c.get("unused_cost")) for c in items) / win * 30, 2),
            "opportunity_month": round(purchase_total + unused_total + other_total, 2),
            "commitments_active": len(items),
            "expiring_90d": sum(1 for c in items if c.get("days_left") is not None and 0 < c["days_left"] <= 90),
        },
        "monthly_spend": monthly_spend_closed,
        "monthly_commitment": monthly_commit_closed,
        "commitments": items,
        "commitment_types": types,
        "commitments_by_account": by_account,
        "coverage": {k: round(v, 1) for k, v in (agent._coverage or {}).items() if v is not None},
        "recommendations": {"purchase": purchase, "renewals": renewals, "do_not_renew": hygiene, "other": other[:12],
                            "purchase_total": round(purchase_total, 2), "other_total": round(other_total, 2)},
        "accounts_last_month": [{"account_name": r["account_name"], "account_id": r["account_id"], "cost": round(r["cost"], 2),
                                 "previous": round(r["prev_cost"], 2), "change_pct": r["change_pct"]} for r in last.by_account],
        "services_last_month": [{"service": SERVICE_NAMES.get(r["service"], friendly_service(r["service"])), "cost": round(r["cost"], 2), "change_pct": r["change_pct"]} for r in last.by_service[:10]],
        "unused": {"total_month": round(unused_total, 2), "count": len(unused),
                   "by_account": sorted(by_acc_unused.values(), key=lambda r: -r["monthly_cost"]),
                   "top": [u.to_dict() for u in unused[:15]]},
    }


# ----------------------------------------------------------------------------- render
def _m(v, dec=0) -> str:
    if v is None:
        return "–"
    v = float(v)
    return f"{'-' if v < 0 else ''}${abs(v):,.{dec}f}"


def _p(v, signed=False) -> str:
    if v is None:
        return "–"
    return f"{v:+.1f}%" if signed else f"{v:.1f}%"


def _delta(v, good_when_down=True) -> str:
    if v is None:
        return ""
    up = v > 0
    cls = ("bad" if up else "ok") if good_when_down else ("ok" if up else "bad")
    arrow = "▲" if up else "▼"
    return f'<span class="delta {cls}">{arrow} {abs(v):.1f}%</span>'


def _status(st: str, text: str) -> str:
    icon = {"good": "●", "warning": "▲", "critical": "■"}.get(st, "●")
    return f'<span class="status {st}"><i>{icon}</i>{escape(text)}</span>'


def render_dashboard(snap: dict[str, Any]) -> str:
    meta, k = snap["meta"], snap["kpis"]
    th = meta["thresholds"]
    warn, crit = th["warning_pct"], th["critical_pct"]

    # ---------- KPI tiles
    lm = k["last_month"]
    mtd = k["month_to_date"]
    tiles = [
        ("Spend · " + lm["label"], _m(lm["total"]), _delta(lm["change_pct"]) + f' <span class="sub">vs {_m(lm["previous"])}</span>'),
        ("Forecast · " + mtd["label"], _m(mtd["forecast"]), f'<span class="sub">{_m(mtd["mtd"])} so far' + (f' · budget {_m(mtd["budget"])}' if mtd.get("budget") else "") + "</span>"),
        ("Commitment savings · " + lm["label"], _m(k["savings_last_month"]), f'<span class="sub">{_p(k["savings_rate_pct"])} off on-demand for covered usage</span>'),
        ("Commitment utilization", _p(k["utilization_weighted_pct"]),
         _status("critical" if (k["utilization_weighted_pct"] or 100) < crit else ("warning" if (k["utilization_weighted_pct"] or 100) < warn else "good"),
                 f'{k["commitments_active"]} active · {k["expiring_90d"]} expire ≤ 90 days')),
        ("Unused commitment", _m(k["unused_commitment_month"]) + '<small>/mo</small>', '<span class="sub">paid for but not used (run-rate)</span>'),
        ("Savings opportunity", _m(k["opportunity_month"]) + '<small>/mo</small>', '<span class="sub">new plans + cleanup + optimizations</span>'),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="tl">{escape(a)}</div><div class="tv">{b}</div><div class="ts">{c}</div></div>' for a, b, c in tiles)

    # ---------- section 1: commitments table (SP first, then RIs by service)
    rows = []
    for c in sorted(snap["commitments"], key=lambda c: (0 if c["kind"] == "SavingsPlan" else 1, c["type"], c.get("account_name") or "")):
        dl = c.get("days_left")
        exp_st = "critical" if (dl is not None and dl <= 30) else ("warning" if (dl is not None and dl <= 90) else "good")
        rows.append(
            f'<tr><td><b>{escape(c["type"])}</b><div class="sub">{escape(c.get("description") or "")}{" · " + escape(c["region"]) if c.get("region") else ""}</div></td>'
            f'<td>{escape(c.get("account_name") or c["account_id"])}<div class="sub">{escape(c["account_id"])}</div></td>'
            f'<td class="n">{_m(c.get("commitment_monthly"))}</td>'
            f'<td>{svg.meter(c.get("utilization_pct"), warn=warn, crit=crit)}<div class="sub">month to date {_p(c.get("utilization_mtd_pct"))}</div></td>'
            f'<td class="n">{_m(c.get("monthly_savings_est"))}</td>'
            f'<td class="n">{escape(c.get("end_date") or "–")}<div>{_status(exp_st, f"{dl} days") if dl is not None else ""}</div></td></tr>')
    commit_table = ("<table><thead><tr><th>Commitment</th><th>Account</th><th class=n>Commitment / mo</th>"
                    f"<th>Utilization (last {th['window_days']} days)</th><th class=n>Net savings / mo</th><th class=n>Expires</th></tr></thead><tbody>"
                    + "".join(rows) + "</tbody></table>") if rows else '<p class="muted">No active Savings Plans or Reserved Instances found.</p>'

    mc = snap["monthly_commitment"]
    uvals = [r["utilization_pct"] for r in mc if r["utilization_pct"] is not None]
    ymin = 0 if not uvals or min(uvals) < 55 else 50
    util_chart = svg.line_chart([_label_month(r["month"]) for r in mc], [r["utilization_pct"] for r in mc], target=warn, ymin=ymin,
                                target_label=f"{warn:.0f}% target", name="Commitment utilization by month")
    sav_chart = svg.column_chart([_label_month(r["month"]) for r in mc], [r["net_savings"] for r in mc], color_var="--series-3",
                                 tip_prefix="Net commitment savings by month", highlight_last=True)

    # ---------- section 2: consolidated matrix
    types = snap["commitment_types"]
    mrows = []
    for a in snap["commitments_by_account"]:
        cells = []
        for t in types:
            v = a["by_type"].get(t)
            cells.append(f'<td class="n">{(str(v["count"]) + (f" <span class=sub>({v["units"]} node{'s' if v['units'] != 1 else ''})</span>" if v["units"] else "")) if v else "<span class=muted>–</span>"}</td>')
        mrows.append(f'<tr><td><b>{escape(a["account_name"])}</b><div class="sub">{escape(a["account_id"])}</div></td>{"".join(cells)}'
                     f'<td class="n">{_m(a["monthly_commitment"])}</td><td class="n">{_m(a["monthly_savings"])}</td></tr>')
    tot_c = sum(a["monthly_commitment"] for a in snap["commitments_by_account"])
    tot_s = sum(a["monthly_savings"] for a in snap["commitments_by_account"])
    matrix = ("<table><thead><tr><th>Account</th>" + "".join(f"<th class=n>{escape(t)}</th>" for t in types)
              + "<th class=n>Commitment / mo</th><th class=n>Savings / mo</th></tr></thead><tbody>" + "".join(mrows)
              + f'<tr class="total"><td>All accounts</td>{"<td></td>" * len(types)}<td class="n">{_m(tot_c)}</td><td class="n">{_m(tot_s)}</td></tr></tbody></table>') if mrows else ""
    cov = snap["coverage"]
    cov_chart = svg.hbars([(k_, v, f"{k_}: {v:.1f}% of eligible usage covered (target {th['coverage_target_pct']:.0f}%)") for k_, v in sorted(cov.items(), key=lambda x: -x[1])],
                          fmt=lambda v: f"{v:.0f}%", max_value=100, target=th["coverage_target_pct"], color_var="--series-1", width=1080) if cov else ""

    # ---------- section 3: recommendations
    R = snap["recommendations"]

    def rec_rows(lst, empty):
        if not lst:
            return f'<p class="muted">{empty}</p>'
        out = ["<table><tbody>"]
        for r in lst:
            sv = r.get("estimated_monthly_savings")
            out.append(f'<tr><td><b>{escape(r["title"])}</b><div class="sub">{escape(r["description"])}</div></td>'
                       f'<td class="n">{(_m(sv) + "<small>/mo</small>") if sv is not None else "<span class=muted>review</span>"}</td></tr>')
        out.append("</tbody></table>")
        return "".join(out)

    ren = R["renewals"]
    ren_html = ("<table><thead><tr><th>Commitment</th><th>Account</th><th class=n>Expires</th><th>Utilization</th><th>Recommendation</th></tr></thead><tbody>"
                + "".join(f'<tr><td><b>{escape(r["type"])}</b><div class="sub">{escape(r["description"] or "")}</div></td><td>{escape(r["account_name"] or "")}</td>'
                          f'<td class="n">{escape(r["end_date"] or "")}<div>{_status("critical" if r["days_left"] <= 30 else "warning", str(r["days_left"]) + " days")}</div></td>'
                          f'<td>{svg.meter(r["utilization_pct"], warn=warn, crit=crit)}</td><td class="sub">{escape(r["advice"])}</td></tr>' for r in ren)
                + "</tbody></table>") if ren else '<p class="muted">Nothing expires in the next 120 days.</p>'

    # ---------- section 4: spend
    ms = snap["monthly_spend"]
    months = sorted({r["month"] for r in ms})
    spend_vals = [sum(r["cost"] for r in ms if r["month"] == mo) for mo in months]
    spend_chart = svg.column_chart([_label_month(mo) for mo in months], spend_vals, tip_prefix="Monthly spend", highlight_last=True)
    acc = snap["accounts_last_month"]
    acc_chart = svg.hbars([(a["account_name"], a["cost"], f'{a["account_name"]}: {_m(a["cost"])} ({_p(a["change_pct"], True)} vs previous month)') for a in acc[:12]], width=520)
    svc_rows = "".join(f'<tr><td>{escape(r["service"])}</td><td class="n">{_m(r["cost"])}</td><td class="n">{_delta(r["change_pct"])}</td></tr>' for r in snap["services_last_month"])

    # ---------- section 5: unused
    U = snap["unused"]
    un_rows = "".join(f'<tr><td><b>{escape(u["service"])} {escape(u["resource_type"])}</b> {escape(u["name"] or u["resource_id"])}<div class="sub">{escape(u["reason"])}</div></td>'
                      f'<td>{escape(u["account_name"])}<div class="sub">{escape(u["region"])}</div></td>'
                      f'<td class="n">{_m(u["monthly_cost"]) if u["monthly_cost"] is not None else "–"}{" <span class=sub>est.</span>" if u["cost_source"] == "estimate" else ""}</td></tr>' for u in U["top"])
    un_acc = svg.hbars([(r["account_name"], r["monthly_cost"], f'{r["account_name"]}: {r["count"]} resources, {_m(r["monthly_cost"])}/month') for r in U["by_account"] if r["monthly_cost"] > 0][:11], width=1080)

    warn_html = "".join(f'<div class="banner">{escape(w)}</div>' for w in meta["warnings"])
    month_html = _render_current_month(snap.get("current_month") or {}, warn, crit)
    att = snap.get("attention") or []
    attention_html = ('<div class="card attention"><h2>What needs attention</h2><ul>'
                      + "".join(f'<li>{_status(a["severity"], "")}<span>{escape(a["text"])}</span></li>' for a in att)
                      + "</ul></div>") if att else ""
    hist_note = (f'{len(meta["history_months"])} months of history ({_label_month(meta["history_months"][0])} – {_label_month(meta["history_months"][-1])})'
                 if meta["history_months"] else "no closed months yet")
    title = escape(((meta.get("organization") + " · ") if meta.get("organization") else "") + meta["title"])

    return page_shell(title, f"""
<header><div><h1>{title}</h1><div class="lead" style="margin:4px 0 0">Savings Plans, Reserved Instances and spend across {meta["accounts"]} AWS accounts</div></div>
<div class="meta">Data through {escape(meta["data_through"])} · generated {escape(meta["generated_at"].replace("T", " "))}<br>{escape(hist_note)} · amortized cost, {escape(meta["currency"])}</div></header>
{warn_html}
<div class="tiles">{tiles_html}</div>
{attention_html}
{month_html}

<div class="card"><h2><span class="num">1</span>Savings Plans &amp; Reserved Instances: are they being used?</h2>
<p class="lead">Every active commitment in every account. Utilization below {warn:.0f}% means we pay for capacity we don't use; below {crit:.0f}% is critical. Expiry is flagged at 90 and 30 days.</p>
{commit_table}</div>

<div class="grid2">
<div class="card"><h2>Commitment utilization by month</h2><p class="lead">Share of commitment spend that was used; dashed line = {warn:.0f}% target.</p>{util_chart or '<p class="muted">No history yet.</p>'}</div>
<div class="card"><h2>Net savings from commitments by month</h2><p class="lead">On-demand value of covered usage minus what we paid, including unused commitment.</p>{sav_chart or '<p class="muted">No history yet.</p>'}</div>
</div>

<div class="card"><h2><span class="num">2</span>Consolidated view across accounts</h2>
<p class="lead">Where commitments live: the EC2 Savings Plan sits in the management account; RDS, OpenSearch and ElastiCache reservations sit in member accounts. Counts per account and type.</p>
{matrix}
{('<h2 style="margin-top:18px">Coverage by service</h2><p class="lead">Share of eligible usage running on a commitment; dashed line = ' + f"{th['coverage_target_pct']:.0f}" + '% target. Low coverage = on-demand spend that a new plan could discount.</p>' + cov_chart) if cov_chart else ''}
</div>

<div class="card"><h2><span class="num">3</span>Recommendations</h2>
<div class="split"><p class="lead">New commitments to buy, renewals to decide, and commitments not to renew.</p>
<div class="big">{_m(R["purchase_total"])}<small class="sub">/mo from new plans</small></div></div>
<h2 style="font-size:14px;margin-top:6px">Buy</h2>{rec_rows(R["purchase"], "No purchase recommendations (Cost Explorer unavailable or coverage already optimal).")}
<h2 style="font-size:14px;margin-top:16px">Renewals due (next 120 days)</h2>{ren_html}
<h2 style="font-size:14px;margin-top:16px">Do not renew / resize</h2>{rec_rows(R["do_not_renew"], "All commitments are above the utilization target.")}
{('<h2 style="font-size:14px;margin-top:16px">Other optimizations</h2>' + rec_rows(R["other"], "")) if R["other"] else ''}
</div>

<div class="grid2">
<div class="card"><h2><span class="num">4</span>Monthly spend</h2><p class="lead">Closed months, amortized.</p>{spend_chart or '<p class="muted">No history yet.</p>'}</div>
<div class="card"><h2>Spend by account · {escape(lm["label"])}</h2><p class="lead">Hover for change vs previous month.</p>{acc_chart}</div>
</div>
<div class="card"><h2>Top services · {escape(lm["label"])}</h2><table><thead><tr><th>Service</th><th class=n>Cost</th><th class=n>vs previous</th></tr></thead><tbody>{svc_rows}</tbody></table></div>

{render_resource_changes(snap.get("resource_changes") or {})}

<div class="card"><h2><span class="num">5</span>Unused resources</h2>
<div class="split"><p class="lead">Idle or orphaned resources found by scanning every account (read-only). Cost from the CUR; <i>est.</i> = list-price estimate.</p>
<div class="big">{_m(U["total_month"])}<small class="sub">/mo · {U["count"]} resources</small></div></div>
{un_acc}
{('<table style="margin-top:10px"><thead><tr><th>Resource</th><th>Account</th><th class=n>Cost / mo</th></tr></thead><tbody>' + un_rows + '</tbody></table>') if un_rows else '<p class="muted">No unused resources found, or the scan did not run.</p>'}
</div>

<footer>Generated by finAgent from the AWS Cost and Usage Report{", Cost Explorer" if meta["cost_explorer"] else ""} and read-only resource scans.
Amortized cost spreads upfront and recurring commitment fees over the usage they cover (Cost Explorer "Amortized costs" view).
Savings estimates are not fully additive. Snapshot data: finops_data JSON next to this file.</footer>
""")


def resource_change_attention(rc: dict, threshold: float = 300) -> list[dict]:
    """Attention bullets for material scale-ups and new resources."""
    if not rc or rc.get("error"):
        return []
    out = []
    for f in [x for x in rc.get("fleet", []) if x["delta"] > 0 and x["monthly_cost_change"] >= threshold][:2]:
        out.append({"severity": "warning", "text": f"{f['account_name']}: {f['rtype']} {f['instance_type']} fleet grew {f['avg_prev']:g} → {f['avg_now']:g} on average "
                                                   f"({rc['period']['label']} vs {rc['period']['prev_label']}), about +{_m(f['monthly_cost_change'])}/mo."})
    big_new = [n for n in rc.get("new", []) if n["monthly_run_rate"] >= threshold][:2]
    for n in big_new:
        out.append({"severity": "warning", "text": f"New {n['rtype']} {n['resource']}{(' (' + n['instance_type'] + ')') if n.get('instance_type') else ''} in {n['account_name']} "
                                                   f"since {n['first_seen']}: about {_m(n['monthly_run_rate'])}/mo."})
    return out


def render_resource_changes(rc: dict, number: str = "4b") -> str:
    if not rc:
        return ""
    if rc.get("error"):
        return f'<div class="banner">Resource change tracking unavailable: {escape(rc["error"])}</div>'
    per, t = rc["period"], rc["totals"]
    fleet = "".join(f'<tr><td><b>{escape(f["rtype"])}</b> {escape(f["instance_type"])}<div class="sub">{escape(f["account_name"])}</div></td>'
                    f'<td class="n">{f["avg_prev"]:g}</td><td class="n">{f["avg_now"]:g}</td>'
                    f'<td class="n"><span class="delta {"bad" if f["delta"] > 0 else "ok"}">{f["delta"]:+g}</span></td>'
                    f'<td class="n">{("+" if f["monthly_cost_change"] > 0 else "") + _m(f["monthly_cost_change"])}/mo</td></tr>' for f in rc["fleet"][:15])
    counts = "".join(f'<tr><td>{escape(c["rtype"])}</td><td class="n">{c["prev"]}</td><td class="n">{c["now"]}</td>'
                     f'<td class="n">{("<span class='delta bad'>+" + str(c["delta"]) + "</span>") if c["delta"] > 0 else (("<span class='delta ok'>" + str(c["delta"]) + "</span>") if c["delta"] < 0 else "–")}</td>'
                     f'<td class="n sub">+{c["new"]} / −{c["removed"]}</td></tr>' for c in rc["counts"] if c["prev"] or c["now"])
    new = "".join(f'<tr><td><b>{escape(n["rtype"])}</b> {escape(n["resource"])}{(" <span class=sub>" + escape(n["instance_type"]) + "</span>") if n.get("instance_type") else ""}'
                  f'<div class="sub">{escape(n["account_name"])} · {escape(n["region"] or "")}</div></td><td class="n">{escape(n["first_seen"])}</td>'
                  f'<td class="n">{_m(n["monthly_run_rate"])}/mo</td></tr>' for n in rc["new"][:12])
    rem = "".join(f'<tr><td><b>{escape(r["rtype"])}</b> {escape(r["resource"])}{(" <span class=sub>" + escape(r["instance_type"]) + "</span>") if r.get("instance_type") else ""}'
                  f'<div class="sub">{escape(r["account_name"])} · {escape(r["region"] or "")}</div></td><td class="n">{escape(r["last_seen"])}</td>'
                  f'<td class="n">{_m(r["monthly_cost_prev"])}/mo</td></tr>' for r in rc["removed"][:8])
    short = f' · {t["short_lived_ec2"]} short-lived EC2 instances (auto scaling, spot, CI) not listed' if t.get("short_lived_ec2") else ""
    return (f'<div class="card"><h2><span class="num">{escape(number)}</span>Resource changes: {escape(per["label"])} vs {escape(per["prev_label"])}</h2>'
            f'<p class="lead">From billed resources in every account (resources costing at least ${rc.get("min_cost", 1):g} in the period). '
            f'<b>{t["new"]}</b> new (≈ {_m(t["new_monthly_run_rate"])}/mo) · <b>{t["removed"]}</b> removed (≈ {_m(t["removed_monthly_cost"])}/mo){short}.</p>'
            + (f'<h3>Fleet size: average running instances</h3><table><thead><tr><th>Type · account</th><th class=n>Before</th><th class=n>Now</th><th class=n>Change</th><th class=n>Cost impact</th></tr></thead><tbody>{fleet}</tbody></table>'
               if fleet else '<p class="muted">No change in average running EC2 / RDS / ElastiCache / OpenSearch instances.</p>')
            + '<div class="grid2" style="margin-top:6px"><div>'
            + (f'<h3>New resources</h3><table><thead><tr><th>Resource</th><th class=n>First seen</th><th class=n>Run-rate</th></tr></thead><tbody>{new}</tbody></table>' if new else '<h3>New resources</h3><p class="muted">None.</p>')
            + '</div><div>'
            + (f'<h3>Removed resources</h3><table><thead><tr><th>Resource</th><th class=n>Last seen</th><th class=n>Was</th></tr></thead><tbody>{rem}</tbody></table>' if rem else '<h3>Removed resources</h3><p class="muted">None.</p>')
            + '</div></div>'
            + (f'<h3>Resource counts by type</h3><table><thead><tr><th>Type</th><th class=n>Before</th><th class=n>Now</th><th class=n>Change</th><th class=n>New / removed</th></tr></thead><tbody>{counts}</tbody></table>' if counts else "")
            + "</div>")


def _render_current_month(cm: dict, warn: float, crit: float) -> str:
    if not cm or cm.get("error"):
        return f'<div class="banner">Current-month analysis unavailable: {escape(cm.get("error", ""))}</div>' if cm.get("error") else ""
    per = cm["period"]
    d0 = date.fromisoformat(per["start"]).strftime("%d %b")
    d1 = date.fromisoformat(per["asof"]).strftime("%d %b %Y")
    c0 = date.fromisoformat(per["compare_start"]).strftime("%d %b")
    c1 = date.fromisoformat(per["compare_end"]).strftime("%d %b")
    tiles = (f'<div class="tiles" style="margin-bottom:12px">'
             f'<div class="tile"><div class="tl">Spend {d0} – {d1}</div><div class="tv">{_m(cm["mtd"])}</div><div class="ts">{_delta(cm.get("pace_pct"))} vs {c0} – {c1} ({_m(cm["prev_same_period"])})</div></div>'
             f'<div class="tile"><div class="tl">Month-end forecast</div><div class="tv">{_m(cm["forecast"])}</div><div class="ts">{_m(cm["run_rate_daily"])}/day recent run-rate</div></div>'
             f'<div class="tile"><div class="tl">On-demand database run-rate</div><div class="tv">{_m(sum(o["monthly_run_rate"] for o in cm["on_demand_db"]))}<small>/mo</small></div>'
             f'<div class="ts">{len(cm["on_demand_db"])} RDS / ElastiCache / OpenSearch types not covered by a commitment</div></div></div>')

    dec_html = ""
    for d in cm.get("decisions") or []:
        w = d["workload"]
        idle = d.get("idle_commitment")
        facts = (f'<b>{escape(w["service"])} {escape(w["instance_type"])}</b> {escape(w["engine"])} {escape(w["deployment"])} · first seen {escape(w["first_seen"])} · '
                 f'running {w["running_pct_7d"]:.0f}% of the last 7 days (avg {w["avg_instances_7d"]:.1f} instances) · '
                 f'{("$" + format(w["hourly_rate"], ".3f") + "/hr on-demand · ") if w.get("hourly_rate") else ""}{_m(w["monthly_run_rate"])}/mo run-rate')
        idle_line = (f'<div class="sub" style="margin-top:4px">Idle commitment: {escape(idle["description"])}: {_p(idle["utilization_pct"])} used, about {_m(idle["monthly_waste"])}/mo unused until {escape(idle["end_date"] or "")}'
                     + (f' (≈ {_m(idle["remaining_waste"])} left)' if idle.get("remaining_waste") else "") + "</div>") if idle else ""
        rows = "".join(f'<tr{" class=best" if o["option"] == d["best"] else ""}><td><b>{escape(o["option"])}</b><div class="sub">{escape(o["commitment"])}</div></td>'
                       f'<td class="n">{_m(o["monthly_cost"])}</td><td class="n">{_m(o["monthly_savings"]) if o["monthly_savings"] else "–"}</td>'
                       f'<td class="sub">{escape(o["flexibility"])}</td><td class="sub">{escape(o["source"])}</td></tr>' for o in d["options"])
        dec_html += (f'<div class="decision"><h3>{escape(d["account_name"])} · {escape(d["region"])}: should we commit?</h3><div class="sub">{facts}</div>{idle_line}'
                     f'<table style="margin-top:8px"><thead><tr><th>Option</th><th class=n>Cost / mo</th><th class=n>Saves / mo</th><th>Flexibility</th><th>Based on</th></tr></thead><tbody>{rows}</tbody></table>'
                     f'<div class="verdict">{escape(d["verdict"])}</div></div>')

    od_rows = "".join(f'<tr><td><b>{escape(o["service"])} {escape(o["instance_type"])}</b><div class="sub">{escape(o["engine"])} {escape(o["deployment"])}</div></td>'
                      f'<td>{escape(o["account_name"])}<div class="sub">{escape(o["region"])}</div></td><td class="n">{escape(o["first_seen"])}{" <span class=sub>new</span>" if o["new_this_month"] else ""}</td>'
                      f'<td class="n">{o["running_pct_7d"]:.0f}%</td><td class="n">{_m(o["cost_mtd"])}</td><td class="n">{_m(o["monthly_run_rate"])}</td></tr>' for o in cm["on_demand_db"][:12])
    ce = cm.get("cost_explorer") or {}
    if ce.get("available") and ce.get("savings_plans"):
        sp_rows = "".join(f'<tr><td>{escape(r["type"])}</td><td>{escape(r["lookback"])}</td>'
                          + (f'<td class="n">${r["hourly_commitment"]:.3f}/hr</td><td class="n">{_m(r["monthly_savings"])}</td><td class="n">{r["savings_pct"]:.0f}%</td>' if not r.get("none")
                             else '<td colspan=3 class="sub">no recommendation</td>') + "</tr>" for r in ce["savings_plans"])
        ce_html = ('<h3>AWS recommendations: last 7 days vs last 30 days</h3><p class="lead">The 7-day view reflects this month\'s changes (e.g. the r5 → r7 upgrade); '
                   'the 30-day view still mixes in the old setup. Prefer the 7-day figures for new purchases once usage is stable.</p>'
                   f'<table><thead><tr><th>Plan</th><th>Lookback</th><th class=n>Hourly commitment</th><th class=n>Saves / mo</th><th class=n>Discount</th></tr></thead><tbody>{sp_rows}</tbody></table>')
    else:
        ce_html = '<p class="muted">Cost Explorer recommendations unavailable in this run; options use typical discounts and are marked as estimates.</p>'

    return (f'<div class="card"><h2><span class="num">★</span>This month so far ({d0} – {d1})</h2>'
            f'<p class="lead">Month-to-date metrics and what to commit to for the usage running now. All amounts amortized; run-rates use the last 7 days.</p>'
            f'{tiles}{dec_html}'
            + (f'<h3>On-demand database instances this month</h3><table><thead><tr><th>Instance</th><th>Account</th><th class=n>First seen</th><th class=n>Running (7d)</th>'
               f'<th class=n>Cost MTD</th><th class=n>Run-rate / mo</th></tr></thead><tbody>{od_rows}</tbody></table>' if od_rows else "")
            + ce_html + "</div>")


PAGE_CSS = """
.viz-root{color-scheme:light;--surface-1:#ffffff;--page:#f6f7f9;--ink:#191919;--ink-2:#666666;--grid:#e7e7e7;--border:#e4e6ea;
--series-1:#257de0;--series-2:#f47230;--series-3:#00b894;--status-good:#0aac23;--status-warning:#fbb315;--status-serious:#f18a59;--status-critical:#dc3c3d;--ok-ink:#006c10;--bad-ink:#b42318}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;--ink:#efefef;--ink-2:#9c9c9c;--grid:#303030;--border:#2a2a2a;
--series-1:#338ced;--series-2:#e76624;--series-3:#00a888;--ok-ink:#3ccf55;--bad-ink:#ff7b7b}}
:root[data-theme="dark"] .viz-root{color-scheme:dark;--surface-1:#191919;--page:#0b0b0b;--ink:#efefef;--ink-2:#9c9c9c;--grid:#303030;--border:#2a2a2a;--series-1:#338ced;--series-2:#e76624;--series-3:#00a888;--ok-ink:#3ccf55;--bad-ink:#ff7b7b}
*{box-sizing:border-box} body{margin:0}
.viz-root{background:var(--page);color:var(--ink);font:14px/1.45 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;min-height:100vh}
.wrap{max-width:1180px;margin:0 auto;padding:28px 24px 48px}
header{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:24px;margin:0;letter-spacing:-.01em} h2{font-size:17px;margin:0 0 4px} .lead{color:var(--ink-2);margin:0 0 14px;font-size:13px}
.meta{color:var(--ink-2);font-size:12px;text-align:right}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:18px}
.tile,.card{background:var(--surface-1);border:1px solid var(--border);border-radius:10px}
.tile{padding:14px 16px} .tl{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--ink-2)}
.tv{font-size:26px;font-weight:650;margin:4px 0 2px;font-variant-numeric:tabular-nums} .tv small{font-size:13px;font-weight:500;color:var(--ink-2)}
.ts{font-size:12px;color:var(--ink-2)} .sub{font-size:12px;color:var(--ink-2)} .muted{color:var(--ink-2)}
.card{padding:18px 20px;margin-bottom:16px} .grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px} @media(max-width:900px){.grid2{grid-template-columns:1fr}}
.num{display:inline-block;background:var(--series-1);color:#fff;border-radius:50%;width:22px;height:22px;text-align:center;font-size:12px;line-height:22px;margin-right:8px;vertical-align:2px}
table{width:100%;border-collapse:collapse} th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.03em;color:var(--ink-2);font-weight:600;padding:8px;border-bottom:1px solid var(--border)}
td{padding:9px 8px;border-bottom:1px solid var(--grid);vertical-align:top;font-size:13px} .n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
tr.total td{font-weight:650;border-top:1px solid var(--border)}
.status{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--ink)} .status i{font-style:normal;font-size:10px}
.status.good i{color:var(--status-good)} .status.warning i{color:var(--status-warning)} .status.critical i{color:var(--status-critical)}
.delta{font-size:12px;font-weight:600} .delta.ok{color:var(--ok-ink)} .delta.bad{color:var(--bad-ink)}
.meter{display:inline-flex;align-items:center;gap:8px;white-space:nowrap} .meter b{font-weight:600;font-variant-numeric:tabular-nums}
.meter .track{fill:var(--grid)} .meter .tickmark{stroke:var(--ink-2);stroke-width:1}
svg.chart{width:100%;height:auto;display:block;overflow:visible} svg.chart.hb{max-width:100%;height:auto} .grid{stroke:var(--grid);stroke-width:1} .target{stroke:var(--ink-2);stroke-width:1;stroke-dasharray:4 3}
.tick{fill:var(--ink-2);font-size:11px} .vlabel{fill:var(--ink);font-size:12px;font-weight:600} .rowlabel{fill:var(--ink);font-size:12px}
.mark{cursor:default} .mark:hover{opacity:.8}
.banner{background:#fff7e0;border:1px solid #f5d77a;color:#6b4e00;border-radius:8px;padding:8px 12px;font-size:12px;margin-bottom:10px}
.split{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap} .big{font-size:20px;font-weight:650}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--surface-1);font-size:12px;padding:6px 9px;border-radius:6px;opacity:0;transition:opacity .08s;z-index:9;max-width:320px}
footer{color:var(--ink-2);font-size:12px;margin-top:20px}
h3{font-size:14px;margin:16px 0 4px} .decision{border:1px solid var(--border);border-radius:8px;padding:12px 14px;margin:12px 0} .decision h3{margin-top:0}
tr.best td{background:color-mix(in srgb,var(--status-good) 9%,transparent)}
.verdict{margin-top:10px;padding:10px 12px;border-left:3px solid var(--series-1);background:color-mix(in srgb,var(--series-1) 7%,transparent);font-size:13px;border-radius:0 6px 6px 0}
.attention ul{list-style:none;margin:8px 0 0;padding:0} .attention li{display:flex;gap:8px;align-items:baseline;padding:6px 0;border-bottom:1px solid var(--grid);font-size:14px}
.attention li:last-child{border-bottom:0} .attention .status{flex:0 0 auto}
@page{size:A4 landscape;margin:9mm} @media print{.viz-root{background:#fff;min-height:0} .wrap{max-width:none;padding:0} .card,.tile,.decision{break-inside:avoid} .grid2{grid-template-columns:1fr 1fr} #tip{display:none} .lead{font-size:11px}}
"""

TIP_SCRIPT = """
(function(){var t=document.getElementById('tip');document.addEventListener('mousemove',function(e){var m=e.target.closest('[data-tip]');
if(!m){t.style.opacity=0;return}t.textContent=m.getAttribute('data-tip');t.style.opacity=1;
var x=e.clientX+14,y=e.clientY+14;if(x+t.offsetWidth>innerWidth-8)x=e.clientX-t.offsetWidth-14;if(y+t.offsetHeight>innerHeight-8)y=e.clientY-t.offsetHeight-14;
t.style.left=x+'px';t.style.top=y+'px'})})();
"""


def page_shell(title: str, body: str) -> str:
    """Self-contained HTML page (inline CSS + SVG + tiny tooltip script). Shared by the dashboard and the weekly report."""
    return ("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{title}</title><style>{PAGE_CSS}</style></head>"
            f'<body><div class="viz-root"><div class="wrap">{body}</div><div id="tip" role="tooltip"></div></div>'
            f"<script>{TIP_SCRIPT}</script></body></html>")


def write_dashboard(snap: dict, out_dir: str, stamp: str) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    j = out / f"finops_data_{stamp}.json"
    h = out / f"finops_dashboard_{stamp}.html"
    j.write_text(json.dumps(snap, indent=2, default=str), encoding="utf-8")
    h.write_text(render_dashboard(json.loads(j.read_text(encoding="utf-8"))), encoding="utf-8")
    return h, j
