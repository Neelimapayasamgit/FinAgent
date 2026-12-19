"""GCP detailed billing export reader (BigQuery export copied to S3 / local as Parquet or JSONL).

Disabled until `gcp.enabled: true`. Produces the same unified daily table as AWS,
plus CUD utilization per region estimated from the export:
    utilization = |CUD credits| / commitment fees
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from finagent.models import Commitment

log = logging.getLogger(__name__)


class GcpBilling:
    def __init__(self, cfg: dict, start: date, end: date, cache_dir: str = "./cache/gcp"):
        self.cfg = cfg["gcp"]
        self.start, self.end = start, end
        self.con = duckdb.connect()
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.loaded = False
        self._load()

    def _paths(self) -> list[str]:
        exts = (".parquet", ".json", ".jsonl", ".json.gz", ".jsonl.gz")
        if self.cfg.get("source") == "local":
            return [str(p) for p in Path(self.cfg["local_path"]).rglob("*") if p.is_file() and str(p).endswith(exts)]
        import boto3
        s3 = boto3.client("s3")
        out = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=self.cfg["bucket"], Prefix=self.cfg.get("prefix", "")):
            for o in page.get("Contents", []):
                if o["Key"].endswith(exts):
                    dest = self.cache / (o["ETag"].strip('"') + "_" + Path(o["Key"]).name)
                    if not dest.exists():
                        s3.download_file(self.cfg["bucket"], o["Key"], str(dest))
                    out.append(str(dest))
        return out

    def _load(self) -> None:
        paths = self._paths()
        if not paths:
            log.warning("no GCP billing files found")
            return
        pq = [p for p in paths if p.endswith(".parquet")]
        js = [p for p in paths if not p.endswith(".parquet")]
        parts = []
        if pq:
            parts.append(f"SELECT * FROM read_parquet({pq!r}, union_by_name=true)")
        if js:
            parts.append(f"SELECT * FROM read_json_auto({js!r}, union_by_name=true)")
        self.con.execute("CREATE TABLE gcp_raw AS " + " UNION ALL BY NAME ".join(parts))
        self.con.execute("""
            CREATE TABLE gcp AS SELECT
              CAST(usage_start_time AS TIMESTAMP) AS ts,
              project.id AS project_id, COALESCE(project.name, project.id) AS project_name,
              service.description AS service, sku.description AS sku,
              COALESCE(location.region, location.location, 'global') AS region,
              CAST(cost AS DOUBLE) AS cost,
              COALESCE(list_sum(list_transform(credits, x -> CAST(x.amount AS DOUBLE))), 0) AS credits,
              COALESCE(list_sum(list_transform(list_filter(credits, x -> x.type LIKE 'COMMITTED_USAGE_DISCOUNT%'), x -> CAST(x.amount AS DOUBLE))), 0) AS cud_credits,
              labels
            FROM gcp_raw
            WHERE CAST(usage_start_time AS DATE) BETWEEN ? AND ?
        """, [self.start, self.end])
        self.loaded = True

    def daily(self) -> pd.DataFrame:
        if not self.loaded:
            return pd.DataFrame()
        return self.con.execute("""
            SELECT CAST(ts AS DATE) AS date, 'gcp' AS cloud, project_id AS account_id, any_value(project_name) AS account_name,
                   service, region, sku AS usage_type,
                   CASE WHEN cud_credits <> 0 THEN 'DiscountedUsage' WHEN sku LIKE 'Commitment%' THEN 'RIFee' ELSE 'Usage' END AS line_item_type,
                   sum(cost + credits) AS cost, sum(cost) AS unblended_cost,
                   sum(CASE WHEN sku NOT LIKE 'Commitment%' THEN cost ELSE 0 END) AS on_demand_cost
            FROM gcp GROUP BY ALL
        """).df()

    def cud_commitments(self, win_start: date, win_end: date) -> list[Commitment]:
        """Per project+region CUD utilization from billing data. Expiry dates need the Compute API
        (regionCommitments.aggregatedList) - add in gcp/commitments.py when GCP credentials are available."""
        if not self.loaded:
            return []
        df = self.con.execute("""
            SELECT project_id, any_value(project_name) pn, region,
                   sum(CASE WHEN sku LIKE 'Commitment%' THEN cost ELSE 0 END) AS fees,
                   -sum(cud_credits) AS applied
            FROM gcp WHERE CAST(ts AS DATE) BETWEEN ? AND ? GROUP BY 1,3 HAVING fees > 0
        """, [win_start, win_end]).df()
        out = []
        for r in df.to_dict("records"):
            util = min(100.0, r["applied"] / r["fees"] * 100) if r["fees"] else None
            out.append(Commitment(id=f"gcp-cud:{r['project_id']}:{r['region']}", cloud="gcp", kind="CUD", service="Compute Engine CUD",
                                  account_id=r["project_id"], account_name=r["pn"], region=r["region"], description="resource-based CUDs",
                                  utilization_pct=util, unused_cost=max(0.0, r["fees"] - r["applied"]), source="billing_export"))
        return out
