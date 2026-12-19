"""HTML -> PDF with a locally installed Chromium browser (Edge or Chrome) in headless mode.

Google Drive previews PDFs but not HTML pages, so reports published to Drive get a PDF copy.
No extra Python packages: uses Microsoft Edge (always present on Windows) or Chrome/Chromium.
Set FINAGENT_BROWSER to a browser executable to override the search.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]


def find_browser() -> Optional[str]:
    env = os.environ.get("FINAGENT_BROWSER")
    if env and Path(env).exists():
        return env
    for c in CANDIDATES:
        if Path(c).exists():
            return c
    for name in ("msedge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    return None


def html_to_pdf(html: Path, pdf: Optional[Path] = None, timeout: int = 120) -> Optional[Path]:
    browser = find_browser()
    if not browser:
        log.info("no Edge/Chrome found: skipping PDF for %s (set FINAGENT_BROWSER to enable)", html.name)
        return None
    pdf = pdf or html.with_suffix(".pdf")
    cmd = [browser, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-pdf-header-footer", "--hide-scrollbars",
           f"--print-to-pdf={pdf.resolve()}", html.resolve().as_uri()]
    try:
        subprocess.run(cmd, check=True, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        log.warning("PDF export failed for %s: %s", html.name, e)
        return None
    if pdf.exists() and pdf.stat().st_size > 0:
        log.info("wrote %s", pdf)
        return pdf
    return None
