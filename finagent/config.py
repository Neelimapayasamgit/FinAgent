"""Load config.yaml and merge it over defaults."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "reporting_currency": "USD",
    "timezone": "Asia/Kolkata",
    "aws": {
        "enabled": True,
        "region": "us-east-1",
        "cur": {"source": "s3", "bucket": "", "prefix": "", "local_path": "./sample_data/cur"},
        "use_cost_explorer": True,
        "use_compute_optimizer": False,
        "account_names": {},
        "tag_keys": ["team", "env", "project"],
    },
    "gcp": {"enabled": False, "source": "s3", "bucket": "", "prefix": "", "local_path": "./sample_data/gcp"},
    "resource_scan": {
        "enabled": True,
        "role_name": "FinAgentReadOnly",
        "external_id": "",
        "accounts": [],
        "exclude_accounts": [],
        "exclude_regions": [],
        "profiles": {},
        "sso": {"profile": "", "role_name": ""},
        "regions": "auto",
        "lookback_days": 14,
        "idle_cpu_pct": 2,
        "idle_network_mb_per_day": 5,
        "stopped_days": 14,
        "unattached_min_days": 7,
        "snapshot_age_days": 90,
        "log_group_min_gb": 50,
        "include_lambda": False,
        "disabled_checks": [],
        "ignore_tag": {"key": "finagent:ignore", "value": "true"},
        "max_workers": 8,
    },
    "budgets": {"monthly_total": 0, "per_cloud": {}, "per_account": {}, "alert_thresholds_pct": [50, 80, 100]},
    "commitments": {
        "utilization": {"warning_pct": 90, "critical_pct": 80, "evaluation_window_days": 7},
        "coverage": {"target_pct": 80},
        "expiry_reminder_days": [90, 60, 30, 14, 7, 1],
    },
    "anomalies": {"daily_spike_pct": 30, "min_abs_increase": 50, "baseline_days": 14},
    "recommendations": {
        "min_monthly_savings": 25,
        "sp_term": "ONE_YEAR",
        "sp_payment_option": "NO_UPFRONT",
        "lookback_days": "THIRTY_DAYS",
    },
    "notify": {
        "google_chat": {"enabled": False, "webhook_url_env": "FINAGENT_GCHAT_WEBHOOK", "post_weekly": True, "post_monthly": True, "thread_per_report": True},
        "publish": {"pdf": True, "drive_folder": {}, "drive_api": {}, "link_base_url": "", "s3": {}},
    },
    "email": {
        "enabled": False,
        "provider": "ses",
        "from": "finops@example.com",
        "ses_region": "us-east-1",
        "smtp": {"host": "", "port": 587, "username_env": "FINAGENT_SMTP_USER", "password_env": "FINAGENT_SMTP_PASSWORD"},
        "recipients": {"weekly": [], "monthly": [], "alerts": [], "reminders": []},
    },
    "dashboard": {"title": "Cloud Cost & Commitments", "organization": "", "email": False},
    "history_store": {"backend": "local", "path": "./cache/aggregates", "s3_bucket": "", "s3_prefix": "finagent/aggregates/"},
    "state": {"backend": "sqlite", "sqlite_path": "./state/finagent.db", "dynamodb_table": "finagent-state"},
    "output_dir": "./out",
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | os.PathLike | None = None) -> dict[str, Any]:
    path = path or os.environ.get("FINAGENT_CONFIG", "config.yaml")
    data: dict[str, Any] = {}
    p = Path(path)
    if p.exists():
        data = yaml.safe_load(p.read_text()) or {}
    cfg = _merge(DEFAULTS, data)
    # A few env overrides that are handy in Lambda/containers
    if os.environ.get("FINAGENT_CUR_BUCKET"):
        cfg["aws"]["cur"]["bucket"] = os.environ["FINAGENT_CUR_BUCKET"]
    if os.environ.get("FINAGENT_CUR_PREFIX"):
        cfg["aws"]["cur"]["prefix"] = os.environ["FINAGENT_CUR_PREFIX"]
    return cfg
