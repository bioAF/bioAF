"""The kind fixture's checks: the shipped collector reconciliation and trust boundary against a real cluster.

Runs with the backend's Python (its Kubernetes client and app code). Each step prints nothing until the end; one
JSON summary line is printed and the exit status is 0 only when every check holds.

1. Authority (stage 1): the runner identity's real rights. Before the admission policy it can create a pod that
   claims the head Job's ownership, and a Job or CronJob whose controller would make one; after it, every such claim
   and launch is refused and a harmless task pod is accepted.
2. The DaemonSet: zero eligible nodes, then the production label and taint on the worker; rollout, then a second
   pass that writes nothing.
3. Attribution: a real Job controller's head pod is exported with its Job identity; a task pod is not; a head built
   by the production manifest builder contributes its own marker and a refused runner launch contributes nothing.
4. Log files: a short-lived head; a head writing in bursts long enough that the kubelet rotates its log file on
   the node (the rotated files are observed, not assumed); a collector restart with its cursor; a changed
   configuration rolled out (new pods, the new identity) with delivery continuing; every marker once, in order.
5. The collector's own rights: pod reads in the pipeline namespace only, no Secrets, no writes.
6. The reader (``kind_checks.py readback FILE``, run by kind_fixture.sh after the cluster is deleted): the captured
   records, served by the loopback CloudWatch receiver, give back exactly the head container's text.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[3] / "backend"
sys.path.insert(0, str(BACKEND))

from kubernetes import client, config  # noqa: E402

from app.adapters.compute import kubernetes as kmod  # noqa: E402
from app.adapters.compute import log_collector as lc  # noqa: E402
from app.adapters.compute.kubernetes import KubernetesComputeProvider  # noqa: E402
from app.adapters.kubernetes.connection import ClusterHandle  # noqa: E402
from app.adapters.models import ClusterComponentState  # noqa: E402
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider  # noqa: E402
from app.settings_contract import ComputeMode  # noqa: E402

KUBECTL = os.environ["KUBECTL"]
CLUSTER = os.environ["FIXTURE_CLUSTER"]
WORKER = f"{CLUSTER}-worker"
IMAGE = os.environ["WORKLOAD_IMAGE"]
NS = "bioaf-pipelines"
RUNNER = f"system:serviceaccount:{NS}:bioaf-pipeline-runner"
COLLECTOR = f"system:serviceaccount:{lc.NAMESPACE}:{lc.SERVICE_ACCOUNT}"
CFG = {
    "workload_log_collector_role_arn": "arn:aws:iam::123456789012:role/bioaf/bioaf-kind-workload-log-collector",
    "pipeline_runner_role_arn": "arn:aws:iam::123456789012:role/bioaf/bioaf-kind-runner-pipeline",
    "aws_account_id": "123456789012",
    "aws_region": "us-west-1",
    "gke_cluster_name": "bioaf-kind",
}
CAPTURE = "/var/lib/bioaf-log-collector/capture.jsonl"
summary: dict = {}


def fail(message: str, **detail) -> None:
    try:
        pods = subprocess.run([KUBECTL, "get", "pods", "-A", "-o", "wide"], capture_output=True, text=True).stdout
        logs = subprocess.run(
            [KUBECTL, "logs", "-n", "bioaf-logging", "-l", "app.kubernetes.io/name=bioaf-log-collector", "--tail=40"],
            capture_output=True,
            text=True,
        )
        events = subprocess.run(
            [KUBECTL, "get", "events", "-n", "bioaf-logging", "--sort-by=.lastTimestamp"], capture_output=True, text=True
        ).stdout
        detail["diagnostics"] = {"pods": pods[-3000:], "collector": (logs.stdout + logs.stderr)[-3000:], "events": events[-2000:]}
    except Exception:
        pass
    print(json.dumps({"result": "fail", "message": message, **summary, **detail}, default=str))
    sys.exit(1)


def kubectl(*args: str, user: str | None = None, stdin: str | None = None, check: bool = True):
    command = [KUBECTL, *(["--as", user] if user else []), *args]
    result = subprocess.run(command, input=stdin, capture_output=True, text=True)
    if check and result.returncode != 0:
        fail("kubectl failed", command=" ".join(args), stderr=result.stderr[-1500:])
    return result


api = config.new_client_from_config(os.environ["KUBECONFIG"])
core, apps, rbac, batch = client.CoreV1Api(api), client.AppsV1Api(api), client.RbacAuthorizationV1Api(api), client.BatchV1Api(api)
handle = ClusterHandle(instance="kind", core=core, apps=apps, rbac=rbac, batch=batch, api_client=api, config=CFG)


def provider() -> KubernetesComputeProvider:
    p = KubernetesComputeProvider(mode=ComputeMode.KUBERNETES)
    p._pod_identity_provider = EksIrsaPodIdentityProvider()
    p._cluster_config = dict(CFG)

    async def acquire(**_kw):
        return handle

    async def load(force=False):
        return dict(CFG)

    p._acquire = acquire
    p._gke.load_cluster_config = load
    return p


kmod._on_eks = lambda: True
_build = lc.build_log_collector_manifests


def _local_output(**kwargs):
    """The one output substitution: the collector writes to a node-local file instead of CloudWatch Logs."""
    manifests = _build(**kwargs)
    conf = manifests["config_map"]["data"]["fluent-bit.conf"]
    head, provider_output = conf.split("[OUTPUT]")
    assert "cloudwatch_logs" in provider_output and "auto_create_group false" in provider_output
    manifests["config_map"]["data"]["fluent-bit.conf"] = (
        head + "[OUTPUT]\n    Name   file\n    Match  kube.*\n    Path   /var/lib/bioaf-log-collector\n"
        "    File   capture.jsonl\n    Format plain\n"
    )
    return manifests


lc.build_log_collector_manifests = _local_output


def pod_yaml(name: str, *, container: str = "task", owner_uid: str | None = None, labels: dict | None = None) -> str:
    meta: dict = {"name": name, "namespace": NS}
    if labels:
        meta["labels"] = labels
    if owner_uid:
        meta["ownerReferences"] = [
            {"apiVersion": "batch/v1", "kind": "Job", "name": "head", "uid": owner_uid, "controller": True}
        ]
    return json.dumps(
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": meta,
            "spec": {
                "restartPolicy": "Never",
                "nodeSelector": {"bioaf.io/pool": "pipeline-head"},
                "tolerations": [{"key": "bioaf.io/pool", "value": "pipeline-head", "effect": "NoSchedule"}],
                "containers": [
                    {"name": container, "image": IMAGE, "command": ["sh", "-c", "echo task-secret-line; sleep 2"]}
                ],
            },
        }
    )


def forge(label: str) -> dict:
    """What the API server does with the runner's pod claims (accepted or refused), read back from the server."""
    attempts = {
        "owner": pod_yaml(f"forge-owner-{label}", owner_uid="00000000-0000-0000-0000-000000000001"),
        "labels": pod_yaml(f"forge-labels-{label}", labels={"controller-uid": "x", "job-name": "head"}),
        "container": pod_yaml(f"forge-container-{label}", container="pipeline"),
        "task": pod_yaml(f"task-{label}"),
    }
    outcome = {}
    for kind, body in attempts.items():
        result = kubectl("apply", "-f", "-", user=RUNNER, stdin=body, check=False)
        name = json.loads(body)["metadata"]["name"]
        stored = kubectl("get", "pod", "-n", NS, name, "--ignore-not-found", "-o", "name", check=False).stdout.strip()
        outcome[kind] = "accepted" if result.returncode == 0 and stored else "refused"
        if outcome[kind] == "refused":
            summary.setdefault("refusals", {})[f"{label}:{kind}"] = result.stderr.strip()[-300:]
    return outcome


FORGED = "forged-launch-marker"


def launch_yaml(name: str, kind: str) -> str:
    """A head-shaped Job or CronJob, as the runner (or a task pod running as it) could write one."""
    template = {
        "spec": {
            "restartPolicy": "Never",
            "serviceAccountName": "bioaf-pipeline-runner",
            "nodeSelector": {"bioaf.io/pool": "pipeline-head"},
            "tolerations": [{"key": "bioaf.io/pool", "value": "pipeline-head", "effect": "NoSchedule"}],
            "containers": [{"name": "pipeline", "image": IMAGE, "command": ["sh", "-c", f"echo {FORGED}-{name}"]}],
        }
    }
    job_spec = {"backoffLimit": 0, "template": template}
    if kind == "Job":
        return json.dumps({"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "namespace": NS}, "spec": job_spec})
    return json.dumps(
        {
            "apiVersion": "batch/v1",
            "kind": "CronJob",
            "metadata": {"name": name, "namespace": NS},
            "spec": {"schedule": "* * * * *", "jobTemplate": {"spec": job_spec}},
        }
    )


def launch(label: str) -> dict:
    """What the API server does with the runner's own Job and CronJob launches, read back from the server."""
    outcome = {}
    for kind in ("Job", "CronJob"):
        name = f"forge-{kind.lower()}-{label}"
        result = kubectl("apply", "-f", "-", user=RUNNER, stdin=launch_yaml(name, kind), check=False)
        stored = kubectl("get", kind.lower(), "-n", NS, name, "--ignore-not-found", "-o", "name", check=False).stdout.strip()
        outcome[kind] = "accepted" if result.returncode == 0 and stored else "refused"
        if outcome[kind] == "refused":
            summary.setdefault("refusals", {})[f"{label}:{kind}"] = result.stderr.strip()[-300:]
    return outcome


def run_production_head(run_id: int, marker: str) -> tuple[str, str]:
    """A head Job built by the backend's own manifest builder, created with the cluster's admin (bioAF's) identity."""
    from app.adapters.compute.k8s_manifest import ManifestInputs, build_job_manifest
    from app.adapters.job_specs import CustomCommandJobSpec

    name = f"bioaf-pipeline-{run_id}-1"
    spec = CustomCommandJobSpec(run_id=run_id, pipeline_name="kind", container_image=IMAGE, command=("sh", "-c", f"echo {marker}"))
    manifest = build_job_manifest(spec, ManifestInputs(job_name=name, has_gcs_secret=False, staging_image=""))
    kubectl("apply", "-n", NS, "-f", "-", stdin=json.dumps(manifest))
    kubectl("wait", "-n", NS, f"job/{name}", "--for=condition=complete", "--timeout=180s")
    return name, kubectl("get", "job", "-n", NS, name, "-o", "jsonpath={.metadata.uid}").stdout.strip()


def run_job(name: str, script: str, *, wait: float = 180) -> str:
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": NS, "labels": {"bioaf.io/pipeline-run": "1"}},
        "spec": {
            "backoffLimit": 0,
            "template": {
                "spec": {
                    "restartPolicy": "Never",
                    "serviceAccountName": "bioaf-pipeline-runner",
                    "nodeSelector": {"bioaf.io/pool": "pipeline-head"},
                    "tolerations": [{"key": "bioaf.io/pool", "value": "pipeline-head", "effect": "NoSchedule"}],
                    "containers": [{"name": "pipeline", "image": IMAGE, "command": ["sh", "-c", script]}],
                }
            },
        },
    }
    kubectl("apply", "-f", "-", stdin=json.dumps(job))
    kubectl("wait", "-n", NS, f"job/{name}", "--for=condition=complete", f"--timeout={int(wait)}s")
    return kubectl("get", "job", "-n", NS, name, "-o", "jsonpath={.metadata.uid}").stdout.strip()


def captured() -> list[dict]:
    result = subprocess.run(["docker", "exec", WORKER, "cat", CAPTURE], capture_output=True, text=True)
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()] if result.returncode == 0 else []


def lines_of(records: list[dict], job: str) -> list[str]:
    return [r["log"] for r in records if r.get("job") == job]


def settle(predicate, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(1)


async def main() -> None:
    p = provider()
    # 1. Authority before the policy: the runner's edit binding can claim the head Job's identity.
    await p.ensure_pipeline_namespace(NS, gcp_sa_email=CFG["pipeline_runner_role_arn"])
    summary["before_policy"] = forge("before")
    if not any(v == "accepted" for k, v in summary["before_policy"].items() if k != "task"):
        fail("the baseline did not reproduce any forgeable head identity claim")
    summary["before_policy_launch"] = launch("before")
    if summary["before_policy_launch"].get("Job") != "accepted":
        fail("the baseline did not reproduce a runner-created Job", outcome=summary["before_policy_launch"])
    kubectl("delete", "cronjob,job", "-n", NS, "--all", "--wait=true")
    kubectl("delete", "pod", "-n", NS, "--all", "--wait=true")

    # 2. Zero eligible nodes: configured, delivery unobserved.
    first = await p._reconcile_workload_log_collector(dict(CFG))
    summary["first_pass"] = first.state.value
    if first.state is not ClusterComponentState.AWAITING_NODES or not first.changed:
        fail("a cluster without eligible nodes did not report configured and awaiting nodes", result=first.model_dump())

    # The API server enforces a new policy once its admission informer has it (seconds): probe until it does.
    wanted = {"owner": "refused", "labels": "refused", "container": "refused", "task": "accepted"}
    deadline = time.monotonic() + 60
    while True:
        summary["after_policy"] = forge("after")
        if summary["after_policy"] == wanted or time.monotonic() >= deadline:
            break
        kubectl("delete", "pod", "-n", NS, "--all", "--wait=true")
        time.sleep(2)
    if summary["after_policy"] != wanted:
        fail("the admission policy did not refuse every head identity claim", outcome=summary["after_policy"])
    summary["after_policy_launch"] = launch("after")
    if summary["after_policy_launch"] != {"Job": "refused", "CronJob": "refused"}:
        fail("the admission policy did not refuse the runner's own launches", outcome=summary["after_policy_launch"])

    kubectl("label", "node", WORKER, "bioaf.io/pool=pipeline-head", "--overwrite")
    kubectl("taint", "node", WORKER, "bioaf.io/pool=pipeline-head:NoSchedule", "--overwrite")
    second = await p._reconcile_workload_log_collector(dict(CFG))
    third = await p._reconcile_workload_log_collector(dict(CFG))
    summary["rollout"] = [second.state.value, third.state.value, third.changed]
    if second.state is not ClusterComponentState.CURRENT or third.state is not ClusterComponentState.CURRENT or third.changed:
        fail("the rollout did not become current, or a healthy pass wrote", second=second.model_dump(), third=third.model_dump())

    # 3. Attribution and 4. log files.
    head_uid = run_job("head-short", "printf 'm-1\\n\\nm-1\\n  spaced  \\n'")
    settle(lambda: len(lines_of(captured(), "head-short")) >= 4)
    records = captured()
    got = lines_of(records, "head-short")
    summary["short_head"] = got
    if got != ["m-1", "", "m-1", "  spaced  "]:
        fail("the short-lived head's lines were not captured exactly", got=got)
    head = [r for r in records if r.get("job") == "head-short"]
    if {r.get("job_uid") for r in head} != {head_uid} or {r.get("container") for r in head} != {"pipeline"}:
        fail("the head's records do not carry its Job identity", records=head[:2])
    if any("task-secret-line" in json.dumps(r) for r in records):
        fail("a task pod's output was exported")
    if set(records[0]) - {"log", "stream", "cluster", "installation", "namespace", "pod", "pod_uid", "container", "job", "job_uid"}:
        fail("an export carried more than the projected fields", record=records[0])

    production, production_uid = run_production_head(41, "production-head-marker")
    settle(lambda: lines_of(captured(), production) == ["production-head-marker"])
    made = [r for r in captured() if r.get("job") == production]
    summary["production_head"] = [r["log"] for r in made]
    if [r["log"] for r in made] != ["production-head-marker"] or {r.get("job_uid") for r in made} != {production_uid}:
        fail("the production manifest's head was not exported once with its own Job identity", records=made[:2])

    # About 200 KiB in eight bursts over ~50 s: the kubelet (64 KiB, checked every 10 s) rotates the running
    # container's log file at least once. The rotated files are watched on the node while the head runs.
    bursts, per = 8, 750
    count = bursts * per
    script = (
        f"b=0; while [ $b -lt {bursts} ]; do i=0; while [ $i -lt {per} ]; do "
        f"echo rotate-$((b*{per}+i))-padding-padding; i=$((i+1)); done; b=$((b+1)); sleep 6; done"
    )
    seen_rotations: set[str] = set()
    stop = asyncio.Event()

    async def watch() -> None:
        while not stop.is_set():
            listing = subprocess.run(
                ["docker", "exec", WORKER, "sh", "-c", f"ls /var/log/pods/{NS}_head-rotate-*/pipeline/ 2>/dev/null"],
                capture_output=True,
                text=True,
            ).stdout.split()
            seen_rotations.update(name for name in listing if name != "0.log")
            await asyncio.sleep(1)

    watcher = asyncio.ensure_future(watch())
    await asyncio.to_thread(run_job, "head-rotate", script, wait=240)
    stop.set()
    await watcher
    summary["rotated_files"] = sorted(seen_rotations)
    if not seen_rotations:
        fail("the kubelet never rotated the head's log file, so rotation was not exercised")
    settle(lambda: len(lines_of(captured(), "head-rotate")) >= count, timeout=120)
    rotated = lines_of(captured(), "head-rotate")
    if rotated != [f"rotate-{i}-padding-padding" for i in range(count)]:
        fail("rotation lost, repeated or reordered lines", captured=len(rotated))

    pods = kubectl("get", "pods", "-n", lc.NAMESPACE, "-o", "jsonpath={.items[*].metadata.name}").stdout.split()
    kubectl("delete", "pod", "-n", lc.NAMESPACE, *pods, "--wait=true")
    kubectl("rollout", "status", "-n", lc.NAMESPACE, f"daemonset/{lc.NAME}", "--timeout=120s")
    run_job("head-after-restart", "echo after-restart")
    settle(lambda: lines_of(captured(), "head-after-restart") == ["after-restart"])
    after = captured()
    if lines_of(after, "head-after-restart") != ["after-restart"] or len(lines_of(after, "head-rotate")) != count:
        fail("a collector restart replayed or lost lines")
    summary["rotation_lines"] = count

    # A changed configuration (a new collector role) is rolled out: new pods with the new identity, still delivering.
    def collector_pods() -> set[str]:
        return set(kubectl("get", "pods", "-n", lc.NAMESPACE, "-o", "jsonpath={.items[*].metadata.uid}").stdout.split())

    old_pods = collector_pods()
    changed = dict(CFG, workload_log_collector_role_arn=CFG["workload_log_collector_role_arn"] + "-2")
    rolled = await p._reconcile_workload_log_collector(changed)
    annotation = kubectl(
        "get", "sa", "-n", lc.NAMESPACE, lc.SERVICE_ACCOUNT, "-o", "jsonpath={.metadata.annotations.eks\\.amazonaws\\.com/role-arn}"
    ).stdout
    summary["config_roll"] = [rolled.state.value, rolled.changed, annotation == changed["workload_log_collector_role_arn"]]
    if rolled.state is not ClusterComponentState.CURRENT or not rolled.changed:
        fail("a changed configuration did not roll out", result=rolled.model_dump())
    if annotation != changed["workload_log_collector_role_arn"] or collector_pods() & old_pods:
        fail("the rolled collector does not run with the new identity in new pods", annotation=annotation)
    run_job("head-after-roll", "echo after-roll")
    settle(lambda: lines_of(captured(), "head-after-roll") == ["after-roll"])
    if lines_of(captured(), "head-after-roll") != ["after-roll"]:
        fail("the rolled collector did not deliver")
    if any(FORGED in json.dumps(r) for r in after):
        fail("a runner-created launch contributed records")

    # 5. The collector's own rights.
    def can(verb, resource, namespace):
        return kubectl("auth", "can-i", verb, resource, "-n", namespace, user=COLLECTOR, check=False).stdout.strip()

    rights = {
        "get pods (pipeline)": can("get", "pods", NS),
        "get secrets (pipeline)": can("get", "secrets", NS),
        "list pods (default)": can("list", "pods", "default"),
        "create pods (pipeline)": can("create", "pods", NS),
    }
    summary["collector_rights"] = rights
    if rights != {"get pods (pipeline)": "yes", "get secrets (pipeline)": "no", "list pods (default)": "no", "create pods (pipeline)": "no"}:
        fail("the collector's rights are wider than its metadata reads")

    # 6. The reader runs after the cluster is deleted (``readback``): save what it will be served.
    Path(os.environ["READBACK_FILE"]).write_text(json.dumps({"records": head, "job_uid": head_uid}))
    print(json.dumps({"result": "pass", **summary}))


async def read_back(records: list[dict], job_uid: str) -> None:
    from unittest.mock import AsyncMock, patch

    from tests.support import cloudwatch_logs

    class Env:
        def setenv(self, key, value):
            os.environ[key] = value

        def delenv(self, key, raising=False):
            os.environ.pop(key, None)

    events = [
        {"timestamp": 1000 + i, "message": json.dumps(r), "logStreamName": f"{r['cluster']}.{r['namespace']}.{r['pod']}"}
        for i, r in enumerate(records)
    ]
    with cloudwatch_logs.running(Env()) as receiver:
        receiver.filter_pages = [{"events": events}]
        p = provider()
        with patch.object(p, "_read_saved_log", AsyncMock(return_value=None)), patch(
            "app.platform.cloud_provider.backend_for", lambda seam: {"cluster_auth": "eks"}.get(seam, "aws")
        ):
            shown = await p._k8s_get_job_logs("head-short", run_id=1, job_uid=job_uid)
    summary["read_back"] = shown
    if shown != "m-1\n\nm-1\n  spaced  \n":
        fail("the reader did not give back the head container's text", shown=shown)


async def readback(path: str) -> None:
    saved = json.loads(Path(path).read_text())
    await read_back(saved["records"], saved["job_uid"])
    print(json.dumps({"result": "pass", **summary}))


if __name__ == "__main__":
    os.chdir(tempfile.gettempdir())
    if sys.argv[1:2] == ["readback"]:
        asyncio.run(readback(sys.argv[2]))
    else:
        asyncio.run(main())
