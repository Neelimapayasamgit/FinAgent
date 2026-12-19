"""finAgent CLI - one entrypoint for local runs, containers and Kubernetes CronJobs.

  python -m finagent.main run --job daily|weekly|monthly|history|dashboard|all   (or a comma list: history,dashboard)
  python -m finagent.main chat --message "text"   # test the Google Chat webhook [--dry-run] [--asof YYYY-MM-DD]
  python -m finagent.main discover            # list CUR billing periods found in the bucket
  python -m finagent.main history-status      # months already saved for the incremental 6-month history
  python -m finagent.main commitments         # print SP/RI inventory
  python -m finagent.main recommendations     # print savings recommendations
  python -m finagent.main unused              # scan all org accounts for unused / idle resources
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import date


class JsonFormatter(logging.Formatter):
    def format(self, r: logging.LogRecord) -> str:
        d = {"ts": self.formatTime(r), "level": r.levelname, "logger": r.name, "msg": r.getMessage()}
        if r.exc_info:
            d["exc"] = self.formatException(r.exc_info)
        return json.dumps(d)


def setup_logging() -> None:
    h = logging.StreamHandler(sys.stdout)
    if os.environ.get("FINAGENT_LOG_FORMAT", "json" if os.environ.get("KUBERNETES_SERVICE_HOST") else "text") == "json":
        h.setFormatter(JsonFormatter())
    else:
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    logging.basicConfig(level=os.environ.get("FINAGENT_LOG_LEVEL", "INFO"), handlers=[h], force=True)
    for noisy in ("botocore", "boto3", "urllib3", "matplotlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _discover(cfg: dict) -> int:
    from finagent.aws.cur import CurSource
    src = CurSource(cfg)
    periods = src.discover_periods()
    print(json.dumps({"bucket": src.bucket, "prefix": src.prefix, "periods": periods}, indent=2))
    listing = src._list_all()   # cached: no second bucket listing
    by_root: dict[str, int] = {}
    from finagent.aws.cur import DATA_EXT
    for f in listing:
        k = f.key.lower()
        if not f.period or "manifest" in k or not k.endswith(DATA_EXT):
            continue   # manifests / metadata live beside the data and are not separate exports
        m = re.search(r"^(.*?)(BILLING_PERIOD=|year=\d{4}/|\d{8}-\d{8}/)", f.key)
        root = m.group(1) if m else f.key.rsplit("/", 1)[0] + "/"
        by_root[root] = by_root.get(root, 0) + 1
    print(f"objects in bucket/prefix: {len(listing)}")
    if len(by_root) > 1:
        print("several exports found - set aws.cur.prefix to the one you want:")
    elif by_root:
        print("one export found:")
    for r, n in sorted(by_root.items(), key=lambda x: -x[1])[:10]:
        print(f"  export folder: {r}  ({n} files)")
    for p_ in periods[-2:]:
        fs = src.files_for_periods([p_]).get(p_, [])
        print(f"{p_}: {len(fs)} data files, {sum(f.size for f in fs)/1e6:.1f} MB (latest version)")
        for f in fs[:5]:
            print(f"    {f.key}  {f.size/1e6:.1f} MB  {f.modified}")
    return 0


def main(argv: list[str] | None = None) -> int:
    from finagent.config import load_config
    from finagent.jobs import Agent

    p = argparse.ArgumentParser(prog="finagent")
    p.add_argument("--config", default=os.environ.get("FINAGENT_CONFIG", "config.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--job", default=os.environ.get("FINAGENT_JOB", "daily"),
                   help="daily | weekly | monthly | history | dashboard | all, or a comma list e.g. history,dashboard")
    r.add_argument("--dry-run", action="store_true", default=os.environ.get("FINAGENT_DRY_RUN", "").lower() in ("1", "true", "yes"))
    r.add_argument("--asof", help="pretend today is this date (YYYY-MM-DD)")
    sub.add_parser("discover")
    sub.add_parser("history-status")
    ch = sub.add_parser("chat", help="post a message to the Google Chat space (tests the webhook)")
    ch.add_argument("--message", default="finAgent: Google Chat webhook test ✅")
    dj = sub.add_parser("dashboard", help="re-render the dashboard HTML from a saved finops_data JSON (no AWS needed)")
    dj.add_argument("--from-json", required=True)
    for name in ("commitments", "recommendations", "unused"):
        x = sub.add_parser(name)
        x.add_argument("--asof")
    a = p.parse_args(argv)

    setup_logging()
    log = logging.getLogger("finagent")
    if not os.path.exists(a.config):
        log.warning("config file %s not found - using defaults. Copy config.example.yaml to config.yaml.", a.config)
    cfg = load_config(a.config)
    sso_prof = (cfg.get("resource_scan", {}).get("sso") or {}).get("profile")
    if sso_prof and os.environ.get("AWS_ACCESS_KEY_ID"):
        log.warning("AWS_ACCESS_KEY_ID is set in this shell, so those keys are used instead of the SSO profile '%s'. "
                    "To use SSO run: Remove-Item Env:AWS_ACCESS_KEY_ID, Env:AWS_SECRET_ACCESS_KEY, Env:AWS_SESSION_TOKEN", sso_prof)
    elif sso_prof and not os.environ.get("AWS_PROFILE"):
        os.environ["AWS_PROFILE"] = sso_prof   # management-account access (CUR, Cost Explorer, Organizations) via the same SSO login
    try:
        import boto3
        sess = boto3.Session()
        creds = sess.get_credentials()
        log.info("AWS credentials: %s%s", getattr(creds, "method", "none") if creds else "none found",
                 f" (profile {sess.profile_name})" if sess.profile_name and sess.profile_name != "default" else "")
    except Exception as e:  # noqa: BLE001
        log.warning("AWS credentials could not be loaded: %s", e)
    cur_cfg = cfg["aws"]["cur"]
    if cfg["aws"].get("enabled") and cur_cfg.get("source", "s3") == "s3" and not cur_cfg.get("bucket"):
        print(f"No CUR bucket configured. Set aws.cur.bucket in {a.config} (copy config.example.yaml to config.yaml first).")
        return 2
    asof = date.fromisoformat(a.asof) if getattr(a, "asof", None) else None

    if a.cmd == "discover":
        try:
            return _discover(cfg)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            hint = ""
            if "SignatureDoesNotMatch" in msg or "InvalidAccessKeyId" in msg:
                hint = "The access key/secret in use is wrong or stale. Remove old $env:AWS_* keys or fix the profile."
            elif "ExpiredToken" in msg or "Token has expired" in msg or "SSO" in type(e).__name__:
                hint = f"Login expired: run `aws sso login --profile {sso_prof or '<profile>'}`."
            elif "AccessDenied" in msg or "403" in msg or "Forbidden" in msg:
                hint = "Access denied: check the credentials in use (see the 'AWS credentials' line above) and that the role has s3:ListBucket / s3:GetObject on the CUR bucket."
            print(f"discover failed: {type(e).__name__}: {msg[:300]}\n{hint}")
            return 2

    if a.cmd == "dashboard":
        from pathlib import Path as _P
        from finagent.reporting.dashboard import render_dashboard
        src = _P(a.from_json)
        out = src.with_name(src.name.replace("finops_data_", "finops_dashboard_").replace(".json", ".html"))
        out.write_text(render_dashboard(json.loads(src.read_text(encoding="utf-8"))), encoding="utf-8")
        print(f"wrote {out}")
        return 0

    if a.cmd == "chat":
        from finagent.notify.google_chat import GoogleChat
        gc = GoogleChat(cfg)
        if not gc.ready():
            print("Google Chat not ready: set notify.google_chat.enabled: true in config.yaml and the webhook URL in env var "
                  + cfg["notify"]["google_chat"].get("webhook_url_env", "FINAGENT_GCHAT_WEBHOOK"))
            return 2
        return 0 if gc.text(a.message) else 1

    if a.cmd == "history-status":
        from finagent.aws.aggregates import MonthlyStore
        rows = MonthlyStore(cfg).list()
        if not rows:
            print("no saved monthly aggregates yet - run `run --job history` once")
        for m in rows:
            print(f"{m['period']}  ${m['total_cost']:>12,.2f}  rows={m['rows']:<7} files={m['source_files']:<4} saved {m['saved_at'][:19]}")
        return 0

    if a.cmd == "commitments":
        ag = Agent(cfg, asof=asof, dry_run=True)
        for c in ag.commitments():
            u = f"{c.utilization_pct:.1f}%" if c.utilization_pct is not None else "-"
            print(f"{c.kind:17} {c.service:22} {c.account_name[:20]:20} {c.description[:30]:30} util={u:>7} ends={c.end_date} ({c.days_left}d)")
        return 0

    if a.cmd == "unused":
        ag = Agent(cfg, asof=asof, dry_run=True)
        items = ag.unused_resources()
        for u in items:
            c = f"${u.monthly_cost:,.2f}/mo" if u.monthly_cost is not None else "-"
            print(f"{c:>13} {'(est)' if u.cost_source == 'estimate' else '     '} {u.account_name[:18]:18} {u.region:14} {u.service:11} {u.resource_id[:40]:40} {u.reason[:90]}")
        print(f"\n{len(items)} unused resources, ~${sum(u.monthly_cost or 0 for u in items if u.action != 'review'):,.2f}/month")
        for w in ag.warnings:
            print("note:", w)
        return 0

    if a.cmd == "recommendations":
        ag = Agent(cfg, asof=asof, dry_run=True)
        for rec in ag.recommendations():
            s = f"${rec.estimated_monthly_savings:,.0f}/mo" if rec.estimated_monthly_savings is not None else "review"
            print(f"{s:>12}  [{rec.category}] {rec.title}")
        return 0

    valid = {"daily", "weekly", "monthly", "history", "dashboard"}
    jobs = ["daily", "weekly", "monthly"] if a.job == "all" else [j.strip() for j in a.job.split(",") if j.strip()]
    bad = [j for j in jobs if j not in valid]
    if bad:
        print(f"unknown job(s): {bad}; choose from {sorted(valid)} or all")
        return 2
    lookback = 6 if ({"monthly", "history", "dashboard"} & set(jobs)) else 1
    rc = 0
    try:
        ag = Agent(cfg, asof=asof, dry_run=a.dry_run, lookback_months=lookback)
        for j in jobs:
            try:
                res = getattr(ag, f"run_{j}")()
                log.info("job %s done: %s", j, json.dumps(res, default=str))
            except RuntimeError as e:
                log.error("job %s stopped: %s", j, e)
                rc = 1
            except Exception:  # noqa: BLE001
                log.exception("job %s failed", j)
                rc = 1
        if ag.ce:
            log.info("cost explorer calls this run: %d", ag.ce.calls)
    except Exception:  # noqa: BLE001
        log.exception("agent failed to start")
        rc = 2
    return rc


if __name__ == "__main__":
    sys.exit(main())
