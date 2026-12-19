"""Post finAgent summaries to a Google Chat space through an incoming webhook.

Setup (once): in Google Chat open the space → Apps & integrations → Webhooks → Add webhook,
copy the URL and store it as the env var named in notify.google_chat.webhook_url_env
(default FINAGENT_GCHAT_WEBHOOK). Never put the URL in config.yaml or git: anyone with it can post.

Webhooks can't attach files, so each message is a card with the key numbers and the
"what needs attention" list, plus buttons that open the HTML reports when a link is
available (notify.publish: link_base_url or an S3 upload).
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from html import escape
from typing import Any, Optional

log = logging.getLogger(__name__)

ICON = {"critical": "🔴", "warning": "🟠", "good": "🟢"}


def _m(v) -> str:
    if v is None:
        return "–"
    v = float(v)
    return f"{'-' if v < 0 else ''}${abs(v):,.0f}"


def _chg(p) -> str:
    if p is None:
        return ""
    arrow = "▲" if p > 0 else "▼"
    color = "#b42318" if p > 0 else "#006c10"
    return f' <font color="{color}">{arrow} {abs(p):.1f}%</font>'


class GoogleChat:
    def __init__(self, cfg: dict, dry_run: bool = False):
        gc = (cfg.get("notify") or {}).get("google_chat") or {}
        self.enabled = bool(gc.get("enabled"))
        self.url = os.environ.get(gc.get("webhook_url_env", "FINAGENT_GCHAT_WEBHOOK"), "") or ""
        self.thread_per_report = bool(gc.get("thread_per_report", True))
        self.dry_run = dry_run
        self.out_dir = cfg.get("output_dir", "./out")
        self.cfg = gc

    def ready(self) -> bool:
        return self.enabled and bool(self.url)

    def post(self, payload: dict, thread_key: Optional[str] = None, slug: str = "chat") -> bool:
        if self.dry_run or not self.ready():
            os.makedirs(self.out_dir, exist_ok=True)
            p = os.path.join(self.out_dir, f"{slug}_googlechat.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            reason = "dry-run" if self.dry_run else ("notify.google_chat.enabled is false" if not self.enabled else "webhook env var not set")
            log.info("google chat: not posted (%s); card written to %s", reason, p)
            return False
        url = self.url
        if thread_key and self.thread_per_report:
            sep = "&" if "?" in url else "?"
            url += f"{sep}threadKey={urllib.parse.quote(thread_key)}&messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
        data = json.dumps(payload).encode("utf-8")
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json; charset=UTF-8"}, method="POST")
                with urllib.request.urlopen(req, timeout=30) as r:
                    if 200 <= r.status < 300:
                        log.info("google chat: posted %s", slug)
                        return True
            except Exception as e:  # noqa: BLE001
                log.warning("google chat post failed (attempt %d): %s", attempt + 1, str(e)[:200])
                time.sleep(2 ** attempt)
        log.error("google chat: giving up on %s", slug)
        return False

    def text(self, message: str) -> bool:
        return self.post({"text": message}, slug="message")


def _attention_widgets(att: list[dict], limit: int = 6) -> list[dict]:
    if not att:
        return [{"textParagraph": {"text": "Nothing needs attention this time."}}]
    lines = [f"{ICON.get(a['severity'], '•')} {escape(a['text'])}" for a in att[:limit]]
    if len(att) > limit:
        lines.append(f"… and {len(att) - limit} more in the report")
    return [{"textParagraph": {"text": "<br>".join(lines)}}]


def _resource_widget(snap: dict) -> list[dict]:
    from finagent.analysis.resource_changes import headline
    rc = snap.get("resource_changes") or {}
    if not rc or rc.get("error"):
        return []
    t = rc["totals"]
    return [{"decoratedText": {"topLabel": f"Resource changes ({rc['period']['label']} vs {rc['period']['prev_label']})",
                               "text": escape(headline(rc)),
                               "bottomLabel": f"new ≈ {_m(t['new_monthly_run_rate'])}/mo · removed ≈ {_m(t['removed_monthly_cost'])}/mo"}}]


def _buttons(links: dict[str, str]) -> list[dict]:
    btns = [{"text": name, "onClick": {"openLink": {"url": url}}} for name, url in links.items() if url]
    return [{"buttonList": {"buttons": btns}}] if btns else []


def weekly_card(snap: dict[str, Any], links: dict[str, str]) -> dict:
    m, k = snap["meta"], snap["kpis"]
    org = (m.get("organization") + " · ") if m.get("organization") else ""
    mtd = k["month_to_date"]
    kpis = [
        {"decoratedText": {"topLabel": "Spend this week", "text": f"<b>{_m(k['week_total'])}</b>{_chg(k['change_pct'])}",
                           "bottomLabel": f"vs {_m(k['prev_week_total'])} the week before"}},
        {"decoratedText": {"topLabel": f"Month to date · {mtd['label']}", "text": f"<b>{_m(mtd['mtd'])}</b>",
                           "bottomLabel": f"forecast {_m(mtd['forecast'])}" + (f" · budget {_m(mtd['budget'])}" if mtd.get("budget") else "")}},
        {"decoratedText": {"topLabel": "Commitments (SP + RI)", "text": f"<b>{k['utilization_weighted_pct'] or 0:.1f}%</b> utilized · {_m(k['commitment_savings_week'])} saved this week",
                           "bottomLabel": f"{k['commitments_active']} active · {k['expiring_90d']} expire within 90 days"}},
        {"decoratedText": {"topLabel": "Savings opportunity", "text": f"<b>{_m(k['opportunity_month'])}/month</b>", "bottomLabel": "new plans + cleanup + optimizations"}},
    ]
    kpis += _resource_widget(snap)
    movers = snap.get("movers_up") or []
    sections = [{"header": "Key numbers", "widgets": kpis},
                {"header": "What needs attention", "widgets": _attention_widgets(snap.get("attention") or [])}]
    if movers:
        sections.append({"header": "Biggest increases", "collapsible": True, "uncollapsibleWidgetsCount": 0,
                         "widgets": [{"textParagraph": {"text": "<br>".join(f"{escape(r['account_name'])} · {escape(r['service'])}: +{_m(r['change'])}" for r in movers[:5])}}]})
    b = _buttons(links)
    if b:
        sections.append({"widgets": b})
    title = f"{org}Weekly cloud cost report"
    sub = f"{m['week_start']} – {m['week_end']} · {m['accounts']} AWS accounts"
    return {"text": f"{title}: {sub}. Spend {_m(k['week_total'])}.",
            "cardsV2": [{"cardId": f"finagent-weekly-{m['week_start']}", "card": {"header": {"title": title, "subtitle": sub}, "sections": sections}}]}


def monthly_card(snap: dict[str, Any], links: dict[str, str]) -> dict:
    m, k = snap["meta"], snap["kpis"]
    org = (m.get("organization") + " · ") if m.get("organization") else ""
    lm = k["last_month"]
    kpis = [
        {"decoratedText": {"topLabel": f"Spend · {lm['label']}", "text": f"<b>{_m(lm['total'])}</b>{_chg(lm['change_pct'])}", "bottomLabel": f"vs {_m(lm['previous'])} the month before"}},
        {"decoratedText": {"topLabel": "Commitment savings", "text": f"<b>{_m(k['savings_last_month'])}</b>",
                           "bottomLabel": f"{(k['savings_rate_pct'] or 0):.1f}% off on-demand for covered usage"}},
        {"decoratedText": {"topLabel": "Commitment utilization", "text": f"<b>{(k['utilization_weighted_pct'] or 0):.1f}%</b>",
                           "bottomLabel": f"{k['commitments_active']} active · {k['expiring_90d']} expire within 90 days"}},
        {"decoratedText": {"topLabel": "Savings opportunity", "text": f"<b>{_m(k['opportunity_month'])}/month</b>", "bottomLabel": "new plans + cleanup + optimizations"}},
    ]
    kpis += _resource_widget(snap)
    sections = [{"header": "Key numbers", "widgets": kpis},
                {"header": "What needs attention", "widgets": _attention_widgets(snap.get("attention") or [])}]
    b = _buttons(links)
    if b:
        sections.append({"widgets": b})
    title = f"{org}Monthly cloud cost & commitments"
    sub = f"{lm['label']} · data through {m['data_through']}"
    return {"text": f"{title}: {sub}. Spend {_m(lm['total'])}.",
            "cardsV2": [{"cardId": f"finagent-monthly-{m['data_through'][:7]}", "card": {"header": {"title": title, "subtitle": sub}, "sections": sections}}]}
