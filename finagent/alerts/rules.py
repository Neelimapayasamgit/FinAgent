"""Turn analysis results into alerts."""
from __future__ import annotations

from datetime import date

from finagent.models import Alert, Commitment


def _money(x: float) -> str:
    return f"${x:,.2f}"


def commitment_alerts(items: list[Commitment], cfg: dict, asof: date) -> list[Alert]:
    c_cfg = cfg["commitments"]
    warn, crit = float(c_cfg["utilization"]["warning_pct"]), float(c_cfg["utilization"]["critical_pct"])
    win = int(c_cfg["utilization"]["evaluation_window_days"])
    reminder_days = sorted(int(d) for d in c_cfg["expiry_reminder_days"])
    out: list[Alert] = []
    for c in items:
        label = f"{c.kind} · {c.service} · {c.description} · {c.account_name or c.account_id}"
        dl = c.days_left
        # ---- utilization (skip commitments that are expired or started inside the window)
        started_recently = c.start_date and (asof - c.start_date).days < win
        if c.utilization_pct is not None and (dl is None or dl > 0) and not started_recently:
            sev = "CRITICAL" if c.utilization_pct < crit else ("WARNING" if c.utilization_pct < warn else None)
            if sev:
                monthly_waste = c.unused_cost / win * 30
                out.append(Alert(
                    key=f"util:{sev}:{c.id}", kind="utilization", severity=sev, cooldown_days=7,
                    title=f"{c.kind} utilization {c.utilization_pct:.1f}%: {c.service} {c.description} ({c.account_name or c.account_id})",
                    body=(f"Utilization over the last {win} days is {c.utilization_pct:.1f}% (threshold {warn:.0f}% warning / {crit:.0f}% critical). "
                          f"Unused commitment in the window: {_money(c.unused_cost)} (~{_money(monthly_waste)}/month)."),
                    details={"commitment": c.to_dict(), "label": label, "monthly_waste": monthly_waste}))
        # ---- expiry reminders: fire on the largest threshold already crossed, once per threshold
        if dl is not None and dl > 0:
            crossed = [d for d in reminder_days if dl <= d]
            if crossed:
                th = min(crossed)
                monthly_loss = max(0.0, c.monthly_savings_est)
                out.append(Alert(
                    key=f"expiry:{th}:{c.id}:{c.end_date}", kind="expiry", severity="REMINDER", cooldown_days=3650,
                    title=f"{c.kind} expires in {dl} days ({c.end_date:%d %b %Y}): {c.service} {c.description} ({c.account_name or c.account_id})",
                    body=(f"If not renewed, about {_money(monthly_loss)}/month of savings is lost and the usage moves to on-demand rates. "
                          + renewal_advice(c, warn)),
                    details={"commitment": c.to_dict(), "label": label, "threshold": th, "monthly_savings": monthly_loss}))
        elif dl is not None and -3 <= dl <= 0:
            out.append(Alert(
                key=f"expired:{c.id}:{c.end_date}", kind="expired", severity="WARNING", cooldown_days=3650,
                title=f"{c.kind} EXPIRED on {c.end_date:%d %b %Y}: {c.service} {c.description} ({c.account_name or c.account_id})",
                body=f"Covered usage is now billed on-demand (≈{_money(max(0, c.monthly_savings_est))}/month more) unless a replacement was bought.",
                details={"commitment": c.to_dict(), "label": label}))
    return out


def renewal_advice(c: Commitment, warn: float) -> str:
    u = c.utilization_pct
    ec2_ri = c.kind == "ReservedInstance" and c.service in ("EC2", "AmazonEC2")
    if u is None:
        return "Check recent utilization before renewing."
    if u >= 98:
        if ec2_ri:
            return "Fully used: renew. Consider a Compute Savings Plan instead of a like-for-like EC2 RI for flexibility, and check whether usage has grown."
        if c.kind == "SavingsPlan":
            return ("Fully used: renew. Consider renewing as a Compute Savings Plan (works across instance families and regions) "
                    "and size it together with the Cost Explorer purchase recommendation.")
        return "Fully used: renew the same node type and count. Check whether usage has grown (Cost Explorer RI recommendations)."
    if u >= warn:
        return "Healthy utilization: renew at the same size."
    return f"Only {u:.0f}% used: renew at a smaller size (about {u:.0f}% of today's) or let it lapse and buy from the Cost Explorer recommendation."


def coverage_alerts(coverage: dict[str, float | None], cfg: dict, asof: date) -> list[Alert]:
    target = float(cfg["commitments"]["coverage"]["target_pct"])
    out = []
    for k, v in coverage.items():
        if v is not None and v < target:
            out.append(Alert(key=f"coverage:{k}:{asof:%Y-%m}", kind="coverage", severity="INFO", cooldown_days=30,
                             title=f"{k} commitment coverage {v:.0f}% (target {target:.0f}%)",
                             body="On-demand spend that could be covered by Savings Plans / RIs. See purchase recommendations in the weekly report.",
                             details={"bucket": k, "coverage": v}))
    return out


def budget_alerts(forecasts: list[dict], cfg: dict, asof: date) -> list[Alert]:
    """forecasts: [{scope, label, budget, mtd, forecast}]"""
    ths = sorted(float(x) for x in cfg["budgets"]["alert_thresholds_pct"])
    out = []
    for f in forecasts:
        b = f["budget"]
        if not b:
            continue
        for kind, val in (("actual", f["mtd"]), ("forecast", f["forecast"])):
            pct = val / b * 100
            hit = [t for t in ths if pct >= t]
            if hit:
                t = max(hit)
                sev = "CRITICAL" if t >= 100 else "WARNING"
                out.append(Alert(key=f"budget:{kind}:{t:.0f}:{f['scope']}:{asof:%Y-%m}", kind="budget", severity=sev, cooldown_days=40,
                                 title=f"Budget {f['label']}: {kind} {pct:.0f}% of ${b:,.0f}",
                                 body=f"Month-to-date {_money(f['mtd'])}, forecast {_money(f['forecast'])} vs budget {_money(b)}.",
                                 details=f))
    return out


def anomaly_alerts(spikes: list[dict]) -> list[Alert]:
    out = []
    for s in spikes:
        pct = f"+{s['increase_pct']:.0f}%" if s["increase_pct"] is not None else "new"
        kind = "new_service" if s["new_service"] else "anomaly"
        out.append(Alert(key=f"{kind}:{s['cloud']}:{s['account_id']}:{s['service']}:{s['date']}", kind=kind, severity="WARNING", cooldown_days=2,
                         title=f"Cost spike {pct}: {s['service']} in {s['account_name']} on {s['date']:%d %b}",
                         body=f"{_money(s['cost'])} vs {_money(s['baseline'])}/day baseline (+{_money(s['increase'])}).",
                         details=s))
    return out
