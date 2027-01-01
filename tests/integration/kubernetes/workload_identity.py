"""The workload export filter against a head-identity corpus (review round 4, finding 7).

Synthetic records, with the metadata Fluent Bit's kubernetes filter attaches, run through the shipped filter
(``log_collector._lua``) in the digest-pinned collector image: no pull, no network, no credentials, output to stdout
only. Only the complete, unambiguous head pod record may be exported. Used by the kind fixture and, with the image
cached, by ``backend/tests/test_workload_log_collector.py``.

    python workload_identity.py IMAGE    (prints the result as JSON; exit status 1 when any case disagrees)
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "backend"))

from app.adapters.compute import log_collector as lc  # noqa: E402

NAMESPACE = "bioaf-pipelines"
AUTHORITY = "binding-uid"
HEAD = {
    "namespace_name": NAMESPACE,
    "container_name": lc.HEAD_CONTAINER,
    "pod_name": "head-abcde",
    "pod_id": "pod-uid",
    "labels": {lc.AUTHORITY_LABEL: AUTHORITY},
    "ownerReferences": [{"kind": "Job", "controller": True, "name": "head", "uid": "job-uid"}],
}


def cases() -> dict[str, tuple[dict, bool]]:
    """Each case: (the record's Kubernetes metadata, whether it may be exported)."""
    made: dict[str, tuple[dict, bool]] = {}

    def case(name: str, exported: bool, change) -> None:
        metadata = copy.deepcopy(HEAD)
        change(metadata)
        made[name] = (metadata, exported)

    case("valid", True, lambda m: None)
    case("no-pod-uid", False, lambda m: m.pop("pod_id"))
    case("empty-pod-uid", False, lambda m: m.update(pod_id=""))
    case("no-pod-name", False, lambda m: m.pop("pod_name"))
    case("empty-owner-uid", False, lambda m: m["ownerReferences"][0].update(uid=""))
    case("empty-owner-name", False, lambda m: m["ownerReferences"][0].update(name=""))
    case(
        "two-controllers",
        False,
        lambda m: m["ownerReferences"].append({"kind": "Job", "controller": True, "name": "second", "uid": "other"}),
    )
    case("not-a-controller", False, lambda m: m["ownerReferences"][0].update(controller=False))
    case("wrong-container", False, lambda m: m.update(container_name="sidecar"))
    case("other-namespace", False, lambda m: m.update(namespace_name="default"))
    case("no-owner", False, lambda m: m.pop("ownerReferences"))
    case("no-authority", False, lambda m: m.update(labels={}))
    case("other-authority", False, lambda m: m.update(labels={lc.AUTHORITY_LABEL: "another-binding"}))
    return made


def _config() -> str:
    inputs = ""
    for name, (metadata, _) in cases().items():
        sample = json.dumps({"log": name, "kubernetes": metadata, "stream": "stdout"})
        inputs += f"[INPUT]\n    Name dummy\n    Tag kube.{name}\n    Samples 1\n    Dummy {sample}\n"
    return (
        "[SERVICE]\n    Flush 1\n    Grace 1\n"
        + inputs
        + "\n[FILTER]\n    Name lua\n    Match kube.*\n    script /fixture/workload.lua\n    call bioaf_workload\n"
        "    time_as_table Off\n\n[OUTPUT]\n    Name stdout\n    Match kube.*\n    Format json_lines\n"
    )


def check(image: str) -> dict:
    """Run the corpus through the pinned collector; the exported and expected case names."""
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        (root / "workload.lua").write_text(lc._lua("fixture", "cluster", NAMESPACE, AUTHORITY))
        (root / "test.conf").write_text(_config())
        root.chmod(0o755)
        run = subprocess.run(
            [
                "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
                "-v", f"{root}:/fixture:ro", "--entrypoint", "/bin/sh", image, "-c",
                '/fluent-bit/bin/fluent-bit -c /fixture/test.conf & pid=$!; sleep 4; kill -TERM "$pid"; wait "$pid"',
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )  # fmt: skip
    exported = sorted(json.loads(row)["log"] for row in run.stdout.splitlines() if row.startswith("{"))
    expected = sorted(name for name, (_, ok) in cases().items() if ok)
    return {
        "ok": run.returncode == 0 and exported == expected,
        "exported": exported,
        "expected": expected,
        "status": run.returncode,
        "stderr": run.stderr[-1500:] if run.returncode else "",
    }


if __name__ == "__main__":
    result = check(sys.argv[1])
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["ok"] else 1)
