"""Incremental monthly aggregate store.

Each billing period is reduced once to a small daily aggregate (date x account x
service x region x usage type x line type x tags) and saved with a signature of
the CUR files it came from (S3 key + ETag of each file, plus the config that
shapes the aggregate). On later runs:

  * signature unchanged  -> the saved aggregate is reused, nothing is downloaded
  * signature changed    -> AWS restated that month (late credits, refunds, the
                            current month refreshing) -> only that month is rebuilt
  * month not stored yet -> built once, then reused

So a 6-month history run normally downloads only the current and previous
month. Raw CUR files of older months are pruned from the local cache once their
aggregate is saved.

Backends: `local` (a folder; on Kubernetes put it on the PVC) or `s3`
(bucket/prefix, for stateless pods).
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1


def signature(files, cfg: dict) -> str:
    parts = sorted(f"{f.key}|{f.etag}" for f in files)
    shape = json.dumps({"v": SCHEMA_VERSION, "tags": cfg["aws"].get("tag_keys", []),
                        "names": cfg["aws"].get("account_names", {})}, sort_keys=True)
    return hashlib.sha1(("\n".join(parts) + shape).encode()).hexdigest()


class MonthlyStore:
    def __init__(self, cfg: dict, cloud: str = "aws"):
        hs = cfg.get("history_store", {}) or {}
        self.backend = hs.get("backend", "local")
        self.cloud = cloud
        self.dir = Path(hs.get("path", "./cache/aggregates"))
        self.bucket = hs.get("s3_bucket", "")
        self.prefix = (hs.get("s3_prefix", "finagent/aggregates/") or "").rstrip("/") + "/"
        self.region = cfg["aws"].get("region", "us-east-1")
        self._s3 = None
        if self.backend == "local":
            self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def s3(self):
        if self._s3 is None:
            import boto3
            self._s3 = boto3.client("s3", region_name=self.region)
        return self._s3

    def _name(self, period: str, ext: str) -> str:
        return f"{self.cloud}_{period}.{ext}"

    def _read(self, name: str) -> Optional[bytes]:
        try:
            if self.backend == "s3":
                return self.s3.get_object(Bucket=self.bucket, Key=self.prefix + name)["Body"].read()
            p = self.dir / name
            return p.read_bytes() if p.exists() else None
        except Exception:  # noqa: BLE001 - missing object
            return None

    def _write(self, name: str, data: bytes) -> None:
        if self.backend == "s3":
            self.s3.put_object(Bucket=self.bucket, Key=self.prefix + name, Body=data)
        else:
            tmp = self.dir / (name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(self.dir / name)

    def meta(self, period: str) -> Optional[dict]:
        b = self._read(self._name(period, "json"))
        return json.loads(b) if b else None

    def get(self, period: str, sig: str) -> Optional[pd.DataFrame]:
        m = self.meta(period)
        if not m or m.get("signature") != sig:
            return None
        b = self._read(self._name(period, "parquet"))
        if b is None:
            return None
        df = pd.read_parquet(io.BytesIO(b))
        log.info("history: reused saved aggregate for %s (%d rows, $%.2f)", period, len(df), m.get("total_cost", 0))
        return df

    def put(self, period: str, sig: str, df: pd.DataFrame, files: int) -> None:
        buf = io.BytesIO()
        df.to_parquet(buf, index=False)
        self._write(self._name(period, "parquet"), buf.getvalue())
        self._write(self._name(period, "json"), json.dumps({
            "period": period, "signature": sig, "rows": len(df), "source_files": files,
            "total_cost": round(float(df["cost"].sum()), 2) if not df.empty else 0.0,
            "saved_at": datetime.now(timezone.utc).isoformat(), "schema": SCHEMA_VERSION}, indent=2).encode())
        log.info("history: saved aggregate for %s (%d rows)", period, len(df))

    # ---- per-month resource inventory (for "resource changes" month vs month)
    def get_inventory(self, period: str, sig: str) -> Optional[pd.DataFrame]:
        from finagent.analysis.resource_changes import INVENTORY_SCHEMA
        b = self._read(self._name(period, "inventory.json"))
        if not b:
            return None
        meta = json.loads(b)
        if meta.get("signature") != sig or meta.get("schema") != INVENTORY_SCHEMA:
            return None
        d = self._read(self._name(period, "inventory.parquet"))
        return pd.read_parquet(io.BytesIO(d)) if d else None

    def put_inventory(self, period: str, sig: str, df: pd.DataFrame) -> None:
        buf = io.BytesIO()
        df.to_parquet(buf, index=False)
        self._write(self._name(period, "inventory.parquet"), buf.getvalue())
        from finagent.analysis.resource_changes import INVENTORY_SCHEMA
        self._write(self._name(period, "inventory.json"), json.dumps({"period": period, "signature": sig, "schema": INVENTORY_SCHEMA, "resources": len(df),
                                                                      "saved_at": datetime.now(timezone.utc).isoformat()}).encode())
        log.info("history: saved resource inventory for %s (%d resources)", period, len(df))

    def list(self) -> list[dict]:
        out = []
        if self.backend == "s3":
            pg = self.s3.get_paginator("list_objects_v2")
            for page in pg.paginate(Bucket=self.bucket, Prefix=self.prefix + f"{self.cloud}_"):
                for o in page.get("Contents", []):
                    if o["Key"].endswith(".json") and not o["Key"].endswith(".inventory.json"):
                        m = self._read(o["Key"][len(self.prefix):])
                        if m:
                            out.append(json.loads(m))
        else:
            for p in sorted(self.dir.glob(f"{self.cloud}_*.json")):
                if p.name.endswith(".inventory.json"):
                    continue
                out.append(json.loads(p.read_text()))
        return sorted(out, key=lambda m: m["period"])
