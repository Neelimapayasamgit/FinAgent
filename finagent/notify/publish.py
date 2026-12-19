"""Make report files reachable by a link for the Google Chat buttons (Chat webhooks can't attach files).

notify.publish options (first configured one wins):

  drive_folder: {path: "G:\\Shared drives\\FinOps\\finAgent", url: "https://drive.google.com/drive/folders/<id>"}
      Laptop + Google Drive for desktop: files are copied into the synced folder; the card links the folder.

Every run goes into its own sub-folder, <run date>_<weekly|monthly> (e.g. 2026-12-19_monthly), with
drive_folder, drive_api and s3 (notify.publish.subfolders: false keeps everything in one folder).
      No credentials needed.

  drive_api: {folder_id: "<shared-drive folder id>", credentials_env: GOOGLE_APPLICATION_CREDENTIALS}
      Kubernetes/servers: a Google service account uploads each file (Drive API v3) and the card links the file.
      Use a folder in a *Shared drive* and add the service account as Content manager
      (service accounts have no My Drive storage). Needs: pip install google-auth requests

  link_base_url: "https://intranet.example.com/finagent/out/"
      The out/ folder is already served somewhere; link = base + file name.

  s3: {bucket: ..., prefix: finagent/, public_base_url: ""}
      Upload to S3 (needs s3:PutObject); link = public_base_url + key, else a pre-signed URL
      (stops working when the signing credentials expire).

Google Drive does not render HTML pages in its viewer, so with a Drive backend a PDF copy of each
report is created too (notify.publish.pdf, default true) and the card's main button opens the PDF.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import shutil
import uuid
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

MIME = {".html": "text/html", ".pdf": "application/pdf", ".json": "application/json",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".csv": "text/csv"}


def backend(cfg: dict) -> str:
    pub = (cfg.get("notify") or {}).get("publish") or {}
    if (pub.get("drive_folder") or {}).get("path"):
        return "drive_folder"
    if (pub.get("drive_api") or {}).get("folder_id"):
        return "drive_api"
    if (pub.get("link_base_url") or "").strip():
        return "link_base_url"
    if (pub.get("s3") or {}).get("bucket"):
        return "s3"
    return "none"


def wants_pdf(cfg: dict) -> bool:
    pub = (cfg.get("notify") or {}).get("publish") or {}
    return backend(cfg) in ("drive_folder", "drive_api") and pub.get("pdf", True)


def report_folder(when, kind: str) -> str:
    """Sub-folder per report run, e.g. 2026-12-19_monthly / 2026-12-15_weekly (sorts by date)."""
    return f"{when:%Y-%m-%d}_{kind}"


def publish(cfg: dict, path: Optional[Path], dry_run: bool = False, subfolder: str = "") -> Optional[str]:
    """Publish one file. With subfolder, it goes into <target>/<subfolder>/ (created when missing).
    drive_folder returns the sub-folder's link only if it can't be known (the configured folder url is returned)."""
    if path is None:
        return None
    path = Path(path)
    pub = (cfg.get("notify") or {}).get("publish") or {}
    kind = backend(cfg)
    try:
        if kind == "drive_folder":
            df = pub["drive_folder"]
            dest = Path(df["path"]) / subfolder if subfolder else Path(df["path"])
            if not dry_run:
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest / path.name)
                log.info("copied %s to Google Drive folder %s", path.name, dest)
            return df.get("url") or None
        if kind == "drive_api":
            return None if dry_run else _drive_upload(pub["drive_api"], path, subfolder)
        if kind == "link_base_url":
            return pub["link_base_url"].rstrip("/") + "/" + path.name
        if kind == "s3" and not dry_run:
            return _s3_upload(cfg, pub["s3"], path, subfolder)
    except Exception as e:  # noqa: BLE001
        log.warning("could not publish %s via %s: %s", path.name, kind, e)
    return None


_FOLDER = "application/vnd.google-apps.folder"
_folder_ids: dict = {}


def _drive_subfolder(s, parent: str, name: str) -> str:
    """Find or create folder <name> under <parent> (Shared drives supported); cached per run."""
    key = (parent, name)
    if key in _folder_ids:
        return _folder_ids[key]
    q = f"name = '{name}' and '{parent}' in parents and mimeType = '{_FOLDER}' and trashed = false"
    r = s.get("https://www.googleapis.com/drive/v3/files", params={"q": q, "fields": "files(id)", "supportsAllDrives": "true",
              "includeItemsFromAllDrives": "true", "corpora": "allDrives"}, timeout=60)
    r.raise_for_status()
    files = r.json().get("files") or []
    if files:
        fid = files[0]["id"]
    else:
        r = s.post("https://www.googleapis.com/drive/v3/files?supportsAllDrives=true&fields=id",
                   json={"name": name, "mimeType": _FOLDER, "parents": [parent]}, timeout=60)
        r.raise_for_status()
        fid = r.json()["id"]
        log.info("created Google Drive folder %s", name)
    _folder_ids[key] = fid
    return fid


def _drive_upload(conf: dict, path: Path, subfolder: str = "") -> Optional[str]:
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    cred_file = os.environ.get(conf.get("credentials_env", "GOOGLE_APPLICATION_CREDENTIALS"), "")
    if not cred_file or not Path(cred_file).exists():
        raise RuntimeError(f"service-account JSON not found (env {conf.get('credentials_env', 'GOOGLE_APPLICATION_CREDENTIALS')})")
    creds = service_account.Credentials.from_service_account_file(cred_file, scopes=["https://www.googleapis.com/auth/drive"])
    s = AuthorizedSession(creds)
    mime = MIME.get(path.suffix, mimetypes.guess_type(path.name)[0] or "application/octet-stream")
    parent = _drive_subfolder(s, conf["folder_id"], subfolder) if subfolder else conf["folder_id"]
    meta = {"name": path.name, "parents": [parent]}
    b = uuid.uuid4().hex
    body = (f"--{b}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{b}\r\nContent-Type: {mime}\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{b}--\r\n".encode()
    r = s.post("https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&supportsAllDrives=true&fields=id,webViewLink",
               data=body, headers={"Content-Type": f"multipart/related; boundary={b}"}, timeout=120)
    r.raise_for_status()
    link = r.json().get("webViewLink")
    log.info("uploaded %s to Google Drive: %s", path.name, link)
    return link


def _s3_upload(cfg: dict, s3: dict, path: Path, subfolder: str = "") -> Optional[str]:
    import boto3
    c = boto3.client("s3", region_name=cfg["aws"].get("region", "us-east-1"))
    key = (s3.get("prefix") or "finagent/").rstrip("/") + "/" + (subfolder + "/" if subfolder else "") + path.name
    c.upload_file(str(path), s3["bucket"], key, ExtraArgs={"ContentType": MIME.get(path.suffix, "application/octet-stream")})
    if s3.get("public_base_url"):
        return s3["public_base_url"].rstrip("/") + "/" + key
    return c.generate_presigned_url("get_object", Params={"Bucket": s3["bucket"], "Key": key},
                                    ExpiresIn=int(min(168, float(s3.get("presign_hours", 168))) * 3600))
