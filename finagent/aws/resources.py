"""Unused / idle resource scanner across all AWS Organization accounts.

How it works
  * Runs from the management account. Lists active accounts (Organizations) and
    assumes a read-only role in each child account (`resource_scan.role_name`).
    The management account itself is scanned with the pod's own credentials.
  * Regions: `auto` scans only the regions where that account had spend in the
    CUR during the last 30 days (fast, and nothing is missed that costs money).
  * Every list call is paginated. CloudWatch metrics are fetched in batches of
    up to 500 queries with GetMetricData.
  * Savings come from the CUR (actual last-30-day cost of that resource ID).
    If the CUR has no resource-level line, a us-east-1 list-price estimate is used
    and labelled as such.
  * Read-only. Cleanup commands are suggestions; nothing is ever deleted.
  * Resources tagged `finagent:ignore=true` (configurable) are skipped.

Checks
  EBS   unattached volumes · snapshots older than N days whose volume is gone
  EC2   stopped instances (still paying for EBS) · running instances with CPU < x% and ~no network
  EIP   unassociated Elastic IPs
  ELB   ALB/NLB/CLB with no traffic or no healthy targets
  NAT   NAT gateways with no traffic
  RDS   stopped instances (AWS restarts them after 7 days) · instances with zero connections
  ElastiCache  clusters with zero client connections
  DynamoDB     provisioned tables with zero consumed capacity
  Lambda       functions with zero invocations (hygiene; usually ~$0)
  CloudWatch   log groups with no retention and large stored data
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

HOURS_MONTH = 730
# us-east-1 list prices, used only when the CUR has no cost for the resource
EBS_GB_MONTH = {"gp2": 0.10, "gp3": 0.08, "io1": 0.125, "io2": 0.125, "st1": 0.045, "sc1": 0.015, "standard": 0.05}
PRICE = {
    "eip_hour": 0.005, "alb_hour": 0.0225, "nlb_hour": 0.0225, "clb_hour": 0.025, "nat_hour": 0.045,
    "snapshot_gb_month": 0.05, "logs_gb_month": 0.03,
}


@dataclass
class UnusedResource:
    account_id: str
    account_name: str
    region: str
    service: str
    resource_type: str
    resource_id: str
    name: str
    reason: str
    idle_days: Optional[int]
    monthly_cost: Optional[float]
    cost_source: str            # cur | estimate | none
    action: str                 # delete | stop | review | rightsize
    command: str
    arn: str = ""
    tags: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age_days(ts) -> Optional[int]:
    if not ts:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0, (_now() - ts).days)


def _tags(lst) -> dict[str, str]:
    return {t.get("Key", ""): t.get("Value", "") for t in (lst or []) if isinstance(t, dict)}


def _paginate(client, op: str, key: str, **kw) -> list:
    if client.can_paginate(op):
        out = []
        for page in client.get_paginator(op).paginate(**kw):
            out.extend(page.get(key, []))
        return out
    return getattr(client, op)(**kw).get(key, [])


class Metrics:
    """Batch CloudWatch GetMetricData (daily datapoints over the lookback window)."""

    def __init__(self, cw, days: int):
        self.cw, self.days = cw, days
        self.queries: list[dict] = []
        self.results: dict[str, list[float]] = {}

    def add(self, qid: str, namespace: str, metric: str, dims: dict[str, str], stat: str) -> str:
        qid = "q" + re.sub(r"[^a-zA-Z0-9_]", "_", qid)[:200]
        self.queries.append({"Id": qid, "MetricStat": {
            "Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()]},
            "Period": 86400, "Stat": stat}, "ReturnData": True})
        return qid

    def run(self) -> None:
        end = _now().replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=self.days)
        for i in range(0, len(self.queries), 500):
            batch = self.queries[i:i + 500]
            token = None
            while True:
                kw = {"MetricDataQueries": batch, "StartTime": start, "EndTime": end}
                if token:
                    kw["NextToken"] = token
                r = self.cw.get_metric_data(**kw)
                for res in r.get("MetricDataResults", []):
                    self.results.setdefault(res["Id"], []).extend(res.get("Values", []))
                token = r.get("NextToken")
                if not token:
                    break

    def get(self, qid: str) -> list[float]:
        return self.results.get(qid, [])

    def max(self, qid: str) -> Optional[float]:
        v = self.get(qid)
        return max(v) if v else None

    def sum(self, qid: str) -> float:
        return float(sum(self.get(qid)))


class ResourceScanner:
    def __init__(self, cfg: dict, resource_costs: Optional[dict[str, float]] = None,
                 account_regions: Optional[dict[str, list[str]]] = None, account_names: Optional[dict[str, str]] = None,
                 session_factory: Optional[Callable] = None):
        self.cfg = cfg
        self.rc = cfg.get("resource_scan", {})
        self.costs = resource_costs or {}
        self.account_regions = account_regions or {}
        self.account_names = dict(account_names or {})
        self.account_names.update({str(k): v for k, v in (cfg["aws"].get("account_names") or {}).items()})
        self.days = int(self.rc.get("lookback_days", 14))
        # resources younger than this are skipped by metric-based checks (not enough history)
        self.min_age = int(self.rc.get("min_resource_age_days", self.days))
        ign = self.rc.get("ignore_tag", {"key": "finagent:ignore", "value": "true"}) or {}
        self.ignore_key, self.ignore_val = ign.get("key", "finagent:ignore"), str(ign.get("value", "true")).lower()
        self.errors: list[str] = []
        self.check_errors: list[dict] = []
        self._session_factory = session_factory
        self._base = None

    # ------------------------------------------------------------ sessions
    @property
    def base(self):
        if self._base is None:
            import boto3
            self._base = self._session_factory() if self._session_factory else boto3.Session()
        return self._base

    def _caller_account(self) -> str:
        return self.base.client("sts", region_name="us-east-1").get_caller_identity()["Account"]

    def accounts(self) -> list[tuple[str, str]]:
        configured = [str(a) for a in self.rc.get("accounts") or []]
        exclude = {str(a) for a in self.rc.get("exclude_accounts") or []}
        accts: list[tuple[str, str]] = []
        if configured:
            accts = [(a, self.account_names.get(a, a)) for a in configured]
        else:
            try:
                org = self.base.client("organizations", region_name="us-east-1")
                for a in _paginate(org, "list_accounts", "Accounts"):
                    if a.get("Status") == "ACTIVE":
                        accts.append((a["Id"], self.account_names.get(a["Id"], a.get("Name", a["Id"]))))
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"Organizations ListAccounts failed ({type(e).__name__}); scanning accounts seen in the CUR instead.")
                accts = [(a, self.account_names.get(a, a)) for a in self.account_regions] or [(self._caller_account(), "")]
        for a, n in accts:
            self.account_names.setdefault(a, n)
        return [(a, n) for a, n in accts if a not in exclude]

    def session_for(self, account_id: str, me: str):
        if account_id == me:
            return self.base
        import boto3
        sso = self.rc.get("sso") or {}
        if sso.get("profile"):
            return self._sso_session(account_id, sso)
        profiles = {str(k): v for k, v in (self.rc.get("profiles") or {}).items()}
        if account_id in profiles:
            # e.g. an AWS SSO profile per account (aws sso login --profile <name>)
            return boto3.Session(profile_name=profiles[account_id])
        role = self.rc.get("role_name", "FinAgentReadOnly")
        kw: dict[str, Any] = {"RoleArn": f"arn:aws:iam::{account_id}:role/{role}", "RoleSessionName": "finagent-scan", "DurationSeconds": 3600}
        if self.rc.get("external_id"):
            kw["ExternalId"] = self.rc["external_id"]
        c = self.base.client("sts", region_name="us-east-1").assume_role(**kw)["Credentials"]
        return boto3.Session(aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"], aws_session_token=c["SessionToken"])

    def _sso_session(self, account_id: str, sso: dict):
        """One `aws sso login --profile <profile>` covers every account: the same SSO permission
        set (role) exists in all accounts, so credentials for each account are fetched from the
        cached SSO token with sso:GetRoleCredentials."""
        import os

        import boto3
        import botocore.session
        from botocore.utils import JSONFileCache, SSOTokenLoader
        if not hasattr(self, "_sso_ctx"):
            prof = sso["profile"]
            full = botocore.session.Session(profile=prof).full_config
            pc = full.get("profiles", {}).get(prof, {})
            sess_name = pc.get("sso_session")
            sc = full.get("sso_sessions", {}).get(sess_name, {}) if sess_name else pc
            start_url, region = sc.get("sso_start_url"), sc.get("sso_region") or pc.get("sso_region")
            role = sso.get("role_name") or pc.get("sso_role_name")
            if not (start_url and region and role):
                raise RuntimeError(f"AWS profile '{prof}' is not an SSO profile (run `aws configure sso --profile {prof}`)")
            cache = JSONFileCache(os.path.expanduser(os.path.join("~", ".aws", "sso", "cache")))
            token = SSOTokenLoader(cache=cache)(start_url, session_name=sess_name)["accessToken"]
            self._sso_ctx = (boto3.client("sso", region_name=region), role, token)
        client, role, token = self._sso_ctx
        c = client.get_role_credentials(roleName=role, accountId=account_id, accessToken=token)["roleCredentials"]
        return boto3.Session(aws_access_key_id=c["accessKeyId"], aws_secret_access_key=c["secretAccessKey"], aws_session_token=c["sessionToken"])

    def regions_for(self, account_id: str) -> list[str]:
        excl = set(self.rc.get("exclude_regions") or [])
        r = self.rc.get("regions", "auto")
        if isinstance(r, list) and r:
            return [x for x in r if x not in excl]
        regs = [x for x in self.account_regions.get(account_id, []) if re.match(r"^[a-z]{2}(-gov)?-[a-z]+-\d$", x or "") and x not in excl]
        return regs or [self.cfg["aws"].get("region", "us-east-1")]

    # ------------------------------------------------------------ cost helper
    def cost(self, *ids: str, estimate: Optional[float] = None) -> tuple[Optional[float], str]:
        for i in ids:
            if not i:
                continue
            for k in (i, i.split("/")[-1], i.split(":")[-1]):
                if k in self.costs and self.costs[k] > 0.01:
                    return round(self.costs[k], 2), "cur"
        if estimate is not None:
            return round(estimate, 2), "estimate"
        return None, "none"

    def _skip(self, tags: dict[str, str]) -> bool:
        return str(tags.get(self.ignore_key, "")).lower() == self.ignore_val

    # ------------------------------------------------------------ main
    def scan(self) -> list[UnusedResource]:
        if not self.rc.get("enabled", True):
            return []
        try:
            me = self._caller_account()
        except Exception as e:  # noqa: BLE001
            self.errors.append(f"Resource scan skipped: AWS credentials not usable ({type(e).__name__}).")
            return []
        tasks = []
        for acct, name in self.accounts():
            try:
                sess = self.session_for(acct, me)
            except Exception as e:  # noqa: BLE001
                self.errors.append(f"{name or acct} ({acct}): cannot assume role {self.rc.get('role_name', 'FinAgentReadOnly')} ({type(e).__name__}). "
                                   ""
                                   + ("Check the SSO user has the permission set in this account and `aws sso login` is current." if (self.rc.get("sso") or {}).get("profile")
                                      else "Deploy k8s/child-account-role.yaml there, or use resource_scan.sso."))
                continue
            regions = self.regions_for(acct)
            log.info("resource scan: %s (%s) regions %s", name or acct, acct, regions)
            for region in regions:
                tasks.append((acct, name, region, sess))
        found: list[UnusedResource] = []
        with ThreadPoolExecutor(max_workers=int(self.rc.get("max_workers", 8))) as pool:
            futs = {pool.submit(self._scan_region, a, n, r, s): (a, r) for a, n, r, s in tasks}
            for f in as_completed(futs):
                found.extend(f.result())
        n_err = len(self.check_errors)
        self._summarize_errors()
        log.info("resource scan: %d accounts/regions, %d unused resources, %d API errors summarized into %d notes",
                 len(tasks), len(found), n_err, len(self.errors))
        return sorted(found, key=lambda x: (x.monthly_cost is None, -(x.monthly_cost or 0)))

    def _scan_region(self, acct: str, name: str, region: str, sess) -> list[UnusedResource]:
        out: list[UnusedResource] = []
        ctx = (acct, name or self.account_names.get(acct, acct), region)
        cw = sess.client("cloudwatch", region_name=region)
        m = Metrics(cw, self.days)
        pending: list[Callable[[], list[UnusedResource]]] = []
        checks = [self._ebs, self._ec2, self._eip, self._elb, self._nat, self._rds, self._elasticache, self._dynamodb, self._lambda, self._logs]
        disabled = set(self.rc.get("disabled_checks") or [])
        for chk in checks:
            cname = chk.__name__.strip("_")
            if cname in disabled:
                continue
            try:
                r = chk(sess, ctx, m)
                if callable(r):
                    pending.append(r)      # needs metrics first
                else:
                    out.extend(r)
            except Exception as e:  # noqa: BLE001
                self._check_error(ctx, cname, e)
        try:
            m.run()
        except Exception as e:  # noqa: BLE001
            self._check_error(ctx, "cloudwatch", e)
        for p in pending:
            try:
                out.extend(p())
            except Exception as e:  # noqa: BLE001
                self._check_error(ctx, "metrics", e)
        return out

    DENIED = ("AccessDenied", "UnauthorizedOperation", "AuthorizationError", "not authorized")

    def _check_error(self, ctx, check: str, e: Exception) -> None:
        msg = str(e)
        code = next((c for c in self.DENIED if c in msg), type(e).__name__)
        self.check_errors.append({"account": ctx[1], "account_id": ctx[0], "region": ctx[2], "check": check,
                                  "denied": code in self.DENIED, "code": code, "message": msg[:200]})
        log.debug("resource scan %s/%s %s: %s", ctx[1], ctx[2], check, msg[:300])

    def _summarize_errors(self) -> None:
        """Turn hundreds of per-call errors into a few actionable lines."""
        recs = self.check_errors
        if not recs:
            return
        by_ar: dict[tuple, list] = {}
        for r in recs:
            by_ar.setdefault((r["account"], r["region"]), []).append(r)
        blocked: dict[str, set] = {}
        rest = []
        for (acct, region), lst in by_ar.items():
            checks_denied = {r["check"] for r in lst if r["denied"]}
            if len(checks_denied) >= 5:            # nearly every API denied -> the region itself is blocked
                blocked.setdefault(region, set()).add(acct)
            else:
                rest.extend(lst)
        if blocked:
            regions = ", ".join(f"{r} ({len(a)} accounts)" for r, a in sorted(blocked.items()))
            self.errors.append(f"Regions not scanned because AWS denies access there (usually a Control Tower / SCP region restriction): {regions}. "
                               "They hold only small regional charges; add them to resource_scan.exclude_regions to skip them.")
        by_check: dict[tuple, dict] = {}
        for r in rest:
            k = (r["check"], r["code"])
            v = by_check.setdefault(k, {"accounts": set(), "regions": set(), "example": r["message"]})
            v["accounts"].add(r["account"])
            v["regions"].add(r["region"])
        hints = {"lambda": "lambda:ListFunctions", "ebs": "ec2:DescribeVolumes / DescribeSnapshots / DescribeImages", "ec2": "ec2:DescribeInstances",
                 "eip": "ec2:DescribeAddresses", "elb": "elasticloadbalancing:Describe*", "nat": "ec2:DescribeNatGateways", "rds": "rds:DescribeDBInstances",
                 "elasticache": "elasticache:DescribeCacheClusters", "dynamodb": "dynamodb:ListTables / DescribeTable", "logs": "logs:DescribeLogGroups",
                 "cloudwatch": "cloudwatch:GetMetricData"}
        for (check, code), v in sorted(by_check.items(), key=lambda x: -len(x[1]["regions"])):
            if code in self.DENIED:
                self.errors.append(f"{check} check denied in {', '.join(sorted(v['accounts']))} ({len(v['regions'])} regions): "
                                   f"add {hints.get(check, check)} to the permission set, or an SCP blocks it.")
            else:
                self.errors.append(f"{check} check failed in {', '.join(sorted(v['accounts']))}: {v['example'][:150]}")

    def _mk(self, ctx, **kw) -> UnusedResource:
        acct, name, region = ctx
        return UnusedResource(account_id=acct, account_name=name, region=region, **kw)

    # ------------------------------------------------------------ checks
    def _ebs(self, sess, ctx, m):
        ec2 = sess.client("ec2", region_name=ctx[2])
        out = []
        min_age = int(self.rc.get("unattached_min_days", 7))
        for v in _paginate(ec2, "describe_volumes", "Volumes", Filters=[{"Name": "status", "Values": ["available"]}]):
            tags = _tags(v.get("Tags"))
            age = _age_days(v.get("CreateTime"))
            if self._skip(tags) or (age is not None and age < min_age):
                continue
            est = v.get("Size", 0) * EBS_GB_MONTH.get(v.get("VolumeType", "gp2"), 0.10)
            cost, src = self.cost(v["VolumeId"], estimate=est)
            out.append(self._mk(ctx, service="EBS", resource_type="volume", resource_id=v["VolumeId"], name=tags.get("Name", ""),
                                reason=f"Unattached {v.get('Size')} GiB {v.get('VolumeType')} volume (created {age} days ago).",
                                idle_days=age, monthly_cost=cost, cost_source=src, action="delete", tags=tags,
                                command=f"aws ec2 create-snapshot --volume-id {v['VolumeId']} --region {ctx[2]} && aws ec2 delete-volume --volume-id {v['VolumeId']} --region {ctx[2]}"))
        # orphaned old snapshots (source volume gone)
        age_limit = int(self.rc.get("snapshot_age_days", 90))
        vols = {v["VolumeId"] for v in _paginate(ec2, "describe_volumes", "Volumes")}
        ami_snaps = set()
        for img in _paginate(ec2, "describe_images", "Images", Owners=["self"]):
            for b in img.get("BlockDeviceMappings", []):
                sid = b.get("Ebs", {}).get("SnapshotId")
                if sid:
                    ami_snaps.add(sid)
        for s in _paginate(ec2, "describe_snapshots", "Snapshots", OwnerIds=["self"]):
            tags = _tags(s.get("Tags"))
            age = _age_days(s.get("StartTime"))
            if self._skip(tags) or age is None or age < age_limit or s["SnapshotId"] in ami_snaps or s.get("VolumeId") in vols:
                continue
            cost, src = self.cost(s["SnapshotId"], estimate=s.get("VolumeSize", 0) * PRICE["snapshot_gb_month"])
            out.append(self._mk(ctx, service="EBS", resource_type="snapshot", resource_id=s["SnapshotId"], name=tags.get("Name", ""),
                                reason=f"Snapshot is {age} days old, its source volume no longer exists and no AMI uses it ({s.get('VolumeSize')} GiB; estimate is an upper bound).",
                                idle_days=age, monthly_cost=cost, cost_source=src, action="delete", tags=tags,
                                command=f"aws ec2 delete-snapshot --snapshot-id {s['SnapshotId']} --region {ctx[2]}"))
        return out

    def _ec2(self, sess, ctx, m):
        ec2 = sess.client("ec2", region_name=ctx[2])
        stopped_days = int(self.rc.get("stopped_days", 14))
        out, running = [], []
        vols = {v["VolumeId"]: v for v in _paginate(ec2, "describe_volumes", "Volumes", Filters=[{"Name": "status", "Values": ["in-use"]}])}
        for res in _paginate(ec2, "describe_instances", "Reservations"):
            for i in res.get("Instances", []):
                tags = _tags(i.get("Tags"))
                if self._skip(tags):
                    continue
                state = i.get("State", {}).get("Name")
                if state == "stopped":
                    mt = re.search(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", i.get("StateTransitionReason", ""))
                    days = _age_days(datetime.strptime(mt.group(1), "%Y-%m-%d %H:%M:%S")) if mt else None
                    if days is not None and days < stopped_days:
                        continue
                    vids = [b["Ebs"]["VolumeId"] for b in i.get("BlockDeviceMappings", []) if "Ebs" in b]
                    total, src = 0.0, "none"
                    for vid in vids:
                        v = vols.get(vid, {})
                        c, s = self.cost(vid, estimate=v.get("Size", 0) * EBS_GB_MONTH.get(v.get("VolumeType", "gp2"), 0.10) if v else None)
                        total += c or 0
                        src = "cur" if s == "cur" else (src if src == "cur" else s)
                    gib = sum(vols.get(v, {}).get("Size", 0) for v in vids)
                    out.append(self._mk(ctx, service="EC2", resource_type="instance", resource_id=i["InstanceId"], name=tags.get("Name", ""),
                                        reason=f"Stopped {'for ' + str(days) + ' days' if days is not None else '(stop date unknown)'}; still paying for {len(vids)} EBS volume(s), {gib} GiB.",
                                        idle_days=days, monthly_cost=round(total, 2) if total else None, cost_source=src, action="delete", tags=tags,
                                        command=f"aws ec2 create-image --instance-id {i['InstanceId']} --name {i['InstanceId']}-final --region {ctx[2]} && aws ec2 terminate-instances --instance-ids {i['InstanceId']} --region {ctx[2]}"))
                elif state == "running":
                    iid = i["InstanceId"]
                    running.append((iid, i.get("InstanceType"), tags,
                                    m.add(f"cpu_{iid}", "AWS/EC2", "CPUUtilization", {"InstanceId": iid}, "Maximum"),
                                    m.add(f"net_{iid}", "AWS/EC2", "NetworkOut", {"InstanceId": iid}, "Sum")))
        cpu_limit = float(self.rc.get("idle_cpu_pct", 2))
        net_limit_mb = float(self.rc.get("idle_network_mb_per_day", 5))

        def evaluate():
            res = []
            for iid, itype, tags, qc, qn in running:
                cpu = m.max(qc)
                vals = m.get(qn)
                if cpu is None or len(m.get(qc)) < self.days - 1:
                    continue  # not enough history (new instance or metrics missing)
                net_mb_day = (sum(vals) / max(1, len(vals))) / 1e6 if vals else 0
                if cpu < cpu_limit and net_mb_day < net_limit_mb:
                    cost, src = self.cost(iid)
                    res.append(self._mk(ctx, service="EC2", resource_type="instance", resource_id=iid, name=tags.get("Name", ""),
                                        reason=f"Running {itype} with max CPU {cpu:.1f}% and {net_mb_day:.1f} MB/day network out over {self.days} days.",
                                        idle_days=self.days, monthly_cost=cost, cost_source=src, action="stop", tags=tags,
                                        command=f"aws ec2 stop-instances --instance-ids {iid} --region {ctx[2]}"))
            return res
        return out + [] if not running else (lambda: out + evaluate())

    def _eip(self, sess, ctx, m):
        ec2 = sess.client("ec2", region_name=ctx[2])
        out = []
        for a in ec2.describe_addresses().get("Addresses", []):
            tags = _tags(a.get("Tags"))
            if a.get("AssociationId") or self._skip(tags):
                continue
            rid = a.get("AllocationId") or a.get("PublicIp")
            cost, src = self.cost(rid, a.get("PublicIp", ""), estimate=PRICE["eip_hour"] * HOURS_MONTH)
            out.append(self._mk(ctx, service="EC2", resource_type="elastic-ip", resource_id=rid, name=a.get("PublicIp", ""),
                                reason="Elastic IP not associated with any instance or network interface.", idle_days=None,
                                monthly_cost=cost, cost_source=src, action="delete", tags=tags,
                                command=f"aws ec2 release-address --allocation-id {rid} --region {ctx[2]}"))
        return out

    def _elb(self, sess, ctx, m):
        region = ctx[2]
        elb = sess.client("elbv2", region_name=region)
        lbs = _paginate(elb, "describe_load_balancers", "LoadBalancers")
        items = []
        for lb in lbs:
            if lb.get("Type") not in ("application", "network"):
                continue
            age = _age_days(lb.get("CreatedTime"))
            if age is not None and age < self.min_age:
                continue
            arn = lb["LoadBalancerArn"]
            dim = arn.split(":loadbalancer/")[-1]
            healthy = 0
            try:
                tgs = _paginate(elb, "describe_target_groups", "TargetGroups", LoadBalancerArn=arn)
            except Exception as e:  # noqa: BLE001 - "TargetGroupNotFound" = LB has no target groups
                if "TargetGroupNotFound" not in str(e):
                    raise
                tgs = []
            for tg in tgs:
                th = elb.describe_target_health(TargetGroupArn=tg["TargetGroupArn"]).get("TargetHealthDescriptions", [])
                healthy += sum(1 for t in th if t.get("TargetHealth", {}).get("State") == "healthy")
            if lb["Type"] == "application":
                q = m.add(f"alb_{dim}", "AWS/ApplicationELB", "RequestCount", {"LoadBalancer": dim}, "Sum")
            else:
                q = m.add(f"nlb_{dim}", "AWS/NetworkELB", "NewFlowCount", {"LoadBalancer": dim}, "Sum")
            items.append((lb, arn, healthy, q))
        # classic
        classic = []
        try:
            clb = sess.client("elb", region_name=region)
            for lb in _paginate(clb, "describe_load_balancers", "LoadBalancerDescriptions"):
                q = m.add(f"clb_{lb['LoadBalancerName']}", "AWS/ELB", "RequestCount", {"LoadBalancerName": lb["LoadBalancerName"]}, "Sum")
                classic.append((lb, q))
        except Exception:  # noqa: BLE001
            pass

        def evaluate():
            res = []
            for lb, arn, healthy, q in items:
                traffic = m.sum(q)
                if traffic == 0 or healthy == 0:
                    why = "no requests" if traffic == 0 else "no healthy targets"
                    hourly = PRICE["alb_hour"] if lb["Type"] == "application" else PRICE["nlb_hour"]
                    cost, src = self.cost(arn, estimate=hourly * HOURS_MONTH)
                    res.append(self._mk(ctx, service="ELB", resource_type=f"{lb['Type']}-lb", resource_id=lb["LoadBalancerName"], name=lb["LoadBalancerName"], arn=arn,
                                        reason=f"{lb['Type'].upper()[:3]} load balancer with {why} in {self.days} days ({healthy} healthy targets).",
                                        idle_days=self.days, monthly_cost=cost, cost_source=src, action="delete",
                                        command=f"aws elbv2 delete-load-balancer --load-balancer-arn {arn} --region {region}"))
            for lb, q in classic:
                inst = len(lb.get("Instances", []))
                if m.sum(q) == 0 or inst == 0:
                    cost, src = self.cost(lb["LoadBalancerName"], estimate=PRICE["clb_hour"] * HOURS_MONTH)
                    res.append(self._mk(ctx, service="ELB", resource_type="classic-lb", resource_id=lb["LoadBalancerName"], name=lb["LoadBalancerName"],
                                        reason=f"Classic load balancer with {'no requests' if m.sum(q) == 0 else 'no instances'} in {self.days} days.",
                                        idle_days=self.days, monthly_cost=cost, cost_source=src, action="delete",
                                        command=f"aws elb delete-load-balancer --load-balancer-name {lb['LoadBalancerName']} --region {region}"))
            return res
        return evaluate if (items or classic) else []

    def _nat(self, sess, ctx, m):
        ec2 = sess.client("ec2", region_name=ctx[2])
        items = []
        for n in _paginate(ec2, "describe_nat_gateways", "NatGateways", Filter=[{"Name": "state", "Values": ["available"]}]):
            tags = _tags(n.get("Tags"))
            age = _age_days(n.get("CreateTime"))
            if self._skip(tags) or (age is not None and age < self.min_age):
                continue
            items.append((n, tags, m.add(f"nat_{n['NatGatewayId']}", "AWS/NATGateway", "BytesOutToDestination", {"NatGatewayId": n["NatGatewayId"]}, "Sum")))

        def evaluate():
            res = []
            for n, tags, q in items:
                if m.sum(q) < 1e6:  # < 1 MB in the whole window
                    nid = n["NatGatewayId"]
                    cost, src = self.cost(nid, estimate=PRICE["nat_hour"] * HOURS_MONTH)
                    res.append(self._mk(ctx, service="VPC", resource_type="nat-gateway", resource_id=nid, name=tags.get("Name", ""),
                                        reason=f"NAT gateway carried no traffic in {self.days} days.", idle_days=self.days,
                                        monthly_cost=cost, cost_source=src, action="delete", tags=tags,
                                        command=f"aws ec2 delete-nat-gateway --nat-gateway-id {nid} --region {ctx[2]}"))
            return res
        return evaluate if items else []

    def _rds(self, sess, ctx, m):
        rds = sess.client("rds", region_name=ctx[2])
        out, items = [], []
        for db in _paginate(rds, "describe_db_instances", "DBInstances"):
            tags = _tags(db.get("TagList"))
            if self._skip(tags):
                continue
            dbid, arn = db["DBInstanceIdentifier"], db.get("DBInstanceArn", "")
            if db.get("DBInstanceStatus") == "stopped":
                gib = db.get("AllocatedStorage", 0)
                cost, src = self.cost(arn, dbid, estimate=gib * 0.115)
                out.append(self._mk(ctx, service="RDS", resource_type="db-instance", resource_id=dbid, name=dbid, arn=arn,
                                    reason=f"Stopped {db.get('DBInstanceClass')}; storage ({gib} GiB) is still billed and AWS restarts stopped instances after 7 days.",
                                    idle_days=None, monthly_cost=cost, cost_source=src, action="delete", tags=tags,
                                    command=f"aws rds delete-db-instance --db-instance-identifier {dbid} --final-db-snapshot-identifier {dbid}-final --region {ctx[2]}"))
            elif db.get("DBInstanceStatus") == "available" and (_age_days(db.get("InstanceCreateTime")) or 999) >= self.min_age:
                items.append((db, tags, m.add(f"rds_{dbid}", "AWS/RDS", "DatabaseConnections", {"DBInstanceIdentifier": dbid}, "Maximum")))

        def evaluate():
            res = []
            for db, tags, q in items:
                if m.get(q) and m.max(q) == 0:
                    dbid, arn = db["DBInstanceIdentifier"], db.get("DBInstanceArn", "")
                    cost, src = self.cost(arn, dbid)
                    res.append(self._mk(ctx, service="RDS", resource_type="db-instance", resource_id=dbid, name=dbid, arn=arn,
                                        reason=f"{db.get('DBInstanceClass')} {db.get('Engine')} had zero connections in {self.days} days.",
                                        idle_days=self.days, monthly_cost=cost, cost_source=src, action="delete", tags=tags,
                                        command=f"aws rds delete-db-instance --db-instance-identifier {dbid} --final-db-snapshot-identifier {dbid}-final --region {ctx[2]}"))
            return res
        return (lambda: out + evaluate()) if items else out

    def _elasticache(self, sess, ctx, m):
        ec = sess.client("elasticache", region_name=ctx[2])
        items = []
        for c in _paginate(ec, "describe_cache_clusters", "CacheClusters"):
            if c.get("CacheClusterStatus") != "available" or (_age_days(c.get("CacheClusterCreateTime")) or 999) < self.min_age:
                continue
            items.append((c, m.add(f"ec_{c['CacheClusterId']}", "AWS/ElastiCache", "CurrConnections", {"CacheClusterId": c["CacheClusterId"]}, "Maximum")))

        def evaluate():
            res = []
            for c, q in items:
                # Redis keeps a couple of internal connections; treat <= 2 as idle
                if m.get(q) and m.max(q) <= 2:
                    cid = c["CacheClusterId"]
                    cost, src = self.cost(c.get("ARN", ""), cid)
                    res.append(self._mk(ctx, service="ElastiCache", resource_type="cache-cluster", resource_id=cid, name=c.get("ReplicationGroupId") or cid, arn=c.get("ARN", ""),
                                        reason=f"{c.get('CacheNodeType')} {c.get('Engine')} had no client connections in {self.days} days.",
                                        idle_days=self.days, monthly_cost=cost, cost_source=src, action="delete",
                                        command=(f"aws elasticache delete-replication-group --replication-group-id {c['ReplicationGroupId']} --final-snapshot-identifier {c['ReplicationGroupId']}-final --region {ctx[2]}"
                                                 if c.get("ReplicationGroupId") else f"aws elasticache delete-cache-cluster --cache-cluster-id {cid} --region {ctx[2]}")))
            # one finding per replication group
            seen, uniq = set(), []
            for r in res:
                if r.name not in seen:
                    seen.add(r.name)
                    uniq.append(r)
            return uniq
        return evaluate if items else []

    def _dynamodb(self, sess, ctx, m):
        ddb = sess.client("dynamodb", region_name=ctx[2])
        items = []
        for t in _paginate(ddb, "list_tables", "TableNames"):
            d = ddb.describe_table(TableName=t)["Table"]
            if d.get("BillingModeSummary", {}).get("BillingMode") == "PAY_PER_REQUEST":
                continue
            pt = d.get("ProvisionedThroughput", {})
            if not (pt.get("ReadCapacityUnits") or pt.get("WriteCapacityUnits")):
                continue
            items.append((d, m.add(f"ddbr_{t}", "AWS/DynamoDB", "ConsumedReadCapacityUnits", {"TableName": t}, "Sum"),
                          m.add(f"ddbw_{t}", "AWS/DynamoDB", "ConsumedWriteCapacityUnits", {"TableName": t}, "Sum")))

        def evaluate():
            res = []
            for d, qr, qw in items:
                if m.sum(qr) == 0 and m.sum(qw) == 0:
                    t, pt = d["TableName"], d["ProvisionedThroughput"]
                    est = pt.get("ReadCapacityUnits", 0) * 0.00013 * HOURS_MONTH + pt.get("WriteCapacityUnits", 0) * 0.00065 * HOURS_MONTH
                    cost, src = self.cost(d.get("TableArn", ""), t, estimate=est)
                    res.append(self._mk(ctx, service="DynamoDB", resource_type="table", resource_id=t, name=t, arn=d.get("TableArn", ""),
                                        reason=f"Provisioned table ({pt.get('ReadCapacityUnits')} RCU / {pt.get('WriteCapacityUnits')} WCU) with zero reads and writes in {self.days} days.",
                                        idle_days=self.days, monthly_cost=cost, cost_source=src, action="review",
                                        command=f"aws dynamodb update-table --table-name {t} --billing-mode PAY_PER_REQUEST --region {ctx[2]}"))
            return res
        return evaluate if items else []

    def _lambda(self, sess, ctx, m):
        if not self.rc.get("include_lambda", True):
            return []
        lam = sess.client("lambda", region_name=ctx[2])
        items = []
        for f in _paginate(lam, "list_functions", "Functions"):
            if (_age_days(f.get("LastModified")) or 999) < 30:
                continue
            items.append((f, m.add(f"lam_{f['FunctionName']}", "AWS/Lambda", "Invocations", {"FunctionName": f["FunctionName"]}, "Sum")))

        def evaluate():
            res = []
            for f, q in items:
                if m.sum(q) == 0:
                    fn = f["FunctionName"]
                    cost, src = self.cost(f.get("FunctionArn", ""), fn)
                    res.append(self._mk(ctx, service="Lambda", resource_type="function", resource_id=fn, name=fn, arn=f.get("FunctionArn", ""),
                                        reason=f"Zero invocations in {self.days} days (last modified {_age_days(f.get('LastModified'))} days ago). Clean-up item; usually little or no cost.",
                                        idle_days=self.days, monthly_cost=cost, cost_source=src, action="review",
                                        command=f"aws lambda delete-function --function-name {fn} --region {ctx[2]}"))
            return res
        return evaluate if items else []

    def _logs(self, sess, ctx, m):
        logs = sess.client("logs", region_name=ctx[2])
        out = []
        min_gb = float(self.rc.get("log_group_min_gb", 50))
        for g in _paginate(logs, "describe_log_groups", "logGroups"):
            gb = g.get("storedBytes", 0) / 1e9
            if g.get("retentionInDays") or gb < min_gb:
                continue
            name = g["logGroupName"]
            cost, src = self.cost(g.get("arn", ""), name, estimate=gb * PRICE["logs_gb_month"])
            out.append(self._mk(ctx, service="CloudWatch", resource_type="log-group", resource_id=name, name=name, arn=g.get("arn", ""),
                                reason=f"Log group keeps data forever ({gb:,.0f} GB stored). Setting a retention period removes old data.",
                                idle_days=None, monthly_cost=cost, cost_source=src, action="review",
                                command=f"aws logs put-retention-policy --log-group-name {name} --retention-in-days 90 --region {ctx[2]}"))
        return out


def cur_resource_costs(cur, asof, days: int = 30) -> dict[str, float]:
    """Monthly cost per resource ID from the CUR (last `days` days, scaled to 30)."""
    if cur is None or not cur.loaded:
        return {}
    df = cur.q("""
        SELECT line_item_resource_id rid, sum(effective_cost) c FROM cur
        WHERE line_item_resource_id IS NOT NULL AND line_item_resource_id <> ''
          AND CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ?
        GROUP BY 1
    """, [asof - timedelta(days=days - 1), asof])
    return {str(r): float(c) / days * 30 for r, c in zip(df["rid"], df["c"])}


def cur_account_regions(cur, asof, days: int = 30) -> dict[str, list[str]]:
    if cur is None or not cur.loaded:
        return {}
    # only regions with spend on services the scanner checks (EC2/EBS/EIP/NAT/ELB/RDS/ElastiCache/DynamoDB/Lambda/Logs);
    # regions with just Config / CloudTrail / GuardDuty charges (often SCP-blocked) are skipped
    df = cur.q("""
        SELECT line_item_usage_account_id a, region r, sum(effective_cost) c FROM cur
        WHERE CAST(line_item_usage_start_date AS DATE) BETWEEN ? AND ? AND region IS NOT NULL AND region <> 'global'
          AND line_item_product_code IN ('AmazonEC2','AmazonVPC','AWSELB','AmazonRDS','AmazonElastiCache','AmazonDynamoDB','AWSLambda','AmazonCloudWatch')
        GROUP BY 1,2 HAVING sum(effective_cost) > 1
    """, [asof - timedelta(days=days - 1), asof])
    out: dict[str, list[str]] = {}
    for a, r in zip(df["a"], df["r"]):
        out.setdefault(str(a), []).append(str(r))
    return out
