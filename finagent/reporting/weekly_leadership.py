"""Weekly leadership report: one self-contained HTML page for the previous Mon-Sun week.

Same look as the monthly dashboard (shared page shell), focused on "what changed this
week and what needs a decision": week vs prior week, daily trend (4 weeks), accounts and
movers, cost spikes, commitment health and expiries, top recommendations, attention list.
The JSON snapshot (finops_weekly_YYYYMMDD.json) also feeds the Google Chat card.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

import pandas as pd

from finagent.reporting import svg
from finagent.reporting.dashboard import (SERVICE_NAMES, _delta, _m, _p, _status, build_snapshot, page_shell,
                                         render_resource_changes, resource_change_attention)
from finagent.reporting.excel import friendly_service


def build_weekly_snapshot(agent) -> dict[str, Any]:
    from finagent.analysis.anomalies import detect_spikes
    from finagent.analysis.summary import summarize, week_bounds

    cfg = agent.cfg
    start, end, ps, pe = week_bounds(agent.today)
    end = min(end, agent.asof)
    pe = ps + (end - start)
    s = summarize(agent.df, start, end, ps, pe, cfg["aws"].get("tag_keys", []))
    base = build_snapshot(agent)      # commitments, attention, recommendations, unused, current month

    trend_start = end - timedelta(days=27)
    d = agent.df[(agent.df["date"] >= trend_start) & (agent.df["date"] <= end)] if not agent.df.empty else agent.df
    daily = d.groupby("date")["cost"].sum().reindex(pd.date_range(trend_start, end).date, fill_value=0.0) if not d.empty else pd.Series(dtype=float)
    a = cfg["anomalies"]
    spikes = detect_spikes(agent.df, end, a["daily_spike_pct"], a["min_abs_increase"], a["baseline_days"], lookback_days=(end - start).days + 1)

    rc = agent.resource_changes("weekly")
    attention = [a for a in base["attention"]] + [a for a in resource_change_attention(rc) if a not in base["attention"]]
    return {
        "resource_changes": rc,
        "meta": {**base["meta"], "kind": "weekly", "week_start": start.isoformat(), "week_end": end.isoformat(),
                 "prev_start": ps.isoformat(), "prev_end": pe.isoformat()},
        "kpis": {
            "week_total": round(s.total, 2), "prev_week_total": round(s.prev_total, 2), "change_pct": s.change_pct,
            "commitment_savings_week": round(s.commitment_savings, 2),
            "utilization_weighted_pct": base["kpis"]["utilization_weighted_pct"],
            "expiring_90d": base["kpis"]["expiring_90d"], "commitments_active": base["kpis"]["commitments_active"],
            "month_to_date": base["kpis"]["month_to_date"], "opportunity_month": base["kpis"]["opportunity_month"],
        },
        "daily": [{"date": str(k), "cost": round(float(v), 2)} for k, v in daily.items()],
        "accounts": [{"account_name": r["account_name"], "account_id": r["account_id"], "cost": round(r["cost"], 2), "previous": round(r["prev_cost"], 2),
                      "change": round(r["change"], 2), "change_pct": r["change_pct"]} for r in s.by_account],
        "movers_up": [{"account_name": r["account_name"], "service": SERVICE_NAMES.get(r["service"], friendly_service(r["service"])),
                       "change": round(r["change"], 2), "change_pct": r["change_pct"], "cost": round(r["cost"], 2)} for r in s.movers_up[:6]],
        "movers_down": [{"account_name": r["account_name"], "service": SERVICE_NAMES.get(r["service"], friendly_service(r["service"])),
                         "change": round(r["change"], 2), "change_pct": r["change_pct"], "cost": round(r["cost"], 2)} for r in s.movers_down[:4]],
        "spikes": [{"date": str(x["date"]), "account_name": x["account_name"], "service": SERVICE_NAMES.get(x["service"], friendly_service(x["service"])),
                    "cost": round(x["cost"], 2), "baseline": round(x["baseline"], 2), "increase": round(x["increase"], 2)} for x in spikes[:8]],
        "attention": attention,
        "commitments": base["commitments"],
        "recommendations": base["recommendations"],
        "unused": {"total_month": base["unused"]["total_month"], "count": base["unused"]["count"]},
        "current_month": {k: base.get("current_month", {}).get(k) for k in ("mtd", "prev_same_period", "pace_pct", "forecast", "decisions")} if base.get("current_month") else {},
    }


def render_weekly_html(snap: dict[str, Any]) -> str:
    meta, k = snap["meta"], snap["kpis"]
    th = meta["thresholds"]
    warn, crit = th["warning_pct"], th["critical_pct"]
    ws, we = date.fromisoformat(meta["week_start"]), date.fromisoformat(meta["week_end"])
    label = f"{ws:%d %b} – {we:%d %b %Y}"
    title = escape(((meta.get("organization") + " · ") if meta.get("organization") else "") + "Weekly Cloud Cost Report")
    mtd = k["month_to_date"]
    u = k["utilization_weighted_pct"]
    tiles = [
        ("Spend this week", _m(k["week_total"]), _delta(k["change_pct"]) + f' <span class="sub">vs {_m(k["prev_week_total"])} the week before</span>'),
        ("Month to date · " + mtd["label"], _m(mtd["mtd"]), f'<span class="sub">forecast {_m(mtd["forecast"])}' + (f' · budget {_m(mtd["budget"])}' if mtd.get("budget") else "") + "</span>"),
        ("Commitment savings this week", _m(k["commitment_savings_week"]), '<span class="sub">Savings Plans + RIs vs on-demand</span>'),
        ("Commitment utilization", _p(u), _status("critical" if (u or 100) < crit else ("warning" if (u or 100) < warn else "good"),
                                                 f'{k["commitments_active"]} active · {k["expiring_90d"]} expire ≤ 90 days')),
        ("Savings opportunity", _m(k["opportunity_month"]) + "<small>/mo</small>", '<span class="sub">new plans + cleanup + optimizations</span>'),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="tl">{escape(a)}</div><div class="tv">{b}</div><div class="ts">{c}</div></div>' for a, b, c in tiles)
    att = snap.get("attention") or []
    att_html = ('<div class="card attention"><h2>What needs attention</h2><ul>'
                + "".join(f'<li>{_status(x["severity"], "")}<span>{escape(x["text"])}</span></li>' for x in att) + "</ul></div>") if att else ""

    daily = snap["daily"]
    labels = [date.fromisoformat(x["date"]).strftime("%d %b") if i % 7 == 0 or i == len(daily) - 1 else "" for i, x in enumerate(daily)]
    trend = svg.column_chart(labels, [x["cost"] for x in daily], tip_prefix="Daily spend, last 4 weeks", highlight_last=False, width=1080, height=220)

    acc_rows = "".join(f'<tr><td><b>{escape(a["account_name"])}</b><div class="sub">{escape(a["account_id"])}</div></td><td class="n">{_m(a["cost"])}</td>'
                       f'<td class="n sub">{_m(a["previous"])}</td><td class="n">{_delta(a["change_pct"])}</td></tr>' for a in snap["accounts"][:12])
    mov = "".join(f'<tr><td>{escape(r["account_name"])} · {escape(r["service"])}</td><td class="n">{_m(r["cost"])}</td>'
                  f'<td class="n"><span class="delta {"bad" if r["change"] > 0 else "ok"}">{"+" if r["change"] > 0 else ""}{_m(r["change"])}</span></td></tr>'
                  for r in snap["movers_up"] + snap["movers_down"])
    spikes = "".join(f'<tr><td>{escape(date.fromisoformat(x["date"]).strftime("%a %d %b"))}</td><td>{escape(x["account_name"])} · {escape(x["service"])}</td>'
                     f'<td class="n">{_m(x["cost"])}</td><td class="n sub">{_m(x["baseline"])}/day usual</td></tr>' for x in snap["spikes"])

    com_rows = []
    for c in sorted(snap["commitments"], key=lambda c: (c.get("days_left") if c.get("days_left") is not None else 9999)):
        dl = c.get("days_left")
        st = "critical" if (dl is not None and dl <= 30) else ("warning" if (dl is not None and dl <= 90) else "good")
        com_rows.append(f'<tr><td><b>{escape(c["type"])}</b><div class="sub">{escape(c.get("description") or "")}</div></td><td>{escape(c.get("account_name") or "")}</td>'
                        f'<td>{svg.meter(c.get("utilization_pct"), warn=warn, crit=crit)}</td>'
                        f'<td class="n">{escape(c.get("end_date") or "–")}<div>{_status(st, f"{dl} days") if dl is not None else ""}</div></td></tr>')
    R = snap["recommendations"]
    top = (R.get("purchase") or []) + (R.get("do_not_renew") or []) + (R.get("other") or [])
    top = sorted(top, key=lambda r: -(r.get("estimated_monthly_savings") or 0))[:6]
    rec_rows = "".join(f'<tr><td><b>{escape(r["title"])}</b><div class="sub">{escape(r["description"])}</div></td>'
                       f'<td class="n">{(_m(r["estimated_monthly_savings"]) + "<small>/mo</small>") if r.get("estimated_monthly_savings") is not None else "<span class=muted>review</span>"}</td></tr>' for r in top)
    warn_html = "".join(f'<div class="banner">{escape(w)}</div>' for w in meta.get("warnings") or [])

    body = f"""
<header><div><h1>{title}</h1><div class="lead" style="margin:4px 0 0">Week of {escape(label)} · {meta["accounts"]} AWS accounts</div></div>
<div class="meta">Data through {escape(meta["data_through"])} · generated {escape(meta["generated_at"].replace("T", " "))}<br>amortized cost, {escape(meta["currency"])}</div></header>
{warn_html}
<div class="tiles">{tiles_html}</div>
{att_html}
<div class="card"><h2>Daily spend, last 4 weeks</h2><p class="lead">Hover a bar for the exact amount. This week = the last 7 bars.</p>{trend}</div>
<div class="grid2">
<div class="card"><h2>Spend by account</h2><p class="lead">This week vs the week before.</p><table><thead><tr><th>Account</th><th class=n>This week</th><th class=n>Before</th><th class=n>Change</th></tr></thead><tbody>{acc_rows}</tbody></table></div>
<div class="card"><h2>Biggest changes</h2><p class="lead">Account · service, change vs the week before.</p>{('<table><tbody>' + mov + '</tbody></table>') if mov else '<p class="muted">No notable changes.</p>'}
{('<h3>Cost spikes</h3><table><tbody>' + spikes + '</tbody></table>') if spikes else ''}</div>
</div>
{render_resource_changes(snap.get("resource_changes") or {}, number="↻")}
<div class="card"><h2>Savings Plans &amp; Reserved Instances</h2><p class="lead">7-day utilization (warning below {warn:.0f}%, critical below {crit:.0f}%), soonest expiry first.</p>
<table><thead><tr><th>Commitment</th><th>Account</th><th>Utilization</th><th class=n>Expires</th></tr></thead><tbody>{"".join(com_rows)}</tbody></table></div>
<div class="card"><h2>Top recommendations</h2>{('<table><tbody>' + rec_rows + '</tbody></table>') if rec_rows else '<p class="muted">No recommendations this week.</p>'}
<p class="sub" style="margin-top:8px">Unused resources: {snap["unused"]["count"]} found, about {_m(snap["unused"]["total_month"])}/month. Full detail in the monthly dashboard.</p></div>
<footer>Generated by finAgent from the AWS Cost and Usage Report and Cost Explorer. Amortized cost (Cost Explorer "Amortized costs" view).</footer>
"""
    return page_shell(title, body)


def write_weekly(snap: dict, out_dir: str, stamp: str) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    j = out / f"finops_weekly_data_{stamp}.json"
    h = out / f"finops_weekly_{stamp}.html"
    j.write_text(json.dumps(snap, indent=2, default=str), encoding="utf-8")
    h.write_text(render_weekly_html(json.loads(j.read_text(encoding="utf-8"))), encoding="utf-8")
    return h, j
