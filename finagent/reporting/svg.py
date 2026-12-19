"""Tiny dependency-free SVG chart helpers for the leadership dashboard.

Charts are inline SVG so the HTML file is fully self-contained (no CDN, works
offline, in email attachments and on locked-down Kubernetes clusters). Every
mark carries a data-tip attribute; the page's small script turns it into a
hover tooltip. Colors are CSS variables defined by the page (light + dark).
"""
from __future__ import annotations

from html import escape
from typing import Optional


def _money(v: float) -> str:
    a = abs(v)
    if a >= 1e6:
        s = f"${a/1e6:.2f}M"
    elif a >= 1e4:
        s = f"${a/1e3:.0f}k"
    elif a >= 1e3:
        s = f"${a/1e3:.1f}k"
    else:
        s = f"${a:,.0f}"
    return ("-" if v < 0 else "") + s


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    import math
    e = 10 ** math.floor(math.log10(v))
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if m * e >= v:
            return m * e
    return 10 * e


def column_chart(labels: list[str], values: list[float], *, width: int = 640, height: int = 220,
                 color_var: str = "--series-1", fmt=_money, tip_prefix: str = "", highlight_last: bool = False) -> str:
    """Vertical columns, rounded data-end, value label on the last bar only."""
    if not values:
        return ""
    pad_l, pad_r, pad_t, pad_b = 52, 8, 14, 26
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    top = _nice_max(max(max(values), 0))
    n = len(values)
    slot = w / n
    bw = min(46, slot * 0.56)
    out = [f'<svg viewBox="0 0 {width} {height}" class="chart" role="img" aria-label="{escape(tip_prefix or "chart")}">']
    for i in range(5):
        y = pad_t + h - h * i / 4
        out.append(f'<line x1="{pad_l}" x2="{width - pad_r}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/>')
        out.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" class="tick" text-anchor="end">{escape(fmt(top * i / 4))}</text>')
    for i, (lab, v) in enumerate(zip(labels, values)):
        x = pad_l + slot * i + (slot - bw) / 2
        bh = max(0.0, h * v / top)
        y = pad_t + h - bh
        r = min(4, bh / 2, bw / 2)
        fill = f"var({color_var})"
        op = "1" if (not highlight_last or i == n - 1) else "0.55"
        # rounded top, square base anchored to the baseline
        path = (f"M{x:.1f},{pad_t + h:.1f} L{x:.1f},{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
                f"L{x + bw - r:.1f},{y:.1f} Q{x + bw:.1f},{y:.1f} {x + bw:.1f},{y + r:.1f} L{x + bw:.1f},{pad_t + h:.1f} Z")
        out.append(f'<path d="{path}" fill="{fill}" fill-opacity="{op}" class="mark" data-tip="{escape(f"{lab}: {fmt(v)}")}"/>')
        out.append(f'<text x="{x + bw / 2:.1f}" y="{height - 8}" class="tick" text-anchor="middle">{escape(lab)}</text>')
        if i == n - 1:
            out.append(f'<text x="{x + bw / 2:.1f}" y="{y - 5:.1f}" class="vlabel" text-anchor="middle">{escape(fmt(v))}</text>')
    out.append("</svg>")
    return "".join(out)


def line_chart(labels: list[str], values: list[Optional[float]], *, width: int = 640, height: int = 200, ymin: float = 0, ymax: float = 100,
               target: Optional[float] = None, target_label: str = "", fmt=lambda v: f"{v:.0f}%", color_var: str = "--series-1", name: str = "") -> str:
    pts = [(i, v) for i, v in enumerate(values) if v is not None]
    if not pts:
        return ""
    pad_l, pad_r, pad_t, pad_b = 52, 54, 14, 26
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    n = len(values)
    X = lambda i: pad_l + (w * i / (n - 1) if n > 1 else w / 2)  # noqa: E731
    Y = lambda v: pad_t + h - h * (max(ymin, min(ymax, v)) - ymin) / (ymax - ymin)  # noqa: E731
    out = [f'<svg viewBox="0 0 {width} {height}" class="chart" role="img" aria-label="{escape(name)}">']
    for i in range(5):
        val = ymin + (ymax - ymin) * i / 4
        out.append(f'<line x1="{pad_l}" x2="{width - pad_r}" y1="{Y(val):.1f}" y2="{Y(val):.1f}" class="grid"/>')
        out.append(f'<text x="{pad_l - 8}" y="{Y(val) + 4:.1f}" class="tick" text-anchor="end">{escape(fmt(val))}</text>')
    if target is not None:
        out.append(f'<line x1="{pad_l}" x2="{width - pad_r}" y1="{Y(target):.1f}" y2="{Y(target):.1f}" class="target"/>')
        out.append(f'<text x="{width - pad_r + 4}" y="{Y(target) + 4:.1f}" class="tick">{escape(target_label)}</text>')
    for i, lab in enumerate(labels):
        out.append(f'<text x="{X(i):.1f}" y="{height - 8}" class="tick" text-anchor="middle">{escape(lab)}</text>')
    d = " ".join(("M" if k == 0 else "L") + f"{X(i):.1f},{Y(v):.1f}" for k, (i, v) in enumerate(pts))
    out.append(f'<path d="{d}" fill="none" stroke="var({color_var})" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
    for i, v in pts:
        out.append(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="4.5" fill="var({color_var})" stroke="var(--surface-1)" stroke-width="2" class="mark" data-tip="{escape(f"{labels[i]}: {fmt(v)}")}"/>')
    li, lv = pts[-1]
    out.append(f'<text x="{X(li) + 8:.1f}" y="{Y(lv) - 8:.1f}" class="vlabel">{escape(fmt(lv))}</text>')
    out.append("</svg>")
    return "".join(out)


def meter(pct: Optional[float], *, warn: float = 90, crit: float = 80, width: int = 150) -> str:
    """Horizontal 0-100% meter with threshold ticks; status color + the number as text."""
    if pct is None:
        return '<span class="muted">n/a</span>'
    p = max(0.0, min(100.0, pct))
    status = "critical" if pct < crit else ("warning" if pct < warn else "good")
    return (f'<span class="meter" data-tip="{pct:.1f}% utilized (warning below {warn:.0f}%, critical below {crit:.0f}%)">'
            f'<svg viewBox="0 0 {width} 10" width="{width}" height="10" aria-hidden="true">'
            f'<rect x="0" y="2" width="{width}" height="6" rx="3" class="track"/>'
            f'<rect x="0" y="2" width="{width * p / 100:.1f}" height="6" rx="3" fill="var(--status-{status})"/>'
            f'<line x1="{width * crit / 100:.1f}" x2="{width * crit / 100:.1f}" y1="0" y2="10" class="tickmark"/>'
            f'<line x1="{width * warn / 100:.1f}" x2="{width * warn / 100:.1f}" y1="0" y2="10" class="tickmark"/>'
            f'</svg><b>{pct:.1f}%</b></span>')


def hbars(rows: list[tuple[str, float, str]], *, width: int = 640, fmt=_money, color_var: str = "--series-1", target: Optional[float] = None, max_value: Optional[float] = None) -> str:
    """Ranked horizontal bars: rows = [(label, value, tooltip)]."""
    if not rows:
        return ""
    lab_w, pad_r, row_h = 190, 70, 26
    height = row_h * len(rows) + 6
    top = max_value or _nice_max(max(v for _, v, _ in rows))
    w = width - lab_w - pad_r
    # fixed pixel size (no up-scaling of text when there are only a few rows)
    out = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" class="chart hb" role="img">']
    for i, (lab, v, tip) in enumerate(rows):
        y = 3 + i * row_h
        bw = max(0.0, w * v / top)
        r = min(4, bw / 2)
        out.append(f'<text x="{lab_w - 10}" y="{y + 15}" class="rowlabel" text-anchor="end">{escape(lab[:30])}</text>')
        path = (f"M{lab_w},{y + 4} L{lab_w + bw - r:.1f},{y + 4} Q{lab_w + bw:.1f},{y + 4} {lab_w + bw:.1f},{y + 4 + r:.1f} "
                f"L{lab_w + bw:.1f},{y + 18 - r:.1f} Q{lab_w + bw:.1f},{y + 18} {lab_w + bw - r:.1f},{y + 18} L{lab_w},{y + 18} Z")
        out.append(f'<path d="{path}" fill="var({color_var})" class="mark" data-tip="{escape(tip)}"/>')
        out.append(f'<text x="{lab_w + bw + 6:.1f}" y="{y + 15}" class="vlabel">{escape(fmt(v))}</text>')
    if target is not None:
        x = lab_w + w * target / top
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="0" y2="{height}" class="target"/>')
    out.append("</svg>")
    return "".join(out)
