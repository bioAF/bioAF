"""The EKS workload log collector's Kubernetes objects (plan step 12). Pure builders, no SDK.

AWS for Fluent Bit (the same pinned image as the EC2 host collector) runs as a DaemonSet only on the pipeline-head
nodes. It reads the head container's log files read-only from the node, keeps the body opaque, adds this
installation's cluster and the pod's trusted Kubernetes identity (namespace, pod and its UID, container, and the
controlling Job's name and UID from the pod's owner references), and ships to the installation's workload group
with its own IRSA identity. It exports only the container named ``pipeline`` of pods controlled by a Job in the
pipeline namespace; task, init, sidecar and its own output never leave the node.

Owner references and labels are only trustworthy if nothing but the Job controller can write them, and a Job only
if bioAF launched it, but the runner identity holds ``edit`` in the pipeline namespace (and every task pod runs as
the runner). The ValidatingAdmissionPolicy below closes both: in the pipeline namespace, no one except the Job
controller (and the garbage collector) may create or change a pod that claims a Job owner, carries a Job's labels,
or names a container ``pipeline``; and no service account of that namespace may create or change a Job or a
CronJob, so every Job there was created by bioAF's own cluster identity (Nextflow's tasks are plain pods).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

# The one collector definition (review round 3, finding 7): image by digest and the shared output settings.
_COLLECTOR = json.loads((Path(__file__).resolve().parents[2] / "log_collector.json").read_text())
IMAGE = _COLLECTOR["image"]
NAMESPACE = "bioaf-logging"
SERVICE_ACCOUNT = "bioaf-log-collector"
NAME = "bioaf-log-collector"
COMPONENT = "workload-log-collector"
# The head pod's identity has one definition (app.adapters.compute.head_pod); the filter below applies its rule.
from app.adapters.compute.head_pod import HEAD_CONTAINER  # noqa: E402

POLICY_NAME = "bioaf-pipeline-head-identity"
REVISION_ANNOTATION = "bioaf.io/revision"
LABELS = {"app.kubernetes.io/name": NAME, "bioaf.io/managed": "true", "bioaf.io/component": COMPONENT}
# Shared with the EC2 host collector's CloudWatch output (installer/host_log_policy.py): bounded retries, one worker.
OUTPUT_RETRY_LIMIT = int(_COLLECTOR["output"]["retry_limit"])
OUTPUT_WORKERS = int(_COLLECTOR["output"]["workers"])
OUTPUT_TOTAL_LIMIT = str(_COLLECTOR["output"]["storage_total_limit_size"])
# The identities allowed to write a pod's Job ownership in the pipeline namespace.
JOB_WRITERS = (
    "system:serviceaccount:kube-system:job-controller",
    "system:serviceaccount:kube-system:generic-garbage-collector",
)
# Launch authority (review round 2, finding 8; owner disposition: backend identity only). The group bioAF's EKS
# access entry gives the backend (terraform/aws/modules/compute: kubernetes_groups): the only identity that may create
# or change a Job or CronJob in the pipeline namespace. The label every bioAF head pod carries: the admission policy
# binding's UID, assigned by the API server when the binding was created, so a Job made before it cannot carry it.
LAUNCHER_GROUP = "bioaf:launchers"
AUTHORITY_LABEL = "bioaf.io/launch-authority"
JOB_LABELS = (
    "job-name",
    "controller-uid",
    "batch.kubernetes.io/job-name",
    "batch.kubernetes.io/controller-uid",
    AUTHORITY_LABEL,
)
# The pod rules' guard: the same policy also admits Jobs and CronJobs, which carry a pod template, not a pod.
POD_ONLY = "request.kind.kind != 'Pod' || "


def _lua(installation: str, cluster: str, namespace: str, authority: str) -> str:
    return f"""-- bioAF workload log projection (managed by bioAF; plan step 12). The head container's line stays opaque.
local CLUSTER = {json.dumps(cluster)}
local INSTALLATION = {json.dumps(installation)}
local NAMESPACE = {json.dumps(namespace)}
local AUTHORITY = {json.dumps(authority)}

function bioaf_workload(tag, timestamp, record)
  local k = record["kubernetes"]
  if type(k) ~= "table" then return -1, timestamp, record end
  if k["namespace_name"] ~= NAMESPACE or k["container_name"] ~= {json.dumps(HEAD_CONTAINER)} then
    return -1, timestamp, record
  end
  -- Only a pod of a Job bioAF launched under this policy binding: the label is the binding's UID.
  local labels = k["labels"]
  if AUTHORITY == "" or type(labels) ~= "table" or labels["{AUTHORITY_LABEL}"] ~= AUTHORITY then
    return -1, timestamp, record
  end
  -- The head pod rule (head_pod.controlling_job): exactly one controlling Job, with a nonempty name and UID, and a
  -- pod with a nonempty name and UID. Anything incomplete or ambiguous is dropped before the output.
  local owners = k["ownerReferences"] or k["owner_references"]
  local job, job_uid, controllers = nil, nil, 0
  if type(owners) == "table" then
    for _, owner in ipairs(owners) do
      if type(owner) == "table" and owner["kind"] == "Job" and owner["controller"] == true then
        controllers = controllers + 1
        job, job_uid = owner["name"], owner["uid"]
      end
    end
  end
  if controllers ~= 1 or type(job) ~= "string" or job == "" or type(job_uid) ~= "string" or job_uid == "" then
    return -1, timestamp, record
  end
  local pod, pod_uid = k["pod_name"], k["pod_id"]
  if type(pod) ~= "string" or pod == "" or type(pod_uid) ~= "string" or pod_uid == "" then
    return -1, timestamp, record
  end
  local text = record["log"]
  if type(text) ~= "string" then text = "" end
  return 1, timestamp, {{
    log = text,
    stream = record["stream"],
    cluster = CLUSTER,
    installation = INSTALLATION,
    namespace = k["namespace_name"],
    pod = pod,
    pod_uid = pod_uid,
    container = k["container_name"],
    job = job,
    job_uid = job_uid,
  }}
end
"""


def _conf(region: str, group: str, namespace: str) -> str:
    return f"""[SERVICE]
    Flush             1
    Log_Level         warn
    Daemon            off
    HTTP_Server       Off
    storage.path      /var/lib/bioaf-log-collector/buffers
    storage.max_chunks_up 64
    storage.backlog.mem_limit 16M

[INPUT]
    Name              tail
    Tag               kube.*
    Path              /var/log/containers/*_{namespace}_{HEAD_CONTAINER}-*.log
    multiline.parser  cri
    DB                /var/lib/bioaf-log-collector/tail.db
    DB.locking        true
    Read_from_Head    true
    Refresh_Interval  5
    Rotate_Wait       30
    Mem_Buf_Limit     16M
    Skip_Long_Lines   Off
    Buffer_Max_Size   1M
    storage.type      filesystem

[FILTER]
    Name              kubernetes
    Match             kube.*
    Kube_Tag_Prefix   kube.var.log.containers.
    Merge_Log         Off
    Keep_Log          On
    Labels            On
    Annotations       Off
    Owner_References  On
    K8S-Logging.Parser  Off
    K8S-Logging.Exclude Off
    Buffer_Size       256k

[FILTER]
    Name              lua
    Match             kube.*
    script            /fluent-bit/etc/bioaf/workload.lua
    call              bioaf_workload
    time_as_table     Off

[OUTPUT]
    Name              cloudwatch_logs
    Match             kube.*
    region            {region}
    log_group_name    {group}
    log_stream_template $cluster.$namespace.$pod
    log_stream_name   unattributed
    auto_create_group false
    retry_limit       {OUTPUT_RETRY_LIMIT}
    workers           {OUTPUT_WORKERS}
    storage.total_limit_size {OUTPUT_TOTAL_LIMIT}
"""


def revision(objects: dict) -> str:
    """The desired revision: a digest of every object as built (before the revision annotation is added)."""
    return hashlib.sha256(json.dumps(objects, sort_keys=True).encode()).hexdigest()[:16]


def build_log_collector_manifests(
    *,
    role_arn: str,
    cluster: str,
    region: str,
    installation: str,
    group: str,
    pipeline_namespace: str,
    sa_annotations: dict[str, str],
    launch_authority: str,
) -> dict:
    """Every object of the collector, keyed by role, each carrying the bioAF ownership labels.

    ``launch_authority`` is the admission policy binding's UID (empty before the binding exists: nothing exported).
    """
    meta = {"labels": dict(LABELS)}
    objects: dict = {
        "namespace": {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE, **meta}},
        "service_account": {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": SERVICE_ACCOUNT, "namespace": NAMESPACE, "annotations": dict(sa_annotations), **meta},
            "automountServiceAccountToken": True,
        },
        # Metadata reads only, in the pipeline namespace only (the kubernetes filter's pod lookups).
        "role": {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {"name": NAME, "namespace": pipeline_namespace, **meta},
            "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]}],
        },
        "role_binding": {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": NAME, "namespace": pipeline_namespace, **meta},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": NAME},
            "subjects": [{"kind": "ServiceAccount", "name": SERVICE_ACCOUNT, "namespace": NAMESPACE}],
        },
        "config_map": {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": NAME, "namespace": NAMESPACE, **meta},
            "data": {
                "fluent-bit.conf": _conf(region, group, pipeline_namespace),
                "workload.lua": _lua(installation, cluster, pipeline_namespace, launch_authority),
            },
        },
        "admission_policy": {
            "apiVersion": "admissionregistration.k8s.io/v1",
            "kind": "ValidatingAdmissionPolicy",
            "metadata": {"name": POLICY_NAME, **meta},
            "spec": {
                "failurePolicy": "Fail",
                "matchConstraints": {
                    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": pipeline_namespace}},
                    "resourceRules": [
                        {
                            "apiGroups": [""],
                            "apiVersions": ["v1"],
                            "operations": ["CREATE", "UPDATE"],
                            "resources": ["pods"],
                        },
                        {
                            "apiGroups": ["batch"],
                            "apiVersions": ["v1"],
                            "operations": ["CREATE", "UPDATE"],
                            "resources": ["jobs", "cronjobs"],
                        },
                    ],
                },
                "matchConditions": [
                    {
                        "name": "not-a-job-writer",
                        "expression": "!(request.userInfo.username in " + json.dumps(list(JOB_WRITERS)) + ")",
                    }
                ],
                "validations": [
                    {
                        "expression": f"{POD_ONLY}!has(object.metadata.ownerReferences) || "
                        "!object.metadata.ownerReferences.exists(r, r.kind == 'Job')",
                        "message": "Only the Job controller may create or change a pod owned by a Job.",
                    },
                    {
                        "expression": f"{POD_ONLY}!has(object.metadata.labels) || !("
                        + " || ".join(f"'{label}' in object.metadata.labels" for label in JOB_LABELS)
                        + ")",
                        "message": "Only the Job controller may set a Job's labels on a pod.",
                    },
                    {
                        "expression": f"{POD_ONLY}!object.spec.containers.exists(c, c.name == '{HEAD_CONTAINER}')",
                        "message": "Only a pipeline's head pod may run a container named pipeline.",
                    },
                    {
                        "expression": f"request.kind.group != 'batch' || '{LAUNCHER_GROUP}' in request.userInfo.groups",
                        "message": "Only bioAF's backend launches Jobs in the pipeline namespace; no other identity "
                        "may create or change a Job or CronJob there.",
                    },
                ],
            },
        },
        "admission_binding": {
            "apiVersion": "admissionregistration.k8s.io/v1",
            "kind": "ValidatingAdmissionPolicyBinding",
            "metadata": {"name": POLICY_NAME, **meta},
            "spec": {"policyName": POLICY_NAME, "validationActions": ["Deny"]},
        },
        "daemon_set": {
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {"name": NAME, "namespace": NAMESPACE, **meta},
            "spec": {
                "selector": {"matchLabels": {"app.kubernetes.io/name": NAME}},
                "updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 1}},
                "template": {
                    "metadata": {"labels": dict(LABELS), "annotations": {}},
                    "spec": {
                        "serviceAccountName": SERVICE_ACCOUNT,
                        "nodeSelector": {"bioaf.io/pool": "pipeline-head"},
                        "tolerations": [{"key": "bioaf.io/pool", "value": "pipeline-head", "effect": "NoSchedule"}],
                        "priorityClassName": "system-node-critical",
                        "terminationGracePeriodSeconds": 20,
                        "containers": [
                            {
                                "name": "fluent-bit",
                                "image": IMAGE,
                                "command": [
                                    "/fluent-bit/bin/fluent-bit",
                                    "-c",
                                    "/fluent-bit/etc/bioaf/fluent-bit.conf",
                                ],
                                "env": [{"name": "AWS_REGION", "value": region}],
                                "resources": {
                                    "requests": {"cpu": "50m", "memory": "64Mi"},
                                    "limits": {"memory": "192Mi"},
                                },
                                "securityContext": {
                                    "runAsUser": 0,
                                    "readOnlyRootFilesystem": True,
                                    "allowPrivilegeEscalation": False,
                                    "privileged": False,
                                    "capabilities": {"drop": ["ALL"]},
                                },
                                "volumeMounts": [
                                    {"name": "config", "mountPath": "/fluent-bit/etc/bioaf", "readOnly": True},
                                    {"name": "containers", "mountPath": "/var/log/containers", "readOnly": True},
                                    {"name": "pods", "mountPath": "/var/log/pods", "readOnly": True},
                                    {"name": "state", "mountPath": "/var/lib/bioaf-log-collector"},
                                ],
                            }
                        ],
                        "volumes": [
                            {"name": "config", "configMap": {"name": NAME}},
                            {"name": "containers", "hostPath": {"path": "/var/log/containers"}},
                            {"name": "pods", "hostPath": {"path": "/var/log/pods"}},
                            {
                                "name": "state",
                                "hostPath": {"path": "/var/lib/bioaf-log-collector", "type": "DirectoryOrCreate"},
                            },
                        ],
                    },
                },
            },
        },
    }
    desired = revision(objects)
    # The admission objects carry their own revision: they do not depend on the launch authority (their binding's
    # UID), so the phase that writes them first and the phase built from that UID agree on them.
    admission = revision({key: objects[key] for key in ("admission_policy", "admission_binding")})
    for key, item in objects.items():
        stamp = admission if key in ("admission_policy", "admission_binding") else desired
        item["metadata"].setdefault("annotations", {})[REVISION_ANNOTATION] = stamp
    objects["daemon_set"]["spec"]["template"]["metadata"]["annotations"][REVISION_ANNOTATION] = desired
    return objects
