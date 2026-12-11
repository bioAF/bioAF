"""The Bats suite manifest (tests/shell/suites.json, scripts/ci/shell_suites.py; dec-sec step 05).

Every tests/shell/*.bats file belongs to exactly one CI group: `shell` (the Shell Tests job) or one of the two
transport fixture shards (`crypto-fixtures-1`, `crypto-fixtures-2`). A suite nobody runs, a suite run twice and a
listed suite that no longer exists all fail before Bats starts, so moving suites between jobs cannot silently drop one.

Standard library only.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "shell_suites.py"
MANIFEST = REPO / "tests" / "shell" / "suites.json"
GROUPS = ("shell", "crypto-fixtures-1", "crypto-fixtures-2")
# The plan's named transport fixture suites; each must be in a crypto shard.
NAMED_TRANSPORT = {
    "test_tls_ingress_acceptance.bats",
    "test_ssh_backend_transport.bats",
    "test_ssh_admin_host.bats",
    "test_git_ssh_clients.bats",
    "test_tls_observer_container.bats",
    "test_cluster_transport_observed.bats",
    "test_cloud_sdk_transport_observed.bats",
    "test_workload_cli_transport_observed.bats",
    "test_terraform_transport_observed.bats",
    "test_outbound_client_offer.bats",
    "test_browser_tls_observer_chrome.bats",
}


def run(*args: str, cwd: Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd, capture_output=True, text=True)


def make_tree(tmp_path: Path, files: list[str], groups: dict) -> Path:
    shell = tmp_path / "tests" / "shell"
    shell.mkdir(parents=True)
    for name in files:
        (shell / name).write_text("#!/usr/bin/env bats\n")
    (shell / "suites.json").write_text(json.dumps({"groups": groups}))
    return tmp_path


def test_the_repository_manifest_assigns_every_suite_exactly_once():
    done = run("check")
    assert done.returncode == 0, done.stdout + done.stderr
    groups = json.loads(MANIFEST.read_text())["groups"]
    assert tuple(groups) == GROUPS
    listed = [name for names in groups.values() for name in names]
    on_disk = sorted(p.name for p in (REPO / "tests" / "shell").glob("*.bats"))
    assert sorted(listed) == on_disk


def test_the_named_transport_suites_run_in_the_crypto_shards():
    groups = json.loads(MANIFEST.read_text())["groups"]
    crypto = set(groups["crypto-fixtures-1"]) | set(groups["crypto-fixtures-2"])
    assert NAMED_TRANSPORT <= crypto
    assert not NAMED_TRANSPORT & set(groups["shell"])


def test_every_suite_that_starts_docker_fixtures_is_in_a_crypto_shard():
    groups = json.loads(MANIFEST.read_text())["groups"]
    for path in (REPO / "tests" / "shell").glob("*.bats"):
        text = path.read_text()
        if "crypto_fixture_begin" in text or "crypto_require_docker" in text:
            assert path.name not in groups["shell"], path.name


def test_list_prints_one_group_as_paths(tmp_path):
    groups = {"shell": ["a.bats"], "crypto-fixtures-1": ["b.bats"], "crypto-fixtures-2": ["c.bats"]}
    root = make_tree(tmp_path, ["a.bats", "b.bats", "c.bats"], groups)
    done = run("list", "crypto-fixtures-1", cwd=root)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["tests/shell/b.bats"]


@pytest.mark.parametrize(
    ("files", "groups", "problem"),
    [
        (["a.bats", "b.bats"], {"shell": ["a.bats"], "crypto-fixtures-1": [], "crypto-fixtures-2": []}, "b.bats"),
        (["a.bats"], {"shell": ["a.bats"], "crypto-fixtures-1": ["a.bats"], "crypto-fixtures-2": []}, "a.bats"),
        (["a.bats"], {"shell": ["a.bats", "gone.bats"], "crypto-fixtures-1": [], "crypto-fixtures-2": []}, "gone.bats"),
        (["a.bats"], {"shell": ["a.bats"], "crypto-fixtures-1": []}, "crypto-fixtures-2"),
        (["a.bats"], {"shell": ["a.bats"], "crypto-fixtures-1": [], "crypto-fixtures-2": [], "extra": []}, "extra"),
        (["a.bats"], {"shell": ["../a.bats"], "crypto-fixtures-1": [], "crypto-fixtures-2": []}, "../a.bats"),
    ],
    ids=["unassigned", "duplicated", "missing-file", "missing-group", "unknown-group", "path-escape"],
)
def test_an_inconsistent_manifest_fails_and_names_the_problem(tmp_path, files, groups, problem):
    root = make_tree(tmp_path, files, groups)
    for args in (["check"], ["list", "shell"]):
        done = run(*args, cwd=root)
        assert done.returncode != 0
        assert problem in done.stdout + done.stderr
        assert not [line for line in done.stdout.splitlines() if line.startswith("tests/shell/")]


def test_an_unknown_group_is_refused(tmp_path):
    root = make_tree(tmp_path, ["a.bats"], {"shell": ["a.bats"], "crypto-fixtures-1": [], "crypto-fixtures-2": []})
    done = run("list", "nope", cwd=root)
    assert done.returncode != 0


def test_an_unreadable_manifest_fails(tmp_path):
    (tmp_path / "tests" / "shell").mkdir(parents=True)
    (tmp_path / "tests" / "shell" / "suites.json").write_text("{not json")
    assert run("check", cwd=tmp_path).returncode != 0
