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
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "security" / "transport_acceptance.py"
SCENARIOS = REPO / "tests" / "integration" / "fixtures" / "crypto-acceptance" / "scenarios.json"
REV = "a" * 40
IMAGES = {"bioaf-backend": "sha256:" + "1" * 64, "bioaf-frontend": "sha256:" + "2" * 64}
# Each target names the peer every observation role must show: host:port, or a host key fingerprint for the
# product's own Work Node probe.
PEERS = {
    "application": "app.example:443",
    "notebook": "app.example:8443",
    "storage": "storage.example:443",
    "cluster_api": "10.0.0.1:443",
    "git": "github.com:22",
    "work_node": "10.1.0.5:22",
    "work_node_host_key": "SHA256:" + "A" * 43,
}
# And the container each passive capture must be of, by client role.
CLIENTS = {
    "notebook_gateway": "bioaf-notebook-gateway-1",
    "backend": "bioaf-backend-1",
    "pipeline_stage_in": "nf-stage-in",
    "pipeline_task": "nf-task",
    "pipeline_save": "nf-save",
}

WORKSHEET: dict[str, Any] = {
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
            "peers": PEERS,
            "clients": CLIENTS,
            "cases": ["S1", "S2", "S4", "S6", "S7"],
        },
        {
            "name": "aws-1",
            "provider": "aws",
            "kind": "disposable",
            "revision": REV,
            "images": IMAGES,
            "peers": PEERS,
            "clients": CLIENTS,
            "cases": ["S1", "S6", "S7"],
        },
        {
            "name": "blackbird",
            "provider": "gcp",
            "kind": "blackbird",
            "revision": REV,
            "images": IMAGES,
            "peers": PEERS,
            "clients": CLIENTS,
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
        (lambda w: w["targets"][0]["peers"].pop("cluster_api"), "cluster_api"),
        (lambda w: w["targets"][0]["clients"].pop("notebook_gateway"), "notebook_gateway"),
    ],
)
def test_a_worksheet_outside_the_approved_scope_is_refused(tmp_path, mutate, word):
    worksheet = copy.deepcopy(WORKSHEET)
    mutate(worksheet)
    done, _ = plan(tmp_path, worksheet)
    assert done.returncode == 2
    assert word in done.stdout + done.stderr


# ── evaluate ──


# Every observation names the sanitized report row it came from. The evaluator reads that row: its protocol, source
# kind, peer and (for captures) operation must be the ones the scenario requires, its capture must be complete, and it
# classifies the group itself. Reports must come from this installation inside the approved run window. A result's
# own words about an observation never decide it.

REPORT_AT = "2026-12-20T11:00:00Z"
HYBRID = {"tls": "X25519MLKEM768", "ssh": "mlkem768x25519-sha256"}
CLASSICAL = {"tls": "X25519", "ssh": "curve25519-sha256"}


def spec_of(name: str) -> dict:
    return next(o for c in json.loads(SCENARIOS.read_text())["cases"] for o in c["observations"] if o["name"] == name)


def _host_port(value: str) -> tuple[str, int]:
    host, port = value.rsplit(":", 1)
    return host, int(port)


def collector_report(rows: list[dict], revision=REV, images=None, generated_at=REPORT_AT, errors=()) -> dict:
    images = IMAGES if images is None else images
    return {
        "schema": 1,
        "generated_at": generated_at,
        "collector": {"schema_version": 1, "files": []},
        "installation": {"checkout_revision": revision, "checkout_tag": None},
        "serving_containers": [{"service": k.removeprefix("bioaf-"), "image_id": v} for k, v in images.items()],
        "observations": rows,
        "errors": list(errors),
        "completeness": "partial" if errors else "complete",
    }


def evidence_for(obs: dict, target: str, case: str, collector: dict, reports: dict) -> dict:
    """A hybrid, trusted row of the observation's first allowed source, added to the reports; returns its locator."""
    source, protocol, peer = obs["sources"][0], obs["protocol"], PEERS[obs["peer"]]
    group = HYBRID[protocol]
    if source == "probe":
        host, port = _host_port(peer)
        row = {"id": f"{protocol}:{host}:{port}:host", "kind": protocol, "target": {"host": host, "port": port}}
        row.update(status="hybrid_observed", trust="verified")
        row["negotiated_group" if protocol == "tls" else "kex"] = group
        collector["observations"].append(row)
        return {"report": f"{target}-{case}.json", "row": len(collector["observations"]) - 1}
    if source == "observer":
        collector["observations"].append(
            {
                "kind": "tls_observation",
                "target_container": CLIENTS[obs["client"]],
                "peer": peer,
                "operation_ref": f"{target}.{case}",
                "status": "observed",
                "error": None,
                "connections": [{"group": group, "status": "hybrid_observed", "client_outcome": "continued"}],
            }
        )
        return {"report": f"{target}-{case}.json", "row": len(collector["observations"]) - 1, "connection": 0}
    if source == "browser":
        name = f"{target}-{case}-{obs['name']}-browser.json"
        reports[name] = {
            "schema": "bioaf-browser-tls/1",
            "generated_at": REPORT_AT,
            "operation_ref": f"{target}.{case}",
            "status": "observed",
            "error": None,
            "requests": [
                {
                    "host": peer,
                    "type": (obs.get("request_types") or ["Document"])[0],
                    "status": "hybrid_observed",
                    "key_exchange_group": group,
                    "http_status": 200,
                }
            ],
        }
        return {"report": name, "request": 0}
    name = f"{target}-{case}-{obs['name']}-ssh.json"
    reports[name] = {
        "schema": "bioaf-ssh-transport/1",
        "generated_at": REPORT_AT,
        "observation": {
            "status": "hybrid_observed",
            "exchanges": [group, group],
            "rekeyed": True,
            "trust": "verified",
            "host_key_sha256": peer,
            "error": None,
        },
    }
    return {"report": name}


def passing_result(case_id: str, target="gcp-1", **overrides) -> dict:
    scenarios = json.loads(SCENARIOS.read_text())
    case = next(c for c in scenarios["cases"] if c["id"] == case_id)
    collector = collector_report([])
    reports = {f"{target}-{case_id}.json": collector}
    observations = {}
    for o in case["observations"]:
        evidence = evidence_for(o, target, case_id, collector, reports)
        group = HYBRID[o["protocol"]]
        observations[o["name"]] = {
            "status": "hybrid_observed",
            "trust": "verified",
            "group": group,
            "evidence": evidence,
        }
    result = {
        "schema": "bioaf-transport-acceptance-result/1",
        "target": target,
        "case": case_id,
        "revision": REV,
        "images": IMAGES,
        "recorded_at": "2026-12-20T12:00:00Z",
        "assertions": {a: {"outcome": "passed"} for a in case["assertions"]},
        "observations": observations,
        "reports": [f"{target}-{case_id}.json"],
        "_reports": reports,
    }
    result.update(overrides)
    return result


def collector_of(result: dict) -> dict:
    return result["_reports"][f"{result['target']}-{result['case']}.json"]


def row_of(result: dict, name: str) -> dict:
    """The mutable record behind one observation: a probe row, a capture's connection, a browser request or the
    ssh probe's observation."""
    ev = result["observations"][name]["evidence"]
    report = result["_reports"][ev["report"]]
    if "request" in ev:
        return report["requests"][ev["request"]]
    if report["schema"] == "bioaf-ssh-transport/1":
        return report["observation"]
    row = report["observations"][ev["row"]]
    return row["connections"][ev["connection"]] if "connection" in ev else row


def observe(result: dict, name: str, claim: dict | None = None, *, status="hybrid_observed", group=None, trust=None):
    """Change what the evidence shows for one observation, and (unless claim is given) the result's claim with it."""
    ev = result["observations"][name]["evidence"]
    row = row_of(result, name)
    if "group" in row or "connection" in ev:
        row.update(group=group, status=status)
        if trust == "failed":
            row["client_outcome"] = "refused"
    elif "key_exchange_group" in row:
        row.update(key_exchange_group=group, status=status)
    elif "exchanges" in row:
        row.update(exchanges=[group] if group else [], status=status)
    else:
        row["negotiated_group" if row["kind"] == "tls" else "kex"] = group
        row.update(status=status, trust=trust or "verified")
    honest = {"status": status, "trust": trust or "verified", "group": group}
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


def outcome(tmp_path, r: dict, cases=None) -> dict:
    _, result = evaluate(tmp_path, [r], one_target(cases or [r["case"]]))
    return entry(result, "gcp-1", r["case"])


def test_the_scenario_names_protocol_sources_and_peer_for_every_observation():
    for case in json.loads(SCENARIOS.read_text())["cases"]:
        for o in case["observations"]:
            assert o["protocol"] in ("tls", "ssh") and o["sources"] and o["peer"] in PEERS, o


@pytest.mark.parametrize("case", ["S1", "S5", "S6"])  # S2 (kernel WebSocket), S3, S4 and S7 wait on named items
def test_every_runnable_gcp_case_passes_with_its_own_evidence(tmp_path, case):
    done, result = evaluate(tmp_path, [passing_result(case)], one_target([case]))
    assert entry(result, "gcp-1", case)["outcome"] == "passed", done.stdout + done.stderr


def test_every_approved_case_passing_with_clean_cleanup_passes(tmp_path):
    done, result = evaluate(tmp_path, [passing_result("S1"), passing_result("S5")], one_target(["S1", "S5"]))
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
    assert outcome(tmp_path, r)["outcome"] == "failed"


def test_a_missing_assertion_or_observation_is_incomplete(tmp_path):
    r = passing_result("S1")
    del r["assertions"]["grant_and_cors"]
    assert outcome(tmp_path, r)["outcome"] == "incomplete"
    r = passing_result("S1")
    del r["observations"]["browser_to_application_443"]
    (tmp_path / "b").mkdir()
    assert outcome(tmp_path / "b", r)["outcome"] == "incomplete"


def test_an_infrastructure_failure_stays_infrastructure(tmp_path):
    r = passing_result("S1")
    r["assertions"]["upload_16mib_digest"] = {"outcome": "infrastructure", "detail": "runner lost network"}
    assert outcome(tmp_path, r)["outcome"] == "infrastructure"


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
    observe(r, "browser_to_application_443", status="classical_observed", group="X25519")
    e = outcome(tmp_path, r)
    assert e["outcome"] == "failed" and "browser_to_application_443" in json.dumps(e)


def test_a_classical_result_on_a_provider_path_is_provider_limited_not_passed_silently(tmp_path):
    r = passing_result("S1")
    observe(r, "browser_to_storage_request_bound", status="classical_observed", group="X25519")
    e = outcome(tmp_path, r)
    assert e["outcome"] == "passed"
    assert e["provider_limited"] == ["browser_to_storage_request_bound"]


def test_a_trust_failure_fails_even_with_hybrid_negotiation(tmp_path):
    r = passing_result("S1")
    observe(r, "browser_to_application_443", status="inspection_error", group=None, trust="failed")
    assert outcome(tmp_path, r)["outcome"] == "failed"


def test_an_unknown_observation_status_is_incomplete(tmp_path):
    r = passing_result("S1")
    observe(r, "browser_to_application_443", status="unknown", group=None)
    assert outcome(tmp_path, r)["outcome"] == "incomplete"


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
    done, _ = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 2
    assert "r0.json" in done.stdout + done.stderr
    assert secret not in done.stdout + done.stderr


def test_every_report_is_scanned_even_one_no_result_names(tmp_path):
    r = passing_result("S1")
    r["_reports"]["stray.json"] = {"schema": 1, "note": SECRETS[0]}
    done, _ = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 2 and "stray.json" in done.stdout + done.stderr
    assert SECRETS[0] not in done.stdout + done.stderr


def test_results_for_an_unapproved_target_are_refused(tmp_path):
    done, _ = evaluate(tmp_path, [passing_result("S1", target="somewhere-else")], one_target(["S1"]))
    assert done.returncode == 2 and "somewhere-else" in done.stdout + done.stderr


# ── assertions a dependency holds back never become a pass ──


def test_a_pending_assertion_keeps_its_case_from_passing(tmp_path):
    done, result = evaluate(tmp_path, [passing_result("S7")], one_target(["S7"]))
    e = entry(result, "gcp-1", "S7")
    assert e["outcome"] == "pending" and "public_delivery" in json.dumps(e)
    assert done.returncode == 1


def test_a_deferred_assertion_keeps_its_case_deferred(tmp_path):
    r = passing_result("S7", target="aws-1")
    done, result = evaluate(tmp_path, [r], one_target(["S7"], index=1), cleanup={"aws-1": "passed"})
    e = entry(result, "aws-1", "S7")
    assert e["outcome"] == "deferred" and "failed_teardown_recovery" in json.dumps(e)
    assert done.returncode == 1


def test_a_recorded_failure_on_a_held_back_assertion_still_fails_the_case(tmp_path):
    r = passing_result("S7", target="aws-1")
    r["assertions"]["public_delivery"] = {"outcome": "failed", "detail": "published update refused"}
    _, result = evaluate(tmp_path, [r], one_target(["S7"], index=1), cleanup={"aws-1": "passed"})
    assert entry(result, "aws-1", "S7")["outcome"] == "failed"


def test_blackbird_out_of_scope_assertions_do_not_hold_its_smoke_back(tmp_path):
    r = passing_result("S1", target="blackbird")
    for name in json.loads(SCENARIOS.read_text())["blackbird_excluded_assertions"]:
        r["assertions"].pop(name, None)
    done, result = evaluate(tmp_path, [r], one_target(["S1"], index=2), cleanup={"blackbird": "passed"})
    assert entry(result, "blackbird", "S1")["outcome"] == "passed", done.stdout + done.stderr


# ── the evaluator reads the evidence itself ──


def test_a_hybrid_claim_over_a_classical_report_fails(tmp_path):
    r = passing_result("S1")
    claim = {"status": "hybrid_observed", "trust": "verified", "group": "X25519MLKEM768"}
    observe(r, "browser_to_application_443", claim=claim, status="classical_observed", group="X25519")
    e = outcome(tmp_path, r)
    assert e["outcome"] == "failed" and "X25519" in json.dumps(e)


def test_a_report_row_that_labels_a_classical_group_hybrid_fails(tmp_path):
    r = passing_result("S1")
    claim = {"status": "hybrid_observed", "trust": "verified", "group": "X25519"}
    observe(r, "browser_to_application_443", claim=claim, status="hybrid_observed", group="X25519")
    assert outcome(tmp_path, r)["outcome"] == "failed"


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
    r["_reports"]["gcp-1-S1.json"] = collector_report(collector_of(r)["observations"], **change)
    assert outcome(tmp_path, r)["outcome"] == "stale"


def test_a_report_without_its_installation_binding_is_stale(tmp_path):
    r = passing_result("S1")
    collector_of(r)["installation"] = None
    assert outcome(tmp_path, r)["outcome"] == "stale"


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
    assert outcome(tmp_path, r)["outcome"] == "incomplete"


@pytest.mark.parametrize("name", ["../worksheet.json", "/etc/hosts", "sub/x.json"])
def test_evidence_outside_the_reports_directory_is_refused(tmp_path, name):
    r = passing_result("S1")
    r["observations"]["browser_to_application_443"]["evidence"] = {"report": name, "row": 0}
    done, _ = evaluate(tmp_path, [r], one_target(["S1"]))
    assert done.returncode == 2


def test_an_ssh_probe_with_one_classical_rekey_is_classical(tmp_path):
    r = passing_result("S5")
    row_of(r, "backend_to_node_rekey")["exchanges"] = ["mlkem768x25519-sha256", "curve25519-sha256"]
    assert outcome(tmp_path, r)["outcome"] == "failed"


# ── the evidence must be of the required connection ──


def test_one_https_row_cannot_stand_for_ssh_rekey_and_git_observations(tmp_path):
    r = passing_result("S5")
    https = {"report": "gcp-1-S5.json", "row": len(collector_of(r)["observations"])}
    collector_of(r)["observations"].append(
        {
            "kind": "tls",
            "target": {"host": "app.example", "port": 443},
            "status": "hybrid_observed",
            "trust": "verified",
            "negotiated_group": "X25519MLKEM768",
        }
    )
    for name in r["observations"]:
        r["observations"][name] = {
            "status": "hybrid_observed",
            "trust": "verified",
            "group": "X25519MLKEM768",
            "evidence": https,
        }
    e = outcome(tmp_path, r)
    assert e["outcome"] == "failed"
    for name in ("backend_to_node_ssh_kex", "backend_to_node_rekey", "git_ssh_kex"):
        assert name in json.dumps(e)


def test_a_row_of_the_right_protocol_to_another_peer_fails(tmp_path):
    r = passing_result("S3")
    row_of(r, "git_ssh_kex")["target"] = {"host": "attacker.example", "port": 22}
    e = outcome(tmp_path, r)
    assert e["outcome"] == "failed" and "attacker.example" in json.dumps(e)


def test_a_row_from_a_source_the_observation_does_not_allow_fails(tmp_path):
    r = passing_result("S2")
    # gateway_to_cluster_api must be the gateway's own captured connection, not a probe from the collector host.
    collector_of(r)["observations"].append(
        {
            "kind": "tls",
            "target": {"host": "10.0.0.1", "port": 443},
            "status": "hybrid_observed",
            "trust": "verified",
            "negotiated_group": "X25519MLKEM768",
        }
    )
    r["observations"]["gateway_to_cluster_api"]["evidence"] = {
        "report": "gcp-1-S2.json",
        "row": len(collector_of(r)["observations"]) - 1,
    }
    assert outcome(tmp_path, r)["outcome"] == "failed"


def test_a_capture_of_another_operation_fails(tmp_path):
    r = passing_result("S6")
    ev = r["observations"]["backend_to_cluster_service_reads"]["evidence"]
    collector_of(r)["observations"][ev["row"]]["operation_ref"] = "gcp-1.S2"
    assert outcome(tmp_path, r)["outcome"] == "failed"


def test_one_row_cannot_be_evidence_for_two_observations(tmp_path):
    r = passing_result("S5")
    # The Work Node key exchange and rekey observations share a peer and source; one probe cannot prove both.
    r["observations"]["backend_to_node_ssh_kex"] = dict(r["observations"]["backend_to_node_rekey"])
    assert outcome(tmp_path, r)["outcome"] == "failed"


def test_a_rekey_observation_needs_an_observed_rekey(tmp_path):
    r = passing_result("S5")
    row = row_of(r, "backend_to_node_rekey")
    row.update(exchanges=["mlkem768x25519-sha256"], rekeyed=False)
    e = outcome(tmp_path, r)
    assert e["outcome"] == "incomplete" and "rekey" in json.dumps(e)


# ── an incomplete capture never passes ──


def test_a_partial_collector_report_does_not_pass(tmp_path):
    r = passing_result("S6")
    collector_of(r).update(errors=["observation_incomplete_packet_limit"], completeness="partial")
    e = outcome(tmp_path, r)
    assert e["outcome"] == "incomplete" and "observation_incomplete_packet_limit" in json.dumps(e)


@pytest.mark.parametrize("status", ["incomplete", "none_seen", "inspection_error"])
def test_an_incomplete_capture_row_does_not_pass(tmp_path, status):
    r = passing_result("S6")
    ev = r["observations"]["backend_to_cluster_service_reads"]["evidence"]
    collector_of(r)["observations"][ev["row"]].update(status=status, error="packet_limit")
    assert outcome(tmp_path, r)["outcome"] == "incomplete"


def test_an_incomplete_browser_capture_does_not_pass(tmp_path):
    r = passing_result("S1")
    ev = r["observations"]["browser_to_storage_request_bound"]["evidence"]
    r["_reports"][ev["report"]].update(status="incomplete", error="request_limit")
    assert outcome(tmp_path, r)["outcome"] == "incomplete"


def test_an_ssh_probe_that_reported_an_error_does_not_pass(tmp_path):
    r = passing_result("S5")
    row_of(r, "backend_to_node_ssh_kex")["error"] = "timeout"
    assert outcome(tmp_path, r)["outcome"] in ("incomplete", "failed")


# ── the capture must be of the required client, and of the required kind of request ──


def test_a_gateway_observation_from_another_container_fails(tmp_path):
    r = passing_result("S6")
    ev = r["observations"]["backend_to_cluster_service_reads"]["evidence"]
    collector_of(r)["observations"][ev["row"]]["target_container"] = CLIENTS["notebook_gateway"]
    e = outcome(tmp_path, r)
    assert e["outcome"] == "failed" and "notebook-gateway" in json.dumps(e)


def test_s2_credits_the_gateway_only_with_the_gateways_own_capture(tmp_path):
    r = passing_result("S2")
    ev = r["observations"]["gateway_to_cluster_api"]["evidence"]
    collector_of(r)["observations"][ev["row"]]["target_container"] = CLIENTS["backend"]
    e = outcome(tmp_path, r)
    assert e["outcome"] == "failed" and "gateway_to_cluster_api" in json.dumps(e)


def test_the_kernel_websocket_stays_pending_and_holds_s2_back(tmp_path):
    r = passing_result("S2")
    # Even a document GET over a hybrid connection to the notebook origin is not the kernel WebSocket.
    r["_reports"][r["observations"]["kernel_websocket"]["evidence"]["report"]]["requests"][0]["type"] = "Document"
    e = outcome(tmp_path, r)
    assert e["outcome"] == "pending" and "kernel_websocket" in json.dumps(e) and "WebSocket" in json.dumps(e)


def test_a_browser_request_of_the_wrong_type_fails_a_typed_observation(tmp_path):
    scenarios = json.loads(SCENARIOS.read_text())
    for case in scenarios["cases"]:
        for o in case["observations"]:
            o.pop("pending", None)
    custom = write(tmp_path, "scenarios.json", scenarios)
    r = passing_result("S2")
    r["_reports"][r["observations"]["kernel_websocket"]["evidence"]["report"]]["requests"][0]["type"] = "Document"
    ws = write(tmp_path, "worksheet.json", one_target(["S2"]))
    rdir = tmp_path / "results"
    (rdir / "reports").mkdir(parents=True)
    for name, report in r.pop("_reports").items():
        write(rdir / "reports", name, report)
    write(rdir, "r0.json", r)
    write(
        rdir,
        "cleanup.json",
        {"schema": "bioaf-transport-acceptance-cleanup/1", "target": "gcp-1", "outcome": "passed", "remaining": []},
    )
    done = run("evaluate", "--scenarios", str(custom), "--worksheet", str(ws), "--results", str(rdir), "--json")
    e = entry(json.loads(done.stdout), "gcp-1", "S2")
    assert e["outcome"] == "failed" and "Document" in json.dumps(e)


def test_the_required_operation_reference_is_one_the_capture_tools_accept():
    # Both capture tools refuse anything outside [A-Za-z0-9._-]{1,64}; a reference they refuse could never be recorded.
    import re

    accepted = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
    for tool in ("browser_tls_observer.py", "crypto_diagnostics.py"):
        text = (REPO / "scripts" / "security" / tool).read_text()
        assert r'"^[A-Za-z0-9._-]{1,64}$"' in text, tool
    for t in WORKSHEET["targets"]:
        for case in t["cases"]:
            assert accepted.match(f"{t['name']}.{case}")


@pytest.mark.parametrize("name", ["gcp:1", "gcp 1", "a" * 61])
def test_a_target_name_that_cannot_form_an_operation_reference_is_refused(tmp_path, name):
    worksheet = copy.deepcopy(WORKSHEET)
    worksheet["targets"][0]["name"] = name
    done, _ = plan(tmp_path, worksheet)
    assert done.returncode == 2 and "name" in done.stdout + done.stderr
