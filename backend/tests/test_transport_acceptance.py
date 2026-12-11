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


# Every observation names the sanitized report row it came from; the evaluator reads that row, classifies the group
# itself and checks that the report was taken from this installation (its frozen revision and running images) inside
# the approved run window. A result's own words about an observation never decide it.

REPORT_AT = "2026-12-20T11:00:00Z"


def tls_row(name: str, group="X25519MLKEM768", status="hybrid_observed", trust="verified") -> dict:
    return {
        "id": f"tls:{name}.example:443:host",
        "kind": "tls",
        "status": status,
        "trust": trust,
        "negotiated_group": group if trust == "verified" else None,
    }


def collector_report(rows: list[dict], revision=REV, images=None, generated_at=REPORT_AT) -> dict:
    images = IMAGES if images is None else images
    return {
        "schema": 1,
        "generated_at": generated_at,
        "collector": {"schema_version": 1, "files": []},
        "installation": {"checkout_revision": revision, "checkout_tag": None},
        "serving_containers": [{"service": k.removeprefix("bioaf-"), "image_id": v} for k, v in images.items()],
        "observations": rows,
        "errors": [],
        "completeness": "complete",
    }


def passing_result(case_id: str, target="gcp-1", **overrides) -> dict:
    scenarios = json.loads(SCENARIOS.read_text())
    case = next(c for c in scenarios["cases"] if c["id"] == case_id)
    report_name = f"{target}-{case_id}.json"
    rows = [tls_row(o["name"]) for o in case["observations"]]
    result = {
        "schema": "bioaf-transport-acceptance-result/1",
        "target": target,
        "case": case_id,
        "revision": REV,
        "images": IMAGES,
        "recorded_at": "2026-12-20T12:00:00Z",
        "assertions": {a: {"outcome": "passed"} for a in case["assertions"]},
        "observations": {
            o["name"]: {
                "status": "hybrid_observed",
                "trust": "verified",
                "group": "X25519MLKEM768",
                "evidence": {"report": report_name, "row": i},
            }
            for i, o in enumerate(case["observations"])
        },
        "_reports": {report_name: collector_report(rows)},
    }
    result.update(overrides)
    return result


def report_of(result: dict) -> dict:
    return next(iter(result["_reports"].values()))


def observe(result: dict, name: str, claim: dict | None = None, **row) -> None:
    """Change what the report row says for one observation, and (unless claim is given) the result's claim with it."""
    index = result["observations"][name]["evidence"]["row"]
    report_of(result)["observations"][index].update(row)
    honest = {
        "status": row.get("status", "hybrid_observed"),
        "trust": row.get("trust", "verified"),
        "group": row.get("negotiated_group", "X25519MLKEM768"),
    }
    result["observations"][name].update(claim if claim is not None else honest)


def evaluate(tmp_path, results: list[dict], worksheet=None, cleanup=None) -> tuple[subprocess.CompletedProcess, dict]:
    ws = write(tmp_path, "worksheet.json", worksheet or {**WORKSHEET, "targets": [WORKSHEET["targets"][0]]})
    rdir = tmp_path / "results"
    (rdir / "reports").mkdir(parents=True, exist_ok=True)
    for i, r in enumerate(results):
        r = dict(r)
        for name, report in (r.pop("_reports", None) or {}).items():
            write(rdir / "reports", name, report)
        write(rdir, f"r{i}.json", r)
    for target, outcome in ({"gcp-1": "passed"} if cleanup is None else cleanup).items():
        write(
            rdir,
            f"cleanup-{target}.json",
            {"schema": "bioaf-transport-acceptance-cleanup/1", "target": target, "outcome": outcome, "remaining": []},
        )
    done = run("evaluate", "--scenarios", str(SCENARIOS), "--worksheet", str(ws), "--results", str(rdir), "--json")
    return done, (json.loads(done.stdout) if done.stdout.strip().startswith("{") else {})


def one_target(cases: list[str], index=0) -> dict:
    return {**WORKSHEET, "targets": [{**WORKSHEET["targets"][index], "cases": cases}]}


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
    observe(r, "browser_to_application_443", status="classical_observed", negotiated_group="X25519")
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    e = entry(result, "gcp-1", "S1")
    assert e["outcome"] == "failed" and "browser_to_application_443" in json.dumps(e)


def test_a_classical_result_on_a_provider_path_is_provider_limited_not_passed_silently(tmp_path):
    r = passing_result("S1")
    observe(r, "browser_to_storage_request_bound", status="classical_observed", negotiated_group="X25519")
    done, result = evaluate(tmp_path, [r], one_target(["S1"]))
    e = entry(result, "gcp-1", "S1")
    assert e["outcome"] == "passed"
    assert e["provider_limited"] == ["browser_to_storage_request_bound"]


def test_a_trust_failure_fails_even_with_hybrid_negotiation(tmp_path):
    r = passing_result("S1")
    observe(r, "browser_to_application_443", trust="failed", status="inspection_error", negotiated_group=None)
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "failed"


def test_an_unknown_observation_status_is_incomplete(tmp_path):
    r = passing_result("S1")
    observe(r, "browser_to_application_443", status="unknown", negotiated_group=None)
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


SECRETS = [
    "https://storage.googleapis.com/b/o?X-Goog-Signature=abcdef",
    "https://b.s3.amazonaws.com/o?X-Amz-Signature=abcdef",
    "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_evidence_with_secret_material_is_refused(tmp_path, secret):
    r = passing_result("S1")
    r["assertions"]["download_digest"]["detail"] = secret
    done, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 2
    assert "r0.json" in done.stdout + done.stderr
    assert secret not in done.stdout + done.stderr


@pytest.mark.parametrize("secret", SECRETS[:1])
def test_every_report_is_scanned_even_one_no_result_names(tmp_path, secret):
    r = passing_result("S1")
    r["_reports"]["stray.json"] = {"schema": 1, "note": secret}
    done, _ = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 2 and "stray.json" in done.stdout + done.stderr
    assert secret not in done.stdout + done.stderr


def test_results_for_an_unapproved_target_are_refused(tmp_path):
    done, _ = evaluate(tmp_path, [passing_result("S1", target="somewhere-else")], one_target(["S1"]))
    assert done.returncode == 2 and "somewhere-else" in done.stdout + done.stderr


# ── assertions a dependency holds back never become a pass ──


def aws_s7_all_recorded_passed() -> dict:
    return passing_result("S7", target="aws-1")


def test_a_pending_assertion_keeps_its_case_from_passing(tmp_path):
    worksheet = {**WORKSHEET, "targets": [{**WORKSHEET["targets"][0], "cases": ["S7"]}]}
    done, result = evaluate(tmp_path, [passing_result("S7")], worksheet)
    e = entry(result, "gcp-1", "S7")
    assert e["outcome"] == "pending" and "public_delivery" in json.dumps(e)
    assert done.returncode == 1


def test_a_deferred_assertion_keeps_its_case_deferred(tmp_path):
    worksheet = one_target(["S7"], index=1)
    done, result = evaluate(tmp_path, [aws_s7_all_recorded_passed()], worksheet, cleanup={"aws-1": "passed"})
    e = entry(result, "aws-1", "S7")
    assert e["outcome"] == "deferred" and "failed_teardown_recovery" in json.dumps(e)
    assert done.returncode == 1


def test_a_recorded_failure_on_a_held_back_assertion_still_fails_the_case(tmp_path):
    r = aws_s7_all_recorded_passed()
    r["assertions"]["public_delivery"] = {"outcome": "failed", "detail": "published update refused"}
    _, result = evaluate(tmp_path, [r], one_target(["S7"], index=1), cleanup={"aws-1": "passed"})
    assert entry(result, "aws-1", "S7")["outcome"] == "failed"


def test_blackbird_out_of_scope_assertions_do_not_hold_its_smoke_back(tmp_path):
    worksheet = one_target(["S1"], index=2)
    r = passing_result("S1", target="blackbird")
    for name in json.loads(SCENARIOS.read_text())["blackbird_excluded_assertions"]:
        r["assertions"].pop(name, None)
    done, result = evaluate(tmp_path, [r], worksheet, cleanup={"blackbird": "passed"})
    assert entry(result, "blackbird", "S1")["outcome"] == "passed", done.stdout + done.stderr


# ── the evaluator reads the evidence itself ──


def test_a_hybrid_claim_over_a_classical_report_fails(tmp_path):
    r = passing_result("S1")
    observe(
        r,
        "browser_to_application_443",
        claim={"status": "hybrid_observed", "trust": "verified", "group": "X25519MLKEM768"},
        status="classical_observed",
        negotiated_group="X25519",
    )
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    e = entry(result, "gcp-1", "S1")
    assert e["outcome"] == "failed" and "X25519" in json.dumps(e)


def test_a_report_row_that_labels_a_classical_group_hybrid_fails(tmp_path):
    r = passing_result("S1")
    observe(
        r,
        "browser_to_application_443",
        claim={"status": "hybrid_observed", "trust": "verified", "group": "X25519"},
        status="hybrid_observed",
        negotiated_group="X25519",
    )
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "failed"


@pytest.mark.parametrize(
    "change",
    [
        {"revision": "b" * 40},
        {"images": {**IMAGES, "bioaf-backend": "sha256:" + "9" * 64}},
        {"generated_at": "2026-12-19T09:00:00Z"},
        {"generated_at": "2026-12-20T13:00:00Z"},
    ],
    ids=["other-revision", "other-image", "before-approval", "after-the-result"],
)
def test_a_report_from_another_installation_or_time_is_stale(tmp_path, change):
    r = passing_result("S1")
    report = report_of(r)
    rows = report["observations"]
    r["_reports"] = {next(iter(r["_reports"])): collector_report(rows, **change)}
    done, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "stale"
    assert done.returncode == 1


def test_a_report_without_its_installation_binding_is_stale(tmp_path):
    r = passing_result("S1")
    report_of(r)["installation"] = None
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "stale"


@pytest.mark.parametrize(
    "evidence",
    [None, {"report": "absent.json", "row": 0}, {"report": "gcp-1-S1.json", "row": 99}],
    ids=["no-evidence", "missing-report", "missing-row"],
)
def test_an_observation_without_readable_evidence_is_incomplete(tmp_path, evidence):
    r = passing_result("S1")
    if evidence is None:
        del r["observations"]["browser_to_application_443"]["evidence"]
    else:
        r["observations"]["browser_to_application_443"]["evidence"] = evidence
    _, result = evaluate(tmp_path, [r], one_target(["S1"]))
    assert entry(result, "gcp-1", "S1")["outcome"] == "incomplete"


@pytest.mark.parametrize("name", ["../worksheet.json", "/etc/hosts", "sub/x.json"])
def test_evidence_outside_the_reports_directory_is_refused(tmp_path, name):
    r = passing_result("S1")
    r["observations"]["browser_to_application_443"]["evidence"] = {"report": name, "row": 0}
    done, _ = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 2


def test_browser_passive_observer_and_ssh_probe_rows_are_read_too(tmp_path):
    r = passing_result("S5")
    names = list(r["observations"])
    r["_reports"]["browser.json"] = {
        "schema": "bioaf-browser-tls/1",
        "generated_at": REPORT_AT,
        "requests": [{"status": "hybrid_observed", "key_exchange_group": "X25519MLKEM768", "http_status": 200}],
    }
    r["_reports"]["ssh.json"] = {
        "schema": "bioaf-ssh-transport/1",
        "generated_at": REPORT_AT,
        "observation": {
            "status": "hybrid_observed",
            "exchanges": ["mlkem768x25519-sha256", "mlkem768x25519-sha256"],
            "trust": "verified",
            "error": None,
        },
    }
    report = report_of(r)
    report["observations"].append(
        {
            "kind": "tls_observation",
            "status": "observed",
            "connections": [
                {"group": "X25519MLKEM768", "status": "hybrid_observed", "client_outcome": "continued"},
            ],
        }
    )
    hybrid = {"status": "hybrid_observed", "trust": "verified"}
    r["observations"][names[0]] = {
        **hybrid,
        "group": "X25519MLKEM768",
        "evidence": {"report": "browser.json", "request": 0},
    }
    r["observations"][names[1]] = {
        **hybrid,
        "group": "mlkem768x25519-sha256",
        "evidence": {"report": "ssh.json"},
    }
    r["observations"][names[2]] = {
        **hybrid,
        "group": "X25519MLKEM768",
        "evidence": {"report": "gcp-1-S5.json", "row": len(report["observations"]) - 1, "connection": 0},
    }
    done, result = evaluate(tmp_path, [r], one_target(["S5"]))
    # S5 on GCP is runnable; every observation is read from its own report kind.
    assert entry(result, "gcp-1", "S5")["outcome"] == "passed", done.stdout + done.stderr


def test_an_ssh_probe_with_one_classical_rekey_is_classical(tmp_path):
    r = passing_result("S5")
    name = next(iter(r["observations"]))
    r["_reports"]["ssh.json"] = {
        "schema": "bioaf-ssh-transport/1",
        "generated_at": REPORT_AT,
        "observation": {
            "status": "hybrid_observed",
            "exchanges": ["mlkem768x25519-sha256", "curve25519-sha256"],
            "trust": "verified",
            "error": None,
        },
    }
    r["observations"][name] = {
        "status": "hybrid_observed",
        "trust": "verified",
        "group": "mlkem768x25519-sha256",
        "evidence": {"report": "ssh.json"},
    }
    _, result = evaluate(tmp_path, [r], one_target(["S5"]))
    assert entry(result, "gcp-1", "S5")["outcome"] == "failed"
