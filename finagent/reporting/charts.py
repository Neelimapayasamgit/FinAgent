"""Small, email-friendly PNG charts (embedded inline via CID)."""
from __future__ import annotations

import io
from typing import Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

INK, MUTED, GRID = "#1f2937", "#6b7280", "#e5e7eb"
SERIES = {"aws": "#2563eb", "gcp": "#16a34a"}
BAR = "#2563eb"


def _style(ax):
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=8, length=0)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def _png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return buf.getvalue()


def daily_trend(daily: list[dict], title: str = "") -> Optional[bytes]:
    if not daily:
        return None
    df = pd.DataFrame(daily)
    df["date"] = pd.to_datetime(df["date"])
    piv = df.pivot_table(index="date", columns="cloud", values="cost", aggfunc="sum").fillna(0).sort_index()
    fig, ax = plt.subplots(figsize=(7.2, 2.6))
    bottom = None
    for cloud in piv.columns:
        ax.bar(piv.index, piv[cloud], bottom=bottom, color=SERIES.get(cloud, "#9ca3af"), width=0.8, label=cloud.upper())
        bottom = piv[cloud] if bottom is None else bottom + piv[cloud]
    _style(ax)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"${v:,.0f}"))
    import matplotlib.dates as mdates
    span = (piv.index.max() - piv.index.min()).days
    ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO) if span <= 45 else mdates.AutoDateLocator(maxticks=8))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    if len(piv.columns) > 1:
        ax.legend(frameon=False, fontsize=8, loc="upper left")
    if title:
        ax.set_title(title, loc="left", fontsize=10, color=INK)
    return _png(fig)


def top_bars(rows: list[dict], label_key: str, value_key: str = "cost", n: int = 8, title: str = "") -> Optional[bytes]:
    rows = [r for r in rows if r.get(value_key, 0) > 0][:n]
    if not rows:
        return None
    rows = rows[::-1]
    fig, ax = plt.subplots(figsize=(7.2, 0.32 * len(rows) + 0.5))
    labels = [str(r[label_key])[:40] for r in rows]
    vals = [r[value_key] for r in rows]
    ax.barh(labels, vals, color=BAR, height=0.6)
    for i, v in enumerate(vals):
        ax.text(v, i, f"  ${v:,.0f}", va="center", fontsize=8, color=INK)
    _style(ax)
    ax.xaxis.grid(False)
    ax.yaxis.grid(False)
    ax.set_xticks([])
    ax.tick_params(axis="y", labelsize=8, colors=INK)
    ax.set_xlim(0, max(vals) * 1.18)
    if title:
        ax.set_title(title, loc="left", fontsize=10, color=INK)
    return _png(fig)


def monthly_trend(monthly: list[dict]) -> Optional[bytes]:
    """monthly: [{month: 'YYYY-MM', cloud, cost}]"""
    if not monthly:
        return None
    df = pd.DataFrame(monthly)
    piv = df.pivot_table(index="month", columns="cloud", values="cost", aggfunc="sum").fillna(0).sort_index()
    fig, ax = plt.subplots(figsize=(7.2, 2.4))
    bottom = None
    for cloud in piv.columns:
        ax.bar(piv.index, piv[cloud], bottom=bottom, color=SERIES.get(cloud, "#9ca3af"), width=0.6, label=cloud.upper())
        bottom = piv[cloud] if bottom is None else bottom + piv[cloud]
    tot = piv.sum(axis=1)
    for x, v in zip(piv.index, tot):
        ax.text(x, v, f"${v:,.0f}", ha="center", va="bottom", fontsize=8, color=INK)
    _style(ax)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"${v:,.0f}"))
    return _png(fig)
