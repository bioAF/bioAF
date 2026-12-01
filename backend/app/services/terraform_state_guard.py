"""Raw remote-state protection before a Terraform binary first uses a module's state.

A newer Terraform rewrites a module's remote state in its own format on the first state-writing
operation, and an older Terraform may then refuse it. Before any ``terraform init`` against remote
state, the executor calls ``protect_state``. It makes sure a durable, verified receipt exists for this
module and this exact Terraform executable:

- The original cloud object is copied byte for byte through the storage adapter, pinned to the
  observed generation or version and never overwriting an existing object. ``terraform state pull``
  is not used: it converts the state to the running version.
- The copy is verified against the source digest, then a manifest naming the exact backup is
  committed create-only. The manifest is the completion receipt, not a log line or a flag.
- A retry or restart reuses a verified receipt for the same source state and binary. A changed
  state that the protected binary has not written yet gets a fresh capture.
- Unreadable state, a failed or unverifiable copy, a failed manifest commit, state that is not
  Terraform state, and missing state for a module that had state all block the operation.
  Inaccessible state is never treated as absent.
- Only a module that never had state records a no-prior-state receipt.

Receipts live in the installation's own state bucket under ``terraform-upgrades/``, so they inherit
its private access and encryption. No state body, output value or credential is logged, stored in a
manifest, or written to a local file. Nothing here deletes or restores state: recovery is the
operator procedure in docs/operations/terraform-version-upgrades.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import DestinationExists, ObjectChanged, StorageObjectNotFound
from app.exceptions import StateError

if TYPE_CHECKING:
    from app.adapters.base import StorageProvider
    from app.services.terraform_cloud import TerraformCloud

logger = logging.getLogger("bioaf.terraform_state_guard")

PREFIX = "terraform-upgrades"
MANIFEST = "manifest.json"
BACKUP = "pre-upgrade.tfstate"
NO_PRIOR_STATE = "no-prior-state"
MANIFEST_FORMAT = 1
# Attempts at a coherent capture while another writer keeps changing the state.
CAPTURE_ATTEMPTS = 3
_RECOVERY_DOC = "docs/operations/terraform-version-upgrades.md"


class StateProtectionError(StateError):
    """The module's remote state could not be protected, so no Terraform process was started."""


@dataclass(frozen=True)
class TerraformBinary:
    """The exact Terraform executable that will run: its reported version and file hash."""

    version: str
    sha256: str
    path: str

    @property
    def token(self) -> str:
        return f"{self.version}-{self.sha256[:16]}"


@dataclass(frozen=True)
class StateReceipt:
    """The receipt that cleared a module's remote state for this binary.

    ``kind`` is ``captured`` (backup made now), ``reused`` (a verified receipt for this exact source
    state), ``written_by_target`` (the protected binary already wrote the current state) or
    ``no_prior_state``. ``state_version`` is the remote object's identity at the check, or None when
    there is no remote state; a plan records it and the apply revalidates it. ``resource_count`` is the
    number of managed resource instances in that state (None when there is none).
    """

    module: str
    kind: str
    manifest_uri: str
    source_version: str | None
    state_version: str | None
    binary_token: str
    resource_count: int | None = None


def state_store() -> StorageProvider:
    """The object store holding the installation's state bucket (the active storage adapter)."""
    from app.adapters.registry import get_storage_adapter

    return get_storage_adapter()


# ---------------------------------------------------------------------------
# The running Terraform executable
# ---------------------------------------------------------------------------

_binaries: dict[tuple, TerraformBinary] = {}


async def terraform_binary() -> TerraformBinary:
    """Identify the ``terraform`` on PATH by its own version report and its file hash.

    Cached per file (path, inode, size, mtime), so a replaced executable is measured again.
    """
    found = shutil.which("terraform")
    if not found:
        raise StateProtectionError("The Terraform executable was not found, so no infrastructure operation can run.")
    path = os.path.realpath(found)
    st = os.stat(path)
    key = (path, st.st_ino, st.st_size, st.st_mtime_ns)
    cached = _binaries.get(key)
    if cached is not None:
        return cached
    sha256 = await asyncio.to_thread(_sha256_file, path)
    process = await asyncio.create_subprocess_exec(
        path,
        "version",
        "-json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp"), "CHECKPOINT_DISABLE": "1"},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=60)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise StateProtectionError("The Terraform executable did not report its version.") from None
    try:
        version = json.loads(stdout)["terraform_version"]
    except (ValueError, KeyError, TypeError):
        version = None
    if process.returncode != 0 or not isinstance(version, str) or not version:
        raise StateProtectionError("The Terraform executable did not report its version.")
    binary = TerraformBinary(version=version, sha256=sha256, path=path)
    _binaries[key] = binary
    return binary


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Protection
# ---------------------------------------------------------------------------


async def protect_state(
    session: AsyncSession,
    cloud: TerraformCloud,
    config: dict,
    module_name: str,
    *,
    binary: TerraformBinary | None = None,
    store: StorageProvider | None = None,
) -> StateReceipt:
    """Return the receipt clearing ``module_name``'s remote state for ``binary``, or raise.

    Raises StateProtectionError (a StateError) with an operator-actionable message; the caller must
    not start Terraform when it does.
    """
    bucket = cloud.state_bucket(config)
    if not bucket and config.get("terraform_initialized") != "true":
        # Before bootstrap there is no state bucket, so there is no remote state anywhere to protect and
        # nowhere to keep a receipt (foundation bootstrap runs on temporary local state).
        binary = binary or await terraform_binary()
        return StateReceipt(module_name, "no_prior_state", "", None, None, binary.token)
    if not bucket:
        raise StateProtectionError(
            f"The Terraform state bucket is not recorded for this installation, so the {module_name} state "
            "cannot be backed up before Terraform runs. Nothing was run."
        )
    binary = binary or await terraform_binary()
    store = store or state_store()
    guard = _Guard(session, store, bucket, cloud.state_object_key(module_name), module_name, binary)
    return await guard.protect()


async def state_version(
    cloud: TerraformCloud, config: dict, module_name: str, *, store: StorageProvider | None = None
) -> str | None:
    """The module's remote state object identity now, or None when there is no state object.

    The executor compares it with a receipt's ``state_version`` after Terraform has read the state, to
    prove the state Terraform used is the state that was checked. Unreadable state raises.
    """
    bucket = cloud.state_bucket(config)
    if not bucket:
        return None
    store = store or state_store()
    uri = store.build_uri(bucket, cloud.state_object_key(module_name))
    try:
        return (await store.inspect_object(uri)).identity.version
    except StorageObjectNotFound:
        return None
    except Exception as exc:
        raise StateProtectionError(
            f"The {module_name} Terraform state at {uri} could not be read ({_describe(exc)}), so bioAF could not "
            "confirm it is the state that was checked. Nothing was applied; retry."
        ) from None


@dataclass
class _Observed:
    version: str
    size_bytes: int
    md5: str
    data: bytes


class _Guard:
    def __init__(self, session, store, bucket: str, state_key: str, module: str, binary: TerraformBinary):
        self.session, self.store, self.bucket, self.module, self.binary = session, store, bucket, module, binary
        self.state_key = state_key
        self.state_uri = store.build_uri(bucket, state_key)
        self.base = f"{PREFIX}/{binary.token}/{module}"

    def uri(self, key: str) -> str:
        return self.store.build_uri(self.bucket, key)

    # -- entry ------------------------------------------------------------------------------

    async def protect(self) -> StateReceipt:
        for _attempt in range(CAPTURE_ATTEMPTS):
            observed = await self._observe()
            if observed is None:
                return await self._absent()
            receipt = await self._for_observed(observed)
            if receipt is not None:
                return receipt
        raise StateProtectionError(
            f"The {self.module} Terraform state kept changing while bioAF backed it up, so another writer may be "
            "using it. Nothing was run; make sure no other Terraform run is using this installation's state, "
            "then retry."
        )

    async def _for_observed(self, observed: _Observed) -> StateReceipt | None:
        """The receipt for this exact state, or None when the state changed and must be observed again."""
        state = self._summary(observed.data)
        directory = f"{self.base}/{_slug(observed.version)}"
        manifest = await self._read_manifest(f"{directory}/{MANIFEST}")
        if manifest is not None:
            await self._verify_receipt(manifest, observed)
            return self._receipt(
                "reused", f"{directory}/{MANIFEST}", observed.version, observed.version, state["resource_count"]
            )
        if state["terraform_version"] == self.binary.version:
            earlier = await self._earliest_receipt(state["lineage"])
            if earlier is not None:
                # The protected binary wrote this state, from the snapshot this receipt kept. The receipt is
                # accepted only through the same verification as any other: its backup must still be intact.
                key, manifest = earlier
                await self._check_receipt(manifest)
                return self._receipt(
                    "written_by_target", key, manifest["source"]["version"], observed.version, state["resource_count"]
                )
        return await self._capture(observed, state, directory)

    # -- observation ------------------------------------------------------------------------

    async def _observe(self) -> _Observed | None:
        """A coherent read of the current state object: its identity and exactly that version's bytes."""
        try:
            seen = await self.store.inspect_object(self.state_uri)
        except StorageObjectNotFound:
            return None
        except Exception as exc:
            raise self._unreadable(exc) from None
        try:
            data = await self.store.read_bytes(self.state_uri)
            after = await self.store.inspect_object(self.state_uri)
        except StorageObjectNotFound:
            return await self._observe_again()
        except Exception as exc:
            raise self._unreadable(exc) from None
        md5 = hashlib.md5(data).hexdigest()
        identity = seen.identity
        coherent = after.identity.version == identity.version and len(data) == identity.size_bytes
        if identity.native_md5 is not None:
            coherent = coherent and identity.native_md5 == md5
        if not coherent:
            return await self._observe_again()
        return _Observed(version=identity.version, size_bytes=identity.size_bytes, md5=md5, data=data)

    async def _observe_again(self) -> _Observed | None:
        # The object changed between reads; one more coherent read, else the caller's loop retries.
        try:
            seen = await self.store.inspect_object(self.state_uri)
            data = await self.store.read_bytes(self.state_uri)
            after = await self.store.inspect_object(self.state_uri)
        except StorageObjectNotFound:
            return None
        except Exception as exc:
            raise self._unreadable(exc) from None
        if after.identity.version != seen.identity.version or len(data) != seen.identity.size_bytes:
            raise self._changing()
        return _Observed(seen.identity.version, seen.identity.size_bytes, hashlib.md5(data).hexdigest(), data)

    def _summary(self, data: bytes) -> dict:
        """The non-sensitive identity of a state file. Never logs or returns any of its contents."""
        try:
            state = json.loads(data)
            summary = {
                "lineage": state["lineage"],
                "serial": state["serial"],
                "terraform_version": state["terraform_version"],
                # Managed resource instances: data sources are reads, and Terraform can keep empty entries
                # for count = 0 resources.
                "resource_count": sum(
                    len(r.get("instances") or []) for r in state.get("resources") or [] if r.get("mode") == "managed"
                ),
            }
        except (ValueError, KeyError, TypeError, AttributeError):
            summary = None
        if (
            summary is None
            or not isinstance(summary["lineage"], str)
            or not isinstance(summary["serial"], int)
            or not isinstance(summary["terraform_version"], str)
        ):
            raise StateProtectionError(
                f"The remote object {self.state_uri} is not a Terraform state file, so the {self.module} state "
                f"cannot be backed up. Nothing was run; see {_RECOVERY_DOC}."
            )
        return summary

    # -- capture ----------------------------------------------------------------------------

    async def _capture(self, observed: _Observed, state: dict, directory: str) -> StateReceipt | None:
        from app.adapters.models import ObjectIdentity

        backup_key = f"{directory}/{BACKUP}"
        source = ObjectIdentity(uri=self.state_uri, size_bytes=observed.size_bytes, version=observed.version)
        try:
            await self.store.copy_create_only(self.state_uri, self.uri(backup_key), source_identity=source)
        except ObjectChanged:
            return None
        except DestinationExists:
            pass  # an earlier, unreceipted capture of this exact source: verified below before any receipt
        except Exception as exc:
            raise self._backup_failed(exc) from None
        backup = await self._verified_backup(backup_key, observed.md5, observed.size_bytes)

        # Commit only while the source is still the state just copied, so the receipt never names a
        # snapshot older than the state Terraform is about to use.
        current = await self._current_version()
        if current != observed.version:
            return None

        manifest_key = f"{directory}/{MANIFEST}"
        manifest = {
            "format": MANIFEST_FORMAT,
            "module": self.module,
            "source": {
                "bucket": self.bucket,
                "key": self.state_key,
                "version": observed.version,
                "md5": observed.md5,
                "size_bytes": observed.size_bytes,
            },
            "backup": {"bucket": self.bucket, "key": backup_key, "version": backup, "md5": observed.md5},
            "state": state,
            "target_binary": {"version": self.binary.version, "sha256": self.binary.sha256},
            "application_release": _release(),
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }
        await self._commit(manifest_key, manifest, observed)
        logger.info(
            "Backed up the %s Terraform state (%s, serial %s, Terraform %s) before Terraform %s: %s",
            self.module,
            observed.version,
            state["serial"],
            state["terraform_version"],
            self.binary.version,
            self.uri(backup_key),
        )
        return self._receipt("captured", manifest_key, observed.version, observed.version, state["resource_count"])

    async def _verified_backup(self, backup_key: str, md5: str, size_bytes: int) -> str:
        """The backup's version, once its bytes are proven identical to the source it copied."""
        uri = self.uri(backup_key)
        try:
            data = await self.store.read_bytes(uri)
            seen = await self.store.inspect_object(uri)
        except Exception as exc:
            raise self._backup_failed(exc) from None
        if hashlib.md5(data).hexdigest() != md5 or len(data) != size_bytes:
            raise StateProtectionError(
                f"The backup {uri} does not match the {self.module} state it should copy, so it was not accepted "
                f"as a pre-upgrade backup. Nothing was run; review the object, then follow {_RECOVERY_DOC}."
            )
        return seen.identity.version

    async def _commit(self, key: str, manifest: dict, observed: _Observed) -> None:
        body = json.dumps(manifest, indent=1, sort_keys=True).encode()
        try:
            await self.store.write_bytes_create_only(self.uri(key), body, content_type="application/json")
        except DestinationExists:
            pass  # a concurrent capture committed it first: verified below like any receipt
        except Exception as exc:
            raise StateProtectionError(
                f"The {self.module} state was backed up, but its manifest could not be written to {self.uri(key)} "
                f"({_describe(exc)}). Without that receipt Terraform does not run; check the installation's write "
                "access to the state bucket, then retry."
            ) from None
        committed = await self._read_manifest(key)
        if committed is None:
            raise StateProtectionError(
                f"The manifest {self.uri(key)} could not be read back after it was written, so the {self.module} "
                "backup is not receipted. Nothing was run; retry."
            )
        await self._verify_receipt(committed, observed)

    # -- receipts ---------------------------------------------------------------------------

    async def _read_manifest(self, key: str) -> dict | None:
        try:
            raw = await self.store.read_bytes(self.uri(key))
        except StorageObjectNotFound:
            return None
        except Exception as exc:
            raise StateProtectionError(
                f"The receipt {self.uri(key)} could not be read ({_describe(exc)}). Nothing was run; check the "
                "installation's read access to the state bucket, then retry."
            ) from None
        try:
            manifest = json.loads(raw)
        except ValueError:
            manifest = None
        if not isinstance(manifest, dict) or manifest.get("format") != MANIFEST_FORMAT:
            raise StateProtectionError(
                f"The receipt {self.uri(key)} is not a bioAF state manifest. Nothing was run; see {_RECOVERY_DOC}."
            )
        return manifest

    async def _verify_receipt(self, manifest: dict, observed: _Observed) -> None:
        """A receipt for the exact observed state: its source must be that state, and the receipt must check out."""
        source = manifest.get("source") or {}
        if source.get("version") != observed.version or source.get("md5") != observed.md5:
            raise self._foreign_receipt()
        await self._check_receipt(manifest)

    async def _check_receipt(self, manifest: dict) -> None:
        """Every accepted receipt names this module's state object and this binary, and its backup is intact.

        The backup is compared with the source digest and size the receipt recorded when it was captured.
        """
        source = manifest.get("source") or {}
        backup = manifest.get("backup") or {}
        target = manifest.get("target_binary") or {}
        if (
            manifest.get("module") != self.module
            or source.get("bucket") != self.bucket
            or source.get("key") != self.state_key
            or not isinstance(source.get("md5"), str)
            or not isinstance(source.get("size_bytes"), int)
            or target.get("sha256") != self.binary.sha256
            or not backup.get("key")
        ):
            raise self._foreign_receipt()
        await self._verified_backup(backup["key"], source["md5"], source["size_bytes"])

    async def _receipts(self, prefix: str) -> list[tuple[str, dict]]:
        try:
            objects = await self.store.list_objects(self.uri(prefix))
        except Exception as exc:
            raise StateProtectionError(
                f"bioAF could not list its state receipts under {self.uri(prefix)} ({_describe(exc)}). Nothing was "
                "run; check the installation's access to the state bucket, then retry."
            ) from None
        found = []
        for obj in objects:
            _bucket, key = self.store.parse_uri(obj.storage_uri)
            if key.endswith(f"/{MANIFEST}"):
                manifest = await self._read_manifest(key)
                if manifest is not None and manifest.get("module") == self.module:
                    found.append((key, manifest))
        return found

    async def _earliest_receipt(self, lineage: str) -> tuple[str, dict] | None:
        """This binary's earliest capture of the same state history (lineage), or None.

        A state of another lineage is unrelated to any snapshot kept so far and gets its own capture.
        """
        found = [
            (key, manifest)
            for key, manifest in await self._receipts(f"{self.base}/")
            if manifest.get("source") and (manifest.get("state") or {}).get("lineage") == lineage
        ]
        if not found:
            return None
        return min(found, key=lambda item: item[1].get("captured_at") or "")

    # -- absent state -----------------------------------------------------------------------

    async def _absent(self) -> StateReceipt:
        captured_before = [
            key
            for key, manifest in await self._receipts(f"{PREFIX}/")
            if manifest.get("source") and f"/{self.module}/" in key
        ]
        if captured_before or await self._was_applied():
            raise StateProtectionError(
                f"The {self.module} Terraform state no longer exists at {self.state_uri}, although this module had "
                "state before. bioAF will not plan or apply against missing state, which could recreate existing "
                f"infrastructure. Nothing was run; recover the state first ({_RECOVERY_DOC})."
            )
        key = f"{self.base}/{NO_PRIOR_STATE}/{MANIFEST}"
        manifest = {
            "format": MANIFEST_FORMAT,
            "module": self.module,
            "source": None,
            "backup": None,
            "state": None,
            "target_binary": {"version": self.binary.version, "sha256": self.binary.sha256},
            "application_release": _release(),
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }
        body = json.dumps(manifest, indent=1, sort_keys=True).encode()
        try:
            await self.store.write_bytes_create_only(self.uri(key), body, content_type="application/json")
        except DestinationExists:
            pass
        except Exception as exc:
            raise StateProtectionError(
                f"bioAF could not record that the {self.module} module has no prior state ({_describe(exc)}). "
                "Nothing was run; check the installation's write access to the state bucket, then retry."
            ) from None
        if await self._read_manifest(key) is None:
            raise StateProtectionError(f"The no-prior-state receipt for {self.module} could not be read back; retry.")
        return self._receipt(NO_PRIOR_STATE.replace("-", "_"), key, None, None)

    async def _was_applied(self) -> bool:
        from app.models.component import TerraformRun

        result = await self.session.execute(
            select(TerraformRun.id)
            .where(
                TerraformRun.module_name == self.module,
                TerraformRun.action == "apply",
                TerraformRun.status == "completed",
            )
            .limit(1)
        )
        return result.first() is not None

    # -- helpers ----------------------------------------------------------------------------

    async def _current_version(self) -> str | None:
        try:
            return (await self.store.inspect_object(self.state_uri)).identity.version
        except StorageObjectNotFound:
            return None
        except Exception as exc:
            raise self._unreadable(exc) from None

    def _receipt(self, kind: str, key: str, source_version, state_version, resource_count=None) -> StateReceipt:
        return StateReceipt(
            module=self.module,
            kind=kind,
            manifest_uri=self.uri(key),
            source_version=source_version,
            state_version=state_version,
            binary_token=self.binary.token,
            resource_count=resource_count,
        )

    def _unreadable(self, exc: Exception) -> StateProtectionError:
        return StateProtectionError(
            f"The {self.module} Terraform state at {self.state_uri} could not be read ({_describe(exc)}), so it "
            "could not be backed up before Terraform runs. It is not treated as absent. Nothing was run; check "
            "that the installation's identity can read and copy objects in the state bucket, then retry."
        )

    def _backup_failed(self, exc: Exception) -> StateProtectionError:
        return StateProtectionError(
            f"The {self.module} Terraform state could not be copied to its backup under {self.uri(self.base)} "
            f"({_describe(exc)}). Nothing was run; check the installation's write access to the state bucket, "
            "then retry."
        )

    def _foreign_receipt(self) -> StateProtectionError:
        return StateProtectionError(
            f"The receipt for the {self.module} state does not describe the current state and Terraform binary. "
            f"Nothing was run; see {_RECOVERY_DOC}."
        )

    def _changing(self) -> StateProtectionError:
        return StateProtectionError(
            f"The {self.module} Terraform state changed while bioAF read it. Nothing was run; make sure no other "
            "Terraform run is using this installation's state, then retry."
        )


def _slug(version: str) -> str:
    """A key-safe directory name for an object version (``generation:123`` -> ``generation-123``)."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", version).strip("-") or "unversioned"


def _describe(exc: Exception) -> str:
    """A bounded description of a storage failure. Storage errors carry no state contents."""
    text = str(exc).splitlines()[0] if str(exc) else ""
    return f"{type(exc).__name__}: {text[:200]}" if text else type(exc).__name__


def _release() -> str:
    from app.config import settings

    return settings.app_version
