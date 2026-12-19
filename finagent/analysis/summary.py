"""Cost summaries over the unified daily table.

Unified daily columns: date, cloud, account_id, account_name, service, region,
usage_type, line_item_type, tag_* ..., cost, unblended_cost, on_demand_cost
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import pandas as pd

USAGE_TYPES = ("Usage", "SavingsPlanCoveredUsage", "DiscountedUsage")


def _slice(df: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    """Inclusive date range."""
    if df.empty:
        return df
    d = pd.to_datetime(df["date"]).dt.date
    return df[(d >= start) & (d <= end)]


def _group(cur: pd.DataFrame, prev: pd.DataFrame, by: list[str], top: int = 10) -> list[dict[str, Any]]:
    a = cur.groupby(by, dropna=False)["cost"].sum().rename("cost")
    b = prev.groupby(by, dropna=False)["cost"].sum().rename("prev_cost")
    g = pd.concat([a, b], axis=1).fillna(0.0)
    g["change"] = g["cost"] - g["prev_cost"]
    g["change_pct"] = g.apply(lambda r: (r["change"] / r["prev_cost"] * 100) if r["prev_cost"] else None, axis=1)
    total = g["cost"].sum() or 1.0
    g["share_pct"] = g["cost"] / total * 100
    g = g.sort_values("cost", ascending=False).reset_index()
    g = g[(g["cost"].abs() > 0.005) | (g["prev_cost"].abs() > 0.005)]
    return g.head(top).to_dict("records") if top else g.to_dict("records")


@dataclass
class PeriodSummary:
    start: date
    end: date
    prev_start: date
    prev_end: date
    total: float
    prev_total: float
    by_cloud: list[dict] = field(default_factory=list)
    by_account: list[dict] = field(default_factory=list)
    by_service: list[dict] = field(default_factory=list)
    by_region: list[dict] = field(default_factory=list)
    by_tag: dict[str, list[dict]] = field(default_factory=dict)
    movers_up: list[dict] = field(default_factory=list)
    movers_down: list[dict] = field(default_factory=list)
    daily: list[dict] = field(default_factory=list)
    untagged_cost: float = 0.0
    untagged_pct: float = 0.0
    commitment_savings: float = 0.0
    on_demand_equivalent: float = 0.0

    @property
    def change(self) -> float:
        return self.total - self.prev_total

    @property
    def change_pct(self) -> float | None:
        return (self.change / self.prev_total * 100) if self.prev_total else None


def summarize(df: pd.DataFrame, start: date, end: date, prev_start: date, prev_end: date, tag_keys: list[str] | None = None) -> PeriodSummary:
    cur = _slice(df, start, end)
    prev = _slice(df, prev_start, prev_end)
    s = PeriodSummary(start, end, prev_start, prev_end, float(cur["cost"].sum()), float(prev["cost"].sum()))
    if cur.empty and prev.empty:
        return s
    s.by_cloud = _group(cur, prev, ["cloud"], top=0)
    s.by_account = _group(cur, prev, ["cloud", "account_id", "account_name"], top=15)
    s.by_service = _group(cur, prev, ["cloud", "service"], top=15)
    s.by_region = _group(cur, prev, ["cloud", "region"], top=10)

    movers = pd.DataFrame(_group(cur, prev, ["cloud", "account_name", "service"], top=0))
    if not movers.empty:
        s.movers_up = movers[movers["change"] > 0].sort_values("change", ascending=False).head(10).to_dict("records")
        s.movers_down = movers[movers["change"] < 0].sort_values("change").head(10).to_dict("records")

    for key in tag_keys or []:
        col = f"tag_{key}"
        if col in cur.columns:
            c2, p2 = cur.copy(), prev.copy()
            c2[col] = c2[col].fillna("(untagged)")
            p2[col] = p2[col].fillna("(untagged)") if col in p2.columns else "(untagged)"
            if c2[col].ne("(untagged)").any():
                s.by_tag[key] = _group(c2, p2, [col], top=10)
    if tag_keys:
        col = f"tag_{tag_keys[0]}"
        if col in cur.columns:
            usage = cur[cur["line_item_type"].isin(USAGE_TYPES)]
            s.untagged_cost = float(usage[usage[col].isna()]["cost"].sum())
            s.untagged_pct = s.untagged_cost / (usage["cost"].sum() or 1) * 100

    dd = cur.groupby(["date", "cloud"])["cost"].sum().reset_index()
    s.daily = dd.sort_values("date").to_dict("records")

    covered = cur[cur["line_item_type"].isin(("SavingsPlanCoveredUsage", "DiscountedUsage"))]
    s.on_demand_equivalent = float(covered["on_demand_cost"].sum())
    s.commitment_savings = float(covered["on_demand_cost"].sum() - covered["cost"].sum())
    # unused commitment fees reduce realized savings
    unused = cur[cur["line_item_type"].isin(("SavingsPlanRecurringFee", "RIFee"))]["cost"].sum()
    s.commitment_savings -= float(unused)
    return s


def week_bounds(asof: date) -> tuple[date, date, date, date]:
    """Previous full Mon-Sun week relative to `asof`, plus the week before it."""
    this_monday = asof - timedelta(days=asof.weekday())
    start = this_monday - timedelta(days=7)
    end = this_monday - timedelta(days=1)
    return start, end, start - timedelta(days=7), start - timedelta(days=1)


def month_bounds(asof: date) -> tuple[date, date, date, date]:
    """Previous full calendar month relative to `asof`, plus the month before it."""
    first_this = asof.replace(day=1)
    end = first_this - timedelta(days=1)
    start = end.replace(day=1)
    pend = start - timedelta(days=1)
    return start, end, pend.replace(day=1), pend


def forecast_month(df: pd.DataFrame, asof: date, cloud: str | None = None, account_id: str | None = None) -> dict[str, float]:
    """Month-to-date actual + linear forecast from the last 7 complete days."""
    first = asof.replace(day=1)
    d = df
    if cloud:
        d = d[d["cloud"] == cloud]
    if account_id:
        d = d[d["account_id"] == account_id]
    mtd_df = _slice(d, first, asof)
    mtd = float(mtd_df["cost"].sum())
    last_day = calendar.monthrange(asof.year, asof.month)[1]
    days_left = last_day - asof.day
    recent = _slice(d, max(first, asof - timedelta(days=6)), asof)
    ndays = max(1, (asof - max(first, asof - timedelta(days=6))).days + 1)
    run_rate = float(recent["cost"].sum()) / ndays
    # Fees billed on the 1st (RI/SP monthly fees, support, tax) are already in MTD and shouldn't be extrapolated
    return {"mtd": mtd, "run_rate_daily": run_rate, "forecast": mtd + run_rate * days_left, "days_in_month": last_day}
