"""SDK-shaped fakes for the AWS quota reader: every request is validated against botocore's own service
model, and responses use the documented shapes (paginated with NextToken where the API is).

A ``Scenario`` describes one account and region: its applied quotas, CloudWatch usage samples, the
region's instances, reservations, Spot requests and volumes, and the EKS pipeline node group.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import botocore.session
from botocore import xform_name
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator

from app.adapters.compute import ec2_quota

_SESSION = botocore.session.get_session()
_SERVICE_MODEL_NAMES = {"service-quotas": "service-quotas"}

ACCOUNT = "043671579834"
REGION = "us-west-1"
CLUSTER = "bioaf-acme-c0ffee"
ARN = f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{CLUSTER}"
CREATED = "2026-12-01T10:00:00+00:00"
# The current time, so samples are fresh both for reads given ``now`` and for the adapter (real clock).
NOW = datetime.now(timezone.utc).replace(microsecond=0)

CONFIG = {
    "aws_region": REGION,
    "aws_account_id": ACCOUNT,
    "gke_cluster_name": CLUSTER,
    "aws_eks_endpoint_snapshot": (
        '{"cluster_arn": "%s", "created_at": "%s", "endpoint_public_access": false,'
        ' "endpoint_private_access": true, "public_access_cidrs": []}' % (ARN, CREATED)
    ),
}

VCPUS = {"r5.4xlarge": 16, "m5.2xlarge": 8, "t3.large": 2, "c5.xlarge": 4, "g5.xlarge": 4, "r5.2xlarge": 8}


def client_error(code: str, status: int = 400, op: str = "Op") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}}, op)


def usage_metric(cls: str) -> dict:
    """The UsageMetric Service Quotas advertises for an EC2 vCPU quota."""
    return {
        "MetricNamespace": "AWS/Usage",
        "MetricName": "ResourceCount",
        "MetricDimensions": {"Service": "EC2", "Type": "Resource", "Resource": "vCPU", "Class": cls},
        "MetricStatisticRecommendation": "Maximum",
    }


def instance(
    instance_id,
    instance_type,
    *,
    spot=False,
    state="running",
    launched=None,
    volumes=(),
    reservation=None,
    pool=False,
    spot_request=None,
):
    item = {
        "InstanceId": instance_id,
        "InstanceType": instance_type,
        "State": {"Name": state},
        "LaunchTime": launched or NOW - timedelta(hours=1),
        "Tags": [
            {"Key": "eks:cluster-name", "Value": CLUSTER},
            {"Key": "eks:nodegroup-name", "Value": "bioaf-pipelines"},
        ]
        if pool
        else [],
        "BlockDeviceMappings": [
            {"DeviceName": f"/dev/xvd{chr(97 + n)}", "Ebs": {"VolumeId": vid, "DeleteOnTermination": keep}}
            for n, (vid, keep) in enumerate(volumes)
        ],
    }
    if spot:
        item["InstanceLifecycle"] = "spot"
    if reservation:
        item["CapacityReservationId"] = reservation
    if spot_request:
        item["SpotInstanceRequestId"] = spot_request
    return item


def volume(volume_id, volume_type, size, state="in-use", attachments=None):
    """A volume; without explicit ``attachments`` the fake derives them from the instances' block devices."""
    item = {"VolumeId": volume_id, "VolumeType": volume_type, "Size": size, "State": state}
    if attachments is not None:
        item["Attachments"] = attachments
    return item


def attachment(instance_id, *, delete_on_termination=True, state="attached"):
    return {"InstanceId": instance_id, "State": state, "DeleteOnTermination": delete_on_termination}


def reservation(reservation_id, instance_type, total, available, state="active", owner=ACCOUNT):
    return {
        "CapacityReservationId": reservation_id,
        "OwnerId": owner,
        "InstanceType": instance_type,
        "TotalInstanceCount": total,
        "AvailableInstanceCount": available,
        "State": state,
    }


def spot_request(request_id, instance_type, state="open", instance_id=None):
    item = {"SpotInstanceRequestId": request_id, "State": state, "LaunchSpecification": {"InstanceType": instance_type}}
    if instance_id:
        item["InstanceId"] = instance_id
    return item


@dataclass
class Scenario:
    quotas: dict = field(
        default_factory=lambda: {
            ec2_quota.ON_DEMAND_STANDARD_VCPU: {"Value": 256.0, "UsageMetric": usage_metric("Standard/OnDemand")},
            ec2_quota.SPOT_STANDARD_VCPU: {"Value": 128.0, "UsageMetric": usage_metric("Standard/Spot")},
            ec2_quota.GP3_STORAGE: {"Value": 50.0},
            ec2_quota.GP2_STORAGE: {"Value": 50.0},
        }
    )
    # CloudWatch samples by the metric's Class dimension: (timestamp, value) pairs, newest first.
    samples: dict = field(
        default_factory=lambda: {
            "Standard/OnDemand": [(NOW - timedelta(minutes=2), 10.0)],
            "Standard/Spot": [(NOW - timedelta(minutes=2), 48.0)],
        }
    )
    metric_status: str = "Complete"
    instances: list = field(default_factory=list)
    reservations: list = field(default_factory=list)
    spot_requests: list = field(default_factory=list)
    volumes: list = field(default_factory=list)
    nodegroup: dict | None = field(default_factory=lambda: {"asgs": ["eks-pipelines-asg"]})
    asg_instances: dict = field(default_factory=lambda: {"eks-pipelines-asg": []})
    caller_account: str = ACCOUNT
    live_created: str = "2026-12-01T10:00:00.250000+00:00"
    page_size: int = 1000
    # Auto Scaling lifecycle state by instance (default InService).
    asg_lifecycle: dict = field(default_factory=dict)
    # Fields a describe-by-ID returns differently from the region listing (a resource that changed between reads).
    by_id_overrides: dict = field(default_factory=dict)
    # Instances an Auto Scaling group names that EC2 does not describe.
    undescribed: set = field(default_factory=set)
    launch_volume_type: str | None = "gp2"
    launch_image_id: str | None = None  # the launch template names an AMI (its root mapping is then read)
    # Response fields EKS and Auto Scaling document as optional, omitted: "nodegroup.resources",
    # "nodegroup.autoScalingGroups", or "asg.Instances:<asg name>".
    omitted: set = field(default_factory=set)
    failures: dict = field(default_factory=dict)  # "service.method" -> exception
    calls: list = field(default_factory=list)


class _Client:
    def __init__(self, scenario: Scenario, service: str):
        self._s = scenario
        self._service = service
        model = _SESSION.get_service_model(_SERVICE_MODEL_NAMES.get(service, service))
        self._ops = {xform_name(name): model.operation_model(name) for name in model.operation_names}

    def __getattr__(self, method):
        if method.startswith("_") or method not in self._ops:
            raise AttributeError(method)

        def call(**params):
            report = ParamValidator().validate(params, self._ops[method].input_shape)
            assert not report.has_errors(), report.generate_report()
            self._s.calls.append(f"{self._service}.{method}")
            failure = self._s.failures.get(f"{self._service}.{method}")
            if failure is not None:
                raise failure
            return getattr(self, f"_{method}")(**params)

        return call

    # -- paging ---------------------------------------------------------------------------------

    def _page(self, items, key, NextToken=None, wrap=None):
        start = int(NextToken or 0)
        chunk = items[start : start + self._s.page_size]
        out = {key: wrap(chunk) if wrap else chunk}
        if start + self._s.page_size < len(items):
            out["NextToken"] = str(start + self._s.page_size)
        return out

    @staticmethod
    def _filter(items, filters, attr):
        for f in filters or []:
            values = set(f["Values"])
            items = [i for i in items if attr(i, f["Name"]) in values]
        return items

    # -- sts / eks / autoscaling ----------------------------------------------------------------

    def _get_caller_identity(self):
        return {"Account": self._s.caller_account, "Arn": "arn:aws:sts::x:assumed-role/bioaf-app/i", "UserId": "x"}

    def _describe_cluster(self, name):
        return {"cluster": {"name": name, "arn": ARN, "createdAt": self._s.live_created}}

    def _describe_nodegroup(self, clusterName, nodegroupName):
        if self._s.nodegroup is None:
            raise client_error("ResourceNotFoundException", 404)
        group = {"nodegroupName": nodegroupName}
        if "nodegroup.resources" not in self._s.omitted:
            group["resources"] = {}
            if "nodegroup.autoScalingGroups" not in self._s.omitted:
                group["resources"]["autoScalingGroups"] = [{"name": n} for n in self._s.nodegroup["asgs"]]
        return {"nodegroup": group}

    def _describe_auto_scaling_groups(self, AutoScalingGroupNames):
        groups = []
        for n in AutoScalingGroupNames:
            if n not in self._s.asg_instances:
                continue
            group = {"AutoScalingGroupName": n, "LaunchTemplate": {"LaunchTemplateId": "lt-0eks", "Version": "1"}}
            if f"asg.Instances:{n}" not in self._s.omitted:
                group["Instances"] = [
                    {"InstanceId": i, "LifecycleState": self._s.asg_lifecycle.get(i, "InService")}
                    for i in self._s.asg_instances.get(n, [])
                ]
            groups.append(group)
        return {"AutoScalingGroups": groups}

    # -- service quotas / cloudwatch ------------------------------------------------------------

    def _get_service_quota(self, ServiceCode, QuotaCode):
        quota = self._s.quotas.get(QuotaCode)
        if quota is None:
            raise client_error("NoSuchResourceException")
        if isinstance(quota, Exception):
            raise quota
        return {"Quota": {"ServiceCode": ServiceCode, "QuotaCode": QuotaCode, "Unit": "None", **copy.deepcopy(quota)}}

    def _get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy=None, NextToken=None):
        (query,) = MetricDataQueries
        dims = {d["Name"]: d["Value"] for d in query["MetricStat"]["Metric"]["Dimensions"]}
        samples = [(t, v) for t, v in self._s.samples.get(dims.get("Class"), []) if StartTime <= t <= EndTime]
        return {
            "MetricDataResults": [
                {
                    "Id": query["Id"],
                    "Label": "usage",
                    "Timestamps": [t for t, _ in samples],
                    "Values": [v for _, v in samples],
                    "StatusCode": self._s.metric_status,
                }
            ]
        }

    # -- ec2 --------------------------------------------------------------------------------------

    def _by_id(self, items, filters, id_key):
        if not any(f["Name"] in ("instance-id", "volume-id") for f in filters or []):
            return items
        out = []
        for item in items:
            if item.get(id_key) in self._s.undescribed:
                continue
            out.append({**item, **self._s.by_id_overrides.get(item.get(id_key), {})})
        return out

    def _describe_instances(self, Filters=None, NextToken=None):
        def attr(i, name):
            if name.startswith("tag:"):
                return next((t["Value"] for t in i.get("Tags") or [] if t["Key"] == name[4:]), None)
            return {"instance-state-name": i["State"]["Name"], "instance-id": i.get("InstanceId")}.get(name)

        items = self._by_id(self._filter(self._s.instances, Filters, attr), Filters, "InstanceId")
        return self._page(items, "Reservations", NextToken, wrap=lambda chunk: [{"Instances": chunk}] if chunk else [])

    def _describe_launch_template_versions(self, LaunchTemplateId=None, Versions=None):
        ebs = {"VolumeSize": 100, **({"VolumeType": self._s.launch_volume_type} if self._s.launch_volume_type else {})}
        mapping = {"DeviceName": "/dev/xvda", "Ebs": ebs}
        data = {"BlockDeviceMappings": [mapping]}
        if self._s.launch_image_id:
            data["ImageId"] = self._s.launch_image_id
        return {"LaunchTemplateVersions": [{"LaunchTemplateData": data}]}

    def _describe_images(self, ImageIds=None):
        return {"Images": [{"ImageId": i, "RootDeviceName": "/dev/xvda"} for i in ImageIds or []]}

    def _describe_capacity_reservations(self, Filters=None, NextToken=None):
        items = self._filter(self._s.reservations, Filters, lambda r, n: r.get("State") if n == "state" else None)
        return self._page(items, "CapacityReservations", NextToken)

    def _describe_spot_instance_requests(self, Filters=None, NextToken=None):
        items = self._filter(self._s.spot_requests, Filters, lambda r, n: r.get("State") if n == "state" else None)
        return self._page(items, "SpotInstanceRequests", NextToken)

    def _describe_volumes(self, Filters=None, NextToken=None):
        def attr(v, name):
            return {"volume-type": v["VolumeType"], "volume-id": v.get("VolumeId")}.get(name)

        volumes = [self._attached(v) for v in self._s.volumes]
        items = self._by_id(self._filter(volumes, Filters, attr), Filters, "VolumeId")
        return self._page(items, "Volumes", NextToken)

    def _attached(self, item):
        """A volume with its attachments as EC2 reports them: explicit, or from the live instances' devices."""
        if "Attachments" in item:
            return item
        found = [
            {
                "VolumeId": item.get("VolumeId"),
                "InstanceId": i["InstanceId"],
                "Device": m["DeviceName"],
                "State": "attached",
                "DeleteOnTermination": m["Ebs"]["DeleteOnTermination"],
            }
            for i in self._s.instances
            if i["State"]["Name"] != "terminated"
            for m in i.get("BlockDeviceMappings") or []
            if m["Ebs"]["VolumeId"] == item.get("VolumeId")
        ]
        return {**item, "Attachments": found}

    def _describe_instance_types(self, InstanceTypes=None, NextToken=None):
        items = [{"InstanceType": t, "VCpuInfo": {"DefaultVCpus": VCPUS[t]}} for t in InstanceTypes or [] if t in VCPUS]
        return self._page(items, "InstanceTypes", NextToken)


def clients(scenario: Scenario):
    """The ``clients(service)`` factory the reader takes, over one scenario."""
    built: dict[str, _Client] = {}

    def factory(service: str):
        if service not in built:
            built[service] = _Client(scenario, service)
        return built[service]

    return factory


def eks_adapter(mode_adapter_factory, monkeypatch, scenario: Scenario, config: dict | None = None):
    """A Kubernetes compute provider on EKS whose AWS quota reads go to ``scenario`` through the step 05
    credentials provider. Google credentials and GKE fail loudly if touched."""
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.compute.kubernetes import KubernetesComputeProvider
    from app.adapters.credentials.aws import AwsCredentialContext, AwsCredentialsProvider
    from app.settings_contract import ComputeMode

    monkeypatch.setattr(
        "app.platform.cloud_provider.backend_for", lambda seam: "eks" if seam == "cluster_auth" else "x"
    )
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._ensure_cluster_config_fresh = AsyncMock()
    provider._cluster_config = dict(config or CONFIG)
    provider._get_gke_client = MagicMock(side_effect=AssertionError("no GKE on AWS"))
    monkeypatch.setattr(
        "app.adapters.compute.kubernetes._load_gcp_credentials",
        MagicMock(side_effect=AssertionError("no Google credentials on AWS")),
    )
    monkeypatch.setattr(
        AwsCredentialsProvider,
        "acquire",
        AsyncMock(return_value=AwsCredentialContext(session=object(), region=REGION, source="iam-role")),
    )
    fakes = clients(scenario)
    monkeypatch.setattr(
        AwsCredentialsProvider, "client", lambda self, service, region=None, session=None: fakes(service)
    )
    provider.scenario = scenario
    return provider
