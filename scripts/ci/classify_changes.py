"""Select the CI mode for a pull request from everything it changes.

Three modes, from cheapest to strongest:

- ``docs``: only allowlisted documentation changed. Markdown lint and the always-on checks run; no application
  tests, services or dependency installation.
- ``ci-config``: only CI configuration that is not a workflow (Dependabot, markdownlint), optionally with
  documentation. Workflow linters and the focused workflow regressions also run.
- ``full``: anything else, including every workflow file, this classifier, unknown paths and an empty diff. Every
  ci.yml job runs.

The whole pull request is classified against its merge base (``base...head``), with renames split into their old
and new paths. The exact label ``ci:full`` forces full validation. Any failure (unreadable diff or event) exits
non-zero without writing a mode, so the merge gate fails instead of granting a cheaper run.

Standard library only:

    python3 scripts/ci/classify_changes.py --base "$BASE_SHA" --head "$HEAD_SHA" --event "$GITHUB_EVENT_PATH" \\
        --output "$GITHUB_OUTPUT" --summary "$GITHUB_STEP_SUMMARY"
    python3 scripts/ci/classify_changes.py report --mode docs --needs "$NEEDS_JSON" --output coverage-report.md

A second, independent selection (dec-sec step 05) decides whether the transport fixture shards (``crypto-fixtures``)
must run: ``transport_required``. Any path that can change what those fixtures exercise selects them (nginx, Compose,
Dockerfiles and image inputs, installers, the updater and maintenance delivery, dependency declarations, the
diagnostics and observers, the fixtures themselves, cloud/cluster/SSH/notebook/Work Node adapters and the shared
TLS/SSH/Git trust and outbound client owners, Terraform, workflows and this classifier). So does API, service or SDK
code that opens a network or TLS connection of its own (read at the head commit), every path this file does not map,
an empty diff and the ``ci:full`` label. Only documentation, CI configuration, the explicitly unrelated application
paths below and API, service or SDK code that opens no connection leave them out. A skipped run carries no fixture
evidence.

Changing these lists changes what CI runs, so this file itself always selects full validation.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

FORCE_FULL_LABEL = "ci:full"
REPORT_MARKER = "<!-- bioaf-coverage-report -->"

DOC_ROOT_FILES = frozenset({"README.md", "CONTRIBUTING.md", "CLAUDE.md", "GEMINI.md", "RELEASE_NOTES.md"})
DOC_TREES = ("docs/", "decisions/", "ai_guides/")  # *.md at any depth
DOC_FLAT_DIRS = ("changes/unreleased/",)  # *.md immediately inside
DOC_FILES = frozenset(
    {".github/pull_request_template.md", "assets/bioAF_Architecture.svg", "assets/bioAF_Architecture.png"}
)
CI_CONFIG_FILES = frozenset({".github/dependabot.yml", ".markdownlint.json"})

MODES = ("docs", "ci-config", "full")  # weakest to strongest

# ci.yml jobs a cheaper mode may leave unrun. Every other job (the classifier, secret scanning, dependency review,
# markdown lint and the merge gate) runs on every pull request.
APPLICATION_JOBS = (
    "terraform-validate",
    "backend-lint",
    "backend-test",
    "frontend-lint",
    "frontend-test",
    "python-sdk",
    "r-sdk",
    "shell-tests",
    "update-agent-systemd",
)
SKIPS = {
    "full": (),
    "ci-config": APPLICATION_JOBS,
    "docs": (*APPLICATION_JOBS, "workflow-lint"),
}


# Paths that can change what the transport fixtures exercise. Matched as prefixes (a trailing "/" names a tree) or
# exact paths. Derived from the owners named in docs/operations/crypto-inventory.md and each fixture suite's inputs.
TRANSPORT_PATHS = (
    "docker/",
    "installer/",
    "install.sh",
    "install-gcp.sh",
    "install-aws.sh",
    "bioaf",
    "maintenance/",
    "scripts/",
    "tests/shell/",
    "tests/integration/",
    ".github/workflows/",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/next.config.js",
    "backend/terraform/",
    "backend/app/adapters/",
    "backend/app/notebook_gateway/",
    "backend/app/platform/",
    "backend/app/cli/",
    "backend/app/config.py",
    "backend/app/services/smtp_transport.py",
    "backend/app/services/email_service.py",
    "backend/app/services/webhook_transport.py",
    "backend/app/services/webhook_service.py",
    "backend/app/services/public_fetch.py",
    "backend/app/services/outbound_destination.py",
    "backend/app/services/http_policy.py",
    "backend/app/services/lab_document_upload_service.py",
    "backend/app/services/reference_imports.py",
    "backend/app/services/upgrade_service.py",
    "backend/app/services/gitops_service.py",
    "backend/app/services/github_repo_service.py",
    "backend/app/services/nf_core_registry_service.py",
    "backend/app/services/slack_oauth_service.py",
    "backend/app/services/notification_channels/",
    "backend/app/services/llm_provider_clients/",
    "backend/app/services/llm_models_fetch_service.py",
    "backend/app/services/literature/",
    "backend/app/services/install_metrics/",
    "backend/app/services/terraform_executor.py",
    "backend/app/services/terraform_cloud.py",
    "backend/app/services/session_credential_service.py",
    "backend/app/services/host_ssh_access.py",
    "backend/app/services/ssh_access_policy.py",
    "backend/app/services/cellxgene_recipe/",
    "backend/app/services/cellxgene_service.py",
    "backend/app/services/environment_build_service.py",
    "backend/app/services/notebook_gateway_network.py",
    "backend/app/services/eks_endpoint.py",
    "backend/app/services/eks_endpoint_policy.py",
    "backend/app/services/gcs_storage.py",
    "backend/app/services/upload_sessions.py",
    "scripts/ci/classify_changes.py",
)
# Transport owners' own tests: a changed expectation there is a transport change.
TRANSPORT_TEST_MARKERS = ("transport", "ssh", "tls", "smtp", "webhook", "public_fetch", "git_trust", "crypto")
# Application paths that cannot change what the transport fixtures exercise. Anything in no list is unmapped and
# selects the fixtures.
UNRELATED_PATHS = (
    "frontend/src/",
    "frontend/tests/",
    "frontend/public/",
    "backend/app/models/",
    "backend/app/schemas/",
    "backend/alembic/",
    "backend/tests/",
)
# API, service and SDK code: its Python and R files are read at the head commit and leave the fixtures out only when
# they open no network or TLS connection of their own (no client library import, socket/TLS call or network command).
# Their other files, and any file that cannot be read, select the fixtures. A deleted file opens nothing.
CONTENT_CHECKED_PATHS = ("backend/app/api/", "backend/app/services/", "sdk/")
CONTENT_CHECKED_SUFFIXES = (".py", ".R", ".r")
NETWORK_USE = re.compile(
    r"^\s*(?:import|from)\s+(?:httpx|requests|aiohttp|urllib3?|http\.client|ssl|socket|smtplib|asyncssh|paramiko|"
    r"websockets?|grpc|boto3|botocore|aioboto3|aiobotocore|google\.cloud|google\.auth|googleapiclient|kubernetes|"
    r"kubernetes_asyncio|git|pygit2|ftplib|imaplib|poplib)\b"
    r"|\b(?:open_connection|start_tls|create_connection|wrap_socket|SSLContext|create_default_context)\b"
    r"|[\"'](?:ssh|scp|sftp|curl|wget|git|openssl|gcloud|gsutil|aws|kubectl|terraform)[\"']"
    r"|\b(?:library|require|requireNamespace)\(\s*[\"']?(?:httr2?|curl|RCurl|crul)\b|\b(?:httr2?|curl|RCurl|crul)::",
    re.MULTILINE,
)
TRANSPORT_JOB = "crypto-fixtures"


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(path.startswith(p) if p.endswith("/") else path == p for p in patterns)


def transport_reason(path: str, read=None) -> str | None:
    """Why one path selects the transport fixtures, or None when it does not.

    ``read(path)`` returns the file's content at the head commit, or None when the change deleted it.
    """
    if classify_path(path) != "full":
        return None
    if _matches(path, TRANSPORT_PATHS):
        return f"transport input: {path}"
    if path.startswith("backend/tests/") and any(m in path.rsplit("/", 1)[-1] for m in TRANSPORT_TEST_MARKERS):
        return f"transport test: {path}"
    if _matches(path, UNRELATED_PATHS):
        return None
    if _matches(path, CONTENT_CHECKED_PATHS) and path.endswith(CONTENT_CHECKED_SUFFIXES):
        if read is None:
            return f"content not read (transport fixtures run to be safe): {path}"
        try:
            content = read(path)
        except (OSError, UnicodeDecodeError, subprocess.CalledProcessError):
            return f"content unreadable (transport fixtures run to be safe): {path}"
        if content is None:
            return None
        found = NETWORK_USE.search(content)
        return f"opens its own network connection ({found.group(0).strip()}): {path}" if found else None
    return f"unmapped path (transport fixtures run to be safe): {path}"


@dataclass
class TransportResult:
    required: bool
    reasons: list[str] = field(default_factory=list)


def classify_transport(paths: list[str], labels: list[str], read=None) -> TransportResult:
    if FORCE_FULL_LABEL in labels:
        return TransportResult(True, [f"the {FORCE_FULL_LABEL} label selects the transport fixtures"])
    if not paths:
        return TransportResult(True, ["no changed paths were found; the transport fixtures run to be safe"])
    reasons = [r for r in (transport_reason(p, read) for p in sorted(set(paths))) if r]
    if reasons:
        return TransportResult(True, reasons)
    return TransportResult(False, ["no transport input changed: documentation, CI configuration or unrelated paths"])


def classify_path(path: str) -> str:
    """The mode one repository-relative path needs. Matching is exact and case-sensitive."""
    if path in DOC_ROOT_FILES or path in DOC_FILES:
        return "docs"
    if path.endswith(".md"):
        if path.startswith(DOC_TREES):
            return "docs"
        for directory in DOC_FLAT_DIRS:
            if path.startswith(directory) and "/" not in path[len(directory) :]:
                return "docs"
    if path in CI_CONFIG_FILES:
        return "ci-config"
    return "full"


@dataclass
class Result:
    mode: str
    reasons: list[str] = field(default_factory=list)


def classify(paths: list[str], labels: list[str]) -> Result:
    if FORCE_FULL_LABEL in labels:
        return Result("full", [f"the {FORCE_FULL_LABEL} label forces full validation"])
    if not paths:
        return Result("full", ["no changed paths were found; full validation is the safe choice"])
    by_mode: dict[str, list[str]] = {m: [] for m in MODES}
    for path in sorted(set(paths)):
        by_mode[classify_path(path)].append(path)
    mode = max((m for m in MODES if by_mode[m]), key=MODES.index)
    if mode == "full":
        reasons = [f"needs full validation: {p}" for p in by_mode["full"]]
    elif mode == "ci-config":
        reasons = [f"CI configuration: {p}" for p in by_mode["ci-config"]]
    else:
        reasons = ["documentation only"]
    return Result(mode, reasons)


def allowed_skips(mode: str, transport_required: bool = True) -> list[str]:
    skips = list(SKIPS[mode])
    if not transport_required:
        skips.append(TRANSPORT_JOB)
    return skips


def changed_paths(base: str, head: str) -> list[str]:
    """Every path the pull request touches since its merge base; renames count as a deletion and an addition."""
    done = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [p for p in done.stdout.split("\0") if p]


def head_reader(head: str):
    """read(path): the file at ``head``, or None when it does not exist there (the change deleted it)."""

    def read(path: str) -> str | None:
        exists = subprocess.run(["git", "cat-file", "-e", f"{head}:{path}"], capture_output=True)
        if exists.returncode != 0:
            return None
        done = subprocess.run(["git", "show", f"{head}:{path}"], capture_output=True, check=True)
        return done.stdout.decode("utf-8")

    return read


def event_labels(event_path: str) -> list[str]:
    with open(event_path, encoding="utf-8") as f:
        event = json.load(f)
    labels = event["pull_request"].get("labels") or []
    return [str(label["name"]) for label in labels]


def _summary(result: Result, transport: TransportResult, head: str) -> str:
    merge = os.environ.get("GITHUB_SHA", "unknown")
    lines = [
        "### CI mode",
        "",
        f"- Mode: **{result.mode}**",
        f"- Pull request head: `{head}`",
        f"- Tested merge commit: `{merge}`",
        f"- Jobs allowed to skip: {', '.join(allowed_skips(result.mode, transport.required)) or 'none'}",
        "",
        *(f"- {r}" for r in result.reasons),
        "",
        f"### Transport fixtures: {'required' if transport.required else 'not required'}",
        "",
        *(f"- {r}" for r in transport.reasons),
        "",
    ]
    return "\n".join(lines)


def mode_report(mode: str, needs_json: str) -> str:
    """The pull request comment for a cheaper mode: why tests and coverage did not run, and what did."""
    try:
        needs = json.loads(needs_json)
    except json.JSONDecodeError:
        needs = {}
    rows = [f"| {job} | {(value or {}).get('result') or 'missing'} |" for job, value in sorted(needs.items())]
    return "\n".join(
        [
            REPORT_MARKER,
            "## Coverage",
            "",
            f"This pull request was classified as **{mode}**: application tests and coverage were not required, so no "
            "coverage was measured. Add the `ci:full` label to run full validation.",
            "",
            "| Job | Result |",
            "| --- | --- |",
            *rows,
            "",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["report"]:
        parser = argparse.ArgumentParser(description="write the cheaper-mode report")
        parser.add_argument("--mode", required=True, choices=["docs", "ci-config"])
        parser.add_argument("--needs", required=True)
        parser.add_argument("--output", required=True)
        args = parser.parse_args(argv[1:])
        with open(args.output, "w", encoding="utf-8") as out:
            out.write(mode_report(args.mode, args.needs))
        return 0

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--event", required=True, help="the pull_request event payload (GITHUB_EVENT_PATH)")
    parser.add_argument("--output", required=True, help="append mode= and allowed_skips= here (GITHUB_OUTPUT)")
    parser.add_argument("--summary", help="append the selected mode and its reasons here")
    args = parser.parse_args(argv)

    try:
        paths = changed_paths(args.base, args.head)
    except (OSError, subprocess.CalledProcessError):
        print("::error::Could not read the pull request's changes from git; no CI mode was selected.")
        return 1
    try:
        labels = event_labels(args.event)
    except (OSError, ValueError, KeyError, TypeError):
        print("::error::Could not read the pull request's labels from the event; no CI mode was selected.")
        return 1

    result = classify(paths, labels)
    transport = classify_transport(paths, labels, read=head_reader(args.head))
    print(f"mode={result.mode}")
    for reason in result.reasons:
        print(f"  {reason}")
    print(f"transport_required={str(transport.required).lower()}")
    for reason in transport.reasons:
        print(f"  {reason}")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as out:
            out.write(_summary(result, transport, args.head))
    skips = allowed_skips(result.mode, transport.required)
    with open(args.output, "a", encoding="utf-8") as out:
        out.write(
            f"mode={result.mode}\nallowed_skips={json.dumps(skips)}\n"
            f"transport_required={str(transport.required).lower()}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
