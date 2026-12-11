"""Pull request change classification (scripts/ci/classify_changes.py).

CI runs on every pull request and selects its jobs by what the whole pull request changes: documentation only,
CI configuration only, or anything else (full validation). Unknown paths, workflow files, the classifier itself and
any failure select or fail toward full validation; the exact `ci:full` label forces it.

Standard library and PyYAML only: these tests run in the focused workflow job without the backend environment.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "classify_changes.py"

APPLICATION_JOBS = {
    "terraform-validate",
    "backend-lint",
    "backend-test",
    "frontend-lint",
    "frontend-test",
    "python-sdk",
    "r-sdk",
    "shell-tests",
    "update-agent-systemd",
}
ALWAYS_REQUIRED = {"changes", "security-scan", "dependency-review", "docs-lint"}


@pytest.fixture(scope="module")
def classifier():
    spec = importlib.util.spec_from_file_location("classify_changes", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ── one path ──

DOCS = [
    "README.md",
    "CONTRIBUTING.md",
    "CLAUDE.md",
    "GEMINI.md",
    "RELEASE_NOTES.md",
    "docs/index.md",
    "docs/a/b/deep.md",
    "decisions/ADR-001.md",
    "decisions/sub/ADR-002.md",
    "ai_guides/README.md",
    "ai_guides/tdd.md",
    "changes/unreleased/README.md",
    "changes/unreleased/bmills-something.md",
    ".github/pull_request_template.md",
    "assets/bioAF_Architecture.svg",
    "assets/bioAF_Architecture.png",
]
CI_CONFIG = [".github/dependabot.yml", ".markdownlint.json"]
FULL = [
    # Workflows, whatever changed in them (comments, action pins, setup-uv/setup-node updates).
    ".github/workflows/ci.yml",
    ".github/workflows/release.yml",
    ".github/workflows/new.yaml",
    # Configuration and policy next to the allowlisted files.
    ".github/security-exceptions.json",
    ".github/CODEOWNERS",
    ".github/ISSUE_TEMPLATE/bug.md",
    # Code, tests, fixtures, SDKs, migrations, scripts, contracts, dependencies, images, infrastructure.
    "backend/app/main.py",
    "backend/tests/test_x.py",
    "backend/tests/fixtures/multiqc/README.md",
    "backend/alembic/versions/001_x.py",
    "backend/contracts/internal-openapi.json",
    "backend/contracts/README.md",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "backend/DEPENDENCIES.md",
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/.eslintrc.json",
    "frontend/tsconfig.json",
    "frontend/public/logo.png",
    "frontend/DEPENDENCIES.md",
    "sdk/python/README.md",
    "sdk/r/DESCRIPTION",
    "scripts/ci/classify_changes.py",
    "scripts/ci/workflow_linter_versions.json",
    "scripts/ci/workflow-tests.lock",
    "scripts/ci/README.md",
    "docker/Dockerfile.backend",
    "backend/terraform/modules/x/main.tf",
    "bioaf",
    "install.sh",
    # Near misses of the documentation allowlist.
    "readme.md",
    "README.MD",
    "docs/notes.txt",
    "docs/image.png",
    "docs",
    "ai_guides/README.md.bak",
    "changes/unreleased/nested/entry.md",
    "changes/unreleased/entry.txt",
    "changes/README.md",
    "assets/bioAF-logo.svg",
    "assets/bioAF_Architecture.jpg",
    "sub/README.md",
    "subdocs/x.md",
    "x/docs/y.md",
    ".markdownlint-cli2.yaml",
    "dependabot.yml",
    "unknown-new-top-level-file",
]


@pytest.mark.parametrize("path", DOCS)
def test_documentation_paths_are_documentation(classifier, path):
    assert classifier.classify_path(path) == "docs"


@pytest.mark.parametrize("path", CI_CONFIG)
def test_ci_configuration_paths_are_ci_configuration(classifier, path):
    assert classifier.classify_path(path) == "ci-config"


@pytest.mark.parametrize("path", FULL)
def test_every_other_path_selects_full_validation(classifier, path):
    assert classifier.classify_path(path) == "full"


# ── a whole pull request ──


@pytest.mark.parametrize(
    ("paths", "mode"),
    [
        (["README.md"], "docs"),
        (["docs/a.md", "ai_guides/tdd.md", "assets/bioAF_Architecture.png"], "docs"),
        ([".github/dependabot.yml"], "ci-config"),
        ([".markdownlint.json", "README.md"], "ci-config"),
        (["backend/app/x.py"], "full"),
        (["frontend/src/x.tsx"], "full"),
        (["README.md", "backend/app/x.py"], "full"),
        ([".github/dependabot.yml", ".github/workflows/ci.yml"], "full"),
        (["README.md", "something-new"], "full"),
        ([], "full"),
    ],
)
def test_a_pull_request_takes_its_strongest_mode(classifier, paths, mode):
    assert classifier.classify(paths, labels=[]).mode == mode


def test_the_reasons_name_what_forced_the_mode(classifier):
    result = classifier.classify(["README.md", "backend/app/x.py", "zzz"], labels=[])
    assert result.mode == "full"
    assert any("backend/app/x.py" in r for r in result.reasons)
    assert any("zzz" in r for r in result.reasons)
    assert classifier.classify([], labels=[]).reasons


@pytest.mark.parametrize("paths", [["README.md"], [".github/dependabot.yml"], ["backend/app/x.py"]])
def test_the_ci_full_label_forces_full_validation(classifier, paths):
    result = classifier.classify(paths, labels=["bug", "ci:full"])
    assert result.mode == "full"
    assert any("ci:full" in r for r in result.reasons)


@pytest.mark.parametrize("label", ["CI:FULL", "ci:full ", "ci-full", "ci:fuller", "no-changelog", "$(touch x)"])
def test_other_labels_leave_classification_alone(classifier, label):
    assert classifier.classify(["README.md"], labels=[label]).mode == "docs"


def test_each_mode_skips_only_application_and_lint_jobs(classifier):
    assert set(classifier.allowed_skips("full")) == set()
    assert set(classifier.allowed_skips("ci-config")) == APPLICATION_JOBS
    assert set(classifier.allowed_skips("docs")) == APPLICATION_JOBS | {"workflow-lint"}
    for mode in ("full", "ci-config", "docs"):
        assert not set(classifier.allowed_skips(mode)) & ALWAYS_REQUIRED


# ── the command, against real git history ──


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, changes: dict[str, str | None], message: str) -> str:
    for rel, text in changes.items():
        if text is None:
            _git(repo, "rm", "-q", rel)
        else:
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text)
            _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, {"README.md": "a\n", "backend/app/x.py": "x = 1\n", "docs/old.md": "o\n"}, "base")
    return repo


def _run(repo: Path, base: str, head: str, labels: list[str] | None = None, event: bool = True):
    out, summary, event_path = repo.parent / "out", repo.parent / "summary.md", repo.parent / "event.json"
    out.write_text("")
    if event:
        event_path.write_text(json.dumps({"pull_request": {"labels": [{"name": n} for n in (labels or [])]}}))
    done = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--base",
            base,
            "--head",
            head,
            "--event",
            str(event_path) if event else str(repo.parent / "missing.json"),
            "--output",
            str(out),
            "--summary",
            str(summary),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "GITHUB_SHA": "merge-sha"},
    )
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    return done, outputs, summary.read_text() if summary.exists() else ""


def test_the_command_classifies_every_commit_of_the_pull_request(repo):
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "pr")
    _commit(repo, {"backend/app/x.py": "x = 2\n"}, "code first")
    head = _commit(repo, {"README.md": "b\n"}, "docs last")
    done, outputs, summary = _run(repo, base, head)
    assert done.returncode == 0, done.stderr
    assert outputs["mode"] == "full"
    assert json.loads(outputs["allowed_skips"]) == []
    assert "backend/app/x.py" in summary and "full" in summary


def test_the_command_measures_from_the_merge_base(repo):
    _git(repo, "switch", "-q", "-c", "pr")
    head = _commit(repo, {"docs/new.md": "n\n"}, "docs")
    _git(repo, "switch", "-q", "main")
    moved_base = _commit(repo, {"backend/app/x.py": "x = 3\n"}, "main moved on")
    done, outputs, _ = _run(repo, moved_base, head)
    assert done.returncode == 0, done.stderr
    assert outputs["mode"] == "docs", "main's own later code change must not count against the pull request"
    # dec-sec step 05: documentation needs no transport fixtures either.
    assert set(json.loads(outputs["allowed_skips"])) == APPLICATION_JOBS | {"workflow-lint", "crypto-fixtures"}


@pytest.mark.parametrize(
    ("change", "mode"),
    [
        ({"docs/old.md": None}, "docs"),
        ({"backend/app/x.py": None}, "full"),
    ],
)
def test_deleted_paths_are_classified(repo, change, mode):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, change, "delete")
    assert _run(repo, base, head)[1]["mode"] == mode


def test_a_rename_counts_both_its_old_and_new_path(repo):
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", "backend/app/x.py", "docs/x.md")
    head = _commit(repo, {}, "rename code into docs")
    done, outputs, summary = _run(repo, base, head)
    assert outputs["mode"] == "full"
    assert "backend/app/x.py" in summary


def test_the_label_forces_full_through_the_event(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"README.md": "c\n"}, "docs")
    assert _run(repo, base, head)[1]["mode"] == "docs"
    done, outputs, summary = _run(repo, base, head, labels=["ci:full"])
    assert outputs["mode"] == "full" and "ci:full" in summary


@pytest.mark.parametrize("bad", ["0" * 40, "not-a-ref"])
def test_an_unavailable_diff_fails_without_selecting_a_mode(repo, bad):
    head = _git(repo, "rev-parse", "HEAD")
    done, outputs, _ = _run(repo, bad, head)
    assert done.returncode != 0
    assert "mode" not in outputs and "allowed_skips" not in outputs
    assert "::error::" in done.stdout + done.stderr


def test_an_unreadable_event_fails_without_selecting_a_mode(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"README.md": "d\n"}, "docs")
    done, outputs, _ = _run(repo, base, head, event=False)
    assert done.returncode != 0 and "mode" not in outputs


def test_the_summary_records_the_commits_and_mode(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"README.md": "e\n"}, "docs")
    _, _, summary = _run(repo, base, head)
    assert head in summary and "merge-sha" in summary and "docs" in summary


def test_a_label_name_is_data_in_the_summary(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"README.md": "f\n"}, "docs")
    marker = repo.parent / "executed"
    done, outputs, _ = _run(repo, base, head, labels=[f"$(touch {marker})", "`touch x`"])
    assert done.returncode == 0 and outputs["mode"] == "docs" and not marker.exists()


# ── the report for a cheaper mode ──


def test_a_cheaper_mode_reports_that_tests_were_not_required(classifier):
    needs = {
        "changes": {"result": "success"},
        "docs-lint": {"result": "success"},
        "backend-test": {"result": "skipped"},
    }
    text = classifier.mode_report("docs", json.dumps(needs))
    assert text.startswith("<!-- bioaf-coverage-report -->")
    assert "not required" in text and "docs" in text
    assert "| docs-lint | success |" in text and "| backend-test | skipped |" in text


# ── transport fixture selection (dec-sec step 05) ──
#
# A second, independent decision: whether the expensive transport fixture shards (crypto-fixtures) must run. Any path
# that can change what those fixtures exercise selects them, as does anything unmapped; only documentation, CI
# configuration and explicitly unrelated application paths leave them out.

TRANSPORT = [
    "docker/nginx.conf",
    "docker/docker-compose.yml",
    "docker/Dockerfile.backend",
    "docker/Dockerfile.frontend",
    "docker/image-inputs.json",
    "docker/executable-evidence/terraform.json",
    "installer/tls.sh",
    "installer/ssh_access.sh",
    "install.sh",
    "install-gcp.sh",
    "install-aws.sh",
    "bioaf",
    "scripts/update-agent.sh",
    "scripts/update_host_io.py",
    "scripts/host_maintenance_agent.py",
    "maintenance/bioaf_maintenance/portal.py",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "frontend/package.json",
    "frontend/package-lock.json",
    "scripts/security/crypto_diagnostics.py",
    "scripts/security/tls_observer.py",
    "scripts/docker_runtime.py",
    "tests/shell/crypto_fixture.bash",
    "tests/shell/test_tls_ingress_acceptance.bats",
    "tests/shell/fixtures/crypto/images/tls-probe-client.ref",
    "tests/shell/suites.json",
    "tests/integration/first_update_from_release.sh",
    "tests/integration/fixtures/crypto-acceptance/scenarios.json",
    "backend/app/adapters/storage/gcs.py",
    "backend/app/adapters/kubernetes/client.py",
    "backend/app/adapters/work_nodes/node_ssh.py",
    "backend/app/notebook_gateway/transport.py",
    "backend/app/platform/ssh_transport.py",
    "backend/app/platform/git_trust.py",
    "backend/app/cli/ssh_transport_probe.py",
    "backend/app/services/smtp_transport.py",
    "backend/app/services/webhook_transport.py",
    "backend/app/services/public_fetch.py",
    "backend/app/services/upgrade_service.py",
    "backend/app/services/terraform_executor.py",
    "backend/app/services/llm_provider_clients/anthropic.py",
    "backend/app/services/literature/openalex.py",
    "backend/app/services/notification_channels/slack_adapter.py",
    "backend/terraform/modules/gke/main.tf",
    "backend/tests/test_smtp_transport.py",
    "scripts/ci/classify_changes.py",
    "scripts/ci/shell_suites.py",
    "scripts/ci/bats_status.py",
    "scripts/ci/transport_release_status.py",
    ".github/workflows/ci.yml",
    ".github/workflows/release.yml",
    # Unmapped: anything this list does not name, including new top-level files and unknown directories.
    "unknown-new-top-level-file",
    "backend/app/new_module.py",
    "newdir/x.py",
]
UNRELATED = [
    "frontend/src/app/projects/page.tsx",
    "frontend/src/components/Button.tsx",
    "frontend/tests/components/Button.test.tsx",
    "frontend/public/logo.png",
    "backend/app/models/project.py",
    "backend/app/schemas/project.py",
    "backend/alembic/versions/200_x.py",
    "backend/tests/test_project_service.py",
]
# API, service and SDK code is read: it leaves the fixtures out only when it opens no network or TLS connection of its
# own. A path whose content cannot be read selects them.
CONTENT_CHECKED = [
    "backend/app/api/projects.py",
    "backend/app/services/project_service.py",
    "backend/app/services/qc/multiqc.py",
    "sdk/python/bioaf/models.py",
    "sdk/r/R/models.R",
]
NEUTRAL = "from app.models.project import Project\n\n\ndef name(p: Project) -> str:\n    return p.name\n"
NETWORK = [
    "import ssl\n",
    "import httpx\n",
    "from urllib.request import urlopen\n",
    "    import asyncssh\n",
    "from google.cloud import storage\n",
    "import boto3\n",
    "from kubernetes_asyncio import client\n",
    "reader, writer = await asyncio.open_connection(host, 443, ssl=ctx)\n",
    'subprocess.run(["ssh", host])\n',
    'subprocess.run(["git", "clone", url])\n',
    "library(httr2)\n",
    "resp <- httr::GET(url)\n",
]


@pytest.mark.parametrize("path", TRANSPORT)
def test_transport_relevant_and_unmapped_paths_select_the_fixtures(classifier, path):
    assert classifier.classify_transport([path], []).required is True


@pytest.mark.parametrize("path", UNRELATED + DOCS + CI_CONFIG)
def test_unrelated_documentation_and_ci_configuration_paths_leave_the_fixtures_out(classifier, path):
    assert classifier.classify_transport([path], []).required is False


def reader(content):
    return lambda path: content


@pytest.mark.parametrize("path", CONTENT_CHECKED)
def test_api_service_and_sdk_code_without_its_own_connections_leaves_the_fixtures_out(classifier, path):
    assert classifier.classify_transport([path], [], read=reader(NEUTRAL)).required is False


@pytest.mark.parametrize("snippet", NETWORK)
def test_api_service_or_sdk_code_that_opens_its_own_connection_selects_the_fixtures(classifier, snippet):
    for path in ("backend/app/services/new_tls_client.py", "backend/app/api/new_route.py", "sdk/r/R/new.R"):
        result = classifier.classify_transport([path], [], read=reader(NEUTRAL + snippet))
        assert result.required is True, (path, snippet)
        assert any(path in r for r in result.reasons)


@pytest.mark.parametrize("path", CONTENT_CHECKED)
def test_unread_api_service_or_sdk_code_selects_the_fixtures(classifier, path):
    assert classifier.classify_transport([path], []).required is True

    def broken(_):
        raise OSError("unreadable")

    assert classifier.classify_transport([path], [], read=broken).required is True


def test_a_deleted_service_file_opens_no_connection(classifier):
    result = classifier.classify_transport(["backend/app/services/old_service.py"], [], read=reader(None))
    assert result.required is False


def test_other_files_in_those_trees_are_unmapped_and_select_the_fixtures(classifier):
    for path in ("sdk/python/pyproject.toml", "sdk/r/DESCRIPTION", "backend/app/services/data.json"):
        assert classifier.classify_transport([path], [], read=reader("x")).required is True, path


def test_one_transport_path_selects_the_whole_pull_request(classifier):
    result = classifier.classify_transport(["frontend/src/a.tsx", "docker/nginx.conf", "README.md"], [])
    assert result.required is True
    assert any("docker/nginx.conf" in r for r in result.reasons)
    assert not any("frontend/src/a.tsx" in r for r in result.reasons)


def test_the_ci_full_label_selects_the_fixtures(classifier):
    result = classifier.classify_transport(["frontend/src/a.tsx"], ["ci:full"])
    assert result.required is True and any("ci:full" in r for r in result.reasons)


def test_an_empty_diff_selects_the_fixtures(classifier):
    assert classifier.classify_transport([], []).required is True


def test_the_fixtures_may_be_skipped_only_when_not_required(classifier):
    for mode in ("full", "ci-config", "docs"):
        assert "crypto-fixtures" not in classifier.allowed_skips(mode, transport_required=True)
        assert "crypto-fixtures" in classifier.allowed_skips(mode, transport_required=False)
        assert set(classifier.allowed_skips(mode)) == set(classifier.allowed_skips(mode, transport_required=True))


def test_the_command_reports_the_transport_selection(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"docker/nginx.conf": "events {}\n"}, "nginx")
    done, outputs, summary = _run(repo, base, head)
    assert done.returncode == 0, done.stderr
    assert outputs["transport_required"] == "true"
    assert "crypto-fixtures" not in json.loads(outputs["allowed_skips"])
    assert "docker/nginx.conf" in summary and "transport" in summary.lower()


def test_the_command_skips_the_fixtures_for_an_unrelated_full_change(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"frontend/src/app/page.tsx": "export {}\n"}, "ui")
    done, outputs, _ = _run(repo, base, head)
    assert done.returncode == 0, done.stderr
    assert outputs["mode"] == "full"
    assert outputs["transport_required"] == "false"
    assert json.loads(outputs["allowed_skips"]) == ["crypto-fixtures"]


def test_the_command_reads_a_changed_service_at_the_head_commit(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"backend/app/services/plain_service.py": "x = 1\n"}, "plain")
    _, outputs, _ = _run(repo, base, head)
    assert outputs["transport_required"] == "false"
    head2 = _commit(repo, {"backend/app/services/new_tls_client.py": "import ssl\n"}, "client")
    _, outputs, summary = _run(repo, base, head2)
    assert outputs["transport_required"] == "true"
    assert "backend/app/services/new_tls_client.py" in summary


def test_the_command_counts_a_deleted_service_as_opening_nothing(repo):
    _commit(repo, {"backend/app/services/old.py": "import httpx\n"}, "add")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "backend/app/services/old.py")
    head = _commit(repo, {}, "remove")
    _, outputs, _ = _run(repo, base, head)
    assert outputs["transport_required"] == "false"


def test_the_command_skips_the_fixtures_for_documentation(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"docs/new.md": "n\n"}, "docs")
    _, outputs, _ = _run(repo, base, head)
    assert outputs["transport_required"] == "false"
    assert "crypto-fixtures" in json.loads(outputs["allowed_skips"])


def test_a_rename_out_of_a_transport_path_selects_the_fixtures(repo):
    _commit(repo, {"backend/app/platform/git_trust.py": "x = 1\n"}, "add")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "backend/app/services").mkdir(parents=True)
    _git(repo, "mv", "backend/app/platform/git_trust.py", "backend/app/services/project_service.py")
    head = _commit(repo, {}, "move")
    _, outputs, _ = _run(repo, base, head)
    assert outputs["transport_required"] == "true"


def test_the_label_selects_the_fixtures_through_the_event(repo):
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, {"README.md": "g\n"}, "docs")
    _, outputs, _ = _run(repo, base, head, labels=["ci:full"])
    assert outputs["transport_required"] == "true"


@pytest.mark.parametrize("bad", ["0" * 40, "not-a-ref"])
def test_a_failed_classification_writes_no_transport_selection(repo, bad):
    head = _git(repo, "rev-parse", "HEAD")
    done, outputs, _ = _run(repo, bad, head)
    assert done.returncode != 0 and "transport_required" not in outputs
