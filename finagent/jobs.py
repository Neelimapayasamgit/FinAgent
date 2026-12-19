"""Job orchestration: daily (alerts), weekly report, monthly report."""
from __future__ import annotations

import io
import json
from pathlib import Path
import logging
from datetime import date, datetime, timedelta
from typing import Optional

import pandas as pd

from finagent.alerts import rules
from finagent.alerts.state import make_state
from finagent.analysis.anomalies import detect_spikes
from finagent.analysis.summary import forecast_month, month_bounds, summarize, week_bounds
from finagent.aws.commitments import CommitmentMonitor
from finagent.aws.cost_explorer import CostExplorer
from finagent.aws.cur import CurDataset, months_between
from finagent.aws.recommendations import AwsRecommender
from finagent.models import Alert, Commitment, Recommendation
from finagent.notify.email import Mailer
from finagent.reporting import charts
from finagent.reporting.render import money, pct, render

log = logging.getLogger(__name__)


class Agent:
    def __init__(self, cfg: dict, asof: Optional[date] = None, dry_run: bool = False, lookback_months: int = 1):
        self.cfg = cfg
        self.today = asof or date.today()
        self.dry_run = dry_run
        self.warnings: list[str] = []
        self.fatal: Optional[str] = None
        self.mailer = Mailer(cfg, dry_run=dry_run)
        self.ce = CostExplorer(cfg) if cfg["aws"].get("enabled") else None
        self.cur: Optional[CurDataset] = None
        frames = []
        y, m = self.today.year, self.today.month - lookback_months
        while m <= 0:
            y, m = y - 1, m + 12
        start_month = date(y, m, 1)   # lookback 1 = previous + current month; 6 = six full months + current
        periods = months_between(start_month, self.today)

        if cfg["aws"].get("enabled"):
            try:
                frames.extend(self._load_aws(periods))
                if not frames:
                    self.warnings.append("AWS CUR returned no rows for the requested period.")
            except PermissionError as e:
                self.fatal = str(e)
                log.error("AWS CUR not readable: %s", e)
            except Exception as e:  # noqa: BLE001
                log.exception("AWS CUR load failed")
                self.fatal = f"AWS CUR could not be loaded: {type(e).__name__}: {str(e)[:300]}"
        if cfg["gcp"].get("enabled"):
            try:
                from finagent.gcp.billing import GcpBilling
                self.gcp = GcpBilling(cfg, start_month, self.today)
                g = self.gcp.daily()
                if not g.empty:
                    frames.append(g)
            except Exception as e:  # noqa: BLE001
                log.exception("GCP load failed")
                self.warnings.append(f"GCP data unavailable: {type(e).__name__}: {str(e)[:160]}")
        else:
            self.gcp = None

        self.df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(
            columns=["date", "cloud", "account_id", "account_name", "service", "region", "usage_type", "line_item_type", "cost", "unblended_cost", "on_demand_cost"])
        if not self.df.empty:
            self.df["date"] = pd.to_datetime(self.df["date"]).dt.date
            self._fill_account_names()
        # Analyse up to yesterday, or the newest day present in the CUR if it lags further
        latest = self.df["date"].max() if not self.df.empty else None
        self.asof = min(self.today - timedelta(days=1), latest) if latest else self.today - timedelta(days=1)
        self.currency = self.cur.currency() if self.cur and self.cur.loaded else cfg.get("reporting_currency", "USD")
        self.tag_keys = cfg["aws"].get("tag_keys", [])
        self._commitments: Optional[list[Commitment]] = None
        self._unused = None
        self.account_names: dict[str, str] = {}
        self._coverage: dict = {}

    def _fill_account_names(self) -> None:
        """Legacy CUR has no account names: use config names, else AWS Organizations names."""
        aws = self.df["cloud"] == "aws"
        missing = aws & (self.df["account_name"].astype(str) == self.df["account_id"].astype(str))
        if not missing.any():
            return
        names = {str(k): v for k, v in (self.cfg["aws"].get("account_names") or {}).items()}
        try:
            import boto3
            org = boto3.client("organizations", region_name="us-east-1")
            for page in org.get_paginator("list_accounts").paginate():
                for a in page.get("Accounts", []):
                    names.setdefault(a["Id"], a.get("Name", a["Id"]))
        except Exception as e:  # noqa: BLE001
            log.info("account names from Organizations unavailable (%s); set aws.account_names in config", type(e).__name__)
        if names:
            self.df.loc[missing, "account_name"] = self.df.loc[missing, "account_id"].astype(str).map(names).fillna(self.df.loc[missing, "account_id"])
            self.account_names = names
            if self.cur and self.cur.loaded:
                try:   # so CUR-based recommendations show names, not IDs
                    m = pd.DataFrame({"aid": list(names.keys()), "aname": list(names.values())})
                    self.cur.con.register("acct_names", m)
                    self.cur.con.execute("UPDATE cur SET account_name = acct_names.aname FROM acct_names "
                                         "WHERE cur.line_item_usage_account_id = acct_names.aid AND cur.account_name = cur.line_item_usage_account_id")
                except Exception as e:  # noqa: BLE001
                    log.debug("could not apply account names to CUR table: %s", e)

    def _load_aws(self, periods: list[str]) -> list[pd.DataFrame]:
        """Raw CUR for the previous + current month (needed for commitments, recommendations
        and resource pricing); older months come from the incremental aggregate store and are
        only rebuilt when AWS changed their files."""
        from finagent.aws.aggregates import MonthlyStore, signature
        from finagent.aws.cur import CurSource
        source = CurSource(self.cfg)
        store = MonthlyStore(self.cfg)
        self._cur_source, self._store = source, store
        raw_periods = periods[-2:]
        older = periods[:-2]
        frames: list[pd.DataFrame] = []
        reused, rebuilt = [], []
        for p in older:
            files = source.files_for_periods([p]).get(p, [])
            if not files:
                continue
            sig = signature(files, self.cfg)
            d = store.get(p, sig)
            if d is None:
                ds = CurDataset(self.cfg, [p], source=source)
                d = ds.daily()
                store.put(p, sig, d, len(files))
                self._save_inventory(store, ds, p, sig)
                ds.con.close()
                rebuilt.append(p)
            else:
                reused.append(p)
            self._prune_raw(source, p)
            if not d.empty:
                frames.append(d)
        self.cur = CurDataset(self.cfg, raw_periods, source=source)
        d = self.cur.daily()
        if not d.empty:
            frames.append(d)
            # keep the previous (closed) month in the store too, so next month's history reuses it
            for p in raw_periods[:-1]:
                files = source.files_for_periods([p]).get(p, [])
                if files:
                    sig = signature(files, self.cfg)
                    if not (store.meta(p) or {}).get("signature") == sig:
                        part = d[pd.to_datetime(d["date"]).dt.strftime("%Y-%m") == p]
                        store.put(p, sig, part, len(files))
                    if store.get_inventory(p, sig) is None:
                        self._save_inventory(store, self.cur, p, sig)
        if older:
            log.info("history: %d month(s) reused from saved aggregates %s, %d rebuilt %s, %d loaded raw %s",
                     len(reused), reused, len(rebuilt), rebuilt, len(raw_periods), raw_periods)
        return frames

    @staticmethod
    def _save_inventory(store, ds, period: str, sig: str) -> None:
        from finagent.analysis.resource_changes import inventory
        y, m = int(period[:4]), int(period[5:7])
        import calendar as _cal
        try:
            store.put_inventory(period, sig, inventory(ds, date(y, m, 1), date(y, m, _cal.monthrange(y, m)[1])))
        except Exception as e:  # noqa: BLE001
            log.warning("could not save resource inventory for %s: %s", period, e)

    def month_inventory(self, period: str) -> pd.DataFrame:
        """Resource inventory of a calendar month: from the raw CUR if loaded, else the history store,
        else built once from the CUR (downloads that month) and saved."""
        import calendar as _cal
        from finagent.analysis.resource_changes import inventory
        from finagent.aws.aggregates import signature
        y, m = int(period[:4]), int(period[5:7])
        start, end = date(y, m, 1), date(y, m, _cal.monthrange(y, m)[1])
        if self.cur and self.cur.loaded and period in self.cur.periods:
            return inventory(self.cur, start, min(end, self.asof))
        source, store = getattr(self, "_cur_source", None), getattr(self, "_store", None)
        if source is None or store is None:
            return pd.DataFrame()
        files = source.files_for_periods([period]).get(period, [])
        if not files:
            return pd.DataFrame()
        sig = signature(files, self.cfg)
        inv = store.get_inventory(period, sig)
        if inv is None:
            log.info("resource changes: building the %s resource inventory once (downloads that month's CUR)", period)
            ds = CurDataset(self.cfg, [period], source=source)
            inv = inventory(ds, start, end)
            store.put_inventory(period, sig, inv)
            ds.con.close()
            self._prune_raw(source, period)
        return inv

    def resource_changes(self, kind: str) -> dict:
        """'weekly': last Mon-Sun vs the week before; 'monthly': last month vs the month before."""
        if not hasattr(self, "_rc_cache"):
            self._rc_cache = {}
        if kind in self._rc_cache:
            return self._rc_cache[kind]
        from finagent.analysis.resource_changes import compare, inventory
        try:
            if kind == "weekly":
                start, end, ps, pe = week_bounds(self.today)
                end = min(end, self.asof)
                pe = ps + (end - start)
                now, prev = inventory(self.cur, start, end), inventory(self.cur, ps, pe)
                label, plabel = f"week of {start:%d %b}", f"week of {ps:%d %b}"
            else:
                start, end, ps, pe = month_bounds(self.today)
                now, prev = self.month_inventory(start.strftime("%Y-%m")), self.month_inventory(ps.strftime("%Y-%m"))
                label, plabel = start.strftime("%B %Y"), ps.strftime("%B %Y")
            if now.empty and prev.empty:
                rc = {}
            else:
                rc = compare(now, prev, start, end, ps, pe, label=label, prev_label=plabel)
        except Exception as e:  # noqa: BLE001
            log.exception("resource change tracking failed")
            rc = {"error": f"{type(e).__name__}: {e}"}
        self._rc_cache[kind] = rc
        return rc

    @staticmethod
    def _prune_raw(source, period: str) -> None:
        """Delete cached raw CUR files of a month whose aggregate is saved (keeps disk small)."""
        if getattr(source, "source", "s3") != "s3":
            return
        for f in source.cache.glob(f"{period}_*"):
            try:
                f.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------ shared pieces
    def commitments(self) -> list[Commitment]:
        if self._commitments is None:
            items: list[Commitment] = []
            if self.cur and self.cur.loaded:
                mon = CommitmentMonitor(self.cfg, self.cur, self.ce, self.asof)
                items = mon.inventory()
                self._coverage = mon.coverage
            if self.gcp is not None:
                w = int(self.cfg["commitments"]["utilization"]["evaluation_window_days"])
                items += self.gcp.cud_commitments(self.asof - timedelta(days=w - 1), self.asof)
            # one naming source (Organizations / config) instead of Cost Explorer's AccountName spelling
            names = dict(self.df[["account_id", "account_name"]].drop_duplicates().values) if not self.df.empty else {}
            names.update(self.account_names)
            for c in items:
                if c.account_id in names:
                    c.account_name = names[c.account_id]
            self._commitments = items
        return self._commitments

    def unused_resources(self) -> list:
        """Idle/unused resources across all org accounts (live AWS API scan). Cached per run."""
        if self._unused is None:
            self._unused = []
            if self.cfg["aws"].get("enabled") and self.cfg.get("resource_scan", {}).get("enabled", True):
                from finagent.aws.resources import ResourceScanner, cur_account_regions, cur_resource_costs
                names = dict(self.df[self.df["cloud"] == "aws"][["account_id", "account_name"]].drop_duplicates().values) if not self.df.empty else {}
                sc = ResourceScanner(self.cfg, cur_resource_costs(self.cur, self.asof), cur_account_regions(self.cur, self.asof), names)
                self._unused = sc.scan()
                for e in sc.errors[:6]:
                    self.warnings.append("Unused-resource scan: " + e)
                    log.warning("resource scan: %s", e)
                if len(sc.errors) > 6:
                    log.warning("resource scan: %d more notes (run with FINAGENT_LOG_LEVEL=DEBUG for every API error)", len(sc.errors) - 6)
        return self._unused

    def recommendations(self) -> list[Recommendation]:
        if not (self.cur and self.cur.loaded):
            return []
        recs = AwsRecommender(self.cfg, self.cur, self.ce, self.asof).all(self.commitments())
        unused = self.unused_resources()
        if unused:
            # the live scan replaces the CUR-only idle-EIP heuristic for accounts it covered
            scanned = {u.account_id for u in unused}
            recs = [r for r in recs if not (r.category == "idle" and "Elastic IP" in r.title and r.account_id in scanned)]
            min_s = float(self.cfg["recommendations"]["min_monthly_savings"])
            for u in unused:
                if u.monthly_cost is not None and u.monthly_cost < min_s:
                    continue
                verb = {"delete": "Delete", "stop": "Stop", "review": "Review"}.get(u.action, "Review")
                recs.append(Recommendation(
                    cloud="aws", category="unused", title=f"{verb} unused {u.service} {u.resource_type} {u.name or u.resource_id} ({u.account_name}, {u.region})",
                    description=u.reason + (" Cost is a list-price estimate." if u.cost_source == "estimate" else ""),
                    estimated_monthly_savings=u.monthly_cost if u.action != "review" else (u.monthly_cost if u.monthly_cost else None),
                    account_id=u.account_id, resource_id=u.resource_id, region=u.region, effort="low", risk="medium",
                    source="resource_scan", command=u.command))
            recs.sort(key=lambda r: (r.estimated_monthly_savings is None, -(r.estimated_monthly_savings or 0)))
        return recs

    def forecasts(self) -> list[dict]:
        b = self.cfg["budgets"]
        out = []
        f = forecast_month(self.df, self.asof)
        out.append({"scope": "total", "label": "Total", "budget": float(b.get("monthly_total") or 0), **f})
        for cloud, amt in (b.get("per_cloud") or {}).items():
            out.append({"scope": f"cloud:{cloud}", "label": cloud.upper(), "budget": float(amt), **forecast_month(self.df, self.asof, cloud=cloud)})
        names = dict(self.df[["account_id", "account_name"]].drop_duplicates().values) if not self.df.empty else {}
        for acct, amt in (b.get("per_account") or {}).items():
            out.append({"scope": f"account:{acct}", "label": f"account {names.get(str(acct), acct)}", "budget": float(amt),
                        **forecast_month(self.df, self.asof, account_id=str(acct))})
        return out

    def _ce_warning(self):
        if self.ce and self.ce.errors and not any("Cost Explorer" in w for w in self.warnings):
            self.warnings.append("Cost Explorer API not reachable: utilization/recommendations computed from CUR only. " + self.ce.errors[0][:150])

    def _ctx(self, **extra) -> dict:
        return {"currency": self.currency, "generated_at": datetime.now().strftime("%d %b %Y %H:%M"), "warnings": self.warnings, **extra}

    # ------------------------------------------------------------ daily
    def _require_data(self) -> None:
        """Never send a report or alerts built on missing data (it would show $0)."""
        if self.fatal and (self.df.empty or not (self.cur and self.cur.loaded)):
            raise RuntimeError(self.fatal)

    def run_daily(self) -> dict:
        self._require_data()
        state = make_state(self.cfg)
        items = self.commitments()
        alerts: list[Alert] = []
        alerts += rules.commitment_alerts(items, self.cfg, self.asof)
        alerts += rules.coverage_alerts(self._coverage, self.cfg, self.asof)
        alerts += rules.budget_alerts(self.forecasts(), self.cfg, self.asof)
        a = self.cfg["anomalies"]
        alerts += rules.anomaly_alerts(detect_spikes(self.df, self.asof, a["daily_spike_pct"], a["min_abs_increase"], a["baseline_days"]))
        self._ce_warning()

        fresh = [x for x in alerts if state.should_send(x.key, x.cooldown_days)]
        reminders = [x for x in fresh if x.kind in ("expiry", "expired")]
        others = [x for x in fresh if x.kind not in ("expiry", "expired")]
        order = {"CRITICAL": 0, "WARNING": 1, "REMINDER": 2, "INFO": 3}
        sent = []
        for group, lst, heading, kicker in (("alerts", others, "Cost & commitment alerts", "daily check"),
                                            ("reminders", reminders, "Commitment expiry reminders", "renewals")):
            if not lst:
                continue
            lst.sort(key=lambda x: order.get(x.severity, 9))
            top = lst[0]
            subject = (f"[finAgent][{top.severity}] {top.title}" if len(lst) == 1
                       else f"[finAgent][{top.severity}] {len(lst)} {'reminders' if group == 'reminders' else 'alerts'}: {top.title}")
            html = render("alerts.html.j2", **self._ctx(subject=subject, alerts=lst, heading=heading, heading_kicker=kicker, asof=self.asof))
            if self.mailer.send(group, subject[:200], html, slug=f"{group}_{self.asof:%Y%m%d}"):
                for x in lst:
                    state.mark_sent(x.key, x.details)
                sent += lst
        state.flush()
        log.info("daily: %d alerts evaluated, %d new, %d sent", len(alerts), len(fresh), len(sent))
        return {"evaluated": len(alerts), "sent": [x.title for x in sent], "suppressed": len(alerts) - len(fresh)}

    # ------------------------------------------------------------ reports
    def _narrative(self, s, mtd: Optional[dict], items: list[Commitment], recs: list[Recommendation], unit: str) -> list[str]:
        lines = []
        if s.prev_total:
            lines.append(f"Spend was {money(s.total)}, {'up' if s.change > 0 else 'down'} {money(abs(s.change))} ({pct(abs(s.change_pct or 0))}) vs the previous {unit}.")
        if s.movers_up:
            m = s.movers_up[0]
            lines.append(f"Largest increase: {m['service']} in {m['account_name']} (+{money(m['change'])}).")
        if mtd and mtd.get("budget"):
            p = mtd["forecast"] / mtd["budget"] * 100
            lines.append(f"Month-end forecast {money(mtd['forecast'])} is {pct(p)} of the {money(mtd['budget'])} budget.")
        warn = float(self.cfg["commitments"]["utilization"]["warning_pct"])
        low = [c for c in items if c.utilization_pct is not None and c.utilization_pct < warn]
        soon = [c for c in items if c.days_left is not None and 0 < c.days_left <= 60]
        if low:
            lines.append(f"{len(low)} commitment(s) below {warn:.0f}% utilization, wasting about {money(sum(c.unused_cost for c in low) / int(self.cfg['commitments']['utilization']['evaluation_window_days']) * 30)}/month.")
        if soon:
            lines.append(f"{len(soon)} commitment(s) expire within 60 days (next: {soon[0].service} {soon[0].description}, {soon[0].days_left} days).")
        un = self.unused_resources()
        if un:
            lines.append(f"{len(un)} unused resource(s) found across {len({u.account_id for u in un})} account(s), costing about {money(sum(u.monthly_cost or 0 for u in un if u.action != 'review'))}/month.")
        est = sum(r.estimated_monthly_savings or 0 for r in recs)
        if est:
            lines.append(f"Recommendations identify up to {money(est)}/month in potential savings.")
        return lines

    def _csv(self, start: date, end: date) -> bytes:
        d = self.df[(self.df["date"] >= start) & (self.df["date"] <= end)]
        g = d.groupby(["cloud", "account_id", "account_name", "service", "region"])["cost"].sum().reset_index().sort_values("cost", ascending=False)
        buf = io.StringIO()
        g.round(2).to_csv(buf, index=False)
        return buf.getvalue().encode()

    def _report(self, kind: str, start: date, end: date, ps: date, pe: date, label: str, unit: str, monthly_chart: bool) -> dict:
        self._require_data()
        s = summarize(self.df, start, end, ps, pe, self.tag_keys)
        items = self.commitments()
        recs = self.recommendations()
        f = self.forecasts()[0]
        mtd = f if kind == "Weekly" else None
        a = self.cfg["anomalies"]
        spikes = detect_spikes(self.df, end, a["daily_spike_pct"], a["min_abs_increase"], a["baseline_days"], lookback_days=(end - start).days + 1)
        self._ce_warning()

        trend_start = end - timedelta(days=27) if kind == "Weekly" else start
        trend = summarize(self.df, trend_start, end, trend_start, trend_start, None).daily
        imgs = {}
        if (t := charts.daily_trend(trend)):
            imgs["trend"] = t
        if (t := charts.top_bars(s.by_service, "service", title="")):
            imgs["services"] = t
        if monthly_chart and not self.df.empty:
            m = self.df.copy()
            m["month"] = pd.to_datetime(m["date"]).dt.strftime("%Y-%m")
            m = m[m["month"] <= end.strftime("%Y-%m")]
            mm = m.groupby(["month", "cloud"])["cost"].sum().reset_index()
            mm = mm[mm["month"].isin(sorted(mm["month"].unique())[-6:])]
            if (t := charts.monthly_trend(mm.to_dict("records"))):
                imgs["monthly"] = t

        c = self.cfg["commitments"]["utilization"]
        clouds = set(self.df["cloud"].unique()) if not self.df.empty else set()
        subject = (f"[finAgent] {kind} Cost Report: {label} | {money(s.total)}"
                   + (f" ({pct(s.change_pct, True)})" if s.change_pct is not None else ""))
        html = render("report.html.j2", **self._ctx(
            subject=subject, kind=kind, period_label=label, s=s, mtd=mtd, narrative=self._narrative(s, mtd, items, recs, unit),
            charts={k: True for k in imgs}, trend_title="Daily spend, last 4 weeks" if kind == "Weekly" else "Daily spend",
            spikes=spikes, commitments=[x.to_dict() for x in items], coverage=self._coverage, window_days=c["evaluation_window_days"],
            warn=c["warning_pct"], crit=c["critical_pct"], recs=[r for r in recs if r.category != "unused"][: (10 if kind == "Weekly" else 30)],
            recs_total=sum(r.estimated_monthly_savings or 0 for r in recs), multi_cloud=len(clouds) > 1,
            unused=[u.to_dict() for u in self.unused_resources()][:40], unused_count=len(self.unused_resources()),
            unused_total=sum(u.monthly_cost or 0 for u in self.unused_resources() if u.action != "review")))
        slug = f"{kind.lower()}_{start:%Y%m%d}"
        attachments = {f"cost_by_account_service_{start:%Y%m%d}_{end:%Y%m%d}.csv": self._csv(start, end)}
        if self.unused_resources():
            buf = io.StringIO()
            pd.DataFrame([u.to_dict() for u in self.unused_resources()]).drop(columns=["tags"]).to_csv(buf, index=False)
            attachments["unused_resources.csv"] = buf.getvalue().encode()
        if kind == "Monthly":
            attachments[f"cost_history_6_months_{end:%Y%m}.xlsx"] = self.history_workbook()
            try:
                from finagent.reporting.dashboard import build_snapshot, render_dashboard
                attachments[f"finops_dashboard_{end:%Y%m}.html"] = render_dashboard(json.loads(json.dumps(build_snapshot(self), default=str))).encode("utf-8")
            except Exception:  # noqa: BLE001
                log.exception("dashboard attachment failed")
            buf = io.StringIO()
            pd.DataFrame([x.to_dict() for x in items]).to_csv(buf, index=False)
            attachments["commitments.csv"] = buf.getvalue().encode()
            buf = io.StringIO()
            pd.DataFrame([r.to_dict() for r in recs]).to_csv(buf, index=False)
            attachments["recommendations.csv"] = buf.getvalue().encode()
        self.mailer.send(kind.lower(), subject, html, images=imgs, attachments=attachments, slug=slug)
        return {"subject": subject, "total": s.total, "commitments": len(items), "recommendations": len(recs)}

    def full_history(self) -> pd.DataFrame:
        """Every month ever saved in the history store (append-only, grows each month) plus the
        months loaded in this run. Months loaded now win over saved copies."""
        frames = [self.df] if not self.df.empty else []
        loaded = set(pd.to_datetime(self.df["date"]).dt.strftime("%Y-%m")) if not self.df.empty else set()
        try:
            from finagent.aws.aggregates import MonthlyStore
            store = MonthlyStore(self.cfg)
            for m in store.list():
                if m["period"] in loaded:
                    continue
                b = store._read(store._name(m["period"], "parquet"))
                if b:
                    import io as _io
                    frames.append(pd.read_parquet(_io.BytesIO(b)))
        except Exception as e:  # noqa: BLE001
            log.warning("could not read history store: %s", e)
        if not frames:
            return self.df
        h = pd.concat(frames, ignore_index=True)
        h["date"] = pd.to_datetime(h["date"]).dt.date
        return h

    def run_dashboard(self) -> dict:
        """Leadership dashboard (self-contained HTML) + the JSON snapshot it is built from."""
        self._require_data()
        from finagent.reporting.dashboard import build_snapshot, write_dashboard
        snap = build_snapshot(self)
        html, js = write_dashboard(snap, self.cfg.get("output_dir", "./out"), self.today.strftime("%Y%m%d"))
        links = self._publish_report(html, "dashboard", {"6-month Excel": self._latest("cost_history_6_months_*.xlsx")})
        if self.cfg["notify"]["google_chat"].get("post_monthly", True):
            from finagent.notify.google_chat import GoogleChat, monthly_card
            GoogleChat(self.cfg, dry_run=self.dry_run).post(monthly_card(snap, links), thread_key=f"finagent-monthly-{self.today:%Y}",
                                                            slug=f"dashboard_{self.today:%Y%m%d}")
        if not self.dry_run and self.cfg.get("dashboard", {}).get("email", False):
            self.mailer.send("monthly", f"[finAgent] {snap['meta']['title']}: data through {snap['meta']['data_through']}",
                             html.read_text(encoding="utf-8"), attachments={html.name: html.read_bytes(), js.name: js.read_bytes()}, slug="dashboard")
        return {"html": str(html), "json": str(js), "links": links, "history_months": len(snap["meta"]["history_months"]),
                "commitments": len(snap["commitments"]), "recommendations": len(snap["recommendations"]["purchase"])}

    def history_workbook(self) -> bytes:
        from finagent.reporting.excel import build_history_workbook
        return build_history_workbook(self.df, self.today, 6, self.currency, self.warnings, unused=self.unused_resources())

    def run_history(self) -> dict:
        """6-month comparison workbook. Saved to output_dir; emailed to `monthly` recipients unless dry-run."""
        self._require_data()
        from finagent.reporting.excel import complete_months
        months = complete_months(self.today, 6)
        data = self.history_workbook()
        name = f"cost_history_6_months_{months[0].replace('-', '')}_{months[-1].replace('-', '')}.xlsx"
        out = Path(self.cfg.get("output_dir", "./out"))
        out.mkdir(parents=True, exist_ok=True)
        (out / name).write_bytes(data)
        if not self.dry_run:
            html = render("alerts.html.j2", **self._ctx(subject="6-month cost history", alerts=[], heading="6-month cost history attached",
                                                         heading_kicker="history", asof=self.asof))
            self.mailer.send("monthly", f"[finAgent] 6-month cost history: {months[0]} to {months[-1]}", html, attachments={name: data}, slug="history")
        return {"file": str(out / name), "months": months}

    def run_weekly(self) -> dict:
        start, end, ps, pe = week_bounds(self.today)
        end = min(end, self.asof)
        label = f"{start:%d} – {end:%d %b %Y}" if start.month == end.month else f"{start:%d %b} – {end:%d %b %Y}"
        res = self._report("Weekly", start, end, ps, ps + (end - start), label, "week", monthly_chart=False)
        # leadership page + Google Chat card
        from finagent.notify.google_chat import GoogleChat, weekly_card
        from finagent.notify.publish import publish
        from finagent.reporting.weekly_leadership import build_weekly_snapshot, write_weekly
        snap = build_weekly_snapshot(self)
        html, js = write_weekly(snap, self.cfg.get("output_dir", "./out"), start.strftime("%Y%m%d"))
        res["leadership_html"] = str(html)
        chat = GoogleChat(self.cfg, dry_run=self.dry_run)
        links = self._publish_report(html, "weekly report")
        res["links"] = links
        if self.cfg["notify"]["google_chat"].get("post_weekly", True):
            res["chat_posted"] = chat.post(weekly_card(snap, links), thread_key=f"finagent-weekly-{start:%Y}", slug=f"weekly_{start:%Y%m%d}")
        return res

    def _publish_report(self, html, label: str, extra: Optional[dict] = None) -> dict:
        """Publish the HTML (+ a PDF copy for Google Drive) and any extra files; returns {button text: url}."""
        from finagent.notify.publish import backend, publish as _publish, report_folder, wants_pdf
        pub = self.cfg["notify"].get("publish") or {}
        sub = report_folder(self.today, "weekly" if "weekly" in label else "monthly") if pub.get("subfolders", True) else ""

        def publish(cfg, f, dry_run):
            return _publish(cfg, f, dry_run, subfolder=sub)
        links: dict = {}
        pdf = None
        if wants_pdf(self.cfg):
            from finagent.reporting.pdf import html_to_pdf
            pdf = html_to_pdf(html)
        if backend(self.cfg) == "drive_folder":
            url = None
            for f in [html, pdf] + list((extra or {}).values()):
                if f:
                    url = publish(self.cfg, f, self.dry_run) or url
            return {"Open in Google Drive": url} if url else {}
        if pdf:
            links[f"Open {label} (PDF)"] = publish(self.cfg, pdf, self.dry_run)
            links["Interactive HTML (download)"] = publish(self.cfg, html, self.dry_run)
        else:
            links[f"Open {label}"] = publish(self.cfg, html, self.dry_run)
        for name, f in (extra or {}).items():
            if f:
                links[name] = publish(self.cfg, f, self.dry_run)
        return {k: v for k, v in links.items() if v}

    def _latest(self, pattern: str):
        files = sorted(Path(self.cfg.get("output_dir", "./out")).glob(pattern), key=lambda p: p.stat().st_mtime)
        return files[-1] if files else None

    def run_monthly(self) -> dict:
        start, end, ps, pe = month_bounds(self.today)
        return self._report("Monthly", start, end, ps, pe, f"{start:%B %Y}", "month", monthly_chart=True)
