"""Plan and evaluate an explicitly targeted transport acceptance run (dec-sec step 05).

Inputs:
- the scenario definition, tests/integration/fixtures/crypto-acceptance/scenarios.json (S1-S7, one for every
  Installation);
- an operator worksheet naming the approval, cleanup owner, budget, released dependencies and each target with its
  provider, kind (disposable or blackbird), frozen revision, frozen image digests and approved cases.

``plan`` validates the worksheet and prints, per target and case, ``runnable``, ``deferred`` (an owning release has not
shipped) or ``pending`` (a named prerequisite), with assertion-level detail; Blackbird assertions outside its smoke
contract are ``out_of_scope``. A worksheet outside the approved scope is refused (exit 2). Nothing is contacted.

``evaluate`` reads a results directory: one ``bioaf-transport-acceptance-result/1`` file per target and case, one
``bioaf-transport-acceptance-cleanup/1`` file per target, and the sanitized reports in its ``reports/`` folder. Each
observation names its report row; the evaluator reads that row itself (group or key exchange and trust), classifies it
with the collector's own lists and fails a result whose claim differs or a row that labels a group inconsistently. The
row must be the required connection (the observation's protocol, an allowed source kind, the target's peer for its
role, for a capture the ``<target>.<case>`` operation reference and the client role's container, for a browser row an
allowed request type) and serve one observation only; an observation marked ``pending`` keeps its case pending; a partial
report, an unfinished capture or a probe error makes it incomplete, and a rekey observation needs a seen rekey.
Every report must fall between the approval and the result, and one collector report taken on the installation must
show the frozen revision and running images. Each approved case gets one outcome, in this precedence: deferred,
pending (no result), stale (other revision, images or report time), failed (an assertion failed, a controlled path was
classical, trust failed or a claim contradicts its report), infrastructure, incomplete (a required assertion or
observation is missing or unknown), then deferred or pending again for an assertion a dependency holds back (a pass
recorded for it does not count), then passed. A provider path observed classical is listed as provider-limited, not
hidden. Cleanup is reported separately per target. Evidence that contains signed URL queries, bearer tokens or private
keys is refused (exit 2) without echoing it. Exit 0 only when every approved case passed and every cleanup passed;
otherwise 1.

    python3 scripts/security/transport_acceptance.py plan --worksheet worksheet.json
    python3 scripts/security/transport_acceptance.py evaluate --worksheet worksheet.json --results results/ --json

Standard library only. Procedure: docs/operations/crypto-acceptance.md.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import re
import sys

EXIT_OK, EXIT_INCOMPLETE, EXIT_REFUSED = 0, 1, 2
_HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SCENARIOS = os.path.join(
    os.path.dirname(os.path.dirname(_HERE)), "tests", "integration", "fixtures", "crypto-acceptance", "scenarios.json"
)
PROVIDERS = ("gcp", "aws")
KINDS = ("disposable", "blackbird")
MAX_PER_CLOUD_USD = 75
MAX_LIFETIME_HOURS = 24
REVISION = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
ASSERTION_OUTCOMES = ("passed", "failed", "infrastructure", "incomplete")
SECRETS = re.compile(
    r"X-Goog-Signature=|X-Amz-Signature=|X-Amz-Credential=|[?&]Signature=|Bearer\s+[A-Za-z0-9._-]{8,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\"access_token\"\s*:",
)


REPORTS_DIR = "reports"
# Target names form the capture tools' operation reference <target>.<case>, which they accept as [A-Za-z0-9._-]{1,64}.
TARGET_NAME = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
REPORT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json$")


def _collector():
    spec = importlib.util.spec_from_file_location(
        "_bioaf_crypto_diagnostics", os.path.join(_HERE, "crypto_diagnostics.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The collector's own group and key exchange names: one classification for every report kind.
_cd = _collector()
TLS_HYBRID, TLS_CLASSICAL = _cd.HYBRID_GROUPS, _cd.CLASSICAL_GROUPS
SSH_HYBRID, SSH_CLASSICAL = _cd.HYBRID_SSH_KEX, _cd.CLASSICAL_SSH_KEX


class Refused(Exception):
    pass


def _load(path: str, what: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        raise Refused(f"{what} could not be read: {exc}") from exc


def validate_worksheet(ws: dict, scenarios: dict) -> None:
    problems = []
    for key in ("approved_by", "approved_at", "approval_reference", "cleanup_owner"):
        if not str(ws.get(key) or "").strip():
            problems.append(f"{key} is required")
    budget = ws.get("budget") or {}
    per_cloud, stop = budget.get("per_cloud_usd"), budget.get("stop_new_work_usd")
    if not isinstance(per_cloud, (int, float)) or not 0 < per_cloud <= MAX_PER_CLOUD_USD:
        problems.append(f"budget per_cloud_usd must be above 0 and at most {MAX_PER_CLOUD_USD}")
    if not isinstance(stop, (int, float)) or not isinstance(per_cloud, (int, float)) or not 0 < stop < per_cloud:
        problems.append("budget stop_new_work_usd must be above 0 and below per_cloud_usd")
    lifetime = budget.get("installation_lifetime_hours")
    if not isinstance(lifetime, (int, float)) or not 0 < lifetime <= MAX_LIFETIME_HOURS:
        problems.append(f"installation lifetime must be at most {MAX_LIFETIME_HOURS} hours")
    known = {c["id"] for c in scenarios["cases"]}
    targets = ws.get("targets") or []
    if not targets:
        problems.append("at least one target is required")
    names = [t.get("name") for t in targets]
    for name in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"target {name} is named twice")
    for t in targets:
        name = t.get("name") or "?"
        if not TARGET_NAME.match(str(t.get("name") or "")):
            problems.append(
                f"target {name}: name must be 1-60 letters, digits, '_' or '-' (it forms the capture operation "
                "reference <target>.<case>)"
            )
        if t.get("provider") not in PROVIDERS:
            problems.append(f"target {name}: provider {t.get('provider')} is not one of {', '.join(PROVIDERS)}")
        if t.get("kind") not in KINDS:
            problems.append(f"target {name}: kind {t.get('kind')} is not one of {', '.join(KINDS)}")
        if not REVISION.match(str(t.get("revision") or "")):
            problems.append(f"target {name}: revision must be a full commit SHA")
        images = t.get("images") or {}
        if not images or not all(DIGEST.match(str(v)) for v in images.values()):
            problems.append(f"target {name}: every image must be frozen as a sha256 digest")
        for case in t.get("cases") or []:
            if case not in known:
                problems.append(f"target {name}: unknown case {case}")
        peers = t.get("peers") or {}
        by_id = {c["id"]: c for c in scenarios["cases"]}
        roles = sorted({o["peer"] for c in t.get("cases") or [] if c in by_id for o in by_id[c]["observations"]})
        missing = [r for r in roles if not str(peers.get(r) or "").strip()]
        if missing:
            problems.append(f"target {name}: peers must name {', '.join(missing)}")
        clients = t.get("clients") or {}
        client_roles = sorted(
            {
                o["client"]
                for c in t.get("cases") or []
                if c in by_id
                for o in by_id[c]["observations"]
                if o.get("client")
            }
        )
        missing = [r for r in client_roles if not str(clients.get(r) or "").strip()]
        if missing:
            problems.append(f"target {name}: clients must name the container for {', '.join(missing)}")
        if t.get("kind") == "blackbird":
            outside = [c for c in t.get("cases") or [] if c not in scenarios["blackbird_cases"]]
            if outside:
                problems.append(
                    f"target {name}: blackbird smoke allows only {scenarios['blackbird_cases']}, not {outside}"
                )
    if problems:
        raise Refused("worksheet refused: " + "; ".join(problems))


def case_plan(case: dict, target: dict, ws: dict, scenarios: dict) -> dict:
    released = set(ws.get("released_dependencies") or [])
    assertions = {a: {"state": "runnable"} for a in case["assertions"]}
    state, reason = "runnable", ""
    for dep in case["dependencies"]:
        if dep["name"] in released or target["provider"] not in dep["clouds"]:
            continue
        why = f"{dep['effect']} on {dep['name']} (owner {dep['owner']}): {dep['next_action']}"
        if dep["assertions"]:
            for a in dep["assertions"]:
                assertions[a] = {"state": dep["effect"], "reason": why}
        elif state == "runnable" or (state == "pending" and dep["effect"] == "deferred"):
            state, reason = dep["effect"], why
    if target["kind"] == "blackbird":
        for a in scenarios["blackbird_excluded_assertions"]:
            if a in assertions:
                assertions[a] = {"state": "out_of_scope", "reason": "outside the Blackbird smoke contract"}
    return {"target": target["name"], "case": case["id"], "state": state, "reason": reason, "assertions": assertions}


def build_plan(ws: dict, scenarios: dict) -> list[dict]:
    by_id = {c["id"]: c for c in scenarios["cases"]}
    return [case_plan(by_id[c], t, ws, scenarios) for t in ws["targets"] for c in t["cases"]]


def _scan_secrets(path: str, text: str) -> None:
    if SECRETS.search(text):
        raise Refused(
            f"evidence refused: {os.path.basename(path)} contains secret material (signed URL query, token "
            "or private key); sanitize it and record again"
        )


def _read_reports(directory: str) -> dict:
    """Every file under <results>/reports/, scanned for secrets; the JSON ones by name."""
    reports = {}
    root = os.path.join(directory, REPORTS_DIR)
    if not os.path.isdir(root):
        return reports
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        _scan_secrets(path, text)
        if REPORT_NAME.match(name):
            try:
                reports[name] = json.loads(text)
            except ValueError as exc:
                raise Refused(f"report {name} is not JSON: {exc}") from exc
    return reports


def read_results(directory: str, ws: dict) -> tuple[dict, dict, dict]:
    results, cleanup = {}, {}
    reports = _read_reports(directory)
    targets = {t["name"] for t in ws["targets"]}
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        _scan_secrets(path, text)
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise Refused(f"{name} is not JSON: {exc}") from exc
        if data.get("target") not in targets:
            raise Refused(f"{name} is evidence for {data.get('target')}, which the worksheet does not approve")
        if data.get("schema") == "bioaf-transport-acceptance-cleanup/1":
            cleanup[data["target"]] = data
        elif data.get("schema") == "bioaf-transport-acceptance-result/1":
            results[(data["target"], data.get("case"))] = data
        else:
            raise Refused(f"{name} has an unknown schema {data.get('schema')}")
        for ref in _report_names(data):
            if not REPORT_NAME.match(ref):
                raise Refused(f"{name} names evidence {ref!r} outside {REPORTS_DIR}/; name a file in that directory")
    return results, cleanup, reports


def _report_names(result: dict) -> list[str]:
    names = [str(r) for r in result.get("reports") or []]
    for obs in (result.get("observations") or {}).values():
        evidence = (obs or {}).get("evidence")
        if isinstance(evidence, dict) and "report" in evidence:
            names.append(str(evidence["report"]))
    return names


def classify(group, kind: str) -> str:
    hybrid, classical = (TLS_HYBRID, TLS_CLASSICAL) if kind == "tls" else (SSH_HYBRID, SSH_CLASSICAL)
    if group in hybrid:
        return "hybrid_observed"
    if group in classical:
        return "classical_observed"
    return "unknown"


def _index(items, value):
    if isinstance(value, int) and not isinstance(value, bool) and isinstance(items, list) and 0 <= value < len(items):
        item = items[value]
        return item if isinstance(item, dict) else None
    return None


def derive(evidence, reports: dict) -> tuple[dict | None, str]:
    """(facts, problem): what the referenced report row itself shows. Facts: protocol (``kind``), source kind, peer,
    the capture's operation reference, trust, group, the status the evaluator classifies from that group, the row's
    own status label (``labelled``, checked for consistency), whether a rekey was seen, and ``gaps``: why the
    enclosing capture or report is incomplete."""
    if not isinstance(evidence, dict) or not evidence.get("report"):
        return None, "names no report row"
    name = evidence["report"]
    data = reports.get(name)
    if not isinstance(data, dict):
        return None, f"report {name} was not recorded"
    schema, gaps, operation, rekeyed, client, request_type = data.get("schema"), [], None, False, None, None
    if schema == 1:
        if data.get("completeness") != "complete" or data.get("errors"):
            gaps.append(
                f"report {name} is {data.get('completeness') or 'unmarked'}: {', '.join(data.get('errors') or [])}"
            )
        row = _index(data.get("observations"), evidence.get("row"))
        if row is None:
            return None, f"report {name} has no observation row {evidence.get('row')!r}"
        target = row.get("target") if isinstance(row.get("target"), dict) else {}
        peer = f"{target.get('host')}:{target.get('port')}"
        if row.get("kind") == "tls":
            source, kind, group, trust, labelled = (
                "probe",
                "tls",
                row.get("negotiated_group"),
                row.get("trust"),
                row.get("status"),
            )
        elif row.get("kind") == "ssh":
            source, kind, group, trust, labelled = "probe", "ssh", row.get("kex"), row.get("trust"), row.get("status")
        elif row.get("kind") == "tls_observation":
            conn = _index(row.get("connections"), evidence.get("connection"))
            if conn is None:
                return None, f"report {name} row {evidence.get('row')} has no connection {evidence.get('connection')!r}"
            source, kind, group, labelled = "observer", "tls", conn.get("group"), conn.get("status")
            peer, operation, client = row.get("peer"), row.get("operation_ref"), row.get("target_container")
            trust = {"continued": "verified", "refused": "failed"}.get(conn.get("client_outcome"), "unknown")
            if row.get("status") != "observed" or row.get("error"):
                gaps.append(
                    f"capture in report {name} row {evidence.get('row')} is {row.get('status')} ({row.get('error')})"
                )
        else:
            return None, f"report {name} row {evidence.get('row')} is not a TLS or SSH observation"
    elif schema == "bioaf-browser-tls/1":
        req = _index(data.get("requests"), evidence.get("request"))
        if req is None:
            return None, f"report {name} has no request {evidence.get('request')!r}"
        source, kind, labelled, peer, operation = (
            "browser",
            "tls",
            req.get("status"),
            req.get("host"),
            data.get("operation_ref"),
        )
        request_type = req.get("type")
        group = None if req.get("from_cache") else req.get("key_exchange_group")
        trust = "verified" if req.get("http_status") is not None and not req.get("from_cache") else "unknown"
        if data.get("status") != "observed" or data.get("error"):
            gaps.append(f"browser capture {name} is {data.get('status')} ({data.get('error')})")
    elif schema == "bioaf-ssh-transport/1":
        obs = data.get("observation")
        exchanges = (obs or {}).get("exchanges") if isinstance(obs, dict) else None
        if not isinstance(exchanges, list) or not exchanges:
            return None, f"report {name} has no observed key exchange"
        # Every exchange on the connection, rekeys included, must be hybrid: the first non-hybrid one decides.
        source, kind, labelled, trust, peer = (
            "ssh_probe",
            "ssh",
            obs.get("status"),
            obs.get("trust"),
            obs.get("host_key_sha256"),
        )
        group = next((e for e in exchanges if e not in SSH_HYBRID), exchanges[0])
        rekeyed = len(exchanges) > 1
        if obs.get("error"):
            gaps.append(f"ssh probe {name} reported {obs.get('error')}")
    else:
        return None, f"report {name} has an unknown schema {schema!r}"
    trust = trust if trust in ("verified", "failed") else "unknown"
    status = classify(group, kind) if trust == "verified" else "unverified"
    facts = {"report": name, "kind": kind, "source": source, "peer": peer, "operation": operation, "group": group}
    facts.update(trust=trust, status=status, labelled=labelled, rekeyed=rekeyed, gaps=gaps)
    facts.update(client=client, request_type=request_type)
    return facts, ""


def binding(obs: dict, facts: dict, target: dict, case_id: str) -> list[str]:
    """Why this row is not evidence of the required connection: protocol, source kind, peer and operation."""
    problems = []
    if facts["kind"] != obs["protocol"]:
        problems.append(f"needs {obs['protocol'].upper()} but report {facts['report']} shows {facts['kind'].upper()}")
    if facts["source"] not in obs["sources"]:
        problems.append(f"needs a {' or '.join(obs['sources'])} row, not a {facts['source']} row")
    expected = (target.get("peers") or {}).get(obs["peer"])
    if facts["peer"] != expected:
        problems.append(f"needs peer {obs['peer']} ({expected}) but the row shows {facts['peer']}")
    if facts["source"] == "observer" and obs.get("client"):
        container = (target.get("clients") or {}).get(obs["client"])
        if facts["client"] != container:
            problems.append(f"needs a capture of the {obs['client']} ({container}), not of {facts['client']}")
    if facts["source"] == "browser" and obs.get("request_types") and facts["request_type"] not in obs["request_types"]:
        problems.append(f"needs a {' or '.join(obs['request_types'])} request, not {facts['request_type']}")
    if facts["source"] in ("observer", "browser") and facts["operation"] != f"{target['name']}.{case_id}":
        problems.append(f"the capture is of operation {facts['operation']!r}, not {target['name']}.{case_id}")
    return problems


def _when(value):
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def provenance(result: dict, target: dict, ws: dict, reports: dict) -> list[str]:
    """Why the result's reports are not this installation's evidence from this run (empty when they are)."""
    problems, bound = [], False
    start, end = _when(ws.get("approved_at")), _when(result.get("recorded_at"))
    frozen = set((target.get("images") or {}).values())
    for name in sorted(set(_report_names(result))):
        data = reports.get(name)
        if not isinstance(data, dict):
            continue
        at = _when(data.get("generated_at"))
        if at is None or start is None or end is None or not start <= at <= end:
            problems.append(f"report {name} was not generated between the approval and the result")
        if data.get("schema") != 1 or not isinstance(data.get("installation"), dict):
            continue
        revision = data["installation"].get("checkout_revision")
        running = {c.get("image_id") for c in data.get("serving_containers") or [] if isinstance(c, dict)}
        if revision != target["revision"] or not frozen <= running:
            problems.append(f"report {name} is from another revision or other running images")
        else:
            bound = True
    if not bound:
        problems.append(
            "no collector report taken on this installation (--checkout) shows the frozen revision and images"
        )
    return problems


def evaluate_case(planned: dict, case: dict, target: dict, result: dict | None, ws: dict, reports: dict) -> dict:
    out = {"target": planned["target"], "case": planned["case"], "provider_limited": [], "problems": []}
    if planned["state"] != "runnable":
        return {**out, "outcome": planned["state"], "problems": [planned["reason"]]}
    if result is None:
        return {**out, "outcome": "pending", "problems": ["no result was recorded"]}
    if result.get("revision") != target["revision"] or result.get("images") != target["images"]:
        return {**out, "outcome": "stale", "problems": ["recorded for another revision or other images"]}
    stale = provenance(result, target, ws, reports)
    if stale:
        return {**out, "outcome": "stale", "problems": stale}
    failed, infra, incomplete = [], [], []
    held = {"deferred": [], "pending": []}
    for name, spec in planned["assertions"].items():
        got = (result.get("assertions") or {}).get(name)
        outcome = (got or {}).get("outcome")
        if spec["state"] in held:
            # Held back by a dependency: a recorded pass is not evidence yet, a recorded failure still is.
            if outcome == "failed":
                failed.append(f"assertion {name} failed")
            held[spec["state"]].append(f"assertion {name} {spec['state']}: {spec.get('reason', '')}")
            continue
        if spec["state"] != "runnable":
            continue
        if outcome not in ASSERTION_OUTCOMES:
            incomplete.append(f"assertion {name} not recorded")
        elif outcome == "failed":
            failed.append(f"assertion {name} failed")
        elif outcome == "infrastructure":
            infra.append(f"assertion {name}: infrastructure failure")
        elif outcome == "incomplete":
            incomplete.append(f"assertion {name} incomplete")
    used: dict = {}
    for obs in case["observations"]:
        if obs.get("pending"):
            # No validated route can observe it yet: whatever was recorded for it is not evidence.
            p = obs["pending"]
            held["pending"].append(
                f"observation {obs['name']} pending: {p['reason']} (owner {p['owner']}): {p['next_action']}"
            )
            continue
        claim = (result.get("observations") or {}).get(obs["name"])
        if not isinstance(claim, dict):
            incomplete.append(f"observation {obs['name']}: missing")
            continue
        facts, why = derive(claim.get("evidence"), reports)
        if facts is None:
            incomplete.append(f"observation {obs['name']}: evidence {why}")
            continue
        locator = json.dumps(claim.get("evidence"), sort_keys=True)
        wrong = binding(obs, facts, target, planned["case"])
        if locator in used:
            wrong.append(f"the same row is already evidence for {used[locator]}")
        used.setdefault(locator, obs["name"])
        if wrong:
            failed.append(f"observation {obs['name']}: " + "; ".join(wrong))
            continue
        if facts["gaps"]:
            incomplete.append(f"observation {obs['name']}: " + "; ".join(facts["gaps"]))
            continue
        if obs.get("rekey") and not facts["rekeyed"]:
            incomplete.append(f"observation {obs['name']}: no rekey was observed on the connection")
            continue
        seen = f"{facts['group'] or 'no group'}, trust {facts['trust']}"
        if facts["status"] in ("hybrid_observed", "classical_observed") and facts["labelled"] != facts["status"]:
            failed.append(f"observation {obs['name']}: report {facts['report']} labels {seen} as {facts['labelled']}")
            continue
        mismatch = claim.get("trust") != facts["trust"] or (
            facts["trust"] == "verified"
            and (claim.get("status") != facts["status"] or claim.get("group") != facts["group"])
        )
        if mismatch:
            failed.append(
                f"observation {obs['name']}: the result claims {claim.get('status')} ({claim.get('group')}) "
                f"but report {facts['report']} shows {facts['status']} ({seen})"
            )
        elif facts["trust"] == "failed":
            failed.append(f"observation {obs['name']}: trust failed")
        elif facts["status"] == "classical_observed":
            if obs["controlled"]:
                failed.append(f"observation {obs['name']}: classical on a path bioAF controls ({facts['group']})")
            else:
                out["provider_limited"].append(obs["name"])
        elif facts["status"] != "hybrid_observed":
            incomplete.append(f"observation {obs['name']}: {facts['status']} ({seen})")
    for outcome, items in (("failed", failed), ("infrastructure", infra), ("incomplete", incomplete)):
        if items:
            return {**out, "outcome": outcome, "problems": failed + infra + incomplete}
    for outcome in ("deferred", "pending"):
        if held[outcome]:
            return {**out, "outcome": outcome, "problems": held["deferred"] + held["pending"]}
    return {**out, "outcome": "passed"}


def evaluate(ws: dict, scenarios: dict, directory: str) -> dict:
    results, cleanup, reports = read_results(directory, ws)
    by_id = {c["id"]: c for c in scenarios["cases"]}
    targets = {t["name"]: t for t in ws["targets"]}
    cases = [
        evaluate_case(p, by_id[p["case"]], targets[p["target"]], results.get((p["target"], p["case"])), ws, reports)
        for p in build_plan(ws, scenarios)
    ]
    cleanups = {}
    for name in targets:
        record = cleanup.get(name)
        if record is None:
            cleanups[name] = "pending"
        else:
            cleanups[name] = (
                "passed" if record.get("outcome") == "passed" and not record.get("remaining") else ("cleanup_failed")
            )
    return {"cases": cases, "cleanup": cleanups}


def _table(rows: list[dict], key: str) -> str:
    lines = ["| Target | Case | " + key.capitalize() + " | Detail |", "| --- | --- | --- | --- |"]
    for r in rows:
        detail = r.get("reason") or "; ".join(r.get("problems") or [])
        if r.get("provider_limited"):
            detail = (detail + "; " if detail else "") + "provider-limited: " + ", ".join(r["provider_limited"])
        lines.append(f"| {r['target']} | {r['case']} | {r[key]} | {detail} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "evaluate"):
        p = sub.add_parser(name)
        p.add_argument("--scenarios", default=DEFAULT_SCENARIOS)
        p.add_argument("--worksheet", required=True)
        p.add_argument("--json", action="store_true")
        if name == "evaluate":
            p.add_argument("--results", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return EXIT_REFUSED
    try:
        scenarios = _load(args.scenarios, "the scenario definition")
        ws = _load(args.worksheet, "the worksheet")
        validate_worksheet(ws, scenarios)
        if args.command == "plan":
            data = {"cases": build_plan(ws, scenarios)}
            print(json.dumps(data, indent=2) if args.json else _table(data["cases"], "state"))
            return EXIT_OK
        data = evaluate(ws, scenarios, args.results)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(_table(data["cases"], "outcome"))
        print("\nCleanup: " + ", ".join(f"{t} {o}" for t, o in data["cleanup"].items()))
    ok = all(c["outcome"] == "passed" for c in data["cases"]) and all(o == "passed" for o in data["cleanup"].values())
    return EXIT_OK if ok else EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
