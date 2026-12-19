"""6-month historical comparison workbook (.xlsx).

Sheet "6-Month Comparison": every comparison table stacked on one sheet
  (by cloud, account, service, region, commitments), each with month columns,
  last-month change, 6-month change and average as live Excel formulas.
Sheet "Monthly Data": the underlying monthly rows, ready for pivot tables.
"""
from __future__ import annotations

import io
from datetime import date

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

FONT = "Arial"
HDR_FILL = PatternFill("solid", start_color="1F2937")
SEC_FILL = PatternFill("solid", start_color="E5E7EB")
TOT_FILL = PatternFill("solid", start_color="F3F4F6")
THIN = Side(style="thin", color="D1D5DB")
MONEY = '$#,##0;($#,##0);"-"'
PCT = '0.0%;(0.0%);"-"'


def _f(bold=False, color="000000", size=10, italic=False):
    return Font(name=FONT, bold=bold, color=color, size=size, italic=italic)


def friendly_service(code: str) -> str:
    """AWS Marketplace products appear in the CUR as random-looking product codes."""
    import re as _re
    return f"AWS Marketplace ({code[:8]}…)" if _re.fullmatch(r"[a-z0-9]{20,}", code or "") else code


def complete_months(asof: date, n: int = 6) -> list[str]:
    """The n complete calendar months before asof's month, oldest first."""
    y, m = asof.year, asof.month
    out = []
    for _ in range(n):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        out.append(f"{y}-{m:02d}")
    return out[::-1]


def _month_label(ym: str) -> str:
    return date(int(ym[:4]), int(ym[5:]), 1).strftime("%b %Y")


class _Sheet:
    def __init__(self, ws, months: list[str]):
        self.ws, self.months, self.row = ws, months, 1
        self.n = len(months)
        self.first_mc = 2                     # first month column (B)
        self.last_mc = 1 + self.n             # last month column
        self.c_chg = self.last_mc + 1         # last month vs previous ($)
        self.c_chg_pct = self.last_mc + 2     # last month vs previous (%)
        self.c_6m = self.last_mc + 3          # last vs first month (%)
        self.c_avg = self.last_mc + 4         # monthly average
        self.c_share = self.last_mc + 5       # share of last month

    def col(self, i: int) -> str:
        return get_column_letter(i)

    def section(self, title: str, label: str, rows: list[tuple[str, list[float]]], note: str = "", share: bool = True) -> tuple[int, int]:
        ws = self.ws
        ws.cell(self.row, 1, title).font = _f(True, size=12)
        for c in range(1, self.c_share + 1):
            ws.cell(self.row, c).fill = SEC_FILL
        self.row += 1
        heads = [label] + [_month_label(m) for m in self.months] + ["Change vs prev ($)", "Change vs prev (%)", "6-month change (%)", "Monthly average", "Share of last month"]
        for i, h in enumerate(heads, 1):
            c = ws.cell(self.row, i, h)
            c.font = _f(True, "FFFFFF")
            c.fill = HDR_FILL
            c.alignment = Alignment(horizontal="left" if i == 1 else "right", wrap_text=True, vertical="center")
        ws.row_dimensions[self.row].height = 30
        self.row += 1
        first = self.row
        last = first + len(rows) - 1
        tot_row = last + 1
        L, F = self.col(self.last_mc), self.col(self.first_mc)
        P = self.col(self.last_mc - 1)
        for name, vals in rows:
            r = self.row
            ws.cell(r, 1, name).font = _f()
            for j, v in enumerate(vals):
                c = ws.cell(r, self.first_mc + j, round(float(v), 2))
                c.number_format, c.font = MONEY, _f()
            self._formulas(r, F, P, L, share_ref=f"${L}${tot_row}" if share else None)
            self.row += 1
        # total row
        r = self.row
        ws.cell(r, 1, "Total").font = _f(True)
        for cidx in range(self.first_mc, self.last_mc + 1):
            cl = self.col(cidx)
            c = ws.cell(r, cidx, f"=SUM({cl}{first}:{cl}{last})" if rows else 0)
            c.number_format, c.font = MONEY, _f(True)
        self._formulas(r, F, P, L, share_ref=f"${L}${tot_row}" if share else None, bold=True)
        for cidx in range(1, self.c_share + 1):
            ws.cell(r, cidx).fill = TOT_FILL
            ws.cell(r, cidx).border = Border(top=THIN)
        self.row += 1
        if note:
            ws.cell(self.row, 1, note).font = _f(italic=True, color="6B7280", size=9)
            self.row += 1
        self.row += 1
        return first, tot_row

    def _formulas(self, r: int, F: str, P: str, L: str, share_ref: str | None, bold: bool = False):
        ws = self.ws
        cells = [
            (self.c_chg, f"={L}{r}-{P}{r}", MONEY),
            (self.c_chg_pct, f'=IF({P}{r}=0,"",({L}{r}-{P}{r})/ABS({P}{r}))', PCT),
            (self.c_6m, f'=IF({F}{r}=0,"",({L}{r}-{F}{r})/ABS({F}{r}))', PCT),
            (self.c_avg, f"=AVERAGE({F}{r}:{L}{r})", MONEY),
        ]
        if share_ref:
            cells.append((self.c_share, f'=IF({share_ref}=0,"",{L}{r}/{share_ref})', PCT))
        for cidx, formula, fmt in cells:
            c = ws.cell(r, cidx, formula)
            c.number_format, c.font = fmt, _f(bold)


def _pivot(m: pd.DataFrame, key, months: list[str], top: int | None = None) -> list[tuple[str, list[float]]]:
    p = m.pivot_table(index=key, columns="month", values="cost", aggfunc="sum").reindex(columns=months).fillna(0.0)
    p = p.loc[p.sum(axis=1).abs() > 0.5]
    p = p.sort_values(months[-1], ascending=False)
    if top and len(p) > top:
        other = p.iloc[top:].sum()
        p = p.iloc[:top]
        p.loc["Other"] = other
    rows = []
    for idx, vals in p.iterrows():
        name = " · ".join(str(x) for x in idx) if isinstance(idx, tuple) else str(idx)
        rows.append((name, list(vals.values)))
    return rows


def build_history_workbook(df: pd.DataFrame, asof: date, months_n: int = 6, currency: str = "USD", warnings: list[str] | None = None, unused: list | None = None) -> bytes:
    months = complete_months(asof, months_n)
    m = df.copy()
    m["month"] = pd.to_datetime(m["date"]).dt.strftime("%Y-%m")
    m = m[m["month"].isin(months)]
    m["service"] = m["service"].astype(str).map(friendly_service)
    m["account"] = m["account_name"].astype(str) + " (" + m["account_id"].astype(str) + ")"
    m.loc[m["account_name"].astype(str) == m["account_id"].astype(str), "account"] = m["account_id"].astype(str)

    wb = Workbook()
    ws = wb.active
    ws.title = "6-Month Comparison"
    s = _Sheet(ws, months)

    ws.cell(1, 1, f"Cloud cost: 6-month comparison ({_month_label(months[0])} – {_month_label(months[-1])})").font = _f(True, size=14)
    ws.cell(2, 1, f"Amortized (effective) cost in {currency}. Generated {date.today():%d %b %Y} by finAgent from the Cost and Usage Report. "
                  "Change columns compare the last month with the previous one; 6-month change compares the last month with the first.").font = _f(italic=True, color="6B7280", size=9)
    row = 3
    for w in warnings or []:
        ws.cell(row, 1, f"Note: {w}").font = _f(italic=True, color="B45309", size=9)
        row += 1
    s.row = row + 1

    clouds = sorted(m["cloud"].unique()) if not m.empty else ["aws"]
    cloud_rows = _pivot(m, "cloud", months) if not m.empty else [("aws", [0.0] * len(months))]
    cloud_rows = [(n.upper(), v) for n, v in cloud_rows]
    c_first, c_tot = s.section("Total spend by cloud", "Cloud", cloud_rows)
    chart_anchor_row = c_first - 2
    s.section("Spend by account", "Account", _pivot(m, ["cloud", "account"], months) if len(clouds) > 1 else _pivot(m, "account", months))
    s.section("Spend by service", "Service", _pivot(m, ["cloud", "service"] if len(clouds) > 1 else "service", months, top=20),
              note="Top 20 services by last month's cost; the rest are grouped under Other.")
    s.section("Spend by region", "Region", _pivot(m, "region", months, top=12))
    for key in [c for c in m.columns if c.startswith("tag_")]:
        mm = m.copy()
        mm[key] = mm[key].fillna("(untagged)")
        if not mm[key].ne("(untagged)").any():
            continue   # tag not activated / not present: a 100% "(untagged)" table says nothing
        s.section(f"Spend by tag: {key[4:]}", key[4:], _pivot(mm, key, months, top=15), note="Usage and fees without this tag are shown as (untagged).")

    # ---- commitments: savings and waste per month
    cov = m[m["line_item_type"].isin(("SavingsPlanCoveredUsage", "DiscountedUsage"))]
    fee = m[m["line_item_type"].isin(("SavingsPlanRecurringFee", "RIFee"))]
    od = cov.groupby("month")["on_demand_cost"].sum().reindex(months).fillna(0.0)
    eff = cov.groupby("month")["cost"].sum().reindex(months).fillna(0.0)
    unused_fee = fee.groupby("month")["cost"].sum().reindex(months).fillna(0.0)
    ws.cell(s.row, 1, "Savings Plans & Reserved Instances").font = _f(True, size=12)
    for c in range(1, s.c_share + 1):
        ws.cell(s.row, c).fill = SEC_FILL
    s.row += 1
    heads = ["Metric"] + [_month_label(x) for x in months] + ["Change vs prev ($)", "Change vs prev (%)", "6-month change (%)", "Monthly average"]
    for i, h in enumerate(heads, 1):
        c = ws.cell(s.row, i, h)
        c.font, c.fill = _f(True, "FFFFFF"), HDR_FILL
        c.alignment = Alignment(horizontal="left" if i == 1 else "right", wrap_text=True, vertical="center")
    ws.row_dimensions[s.row].height = 30
    s.row += 1
    r_od, r_eff, r_un = s.row, s.row + 1, s.row + 2
    F, L, P = s.col(s.first_mc), s.col(s.last_mc), s.col(s.last_mc - 1)
    for r, name, series in ((r_od, "On-demand value of covered usage", od), (r_eff, "Cost of covered usage at SP/RI rates", eff), (r_un, "Unused commitment (waste)", unused_fee)):
        ws.cell(r, 1, name).font = _f()
        for j, v in enumerate(series.values):
            c = ws.cell(r, s.first_mc + j, round(float(v), 2))
            c.number_format, c.font = MONEY, _f()
        s._formulas(r, F, P, L, share_ref=None)
    r_net, r_rate, r_util = r_un + 1, r_un + 2, r_un + 3
    ws.cell(r_net, 1, "Net savings").font = _f(True)
    ws.cell(r_rate, 1, "Effective savings rate").font = _f()
    ws.cell(r_util, 1, "Commitment utilization").font = _f()
    for j in range(len(months)):
        cl = s.col(s.first_mc + j)
        c = ws.cell(r_net, s.first_mc + j, f"={cl}{r_od}-{cl}{r_eff}-{cl}{r_un}")
        c.number_format, c.font = MONEY, _f(True)
        c = ws.cell(r_rate, s.first_mc + j, f'=IF({cl}{r_od}=0,"",{cl}{r_net}/{cl}{r_od})')
        c.number_format, c.font = PCT, _f()
        c = ws.cell(r_util, s.first_mc + j, f'=IF({cl}{r_eff}+{cl}{r_un}=0,"",{cl}{r_eff}/({cl}{r_eff}+{cl}{r_un}))')
        c.number_format, c.font = PCT, _f()
    s._formulas(r_net, F, P, L, share_ref=None, bold=True)
    s.row = r_util + 1
    ws.cell(s.row, 1, "Net savings = on-demand value − cost at commitment rates − unused commitment. Utilization is cost based: used commitment ÷ (used + unused).").font = _f(italic=True, color="6B7280", size=9)
    s.row += 2

    # ---- layout
    ws.column_dimensions["A"].width = 46
    for cidx in range(2, s.c_share + 1):
        ws.column_dimensions[get_column_letter(cidx)].width = 13
    ws.freeze_panes = ws.cell(4, 2)
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    # chart of totals by cloud, placed to the right of the tables
    ch = BarChart()
    ch.type, ch.grouping, ch.overlap = "col", "stacked", 100
    ch.title = "Monthly spend by cloud"
    ch.y_axis.numFmt = "$#,##0"
    data = Reference(ws, min_col=1, max_col=s.last_mc, min_row=c_first, max_row=c_tot - 1)
    cats = Reference(ws, min_col=s.first_mc, max_col=s.last_mc, min_row=c_first - 1)
    ch.add_data(data, from_rows=True, titles_from_data=True)
    ch.set_categories(cats)
    ch.height, ch.width = 7.5, 16
    ch.roundedCorners = False
    ch.legend.overlay = False
    ch.title.overlay = False
    ch.x_axis.delete = False
    ch.y_axis.delete = False
    ws.add_chart(ch, f"{get_column_letter(s.c_share + 2)}{max(4, chart_anchor_row)}")

    # ---- raw monthly data
    ds = wb.create_sheet("Monthly Data")
    cols = ["month", "cloud", "account_id", "account_name", "service", "region", "line_item_type"] + [c for c in m.columns if c.startswith("tag_")]
    raw = m.groupby(cols, dropna=False)[["cost", "on_demand_cost"]].sum().reset_index().sort_values(["month", "cost"], ascending=[True, False])
    heads = cols + ["cost", "on_demand_cost"]
    for i, h in enumerate(heads, 1):
        c = ds.cell(1, i, h)
        c.font, c.fill = _f(True, "FFFFFF"), HDR_FILL
    for r, rec in enumerate(raw.itertuples(index=False), 2):
        for i, v in enumerate(rec, 1):
            v = None if (isinstance(v, float) and v != v) else v
            c = ds.cell(r, i, round(v, 4) if isinstance(v, float) else v)
            c.font = _f()
            if heads[i - 1] in ("cost", "on_demand_cost"):
                c.number_format = MONEY
    for i, h in enumerate(heads, 1):
        ds.column_dimensions[get_column_letter(i)].width = 22 if h in ("service", "account_name", "line_item_type") else 14
    ds.freeze_panes = "A2"
    ds.auto_filter.ref = f"A1:{get_column_letter(len(heads))}{max(2, len(raw) + 1)}"

    # ---- unused resources (live scan)
    if unused:
        us = wb.create_sheet("Unused Resources")
        heads = ["Account", "Account ID", "Region", "Service", "Type", "Resource ID", "Name", "Reason", "Idle days", "Cost / month", "Cost source", "Action", "Suggested command"]
        for i, h in enumerate(heads, 1):
            c = us.cell(1, i, h)
            c.font, c.fill = _f(True, "FFFFFF"), HDR_FILL
        for r, u in enumerate(unused, 2):
            vals = [u.account_name, u.account_id, u.region, u.service, u.resource_type, u.resource_id, u.name, u.reason, u.idle_days,
                    u.monthly_cost, {"cur": "CUR (actual)", "estimate": "List-price estimate", "none": "-"}.get(u.cost_source, u.cost_source), u.action, u.command]
            for i, v in enumerate(vals, 1):
                c = us.cell(r, i, v)
                c.font = _f()
                if i == 10:
                    c.number_format = '$#,##0.00;($#,##0.00);"-"'
        n = len(unused) + 1
        us.cell(n + 1, 9, "Total").font = _f(True)
        c = us.cell(n + 1, 10, f"=SUMIFS(J2:J{n},L2:L{n},\"<>review\")")
        c.number_format, c.font = '$#,##0.00', _f(True)
        us.cell(n + 2, 1, "Total excludes 'review' items. Commands are suggestions; finAgent never deletes anything.").font = _f(italic=True, color="6B7280", size=9)
        for i, w in enumerate([18, 14, 12, 11, 14, 28, 22, 70, 9, 12, 16, 9, 80], 1):
            us.column_dimensions[get_column_letter(i)].width = w
        us.freeze_panes = "A2"
        us.auto_filter.ref = f"A1:{get_column_letter(len(heads))}{n}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
