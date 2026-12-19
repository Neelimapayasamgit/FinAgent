"""Unused-resource scanner against mocked AWS (moto): management + one linked account."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
moto = pytest.importorskip("moto")

from finagent.aws.resources import ResourceScanner  # noqa: E402
from finagent.config import DEFAULTS, _merge  # noqa: E402

REGION = "us-east-1"


@pytest.fixture
def aws_env(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with moto.mock_aws():
        yield


def _child_session(account_id: str):
    import boto3
    c = boto3.client("sts", region_name=REGION).assume_role(RoleArn=f"arn:aws:iam::{account_id}:role/FinAgentReadOnly", RoleSessionName="setup")["Credentials"]
    return boto3.Session(aws_access_key_id=c["AccessKeyId"], aws_secret_access_key=c["SecretAccessKey"], aws_session_token=c["SessionToken"], region_name=REGION)


def test_scan_management_and_child_accounts(aws_env):
    import boto3
    org = boto3.client("organizations", region_name=REGION)
    org.create_organization(FeatureSet="ALL")
    child = org.create_account(AccountName="data-platform", Email="dp@example.com")["CreateAccountStatus"]["AccountId"]
    me = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]

    # management account: unattached volume (priced from CUR) + unassociated EIP + one ignored volume
    ec2 = boto3.client("ec2", region_name=REGION)
    vol = ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=50, VolumeType="gp2")["VolumeId"]
    ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=10, VolumeType="gp3",
                      TagSpecifications=[{"ResourceType": "volume", "Tags": [{"Key": "finagent:ignore", "Value": "true"}]}])
    eip = ec2.allocate_address(Domain="vpc")["AllocationId"]

    # linked account: stopped instance + ALB without targets
    cs = _child_session(child)
    cec2 = cs.client("ec2")
    ami = cec2.describe_images(Owners=["amazon"])["Images"][0]["ImageId"]
    iid = cec2.run_instances(ImageId=ami, MinCount=1, MaxCount=1, InstanceType="t3.medium")["Instances"][0]["InstanceId"]
    cec2.stop_instances(InstanceIds=[iid])
    vpc = cec2.describe_vpcs()["Vpcs"][0]["VpcId"]
    subnets = [s["SubnetId"] for s in cec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc]}])["Subnets"]][:2]
    cs.client("elbv2").create_load_balancer(Name="old-alb", Subnets=subnets, Type="application")

    cfg = _merge(DEFAULTS, {"resource_scan": {"regions": [REGION], "unattached_min_days": 0, "stopped_days": 0, "lookback_days": 14, "min_resource_age_days": 0},
                            "aws": {"account_names": {me: "management-acct"}}})
    sc = ResourceScanner(cfg, resource_costs={vol: 12.34})
    found = sc.scan()
    by_id = {f.resource_id: f for f in found}

    assert vol in by_id and by_id[vol].monthly_cost == 12.34 and by_id[vol].cost_source == "cur"
    assert by_id[vol].account_name == "management-acct"
    assert eip in by_id and by_id[eip].cost_source == "estimate" and by_id[eip].monthly_cost == pytest.approx(3.65)
    assert iid in by_id and by_id[iid].account_id == child and by_id[iid].action == "delete"
    assert "old-alb" in by_id and by_id["old-alb"].account_id == child
    assert ("no healthy targets" in by_id["old-alb"].reason) or ("no requests" in by_id["old-alb"].reason)
    assert sc.errors == []
    assert all(f.resource_id != "" for f in found)
    # ignored volume excluded
    assert not any(f.service == "EBS" and f.resource_type == "volume" and f.resource_id != vol for f in found)
    assert {f.account_id for f in found} == {me, child}
    assert all("delete" in f.command or "release" in f.command or "terminate" in f.command for f in found if f.action == "delete")


def test_assume_role_failure_is_reported(aws_env, monkeypatch):
    cfg = _merge(DEFAULTS, {"resource_scan": {"accounts": ["999999999999"], "regions": [REGION]}})
    sc = ResourceScanner(cfg)
    monkeypatch.setattr(sc, "session_for", lambda a, me: (_ for _ in ()).throw(RuntimeError("AccessDenied")))
    assert sc.scan() == []
    assert any("cannot assume role" in e for e in sc.errors)


def _legacy_parquet_bucket(s3, bucket, key_prefix):
    """Same layout as a typical payer bucket: legacy Parquet CUR + date-range manifest folders + noise."""
    import io
    import json
    import pyarrow as pa
    import pyarrow.parquet as pq
    s3.create_bucket(Bucket=bucket)
    for per, (y, m) in {"2026-11": ("2026", "11"), "2026-12": ("2026", "12")}.items():
        t = pa.table({"line_item_usage_start_date": pa.array([f"{y}-{m}-05T00:00:00"]).cast(pa.timestamp("ms")),
                      "line_item_usage_account_id": ["999999999999"], "line_item_product_code": ["AmazonEC2"],
                      "line_item_line_item_type": ["Usage"], "line_item_unblended_cost": [10.0]})
        buf = io.BytesIO(); pq.write_table(t, buf)
        key = f"{key_prefix}Cost-and-Usage-Report/year={y}/month={int(m)}/Cost-and-Usage-Report-00001.snappy.parquet"
        s3.put_object(Bucket=bucket, Key=key, Body=buf.getvalue())
        end = "20270101" if m == "12" else f"{y}{int(m)+1:02d}01"
        s3.put_object(Bucket=bucket, Key=f"{key_prefix}{y}{m}01-{end}/Cost-and-Usage-Report-Manifest.json", Body=json.dumps({"reportKeys": [key]}).encode())
    for i in range(30):  # unrelated objects that must not be listed
        s3.put_object(Bucket=bucket, Key=f"AWSLogs/999999999999/CloudTrail/x{i}.json.gz", Body=b"x")


def test_targeted_listing_legacy_parquet(aws_env, tmp_path):
    import boto3
    from finagent.aws.cur import CurSource
    s3 = boto3.client("s3", region_name=REGION)
    _legacy_parquet_bucket(s3, "cur-bucket", "999999999999/cur/Cost-and-Usage-Report/")
    cfg = _merge(DEFAULTS, {"aws": {"cur": {"source": "s3", "bucket": "cur-bucket", "prefix": "999999999999/cur/Cost-and-Usage-Report/"}}})
    src = CurSource(cfg, cache_dir=str(tmp_path / "c"))
    got = src.files_for_periods(["2026-11", "2026-12"])
    assert {p: [f.key.split("/")[-2] for f in fs] for p, fs in got.items()} == {"2026-11": ["month=11"], "2026-12": ["month=12"]}
    assert src._listing is None                       # never listed the whole bucket
    assert all("CloudTrail" not in f.key for fs in got.values() for f in fs)


def test_access_denied_gives_clear_error(aws_env, tmp_path, monkeypatch):
    import boto3
    from finagent.aws.cur import CurSource
    s3 = boto3.client("s3", region_name=REGION)
    _legacy_parquet_bucket(s3, "cur-bucket", "p/")
    cfg = _merge(DEFAULTS, {"aws": {"cur": {"source": "s3", "bucket": "cur-bucket", "prefix": "p/"}}})
    src = CurSource(cfg, cache_dir=str(tmp_path / "c"))
    from botocore.exceptions import ClientError
    def deny(*a, **k):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject")
    monkeypatch.setattr(src.s3, "get_object", deny)
    with pytest.raises(PermissionError, match="s3:GetObject"):
        src.files_for_periods(["2026-11"])


def test_sso_mode_gets_credentials_per_account(tmp_path, monkeypatch):
    """One cached SSO login -> GetRoleCredentials for each linked account with the same permission set."""
    import hashlib
    import json
    import boto3
    (tmp_path / ".aws" / "sso" / "cache").mkdir(parents=True)
    (tmp_path / ".aws" / "config").write_text(
        "[sso-session s]\nsso_start_url = https://d-123.awsapps.com/start\nsso_region = us-east-1\n\n"
        "[profile finagent]\nsso_session = s\nsso_account_id = 999999999999\nsso_role_name = FinAgentRead\nregion = us-east-1\n")
    key = hashlib.sha1(b"s").hexdigest()
    (tmp_path / ".aws" / "sso" / "cache" / f"{key}.json").write_text(json.dumps(
        {"startUrl": "https://d-123.awsapps.com/start", "region": "us-east-1", "accessToken": "TOKEN", "expiresAt": "2099-01-01T00:00:00Z"}))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / ".aws" / "config"))
    calls = []

    class FakeSSO:
        def get_role_credentials(self, roleName, accountId, accessToken):
            calls.append((roleName, accountId, accessToken))
            return {"roleCredentials": {"accessKeyId": "AK" + accountId, "secretAccessKey": "s", "sessionToken": "t"}}

    real_client = boto3.client
    monkeypatch.setattr(boto3, "client", lambda svc, *a, **k: FakeSSO() if svc == "sso" else real_client(svc, *a, **k))
    cfg = _merge(DEFAULTS, {"resource_scan": {"sso": {"profile": "finagent"}}})
    sc = ResourceScanner(cfg)
    s1 = sc.session_for("111111111111", me="999999999999")
    s2 = sc.session_for("222222222222", me="999999999999")
    assert calls == [("FinAgentRead", "111111111111", "TOKEN"), ("FinAgentRead", "222222222222", "TOKEN")]
    assert s1.get_credentials().access_key == "AK111111111111" and s2.get_credentials().access_key == "AK222222222222"


def test_error_summary_groups_blocked_regions_and_denied_checks():
    from botocore.exceptions import ClientError
    cfg = _merge(DEFAULTS, {})
    sc = ResourceScanner(cfg)
    deny = lambda op: ClientError({"Error": {"Code": "UnauthorizedOperation", "Message": "You are not authorized to perform this operation"}}, op)  # noqa: E731
    for acct in ("Security", "SharedNetwork", "Workload-DEV"):
        for region in ("ap-northeast-3", "us-west-1"):
            for chk in ("ebs", "ec2", "eip", "elb", "nat", "rds", "elasticache", "dynamodb", "logs"):
                sc._check_error(("1", acct, region), chk, deny(chk))
    for acct in ("Workload-UAT", "Workload-DEV"):
        for region in ("us-east-1", "eu-central-1", "ap-south-1"):
            sc._check_error(("2", acct, region), "lambda", ClientError({"Error": {"Code": "AccessDeniedException", "Message": "AccessDenied"}}, "ListFunctions"))
    sc._summarize_errors()
    assert len(sc.errors) == 2
    assert "ap-northeast-3 (3 accounts)" in sc.errors[0] and "us-west-1 (3 accounts)" in sc.errors[0]
    assert "lambda check denied in Workload-DEV, Workload-UAT (3 regions)" in sc.errors[1] and "lambda:ListFunctions" in sc.errors[1]


def test_exclude_regions():
    cfg = _merge(DEFAULTS, {"resource_scan": {"exclude_regions": ["us-west-1"]}})
    sc = ResourceScanner(cfg, account_regions={"1": ["us-east-1", "us-west-1", "eu-central-1"]})
    assert sc.regions_for("1") == ["us-east-1", "eu-central-1"]
