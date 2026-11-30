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
