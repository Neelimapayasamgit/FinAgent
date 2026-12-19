"""AWS Cost and Usage Report (CUR 2.0 / legacy CUR) reader.

The payer (management) account CUR contains every linked account's line items,
so one reader covers the whole organization.

Flow:
  1. discover export files for the needed billing periods (S3 or a local folder)
  2. keep only the latest version of each billing period (manifest aware)
  3. download to a local cache (by ETag) - no DuckDB httpfs extension needed,
     which keeps the container image air-gap friendly
  4. load into DuckDB, normalize column names (legacy CSV "lineItem/UnblendedCost"
     -> "line_item_unblended_cost") and expose a view `cur` with canonical columns
     and an `effective_cost` (amortized) column.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Optional

import duckdb

log = logging.getLogger(__name__)

DATA_EXT = (".parquet", ".snappy.parquet", ".csv.gz", ".csv", ".csv.zip", ".gz")

# canonical column -> SQL type
CANONICAL: dict[str, str] = {
    "bill_billing_period_start_date": "TIMESTAMP",
    "line_item_usage_start_date": "TIMESTAMP",
    "line_item_usage_account_id": "VARCHAR",
    "line_item_usage_account_name": "VARCHAR",
    "bill_payer_account_id": "VARCHAR",
    "line_item_product_code": "VARCHAR",
    "product_servicecode": "VARCHAR",
    "product_region_code": "VARCHAR",
    "product_region": "VARCHAR",
    "product_instance_type": "VARCHAR",
    "product_product_family": "VARCHAR",
    "product_database_engine": "VARCHAR",
    "product_deployment_option": "VARCHAR",
    "line_item_usage_type": "VARCHAR",
    "line_item_operation": "VARCHAR",
    "line_item_resource_id": "VARCHAR",
    "line_item_line_item_type": "VARCHAR",
    "line_item_line_item_description": "VARCHAR",
    "line_item_currency_code": "VARCHAR",
    "line_item_usage_amount": "DOUBLE",
    "line_item_unblended_cost": "DOUBLE",
    "pricing_public_on_demand_cost": "DOUBLE",
    "savings_plan_savings_plan_a_r_n": "VARCHAR",
    "savings_plan_savings_plan_effective_cost": "DOUBLE",
    "savings_plan_total_commitment_to_date": "DOUBLE",
    "savings_plan_used_commitment": "DOUBLE",
    "savings_plan_start_time": "VARCHAR",
    "savings_plan_end_time": "VARCHAR",
    "savings_plan_offering_type": "VARCHAR",
    "savings_plan_region": "VARCHAR",
    "savings_plan_purchase_term": "VARCHAR",
    "savings_plan_payment_option": "VARCHAR",
    "savings_plan_recurring_commitment_for_billing_period": "DOUBLE",
    "savings_plan_amortized_upfront_commitment_for_billing_period": "DOUBLE",
    "reservation_reservation_a_r_n": "VARCHAR",
    "reservation_effective_cost": "DOUBLE",
    "reservation_start_time": "VARCHAR",
    "reservation_end_time": "VARCHAR",
    "reservation_unused_quantity": "DOUBLE",
    "reservation_total_reserved_units": "DOUBLE",
    "reservation_number_of_reservations": "VARCHAR",
    "reservation_unused_recurring_fee": "DOUBLE",
    "reservation_unused_amortized_upfront_fee_for_billing_period": "DOUBLE",
    "reservation_amortized_upfront_fee_for_billing_period": "DOUBLE",
    "reservation_recurring_fee_for_usage": "DOUBLE",
}


def normalize_column(name: str) -> str:
    """lineItem/UsageStartDate -> line_item_usage_start_date ; resourceTags/user:team -> resource_tags_user_team"""
    n = name.strip().replace("/", "_").replace(":", "_").replace("-", "_").replace(" ", "_")
    n = re.sub(r"([A-Z])", r"_\1", n).lower()
    n = re.sub(r"_+", "_", n).strip("_")
    return n


@dataclass
class CurFile:
    key: str            # s3 key or local path
    period: str         # YYYY-MM
    size: int
    etag: str
    modified: datetime


def _period_from_key(key: str) -> Optional[str]:
    m = re.search(r"BILLING_PERIOD=(\d{4})-(\d{2})", key)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = re.search(r"year=(\d{4})/month=(\d{1,2})", key)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.search(r"/(\d{4})(\d{2})01-\d{8}/", "/" + key)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return None


def months_between(start: date, end: date) -> list[str]:
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


class CurSource:
    """Lists and fetches CUR files from S3 or a local directory."""

    def __init__(self, cfg: dict, cache_dir: str = "./cache/cur"):
        self.cfg = cfg
        cur = cfg["aws"]["cur"]
        self.source = cur.get("source", "s3")
        self.bucket = cur.get("bucket", "").replace("arn:aws:s3:::", "")
        self.prefix = cur.get("prefix", "") or ""
        self.local_path = cur.get("local_path", "")
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self._s3 = None
        self._listing: Optional[list[CurFile]] = None

    @property
    def s3(self):
        if self._s3 is None:
            import boto3
            self._s3 = boto3.client("s3", region_name=self.cfg["aws"].get("region", "us-east-1"))
        return self._s3

    # ---------- listing ----------
    def _list_all(self) -> list[CurFile]:
        if self._listing is None:
            self._listing = self._list_all_uncached()
        return self._listing

    def _list_all_uncached(self) -> list[CurFile]:
        files: list[CurFile] = []
        if self.source == "local":
            root = Path(self.local_path)
            for p in root.rglob("*"):
                if p.is_file():
                    st = p.stat()
                    rel = str(p.relative_to(root))
                    files.append(CurFile(str(p), _period_from_key(rel) or "", st.st_size, str(st.st_mtime), datetime.fromtimestamp(st.st_mtime)))
            return files
        log.info("listing s3://%s/%s ...", self.bucket, self.prefix)
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
            for o in page.get("Contents", []):
                files.append(CurFile(o["Key"], _period_from_key(o["Key"]) or "", o["Size"], o["ETag"].strip('"'), o["LastModified"]))
            if len(files) % 10000 < 1000:
                log.info("  ... %d objects listed", len(files))
        log.info("listed %d objects", len(files))
        return files

    def _read_text(self, key: str) -> str:
        if self.source == "local":
            return Path(key).read_text()
        return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read().decode()

    def _list_targeted(self, periods: set[str]) -> list[CurFile]:
        """With a prefix set, list only the folders of the wanted billing periods instead of the
        whole bucket (a CUR bucket can hold ~100k objects). Covers CUR 2.0 (BILLING_PERIOD=),
        legacy Parquet (year=/month=) and legacy CSV/manifests (YYYYMMDD-YYYYMMDD/)."""
        cache_key = tuple(sorted(periods))
        if not hasattr(self, "_targeted"):
            self._targeted: dict = {}
        if cache_key in self._targeted:
            return self._targeted[cache_key]
        pfx = self.prefix if self.prefix.endswith("/") else self.prefix + "/"
        children = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=pfx, Delimiter="/"):
            children += [c["Prefix"] for c in page.get("CommonPrefixes", [])]
        cands: set[str] = set()
        for per in periods:
            y, m = per.split("-")
            cands.add(f"{pfx}{y}{m}01-")                              # legacy date-range folders (CSV data or manifests)
            cands.add(f"{pfx}data/BILLING_PERIOD={per}/")             # prefix = CUR 2.0 export root
            cands.add(f"{pfx}metadata/BILLING_PERIOD={per}/")
            for c in children:
                if re.search(r"/\d{8}-\d{8}/$", c):
                    continue
                for mm in {str(int(m)), m}:
                    cands.add(f"{c}year={y}/month={mm}/")              # legacy Parquet
                cands.add(f"{c}data/BILLING_PERIOD={per}/")            # prefix one level above CUR 2.0 export
                cands.add(f"{c}metadata/BILLING_PERIOD={per}/")
                cands.add(f"{c}BILLING_PERIOD={per}/")
        files: list[CurFile] = []
        seen = set()
        for cp in sorted(cands):
            for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=cp):
                for o in page.get("Contents", []):
                    if o["Key"] in seen:
                        continue
                    seen.add(o["Key"])
                    files.append(CurFile(o["Key"], _period_from_key(o["Key"]) or "", o["Size"], o["ETag"].strip('"'), o["LastModified"]))
        log.info("listed %d objects in %d period folders under %s", len(files), len(cands), pfx)
        self._targeted[cache_key] = files
        return files

    def files_for_periods(self, periods: Iterable[str]) -> dict[str, list[CurFile]]:
        """Return {period: [data files of the latest version]}."""
        wanted = set(periods)
        if self.source == "s3" and self.prefix and self._listing is None:
            listing = self._list_targeted(wanted)
        else:
            listing = self._list_all()
        all_files = [f for f in listing if f.period in wanted]
        result: dict[str, list[CurFile]] = {}
        for period in sorted(wanted):
            pf = [f for f in all_files if f.period == period]
            manifests = sorted([f for f in pf if f.key.lower().endswith("manifest.json")], key=lambda f: f.modified)
            data = [f for f in pf if f.key.lower().endswith(DATA_EXT) and "manifest" not in f.key.lower()]
            chosen = data
            if manifests:
                try:
                    man = json.loads(self._read_text(manifests[-1].key))
                    keys = man.get("dataFiles") or man.get("reportKeys") or []
                    keys = {re.sub(r"^s3://[^/]+/", "", k) for k in keys}
                    if keys:
                        sel = [f for f in data if any(f.key.endswith(k) or k.endswith(f.key) for k in keys)]
                        if sel:
                            chosen = sel
                except Exception as e:  # noqa: BLE001
                    if "AccessDenied" in str(e) or "403" in str(e):
                        raise PermissionError(
                            f"No permission to read s3://{self.bucket}/{manifests[-1].key} (s3:GetObject). "
                            f"Ask your AWS admin to allow s3:GetObject on arn:aws:s3:::{self.bucket}/{self.prefix or ''}* "
                            "for this role (plus kms:Decrypt if the bucket uses SSE-KMS).") from e
                    log.warning("could not parse manifest %s: %s", manifests[-1].key, e)
            if chosen is data and data:
                # legacy CUR without usable manifest: several assembly-id folders -> newest folder wins
                folders: dict[str, list[CurFile]] = {}
                for f in data:
                    folders.setdefault(str(Path(f.key).parent), []).append(f)
                if len(folders) > 1 and not any("BILLING_PERIOD=" in k for k in folders):
                    newest = max(folders.values(), key=lambda fs: max(x.modified for x in fs))
                    chosen = newest
            if chosen:
                result[period] = chosen
            else:
                log.info("no CUR data files found for %s", period)
        return result

    def discover_periods(self) -> list[str]:
        return sorted({f.period for f in self._list_all() if f.period})

    # ---------- fetching ----------
    def local_copy(self, f: CurFile) -> str:
        if self.source == "local":
            return f.key
        # short, unique local name (Windows MAX_PATH-safe, even under deep OneDrive folders)
        import hashlib
        h = hashlib.sha1(f"{f.key}|{f.etag}".encode()).hexdigest()[:20]
        ext = ".parquet" if ".parquet" in f.key else (".csv.gz" if f.key.endswith(".gz") else (".csv.zip" if f.key.endswith(".zip") else ".csv"))
        dest = self.cache / f"{f.period}_{h}{ext}"
        if not dest.exists():
            log.info("downloading %s (%.1f MB)", f.key, f.size / 1e6)
            tmp = dest.with_suffix(dest.suffix + ".part")
            try:
                self.s3.download_file(self.bucket, f.key, str(tmp))
            except Exception as e:  # noqa: BLE001
                if "403" in str(e) or "AccessDenied" in str(e) or "Forbidden" in str(e):
                    raise PermissionError(
                        f"No permission to download s3://{self.bucket}/{f.key} (s3:GetObject). "
                        f"Ask your AWS admin to allow s3:GetObject on arn:aws:s3:::{self.bucket}/{self.prefix or ''}* "
                        "for this role (plus kms:Decrypt if the bucket uses SSE-KMS).") from e
                raise
            tmp.rename(dest)
        return str(dest)


class CurDataset:
    """DuckDB-backed view over the CUR for a set of billing periods."""

    def __init__(self, cfg: dict, periods: list[str], source: Optional[CurSource] = None, con: Optional[duckdb.DuckDBPyConnection] = None):
        self.cfg = cfg
        self.con = con or duckdb.connect()
        self.source = source or CurSource(cfg)
        self.periods = periods
        self.tag_cols: dict[str, str] = {}
        self.available_tags: list[str] = []
        self.loaded = False
        self._load()

    def _load(self) -> None:
        by_period = self.source.files_for_periods(self.periods)
        todo = [f for fs in by_period.values() for f in fs]
        log.info("CUR: %d files, %.1f MB for periods %s (already-downloaded files are reused from ./cache)",
                 len(todo), sum(f.size for f in todo) / 1e6, ", ".join(sorted(by_period)))
        paths = []
        for i, f in enumerate(todo, 1):
            paths.append(self.source.local_copy(f))
            if i % 10 == 0 or i == len(todo):
                log.info("  %d/%d files ready", i, len(todo))
        if not paths:
            log.warning("no CUR files for periods %s", self.periods)
            self.con.execute("CREATE OR REPLACE VIEW cur AS SELECT " + ", ".join(
                f"CAST(NULL AS {t}) AS {c}" for c, t in CANONICAL.items()) + ", CAST(NULL AS DOUBLE) AS effective_cost, CAST(NULL AS VARCHAR) AS region, CAST(NULL AS VARCHAR) AS account_name WHERE false")
            return
        parquet = [p for p in paths if ".parquet" in p]
        csvs = [p for p in paths if ".parquet" not in p]
        parts = []
        if parquet:
            parts.append(f"SELECT * FROM read_parquet({parquet!r}, union_by_name=true)")
        if csvs:
            parts.append(f"SELECT * FROM read_csv({csvs!r}, union_by_name=true, header=true, all_varchar=true)")
        self.con.execute("CREATE OR REPLACE TABLE cur_raw AS " + " UNION ALL BY NAME ".join(parts))
        raw_cols = [r[0] for r in self.con.execute("DESCRIBE cur_raw").fetchall()]
        norm = {normalize_column(c): c for c in raw_cols}
        log.info("loaded CUR: %s files, %s rows", len(paths), self.con.execute("SELECT count(*) FROM cur_raw").fetchone()[0])

        sel = []
        for c, t in CANONICAL.items():
            if c in norm:
                sel.append(f'TRY_CAST("{norm[c]}" AS {t}) AS {c}')
            else:
                sel.append(f"CAST(NULL AS {t}) AS {c}")
        # tags: CUR 2.0 map column `resource_tags`, legacy flattened `resource_tags_user_<key>`
        has_map = "resource_tags" in norm
        self.available_tags = sorted(c[len("resource_tags_user_"):] for c in norm if c.startswith("resource_tags_user_"))
        wanted = [normalize_column(k) for k in self.cfg["aws"].get("tag_keys", [])]
        if self.available_tags:
            missing = [k for k in wanted if k not in self.available_tags]
            if missing:
                log.warning("tag keys %s are not in the CUR. Activated cost-allocation tags available: %s. Set aws.tag_keys accordingly.",
                            missing, ", ".join(self.available_tags[:40]))
        for key in self.cfg["aws"].get("tag_keys", []):
            alias = f"tag_{normalize_column(key)}"
            flat = f"resource_tags_user_{normalize_column(key)}"
            if flat in norm:
                sel.append(f'NULLIF(CAST("{norm[flat]}" AS VARCHAR), \'\') AS {alias}')
            elif has_map:
                sel.append(f'NULLIF(CAST(element_at("{norm["resource_tags"]}", \'user_{key}\')[1] AS VARCHAR), \'\') AS {alias}')
            else:
                sel.append(f"CAST(NULL AS VARCHAR) AS {alias}")
            self.tag_cols[key] = alias

        names = self.cfg["aws"].get("account_names", {}) or {}
        name_case = " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in names.items())
        account_name = (f"COALESCE(CASE line_item_usage_account_id {name_case} END, NULLIF(line_item_usage_account_name,''), line_item_usage_account_id)"
                        if name_case else "COALESCE(NULLIF(line_item_usage_account_name,''), line_item_usage_account_id)")

        self.con.execute(f"CREATE OR REPLACE VIEW cur_canon AS SELECT {', '.join(sel)} FROM cur_raw")
        self.con.execute(f"""
        CREATE OR REPLACE TABLE cur AS
        SELECT *,
          COALESCE(NULLIF(product_region_code,''), NULLIF(product_region,''), 'global') AS region,
          {account_name} AS account_name,
          CASE line_item_line_item_type
            WHEN 'SavingsPlanCoveredUsage' THEN COALESCE(savings_plan_savings_plan_effective_cost, 0)
            WHEN 'DiscountedUsage'         THEN COALESCE(reservation_effective_cost, 0)
            WHEN 'SavingsPlanNegation'     THEN 0
            WHEN 'SavingsPlanUpfrontFee'   THEN 0
            WHEN 'SavingsPlanRecurringFee' THEN COALESCE(savings_plan_total_commitment_to_date, 0) - COALESCE(savings_plan_used_commitment, 0)
            WHEN 'RIFee'                   THEN COALESCE(reservation_unused_amortized_upfront_fee_for_billing_period, 0) + COALESCE(reservation_unused_recurring_fee, 0)
            ELSE CASE WHEN line_item_line_item_type = 'Fee' AND COALESCE(reservation_reservation_a_r_n,'') <> '' THEN 0
                      ELSE COALESCE(line_item_unblended_cost, 0) END
          END AS effective_cost
        FROM cur_canon
        """)
        self.loaded = True

    # ---------- helpers ----------
    def q(self, sql: str, params: Optional[list] = None):
        return self.con.execute(sql, params or []).df()

    def max_date(self) -> Optional[date]:
        r = self.con.execute("SELECT max(CAST(line_item_usage_start_date AS DATE)) FROM cur WHERE line_item_line_item_type IN ('Usage','SavingsPlanCoveredUsage','DiscountedUsage')").fetchone()[0]
        return r

    def currency(self) -> str:
        r = self.con.execute("SELECT any_value(line_item_currency_code) FROM cur").fetchone()[0]
        return r or self.cfg.get("reporting_currency", "USD")

    def daily(self):
        """Daily cost by account/service/region/usage_type (all line types except Tax handled as normal cost)."""
        tag_sel = ", ".join(f"{a}" for a in self.tag_cols.values())
        tag_sel = (", " + tag_sel) if tag_sel else ""
        return self.q(f"""
            SELECT CAST(line_item_usage_start_date AS DATE) AS date,
                   'aws' AS cloud,
                   line_item_usage_account_id AS account_id,
                   any_value(account_name) AS account_name,
                   COALESCE(line_item_product_code, 'Other') AS service,
                   region,
                   line_item_usage_type AS usage_type,
                   line_item_line_item_type AS line_item_type
                   {tag_sel},
                   sum(effective_cost) AS cost,
                   sum(line_item_unblended_cost) AS unblended_cost,
                   sum(CASE WHEN line_item_line_item_type IN ('Usage','SavingsPlanCoveredUsage','DiscountedUsage')
                            THEN COALESCE(pricing_public_on_demand_cost, line_item_unblended_cost) ELSE 0 END) AS on_demand_cost
            FROM cur
            WHERE line_item_usage_start_date IS NOT NULL
            GROUP BY ALL
        """)
