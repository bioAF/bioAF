"""The transport acceptance runner (scripts/security/transport_acceptance.py; dec-sec step 05).

One scenario definition (tests/integration/fixtures/crypto-acceptance/scenarios.json) plus an operator worksheet that
names the approved targets, their frozen revision and image digests, the approved cases, the budget and the cleanup
owner. `plan` refuses anything outside that scope (no worksheet, an unknown case or provider, a Blackbird case
outside its smoke contract, a budget or lifetime above the approved ceiling) and says, per target and case, what may
run, what is deferred to a named owning release and what is pending a named prerequisite. `evaluate` reads the run's
result files and gives each case one outcome, keeping passed, failed, pending, deferred, infrastructure, incomplete,
stale and cleanup outcomes apart. A missing observation never passes; evidence from another revision or image is
stale; a classical result on a path bioAF controls fails, while on a provider path it is provider-limited; a trust
failure fails even when hybrid negotiation happened; evidence containing secret material is refused outright.

Standard library only.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "security" / "transport_acceptance.py"
SCENARIOS = REPO / "tests" / "integration" / "fixtures" / "crypto-acceptance" / "scenarios.json"
REV = "a" * 40
IMAGES = {"bioaf-backend": "sha256:" + "1" * 64, "bioaf-frontend": "sha256:" + "2" * 64}

WORKSHEET = {
    "schema": "bioaf-transport-acceptance-worksheet/1",
    "approved_by": "Brent Mills",
    "approved_at": "2026-12-20T10:00:00Z",
    "approval_reference": "status.md 2026-12-20 live request",
    "cleanup_owner": "Brent Mills",
    "budget": {"per_cloud_usd": 75, "stop_new_work_usd": 60, "installation_lifetime_hours": 24},
    "released_dependencies": [],
    "targets": [
        {
            "name": "gcp-1",
            "provider": "gcp",
            "kind": "disposable",
            "revision": REV,
            "images": IMAGES,
            "cases": ["S1", "S2", "S4", "S6", "S7"],
        },
        {
            "name": "aws-1",
            "provider": "aws",
            "kind": "disposable",
            "revision": REV,
            "images": IMAGES,
            "cases": ["S1", "S6", "S7"],
        },
        {
            "name": "blackbird",
            "provider": "gcp",
            "kind": "blackbird",
            "revision": REV,
            "images": IMAGES,
            "cases": ["S1", "S2"],
        },
    ],
}


def write(tmp_path: Path, name: str, data) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)
    return path


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def plan(tmp_path, worksheet=None) -> tuple[subprocess.CompletedProcess, dict]:
    ws = write(tmp_path, "worksheet.json", worksheet or WORKSHEET)
    done = run("plan", "--scenarios", str(SCENARIOS), "--worksheet", str(ws), "--json")
    return done, (json.loads(done.stdout) if done.returncode == 0 else {})


def entry(result: dict, target: str, case: str) -> dict:
    return next(e for e in result["cases"] if e["target"] == target and e["case"] == case)


# ── the scenario definition itself ──


def test_the_scenario_definition_names_s1_to_s7_with_ledger_rows_and_assertions():
    data = json.loads(SCENARIOS.read_text())
    assert [c["id"] for c in data["cases"]] == [f"S{i}" for i in range(1, 8)]
    for case in data["cases"]:
        assert case["ledger"] and case["assertions"] and case["observations"]
        for dep in case["dependencies"]:
            assert dep["effect"] in ("pending", "deferred") and dep["owner"] and dep["next_action"]


# ── plan ──


def test_a_plan_needs_a_worksheet(tmp_path):
    done = run("plan", "--scenarios", str(SCENARIOS))
    assert done.returncode == 2


def test_the_plan_says_what_runs_what_is_deferred_and_what_is_pending(tmp_path):
    done, result = plan(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert entry(result, "gcp-1", "S1")["state"] == "runnable"
    assert entry(result, "gcp-1", "S6")["state"] == "runnable"
    aws_s6 = entry(result, "aws-1", "S6")
    assert aws_s6["state"] == "deferred" and "dec-aws 10" in aws_s6["reason"]
    s4 = entry(result, "gcp-1", "S4")
    assert s4["state"] == "pending" and "dec-aws 05" in s4["reason"]
    aws_s7 = entry(result, "aws-1", "S7")
    assert aws_s7["state"] == "runnable"
    assert aws_s7["assertions"]["failed_teardown_recovery"]["state"] == "deferred"
    assert "dec-aws 14" in aws_s7["assertions"]["failed_teardown_recovery"]["reason"]
    assert entry(result, "gcp-1", "S7")["assertions"]["failed_teardown_recovery"]["state"] == "runnable"
    assert aws_s7["assertions"]["public_delivery"]["state"] == "pending"


def test_a_released_dependency_makes_its_case_runnable(tmp_path):
    worksheet = copy.deepcopy(WORKSHEET)
    worksheet["released_dependencies"] = ["dec-aws 10 (cellxgene lifecycle and load balancer cleanup)"]
    _, result = plan(tmp_path, worksheet)
    assert entry(result, "aws-1", "S6")["state"] == "runnable"


def test_blackbird_runs_only_its_smoke_actions(tmp_path):
    _, result = plan(tmp_path)
    s1 = entry(result, "blackbird", "S1")
    assert s1["state"] == "runnable"
    for name in ("interruption_reconciliation", "grant_expiry"):
        assert s1["assertions"][name]["state"] == "out_of_scope"
    assert s1["assertions"]["download_digest"]["state"] == "runnable"


@pytest.mark.parametrize(
    ("mutate", "word"),
    [
        (lambda w: w["targets"][2]["cases"].append("S7"), "blackbird"),
        (lambda w: w["targets"][0]["cases"].append("S9"), "S9"),
        (lambda w: w["targets"][0].update(provider="azure"), "azure"),
        (lambda w: w["targets"].append(copy.deepcopy(w["targets"][0])), "gcp-1"),
        (lambda w: w["budget"].update(per_cloud_usd=100), "budget"),
        (lambda w: w["budget"].update(stop_new_work_usd=80), "budget"),
        (lambda w: w["budget"].update(installation_lifetime_hours=48), "lifetime"),
        (lambda w: w.pop("approved_by"), "approved_by"),
        (lambda w: w.pop("cleanup_owner"), "cleanup_owner"),
        (lambda w: w["targets"][0].update(revision="main"), "revision"),
        (lambda w: w["targets"][0]["images"].update({"bioaf-backend": "v2026.12.26"}), "digest"),
        (lambda w: w.update(targets=[]), "target"),
    ],
)
def test_a_worksheet_outside_the_approved_scope_is_refused(tmp_path, mutate, word):
    worksheet = copy.deepcopy(WORKSHEET)
    mutate(worksheet)
    done, _ = plan(tmp_path, worksheet)
    assert done.returncode == 2
    assert word in done.stdout + done.stderr


# ── evaluate ──


def passing_result(case_id: str, target="gcp-1", **overrides) -> dict:
    scenarios = json.loads(SCENARIOS.read_text())
    case = next(c for c in scenarios["cases"] if c["id"] == case_id)
    result = {
        "schema": "bioaf-transport-acceptance-result/1",
        "target": target,
        "case": case_id,
        "revision": REV,
        "images": IMAGES,
        "recorded_at": "2026-12-20T12:00:00Z",
        "assertions": {a: {"outcome": "passed"} for a in case["assertions"]},
        "observations": {
            o["name"]: {"status": "hybrid_observed", "trust": "verified", "group": "X25519MLKEM768"}
            for o in case["observations"]
        },
    }
    result.update(overrides)
    return result


def evaluate(tmp_path, results: list[dict], worksheet=None, cleanup=None) -> tuple[subprocess.CompletedProcess, dict]:
    ws = write(tmp_path, "worksheet.json", worksheet or {**WORKSHEET, "targets": [WORKSHEET["targets"][0]]})
    rdir = tmp_path / "results"
    rdir.mkdir(exist_ok=True)
    for i, r in enumerate(results):
        write(rdir, f"r{i}.json", r)
    for target, outcome in ({"gcp-1": "passed"} if cleanup is None else cleanup).items():
        write(
            rdir,
            f"cleanup-{target}.json",
            {"schema": "bioaf-transport-acceptance-cleanup/1", "target": target, "outcome": outcome, "remaining": []},
        )
    done = run("evaluate", "--scenarios", str(SCENARIOS), "--worksheet", str(ws), "--results", str(rdir), "--json")
    return done, (json.loads(done.stdout) if done.stdout.strip().startswith("{") else {})


def one_target(cases: list[str]) -> dict:
    return {**WORKSHEET, "targets": [{**WORKSHEET["targets"][0], "cases": cases}]}


def test_every_approved_case_passing_with_clean_cleanup_passes(tmp_path):
    done, result = evaluate(tmp_path, [passing_result("S1"), passing_result("S2")], one_target(["S1", "S2"]))
    assert done.returncode == 0, done.stdout + done.stderr
    assert {e["outcome"] for e in result["cases"]} == {"passed"}
    assert result["cleanup"] == {"gcp-1": "passed"}


def test_a_case_without_results_is_pending_never_passed(tmp_path):
    done, result = evaluate(tmp_path, [passing_result("S1")], one_target(["S1", "S2"]))
    assert done.returncode == 1
    assert entry(result, "gcp-1", "S2")["outcome"] == "pending"


def test_a_failed_assertion_fails_the_case(tmp_path):
    r = passing_result("S1")
    r["assertions"]["download_digest"] = {"outcome": "failed", "detail": "sha256 mismatch"}
    done, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 1 and entry(result, "gcp-1", "S1")["outcome"] == "failed"


def test_a_missing_assertion_or_observation_is_incomplete(tmp_path):
    r = passing_result("S1")
    del r["assertions"]["grant_and_cors"]
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "incomplete"
    r = passing_result("S1")
    del r["observations"]["browser_to_application_443"]
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "incomplete"


def test_an_infrastructure_failure_stays_infrastructure(tmp_path):
    r = passing_result("S1")
    r["assertions"]["upload_16mib_digest"] = {"outcome": "infrastructure", "detail": "runner lost network"}
    done, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 1 and entry(result, "gcp-1", "S1")["outcome"] == "infrastructure"


@pytest.mark.parametrize(
    "override",
    [{"revision": "b" * 40}, {"images": {**IMAGES, "bioaf-backend": "sha256:" + "9" * 64}}],
    ids=["revision", "image"],
)
def test_evidence_from_another_revision_or_image_is_stale(tmp_path, override):
    done, result = evaluate(tmp_path, [passing_result("S1", **override)], one_target(["S1"]))
    assert done.returncode == 1 and entry(result, "gcp-1", "S1")["outcome"] == "stale"


def test_a_classical_result_on_a_controlled_path_fails(tmp_path):
    r = passing_result("S1")
    r["observations"]["browser_to_application_443"].update(status="classical_observed", group="X25519")
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    e = entry(result, "gcp-1", "S1")
    assert e["outcome"] == "failed" and "browser_to_application_443" in json.dumps(e)


def test_a_classical_result_on_a_provider_path_is_provider_limited_not_passed_silently(tmp_path):
    r = passing_result("S1")
    r["observations"]["browser_to_storage_request_bound"].update(status="classical_observed", group="X25519")
    done, result = evaluate(tmp_path, [r], one_target(["S1"]))
    e = entry(result, "gcp-1", "S1")
    assert e["outcome"] == "passed"
    assert e["provider_limited"] == ["browser_to_storage_request_bound"]


def test_a_trust_failure_fails_even_with_hybrid_negotiation(tmp_path):
    r = passing_result("S1")
    r["observations"]["browser_to_application_443"]["trust"] = "failed"
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "failed"


def test_an_unknown_observation_status_is_incomplete(tmp_path):
    r = passing_result("S1")
    r["observations"]["browser_to_application_443"]["status"] = "unknown"
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "incomplete"


def test_a_deferred_case_stays_deferred_even_with_a_claimed_pass(tmp_path):
    worksheet = {**WORKSHEET, "targets": [{**WORKSHEET["targets"][1], "cases": ["S6"]}]}
    done, result = evaluate(tmp_path, [passing_result("S6", target="aws-1")], worksheet, cleanup={"aws-1": "passed"})
    assert entry(result, "aws-1", "S6")["outcome"] == "deferred"
    assert done.returncode == 1


def test_a_failed_cleanup_is_its_own_outcome_and_fails_the_run(tmp_path):
    done, result = evaluate(tmp_path, [passing_result("S1")], one_target(["S1"]), cleanup={"gcp-1": "failed"})
    assert done.returncode == 1
    assert entry(result, "gcp-1", "S1")["outcome"] == "passed"
    assert result["cleanup"] == {"gcp-1": "cleanup_failed"}


def test_a_missing_cleanup_record_is_not_a_clean_cleanup(tmp_path):
    done, result = evaluate(tmp_path, [passing_result("S1")], one_target(["S1"]), cleanup={})
    assert done.returncode == 1 and result["cleanup"] == {"gcp-1": "pending"}


@pytest.mark.parametrize(
    "secret",
    [
        "https://storage.googleapis.com/b/o?X-Goog-Signature=abcdef",
        "https://b.s3.amazonaws.com/o?X-Amz-Signature=abcdef",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ],
)
def test_evidence_with_secret_material_is_refused(tmp_path, secret):
    r = passing_result("S1")
    r["assertions"]["download_digest"]["detail"] = secret
    done, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 2
    assert "r0.json" in done.stdout + done.stderr
    assert secret not in done.stdout + done.stderr


def test_results_for_an_unapproved_target_are_refused(tmp_path):
    done, _ = evaluate(tmp_path, [passing_result("S1", target="somewhere-else")], one_target(["S1"]))
    assert done.returncode == 2 and "somewhere-else" in done.stdout + done.stderr
