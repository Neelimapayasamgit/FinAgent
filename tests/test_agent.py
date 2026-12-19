"""End-to-end tests on the synthetic multi-account CUR.  Run:  pytest -q"""
from __future__ import annotations

import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from finagent.alerts import rules  # noqa: E402
from finagent.alerts.state import MemoryState  # noqa: E402
from finagent.aws.cur import normalize_column  # noqa: E402
from finagent.config import DEFAULTS, _merge  # noqa: E402
from finagent.jobs import Agent  # noqa: E402
from finagent.models import Commitment  # noqa: E402

ASOF = date(2026, 12, 14)


@pytest.fixture(scope="session")
def cfg(tmp_path_factory):
    d = tmp_path_factory.mktemp("cur")
    subprocess.run([sys.executable, str(ROOT / "tests" / "make_sample_cur.py"), str(d)], check=True, capture_output=True)
    out = tmp_path_factory.mktemp("out")
    return _merge(DEFAULTS, {
        "aws": {"cur": {"source": "local", "local_path": str(d)}, "use_cost_explorer": False, "tag_keys": ["team"]},
        "budgets": {"monthly_total": 6000},
        "state": {"backend": "memory"},
        "resource_scan": {"enabled": False},
        "history_store": {"backend": "local", "path": str(out / "agg")},
        "output_dir": str(out),
    })


@pytest.fixture(scope="session")
def agent(cfg):
    return Agent(cfg, asof=ASOF, dry_run=True, lookback_months=6)


def test_normalize_legacy_columns():
    assert normalize_column("lineItem/UnblendedCost") == "line_item_unblended_cost"
    assert normalize_column("savingsPlan/SavingsPlanARN") == "savings_plan_savings_plan_a_r_n"
    assert normalize_column("reservation/ReservationARN") == "reservation_reservation_a_r_n"
    assert normalize_column("resourceTags/user:team") == "resource_tags_user_team"
    assert normalize_column("line_item_usage_start_date") == "line_item_usage_start_date"


def test_accounts_all_present(agent):
    assert set(agent.df["account_id"]) == {"100000000001", "200000000002", "300000000003", "400000000004"}


def test_commitments_cover_child_accounts(agent):
    by = {(c.service, c.account_id): c for c in agent.commitments()}
    assert ("ComputeSavingsPlans", "100000000001") in by
    rds = by[("RDS", "300000000003")]
    uat = by[("RDS", "400000000004")]          # r5 RI idle after the r7g upgrade
    ec = by[("ElastiCache", "200000000002")]
    assert rds.utilization_pct == pytest.approx(100, abs=0.5)
    assert uat.utilization_pct == pytest.approx(0, abs=0.5)
    assert ec.utilization_pct == pytest.approx(66.7, abs=0.5)
    assert 78 < by[("ComputeSavingsPlans", "100000000001")].utilization_pct < 84
    assert rds.end_date == date(2027, 1, 5)


def test_effective_cost_no_double_count(agent):
    # SavingsPlanNegation must contribute zero; covered usage counted at SP rate
    neg = agent.df[agent.df["line_item_type"] == "SavingsPlanNegation"]["cost"].sum()
    assert neg == 0


def test_alerts(agent, cfg):
    alerts = rules.commitment_alerts(agent.commitments(), cfg, agent.asof)
    kinds = {(a.kind, a.severity) for a in alerts}
    assert ("utilization", "CRITICAL") in kinds   # ElastiCache 67%
    assert ("utilization", "WARNING") in kinds    # SP 81%
    exp = [a for a in alerts if a.kind == "expiry"]
    assert {a.details["threshold"] for a in exp} == {30, 60, 90}   # RDS 20d, SP 57d, OpenSearch 75d


def test_expiry_threshold_once():
    c = Commitment(id="x", cloud="aws", kind="ReservedInstance", service="RDS", account_id="1", end_date=date.today() + timedelta(days=29), utilization_pct=99)
    cfg = _merge(DEFAULTS, {})
    a = rules.commitment_alerts([c], cfg, date.today())
    assert len(a) == 1 and a[0].details["threshold"] == 30
    st = MemoryState()
    assert st.should_send(a[0].key, a[0].cooldown_days)
    st.mark_sent(a[0].key, {})
    assert not st.should_send(a[0].key, a[0].cooldown_days)


def test_reports_render(agent):
    assert agent.run_weekly()["total"] > 0
    assert agent.run_monthly()["total"] > 0
    out = Path(agent.cfg["output_dir"])
    assert any(out.glob("weekly_*.html")) and any(out.glob("monthly_*.html"))


def test_recommendations(agent):
    titles = " ".join(r.title for r in agent.recommendations())
    assert "gp2" in titles and "Elastic IP" in titles and "db.m5.large" in titles


def test_history_workbook(agent):
    from openpyxl import load_workbook
    import io
    res = agent.run_history()
    assert res["months"] == ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    wb = load_workbook(res["file"])
    assert wb.sheetnames == ["6-Month Comparison", "Monthly Data"]
    ws = wb["6-Month Comparison"]
    labels = [c.value for c in ws["A"] if c.value]
    for section in ("Total spend by cloud", "Spend by account", "Spend by service", "Spend by region", "Savings Plans & Reserved Instances"):
        assert section in labels


def test_incremental_history_reuses_months(cfg, tmp_path, caplog):
    import copy
    import logging
    import os
    import time
    from finagent.aws.aggregates import MonthlyStore
    c = copy.deepcopy(cfg)
    c["history_store"]["path"] = str(tmp_path / "agg")
    a1 = Agent(c, asof=ASOF, dry_run=True, lookback_months=6)
    saved = {m["period"]: m for m in MonthlyStore(c).list()}
    assert set(saved) == {"2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"}

    caplog.set_level(logging.INFO)
    a2 = Agent(c, asof=ASOF, dry_run=True, lookback_months=6)
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "5 month(s) reused" in msg and "0 rebuilt" in msg
    assert round(a1.df["cost"].sum(), 2) == round(a2.df["cost"].sum(), 2)

    # AWS restates August -> only August is rebuilt
    aug = next(p for p in Path(c["aws"]["cur"]["local_path"]).rglob("*.parquet") if "2026-08" in str(p))
    t = time.time() + 5
    os.utime(aug, (t, t))
    caplog.clear()
    Agent(c, asof=ASOF, dry_run=True, lookback_months=6)
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "4 month(s) reused" in msg and "1 rebuilt ['2026-08']" in msg


def test_dashboard_snapshot_and_render(agent, tmp_path):
    import json
    from finagent.reporting.dashboard import build_snapshot, render_dashboard
    snap = json.loads(json.dumps(build_snapshot(agent), default=str))   # must survive a JSON round trip
    types = set(snap["commitment_types"])
    assert {"Compute Savings Plan", "RDS Reserved Instance", "ElastiCache Reserved Instance", "OpenSearch Reserved Instance"} <= types
    accts = {a["account_id"]: a for a in snap["commitments_by_account"]}
    assert "Compute Savings Plan" in accts["100000000001"]["by_type"]            # SP in the management account
    assert "OpenSearch Reserved Instance" in accts["300000000003"]["by_type"]     # RIs in member accounts
    assert snap["meta"]["history_months"][-6:] == ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    assert any(r["days_left"] <= 30 for r in snap["recommendations"]["renewals"])
    html = render_dashboard(snap)
    for section in ("are they being used?", "Consolidated view across accounts", "Recommendations", "Monthly spend", "Unused resources"):
        assert section in html
    assert "<script src" not in html and "http" not in html.split("<body>")[1].split("Generated by")[0]   # self-contained


def test_history_keeps_growing(cfg, tmp_path):
    """Months saved in earlier runs stay in the dashboard history even when this run loads fewer months."""
    import copy
    c = copy.deepcopy(cfg)
    c["history_store"]["path"] = str(tmp_path / "agg")
    Agent(c, asof=ASOF, dry_run=True, lookback_months=6)          # saves Jun..Nov
    small = Agent(c, asof=ASOF, dry_run=True, lookback_months=1)   # this run loads only Nov+Dec
    months = sorted(set(__import__("pandas").to_datetime(small.full_history()["date"]).dt.strftime("%Y-%m")))
    assert months[:6] == ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"] and months[-1] == "2026-12"


def test_current_month_detects_family_change(cfg):
    """RDS r5 RI idle after an upgrade to on-demand r7g in the same account/region -> decision with 3 options."""
    from finagent.analysis.current_month import build_current_month
    a = Agent(cfg, asof=date(2026, 12, 16), dry_run=True, lookback_months=1)
    cm = build_current_month(a)
    od = {o["instance_type"]: o for o in cm["on_demand_db"]}
    assert od["db.r7g.xlarge"]["new_this_month"] and od["db.r7g.xlarge"]["first_seen"] == "2026-12-04"
    assert abs(od["db.r7g.xlarge"]["hourly_rate"] - 0.478) < 0.001
    dec = next(d for d in cm["decisions"] if d["workload"]["instance_type"] == "db.r7g.xlarge")
    assert dec["idle_commitment"]["description"].startswith("RDS RI db.r5.xlarge")
    assert [o["option"] for o in dec["options"]] == ["Stay on-demand", "1-year RI for db.r7g.xlarge", "Database Savings Plan (1 year)"]
    assert "can't cover db.r7g.xlarge" in dec["verdict"] and "non-production" in dec["verdict"]
    assert cm["pace_pct"] is not None and cm["mtd"] > 0


def test_resource_changes_weekly_and_monthly(cfg, tmp_path):
    import copy
    from finagent.aws.aggregates import MonthlyStore
    c = copy.deepcopy(cfg)
    c["history_store"]["path"] = str(tmp_path / "agg")
    a = Agent(c, asof=ASOF, dry_run=True, lookback_months=6)
    w = a.resource_changes("weekly")
    fleet = {(f["account_name"], f["instance_type"]): f for f in w["fleet"]}
    assert fleet[("staging", "db.r7g.xlarge")]["delta"] > 0 and fleet[("staging", "db.r5.xlarge")]["avg_now"] == 0   # class change visible
    assert fleet[("staging", "t3.large")]["avg_now"] == pytest.approx(1.7, abs=0.05)                                   # 2 new from 8 Dec
    assert {n["resource"] for n in w["new"]} == {"i-0new00001", "i-0new00002", "reports-db"}
    m = a.resource_changes("monthly")
    assert m["period"]["label"] == "November 2026" and m["period"]["prev_label"] == "October 2026"
    assert [n["resource"] for n in m["new"]] == ["i-0etl00001"] and [r["resource"] for r in m["removed"]] == ["i-0old00001"]
    # monthly inventories are saved so months stay comparable after raw CUR is pruned
    store = MonthlyStore(c)
    assert any(Path(str(tmp_path / "agg")).glob("aws_2026-10.inventory.parquet"))
    assert "2026-10" in {x["period"] for x in store.list()}          # inventory files don't pollute the month list


def test_inventory_caps_split_hours(cfg):
    """A day split across SP-covered and on-demand line items counts as one instance-day."""
    from finagent.analysis.resource_changes import inventory
    a = Agent(cfg, asof=ASOF, dry_run=True, lookback_months=1)
    inv = inventory(a.cur, date(2026, 12, 7), date(2026, 12, 12))
    prod = inv[(inv["resource_id"] == "i-0prod00001") & inv["instance_type"].notna()]
    assert prod["instance_hours"].sum() <= 6 * 24 + 0.01
