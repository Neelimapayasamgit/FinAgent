"""Alert dedup state. In Kubernetes use `sqlite` on a PersistentVolume, or `s3`
(a JSON object in a bucket) when pods are stateless. `dynamodb` also supported."""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AlertState:
    def last_sent(self, key: str) -> Optional[datetime]:
        raise NotImplementedError

    def mark_sent(self, key: str, payload: dict) -> None:
        raise NotImplementedError

    def should_send(self, key: str, cooldown_days: int) -> bool:
        last = self.last_sent(key)
        return last is None or (_now() - last) >= timedelta(days=cooldown_days) - timedelta(hours=1)

    def flush(self) -> None:
        pass


class SqliteState(AlertState):
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, sent_at TEXT, payload TEXT)")

    def last_sent(self, key):
        r = self.db.execute("SELECT sent_at FROM alerts WHERE key=?", (key,)).fetchone()
        return datetime.fromisoformat(r[0]) if r else None

    def mark_sent(self, key, payload):
        self.db.execute("INSERT OR REPLACE INTO alerts VALUES (?,?,?)", (key, _now().isoformat(), json.dumps(payload, default=str)))
        self.db.commit()


class S3State(AlertState):
    def __init__(self, bucket: str, key: str, region: str):
        import boto3
        self.s3 = boto3.client("s3", region_name=region)
        self.bucket, self.key = bucket, key
        try:
            self.data = json.loads(self.s3.get_object(Bucket=bucket, Key=key)["Body"].read())
        except Exception:  # noqa: BLE001 - first run
            self.data = {}
        self.dirty = False

    def last_sent(self, key):
        v = self.data.get(key)
        return datetime.fromisoformat(v["sent_at"]) if v else None

    def mark_sent(self, key, payload):
        self.data[key] = {"sent_at": _now().isoformat()}
        self.dirty = True

    def flush(self):
        if self.dirty:
            self.s3.put_object(Bucket=self.bucket, Key=self.key, Body=json.dumps(self.data).encode(), ContentType="application/json")


class DynamoState(AlertState):
    def __init__(self, table: str, region: str):
        import boto3
        self.t = boto3.resource("dynamodb", region_name=region).Table(table)

    def last_sent(self, key):
        it = self.t.get_item(Key={"pk": key}).get("Item")
        return datetime.fromisoformat(it["sent_at"]) if it else None

    def mark_sent(self, key, payload):
        self.t.put_item(Item={"pk": key, "sent_at": _now().isoformat()})


class MemoryState(AlertState):
    def __init__(self):
        self.data: dict[str, datetime] = {}

    def last_sent(self, key):
        return self.data.get(key)

    def mark_sent(self, key, payload):
        self.data[key] = _now()


def make_state(cfg: dict) -> AlertState:
    s = cfg["state"]
    b = s.get("backend", "sqlite")
    if b == "s3":
        return S3State(s["s3_bucket"], s.get("s3_key", "finagent/state.json"), cfg["aws"]["region"])
    if b == "dynamodb":
        return DynamoState(s["dynamodb_table"], cfg["aws"]["region"])
    if b == "memory":
        return MemoryState()
    return SqliteState(s.get("sqlite_path", "./state/finagent.db"))
