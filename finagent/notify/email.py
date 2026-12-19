"""Email delivery via SES or SMTP. In dry-run mode emails are written to output_dir."""
from __future__ import annotations

import logging
import os
import re
import smtplib
import time
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)


def _plain(html: str) -> str:
    t = re.sub(r"<(style|script)[^>]*>.*?</\1>", "", html, flags=re.S)
    t = re.sub(r"<br\s*/?>|</(p|div|tr|h1|h2|li)>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n\n", t).strip()


def build_message(sender: str, to: list[str], subject: str, html: str,
                  images: Optional[dict[str, bytes]] = None, attachments: Optional[dict[str, bytes]] = None) -> MIMEMultipart:
    root = MIMEMultipart("mixed")
    root["Subject"], root["From"], root["To"] = subject, sender, ", ".join(to)
    related = MIMEMultipart("related")
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(_plain(html), "plain", "utf-8"))
    alt.attach(MIMEText(html, "html", "utf-8"))
    related.attach(alt)
    for cid, data in (images or {}).items():
        img = MIMEImage(data, "png")
        img.add_header("Content-ID", f"<{cid}>")
        img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
        related.attach(img)
    root.attach(related)
    for name, data in (attachments or {}).items():
        part = MIMEApplication(data)
        part.add_header("Content-Disposition", "attachment", filename=name)
        root.attach(part)
    return root


class Mailer:
    def __init__(self, cfg: dict, dry_run: bool = False):
        self.cfg = cfg["email"]
        self.aws_region = self.cfg.get("ses_region", "us-east-1")
        self.dry_run = dry_run or not self.cfg.get("enabled", False)   # email off -> files only
        self.out = Path(cfg.get("output_dir", "./out"))
        self.sent: list[str] = []

    def send(self, group: str, subject: str, html: str, images=None, attachments=None, slug: str = "email") -> bool:
        to = self.cfg["recipients"].get(group) or []
        msg = build_message(self.cfg["from"], to or ["(no recipients)"], subject, html, images, attachments)
        if self.dry_run or not to:
            self.out.mkdir(parents=True, exist_ok=True)
            (self.out / f"{slug}.eml").write_bytes(msg.as_bytes())
            page = html
            for cid in (images or {}):
                page = page.replace(f"cid:{cid}", f"{slug}_{cid}.png")
                (self.out / f"{slug}_{cid}.png").write_bytes(images[cid])
            (self.out / f"{slug}.html").write_text(page, encoding="utf-8")
            for name, data in (attachments or {}).items():
                (self.out / f"{slug}_{name}").write_bytes(data)
            log.info("dry-run: wrote %s/%s.html (%s)%s", self.out, slug, subject, "" if to else " - no recipients configured")
            self.sent.append(subject)
            return True
        for attempt in range(3):
            try:
                if self.cfg.get("provider", "ses") == "smtp":
                    s = self.cfg["smtp"]
                    with smtplib.SMTP(s["host"], int(s.get("port", 587)), timeout=30) as srv:
                        srv.starttls()
                        user, pw = os.environ.get(s.get("username_env", "")), os.environ.get(s.get("password_env", ""))
                        if user:
                            srv.login(user, pw or "")
                        srv.sendmail(self.cfg["from"], to, msg.as_string())
                else:
                    import boto3
                    boto3.client("ses", region_name=self.aws_region).send_raw_email(
                        Source=self.cfg["from"], Destinations=to, RawMessage={"Data": msg.as_bytes()})
                log.info("sent '%s' to %s", subject, to)
                self.sent.append(subject)
                return True
            except Exception as e:  # noqa: BLE001
                log.warning("send failed (attempt %d): %s", attempt + 1, e)
                time.sleep(2 ** attempt)
        log.error("giving up sending '%s'", subject)
        return False
