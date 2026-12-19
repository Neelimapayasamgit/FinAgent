"""Weekly leadership page, Google Chat cards/posting, publishing links, email switch, job lists."""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.test_agent import cfg  # noqa: E402,F401  (session fixture: sample CUR)
from finagent.config import DEFAULTS, _merge  # noqa: E402
from finagent.jobs import Agent  # noqa: E402
from finagent.notify.google_chat import GoogleChat, monthly_card, weekly_card  # noqa: E402
from finagent.notify.publish import publish  # noqa: E402


@pytest.fixture(scope="module")
def weekly(cfg):  # noqa: F811
    from finagent.reporting.weekly_leadership import build_weekly_snapshot
    a = Agent(cfg, asof=date(2026, 12, 14), dry_run=True, lookback_months=1)
    return a, json.loads(json.dumps(build_weekly_snapshot(a), default=str))


def test_weekly_page_is_self_contained(weekly):
    from finagent.reporting.weekly_leadership import render_weekly_html
    _, snap = weekly
    assert snap["meta"]["week_start"] == "2026-12-07"
    assert len(snap["daily"]) == 28
    html = render_weekly_html(snap)
    for s in ("Weekly Cloud Cost Report", "What needs attention", "Daily spend, last 4 weeks", "Spend by account", "Savings Plans &amp; Reserved Instances", "Top recommendations"):
        assert s in html
    assert "<script src" not in html and "<link" not in html


def test_weekly_card_shape(weekly):
    _, snap = weekly
    card = weekly_card(snap, {"Open weekly report": "https://intranet/x.html", "Monthly dashboard": None})
    c = card["cardsV2"][0]["card"]
    assert card["text"] and c["header"]["title"].endswith("Weekly cloud cost report")
    assert [s.get("header") for s in c["sections"]][:2] == ["Key numbers", "What needs attention"]
    btns = c["sections"][-1]["widgets"][0]["buttonList"]["buttons"]
    assert [b["text"] for b in btns] == ["Open weekly report"]          # None links are dropped
    json.dumps(card)                                                       # serializable


def test_chat_posts_with_thread_key(monkeypatch, tmp_path):
    sent = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=30):
        sent["url"], sent["body"], sent["ct"] = req.full_url, json.loads(req.data), req.headers["Content-type"]
        return Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setenv("FINAGENT_GCHAT_WEBHOOK", "https://chat.googleapis.com/v1/spaces/AAA/messages?key=k&token=t")
    cfg = _merge(DEFAULTS, {"notify": {"google_chat": {"enabled": True}}, "output_dir": str(tmp_path)})
    assert GoogleChat(cfg).post({"text": "hi"}, thread_key="finagent-weekly-2026", slug="t")
    assert "threadKey=finagent-weekly-2026" in sent["url"] and "messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD" in sent["url"]
    assert sent["body"] == {"text": "hi"} and sent["ct"].startswith("application/json")


def test_chat_disabled_or_dry_run_writes_card(tmp_path, monkeypatch):
    monkeypatch.setenv("FINAGENT_GCHAT_WEBHOOK", "https://x")
    cfg = _merge(DEFAULTS, {"notify": {"google_chat": {"enabled": True}}, "output_dir": str(tmp_path)})
    assert not GoogleChat(cfg, dry_run=True).post({"text": "x"}, slug="w")
    assert (tmp_path / "w_googlechat.json").exists()


def test_publish_link_base_url(tmp_path):
    cfg = _merge(DEFAULTS, {"notify": {"publish": {"link_base_url": "https://intranet/finagent/out/"}}})
    assert publish(cfg, tmp_path / "finops_weekly_20261207.html") == "https://intranet/finagent/out/finops_weekly_20261207.html"
    assert publish(_merge(DEFAULTS, {}), tmp_path / "a.html") is None


def test_email_disabled_never_sends(tmp_path):
    from finagent.notify.email import Mailer
    cfg = _merge(DEFAULTS, {"email": {"enabled": False, "recipients": {"weekly": ["a@b.c"]}}, "output_dir": str(tmp_path)})
    m = Mailer(cfg, dry_run=False)
    assert m.dry_run is True
    m.send("weekly", "s", "<p>x</p>", slug="e")
    assert (tmp_path / "e.html").exists()


def test_monthly_card_from_dashboard_snapshot(cfg):  # noqa: F811
    from finagent.reporting.dashboard import build_snapshot
    a = Agent(cfg, asof=date(2026, 12, 14), dry_run=True, lookback_months=6)
    snap = json.loads(json.dumps(build_snapshot(a), default=str))
    card = monthly_card(snap, {"Open dashboard": "https://intranet/d.html", "6-month Excel": "https://intranet/h.xlsx"})
    assert card["cardsV2"][0]["card"]["header"]["subtitle"].startswith("November 2026")


def test_comma_job_list_validation(capsys):
    from finagent.main import main
    assert main(["--config", "config.sample-data.yaml", "run", "--job", "history,bogus", "--dry-run"]) == 2
    assert "unknown job" in capsys.readouterr().out


def test_drive_folder_copies_and_links_folder(tmp_path):
    f = tmp_path / "finops_weekly_20261207.html"
    f.write_text("<html></html>")
    dest = tmp_path / "GDrive" / "finAgent reports"
    cfg = _merge(DEFAULTS, {"notify": {"publish": {"drive_folder": {"path": str(dest), "url": "https://drive.google.com/drive/folders/abc"}}}})
    assert publish(cfg, f) == "https://drive.google.com/drive/folders/abc"
    assert (dest / f.name).exists()
    # per-run sub-folder
    assert publish(cfg, f, subfolder="2026-12-19_monthly") == "https://drive.google.com/drive/folders/abc"
    assert (dest / "2026-12-19_monthly" / f.name).exists()


def test_dashboard_run_publishes_into_dated_subfolder(tmp_path, monkeypatch):
    import copy
    from datetime import date
    from finagent.config import load_config
    from finagent.jobs import Agent
    import finagent.notify.publish as pubmod
    monkeypatch.setattr(pubmod, "wants_pdf", lambda cfg: False)
    cfg = copy.deepcopy(load_config("config.sample-data.yaml"))
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["notify"]["publish"]["drive_folder"] = {"path": str(tmp_path / "drive"), "url": "https://drive.google.com/drive/folders/abc"}
    a = Agent(cfg, asof=date(2026, 12, 14), dry_run=False, lookback_months=2)
    html = tmp_path / "finops_weekly_x.html"; html.write_text("<html></html>")
    links = a._publish_report(html, "weekly report")
    assert links == {"Open in Google Drive": "https://drive.google.com/drive/folders/abc"}
    assert (tmp_path / "drive" / "2026-12-14_weekly" / html.name).exists()


def test_drive_api_upload_multipart(tmp_path, monkeypatch):
    import types
    f = tmp_path / "finops_weekly_20261207.pdf"
    f.write_bytes(b"%PDF-1.4 test")
    key = tmp_path / "sa.json"
    key.write_text("{}")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))
    calls = {}

    class Sess:
        def __init__(self, creds): pass
        def get(self, url, params, timeout):
            calls["query"] = params["q"]
            return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"files": []})

        def post(self, url, data=None, headers=None, timeout=None, json=None):
            if json is not None:            # folder create
                calls["folder"] = json
                return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"id": "SUB1"})
            calls.update(url=url, data=data, headers=headers)
            return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"id": "1", "webViewLink": "https://drive.google.com/file/d/1/view"})

    sa = types.SimpleNamespace(Credentials=types.SimpleNamespace(from_service_account_file=lambda p, scopes: object()))
    monkeypatch.setitem(sys.modules, "google.oauth2.service_account", sa)
    monkeypatch.setitem(sys.modules, "google.oauth2", types.SimpleNamespace(service_account=sa))
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", types.SimpleNamespace(AuthorizedSession=Sess))
    cfg = _merge(DEFAULTS, {"notify": {"publish": {"drive_api": {"folder_id": "FOLDER123"}}}})
    assert publish(cfg, f) == "https://drive.google.com/file/d/1/view"
    assert "uploadType=multipart" in calls["url"] and "supportsAllDrives=true" in calls["url"]
    assert b'"parents": ["FOLDER123"]' in calls["data"] and b"application/pdf" in calls["data"] and b"%PDF-1.4 test" in calls["data"]
    # dated sub-folder is found-or-created under the configured folder
    assert publish(cfg, f, subfolder="2026-12-14_weekly") == "https://drive.google.com/file/d/1/view"
    assert calls["folder"] == {"name": "2026-12-14_weekly", "mimeType": "application/vnd.google-apps.folder", "parents": ["FOLDER123"]}
    assert b'"parents": ["SUB1"]' in calls["data"]


def test_pdf_export_with_local_browser(tmp_path, weekly):
    from finagent.reporting.pdf import find_browser, html_to_pdf
    from finagent.reporting.weekly_leadership import render_weekly_html
    if not find_browser():
        pytest.skip("no Chromium browser available")
    h = tmp_path / "w.html"
    h.write_text(render_weekly_html(weekly[1]), encoding="utf-8")
    pdf = html_to_pdf(h)
    assert pdf and pdf.read_bytes()[:4] == b"%PDF" and pdf.stat().st_size > 20000
