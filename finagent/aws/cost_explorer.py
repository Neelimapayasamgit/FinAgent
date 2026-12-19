"""Thin, failure-tolerant Cost Explorer wrapper.

Called from the management (payer) account, these APIs cover ALL linked accounts:
SPs in the payer and RIs bought in child accounts (RDS, ElastiCache, ...).
Every call costs $0.01, so responses are cached on disk for the day.
If CE is unreachable / not permitted, methods return None and the agent falls
back to CUR-only analysis.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

RI_SERVICES = [
    "Amazon Elastic Compute Cloud - Compute",
    "Amazon Relational Database Service",
    "Amazon ElastiCache",
    "Amazon OpenSearch Service",
    "Amazon Redshift",
    "Amazon MemoryDB",
]

TERM_YEARS = {"ONE_YEAR": "ONE_YEAR", "THREE_YEARS": "THREE_YEARS"}


class CostExplorer:
    def __init__(self, cfg: dict, cache_dir: str = "./cache/ce"):
        self.cfg = cfg
        self.enabled = bool(cfg["aws"].get("use_cost_explorer", True))
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self._ce = None
        self.calls = 0
        self.errors: list[str] = []

    @property
    def ce(self):
        if self._ce is None:
            import boto3
            self._ce = boto3.client("ce", region_name="us-east-1")  # CE endpoint lives in us-east-1
        return self._ce

    def _call(self, op: str, **kwargs) -> Optional[dict[str, Any]]:
        if not self.enabled:
            return None
        key = hashlib.sha1(json.dumps([op, kwargs, date.today().isoformat()], sort_keys=True, default=str).encode()).hexdigest()[:16]
        f = self.cache / f"{op}_{key}.json"
        if f.exists():
            return json.loads(f.read_text())
        try:
            pages: list[dict] = []
            token_in, token_out = {
                "get_savings_plans_utilization_details": ("NextToken", "NextToken"),
                "get_reservation_utilization": ("NextPageToken", "NextPageToken"),
                "get_reservation_coverage": ("NextPageToken", "NextPageToken"),
                "get_savings_plans_coverage": ("NextToken", "NextToken"),
                "get_rightsizing_recommendation": ("NextPageToken", "NextPageToken"),
                "get_reservation_purchase_recommendation": ("NextPageToken", "NextPageToken"),
            }.get(op, (None, None))
            args = dict(kwargs)
            while True:
                resp = getattr(self.ce, op)(**args)
                self.calls += 1
                resp.pop("ResponseMetadata", None)
                pages.append(resp)
                tok = resp.get(token_out) if token_out else None
                if not tok or len(pages) > 50:
                    break
                args[token_in] = tok
            merged = pages[0] if len(pages) == 1 else {"_pages": pages}
            f.write_text(json.dumps(merged, default=str))
            return merged
        except Exception as e:  # noqa: BLE001
            msg = f"Cost Explorer {op} failed: {type(e).__name__}: {str(e)[:200]}"
            log.warning(msg)
            self.errors.append(msg)
            if "DATABASE_SP" in str(e) or "valid value" in str(e).lower() or "ParamValidation" in type(e).__name__:
                self.errors.append("Database Savings Plan recommendations need a newer boto3: run `pip install -U boto3`.")
                self.errors.remove(msg)
                return None
            if any(s in str(e) for s in ("AccessDenied", "UnrecognizedClient", "ExpiredToken", "Could not connect", "blocked")):
                self.enabled = False  # don't keep paying for / waiting on failing calls
            return None

    @staticmethod
    def pages(resp: Optional[dict]) -> list[dict]:
        if not resp:
            return []
        return resp.get("_pages", [resp])

    # ---- utilization ----
    def sp_utilization_details(self, start: date, end_exclusive: date) -> list[dict]:
        r = self._call("get_savings_plans_utilization_details", TimePeriod={"Start": start.isoformat(), "End": end_exclusive.isoformat()})
        return [d for p in self.pages(r) for d in p.get("SavingsPlansUtilizationDetails", [])]

    def ri_utilization_by_subscription(self, start: date, end_exclusive: date) -> list[dict]:
        out = []
        for svc in RI_SERVICES:
            r = self._call("get_reservation_utilization",
                           TimePeriod={"Start": start.isoformat(), "End": end_exclusive.isoformat()},
                           GroupBy=[{"Type": "DIMENSION", "Key": "SUBSCRIPTION_ID"}],
                           Filter={"Dimensions": {"Key": "SERVICE", "Values": [svc]}})
            for p in self.pages(r):
                for t in p.get("UtilizationsByTime", []):
                    for g in t.get("Groups", []):
                        g["_service"] = svc
                        out.append(g)
            if not self.enabled:
                break
        return out

    # ---- coverage ----
    def sp_coverage(self, start: date, end_exclusive: date) -> Optional[float]:
        r = self._call("get_savings_plans_coverage", TimePeriod={"Start": start.isoformat(), "End": end_exclusive.isoformat()}, Granularity="DAILY")
        covered = od = 0.0
        for p in self.pages(r):
            for c in p.get("SavingsPlansCoverages", []):
                cv = c.get("Coverage", {})
                covered += float(cv.get("SpendCoveredBySavingsPlans", 0) or 0)
                od += float(cv.get("OnDemandCost", 0) or 0)
        return (covered / (covered + od) * 100) if (covered + od) > 0 else None

    def ri_coverage(self, service: str, start: date, end_exclusive: date) -> Optional[float]:
        r = self._call("get_reservation_coverage", TimePeriod={"Start": start.isoformat(), "End": end_exclusive.isoformat()},
                       Granularity="DAILY", Filter={"Dimensions": {"Key": "SERVICE", "Values": [service]}})
        res = total = 0.0
        for p in self.pages(r):
            for t in p.get("CoveragesByTime", []):
                h = t.get("Total", {}).get("CoverageHours", {})
                res += float(h.get("ReservedHours", 0) or 0)
                total += float(h.get("TotalRunningHours", 0) or 0)
        return (res / total * 100) if total > 0 else None

    # ---- recommendations ----
    def sp_purchase_recommendation(self, sp_type: str = "COMPUTE_SP", lookback: Optional[str] = None) -> Optional[dict]:
        """sp_type: COMPUTE_SP | EC2_INSTANCE_SP | DATABASE_SP (Database SPs are 1-year only; needs boto3 >= late-2025)."""
        rc = self.cfg["recommendations"]
        term = "ONE_YEAR" if sp_type == "DATABASE_SP" else TERM_YEARS.get(rc["sp_term"], "ONE_YEAR")
        r = self._call("get_savings_plans_purchase_recommendation", SavingsPlansType=sp_type,
                       TermInYears=term, PaymentOption=rc["sp_payment_option"],
                       LookbackPeriodInDays=lookback or rc["lookback_days"], AccountScope="PAYER")
        return (r or {}).get("SavingsPlansPurchaseRecommendation")

    def ri_purchase_recommendations(self, service: str, lookback: Optional[str] = None) -> list[dict]:
        rc = self.cfg["recommendations"]
        r = self._call("get_reservation_purchase_recommendation", Service=service, AccountScope="PAYER",
                       LookbackPeriodInDays=lookback or rc["lookback_days"], TermInYears=TERM_YEARS.get(rc["sp_term"], "ONE_YEAR"),
                       PaymentOption=rc["sp_payment_option"])
        out = []
        for p in self.pages(r):
            for rec in p.get("Recommendations", []):
                for d in rec.get("RecommendationDetails", []):
                    d["_service"] = service
                    out.append(d)
        return out

    def rightsizing(self) -> list[dict]:
        r = self._call("get_rightsizing_recommendation", Service="AmazonEC2",
                       Configuration={"RecommendationTarget": "SAME_INSTANCE_FAMILY", "BenefitsConsidered": True})
        return [x for p in self.pages(r) for x in p.get("RightsizingRecommendations", [])]
