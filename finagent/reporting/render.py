"""Render HTML emails with Jinja2."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES = Path(__file__).parent / "templates"


def money(v: Any, decimals: int = 0) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "–"
    sign = "-" if v < 0 else ""
    return f"{sign}${abs(v):,.{decimals}f}"


def pct(v: Any, signed: bool = False) -> str:
    if v is None:
        return "–"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "–"
    if v != v:
        return "–"
    return f"{v:+.1f}%" if signed else f"{v:.1f}%"


def dfmt(v: Any, fmt: str = "%d %b %Y") -> str:
    if isinstance(v, (date, datetime)):
        return v.strftime(fmt)
    return str(v or "–")


_env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html", "j2"]))
_env.filters.update(money=money, pct=pct, dfmt=dfmt)


def render(template: str, **ctx) -> str:
    return _env.get_template(template).render(**ctx)
