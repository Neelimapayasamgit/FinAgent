"""Simple, explainable spike detection: daily cost per account+service vs trailing baseline."""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd


def detect_spikes(df: pd.DataFrame, asof: date, spike_pct: float = 30, min_abs: float = 50, baseline_days: int = 14, lookback_days: int = 1) -> list[dict]:
    """Return spikes for each of the last `lookback_days` days ending at `asof`."""
    if df.empty:
        return []
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"]).dt.date
    usage = d[d["line_item_type"].isin(("Usage", "SavingsPlanCoveredUsage", "DiscountedUsage"))]
    g = usage.groupby(["cloud", "account_id", "account_name", "service", "date"])["cost"].sum().reset_index()
    out = []
    for i in range(lookback_days):
        day = asof - timedelta(days=i)
        base_start, base_end = day - timedelta(days=baseline_days), day - timedelta(days=1)
        today = g[g["date"] == day].set_index(["cloud", "account_id", "account_name", "service"])["cost"]
        base = g[(g["date"] >= base_start) & (g["date"] <= base_end)]
        base_mean = base.groupby(["cloud", "account_id", "account_name", "service"])["cost"].sum() / baseline_days
        j = pd.concat([today.rename("cost"), base_mean.rename("baseline")], axis=1).fillna(0.0)
        j["increase"] = j["cost"] - j["baseline"]
        j["increase_pct"] = j.apply(lambda r: (r["increase"] / r["baseline"] * 100) if r["baseline"] > 0 else None, axis=1)
        hit = j[(j["increase"] >= min_abs) & ((j["increase_pct"].isna()) | (j["increase_pct"] >= spike_pct))]
        for idx, r in hit.iterrows():
            cloud, acct, name, svc = idx
            out.append({
                "date": day, "cloud": cloud, "account_id": acct, "account_name": name, "service": svc,
                "cost": float(r["cost"]), "baseline": float(r["baseline"]), "increase": float(r["increase"]),
                "increase_pct": None if pd.isna(r["increase_pct"]) else float(r["increase_pct"]),
                "new_service": float(r["baseline"]) == 0.0,
            })
    return sorted(out, key=lambda x: -x["increase"])
