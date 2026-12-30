"""S3 storage adapter (Stage 6a: S3StorageProvider).

The AWS column of the StorageProvider seam. Tier-A storage (pipeline staging) and
Tier-B object store (read/write/upload/download/list/copy/move/metadata/signed
URLs) in one class, for ``s3://`` URIs, mirroring ``GcsStorageProvider``.

Like the GCS adapter it supports a local/mock mode for development (object ops
emulate an object store on the local filesystem, so dev/CI need no real S3) and a
real S3 mode via the boto3 client. Mode is the resolved ``settings.compute_mode``
(``BIOAF_COMPUTE_MODE``), fixed when the adapter is built. boto3 (and any ``s3://`` literal / ``aws`` CLI string) lives
here inside ``adapters/`` by design: the BAL guard forbids them everywhere else.

This module is built in sub-blocks (6a.1 foundation: URI/scheme + CLI staging +
capabilities; 6a.2+ object-store ops, signed URLs, pipeline staging, bucket admin).
Methods not yet implemented inherit the base ``NotImplementedError`` so an
incomplete S3 provider is unreachable on a GCP install (POLICY never resolves
``s3`` there) and cannot regress the live product.
"""

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from collections.abc import Callable
from typing import BinaryIO

from app.config import compute_mode_for
from app.settings_contract import ComputeMode, is_simulated
from app.adapters.base import StorageProvider
from app.adapters.capabilities import ProviderCapabilities
from app.exceptions import ValidationError
from app.adapters.storage import s3_signing
from app.adapters.storage.digest import ForwardStream, forward_source
from app.adapters.storage.digest import is_seekable as _seekable
from app.adapters.storage.digest import ordered_md5, read_exact
from app.adapters.storage.local_fs import LocalObjectFilesystem
from app.adapters.storage.uri import split_storage_uri
from app.platform.run_output_layout import directory_prefix
from app.platform.shell_args import ShellExpr, absolute_path, shell_join, shell_word
from app.adapters.models import (
    DIGEST_CHUNK_BYTES,
    CurrentObject,
    IncompleteObjectRead,
    ObjectTooLarge,
    StorageAccessDenied,
    StorageOutcomeUnknown,
    UploadedPart,
    UploadSessionGrant,
    UploadSessionState,
    UploadSessionStatus,
    DestinationExists,
    ObjectChanged,
    ObjectDigest,
    ObjectIdentity,
    ObjectObservation,
    owner_metadata,
    BucketAdminMetrics,
    BucketMetrics,
    ContainerObservation,
    ContainerPresence,
    ObjectMetadata,
    validate_object_metadata,
    SignedDownload,
    StorageMetrics,
    StorageObjectNotFound,
    StorageStore,
    StoredObject,
    ObjectVersion,
    ObjectVersionKind,
    ObjectVersionPage,
    VersionDeleteOutcome,
    VersionDeleteResult,
)

from app.adapters.storage import workers as storage_workers  # noqa: E402
from app.adapters.storage.versions import (  # noqa: E402
    VERSION_PAGE_SIZE,
    delete_local_versions,
    local_version_page,
)

logger = logging.getLogger("bioaf.adapters.storage.s3")

# Version listing and deletion (storage teardown) budget: each attempt's connect and read time out
# after these many seconds and one call makes at most this many attempts (standard retry mode), so
# one page or batch takes about two minutes at most. Uploads and ordinary reads keep the defaults.
VERSION_CALL_CONNECT_TIMEOUT_SECONDS = 10
VERSION_CALL_READ_TIMEOUT_SECONDS = 30
VERSION_CALL_MAX_ATTEMPTS = 3

_MIB = 1024 * 1024
# One read of a current object's body; the body is read to its end in pieces this size.
_READ_CHUNK_BYTES = 8 * _MIB
_MIN_PART = 8 * _MIB  # S3's floor is 5 MiB; 8 MiB keeps requests few for small files
_DEFAULT_PART = 64 * _MIB  # when the size is not declared
_MAX_PARTS = 10_000
# Largest object one CopyObject request may copy; anything bigger is copied part by part.
_SINGLE_COPY_MAX = 5 * 1024 * _MIB
_COPY_PART = 512 * _MIB


def multipart_part_size(size_bytes: int | None) -> int:
    """Part size for a multipart upload: at most 10,000 parts, whole MiB, at least 8 MiB."""
    if size_bytes is None:
        return _DEFAULT_PART
    needed = -(-size_bytes // _MAX_PARTS)
    return max(_MIN_PART, -(-needed // _MIB) * _MIB)


def _bucket_status(exc) -> str:
    """ "missing", "forbidden" or "other" for a bucket-level ClientError."""
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if code in ("404", "NoSuchBucket", "NotFound") or status == 404:
        return "missing"
    if code in ("403", "AccessDenied", "Forbidden") or status == 403:
        return "forbidden"
    return "other"


def _error_code(exc) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))[:40]


# Local mode emulates the object store on the filesystem, exactly like the GCS
# adapter (``s3://<bucket>/<key>`` maps to LOCAL_DATA_ROOT/_objects/<bucket>/<key>),
# so the same LOCAL_DATA_ROOT layout serves both backends in dev/CI.
LOCAL_DATA_ROOT = os.environ.get("BIOAF_LOCAL_DATA_ROOT", "/tmp/bioaf-data")
_LOCAL_OBJECTS_DIR = "_objects"


# -- Local-mode filesystem helpers (the s3:// emulation; parity with gcs.py) ---


def _is_not_found(error) -> bool:
    """True if a botocore ClientError is an object-absent error.

    Normalizes S3's several not-found shapes: ``NoSuchKey`` (get_object),
    ``404``/``NotFound`` (head_object), so callers map any of them onto
    ``StorageObjectNotFound`` without importing botocore.
    """
    err = getattr(error, "response", {}) or {}
    code = err.get("Error", {}).get("Code", "")
    status = err.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"NoSuchKey", "NotFound", "404"} or status == 404


_HEX_MD5 = re.compile(r"^[0-9a-f]{32}$")


def _trusted_md5(head: dict) -> str | None:
    """The object's MD5 from a HEAD response, only when the ETag provably is one.

    An ETag is the MD5 of the whole object only for a single-part upload stored with SSE-S3
    (``AES256``). A multipart ETag (``<hash>-<parts>``), SSE-KMS/DSSE or SSE-C encryption, or a
    response that does not say how the object is encrypted proves nothing; neither does
    uploader-controlled user metadata. Copies of 8 MiB or more are multipart (the managed-transfer
    default), so large copied objects normally have no native MD5 and must be streamed.
    """
    if head.get("ServerSideEncryption") != "AES256" or head.get("SSECustomerAlgorithm"):
        return None
    etag = (head.get("ETag") or "").strip('"').lower()
    return etag if _HEX_MD5.match(etag) else None


def _etag_to_md5(etag: str | None) -> str | None:
    """Kept for callers that only need the multipart test; it does NOT prove an MD5 (see _trusted_md5)."""
    if not etag:
        return None
    etag = etag.strip('"')
    return None if "-" in etag else etag


# Map the neutral signed-URL ``method`` onto the boto3 client operation that
# generate_presigned_url signs for.
_S3_PRESIGN_METHODS = {
    "GET": "get_object",
    "PUT": "put_object",
    "DELETE": "delete_object",
    "HEAD": "head_object",
}

# The logical stores enumerated for storage metrics (parity with the GCS adapter's
# _METRICS_STORES: BACKUPS is not a managed-metrics bucket).
_METRICS_STORES = (
    StorageStore.INGEST,
    StorageStore.RAW,
    StorageStore.WORKING,
    StorageStore.RESULTS,
    StorageStore.REFERENCES,
    StorageStore.LITERATURE,
    StorageStore.CONFIG_BACKUPS,
)

# Rough S3 Standard $/GiB-month for the dashboard cost estimate. Cost is an
# ALLOWED-DIVERGENCE surface (provider-reported), so this differs from the GCS
# adapter's ~0.026 by design.
_S3_STANDARD_COST_PER_GB = 0.023


def _summarize_s3_lifecycle(rules) -> list[str]:
    """Render S3 lifecycle rules into the same cloud-agnostic human summaries the
    GCS adapter emits, so the service layer consumes neutral strings on both clouds.
    The S3 rule shape (Transitions[].Days/StorageClass, Expiration.Days) is parsed
    here. Disabled rules are skipped."""
    summaries: list[str] = []
    for rule in rules:
        if rule.get("Status") != "Enabled":
            continue
        for transition in rule.get("Transitions", []):
            days = transition.get("Days", "?")
            summaries.append(f"Transition to {transition.get('StorageClass', '')} after {days} days")
        expiration = rule.get("Expiration", {})
        if "Days" in expiration:
            summaries.append(f"Delete after {expiration['Days']} days")
    return summaries


# A forward-only stream is uploaded in parts held in memory one at a time, never larger than
# STREAM_MAX_PART_BYTES. With its size known, each part is max(STREAM_FIRST_PART_BYTES, size / 10,000);
# with its size unknown, parts start at STREAM_FIRST_PART_BYTES and double every STREAM_PARTS_PER_SIZE
# parts up to the cap. Either way at most 10,000 parts: MAX_STREAM_UPLOAD_BYTES (1.22 TiB) per object.
S3_MAX_PARTS = 10_000
STREAM_FIRST_PART_BYTES = 8 * 1024 * 1024
STREAM_MAX_PART_BYTES = 128 * 1024 * 1024
STREAM_PARTS_PER_SIZE = 1_000


def stream_part_bytes(part_number: int, size_bytes: int | None = None) -> int:
    """The size of part ``part_number`` (1-based) of a forward-only stream."""
    if size_bytes is not None:
        return max(STREAM_FIRST_PART_BYTES, -(-size_bytes // S3_MAX_PARTS))
    doublings = (part_number - 1) // STREAM_PARTS_PER_SIZE
    return min(STREAM_FIRST_PART_BYTES << min(doublings, 32), STREAM_MAX_PART_BYTES)


def _extra_args(content_type: str | None, metadata: dict[str, str] | None) -> dict | None:
    """boto3 ExtraArgs for an upload; Metadata applies to single-part and multipart uploads alike."""
    extra: dict = {}
    if content_type:
        extra["ContentType"] = content_type
    if metadata:
        extra["Metadata"] = metadata
    return extra or None


def _sync_exclusion(paths: tuple[str, ...]) -> list[str]:
    """``aws s3 sync --exclude``: exactly these relative paths (no wildcards are added)."""
    out: list[str] = []
    for path in paths:
        out += ["--exclude", path]
    return out


class S3StorageProvider(StorageProvider):
    """S3 storage backend with local mode for development."""

    def __init__(self, org_slug: str = "demo", *, mode: ComputeMode | None = None):
        self._mode = compute_mode_for(mode)
        self._org_slug = org_slug
        # Region for the boto3 client (real mode). Resolved from the standard AWS
        # env vars first; the explicit per-install region (platform_config) is read
        # alongside bucket config in the object-store sub-blocks.
        self._region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        # Lazily-loaded, cached for the adapter's lifetime, mirroring the GCS adapter.
        self._credentials = None
        self._credentials_loaded = False
        self._bucket_config: dict[str, str] | None = None

    def capabilities(self) -> ProviderCapabilities:
        """S3 supports signed-URL direct upload and per-tier storage metrics."""
        return ProviderCapabilities(signed_url_upload=True, storage_tier_metrics=True)

    @property
    def is_local(self) -> bool:
        return is_simulated(self._mode)

    @property
    def ingest_bucket(self) -> str:
        return f"bioaf-ingest-{self._org_slug}"

    @property
    def raw_bucket(self) -> str:
        return f"bioaf-raw-{self._org_slug}"

    @property
    def working_bucket(self) -> str:
        return f"bioaf-working-{self._org_slug}"

    @property
    def results_bucket(self) -> str:
        return f"bioaf-results-{self._org_slug}"

    @property
    def config_backups_bucket(self) -> str:
        return f"bioaf-config-backups-{self._org_slug}"

    async def collect_outputs(self, output_uri: str, pipeline_run: dict) -> list[StoredObject]:
        """Every object under the run's output directory URI, with its canonical, readable URI.

        Discovery only: nothing is copied. The directory is listed with a trailing separator, so
        run 1 never collects runs 10 or 100; directory placeholder objects are skipped.
        """
        self._parse_uri(output_uri)
        objects = await self.list_objects(directory_prefix(output_uri))
        return [o for o in objects if o.filename]

    async def get_storage_metrics(self) -> StorageMetrics:
        d = self._local_storage_metrics() if self.is_local else await self._s3_storage_metrics()
        return StorageMetrics(
            buckets=[BucketMetrics(**b) for b in d.get("buckets", [])],
            total_size_gb=d.get("total_size_gb", 0.0),
            total_cost_monthly_usd=d.get("total_cost_monthly_usd", 0.0),
        )

    # -- URI / scheme (the s3:// counterpart of the GCS gs:// methods) ---------

    @staticmethod
    def _parse_uri(uri: str) -> tuple[str, str]:
        """Parse ``s3://bucket/key`` into (bucket, key)."""
        return split_storage_uri(uri, "s3")

    def _local_bucket(self, store: StorageStore) -> str:
        return f"bioaf-{store.value}-{self._org_slug}"

    def _local_fs(self) -> LocalObjectFilesystem:
        """The local-mode object store (``s3://<bucket>/<key>`` -> LOCAL_DATA_ROOT/_objects/<bucket>/<key>)."""
        return LocalObjectFilesystem(os.path.join(LOCAL_DATA_ROOT, _LOCAL_OBJECTS_DIR), self._parse_uri, self.build_uri)

    def _local_path(self, uri: str) -> str:
        return self._local_fs().path(uri)

    async def _get_bucket_config(self) -> dict[str, str]:
        """Read and cache the configured bucket name for each logical store."""
        if self._bucket_config is None:
            from app.database import async_session_factory
            from app.platform.platform_config_service import PlatformConfigService

            keys = [f"{s.value}_bucket_name" for s in StorageStore]
            async with async_session_factory() as session:
                self._bucket_config = await PlatformConfigService.get_many(session, keys)
        return self._bucket_config

    async def resolve_uri(self, store: StorageStore, key: str) -> str:
        key = key.lstrip("/")
        if self.is_local:
            return f"s3://{self._local_bucket(store)}/{key}"
        config = await self._get_bucket_config()
        bucket = config.get(f"{store.value}_bucket_name")
        if not bucket or bucket == "null":
            raise ValidationError(f"No bucket configured for store {store.value!r}")
        return f"s3://{bucket}/{key}"

    def build_uri(self, bucket: str, key: str) -> str:
        return f"s3://{bucket}/{key.lstrip('/')}"

    def parse_uri(self, uri: str) -> tuple[str, str]:
        return self._parse_uri(uri)

    # -- Container-side CLI staging (the aws-CLI counterpart of gsutil) --------

    # Every operand below is one literal argument (see app.platform.shell_args): a URI must be
    # this backend's, a local path absolute, and a caller's ShellExpr is passed through as the
    # caller wrote it. `aws s3` has no operand pattern syntax (it filters with --include/--exclude).

    def _remote(self, uri: str) -> str:
        if not isinstance(uri, ShellExpr):
            self._parse_uri(uri)
        return uri

    def cli_auth_command(self, key_file: str) -> str:
        # S3 authenticates ambiently from the pod's instance profile / IRSA role,
        # so there is no explicit CLI auth step.
        return ""

    def cli_copy_in(self, uri: str, local_path: str) -> str:
        return shell_join(["aws", "s3", "cp", self._remote(uri), absolute_path(local_path)])

    def cli_copy_in_version(self, uri: str, local_path: str, version: str) -> str:
        # Exactly the recorded version: its VersionId, or (unversioned bucket) only while its ETag matches.
        bucket, key = self._parse_uri(self._remote(uri))
        if version.startswith("versionid:"):
            pin = ["--version-id", version.removeprefix("versionid:")]  # a pinned identity (``pinned_identity``)
        elif version.startswith("etag:"):
            pin = ["--if-match", version.removeprefix("etag:")]
        else:
            raise ValidationError("An S3 object version must be a version ID or an ETag")
        return (
            shell_join(
                ["aws", "s3api", "get-object", "--bucket", bucket, "--key", key, *pin, absolute_path(local_path)]
            )
            + " >/dev/null"
        )

    def cli_copy_out(self, local_path: str, uri: str) -> str:
        return shell_join(["aws", "s3", "cp", "--recursive", absolute_path(local_path), self._remote(uri)])

    def cli_upload_stdin(self, uri: str, size_bytes: int) -> str:
        # The expected size lets the CLI pick multipart parts for a stream above 50 GB.
        return shell_join(["aws", "s3", "cp", "-", self._remote(uri), "--expected-size", str(int(size_bytes))])

    def cli_copy_out_file(self, local_path: str, uri: str) -> str:
        return shell_join(["aws", "s3", "cp", absolute_path(local_path), self._remote(uri)])

    def cli_copy_out_contents(self, local_dir: str, uri: str) -> str:
        # `aws s3 cp --recursive DIR PREFIX` copies DIR's contents under PREFIX (dotfiles too). The
        # old `/outputs/*` glob gave `aws s3 cp` one source per entry, which it rejects above one.
        # `--no-follow-symlinks` skips links as `gcloud storage rsync` does on GCS: by default the AWS CLI
        # follows them and saved files from outside DIR.
        return shell_join(
            ["aws", "s3", "cp", "--recursive", "--no-follow-symlinks", absolute_path(local_dir), self._remote(uri)]
        )

    def sync_in_command(self, remote_prefix: str, local_dir: str) -> list[str]:
        # `|| true` so a missing/empty prefix does not fail the stage-in init
        # container, matching the GCS adapter's tolerant rsync.
        sync = shell_join(["aws", "s3", "sync", self._remote(remote_prefix), absolute_path(local_dir)])
        return ["/bin/sh", "-c", f"{sync} || true"]

    def home_restore_shell(
        self, remote_prefix: str, local_dir: str, state_file: str, *, exclude: tuple[str, ...] = ()
    ) -> str:
        # aws s3 sync exits 0 for an empty prefix (nothing to copy), so its success covers both;
        # an empty first home and a restored one are equally complete.
        sync = shell_join(
            ["aws", "s3", "sync", *_sync_exclusion(exclude), self._remote(remote_prefix), absolute_path(local_dir)]
        )
        state = shell_word(state_file)
        return f'if {sync}; then S=complete; else S=failed; fi; mkdir -p "$(dirname {state})" && echo "$S" > {state}'

    def sync_out_command(self, local_dir: str, remote_prefix: str, *, exclude: tuple[str, ...] = ()) -> list[str]:
        return [
            "/bin/sh",
            "-c",
            shell_join(
                # Never follows a link out of the directory being saved (a link to a credential or to a
                # file outside the home or /outputs would otherwise be copied as if it were its content).
                [
                    "aws",
                    "s3",
                    "sync",
                    "--no-follow-symlinks",
                    *_sync_exclusion(exclude),
                    absolute_path(local_dir),
                    self._remote(remote_prefix),
                ]
            ),
        ]

    def staging_image(self) -> str:
        # The AWS CLI image ships the `aws s3` CLI for stage in/out. Pinned and recorded in
        # docker/image-inputs.json; refreshed only by a reviewed change.
        return "amazon/aws-cli:2.42.5@sha256:4e569d37c0b93893f660946f9b00a442b1172b1c4ba86338a3a1af3937ed62b5"

    def pipeline_runtime_layer(self) -> str:
        # The AWS CLI v2 bundle (its own Python, CA bundle and libraries; glibc and libz from the base)
        # copied from the same pinned image that stages inputs, so one pin serves both containers and
        # nothing is downloaded at build time. /usr/local/bin is outside the user's conda environment.
        # `aws --version` fails the build if the bundle cannot run on the pipeline base.
        return (
            f"COPY --from={self.staging_image()} /usr/local/aws-cli/ /usr/local/aws-cli/\n"
            "RUN ln -s /usr/local/aws-cli/v2/current/bin/aws /usr/local/bin/aws && aws --version\n"
        )

    def nextflow_scratch_directives(self, work_dir: str) -> list[str]:
        # The S3 analog of the GCS ScratchWorkDir: Wave + Fusion mount the s3://
        # workDir as a local POSIX filesystem inside each task pod (Fusion supports
        # S3 natively), so head and process pods exchange .command.run scripts over
        # the object store without a shared RWX PVC. Pods authenticate to S3 via
        # IRSA, and fusion.exportStorageCredentials forwards those creds to Fusion.
        return [
            f"workDir = '{work_dir}'",
            "wave.enabled = true",
            "fusion.enabled = true",
            "fusion.exportStorageCredentials = true",
        ]

    def image_storage_pip_packages(self) -> str:
        # Baked into built pipeline/notebook images so user code can read/write S3
        # (boto3) and shell out to the CLI (awscli). Bounded to the 1.x majors.
        # Each spec is single-quoted because this string is substituted into a
        # Dockerfile `RUN pip install ...` shell line: an UNQUOTED upper bound like
        # `<2` is parsed by the shell as an input redirection ("2: No such file or
        # directory"), failing the image build. (GCS uses `==` pins, which have no
        # shell-metacharacters, so it needs no quoting.)
        return "'boto3>=1.43,<2' 'awscli>=1.40,<2'"

    # -- Credentials + client factory (real S3 mode) --------------------------

    async def _get_credentials(self):
        """Resolve and cache AWS credentials for the boto3 client.

        Stage 6c (the AWS Credentials provider: STS / assume-role / instance
        profile) will supply explicit credentials here, mirroring how the GCS
        adapter resolves impersonation / SA-key creds. Until 6c lands this returns
        ``None`` so boto3 uses its ambient credential chain (env vars, shared
        config, the instance-profile / IRSA role on a real EC2/EKS host), which is
        the standard AWS pattern.
        """
        if not self._credentials_loaded:
            self._credentials = None
            # Resolve the boto3 client region from platform_config when the AWS env
            # vars did not supply one. Object ops -- especially presigned-URL
            # signing, which embeds the region in the SigV4 signature -- must
            # target the install's actual region; otherwise boto3 defaults to
            # us-east-1 and a presigned URL for a non-us-east-1 bucket is rejected.
            # Best-effort: if the config is unreachable (tests / pre-DB), fall back
            # to boto3's own region resolution.
            if not self._region and not self.is_local:
                try:
                    from app.database import async_session_factory
                    from app.platform.platform_config_service import PlatformConfigService

                    async with async_session_factory() as session:
                        cfg = await PlatformConfigService.get_many(session, ["aws_region"])
                    self._region = cfg.get("aws_region") or None
                except Exception:  # pragma: no cover - defensive fallback
                    pass
            self._credentials_loaded = True
        return self._credentials

    def _get_s3_client(self, credentials=None, *, bounded: bool = False):
        """Construct the boto3 S3 client. boto3 is imported lazily and only here,
        so the SDK stays inside ``adapters/`` and local mode never imports it.

        ``bounded`` applies the version-call time and retry budget (teardown listing and deletion).
        """
        import boto3
        from botocore.config import Config

        # Virtual-hosted addressing + SigV4: without addressing_style="virtual",
        # boto3 emits presigned URLs against the GLOBAL host (bucket.s3.amazonaws.com,
        # which routes to us-east-1), so a presigned PUT/GET for a bucket in another
        # region is answered with a 307 redirect that browsers do not follow on an
        # upload -- breaking client-direct file upload/download. "virtual" pins the
        # presigned host to the bucket's regional endpoint (bucket.s3.<region>.amazonaws.com).
        config = Config(signature_version="s3v4", s3={"addressing_style": "virtual"})
        if bounded:
            config = config.merge(
                Config(
                    connect_timeout=VERSION_CALL_CONNECT_TIMEOUT_SECONDS,
                    read_timeout=VERSION_CALL_READ_TIMEOUT_SECONDS,
                    # total_max_attempts counts the first request; max_attempts would add that many retries.
                    retries={"total_max_attempts": VERSION_CALL_MAX_ATTEMPTS, "mode": "standard"},
                )
            )
        kwargs: dict = {"config": config}
        if self._region:
            kwargs["region_name"] = self._region
        if credentials:
            # 6c hands back an explicit-credentials kwargs dict (access key / secret
            # / session token); the ambient chain (None) is the default until then.
            kwargs.update(credentials)
        return boto3.client("s3", **kwargs)

    # -- Object-store interface (Phase 3): core read/write/delete (6a.2) -------
    #
    # URI-first: every op takes an ``s3://bucket/key`` URI. In local mode the URI
    # maps onto LOCAL_DATA_ROOT/_objects/<bucket>/<key>; in S3 mode it goes through
    # the boto3 client off the event loop via ``asyncio.to_thread`` (parity with
    # the GCS adapter's ``_gcs_*`` helpers).

    async def read_text(self, uri: str, *, encoding: str = "utf-8") -> str:
        return (await self.read_bytes(uri)).decode(encoding)

    async def read_bytes(self, uri: str) -> bytes:
        if self.is_local:
            return await asyncio.to_thread(self._local_fs().read_bytes, uri)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_read_bytes, uri, creds)

    async def read_prefix(self, uri: str, length: int) -> bytes:
        # Specified on every backend before any I/O: a negative length is a caller error, and
        # zero bytes need no request (the range used to be `bytes=0-0` for both).
        if length < 0:
            raise ValueError("A prefix length cannot be negative")
        if length == 0:
            return b""
        if self.is_local:
            return await asyncio.to_thread(self._local_fs().read_prefix, uri, length)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_read_prefix, uri, length, creds)

    async def write_text(self, uri: str, text: str, *, content_type: str = "text/plain") -> None:
        await self.write_bytes(uri, text.encode("utf-8"), content_type=content_type)

    async def write_bytes(self, uri: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().write_bytes, uri, data)
            return
        creds = await self._get_credentials()
        await storage_workers.run("storage write", self._s3_write_bytes, uri, data, content_type, creds)

    async def write_bytes_create_only(
        self,
        uri: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectIdentity:
        metadata = validate_object_metadata(metadata)
        if self.is_local:
            size, version = await storage_workers.run(
                "storage write", self._local_fs().write_bytes_create_only, uri, data, metadata
            )
            return ObjectIdentity(uri=uri, size_bytes=size, version=version)
        creds = await self._get_credentials()
        return await storage_workers.run(
            "storage write", self._s3_write_bytes_create_only, uri, data, content_type, creds, metadata
        )

    async def upload_file(
        self,
        uri: str,
        file_obj: BinaryIO,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
        size_bytes: int | None = None,
        on_session: Callable[[str], None] | None = None,
    ) -> None:
        metadata = validate_object_metadata(metadata)
        if self.is_local:
            source = forward_source(file_obj, size_bytes)
            await asyncio.to_thread(self._local_fs().write_stream, uri, source, metadata)
            return
        creds = await self._get_credentials()
        await storage_workers.run(
            "storage upload",
            self._s3_upload_file,
            uri,
            file_obj,
            content_type,
            creds,
            metadata,
            size_bytes,
            on_session,
        )

    async def upload_filename(
        self,
        uri: str,
        local_path: str,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        metadata = validate_object_metadata(metadata)
        if self.is_local:
            await asyncio.to_thread(self._local_fs().upload_filename, uri, local_path, metadata)
            return
        creds = await self._get_credentials()
        await storage_workers.run(
            "storage upload", self._s3_upload_filename, uri, local_path, content_type, creds, metadata
        )

    async def download_to_file(self, uri: str, file_obj: BinaryIO) -> None:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().stream_into, uri, file_obj)
            return
        creds = await self._get_credentials()
        await asyncio.to_thread(self._s3_download_to_file, uri, file_obj, creds)

    async def download_to_filename(self, uri: str, local_path: str) -> None:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().download_to_filename, uri, local_path)
            return
        creds = await self._get_credentials()
        await asyncio.to_thread(self._s3_download_to_filename, uri, local_path, creds)

    async def delete(self, uri: str) -> None:
        if self.is_local:
            # A symlink is removed itself, never its target.
            await asyncio.to_thread(self._local_fs().delete, uri)
            return
        creds = await self._get_credentials()
        await storage_workers.run("storage delete", self._s3_delete, uri, creds)

    async def exists(self, uri: str) -> bool:
        if self.is_local:
            return await asyncio.to_thread(self._local_fs().exists, uri)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_exists, uri, creds)

    async def list_objects(
        self,
        uri_prefix: str,
        *,
        recursive: bool = True,
        max_results: int | None = None,
    ) -> list[StoredObject]:
        if self.is_local:
            return await asyncio.to_thread(
                self._local_fs().list, uri_prefix, recursive=recursive, max_results=max_results
            )
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_list_objects, uri_prefix, recursive, max_results, creds)

    async def list_object_versions(
        self, uri_prefix: str, *, page_token: str | None = None, page_size: int = VERSION_PAGE_SIZE
    ) -> ObjectVersionPage:
        if self.is_local:
            return await asyncio.to_thread(local_version_page, self._local_fs(), uri_prefix)
        creds = await self._get_credentials()
        account_id = await self._account_id()
        return await asyncio.to_thread(
            self._s3_list_object_versions, uri_prefix, page_token, page_size, creds, account_id
        )

    async def delete_object_versions(self, versions: list[ObjectVersion]) -> list[VersionDeleteResult]:
        if self.is_local:
            return await asyncio.to_thread(delete_local_versions, self._local_fs(), versions)
        creds = await self._get_credentials()
        account_id = await self._account_id()
        return await storage_workers.run(
            "storage version delete", self._s3_delete_object_versions, versions, creds, account_id
        )

    async def copy(
        self,
        source_uri: str,
        dest_uri: str,
        *,
        create_only: bool = False,
        source_identity: ObjectIdentity | None = None,
        metadata: dict[str, str] | None = None,
    ) -> str:
        if create_only:
            await self.copy_create_only(source_uri, dest_uri, source_identity=source_identity, metadata=metadata)
            return dest_uri
        if self.is_local:
            await asyncio.to_thread(self._local_fs().copy, source_uri, dest_uri)
            return dest_uri
        creds = await self._get_credentials()
        await storage_workers.run("storage copy", self._s3_copy, source_uri, dest_uri, creds)
        return dest_uri

    async def copy_create_only(
        self,
        source_uri: str,
        dest_uri: str,
        *,
        source_identity: ObjectIdentity | None = None,
        metadata: dict[str, str] | None = None,
    ) -> ObjectIdentity:
        version = source_identity.version if source_identity is not None else None
        if self.is_local:
            size, published = await storage_workers.run(
                "storage copy", self._local_fs().copy_create_only, source_uri, dest_uri, version, metadata
            )
            return ObjectIdentity(uri=dest_uri, size_bytes=size, version=published)
        creds = await self._get_credentials()
        return await storage_workers.run(
            "storage copy", self._s3_copy_create_only, source_uri, dest_uri, version, metadata, creds
        )

    async def delete_if_unchanged(self, identity: ObjectIdentity) -> bool:
        if self.is_local:
            return await storage_workers.run(
                "storage delete", self._local_fs().delete_if_unchanged, identity.uri, identity.version
            )
        creds = await self._get_credentials()
        return await storage_workers.run("storage delete", self._s3_delete_if_unchanged, identity, creds)

    async def read_current(self, uri: str, *, max_bytes: int) -> CurrentObject:
        if self.is_local:
            data, version = await asyncio.to_thread(self._local_fs().read_current, uri, max_bytes)
            return CurrentObject(uri=uri, data=data, condition=version)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_read_current, uri, max_bytes, creds)

    async def delete_current(self, uri: str, condition: str) -> bool:
        if self.is_local:
            return await storage_workers.run("storage delete", self._local_fs().delete_current, uri, condition)
        creds = await self._get_credentials()
        return await storage_workers.run("storage delete", self._s3_delete_current, uri, condition, creds)

    async def inspect_object(self, uri: str) -> ObjectObservation:
        if self.is_local:
            size, version, md = await asyncio.to_thread(self._local_fs().inspect, uri)
            return ObjectObservation(identity=ObjectIdentity(uri=uri, size_bytes=size, version=version), metadata=md)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_inspect_object, uri, creds)

    async def move(self, source_uri: str, dest_uri: str) -> str:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().move, source_uri, dest_uri)
            return dest_uri
        creds = await self._get_credentials()
        await storage_workers.run("storage move", self._s3_move, source_uri, dest_uri, creds)
        return dest_uri

    async def get_object_metadata(self, uri: str) -> ObjectMetadata:
        if self.is_local:
            fs = self._local_fs()
            size = await asyncio.to_thread(fs.size, uri)
            return ObjectMetadata(uri=uri, size_bytes=size, metadata=await asyncio.to_thread(fs.read_metadata, uri))
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_get_object_metadata, uri, creds)

    async def object_identity(self, uri: str) -> ObjectIdentity:
        if self.is_local:
            size, version = await asyncio.to_thread(self._local_fs().identity, uri)
            return ObjectIdentity(uri=uri, size_bytes=size, version=version)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_object_identity, uri, creds)

    async def stream_md5(
        self, identity: ObjectIdentity, *, chunk_size: int = DIGEST_CHUNK_BYTES, on_progress=None
    ) -> ObjectDigest:
        if self.is_local:
            read, close = await asyncio.to_thread(self._local_fs().open_version, identity.uri, identity.version)
        else:
            creds = await self._get_credentials()
            body = await asyncio.to_thread(self._s3_open_version, identity, creds)
            read, close = body.read, body.close
        return await ordered_md5(
            read,
            close,
            uri=identity.uri,
            version=identity.version,
            expected_size=identity.size_bytes,
            chunk_size=chunk_size,
            on_progress=on_progress,
        )

    async def open_relay(self, uri: str, size: int, resume: dict | None = None):
        from app.adapters.storage.relay import open_local_relay, open_s3_relay

        if self.is_local:
            return await asyncio.to_thread(open_local_relay, self._local_fs(), uri, size, resume)
        creds = await self._get_credentials()
        bucket, key = self._parse_uri(uri)
        return await open_s3_relay(self._get_s3_client(creds), bucket, key, uri, size, resume)

    async def abort_incomplete_uploads(self, prefix_uri: str) -> int:
        if self.is_local:
            return 0
        creds = await self._get_credentials()
        bucket, prefix = self._parse_uri(prefix_uri)
        client = self._get_s3_client(creds)

        def abort_all() -> int:
            ended = 0
            paginator = client.get_paginator("list_multipart_uploads")
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                for upload in page.get("Uploads", []) or []:
                    client.abort_multipart_upload(Bucket=bucket, Key=upload["Key"], UploadId=upload["UploadId"])
                    ended += 1
            return ended

        return await asyncio.to_thread(abort_all)

    async def abandon_relay(self, uri: str, resume: dict) -> None:
        from app.adapters.storage.relay import abandon_local_relay, abandon_s3_relay

        if self.is_local:
            await asyncio.to_thread(abandon_local_relay, self._local_fs(), resume)
            return
        creds = await self._get_credentials()
        bucket, key = self._parse_uri(uri)
        await abandon_s3_relay(self._get_s3_client(creds), bucket, key, resume)

    async def range_sha256(self, identity: ObjectIdentity, offset: int, length: int) -> str:
        from app.adapters.storage.digest import ordered_range_sha256

        if offset < 0 or length < 0 or offset + length > identity.size_bytes:
            raise ValueError("range outside the object")
        if self.is_local:
            read, close = await asyncio.to_thread(
                self._local_fs().open_version_at, identity.uri, identity.version, offset
            )
        else:
            creds = await self._get_credentials()
            body = await asyncio.to_thread(self._s3_open_version, identity, creds, byte_range=(offset, length))
            read, close = body.read, body.close
        return await ordered_range_sha256(read, close, uri=identity.uri, length=length)

    async def read_version(self, identity: ObjectIdentity, *, max_bytes: int) -> bytes:
        if identity.size_bytes > max_bytes:
            raise ValueError(f"{identity.uri} is larger than {max_bytes} bytes")
        if self.is_local:
            read, close = await asyncio.to_thread(self._local_fs().open_version, identity.uri, identity.version)
        else:
            creds = await self._get_credentials()
            body = await asyncio.to_thread(self._s3_open_version, identity, creds)
            read, close = body.read, body.close
        return await asyncio.to_thread(read_exact, read, close, uri=identity.uri, expected_size=identity.size_bytes)

    async def soft_delete_retention_seconds(self, uri: str) -> int:
        # S3 has no soft delete: a deleted object version is gone.
        return 0

    async def get_bucket_info(self, uri: str) -> dict:
        if self.is_local:
            # The local filesystem store has no object versioning.
            return {"versioning_enabled": False}
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_get_bucket_info, uri, creds)

    async def inspect_container(self, uri: str) -> ContainerObservation:
        bucket_name, _ = self._parse_uri(uri)
        if self.is_local:
            root = os.path.join(LOCAL_DATA_ROOT, _LOCAL_OBJECTS_DIR, bucket_name)
            present = await asyncio.to_thread(os.path.isdir, root)
            return ContainerObservation(
                presence=ContainerPresence.PRESENT if present else ContainerPresence.MISSING,
                simulated=True,
            )
        try:
            creds = await self._get_credentials()
            account_id = await self._account_id()
            return await asyncio.to_thread(self._s3_inspect_container, bucket_name, creds, account_id)
        except Exception as exc:
            logger.warning("Bucket inspection did not complete (error_type=%s)", type(exc).__name__)
            return ContainerObservation(presence=ContainerPresence.UNAVAILABLE)

    # -- Object-store interface (Phase 3): signed URLs + resumable (6a.4) ------
    #
    # No is_local branch (parity with the GCS adapter): signed URLs are a real-
    # cloud feature, so local/dev mode does not mint them.

    async def generate_signed_url(
        self,
        uri: str,
        *,
        method: str = "GET",
        expiry_seconds: int = 3600,
        content_type: str | None = None,
    ) -> str:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_generate_signed_url, uri, method, expiry_seconds, content_type, creds)

    def normalized_read_error(self, exc: Exception, uri: str) -> Exception:
        from botocore.exceptions import ClientError

        from app.adapters.models import StorageAccessDenied, StorageObjectNotFound, StorageUnavailable

        if isinstance(exc, ClientError):
            code = str(exc.response.get("Error", {}).get("Code", ""))
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("404", "NoSuchKey", "NotFound", "NoSuchVersion") or status == 404:
                return StorageObjectNotFound(uri)
            if code in ("AccessDenied", "403") or status == 403:
                return StorageAccessDenied(uri, code or "403")
            return StorageUnavailable(uri, code or str(status))
        return super().normalized_read_error(exc, uri)

    async def is_current_version(self, identity: ObjectIdentity) -> bool:
        kind, _, value = identity.version.partition(":")
        if self.is_local or kind not in ("versionid", "etag") or not value:
            return await super().is_current_version(identity)
        creds = await self._get_credentials()

        def head() -> bool:
            bucket, key = self._parse_uri(identity.uri)
            found = self._get_s3_client(creds).head_object(Bucket=bucket, Key=key)
            if kind == "versionid":
                return str(found.get("VersionId") or "") == value
            return str(found.get("ETag") or "").strip('"') == value.strip('"')

        try:
            return await asyncio.to_thread(head)
        except Exception as exc:
            raise self.normalized_read_error(exc, identity.uri) from exc

    async def require_kept_versions(self, uri: str) -> None:
        """An S3 bucket keeps versions only while its versioning is Enabled: a suspended or never-versioned bucket
        is unsupported storage (``UnpinnableVersion``). Read errors leave as the BAL's normalized errors."""
        from app.adapters.models import UnpinnableVersion

        if self.is_local:
            return
        creds = await self._get_credentials()

        def check() -> None:
            bucket, _ = self._parse_uri(uri)
            _require_versioning_enabled(self._get_s3_client(creds), bucket)

        try:
            await asyncio.to_thread(check)
        except UnpinnableVersion:
            raise
        except Exception as exc:
            raise self.normalized_read_error(exc, uri) from exc

    async def pinned_identity(self, identity: ObjectIdentity) -> ObjectIdentity:
        """The immutable S3 version ``identity`` names: its version ID, or (recorded as an ETag) the object's
        current version ID while its ETag is exactly the recorded one. Only a bucket whose versioning is
        Enabled is supported: a suspended or never-versioned bucket is ``UnpinnableVersion`` for every pin
        (null or real version ID), never a read by name. SDK read errors leave as the BAL's normalized errors."""
        from app.adapters.models import UnpinnableVersion

        if self.is_local and identity.version.startswith("local:"):
            return identity
        kind, _, value = identity.version.partition(":")
        if kind not in ("versionid", "etag") or not value:
            raise UnpinnableVersion("only an S3 version ID or ETag can be pinned")
        creds = await self._get_credentials()

        def resolve() -> str:
            from botocore.exceptions import ClientError

            bucket, key = self._parse_uri(identity.uri)
            client = self._get_s3_client(creds)
            if kind == "versionid":
                current = value
            else:
                try:
                    head = client.head_object(Bucket=bucket, Key=key, IfMatch=value)
                except ClientError as exc:
                    if str(exc.response.get("Error", {}).get("Code", "")) in ("PreconditionFailed", "412"):
                        raise UnpinnableVersion("the object at the name is no longer the recorded one") from exc
                    raise
                current = str(head.get("VersionId") or "")
                if not current or str(head.get("ETag") or "").strip('"') != value.strip('"'):
                    raise UnpinnableVersion("the recorded ETag has no immutable version to sign")
            _require_versioning_enabled(client, bucket)
            return current

        try:
            pinned = await asyncio.to_thread(resolve)
        except UnpinnableVersion:
            raise
        except Exception as exc:
            raise self.normalized_read_error(exc, identity.uri) from exc
        return identity.model_copy(update={"version": f"versionid:{pinned}"})

    async def sign_version_read(self, identity: ObjectIdentity, *, expiry_seconds: int = 3600) -> str:
        if self.is_local and identity.version.startswith("local:"):
            # The local store's own version stamp, already compared with the object by the caller.
            return await self.generate_signed_url(identity.uri, method="GET", expiry_seconds=expiry_seconds)
        # A version ID is already pinned, by the one decision that pinned it (``servable_version`` through
        # ``pinned_identity``, which enforced the support decision): signed as it is, never decided again. An ETag
        # is pinned here first.
        pinned = identity if identity.version.startswith("versionid:") else await self.pinned_identity(identity)
        creds = await self._get_credentials()

        def sign() -> str:
            bucket, key = self._parse_uri(identity.uri)
            params = {"Bucket": bucket, "Key": key, "VersionId": pinned.version.removeprefix("versionid:")}
            return self._get_s3_client(creds).generate_presigned_url(
                "get_object", Params=params, ExpiresIn=expiry_seconds
            )

        return await asyncio.to_thread(sign)

    async def sign_download(self, uri: str, *, max_ttl_seconds: int, min_ttl_seconds: int) -> SignedDownload:
        await self._get_credentials()  # resolves the region the client factory signs for
        return await asyncio.to_thread(self._s3_sign_download, uri, max_ttl_seconds, min_ttl_seconds)

    async def check_signed_download(self, *, min_ttl_seconds: int) -> None:
        def check() -> None:
            # Credential discovery may be an IMDS or SSO round trip: it runs in the thread too.
            s3_signing.signing_snapshot(
                s3_signing.discover(self._signing_credentials),
                required_seconds=min_ttl_seconds + s3_signing.SAFETY_MARGIN_SECONDS + s3_signing.HANDOFF_SECONDS,
            )

        await asyncio.to_thread(check)

    async def create_resumable_upload_url(
        self,
        uri: str,
        *,
        content_type: str = "application/octet-stream",
        size_bytes: int | None = None,
        origin: str | None = None,
        create_only: bool = False,
    ) -> str:
        # S3 has no direct analog to a GCS resumable upload session. A presigned PUT
        # satisfies the single-URL seam contract for client-direct uploads up to the
        # 5 GiB single-PUT limit. True >5 GiB resumable parity needs the seam
        # generalized to a multipart protocol (initiate -> presigned part URLs ->
        # complete); tracked as a residual and validated against the live account.
        # ``size_bytes``/``origin`` are GCS-session knobs with no presigned-PUT
        # analog (S3 cross-origin uploads rely on bucket CORS, a 7a substrate item),
        # so they are accepted and ignored here.
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_create_presigned_put, uri, content_type, creds)

    # -- Direct-upload sessions: S3 multipart uploads (11F/11G) ---------------
    #
    # The browser uploads parts to presigned UploadPart URLs it asks for as it goes, then bioAF
    # assembles the object. Cancelling aborts the upload and is confirmed only when the provider
    # no longer lists it: a part still in flight during the abort can keep it listed.

    async def begin_upload_session(
        self,
        uri: str,
        *,
        content_type: str = "application/octet-stream",
        size_bytes: int | None = None,
        origin: str | None = None,
    ) -> UploadSessionGrant:
        if self.is_local:
            return await super().begin_upload_session(uri, content_type=content_type, size_bytes=size_bytes)
        creds = await self._get_credentials()
        upload_id = await asyncio.to_thread(self._s3_begin_multipart, uri, content_type, creds)
        return UploadSessionGrant(protocol="s3_multipart", handle=upload_id, part_size=multipart_part_size(size_bytes))

    async def sign_upload_parts(self, uri: str, handle: str, part_numbers: list[int]) -> dict[int, str]:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_sign_parts, uri, handle, part_numbers, creds)

    async def finish_upload_session(self, uri: str, handle: str, parts: list[UploadedPart]) -> None:
        creds = await self._get_credentials()
        await storage_workers.run("multipart assembly", self._s3_finish_multipart, uri, handle, parts, creds)

    async def inspect_upload_session(self, uri: str, handle: str) -> UploadSessionStatus:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_multipart_status, uri, handle, creds)

    async def cancel_upload_session(self, uri: str, handle: str) -> UploadSessionStatus:
        creds = await self._get_credentials()
        return await storage_workers.run("multipart abort", self._s3_abort_multipart, uri, handle, creds)

    def _s3_begin_multipart(self, uri: str, content_type: str, creds) -> str:
        bucket, key = self._parse_uri(uri)
        answer = self._get_s3_client(creds).create_multipart_upload(Bucket=bucket, Key=key, ContentType=content_type)
        return answer["UploadId"]

    def _s3_sign_parts(self, uri: str, handle: str, part_numbers: list[int], creds) -> dict[int, str]:
        bucket, key = self._parse_uri(uri)
        client = self._get_s3_client(creds)
        return {
            number: client.generate_presigned_url(
                "upload_part",
                Params={"Bucket": bucket, "Key": key, "UploadId": handle, "PartNumber": number},
                ExpiresIn=3600,
            )
            for number in part_numbers
        }

    def _s3_finish_multipart(self, uri: str, handle: str, parts: list[UploadedPart], creds) -> None:
        bucket, key = self._parse_uri(uri)
        ordered = sorted(parts, key=lambda p: p.number)
        self._get_s3_client(creds).complete_multipart_upload(
            Bucket=bucket,
            Key=key,
            UploadId=handle,
            MultipartUpload={"Parts": [{"PartNumber": p.number, "ETag": p.etag} for p in ordered]},
        )

    def _s3_multipart_status(self, uri: str, handle: str, creds) -> UploadSessionStatus:
        from botocore.exceptions import BotoCoreError, ClientError

        bucket, key = self._parse_uri(uri)
        client = self._get_s3_client(creds)
        try:
            # ListParts returns at most 1,000 parts per page: progress beyond the first page counts too.
            received = 0
            marker = None
            while True:
                kwargs = {"Bucket": bucket, "Key": key, "UploadId": handle}
                if marker is not None:
                    kwargs["PartNumberMarker"] = marker
                answer = client.list_parts(**kwargs)
                received += sum(int(p.get("Size") or 0) for p in answer.get("Parts", []))
                if not answer.get("IsTruncated"):
                    break
                marker = answer.get("NextPartNumberMarker")
                if marker is None:
                    break
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                logger.warning("Multipart status did not complete (error_code=%s)", _error_code(exc))
                return UploadSessionStatus(state=UploadSessionState.UNKNOWN)
            return self._s3_ended_or_completed(client, bucket, key)
        except BotoCoreError as exc:
            logger.warning("Multipart status did not complete (error_type=%s)", type(exc).__name__)
            return UploadSessionStatus(state=UploadSessionState.UNKNOWN)
        return UploadSessionStatus(state=UploadSessionState.ACTIVE, received_bytes=received)

    def _s3_ended_or_completed(self, client, bucket: str, key: str) -> UploadSessionStatus:
        from botocore.exceptions import BotoCoreError, ClientError

        # The upload ID is gone: either it was completed (the object exists) or it ended.
        try:
            client.head_object(Bucket=bucket, Key=key)
            return UploadSessionStatus(state=UploadSessionState.COMPLETED)
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if _error_code(exc) in ("404", "NoSuchKey", "NotFound") or status == 404:
                return UploadSessionStatus(state=UploadSessionState.ENDED)
            logger.warning("Could not check an ended upload's object (error_code=%s)", _error_code(exc))
            return UploadSessionStatus(state=UploadSessionState.UNKNOWN)
        except BotoCoreError as exc:
            logger.warning("Could not check an ended upload's object (error_type=%s)", type(exc).__name__)
            return UploadSessionStatus(state=UploadSessionState.UNKNOWN)

    def _s3_abort_multipart(self, uri: str, handle: str, creds) -> UploadSessionStatus:
        from botocore.exceptions import BotoCoreError, ClientError

        bucket, key = self._parse_uri(uri)
        client = self._get_s3_client(creds)
        try:
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=handle)
        except ClientError as exc:
            if _error_code(exc) != "NoSuchUpload":
                logger.warning("Multipart abort did not complete (error_code=%s)", _error_code(exc))
                return UploadSessionStatus(state=UploadSessionState.UNKNOWN)
        except BotoCoreError as exc:
            logger.warning("Multipart abort did not complete (error_type=%s)", type(exc).__name__)
            return UploadSessionStatus(state=UploadSessionState.UNKNOWN)
        # Confirmed only once the provider no longer lists the upload.
        return self._s3_multipart_status(uri, handle, creds)

    # -- Bucket-admin enumeration (Tier-2): real S3 only, no local mode -------

    async def get_bucket_admin_metrics(self, bucket_name: str) -> BucketAdminMetrics:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_bucket_admin_metrics, bucket_name, creds)

    async def delete_bucket(self, bucket_name: str) -> None:
        """Delete a bucket and ALL its contents. DESTRUCTIVE and irreversible.

        S3 DeleteBucket requires an empty bucket, so this purges every object
        (and all noncurrent versions + delete markers) first, then deletes the
        bucket. Used by orphaned-resource cleanup.
        """
        creds = await self._get_credentials()
        await storage_workers.run("bucket delete", self._s3_delete_bucket, bucket_name, creds)

    async def list_lifecycle_policies(self, prefix: str) -> list[dict]:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_list_lifecycle_policies, prefix, creds)

    async def query_bucket_stats(self, prefix: str) -> list[dict]:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._s3_query_bucket_stats, prefix, creds)

    # -- Local-mode simulated metrics (s3:// emulation) ------------------------

    def _local_storage_metrics(self) -> dict:
        from app.config import settings

        total_monthly = settings.local_storage_cost_monthly
        # Distribute proportionally across buckets (raw ~55%, working ~27%, results ~18%),
        # parity with the GCS adapter's local metrics.
        raw_cost = round(total_monthly * 0.545, 4)
        working_cost = round(total_monthly * 0.273, 4)
        results_cost = round(total_monthly - raw_cost - working_cost, 4)
        return {
            "buckets": [
                {
                    "name": self.ingest_bucket,
                    "size_gb": 0.0,
                    "object_count": 0,
                    "storage_class": "STANDARD",
                    "cost_monthly_usd": 0.0,
                },
                {
                    "name": self.raw_bucket,
                    "size_gb": 2.5,
                    "object_count": 45,
                    "storage_class": "STANDARD",
                    "cost_monthly_usd": raw_cost,
                },
                {
                    "name": self.working_bucket,
                    "size_gb": 1.2,
                    "object_count": 120,
                    "storage_class": "STANDARD",
                    "cost_monthly_usd": working_cost,
                },
                {
                    "name": self.results_bucket,
                    "size_gb": 0.8,
                    "object_count": 35,
                    "storage_class": "STANDARD",
                    "cost_monthly_usd": results_cost,
                },
                {
                    "name": self.config_backups_bucket,
                    "size_gb": 0.01,
                    "object_count": 5,
                    "storage_class": "STANDARD_IA",
                    "cost_monthly_usd": 0.0,
                },
            ],
            "total_size_gb": 4.51,
            "total_cost_monthly_usd": total_monthly,
        }

    async def _account_id(self) -> str | None:
        """The installation's AWS account ID, as the installer recorded it."""
        from app.database import async_session_factory
        from app.platform.platform_config_service import PlatformConfigService

        async with async_session_factory() as session:
            value = await PlatformConfigService.get(session, "aws_account_id")
        return value.strip() if value and value.strip() and value.strip() != "null" else None

    async def _read_storage_config(self) -> dict[str, str]:
        """Read storage_deployed + the per-store bucket-name keys (parity with GCS)."""
        from app.database import async_session_factory
        from app.platform.platform_config_service import PlatformConfigService

        keys = ["storage_deployed", *[f"{s.value}_bucket_name" for s in _METRICS_STORES]]
        async with async_session_factory() as session:
            return await PlatformConfigService.get_many(session, keys)

    # -- boto3-backed helpers (run in a thread; real S3 only) -----------------

    def _s3_read_bytes(self, uri: str, creds) -> bytes:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            resp = self._get_s3_client(creds).get_object(Bucket=bucket, Key=key)
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            raise
        return resp["Body"].read()

    def _s3_read_prefix(self, uri: str, length: int, creds) -> bytes:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            # The HTTP range is inclusive at both ends, and S3 serves what it
            # has when the object is shorter.
            resp = self._get_s3_client(creds).get_object(Bucket=bucket, Key=key, Range=f"bytes=0-{length - 1}")
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            raise
        return resp["Body"].read()

    def _s3_write_bytes(self, uri: str, data: bytes, content_type: str, creds) -> None:
        bucket, key = self._parse_uri(uri)
        self._get_s3_client(creds).put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)

    def _s3_write_bytes_create_only(
        self, uri: str, data: bytes, content_type: str, creds, metadata: dict[str, str] | None = None
    ) -> ObjectIdentity:
        """``IfNoneMatch="*"`` on PutObject: S3 refuses the write if any object exists at the key."""
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        extra = {"Metadata": metadata} if metadata else {}
        try:
            resp = self._get_s3_client(creds).put_object(
                Bucket=bucket, Key=key, Body=data, ContentType=content_type, IfNoneMatch="*", **extra
            )
        except ClientError as e:
            code, status = self._error_code(e)
            if code in {"PreconditionFailed", "412"} or status == 412:
                raise DestinationExists(uri) from e
            if code in {"ConditionalRequestConflict", "409"} or status == 409:
                raise RuntimeError("Concurrent write to the storage destination") from e
            raise
        version_id = resp.get("VersionId")
        version = f"versionid:{version_id}" if version_id and version_id != "null" else f"etag:{resp.get('ETag')}"
        return ObjectIdentity(uri=uri, size_bytes=len(data), version=version)

    def _s3_upload_file(
        self, uri: str, file_obj, content_type, creds, metadata=None, size_bytes=None, on_session=None
    ) -> None:
        bucket, key = self._parse_uri(uri)
        if not _seekable(file_obj):
            self._s3_upload_stream(bucket, key, file_obj, content_type, creds, metadata, size_bytes, on_session)
            return
        try:
            file_obj.seek(0)
        except (OSError, ValueError):
            pass
        self._get_s3_client(creds).upload_fileobj(file_obj, bucket, key, ExtraArgs=_extra_args(content_type, metadata))

    def _s3_upload_stream(
        self, bucket: str, key: str, file_obj, content_type, creds, metadata, size_bytes=None, on_session=None
    ) -> None:
        """A forward-only stream, read once into one reused part buffer (at most
        ``STREAM_MAX_PART_BYTES``). A declared size picks the part size up front and is enforced; more
        than 10,000 parts is refused. A stream that ends within its first part is one ``put_object``.
        The multipart upload id goes to ``on_session`` before any part is sent; any failure aborts it."""
        limit = S3_MAX_PARTS * STREAM_MAX_PART_BYTES
        if size_bytes is not None and size_bytes > limit:
            raise ValueError(f"{key} is larger than the {limit} bytes bioAF streams to one object")
        stream = ForwardStream(file_obj, expected=size_bytes, limit=limit)
        client = self._get_s3_client(creds)
        extra = _extra_args(content_type, metadata) or {}
        buffer = bytearray(stream_part_bytes(1, size_bytes))
        got = stream.readinto(buffer)
        if got < len(buffer):
            client.put_object(Bucket=bucket, Key=key, Body=bytes(buffer[:got]), **extra)
            return
        upload_id = client.create_multipart_upload(Bucket=bucket, Key=key, **extra)["UploadId"]
        try:
            if on_session is not None:
                on_session(upload_id)
            parts = []
            number = 1
            while got:
                if number > S3_MAX_PARTS:
                    raise ValueError(f"{key} is larger than the {limit} bytes bioAF streams to one object")
                body = buffer if got == len(buffer) else bytes(buffer[:got])
                reply = client.upload_part(Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=number, Body=body)
                parts.append({"PartNumber": number, "ETag": reply["ETag"]})
                number += 1
                size = stream_part_bytes(number, size_bytes)
                if size != len(buffer):
                    buffer = bytearray(size)
                got = stream.readinto(buffer)
            client.complete_multipart_upload(
                Bucket=bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
            )
        except BaseException:
            try:
                client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
            except Exception:
                logger.warning("S3 multipart upload %s could not be aborted; its record owns the cleanup", upload_id)
            raise

    def _s3_upload_filename(self, uri: str, local_path: str, content_type, creds, metadata=None) -> None:
        bucket, key = self._parse_uri(uri)
        self._get_s3_client(creds).upload_file(local_path, bucket, key, ExtraArgs=_extra_args(content_type, metadata))

    def _s3_download_to_file(self, uri: str, file_obj, creds) -> None:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            self._get_s3_client(creds).download_fileobj(bucket, key, file_obj)
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            raise

    def _s3_download_to_filename(self, uri: str, local_path: str, creds) -> None:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
        try:
            self._get_s3_client(creds).download_file(bucket, key, local_path)
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            raise

    def _s3_delete(self, uri: str, creds) -> None:
        bucket, key = self._parse_uri(uri)
        # delete_object is idempotent: deleting a missing key is not an error.
        self._get_s3_client(creds).delete_object(Bucket=bucket, Key=key)

    def _s3_exists(self, uri: str, creds) -> bool:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            self._get_s3_client(creds).head_object(Bucket=bucket, Key=key)
            return True
        except ClientError as e:
            if _is_not_found(e):
                return False
            raise

    @staticmethod
    def _stored_object_from_listing(bucket: str, obj: dict) -> StoredObject:
        key = obj["Key"]
        details: dict = {
            "last_modified": str(obj["LastModified"]) if obj.get("LastModified") else None,
            "etag": obj.get("ETag"),
            "storage_class": obj.get("StorageClass"),
        }
        return StoredObject(
            filename=key.split("/")[-1],
            storage_uri=f"s3://{bucket}/{key}",
            size_bytes=obj.get("Size"),
            # A listing does not say how an object is encrypted, so its ETag cannot prove an MD5.
            md5_hash=None,
            provider_details=details,
            uploaded_at=obj.get("LastModified"),
        )

    def _s3_list_objects(self, uri_prefix: str, recursive: bool, max_results: int | None, creds) -> list[StoredObject]:
        bucket, key_prefix = self._parse_uri(uri_prefix)
        client = self._get_s3_client(creds)
        page_kwargs: dict = {"Bucket": bucket, "Prefix": key_prefix}
        if not recursive:
            page_kwargs["Delimiter"] = "/"
        results: list[StoredObject] = []
        for page in client.get_paginator("list_objects_v2").paginate(**page_kwargs):
            for obj in page.get("Contents", []):
                results.append(self._stored_object_from_listing(bucket, obj))
                if max_results is not None and len(results) >= max_results:
                    return results
        return results

    def _s3_list_object_versions(
        self, uri_prefix: str, page_token: str | None, page_size: int, creds, account_id: str | None = None
    ) -> ObjectVersionPage:
        """One ListObjectVersions page: versions (the null version included) and delete markers.

        The token is S3's own key/version-id marker pair, so a page continues after the last entry
        it returned even when earlier entries have since been deleted. With the installation's
        account ID, S3 refuses the call if another account now owns a bucket of this name.
        """
        import json

        bucket, key_prefix = self._parse_uri(uri_prefix)
        kwargs: dict = {"Bucket": bucket, "Prefix": key_prefix, "MaxKeys": min(page_size, VERSION_PAGE_SIZE)}
        if page_token:
            marker = json.loads(page_token)
            kwargs["KeyMarker"], kwargs["VersionIdMarker"] = marker["key"], marker["version"]
        if account_id:
            kwargs["ExpectedBucketOwner"] = account_id
        resp = self._get_s3_client(creds, bounded=True).list_object_versions(**kwargs)
        entries = [
            ObjectVersion(
                uri=f"s3://{bucket}/{v['Key']}",
                version=f"versionid:{v.get('VersionId') or 'null'}",
                kind=ObjectVersionKind.OBJECT,
                size_bytes=v.get("Size"),
                is_latest=bool(v.get("IsLatest")),
                etag=v.get("ETag"),
                modified_at=v.get("LastModified"),
                # The null version ID names whatever null entry is at the key in any bucket of this name.
                incarnation_bound=(v.get("VersionId") or "null") != "null",
            )
            for v in resp.get("Versions", [])
        ] + [
            ObjectVersion(
                uri=f"s3://{bucket}/{m['Key']}",
                version=f"versionid:{m.get('VersionId') or 'null'}",
                kind=ObjectVersionKind.DELETE_MARKER,
                is_latest=bool(m.get("IsLatest")),
                modified_at=m.get("LastModified"),
                incarnation_bound=(m.get("VersionId") or "null") != "null",
            )
            for m in resp.get("DeleteMarkers", [])
        ]
        token = None
        if resp.get("IsTruncated"):
            token = json.dumps({"key": resp.get("NextKeyMarker"), "version": resp.get("NextVersionIdMarker")})
        return ObjectVersionPage(versions=entries, next_page_token=token)

    # Codes for entries S3 reports gone: deleting an absent version succeeds.
    _ABSENT_CODES = frozenset({"NoSuchVersion", "NoSuchKey"})
    # Codes for a deletion S3 declined (Object Lock retention and legal hold answer AccessDenied).
    # NotImplemented: S3 does not support a request's form (for example a condition on deleting a
    # specific version); retrying cannot change that, so the entry is kept and reported.
    _REFUSED_CODES = frozenset(
        {
            "AccessDenied",
            "InvalidRequest",
            "MethodNotAllowed",
            "InvalidArgument",
            "PreconditionFailed",
            "NotImplemented",
        }
    )

    def _null_still_as_listed(self, client, bucket: str, key: str, v: ObjectVersion, owner: dict) -> str:
        """Read back the null version at ``key`` right before deleting it: ``same``, ``absent``,
        ``changed`` or ``unknown``.

        A listed object must still have its ETag and LastModified (a replacement with identical bytes
        is written later, so its time differs); a listed delete marker must still be a marker (HEAD of
        a marker version answers 405 with ``x-amz-delete-marker: true``).
        """
        from botocore.exceptions import ClientError

        try:
            head = client.head_object(Bucket=bucket, Key=key, VersionId="null", **owner)
        except ClientError as e:
            headers = e.response.get("ResponseMetadata", {}).get("HTTPHeaders", {}) or {}
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if str(headers.get("x-amz-delete-marker", "")).lower() == "true":
                return "same" if v.kind is ObjectVersionKind.DELETE_MARKER else "changed"
            if status == 404 or _is_not_found(e):
                return "absent"
            return "unknown"
        except Exception:  # noqa: BLE001 - no answer: nothing is known about the entry
            return "unknown"
        if v.kind is not ObjectVersionKind.OBJECT:
            return "changed"
        if head.get("ETag") != v.etag or v.modified_at is None or head.get("LastModified") != v.modified_at:
            return "changed"
        return "same"

    def _s3_delete_object_versions(
        self, versions: list[ObjectVersion], creds, account_id: str | None = None
    ) -> list[VersionDeleteResult]:
        """DeleteObjects per bucket in batches of at most 1000, each entry by its exact VersionId.

        With the installation's account ID, a bucket another account now owns under the same name
        refuses the batch (AccessDenied), so nothing in it is deleted.

        The ``null`` version ID is the same in every bucket incarnation of this name, so each null
        entry is read back first (``_null_still_as_listed``: an object's ETag and LastModified, or still a
        marker) and then deleted on its own. One that changed since the listing is refused and kept; a
        null object listed without an ETag or time is refused, never deleted unbound. S3 accepts no
        condition on deleting a specific version (an ``ETag`` with a ``VersionId`` answers
        NotImplemented, checked live), so what remains is the gap between that read-back and the
        delete call.
        """
        from botocore.exceptions import ClientError

        results: dict[int, VersionDeleteResult] = {}
        batches: dict[str, list[tuple[int, ObjectVersion, str, str]]] = {}
        for i, v in enumerate(versions):
            kind, _, version_id = v.version.partition(":")
            if kind != "versionid" or not version_id:
                results[i] = VersionDeleteResult(
                    version=v, outcome=VersionDeleteOutcome.REFUSED, reason="not_a_version"
                )
                continue
            if version_id == "null" and v.kind is ObjectVersionKind.OBJECT and not (v.etag and v.modified_at):
                results[i] = VersionDeleteResult(
                    version=v, outcome=VersionDeleteOutcome.REFUSED, reason="unbound_null_version"
                )
                continue
            bucket, key = self._parse_uri(v.uri)
            batches.setdefault(bucket, []).append((i, v, key, version_id))
        client = self._get_s3_client(creds, bounded=True)
        owner = {"ExpectedBucketOwner": account_id} if account_id else {}
        calls: list[tuple[str, list[tuple[int, ObjectVersion, str, str]]]] = []
        for bucket, items in batches.items():
            bound = [item for item in items if item[3] != "null"]
            calls += [(bucket, bound[s : s + VERSION_PAGE_SIZE]) for s in range(0, len(bound), VERSION_PAGE_SIZE)]
            for i, v, key, vid in (item for item in items if item[3] == "null"):
                state = self._null_still_as_listed(client, bucket, key, v, owner)
                if state == "same":
                    calls.append((bucket, [(i, v, key, vid)]))
                elif state == "absent":
                    results[i] = VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.DELETED)
                elif state == "changed":
                    results[i] = VersionDeleteResult(
                        version=v, outcome=VersionDeleteOutcome.REFUSED, reason="changed_since_listing"
                    )
                else:
                    results[i] = VersionDeleteResult(
                        version=v, outcome=VersionDeleteOutcome.UNKNOWN, reason="no_answer"
                    )
        for bucket, chunk in calls:
            try:
                resp = client.delete_objects(
                    Bucket=bucket,
                    Delete={"Objects": [{"Key": k, "VersionId": vid} for _i, _v, k, vid in chunk], "Quiet": False},
                    **owner,
                )
            except ClientError as e:
                code, _status = self._error_code(e)
                outcome = VersionDeleteOutcome.REFUSED if code in self._REFUSED_CODES else VersionDeleteOutcome.UNKNOWN
                for i, v, _k, _vid in chunk:
                    results[i] = VersionDeleteResult(version=v, outcome=outcome, reason=code or None)
                continue
            except Exception as e:  # noqa: BLE001 - a lost answer: the effect is unknown
                for i, v, _k, _vid in chunk:
                    results[i] = VersionDeleteResult(
                        version=v, outcome=VersionDeleteOutcome.UNKNOWN, reason=type(e).__name__
                    )
                continue
            by_entry = {(k, vid): (i, v) for i, v, k, vid in chunk}
            for d in resp.get("Deleted", []):
                found = by_entry.pop((d.get("Key"), d.get("VersionId") or "null"), None)
                if found:
                    results[found[0]] = VersionDeleteResult(version=found[1], outcome=VersionDeleteOutcome.DELETED)
            for err in resp.get("Errors", []):
                found = by_entry.pop((err.get("Key"), err.get("VersionId") or "null"), None)
                if not found:
                    continue
                code = err.get("Code") or ""
                if code in self._ABSENT_CODES:
                    outcome = VersionDeleteOutcome.DELETED
                elif code in self._REFUSED_CODES:
                    outcome = VersionDeleteOutcome.REFUSED
                else:
                    outcome = VersionDeleteOutcome.UNKNOWN
                results[found[0]] = VersionDeleteResult(version=found[1], outcome=outcome, reason=code or None)
            # S3 answered without naming an entry: its effect is unknown.
            for i, v in by_entry.values():
                results[i] = VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.UNKNOWN, reason="no_answer")
        return [results[i] for i in range(len(versions))]

    def _s3_copy(self, source_uri: str, dest_uri: str, creds) -> None:
        src_bucket, src_key = self._parse_uri(source_uri)
        dst_bucket, dst_key = self._parse_uri(dest_uri)
        # client.copy() is a managed transfer: with the installed s3transfer default it switches to a
        # multipart copy at 8 MiB (TransferConfig.multipart_threshold), not at the 5 GiB single-copy
        # limit. A multipart copy's ETag is not the object's MD5, so a large copied object has no native
        # MD5 and checksum verification streams it. The threshold is deliberately left alone.
        self._get_s3_client(creds).copy({"Bucket": src_bucket, "Key": src_key}, dst_bucket, dst_key)

    @staticmethod
    def _identity_from_head(uri: str, resp: dict) -> ObjectIdentity:
        version_id = resp.get("VersionId")
        version = f"versionid:{version_id}" if version_id and version_id != "null" else f"etag:{resp.get('ETag')}"
        return ObjectIdentity(
            uri=uri, size_bytes=resp.get("ContentLength") or 0, version=version, native_md5=_trusted_md5(resp)
        )

    @staticmethod
    def _error_code(e) -> tuple[str, int | None]:
        err = getattr(e, "response", {}) or {}
        return str(err.get("Error", {}).get("Code", "")), err.get("ResponseMetadata", {}).get("HTTPStatusCode")

    def _s3_pinned_head(self, client, uri: str, version: str | None) -> dict:
        """HEAD of exactly the pinned source version (or the current one); ObjectChanged otherwise."""
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        kwargs: dict = {}
        if version is not None:
            kind, _, value = version.partition(":")
            if kind == "versionid":
                kwargs["VersionId"] = value
            elif kind == "etag":
                kwargs["IfMatch"] = value
            else:
                raise ObjectChanged(uri)
        try:
            resp = client.head_object(Bucket=bucket, Key=key, **kwargs)
        except ClientError as e:
            code, status = self._error_code(e)
            if version is not None and (_is_not_found(e) or code in {"PreconditionFailed", "412"} or status == 412):
                raise ObjectChanged(uri) from e
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            raise
        if version is not None and self._identity_from_head(uri, resp).version != version:
            raise ObjectChanged(uri)
        return resp

    def _s3_copy_create_only(
        self, source_uri: str, dest_uri: str, source_version: str | None, metadata, creds
    ) -> ObjectIdentity:
        """Copy only if the destination is absent (``IfNoneMatch="*"`` on CopyObject, or on
        CompleteMultipartUpload above the single-copy limit), from exactly the observed source
        version (``VersionId`` plus ``CopySourceIfMatch``), with the destination's metadata in the
        same request. The managed ``client.copy`` is not used: s3transfer does not pass the
        destination condition through. A refused or failed multipart copy aborts only its own upload.
        """
        from botocore.exceptions import ClientError

        client = self._get_s3_client(creds)
        head = self._s3_pinned_head(client, source_uri, source_version)
        src_bucket, src_key = self._parse_uri(source_uri)
        dst_bucket, dst_key = self._parse_uri(dest_uri)
        copy_source = {"Bucket": src_bucket, "Key": src_key}
        if head.get("VersionId") and head.get("VersionId") != "null":
            copy_source["VersionId"] = head["VersionId"]
        etag = head.get("ETag")
        merged = validate_object_metadata(owner_metadata(head.get("Metadata"), metadata))
        headers = {k: head[k] for k in ("ContentType", "ContentEncoding", "ContentDisposition") if head.get(k)}
        size = head.get("ContentLength") or 0

        def refused(e: ClientError) -> Exception:
            code, status = self._error_code(e)
            if code in {"PreconditionFailed", "412"} or status == 412:
                try:
                    client.head_object(Bucket=dst_bucket, Key=dst_key)
                    return DestinationExists(dest_uri)
                except ClientError:
                    return ObjectChanged(source_uri)
            if code in {"ConditionalRequestConflict", "409"} or status == 409:
                # A concurrent conditional write to this key: the caller retries and re-inspects.
                return RuntimeError("Concurrent write to the storage destination")
            return e

        response: dict = {}
        if size <= _SINGLE_COPY_MAX:
            try:
                response = client.copy_object(
                    Bucket=dst_bucket,
                    Key=dst_key,
                    CopySource=copy_source,
                    CopySourceIfMatch=etag,
                    IfNoneMatch="*",
                    MetadataDirective="REPLACE",
                    Metadata=merged,
                    **headers,
                )
            except ClientError as e:
                raise refused(e) from e
        else:
            part = max(_COPY_PART, -(-size // _MAX_PARTS))
            upload_id = client.create_multipart_upload(Bucket=dst_bucket, Key=dst_key, Metadata=merged, **headers)[
                "UploadId"
            ]
            try:
                parts = []
                for number, start in enumerate(range(0, size, part), start=1):
                    end = min(start + part, size) - 1
                    resp = client.upload_part_copy(
                        Bucket=dst_bucket,
                        Key=dst_key,
                        UploadId=upload_id,
                        PartNumber=number,
                        CopySource=copy_source,
                        CopySourceIfMatch=etag,
                        CopySourceRange=f"bytes={start}-{end}",
                    )
                    parts.append({"PartNumber": number, "ETag": resp["CopyPartResult"]["ETag"]})
                response = client.complete_multipart_upload(
                    Bucket=dst_bucket,
                    Key=dst_key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                    IfNoneMatch="*",
                )
            except BaseException as e:
                try:
                    client.abort_multipart_upload(Bucket=dst_bucket, Key=dst_key, UploadId=upload_id)
                except Exception:
                    logger.warning("Could not abort an unfinished copy (error_type=%s)", type(e).__name__)
                if isinstance(e, ClientError):
                    raise refused(e) from e
                raise
        # The identity this copy published, from its own response: the version id on a versioned
        # bucket, otherwise the returned ETag (a condition naming that object, never a checksum). A
        # later lookup by name could see a replacement, so the name is only checked against it.
        response = response or {}
        version_id = response.get("VersionId")
        published_etag = (response.get("CopyObjectResult") or {}).get("ETag") or response.get("ETag")
        if version_id and version_id != "null":
            published_version = f"versionid:{version_id}"
        elif published_etag:
            published_version = f"etag:{published_etag}"
        else:
            raise StorageOutcomeUnknown(dest_uri, "the copy did not report what it published")
        current = self._identity_from_head(dest_uri, client.head_object(Bucket=dst_bucket, Key=dst_key))
        if current.version != published_version:
            raise ObjectChanged(dest_uri)
        if current.size_bytes != size:
            raise RuntimeError("Storage copy verification failed: size differs")
        return current

    def _s3_delete_if_unchanged(self, identity: ObjectIdentity, creds) -> bool:
        """Delete the observed version only: by ``VersionId`` once the current version is confirmed to
        be it, or conditional on the ETag (``IfMatch``) without versioning."""
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(identity.uri)
        client = self._get_s3_client(creds)
        kind, _, value = identity.version.partition(":")
        if kind not in ("versionid", "etag"):
            raise ObjectChanged(identity.uri)
        try:
            current = self._identity_from_head(identity.uri, client.head_object(Bucket=bucket, Key=key))
        except ClientError as e:
            if _is_not_found(e):
                return False
            raise
        if current.version != identity.version:
            raise ObjectChanged(identity.uri)
        kwargs = {"VersionId": value} if kind == "versionid" else {"IfMatch": value}
        try:
            client.delete_object(Bucket=bucket, Key=key, **kwargs)
        except ClientError as e:
            code, status = self._error_code(e)
            if code in {"PreconditionFailed", "412"} or status == 412:
                raise ObjectChanged(identity.uri) from e
            if _is_not_found(e):
                return False
            raise
        return True

    def _s3_read_current(self, uri: str, max_bytes: int, creds) -> CurrentObject:
        """One unconditional GET: the body and its ETag describe the same current version."""
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            resp = self._get_s3_client(creds, bounded=True).get_object(Bucket=bucket, Key=key)
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            code, status = self._error_code(e)
            if code in {"AccessDenied", "403"} or status == 403:
                raise StorageAccessDenied(uri, code or "403") from e
            raise
        body = resp["Body"]
        expected = resp.get("ContentLength")
        try:
            if (expected or 0) > max_bytes:
                raise ObjectTooLarge(uri)
            # Read to the end of the body: one read call may return less than the object holds.
            chunks: list[bytes] = []
            received = 0
            while True:
                chunk = body.read(min(max_bytes + 1 - received, _READ_CHUNK_BYTES))
                if not chunk:
                    break
                chunks.append(chunk)
                received += len(chunk)
                if received > max_bytes:
                    raise ObjectTooLarge(uri)
            data = b"".join(chunks)
        finally:
            body.close()
        if expected is not None and len(data) != expected:
            raise IncompleteObjectRead(uri)
        return CurrentObject(uri=uri, data=data, condition=f"etag:{resp.get('ETag')}")

    def _s3_delete_current(self, uri: str, condition: str, creds) -> bool:
        """``DeleteObject`` by key, ``IfMatch`` the observed ETag: never a ``VersionId``, which on a versioned
        bucket would make the next older version current again. S3 answers 412 both for another current
        version and for a delete marker, so a 412 is resolved by reading the name."""
        from botocore.exceptions import BotoCoreError, ClientError

        kind, _, etag = condition.partition(":")
        if kind != "etag" or not etag:
            raise ObjectChanged(uri)
        bucket, key = self._parse_uri(uri)
        client = self._get_s3_client(creds, bounded=True)
        try:
            client.delete_object(Bucket=bucket, Key=key, IfMatch=etag)
        except ClientError as e:
            code, status = self._error_code(e)
            if code in {"PreconditionFailed", "412"} or status == 412:
                try:
                    client.head_object(Bucket=bucket, Key=key)
                except ClientError as head_error:
                    if _is_not_found(head_error):
                        return False
                    raise StorageOutcomeUnknown(uri, "precondition_unresolved") from e
                raise ObjectChanged(uri) from e
            if _is_not_found(e):
                return False
            if code in {"AccessDenied", "403"} or status == 403:
                raise StorageAccessDenied(uri, code or "403") from e
            raise StorageOutcomeUnknown(uri, code or str(status)) from e
        except BotoCoreError as e:
            raise StorageOutcomeUnknown(uri, type(e).__name__) from e
        return True

    def _s3_inspect_object(self, uri: str, creds) -> ObjectObservation:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            resp = self._get_s3_client(creds).head_object(Bucket=bucket, Key=key)
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            code, status = self._error_code(e)
            if code in {"AccessDenied", "403"} or status == 403:
                raise StorageAccessDenied(uri, code or "403") from e
            raise
        return ObjectObservation(
            identity=self._identity_from_head(uri, resp), metadata=dict(resp.get("Metadata") or {})
        )

    def _s3_move(self, source_uri: str, dest_uri: str, creds) -> None:
        from botocore.exceptions import ClientError

        src_bucket, src_key = self._parse_uri(source_uri)
        dst_bucket, dst_key = self._parse_uri(dest_uri)
        client = self._get_s3_client(creds)
        # Fail-safe: copy, verify the destination exists, then delete the source
        # (parity with the GCS adapter's move ordering: never lose the source on a
        # failed/unverified copy).
        client.copy({"Bucket": src_bucket, "Key": src_key}, dst_bucket, dst_key)
        try:
            client.head_object(Bucket=dst_bucket, Key=dst_key)
        except ClientError as e:
            raise RuntimeError(f"Copy verification failed: {dest_uri} does not exist after copy") from e
        client.delete_object(Bucket=src_bucket, Key=src_key)

    def _s3_get_object_metadata(self, uri: str, creds) -> ObjectMetadata:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            resp = self._get_s3_client(creds).head_object(Bucket=bucket, Key=key)
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            raise
        return ObjectMetadata(
            uri=uri,
            size_bytes=resp.get("ContentLength"),
            md5_hash=_trusted_md5(resp),
            content_type=resp.get("ContentType"),
            storage_class=resp.get("StorageClass", "STANDARD"),
            updated=str(resp["LastModified"]) if resp.get("LastModified") else None,
            metadata=dict(resp.get("Metadata") or {}),
        )

    def _s3_object_identity(self, uri: str, creds) -> ObjectIdentity:
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(uri)
        try:
            resp = self._get_s3_client(creds).head_object(Bucket=bucket, Key=key)
        except ClientError as e:
            if _is_not_found(e):
                raise StorageObjectNotFound(uri) from e
            raise
        version_id = resp.get("VersionId")
        version = f"versionid:{version_id}" if version_id and version_id != "null" else f"etag:{resp.get('ETag')}"
        return ObjectIdentity(
            uri=uri, size_bytes=resp.get("ContentLength") or 0, version=version, native_md5=_trusted_md5(resp)
        )

    def _s3_open_version(self, identity: ObjectIdentity, creds, *, byte_range: tuple[int, int] | None = None):
        """One ordered GET of exactly the identified version (optionally one byte range): by VersionId, else
        conditional on the ETag."""
        from botocore.exceptions import ClientError

        bucket, key = self._parse_uri(identity.uri)
        kind, _, value = identity.version.partition(":")
        kwargs = {"VersionId": value} if kind == "versionid" else {"IfMatch": value}
        if byte_range is not None and byte_range[1] > 0:
            kwargs["Range"] = f"bytes={byte_range[0]}-{byte_range[0] + byte_range[1] - 1}"
        try:
            resp = self._get_s3_client(creds).get_object(Bucket=bucket, Key=key, **kwargs)
        except ClientError as e:
            code = str(e.response.get("Error", {}).get("Code", ""))
            if code in {"PreconditionFailed", "412", "NoSuchVersion", "NoSuchKey", "404", "InvalidArgument"}:
                raise ObjectChanged(identity.uri) from e
            if code in {"AccessDenied", "403"} or e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 403:
                raise StorageAccessDenied(identity.uri, code or "403") from e
            raise
        return resp["Body"]

    def _s3_inspect_container(self, bucket_name: str, creds, account_id: str | None = None) -> ContainerObservation:
        """Presence and ownership through HeadBucket, which needs only the bucket permissions the
        installer grants. With the installation's account ID, ``ExpectedBucketOwner`` confirms the
        owner; AWS's bucket creation date is not reported because it can change (for example after
        a bucket policy edit), so identity rests on the owner and bioAF's marker tag."""
        from botocore.exceptions import ClientError

        client = self._get_s3_client(creds)

        def head(**kwargs):
            client.head_bucket(Bucket=bucket_name, **kwargs)

        owner: str | None = None
        limits: list[str] = []
        try:
            if account_id:
                try:
                    head(ExpectedBucketOwner=account_id)
                    owner = "own-account"
                except ClientError as exc:
                    if _bucket_status(exc) != "forbidden":
                        raise
                    # Refused with the expected owner: another account's bucket, or no access at all.
                    head()
                    owner = "other-account"
            else:
                head()
                limits.append("owner")
        except ClientError as exc:
            status = _bucket_status(exc)
            if status == "missing":
                return ContainerObservation(presence=ContainerPresence.MISSING)
            if status == "forbidden":
                return ContainerObservation(presence=ContainerPresence.FORBIDDEN)
            logger.warning("Bucket inspection did not complete (error_code=%s)", _error_code(exc))
            return ContainerObservation(presence=ContainerPresence.UNAVAILABLE)

        labels: dict[str, str] = {}
        try:
            tag_set = client.get_bucket_tagging(Bucket=bucket_name).get("TagSet", [])
            labels = {t["Key"]: t["Value"] for t in tag_set if "Key" in t}
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchTagSet":
                limits.append("labels")
        return ContainerObservation(
            presence=ContainerPresence.PRESENT,
            owner=owner,
            created_at=None,
            labels=labels,
            limits=tuple(limits),
        )

    def _s3_get_bucket_info(self, uri: str, creds) -> dict:
        bucket_name, _ = self._parse_uri(uri)
        resp = self._get_s3_client(creds).get_bucket_versioning(Bucket=bucket_name)
        return {"versioning_enabled": resp.get("Status") == "Enabled"}

    def _s3_generate_signed_url(self, uri: str, method: str, expiry_seconds: int, content_type, creds) -> str:
        bucket, key = self._parse_uri(uri)
        client_method = _S3_PRESIGN_METHODS.get(method.upper())
        if client_method is None:
            raise ValidationError(f"Unsupported signed-URL method: {method!r}")
        params: dict = {"Bucket": bucket, "Key": key}
        if content_type is not None:
            params["ContentType"] = content_type
        return self._get_s3_client(creds).generate_presigned_url(client_method, Params=params, ExpiresIn=expiry_seconds)

    def _signing_credentials(self):
        """The ambient chain's credentials through an export-owned session (no other client's state)."""
        import boto3

        return boto3.session.Session().get_credentials()

    def _s3_sign_download(self, uri: str, max_ttl_seconds: int, min_ttl_seconds: int) -> SignedDownload:
        bucket, key = self._parse_uri(uri)
        snapshot = s3_signing.signing_snapshot(
            s3_signing.discover(self._signing_credentials),
            required_seconds=min_ttl_seconds + s3_signing.SAFETY_MARGIN_SECONDS + s3_signing.HANDOFF_SECONDS,
        )
        issued = datetime.now(timezone.utc)
        lifetime = s3_signing.link_lifetime(snapshot, max_ttl_seconds=max_ttl_seconds, min_ttl_seconds=min_ttl_seconds)
        # Signed with exactly the measured credentials; nothing re-resolves the ambient chain here.
        url = self._get_s3_client(snapshot.client_kwargs()).generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=lifetime
        )
        return SignedDownload(url=url, expires_at=issued + timedelta(seconds=lifetime))

    def _s3_create_presigned_put(self, uri: str, content_type: str, creds) -> str:
        bucket, key = self._parse_uri(uri)
        return self._get_s3_client(creds).generate_presigned_url(
            "put_object",
            Params={"Bucket": bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=3600,
        )

    async def _s3_storage_metrics(self) -> dict:
        config = await self._read_storage_config()
        if config.get("storage_deployed", "false") != "true":
            raise ValidationError("Storage infrastructure has not been deployed yet")
        creds = await self._get_credentials()
        raw = await asyncio.to_thread(self._s3_collect_bucket_metrics, config, creds)
        buckets: list[dict] = []
        total_gb = 0.0
        total_cost = 0.0
        for name, size_bytes, object_count, storage_class in raw:
            size_gb = size_bytes / (1024**3)
            cost = round(size_gb * _S3_STANDARD_COST_PER_GB, 2)
            total_gb += size_gb
            total_cost += cost
            buckets.append(
                {
                    "name": name,
                    "size_gb": round(size_gb, 2),
                    "object_count": object_count,
                    "storage_class": storage_class,
                    "cost_monthly_usd": cost,
                }
            )
        return {
            "buckets": buckets,
            "total_size_gb": round(total_gb, 2),
            "total_cost_monthly_usd": round(total_cost, 2),
        }

    def _s3_collect_bucket_metrics(self, config: dict, creds) -> list[tuple]:
        """Enumerate configured buckets and return (name, size_bytes, count, class).

        Sums object sizes via list_objects_v2 (streamed by paginator), the S3
        analog of the GCS adapter's blob enumeration. S3 has no bucket-level storage
        class (it is per-object), so the bucket class is reported as STANDARD; a
        CloudWatch BucketSizeBytes path is a later optimization.
        """
        client = self._get_s3_client(creds)
        out: list[tuple] = []
        for store in _METRICS_STORES:
            bucket_name = config.get(f"{store.value}_bucket_name", "")
            if not bucket_name or bucket_name == "null":
                continue
            total_size = 0
            count = 0
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket_name):
                for obj in page.get("Contents", []):
                    total_size += obj.get("Size", 0)
                    count += 1
            out.append((bucket_name, total_size, count, "STANDARD"))
        return out

    def _s3_lifecycle_summaries(self, client, bucket_name: str) -> list[str]:
        from botocore.exceptions import ClientError

        try:
            rules = client.get_bucket_lifecycle_configuration(Bucket=bucket_name).get("Rules", [])
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchLifecycleConfiguration":
                return []
            raise
        return _summarize_s3_lifecycle(rules)

    def _s3_bucket_admin_metrics(self, bucket_name: str, creds) -> BucketAdminMetrics:
        client = self._get_s3_client(creds)
        total_size = 0
        count = 0
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket_name):
            for obj in page.get("Contents", []):
                total_size += obj.get("Size", 0)
                count += 1
        versioning = client.get_bucket_versioning(Bucket=bucket_name).get("Status") == "Enabled"
        return BucketAdminMetrics(
            size_bytes=total_size,
            object_count=count,
            # S3 has no bucket-level storage class (it is per-object); created_at is
            # not available from a single bucket call (it needs ListBuckets), so it
            # is left None here.
            storage_class="STANDARD",
            versioning_enabled=versioning,
            lifecycle_summaries=self._s3_lifecycle_summaries(client, bucket_name),
            created_at=None,
        )

    def _s3_delete_bucket(self, bucket_name: str, creds) -> None:
        client = self._get_s3_client(creds)
        # Purge every object plus all noncurrent versions + delete markers (each page
        # holds <=1000, the delete_objects batch limit), then delete the empty bucket.
        for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket_name):
            to_delete = [
                {"Key": o["Key"], "VersionId": o["VersionId"]}
                for o in (*page.get("Versions", []), *page.get("DeleteMarkers", []))
            ]
            if to_delete:
                client.delete_objects(Bucket=bucket_name, Delete={"Objects": to_delete})
        client.delete_bucket(Bucket=bucket_name)

    def _s3_list_lifecycle_policies(self, prefix: str, creds) -> list[dict]:
        client = self._get_s3_client(creds)
        policies: list[dict] = []
        # S3 ListBuckets has no server-side prefix filter, so match on bucket name.
        for bucket in client.list_buckets().get("Buckets", []):
            name = bucket["Name"]
            if prefix and not name.startswith(prefix):
                continue
            rules = self._s3_lifecycle_summaries_raw(client, name)
            policies.append({"bucket_name": name, "rules": rules, "enabled": len(rules) > 0})
        return policies

    def _s3_lifecycle_summaries_raw(self, client, bucket_name: str) -> list[dict]:
        from botocore.exceptions import ClientError

        try:
            return client.get_bucket_lifecycle_configuration(Bucket=bucket_name).get("Rules", [])
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchLifecycleConfiguration":
                return []
            raise

    def _s3_query_bucket_stats(self, prefix: str, creds) -> list[dict]:
        client = self._get_s3_client(creds)
        results: list[dict] = []
        for bucket in client.list_buckets().get("Buckets", []):
            name = bucket["Name"]
            if prefix and not name.startswith(prefix):
                continue
            total_bytes = 0
            object_count = 0
            by_class: dict[str, int] = {}
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=name):
                for obj in page.get("Contents", []):
                    size = obj.get("Size", 0)
                    total_bytes += size
                    object_count += 1
                    sc = obj.get("StorageClass", "STANDARD")
                    by_class[sc] = by_class.get(sc, 0) + size
            results.append(
                {
                    "name": name,
                    "total_bytes": total_bytes,
                    "object_count": object_count,
                    "by_storage_class": by_class,
                }
            )
        return results


def _require_versioning_enabled(client, bucket: str) -> None:
    """The one S3 statement of the documented support decision: a bucket keeps versions only while its
    versioning is Enabled; a suspended or never-versioned bucket is unsupported storage (``UnpinnableVersion``)."""
    from app.adapters.models import UnpinnableVersion

    if str(client.get_bucket_versioning(Bucket=bucket).get("Status") or "") != "Enabled":
        raise UnpinnableVersion("the bucket does not keep versions (unsupported storage)")
