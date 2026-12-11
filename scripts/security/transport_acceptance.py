"""Plan and evaluate an explicitly targeted transport acceptance run (dec-sec step 05).

Inputs:
- the scenario definition, tests/integration/fixtures/crypto-acceptance/scenarios.json (S1-S7, one for every
  Installation);
- an operator worksheet naming the approval, cleanup owner, budget, released dependencies and each target with its
  provider, kind (disposable or blackbird), frozen revision, frozen image digests and approved cases.

``plan`` validates the worksheet and prints, per target and case, ``runnable``, ``deferred`` (an owning release has not
shipped) or ``pending`` (a named prerequisite), with assertion-level detail; Blackbird assertions outside its smoke
contract are ``out_of_scope``. A worksheet outside the approved scope is refused (exit 2). Nothing is contacted.

``evaluate`` reads a results directory: one ``bioaf-transport-acceptance-result/1`` file per target and case and one
``bioaf-transport-acceptance-cleanup/1`` file per target. Each approved case gets one outcome, in this precedence:
deferred, pending (no result), stale (other revision or images), failed (an assertion failed, a controlled path was
classical, or trust failed), infrastructure, incomplete (a required assertion or observation is missing or unknown),
then passed. A provider path observed classical is listed as provider-limited, not hidden. Cleanup is reported
separately per target. Evidence that contains signed URL queries, bearer tokens or private keys is refused (exit 2)
without echoing it. Exit 0 only when every approved case passed and every cleanup passed; otherwise 1.

    python3 scripts/security/transport_acceptance.py plan --worksheet worksheet.json
    python3 scripts/security/transport_acceptance.py evaluate --worksheet worksheet.json --results results/ --json

Standard library only. Procedure: docs/operations/crypto-acceptance.md.
"""

from __future__ import annotations

import argparse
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


def read_results(directory: str, ws: dict) -> tuple[dict, dict]:
    results, cleanup = {}, {}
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
        for report in data.get("reports") or []:
            rpath = os.path.join(directory, report)
            if os.path.isfile(rpath):
                with open(rpath, encoding="utf-8") as f:
                    _scan_secrets(rpath, f.read())
    return results, cleanup


def evaluate_case(planned: dict, case: dict, target: dict, result: dict | None) -> dict:
    out = {"target": planned["target"], "case": planned["case"], "provider_limited": [], "problems": []}
    if planned["state"] != "runnable":
        return {**out, "outcome": planned["state"], "problems": [planned["reason"]]}
    if result is None:
        return {**out, "outcome": "pending", "problems": ["no result was recorded"]}
    if result.get("revision") != target["revision"] or result.get("images") != target["images"]:
        return {**out, "outcome": "stale", "problems": ["recorded for another revision or other images"]}
    failed, infra, incomplete = [], [], []
    for name, spec in planned["assertions"].items():
        if spec["state"] != "runnable":
            continue
        got = (result.get("assertions") or {}).get(name)
        outcome = (got or {}).get("outcome")
        if outcome not in ASSERTION_OUTCOMES:
            incomplete.append(f"assertion {name} not recorded")
        elif outcome == "failed":
            failed.append(f"assertion {name} failed")
        elif outcome == "infrastructure":
            infra.append(f"assertion {name}: infrastructure failure")
        elif outcome == "incomplete":
            incomplete.append(f"assertion {name} incomplete")
    for obs in case["observations"]:
        got = (result.get("observations") or {}).get(obs["name"]) or {}
        status, trust = got.get("status"), got.get("trust")
        if trust == "failed":
            failed.append(f"observation {obs['name']}: trust failed")
        elif status == "classical_observed":
            if obs["controlled"]:
                failed.append(f"observation {obs['name']}: classical on a path bioAF controls ({got.get('group')})")
            else:
                out["provider_limited"].append(obs["name"])
        elif status != "hybrid_observed" or trust != "verified":
            incomplete.append(f"observation {obs['name']}: {status or 'missing'}, trust {trust or 'missing'}")
    for outcome, items in (("failed", failed), ("infrastructure", infra), ("incomplete", incomplete)):
        if items:
            return {**out, "outcome": outcome, "problems": failed + infra + incomplete}
    return {**out, "outcome": "passed"}


def evaluate(ws: dict, scenarios: dict, directory: str) -> dict:
    results, cleanup = read_results(directory, ws)
    by_id = {c["id"]: c for c in scenarios["cases"]}
    targets = {t["name"]: t for t in ws["targets"]}
    cases = [
        evaluate_case(p, by_id[p["case"]], targets[p["target"]], results.get((p["target"], p["case"])))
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
