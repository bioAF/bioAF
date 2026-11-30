"""Raw Terraform state protection before a Terraform binary first uses a module's remote state.

Before ``terraform init`` against existing remote state, the executor copies the original cloud
object byte for byte (never ``terraform state pull``, which converts the state to the running
version), verifies the copy, and commits a durable manifest naming that backup. A retry reuses a
verified receipt for the same source state and binary; anything it cannot verify blocks the run.
Exercised on Cloud Storage and S3 (versioned and unversioned) semantics with conditional fakes.
"""

from __future__ import annotations

import hashlib
import json
import logging

import pytest

from app.adapters.storage.gcs import GcsStorageProvider
from app.exceptions import StateError
from app.models.component import TerraformRun
from app.services import terraform_state_guard as guard
from app.services.terraform_cloud import AwsTerraformCloud, GcpTerraformCloud
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs

OLD = guard.TerraformBinary(version="1.10.5", sha256="a" * 64, path="/usr/local/bin/terraform")
NEW = guard.TerraformBinary(version="1.17.2", sha256="b" * 64, path="/usr/local/bin/terraform")
SECRET = "do-not-copy-this-secret-value"
# The real reader: the suite-wide terraform_state fixture replaces the module attribute with a fixed binary.
REAL_TERRAFORM_BINARY = guard.terraform_binary


def _state(terraform_version="1.10.5", serial=7, lineage="3c8f2a9e-1111-4222-8333-944455556666", resources=2):
    return json.dumps(
        {
            "version": 4,
            "terraform_version": terraform_version,
            "serial": serial,
            "lineage": lineage,
            "outputs": {"db_password": {"value": SECRET, "sensitive": True}},
            "resources": [
                {"mode": "managed", "type": "google_storage_bucket", "name": f"b{i}", "instances": [{}]}
                for i in range(resources)
            ],
        }
    ).encode()


class Cloud:
    """One cloud's seam, a conditional fake of its object store, and the adapter over it."""

    def __init__(self, name, seam, config, store, put, read, keys):
        self.name, self.seam, self.config, self.store = name, seam, config, store
        self._put, self._read, self._keys = put, read, keys
        self.bucket = seam.state_bucket(config)

    def put_state(self, module, data):
        self._put(self.bucket, self.seam.state_object_key(module), data)

    def put(self, key, data):
        self._put(self.bucket, key, data)

    def read(self, key):
        return self._read(self.bucket, key)

    def keys(self):
        return sorted(self._keys(self.bucket))


@pytest.fixture(params=["gcp", "aws-versioned", "aws-unversioned"])
def cloud(request, mode_adapter_factory, monkeypatch):
    async def creds():
        return None

    if request.param == "gcp":
        fake = FakeGcs()
        adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
        monkeypatch.setattr(adapter, "_get_credentials", creds)
        monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
        fake.rewrite_steps = 1
        return Cloud(
            "gcp",
            GcpTerraformCloud(),
            {"terraform_state_bucket": "bioaf-tfstate-test"},
            adapter,
            lambda b, k, d: fake.put(b, k, d),
            lambda b, k: fake.get(b, k).data if fake.get(b, k) else None,
            lambda b: [k for (bb, k) in fake.objects if bb == b],
        )
    from app.adapters.storage.s3 import S3StorageProvider
    from tests.support.fake_s3 import FakeS3

    fake = FakeS3(versioning=request.param == "aws-versioned")
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-west-1"
    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None: fake)
    return Cloud(
        request.param,
        AwsTerraformCloud(),
        {"aws_account_id": "043671579834", "aws_region": "us-west-1"},
        adapter,
        lambda b, k, d: fake.put(b, k, d),
        lambda b, k: fake.objects[(b, k)].data if (b, k) in fake.objects else None,
        lambda b: [k for (bb, k) in fake.objects if bb == b],
    )


async def _protect(session, cloud, module="storage", binary=NEW):
    return await guard.protect_state(session, cloud.seam, cloud.config, module, binary=binary, store=cloud.store)


def _manifests(cloud):
    return [k for k in cloud.keys() if k.endswith("/manifest.json")]


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_existing_state_is_copied_raw_and_receipted(session, cloud):
    original = _state()
    cloud.put_state("storage", original)

    receipt = await _protect(session, cloud)

    assert receipt.kind == "captured"
    [manifest_key] = _manifests(cloud)
    manifest = json.loads(cloud.read(manifest_key))
    backup_key = manifest["backup"]["key"]
    assert cloud.read(backup_key) == original  # byte for byte, never converted
    assert cloud.read(cloud.seam.state_object_key("storage")) == original  # the source is untouched
    assert manifest_key.startswith(f"terraform-upgrades/1.17.2-{'b' * 16}/storage/")
    assert manifest["module"] == "storage"
    assert manifest["source"]["key"] == cloud.seam.state_object_key("storage")
    assert manifest["source"]["version"] == receipt.source_version
    assert manifest["source"]["md5"] == hashlib.md5(original).hexdigest()
    assert manifest["source"]["size_bytes"] == len(original)
    assert manifest["state"] == {
        "lineage": "3c8f2a9e-1111-4222-8333-944455556666",
        "serial": 7,
        "terraform_version": "1.10.5",
        "resource_count": 2,
    }
    assert manifest["target_binary"] == {"version": "1.17.2", "sha256": "b" * 64}
    assert manifest["application_release"]
    assert manifest["captured_at"]
    assert receipt.manifest_uri.endswith(manifest_key)


@pytest.mark.asyncio
async def test_the_manifest_carries_no_state_contents(session, cloud):
    cloud.put_state("storage", _state())
    await _protect(session, cloud)
    [manifest_key] = _manifests(cloud)
    assert SECRET not in cloud.read(manifest_key).decode()


@pytest.mark.asyncio
async def test_a_retry_reuses_the_verified_receipt_and_writes_nothing(session, cloud):
    cloud.put_state("storage", _state())
    first = await _protect(session, cloud)
    before = cloud.keys()

    again = await _protect(session, cloud)

    assert again.kind == "reused"
    assert again.manifest_uri == first.manifest_uri
    assert cloud.keys() == before


@pytest.mark.asyncio
async def test_an_incomplete_capture_is_finished_only_after_its_backup_verifies(session, cloud):
    cloud.put_state("storage", _state())
    first = await _protect(session, cloud)
    [manifest_key] = _manifests(cloud)
    backup_key = json.loads(cloud.read(manifest_key))["backup"]["key"]
    # A restart between the backup copy and the manifest commit: the backup exists, no receipt.
    await cloud.store.delete(cloud.store.build_uri(cloud.bucket, manifest_key))

    receipt = await _protect(session, cloud)

    assert receipt.kind == "captured" and receipt.manifest_uri == first.manifest_uri
    assert json.loads(cloud.read(manifest_key))["backup"]["key"] == backup_key


@pytest.mark.asyncio
async def test_a_backup_that_does_not_match_its_source_blocks_and_is_never_receipted(session, cloud):
    cloud.put_state("storage", _state())
    await _protect(session, cloud)
    [manifest_key] = _manifests(cloud)
    backup_key = json.loads(cloud.read(manifest_key))["backup"]["key"]
    await cloud.store.delete(cloud.store.build_uri(cloud.bucket, manifest_key))
    cloud.put(backup_key, b"tampered or partial")

    with pytest.raises(StateError, match="backup"):
        await _protect(session, cloud)
    assert _manifests(cloud) == []


@pytest.mark.asyncio
async def test_a_receipt_whose_backup_changed_is_not_reused(session, cloud):
    cloud.put_state("storage", _state())
    await _protect(session, cloud)
    [manifest_key] = _manifests(cloud)
    cloud.put(json.loads(cloud.read(manifest_key))["backup"]["key"], b"replaced later")

    with pytest.raises(StateError, match="backup"):
        await _protect(session, cloud)


# ---------------------------------------------------------------------------
# concurrent and external writers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_state_changed_by_another_writer_before_first_use_gets_a_fresh_capture(session, cloud):
    cloud.put_state("storage", _state(serial=7))
    first = await _protect(session, cloud)
    # External Terraform (still the old version) writes state before the new binary ever applied.
    cloud.put_state("storage", _state(serial=8))

    second = await _protect(session, cloud)

    assert second.kind == "captured"
    assert second.source_version != first.source_version
    assert len(_manifests(cloud)) == 2
    serials = sorted(json.loads(cloud.read(k))["state"]["serial"] for k in _manifests(cloud))
    assert serials == [7, 8]


@pytest.mark.asyncio
async def test_state_written_by_the_protected_binary_needs_no_new_capture(session, cloud):
    cloud.put_state("storage", _state(terraform_version="1.10.5", serial=7))
    first = await _protect(session, cloud)
    # The new binary's first apply wrote the state; the pre-upgrade snapshot is already kept.
    cloud.put_state("storage", _state(terraform_version="1.17.2", serial=8))

    later = await _protect(session, cloud)

    assert later.kind == "written_by_target"
    assert later.manifest_uri == first.manifest_uri
    assert len(_manifests(cloud)) == 1


@pytest.mark.asyncio
async def test_state_written_by_the_protected_binary_still_needs_an_intact_backup(session, cloud):
    cloud.put_state("storage", _state(terraform_version="1.10.5", serial=7))
    await _protect(session, cloud)
    [manifest_key] = _manifests(cloud)
    cloud.put(json.loads(cloud.read(manifest_key))["backup"]["key"], b"corrupted backup")
    cloud.put_state("storage", _state(terraform_version="1.17.2", serial=8))

    with pytest.raises(StateError, match="backup"):
        await _protect(session, cloud)


@pytest.mark.asyncio
async def test_state_of_another_lineage_never_reuses_an_old_lineages_backup(session, cloud):
    cloud.put_state("storage", _state(terraform_version="1.10.5", serial=7))
    first = await _protect(session, cloud)
    # The state was replaced by an unrelated one that the protected binary happened to write.
    cloud.put_state("storage", _state(terraform_version="1.17.2", serial=1, lineage="different-lineage"))

    later = await _protect(session, cloud)

    assert later.kind == "captured" and later.manifest_uri != first.manifest_uri
    lineages = sorted(json.loads(cloud.read(k))["state"]["lineage"] for k in _manifests(cloud))
    assert lineages == sorted(["3c8f2a9e-1111-4222-8333-944455556666", "different-lineage"])


@pytest.mark.asyncio
async def test_the_current_state_version_is_read_without_a_capture(session, cloud):
    assert await guard.state_version(cloud.seam, cloud.config, "storage", store=cloud.store) is None
    cloud.put_state("storage", _state())
    receipt = await _protect(session, cloud)
    assert await guard.state_version(cloud.seam, cloud.config, "storage", store=cloud.store) == receipt.state_version
    cloud.put_state("storage", _state(serial=8))
    assert await guard.state_version(cloud.seam, cloud.config, "storage", store=cloud.store) != receipt.state_version


@pytest.mark.asyncio
async def test_a_different_binary_gets_its_own_capture(session, cloud):
    cloud.put_state("storage", _state())
    old = await _protect(session, cloud, binary=OLD)
    new = await _protect(session, cloud, binary=NEW)
    assert old.kind == new.kind == "captured"
    assert old.manifest_uri != new.manifest_uri


@pytest.mark.asyncio
async def test_concurrent_captures_commit_one_receipt(session, cloud):
    import asyncio

    cloud.put_state("storage", _state())
    results = await asyncio.gather(*(_protect(session, cloud) for _ in range(3)))
    assert {r.manifest_uri for r in results} == {results[0].manifest_uri}
    assert len(_manifests(cloud)) == 1


@pytest.mark.asyncio
async def test_a_source_that_keeps_changing_during_capture_blocks(session, cloud, monkeypatch):
    cloud.put_state("storage", _state(serial=1))
    serial = {"n": 1}
    real_copy = cloud.store.copy_create_only

    async def racing_copy(*args, **kwargs):
        serial["n"] += 1
        cloud.put_state("storage", _state(serial=serial["n"]))  # another writer wins every time
        return await real_copy(*args, **kwargs)

    monkeypatch.setattr(cloud.store, "copy_create_only", racing_copy)

    with pytest.raises(StateError, match="changing"):
        await _protect(session, cloud)
    assert _manifests(cloud) == []


# ---------------------------------------------------------------------------
# blocking failures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unreadable_state_blocks_and_is_never_treated_as_absent(session, cloud, monkeypatch):
    async def forbidden(uri):
        raise PermissionError("403 Forbidden: storage.objects.get denied")

    monkeypatch.setattr(cloud.store, "inspect_object", forbidden)

    with pytest.raises(StateError, match="could not be read") as exc:
        await _protect(session, cloud)
    assert "storage" in str(exc.value)
    assert _manifests(cloud) == []


@pytest.mark.asyncio
async def test_a_failed_copy_blocks(session, cloud, monkeypatch):
    cloud.put_state("storage", _state())

    async def denied(*args, **kwargs):
        raise PermissionError("403 Forbidden")

    monkeypatch.setattr(cloud.store, "copy_create_only", denied)
    with pytest.raises(StateError, match="backup"):
        await _protect(session, cloud)
    assert _manifests(cloud) == []


@pytest.mark.asyncio
async def test_a_failed_manifest_commit_blocks_and_a_later_retry_completes(session, cloud, monkeypatch):
    cloud.put_state("storage", _state())
    real_write = cloud.store.write_bytes_create_only

    async def denied(*args, **kwargs):
        raise PermissionError("403 Forbidden")

    monkeypatch.setattr(cloud.store, "write_bytes_create_only", denied)
    with pytest.raises(StateError, match="manifest"):
        await _protect(session, cloud)
    assert _manifests(cloud) == []

    monkeypatch.setattr(cloud.store, "write_bytes_create_only", real_write)
    receipt = await _protect(session, cloud)
    assert receipt.kind == "captured" and len(_manifests(cloud)) == 1


@pytest.mark.asyncio
async def test_state_that_is_not_terraform_state_blocks(session, cloud):
    cloud.put_state("storage", b"not json at all")
    with pytest.raises(StateError, match="not a Terraform state"):
        await _protect(session, cloud)
    assert _manifests(cloud) == []


@pytest.mark.asyncio
async def test_no_recorded_state_bucket_blocks(session, cloud):
    if cloud.name != "gcp":
        pytest.skip("the AWS bucket name is derived from the account; covered by the GCP case")
    with pytest.raises(StateError, match="state bucket"):
        await guard.protect_state(
            session, cloud.seam, {"terraform_initialized": "true"}, "storage", binary=NEW, store=cloud.store
        )


@pytest.mark.asyncio
async def test_before_bootstrap_there_is_no_remote_state_to_protect(session, cloud):
    if cloud.name != "gcp":
        pytest.skip("the AWS bucket name is derived from the account; covered by the GCP case")
    receipt = await guard.protect_state(session, cloud.seam, {}, "foundation", binary=NEW, store=cloud.store)
    assert receipt.kind == "no_prior_state" and receipt.state_version is None
    assert cloud.keys() == []


@pytest.mark.asyncio
async def test_errors_and_logs_never_carry_state_contents(session, cloud, monkeypatch, caplog):
    cloud.put_state("storage", _state())
    await _protect(session, cloud)
    [manifest_key] = _manifests(cloud)
    await cloud.store.delete(cloud.store.build_uri(cloud.bucket, manifest_key))
    backup_key = [k for k in cloud.keys() if k.startswith("terraform-upgrades/")][0]
    cloud.put(backup_key, _state(serial=99))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(StateError) as exc:
        await _protect(session, cloud)
    assert SECRET not in str(exc.value)
    assert SECRET not in caplog.text


# ---------------------------------------------------------------------------
# absent state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_never_deployed_module_records_no_prior_state(session, cloud):
    receipt = await _protect(session, cloud, module="compute")

    assert receipt.kind == "no_prior_state"
    [manifest_key] = _manifests(cloud)
    manifest = json.loads(cloud.read(manifest_key))
    assert manifest["module"] == "compute" and manifest["source"] is None and manifest["backup"] is None
    again = await _protect(session, cloud, module="compute")
    assert again.kind == "no_prior_state" and len(_manifests(cloud)) == 1


@pytest.mark.asyncio
async def test_missing_state_for_a_module_that_was_applied_blocks(session, cloud):
    from tests.test_terraform_executor import _seed_user

    user_id = await _seed_user(session)
    session.add(TerraformRun(triggered_by_user_id=user_id, action="apply", module_name="compute", status="completed"))
    await session.flush()

    with pytest.raises(StateError, match="no longer"):
        await _protect(session, cloud, module="compute")
    assert _manifests(cloud) == []


@pytest.mark.asyncio
async def test_missing_state_after_a_receipted_capture_blocks(session, cloud):
    cloud.put_state("storage", _state())
    await _protect(session, cloud, binary=OLD)
    await cloud.store.delete(cloud.store.build_uri(cloud.bucket, cloud.seam.state_object_key("storage")))

    with pytest.raises(StateError, match="no longer"):
        await _protect(session, cloud, binary=NEW)


# ---------------------------------------------------------------------------
# the running executable
# ---------------------------------------------------------------------------


def _fake_terraform(directory, body):
    path = directory / "terraform"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


@pytest.mark.asyncio
async def test_the_binary_is_identified_by_its_own_report_and_file_hash(tmp_path, monkeypatch):
    path = _fake_terraform(tmp_path, """echo '{"terraform_version":"1.17.2","platform":"linux_amd64"}'""")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(guard, "_binaries", {})

    binary = await REAL_TERRAFORM_BINARY()

    assert binary.version == "1.17.2"
    assert binary.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert binary.token == f"1.17.2-{binary.sha256[:16]}"


@pytest.mark.asyncio
async def test_a_replaced_binary_is_measured_again(tmp_path, monkeypatch):
    path = _fake_terraform(tmp_path, """echo '{"terraform_version":"1.10.5"}'""")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(guard, "_binaries", {})
    first = await REAL_TERRAFORM_BINARY()
    path.unlink()
    _fake_terraform(tmp_path, """echo '{"terraform_version":"1.17.2"}' # replaced""")

    second = await REAL_TERRAFORM_BINARY()

    assert (first.version, second.version) == ("1.10.5", "1.17.2")
    assert first.sha256 != second.sha256


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["exit 1", "echo not-json", """echo '{"platform":"x"}'"""])
async def test_a_binary_that_cannot_report_its_version_blocks(tmp_path, monkeypatch, body):
    _fake_terraform(tmp_path, body)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr(guard, "_binaries", {})
    with pytest.raises(StateError, match="version"):
        await REAL_TERRAFORM_BINARY()


@pytest.mark.asyncio
async def test_a_missing_binary_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(StateError, match="not found"):
        await REAL_TERRAFORM_BINARY()


@pytest.mark.asyncio
async def test_the_resource_count_is_managed_instances_not_state_entries(session, cloud):
    # Terraform 1.17.2 keeps count = 0 resources as empty entries after an errored apply (live, 2026-11-29),
    # and data sources are not infrastructure: neither is counted.
    state = json.loads(_state(resources=2))
    state["resources"] += [
        {"mode": "managed", "type": "google_pubsub_subscription_iam_member", "name": "unused", "instances": []},
        {"mode": "data", "type": "google_project", "name": "current", "instances": [{}]},
        {"mode": "managed", "type": "google_storage_bucket_iam_member", "name": "each", "instances": [{}, {}, {}, {}]},
    ]
    cloud.put_state("storage", json.dumps(state).encode())

    await _protect(session, cloud)

    [manifest_key] = _manifests(cloud)
    assert json.loads(cloud.read(manifest_key))["state"]["resource_count"] == 6  # 5 state entries
