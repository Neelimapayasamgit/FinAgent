"""Plain data models shared across the agent."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Optional


@dataclass
class Commitment:
    id: str                      # ARN / subscription id / CUD self-link
    cloud: str                   # aws | gcp
    kind: str                    # SavingsPlan | ReservedInstance | CUD
    service: str                 # e.g. Compute SP, EC2 Instance SP, AmazonRDS, AmazonElastiCache
    account_id: str
    account_name: str = ""
    region: str = ""
    description: str = ""        # e.g. "db.r6g.large x2" or "$5.00/hr"
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    utilization_pct: Optional[float] = None       # over the evaluation window
    utilization_mtd_pct: Optional[float] = None   # month to date (from CUR)
    unused_cost: float = 0.0                      # over the evaluation window
    net_savings: float = 0.0                      # over the evaluation window
    monthly_savings_est: float = 0.0              # savings run-rate per month
    commitment_monthly: float = 0.0               # commitment cost per month (amortized)
    auto_renew: Optional[bool] = None
    source: str = "cur"                           # cur | cost_explorer | merged

    @property
    def days_left(self) -> Optional[int]:
        if not self.end_date:
            return None
        return (self.end_date - date.today()).days

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["days_left"] = self.days_left
        return d


@dataclass
class Alert:
    key: str                     # dedup key
    kind: str                    # utilization | coverage | expiry | expired | budget | anomaly | new_service
    severity: str                # INFO | WARNING | CRITICAL | REMINDER
    title: str
    body: str
    details: dict[str, Any] = field(default_factory=dict)
    cooldown_days: int = 7


@dataclass
class Recommendation:
    cloud: str
    category: str                # commitment | rightsizing | idle | storage | modernize | network | hygiene
    title: str
    description: str
    estimated_monthly_savings: Optional[float]   # None = needs review, savings not estimable
    account_id: str = ""
    resource_id: str = ""
    region: str = ""
    effort: str = "low"
    risk: str = "low"
    source: str = "heuristic"    # cost_explorer | compute_optimizer | heuristic | resource_scan
    command: str = ""            # suggested CLI command (never executed by the agent)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
