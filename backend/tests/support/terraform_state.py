"""A private, per-test object store and a fixed Terraform binary for the state protection guard.

Every Terraform operation protects its module's remote state before ``terraform init``. Tests fake the
Terraform CLI, so the guard gets a fixed binary identity and a local-mode object store rooted in the
test's own directory: receipts never leak between tests or workers, and no real bucket is reached.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.local_fs import LocalObjectFilesystem
from app.services import terraform_state_guard
from app.settings_contract import ComputeMode

TEST_BINARY = terraform_state_guard.TerraformBinary(version="1.17.2", sha256="c" * 64, path="/usr/local/bin/terraform")


@dataclass
class StateGuardHarness:
    store: GcsStorageProvider
    binary: terraform_state_guard.TerraformBinary


def install(monkeypatch, root) -> StateGuardHarness:
    store = GcsStorageProvider(mode=ComputeMode.LOCAL)
    fs = LocalObjectFilesystem(str(root), store._parse_uri, store.build_uri)
    monkeypatch.setattr(store, "_local_fs", lambda: fs)
    harness = StateGuardHarness(store=store, binary=TEST_BINARY)

    async def binary():
        return harness.binary

    monkeypatch.setattr(terraform_state_guard, "state_store", lambda: harness.store)
    monkeypatch.setattr(terraform_state_guard, "terraform_binary", binary)
    return harness


def reviewed(plan_json: dict, *, raw_plan: dict | None = None, state_version: str | None = None, binary=None) -> dict:
    """A hand-built approved plan, carrying what ``run_plan`` now records with every plan.

    That is the remote state version and Terraform binary the plan was made against, and a digest of
    each change it showed (from ``raw_plan``, the ``terraform show -json`` output; none by default).
    An apply refuses a plan without them. ``state_version`` None means the module had no state.
    """
    from app.services.terraform_executor import REMOTE_STATE_KEY
    from app.services.terraform_plan_review import REVIEWED_CHANGES_KEY, change_digests

    return {
        **plan_json,
        REMOTE_STATE_KEY: {"version": state_version, "binary": (binary or TEST_BINARY).token},
        REVIEWED_CHANGES_KEY: change_digests(raw_plan or {}),
    }
