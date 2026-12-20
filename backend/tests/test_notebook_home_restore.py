"""The saved home is restored with evidence, and an uncertain restore never overwrites the saved home.

Launch behavior is unchanged: the restore never fails the Pod. It records ``complete``, ``empty`` or
``failed`` in a state volume only the staging containers mount (the user's IDE cannot write it, so a
user-written marker proves nothing). Every write back to the home (Stop, idle stop, manual sync)
reads that state first: after a complete or empty restore it saves to the home as before; after an
uncertain one it saves the local copy to the session's recovery prefix instead, leaving the last
verified home untouched. Pods launched before the state volume existed keep saving to the home.

The rendered shell runs for real here, with stub CLIs on ``PATH`` that record their arguments.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from app.adapters.notebooks.kubernetes import (
    HOME_RESTORE_STATE,
    RESTORE_STATE_DIR,
    KubernetesNotebookProvider,
    home_save_shell,
)
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.settings_contract import ComputeMode

HOME_PREFIX = {"gcs": "gs://bioaf-working/notebooks/7/", "s3": "s3://bioaf-working/notebooks/7/"}
RECOVERY = {
    "gcs": "gs://bioaf-working/sessions/42/home-unverified/",
    "s3": "s3://bioaf-working/sessions/42/home-unverified/",
}


def _storage(kind):
    cls = GcsStorageProvider if kind == "gcs" else S3StorageProvider
    return cls.__new__(cls)


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run(shell: str, tmp_path: Path, stubs: dict[str, str]) -> tuple[str, Path, Path]:
    """Run ``shell`` with its state and home directories moved under ``tmp_path``; return (calls, state, home)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    for name, body in stubs.items():
        _stub(bin_dir, name, f'echo "{name} $*" >> {calls}\n{body}')
    state_dir = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    shell = shell.replace(RESTORE_STATE_DIR, str(state_dir)).replace("/home/jovyan", str(home))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    subprocess.run(["/bin/sh", "-c", shell], env=env, check=True, capture_output=True, timeout=30)
    return (calls.read_text() if calls.exists() else ""), state_dir, home


def _restore_shell(kind: str) -> tuple[str, dict]:
    provider = KubernetesNotebookProvider.__new__(KubernetesNotebookProvider)
    provider._mode = ComputeMode.KUBERNETES
    from unittest.mock import patch

    with patch("app.adapters.registry.get_storage_adapter", return_value=_storage(kind)):
        manifest = provider._build_pod_manifest(
            {"session_type": "jupyter", "session_id": 42, "user_id": 7, "working_bucket": "bioaf-working"}
        )
    [restore] = [c for c in manifest["spec"]["initContainers"] if c["name"] == "gcs-sync-in"]
    return restore["command"][2], manifest


@pytest.mark.parametrize("kind", ["gcs", "s3"])
@pytest.mark.parametrize(
    "stubs,expected",
    [
        ({"gsutil": "exit 0", "aws": "exit 0"}, "complete"),
        ({"gsutil": "exit 1", "aws": "exit 1"}, "failed"),
    ],
    ids=["restored", "failed"],
)
def test_the_restore_records_its_outcome_and_never_fails_the_pod(kind, stubs, expected, tmp_path):
    shell, _ = _restore_shell(kind)
    _, state_dir, _ = _run(shell, tmp_path, {**stubs, "chown": "exit 0"})
    assert (state_dir / HOME_RESTORE_STATE).read_text().strip() == expected


def test_an_empty_gcs_home_is_a_complete_empty_restore(tmp_path):
    shell, _ = _restore_shell("gcs")
    gsutil = (
        'case "$*" in *rsync*) echo "CommandException: No URLs matched" >&2; exit 1;; '
        '*" ls "*|ls*) echo "CommandException: One or more URLs matched no objects." >&2; exit 1;; esac'
    )
    _, state_dir, _ = _run(shell, tmp_path, {"gsutil": gsutil, "chown": "exit 0"})
    assert (state_dir / HOME_RESTORE_STATE).read_text().strip() == "empty"


def test_a_denied_gcs_home_is_not_read_as_empty(tmp_path):
    shell, _ = _restore_shell("gcs")
    gsutil = 'echo "AccessDeniedException: 403 no storage.objects.list access. One or more URLs matched no objects." >&2; exit 1'
    _, state_dir, _ = _run(shell, tmp_path, {"gsutil": gsutil, "chown": "exit 0"})
    assert (state_dir / HOME_RESTORE_STATE).read_text().strip() == "failed"


@pytest.mark.parametrize("kind", ["gcs", "s3"])
def test_jupyter_still_owns_its_restored_home(kind, tmp_path):
    shell, _ = _restore_shell(kind)
    calls, _, home = _run(shell, tmp_path, {"gsutil": "exit 0", "aws": "exit 0", "chown": "exit 0"})
    assert f"chown -R 1000:100 {home}" in calls


@pytest.mark.parametrize("kind", ["gcs", "s3"])
def test_only_the_staging_containers_mount_the_restore_state(kind):
    _, manifest = _restore_shell(kind)
    spec = manifest["spec"]
    mounts = {
        c["name"]: [m for m in c.get("volumeMounts", []) if m["mountPath"] == RESTORE_STATE_DIR]
        for c in [*spec["initContainers"], *spec["containers"]]
    }
    assert mounts["gcs-sync-in"] and not mounts["gcs-sync-in"][0].get("readOnly")
    assert mounts["gcs-sync"] and mounts["gcs-sync"][0]["readOnly"] is True
    assert mounts["notebook"] == []
    assert any(v["name"] == "bioaf-state" for v in spec["volumes"])


def _save(kind: str, tmp_path: Path, state: str | None, *, legacy: bool = False) -> str:
    shell = home_save_shell(_storage(kind), "/home/jovyan", HOME_PREFIX[kind], RECOVERY[kind], auth_prefix="")
    state_dir = tmp_path / "state"
    if not legacy:
        state_dir.mkdir()
        if state is not None:
            (state_dir / HOME_RESTORE_STATE).write_text(state + "\n")
    calls, _, _ = _run(shell, tmp_path, {"gsutil": "exit 0", "aws": "exit 0"})
    return calls


@pytest.mark.parametrize("kind", ["gcs", "s3"])
@pytest.mark.parametrize("state", ["complete", "empty"])
def test_a_verified_restore_saves_to_the_home(kind, state, tmp_path):
    calls = _save(kind, tmp_path, state)
    assert HOME_PREFIX[kind] in calls and RECOVERY[kind] not in calls


@pytest.mark.parametrize("kind", ["gcs", "s3"])
@pytest.mark.parametrize(
    "state", ["failed", None, "complete-but-forged by a user? no"], ids=["failed", "missing", "garbage"]
)
def test_an_uncertain_restore_saves_to_the_recovery_prefix_and_never_the_home(kind, state, tmp_path):
    calls = _save(kind, tmp_path, state)
    assert RECOVERY[kind] in calls and HOME_PREFIX[kind] not in calls


@pytest.mark.parametrize("kind", ["gcs", "s3"])
def test_a_pod_from_before_the_state_volume_saves_to_the_home(kind, tmp_path):
    calls = _save(kind, tmp_path, None, legacy=True)
    assert HOME_PREFIX[kind] in calls and RECOVERY[kind] not in calls


@pytest.mark.asyncio
async def test_stop_reports_where_an_unconfirmed_home_was_saved(mode_adapter_factory):
    """The save succeeded (bytes are durable, the Pod is released); the record names the recovery copy."""
    import time
    from unittest.mock import MagicMock, patch

    from app.adapters.notebooks.kubernetes import EXIT_MARKER, notebook_workload
    from tests.support.notebook_identity import INSTANCE, on_instance, recorded
    from tests.support.notebook_k8s_fakes import FakeCore, notebook_pod, notebook_service
    from tests.test_notebook_terminate_safety import POD, _storage as fake_storage

    adapter = mode_adapter_factory(KubernetesNotebookProvider, mode=ComputeMode.KUBERNETES)
    adapter._api_client = MagicMock()
    adapter._client_created_at = time.monotonic()
    core = FakeCore(pods=[notebook_pod(42, 7)], services=[notebook_service(42)])
    core.delete_is_immediate = True
    adapter._get_k8s_core_client = lambda: core
    on_instance(adapter)

    def stream(fn, **kw):
        command = " ".join(kw.get("command") or [])
        noted = "home restore unconfirmed; saving to the recovery prefix\n" if "home-unverified" in command else ""
        return f"{noted}ok\n{EXIT_MARKER}0\n" if EXIT_MARKER in command else "ok\n"

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=fake_storage()),
        patch("kubernetes.stream.stream", side_effect=stream),
    ):
        result = await adapter.terminate_session(
            "42",
            pod_name=POD,
            namespace="bioaf-notebooks",
            gcs_home_prefix="s3://bioaf-working/notebooks/7/",
            working_bucket="bioaf-working",
            session_type="jupyter",
            user_id=7,
            ran=True,
            workload=recorded(notebook_workload(42, 7, "jupyter")).model_copy(update={"cluster_instance": INSTANCE}),
        )
    assert result.provider_details.get("saved") is True
    assert result.provider_details["home_recovery_prefix"] == "s3://bioaf-working/sessions/42/home-unverified/"


SYNTHETIC_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nsynthetic-test-key\n-----END OPENSSH PRIVATE KEY-----"


@pytest.mark.parametrize("kind", ["gcs", "s3"])
@pytest.mark.parametrize("state", ["complete", "failed"], ids=["normal", "uncertain"])
def test_injected_credentials_are_never_saved(kind, state, tmp_path):
    """Stop, idle stop and manual sync all write through home_save_shell: the CLI is told to skip the
    injected key, known_hosts and SSH config, on the normal and the recovery copy alike."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text(SYNTHETIC_KEY)
    (home / "analysis.R").write_text("x <- 1")
    calls = _save(kind, tmp_path, state)
    for path in (".ssh/id_rsa", ".ssh/known_hosts", ".ssh/config"):
        assert path in calls if kind == "s3" else "id_rsa" in calls
    if kind == "gcs":
        assert "-x ^(\\.ssh/id_rsa|\\.ssh/known_hosts|\\.ssh/config)$" in calls
    else:
        assert calls.count("--exclude") == 3


@pytest.mark.parametrize("kind", ["gcs", "s3"])
def test_injected_credentials_are_never_restored_from_an_older_save(kind, tmp_path):
    shell, _ = _restore_shell(kind)
    calls, _, _ = _run(shell, tmp_path, {"gsutil": "exit 0", "aws": "exit 0", "chown": "exit 0"})
    if kind == "gcs":
        assert "-x ^(\\.ssh/id_rsa|\\.ssh/known_hosts|\\.ssh/config)$" in calls
    else:
        assert calls.count("--exclude") == 3


def test_the_gcs_exclusion_matches_exactly_the_injected_paths():
    import re

    from app.adapters.notebooks.kubernetes import INJECTED_HOME_CREDENTIALS
    from app.adapters.storage.gcs import _rsync_exclusion

    pattern = re.compile(_rsync_exclusion(INJECTED_HOME_CREDENTIALS)[1])
    assert all(pattern.match(p) for p in INJECTED_HOME_CREDENTIALS)
    assert not any(pattern.match(p) for p in (".ssh/id_ed25519_mine", "notes/.ssh/config", ".ssh/id_rsa.pub"))


@pytest.mark.parametrize("kind", ["gcs", "s3"])
@pytest.mark.parametrize("prefix_dir", ["/home/jovyan", "/outputs"])
def test_saves_never_follow_a_symlink_out_of_the_saved_directory(kind, prefix_dir):
    """Second review: a link in the home or /outputs (to a credential, or anywhere outside) is not copied."""
    storage = _storage(kind)
    remote = HOME_PREFIX[kind]
    [_, _, command] = storage.sync_out_command(prefix_dir, remote)
    flag = "-e" if kind == "gcs" else "--no-follow-symlinks"
    assert f" {flag} " in f" {command} "
