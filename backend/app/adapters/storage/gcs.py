"""GCS storage adapter.

Supports local/mock mode for development and real GCS API for production.
Mode is the resolved settings.compute_mode (BIOAF_COMPUTE_MODE), fixed when the adapter is built.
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
from app.adapters.storage.digest import ForwardStream, forward_source
from app.adapters.storage.digest import is_seekable as _seekable
from app.adapters.storage.digest import ordered_md5, read_exact
from app.adapters.storage.local_fs import LocalObjectFilesystem
from app.adapters.session_files import listing_skips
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
    StorageMetrics,
    SignedDownload,
    StorageObjectNotFound,
    ObjectVersion,
    ObjectVersionKind,
    ObjectVersionPage,
    VersionDeleteOutcome,
    VersionDeleteResult,
    StorageStore,
    StoredObject,
)

from app.adapters.storage import workers as storage_workers  # noqa: E402
from app.adapters.storage.versions import (  # noqa: E402
    VERSION_PAGE_SIZE,
    delete_local_versions,
    local_version_page,
)

logger = logging.getLogger("bioaf.adapters.storage.gcs")

# Targeted version deletion budget: each attempt times out after this many seconds, retries of one
# deletion stop after the retry budget, and up to this many deletions run at once.
VERSION_DELETE_TIMEOUT_SECONDS = 30
VERSION_DELETE_RETRY_SECONDS = 60
VERSION_DELETE_CONCURRENCY = 16
# Version listing budget (storage teardown): each page request times out after this many seconds and
# its retries stop after the retry budget.
VERSION_LIST_TIMEOUT_SECONDS = 30
VERSION_LIST_RETRY_SECONDS = 60

LOCAL_DATA_ROOT = os.environ.get("BIOAF_LOCAL_DATA_ROOT", "/tmp/bioaf-data")

# Subdirectory under LOCAL_DATA_ROOT where local mode emulates an object store
# (gs://<bucket>/<key> maps to LOCAL_DATA_ROOT/_objects/<bucket>/<key>).
_LOCAL_OBJECTS_DIR = "_objects"

# platform_config keys credential resolution reads (impersonation-first).
_CREDENTIAL_CONFIG_KEYS = [
    "gcp_credential_source",
    "gcp_service_account_key",
    "gcp_service_account_email",
    "gcp_bootstrap_sa_email",
]

# The logical stores enumerated for storage metrics (parity with the buckets
# the prior GcsStorageService.get_bucket_metrics iterated: BACKUPS is not a
# managed-metrics bucket).
_METRICS_STORES = (
    StorageStore.INGEST,
    StorageStore.RAW,
    StorageStore.WORKING,
    StorageStore.RESULTS,
    StorageStore.REFERENCES,
    StorageStore.LITERATURE,
    StorageStore.CONFIG_BACKUPS,
)


def gcs_cli_source(operand: str) -> str:
    """A ``gcloud storage``/``gsutil`` SOURCE operand that matches only itself.

    Those CLIs read ``*``, ``?`` and ``[`` in a source as a pattern, and a character class is the
    one escape they accept (``[[]``, ``[*]``, ``[?]``; checked with cloud-sdk 593.0.0). A literal is
    escaped here; a caller's runtime ``ShellExpr`` (a loop variable) is escaped by ``sed`` when the
    shell evaluates it.
    """
    if isinstance(operand, ShellExpr):
        return ShellExpr(f"\"$(printf '%s' {operand} | sed 's/[[*?]/[&]/g')\"")
    return "".join(f"[{c}]" if c in "[*?" else c for c in operand)


# Downloads `gcloud`/`gsutil` cannot name, run as `sh -c BODY sh URI DEST`: a source key with
# `[*?#` (`#123` is read as a generation) or a destination with `[*?` (refused as a wildcard). The
# object is addressed literally through the JSON API (every byte of bucket and key percent-
# encoded), the token reaches curl on stdin, the download lands in a temporary file beside the
# destination, and only a matching crc32c (`gcloud storage hash`) moves it into place. Any failure
# removes the temporary file and leaves the destination as it was.
_VERIFIED_FETCH = r"""u=$1; d=$2; g=${3:-}
case $g in ''|[0-9]*) ;; *) echo "bioAF: not a generation: $g" >&2; exit 1 ;; esac
case $g in *[!0-9]*) echo "bioAF: not a generation: $g" >&2; exit 1 ;; esac
q=${g:+&generation=$g}
case $u in gs://?*/?*) ;; *) echo "bioAF: not an object URI: $u" >&2; exit 1 ;; esac
r=${u#gs://}; b=${r%%/*}; k=${r#*/}
enc() { printf '%s' "$1" | od -An -v -tx1 | tr -d ' \n' | sed 's/../%&/g'; }
ep=$(gcloud config get-value api_endpoint_overrides/storage 2>/dev/null)
url="${ep:-https://storage.googleapis.com/}"; url="${url%/}/storage/v1/b/$(enc "$b")/o/$(enc "$k")"
tok=$(gcloud auth print-access-token) || { echo "bioAF: no storage credentials for $u" >&2; exit 1; }
api() { printf 'header = "Authorization: Bearer %s"\n' "$tok" | curl -fsS -K - "$@"; }
want=$(api "$url?fields=crc32c$q" | sed -n 's/.*"crc32c" *: *"\([^"]*\)".*/\1/p')
[ -n "$want" ] || { echo "bioAF: could not read $u" >&2; exit 1; }
tmp=$(mktemp "${d%/*}/.bioaf-partial.XXXXXX") || exit 1
trap 'rm -f "$tmp"' EXIT
api -o "$tmp" "$url?alt=media$q" || { echo "bioAF: could not download $u" >&2; exit 1; }
got=$(gcloud storage hash "$(printf '%s' "$tmp" | sed 's/[[*?]/[&]/g')" --skip-md5 --format='value(crc32c_hash)') || exit 1
[ "$got" = "$want" ] || { echo "bioAF: checksum mismatch for $u" >&2; exit 1; }
mv -f "$tmp" "$d" || exit 1
trap - EXIT"""


# -- in-Pod session listing (``gsutil ls`` in the staging sidecar; GCP's established behavior) -------


def parse_gsutil_ls_output(raw_output: str) -> list[dict]:
    """Parse ``gsutil ls -l -r`` output into a list of {gcs_uri, size_bytes, filename}.

    Each line looks like:
       1234567  2026-04-04T12:00:00Z  gs://bucket/path/to/file.txt
    The final summary line starts with TOTAL: and is skipped.
    """
    files: list[dict] = []
    for line in raw_output.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("TOTAL:"):
            continue
        match = re.match(r"^\s*(\d+)\s+\S+\s+(gs://.+)$", line)
        if match:
            size_bytes = int(match.group(1))
            gcs_uri = match.group(2)
            filename = gcs_uri.rsplit("/", 1)[-1] if "/" in gcs_uri else gcs_uri
            if not filename or listing_skips(filename):
                continue
            files.append({"gcs_uri": gcs_uri, "size_bytes": size_bytes, "filename": filename})
    return files


def gsutil_listing_is_empty(raw_output: str) -> bool:
    """Whether a failed ``gsutil ls`` failed only because the prefix holds no objects.

    gsutil exits 1 both for an empty prefix and for a denied or failed listing; only the first is a
    complete (empty) answer. A denial or any other error message is never read as empty.
    """
    text = raw_output or ""
    if "matched no objects" not in text:
        return False
    lowered = text.lower()
    return not any(
        word in lowered for word in ("accessdenied", "403", "401", "exception: 4", "unauthorized", "forbidden")
    )


def _rsync_exclusion(paths: tuple[str, ...]) -> list[str]:
    """``gsutil rsync -x``: one anchored regular expression matching exactly these relative paths."""
    if not paths:
        return []
    import re as _re

    return ["-x", "^(" + "|".join(_re.escape(p) for p in paths) + ")$"]


def gcs_fetch_command(uri: str, dest: str, copy: str) -> str:
    """Download ``uri`` to ``dest``: ``copy`` (the caller's CLI copy) when the CLI can name both,
    otherwise the verified JSON API fetch. Shared by the adapter and GCE work-node startup.

    A runtime ``ShellExpr`` operand is decided by the shell when it runs.
    """
    fetch = shell_join(["sh", "-c", _VERIFIED_FETCH, "sh", uri, dest])
    if isinstance(uri, ShellExpr) or isinstance(dest, ShellExpr):
        return (
            f"case {shell_word(uri)} in gs://*/*[][*?#]*) {fetch} ;; *) "
            f"case {shell_word(dest)} in *[][*?]*) {fetch} ;; *) {copy} ;; esac ;; esac"
        )
    _, key = split_storage_uri(uri, "gs")
    if any(c in key for c in "[*?#") or any(c in dest for c in "[*?"):
        return fetch
    return copy


# Uploads `gcloud` cannot name, run as `find DIR ... -exec sh -c BODY sh DIR PREFIX FILE... +`: a
# name ending in `#<digits>` is read as a generation (`gcloud storage rsync` stored a local
# `artifact#123` as `artifact` on blackbird). Each such file goes to PREFIX + its path relative to
# DIR through the JSON API (bucket and key percent-encoded, token on stdin), and the crc32c the API
# reports must equal the local file's. Every file is attempted; any failure fails the batch.
_VERIFIED_UPLOAD = r"""d=$1; u=$2; shift 2; rc=0
r=${u#gs://}; b=${r%%/*}; kp=${r#*/}
enc() { printf '%s' "$1" | od -An -v -tx1 | tr -d ' \n' | sed 's/../%&/g'; }
ep=$(gcloud config get-value api_endpoint_overrides/storage 2>/dev/null)
base="${ep:-https://storage.googleapis.com/}"; base=${base%/}
tok=$(gcloud auth print-access-token) || { echo "bioAF: no storage credentials for $u" >&2; exit 1; }
for f do
  case ${f##*#} in ''|*[!0-9]*) continue ;; esac
  k="$kp${f#"$d"/}"
  want=$(gcloud storage hash "$(printf '%s' "$f" | sed 's/[[*?]/[&]/g')" --skip-md5 --format='value(crc32c_hash)') || { rc=1; continue; }
  got=$(printf 'header = "Authorization: Bearer %s"\n' "$tok" | curl -fsS -K - -X POST -H 'Content-Type: application/octet-stream' --data-binary "@$f" "$base/upload/storage/v1/b/$(enc "$b")/o?uploadType=media&name=$(enc "$k")&fields=crc32c" | sed -n 's/.*"crc32c" *: *"\([^"]*\)".*/\1/p')
  if [ -z "$got" ] || [ "$got" != "$want" ]; then echo "bioAF: upload failed or checksum mismatch for gs://$b/$k" >&2; rc=1; fi
done
exit $rc"""

# A Python regex for `gcloud storage rsync --exclude`: any path containing CR or LF, or ending
# in `#<digits>` (uploaded by `_VERIFIED_UPLOAD` instead). Applied with `re.match` to the
# relative path; the flag splits on commas, so the pattern has none.
_RSYNC_SKIP_UNNAMEABLE = "--exclude=(?s).*[\\r\\n].*|.*#[0-9]+$"

# `sh -c` body for `find ... -exec sh -c BODY sh FILE... +`: Cloud Storage refuses CR and LF in
# an object name (HTTPError 400 on blackbird), so each such file is listed, with a backslash
# doubled and CR/LF written as `\r`/`\n` so the list is unambiguous, and the copy fails.
_REFUSE_LINE_BREAK_NAMES = r"""echo 'bioAF: names with line breaks or carriage returns cannot be stored in Google Cloud Storage; not copied:' >&2
cr=$(printf '\r')
for f do
  printf '%s' "$f" | sed -e 's/\\/\\\\/g' -e "s/$cr/\\\\r/g" | awk 'NR > 1 { printf "\\n" } { printf "%s", $0 } END { print "" }' | sed 's/^/  /' >&2
done
exit 1"""

# The storage CLI layer of a conda pipeline Environment image (``pipeline_runtime_layer``). Kept byte for
# byte as the conda template carried it before the layer moved to the adapters, so GCS images render the
# same Dockerfile they always have.
_PIPELINE_RUNTIME_LAYER = """\
RUN apt-get update && \\
    apt-get install -y --no-install-recommends curl gnupg ca-certificates apt-transport-https && \\
    curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg \\
      | gpg --dearmor -o /usr/share/keyrings/cloud.google.gpg && \\
    echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" \\
      > /etc/apt/sources.list.d/google-cloud-sdk.list && \\
    apt-get update && \\
    apt-get install -y --no-install-recommends google-cloud-cli && \\
    apt-get clean && rm -rf /var/lib/apt/lists/*
"""


# A forward-only upload goes resumable in chunks of this size (a multiple of 256 KiB).
STREAM_UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024


class GcsStorageProvider(StorageProvider):
    """GCS storage backend with local mode for development."""

    def __init__(self, org_slug: str = "demo", *, mode: ComputeMode | None = None):
        self._mode = compute_mode_for(mode)
        self._org_slug = org_slug
        # Lazily-loaded, cached for the adapter's lifetime. Credentials and
        # bucket names are set at deploy time and the registry reconstructs the
        # adapter on restart, so caching them avoids a DB round-trip per op.
        self._credentials = None
        self._credentials_loaded = False
        self._bucket_config: dict[str, str] | None = None

    def capabilities(self) -> ProviderCapabilities:
        """GCS supports signed-URL direct upload and per-tier storage metrics."""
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
        d = self._local_storage_metrics() if self.is_local else await self._gcs_storage_metrics()
        return StorageMetrics(
            buckets=[BucketMetrics(**b) for b in d.get("buckets", [])],
            total_size_gb=d.get("total_size_gb", 0.0),
            total_cost_monthly_usd=d.get("total_cost_monthly_usd", 0.0),
        )

    # -- Object-store interface (Phase 3) --
    #
    # URI-first: every op takes a ``gs://bucket/key`` URI. In local mode the URI
    # maps onto LOCAL_DATA_ROOT/_objects/<bucket>/<key>; in GCS mode it goes
    # through the google-cloud-storage client with cached credentials, off the
    # event loop via ``asyncio.to_thread``.

    @staticmethod
    def _parse_uri(uri: str) -> tuple[str, str]:
        """Parse ``gs://bucket/key`` into (bucket, key)."""
        return split_storage_uri(uri, "gs")

    def _local_bucket(self, store: StorageStore) -> str:
        return f"bioaf-{store.value}-{self._org_slug}"

    def _local_fs(self) -> LocalObjectFilesystem:
        """The local-mode object store (``gs://<bucket>/<key>`` -> LOCAL_DATA_ROOT/_objects/<bucket>/<key>)."""
        return LocalObjectFilesystem(os.path.join(LOCAL_DATA_ROOT, _LOCAL_OBJECTS_DIR), self._parse_uri, self.build_uri)

    def _local_path(self, uri: str) -> str:
        return self._local_fs().path(uri)

    async def _get_credentials(self):
        """Resolve and cache GCS credentials via a short-lived session.

        Mirrors the credential resolution that previously lived in
        GcsStorageService: impersonation-first for vm_default installs,
        service-account keys for legacy installs, None (ADC) on failure. Cached
        for the adapter's lifetime (Phase 3 owner decision: internal, cached).
        """
        if not self._credentials_loaded:
            self._credentials = await self._load_credentials()
            self._credentials_loaded = True
        return self._credentials

    async def _load_credentials(self):
        from app.database import async_session_factory
        from app.adapters.credentials import credential_injector
        from app.platform.platform_config_service import PlatformConfigService

        async with async_session_factory() as session:
            config = await PlatformConfigService.get_many(session, _CREDENTIAL_CONFIG_KEYS)
        try:
            return credential_injector.load_gcp_credentials(config)
        except Exception as e:  # pragma: no cover - defensive, mirrors prior behavior
            logger.warning("Failed to load GCS credentials from platform_config: %s", e)
            return None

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
            return f"gs://{self._local_bucket(store)}/{key}"
        config = await self._get_bucket_config()
        bucket = config.get(f"{store.value}_bucket_name")
        if not bucket or bucket == "null":
            raise ValidationError(f"No bucket configured for store {store.value!r}")
        return f"gs://{bucket}/{key}"

    def build_uri(self, bucket: str, key: str) -> str:
        return f"gs://{bucket}/{key.lstrip('/')}"

    def parse_uri(self, uri: str) -> tuple[str, str]:
        return self._parse_uri(uri)

    # Every operand below is one literal argument (see app.platform.shell_args): a URI must be
    # this backend's, a local path absolute, and a caller's ShellExpr is passed through as the
    # caller wrote it. `gcloud storage` and `gsutil` read `*`, `?` and `[` in a SOURCE as a
    # pattern (a literal `a[1].txt` selected `a1.txt` in cloud-sdk 593.0.0), so literal sources
    # are written with the one escape they accept, a character class.

    def _remote(self, uri: str) -> str:
        if not isinstance(uri, ShellExpr):
            self._parse_uri(uri)
        return uri

    @staticmethod
    def _source(operand: str) -> str:
        return gcs_cli_source(operand)

    def cli_auth_command(self, key_file: str) -> str:
        # gsutil consults ~/.boto before GOOGLE_APPLICATION_CREDENTIALS, which in
        # cloud-sdk:slim picks up the wrong identity even with the SA key mounted.
        # Activate the SA explicitly and use `gcloud storage` (cli_copy_*), which
        # honors the activated account directly.
        return shell_join(
            ["gcloud", "auth", "activate-service-account", f"--key-file={absolute_path(key_file)}", "--quiet"]
        )

    def cli_copy_in(self, uri: str, local_path: str) -> str:
        # A name `gcloud storage cp` cannot represent goes through the verified JSON API fetch
        # (plan 17 live validation L1/L2; see `_VERIFIED_FETCH`); any other keeps `cp`, whose
        # downloads are parallel and checksummed.
        remote = self._remote(uri)
        dest = absolute_path(local_path)
        return gcs_fetch_command(remote, dest, shell_join(["gcloud", "storage", "cp", self._source(remote), dest]))

    def cli_copy_in_version(self, uri: str, local_path: str, version: str) -> str:
        # Exactly the recorded generation, through the checksummed JSON API fetch (any object name).
        generation = version.removeprefix("generation:")
        if not version.startswith("generation:") or not generation.isdigit():
            raise ValidationError("A Cloud Storage object version must be a generation")
        return shell_join(["sh", "-c", _VERIFIED_FETCH, "sh", self._remote(uri), absolute_path(local_path), generation])

    def cli_copy_in_version_setup(self) -> str:
        # The verified fetch defined once as a shell function: each staged object adds one short call.
        return f'bioaf_fetch_version() {{ sh -c {shell_word(_VERIFIED_FETCH)} sh "$1" "$2" "$3"; }}'

    def cli_copy_in_version_call(self, uri: str, local_path: str, version: str) -> str:
        generation = version.removeprefix("generation:")
        if not version.startswith("generation:") or not generation.isdigit():
            raise ValidationError("A Cloud Storage object version must be a generation")
        return shell_join(["bioaf_fetch_version", self._remote(uri), absolute_path(local_path), generation])

    def cli_copy_out(self, local_path: str, uri: str) -> str:
        return shell_join(["gcloud", "storage", "cp", "-r", self._source(absolute_path(local_path)), self._remote(uri)])

    def cli_upload_stdin(self, uri: str, size_bytes: int) -> str:
        return shell_join(["gcloud", "storage", "cp", "-", self._remote(uri)])

    def cli_copy_out_file(self, local_path: str, uri: str) -> str:
        return shell_join(["gcloud", "storage", "cp", self._source(absolute_path(local_path)), self._remote(uri)])

    def cli_copy_out_contents(self, local_dir: str, uri: str) -> str:
        # `rsync` walks the directory itself, so no entry name is ever an operand to be re-read as
        # a pattern (a `DIR/*` glob made `a[1].txt` select `a1.txt`). Dotfiles are included, as on
        # S3. rsync skips two kinds of path (checked with cloud-sdk 593.0.0 and on
        # blackbird): a name ending in `#<digits>`, which the CLI would store under a shorter name,
        # is uploaded literally by `_VERIFIED_UPLOAD`; a path with CR or LF cannot be an object
        # name at all, so it is listed and the copy fails. Everything else is still copied first.
        directory = absolute_path(local_dir).rstrip("/") or "/"
        prefix = self._remote(uri).rstrip("/") + "/"
        rsync = shell_join(["gcloud", "storage", "rsync", "--recursive", _RSYNC_SKIP_UNNAMEABLE, directory, prefix])
        upload = shell_join(
            ["find", directory, "-type", "f", "-name", "*#[0-9]*", "!", "-path", "*\n*", "!", "-path", "*\r*"]
            + ["-exec", "sh", "-c", _VERIFIED_UPLOAD, "sh", directory, prefix, "{}", "+"]
        )
        refuse = shell_join(
            ["find", directory, "(", "-path", "*\n*", "-o", "-path", "*\r*", ")", "-type", "f"]
            + ["-exec", "sh", "-c", _REFUSE_LINE_BREAK_NAMES, "sh", "{}", "+"]
        )
        return f'{rsync} && {{ {upload}; up=$?; {refuse} && [ "$up" -eq 0 ]; }}'

    def sync_in_command(self, remote_prefix: str, local_dir: str) -> list[str]:
        # `|| true` so a missing/empty prefix does not fail the init container.
        rsync = shell_join(["gsutil", "-m", "rsync", "-r", self._remote(remote_prefix), absolute_path(local_dir)])
        return ["/bin/sh", "-c", f"{rsync} || true"]

    def home_restore_shell(
        self, remote_prefix: str, local_dir: str, state_file: str, *, exclude: tuple[str, ...] = ()
    ) -> str:
        # gsutil rsync exits 1 for a missing prefix as well as a failure, so a failed rsync is
        # empty only when a listing says, without a denial, that the prefix matched no objects.
        rsync = shell_join(
            [
                "gsutil",
                "-m",
                "rsync",
                "-r",
                *_rsync_exclusion(exclude),
                self._remote(remote_prefix),
                absolute_path(local_dir),
            ]
        )
        listing = shell_join(["gsutil", "ls", self._remote(remote_prefix)])
        state = shell_word(state_file)
        return (
            f"if {rsync}; then S=complete; "
            f"else L=$({listing} 2>&1); "
            'case "$L" in *AccessDenied*|*403*|*401*|*Forbidden*|*Unauthorized*) S=failed;; '
            '*"matched no objects"*) S=empty;; *) S=failed;; esac; fi; '
            f'mkdir -p "$(dirname {state})" && echo "$S" > {state}'
        )

    def in_pod_listing_shell(self, prefix: str) -> str | None:
        # GCP lists a session's saved files from inside the Pod, with the Pod's own credentials
        # (moving the listing to the host broke output persistence on GCP once; see its regression test).
        return f"gsutil ls -l -r {shell_word(self._remote(prefix))}**"

    def in_pod_listing_result(self, output: str, *, exited_cleanly: bool) -> tuple[bool, list[dict]]:
        if exited_cleanly:
            return True, parse_gsutil_ls_output(output)
        return (True, []) if gsutil_listing_is_empty(output) else (False, [])

    def sync_out_command(self, local_dir: str, remote_prefix: str, *, exclude: tuple[str, ...] = ()) -> list[str]:
        # -e: symlinks are skipped, never followed out of the directory being saved (as on S3).
        rsync = shell_join(
            [
                "gsutil",
                "-m",
                "rsync",
                "-r",
                "-e",
                *_rsync_exclusion(exclude),
                absolute_path(local_dir),
                self._remote(remote_prefix),
            ]
        )
        return ["/bin/sh", "-c", rsync]

    def staging_image(self) -> str:
        # The Google Cloud SDK slim image ships gsutil + gcloud storage for stage in/out. Pinned and recorded in
        # docker/image-inputs.json; refreshed only by a reviewed change.
        return "google/cloud-sdk:594.0.1-slim@sha256:d4ae364d5c6c3167de01f9de269c7d1e105b67fcfe104c7ecf8d2acd81e14e7d"

    def pipeline_runtime_layer(self) -> str:
        # The Google Cloud CLI at the OS layer, from Google's signed apt repository (resolved at build
        # time; see docker/image-inputs.json limitations). It supplies `gcloud storage rsync/cp` and the
        # optional key activation; the Debian base supplies find, sh, curl, od, tr, sed and awk for the
        # literal-name upload fallback.
        return _PIPELINE_RUNTIME_LAYER

    def input_mount_spec(
        self, *, name: str, bucket: str, mount_path: str, key_prefix: str = ""
    ) -> tuple[dict, dict, dict]:
        # gcsfuse mounts the whole bucket read-only; key_prefix is unused on GCS
        # (the caller mounts at a sub-path). The annotation triggers GKE's
        # gcsfuse CSI sidecar injection.
        volume_mount = {"name": name, "mountPath": mount_path, "readOnly": True}
        volume = {
            "name": name,
            "csi": {
                "driver": "gcsfuse.csi.storage.gke.io",
                "readOnly": True,
                "volumeAttributes": {
                    "bucketName": bucket,
                    "mountOptions": "implicit-dirs,file-cache:max-size-mb:-1",
                    "gcsfuseLoggingSeverity": "warning",
                },
            },
        }
        return volume, volume_mount, {"gke-gcsfuse/volumes": "true"}

    def nextflow_scratch_directives(self, work_dir: str) -> list[str]:
        # Wave + Fusion mount the gs:// workDir as a local filesystem inside each
        # task pod so head and process pods can exchange .command.run scripts.
        return [
            f"workDir = '{work_dir}'",
            "wave.enabled = true",
            "fusion.enabled = true",
            "fusion.exportStorageCredentials = true",
        ]

    def image_storage_pip_packages(self) -> str:
        return "google-cloud-storage==3.11.0 gsutil==5.37"

    def cloud_build_copy_step(self, uri: str, dest: str) -> dict:
        return {
            "name": "gcr.io/cloud-builders/gsutil@sha256:042b68b3a7fdb7e1343639d2000931c556c745c2f0ec6896ea7fefc89d072e8b",
            "args": ["cp", uri, dest],
        }

    async def read_text(self, uri: str, *, encoding: str = "utf-8") -> str:
        return (await self.read_bytes(uri)).decode(encoding)

    async def read_bytes(self, uri: str) -> bytes:
        if self.is_local:
            return await asyncio.to_thread(self._local_fs().read_bytes, uri)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_read_bytes, uri, creds)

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
        return await asyncio.to_thread(self._gcs_read_prefix, uri, length, creds)

    async def write_text(self, uri: str, text: str, *, content_type: str = "text/plain") -> None:
        await self.write_bytes(uri, text.encode("utf-8"), content_type=content_type)

    async def write_bytes(self, uri: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().write_bytes, uri, data)
            return
        creds = await self._get_credentials()
        await storage_workers.run("storage write", self._gcs_write_bytes, uri, data, content_type, creds)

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
            "storage write", self._gcs_write_bytes_create_only, uri, data, content_type, creds, metadata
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
        source = forward_source(file_obj, size_bytes)
        if self.is_local:
            await asyncio.to_thread(self._local_fs().write_stream, uri, source, metadata)
            return
        creds = await self._get_credentials()
        await storage_workers.run(
            "storage upload", self._gcs_upload_file, uri, source, content_type, creds, metadata, size_bytes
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
            "storage upload", self._gcs_upload_filename, uri, local_path, content_type, creds, metadata
        )

    async def download_to_file(self, uri: str, file_obj: BinaryIO) -> None:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().stream_into, uri, file_obj)
            return
        creds = await self._get_credentials()
        await asyncio.to_thread(self._gcs_download_to_file, uri, file_obj, creds)

    async def download_to_filename(self, uri: str, local_path: str) -> None:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().download_to_filename, uri, local_path)
            return
        creds = await self._get_credentials()
        await asyncio.to_thread(self._gcs_download_to_filename, uri, local_path, creds)

    async def delete(self, uri: str) -> None:
        if self.is_local:
            # A symlink is removed itself, never its target.
            await asyncio.to_thread(self._local_fs().delete, uri)
            return
        creds = await self._get_credentials()
        await storage_workers.run("storage delete", self._gcs_delete, uri, creds)

    async def exists(self, uri: str) -> bool:
        if self.is_local:
            return await asyncio.to_thread(self._local_fs().exists, uri)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_exists, uri, creds)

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
        return await asyncio.to_thread(self._gcs_list_objects, uri_prefix, recursive, max_results, creds)

    async def list_object_versions(
        self, uri_prefix: str, *, page_token: str | None = None, page_size: int = VERSION_PAGE_SIZE
    ) -> ObjectVersionPage:
        if self.is_local:
            return await asyncio.to_thread(local_version_page, self._local_fs(), uri_prefix)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_list_object_versions, uri_prefix, page_token, page_size, creds)

    async def delete_object_versions(self, versions: list[ObjectVersion]) -> list[VersionDeleteResult]:
        if self.is_local:
            return await asyncio.to_thread(delete_local_versions, self._local_fs(), versions)
        creds = await self._get_credentials()
        return await storage_workers.run("storage version delete", self._gcs_delete_object_versions, versions, creds)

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
        await storage_workers.run("storage copy", self._gcs_copy, source_uri, dest_uri, creds)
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
            "storage copy", self._gcs_copy_create_only, source_uri, dest_uri, version, metadata, creds
        )

    async def delete_if_unchanged(self, identity: ObjectIdentity) -> bool:
        if self.is_local:
            return await storage_workers.run(
                "storage delete", self._local_fs().delete_if_unchanged, identity.uri, identity.version
            )
        creds = await self._get_credentials()
        return await storage_workers.run("storage delete", self._gcs_delete_if_unchanged, identity, creds)

    async def read_current(self, uri: str, *, max_bytes: int) -> CurrentObject:
        if self.is_local:
            data, version = await asyncio.to_thread(self._local_fs().read_current, uri, max_bytes)
            return CurrentObject(uri=uri, data=data, condition=version)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_read_current, uri, max_bytes, creds)

    async def delete_current(self, uri: str, condition: str) -> bool:
        if self.is_local:
            return await storage_workers.run("storage delete", self._local_fs().delete_current, uri, condition)
        creds = await self._get_credentials()
        return await storage_workers.run("storage delete", self._gcs_delete_current, uri, condition, creds)

    async def inspect_object(self, uri: str) -> ObjectObservation:
        if self.is_local:
            size, version, md = await asyncio.to_thread(self._local_fs().inspect, uri)
            return ObjectObservation(identity=ObjectIdentity(uri=uri, size_bytes=size, version=version), metadata=md)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_inspect_object, uri, creds)

    async def move(self, source_uri: str, dest_uri: str) -> str:
        if self.is_local:
            await asyncio.to_thread(self._local_fs().move, source_uri, dest_uri)
            return dest_uri
        creds = await self._get_credentials()
        await storage_workers.run("storage move", self._gcs_move, source_uri, dest_uri, creds)
        return dest_uri

    async def get_object_metadata(self, uri: str) -> ObjectMetadata:
        if self.is_local:
            fs = self._local_fs()
            size = await asyncio.to_thread(fs.size, uri)
            return ObjectMetadata(uri=uri, size_bytes=size, metadata=await asyncio.to_thread(fs.read_metadata, uri))
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_get_object_metadata, uri, creds)

    def normalized_read_error(self, exc: Exception, uri: str) -> Exception:
        from google.api_core import exceptions as gexc

        from app.adapters.models import StorageAccessDenied, StorageObjectNotFound, StorageUnavailable

        if isinstance(exc, gexc.NotFound):
            return StorageObjectNotFound(uri)
        if isinstance(exc, (gexc.Forbidden, gexc.Unauthorized, gexc.PermissionDenied)):
            return StorageAccessDenied(uri, type(exc).__name__)
        if isinstance(exc, gexc.GoogleAPICallError):
            return StorageUnavailable(uri, type(exc).__name__)
        return super().normalized_read_error(exc, uri)

    async def object_identity(self, uri: str) -> ObjectIdentity:
        if self.is_local:
            size, version = await asyncio.to_thread(self._local_fs().identity, uri)
            return ObjectIdentity(uri=uri, size_bytes=size, version=version)
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_object_identity, uri, creds)

    async def stream_md5(
        self, identity: ObjectIdentity, *, chunk_size: int = DIGEST_CHUNK_BYTES, on_progress=None
    ) -> ObjectDigest:
        if self.is_local:
            read, close = await asyncio.to_thread(self._local_fs().open_version, identity.uri, identity.version)
        else:
            creds = await self._get_credentials()
            read, close = self._gcs_generation_reader(identity, creds)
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
        from app.adapters.storage.relay import open_gcs_relay, open_local_relay

        if self.is_local:
            return await asyncio.to_thread(open_local_relay, self._local_fs(), uri, size, resume)
        return await open_gcs_relay(self, uri, size, resume)

    async def abandon_relay(self, uri: str, resume: dict) -> None:
        from app.adapters.storage.relay import abandon_gcs_relay, abandon_local_relay

        if self.is_local:
            await asyncio.to_thread(abandon_local_relay, self._local_fs(), resume)
            return
        await abandon_gcs_relay(resume)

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
            read, close = self._gcs_generation_reader(identity, creds, start=offset)
        return await ordered_range_sha256(read, close, uri=identity.uri, length=length)

    async def read_version(self, identity: ObjectIdentity, *, max_bytes: int) -> bytes:
        if identity.size_bytes > max_bytes:
            raise ValueError(f"{identity.uri} is larger than {max_bytes} bytes")
        if self.is_local:
            read, close = await asyncio.to_thread(self._local_fs().open_version, identity.uri, identity.version)
        else:
            creds = await self._get_credentials()
            read, close = self._gcs_generation_reader(identity, creds)
        return await asyncio.to_thread(read_exact, read, close, uri=identity.uri, expected_size=identity.size_bytes)

    async def soft_delete_retention_seconds(self, uri: str) -> int:
        if self.is_local:
            return 0
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_soft_delete_retention_seconds, uri, creds)

    async def get_bucket_info(self, uri: str) -> dict:
        if self.is_local:
            # The local filesystem store has no object versioning.
            return {"versioning_enabled": False}
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_get_bucket_info, uri, creds)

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
            return await asyncio.to_thread(self._gcs_inspect_container, bucket_name, creds)
        except Exception as exc:
            logger.warning("Bucket inspection did not complete (error_type=%s)", type(exc).__name__)
            return ContainerObservation(presence=ContainerPresence.UNAVAILABLE)

    async def generate_signed_url(
        self,
        uri: str,
        *,
        method: str = "GET",
        expiry_seconds: int = 3600,
        content_type: str | None = None,
    ) -> str:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_generate_signed_url, uri, method, expiry_seconds, content_type, creds)

    async def sign_version_read(self, identity: ObjectIdentity, *, expiry_seconds: int = 3600) -> str:
        from app.adapters.models import UnpinnableVersion

        if self.is_local and identity.version.startswith("local:"):
            # The local store's own version stamp, already compared with the object by the caller.
            return await self.generate_signed_url(identity.uri, method="GET", expiry_seconds=expiry_seconds)
        if not identity.version.startswith("generation:"):
            raise UnpinnableVersion("only a GCS generation can be pinned")
        generation = int(identity.version.split(":", 1)[1])
        if self.is_local:
            return await self.generate_signed_url(identity.uri, method="GET", expiry_seconds=expiry_seconds)
        creds = await self._get_credentials()

        def sign() -> str:
            bucket, key = self._parse_uri(identity.uri)
            blob = self._get_gcs_client(creds).bucket(bucket).blob(key, generation=generation)
            return blob.generate_signed_url(
                version="v4", expiration=expiry_seconds, method="GET", generation=generation
            )

        return await asyncio.to_thread(sign)

    async def sign_download(self, uri: str, *, max_ttl_seconds: int, min_ttl_seconds: int) -> SignedDownload:
        # A V4 link's lifetime is its own X-Goog-Expires, not the signing token's. The clock is
        # read before signing, so the advertised expiry is never later than the real one.
        issued = datetime.now(timezone.utc)
        url = await self.generate_signed_url(uri, method="GET", expiry_seconds=max_ttl_seconds)
        return SignedDownload(url=url, expires_at=issued + timedelta(seconds=max_ttl_seconds))

    async def create_resumable_upload_url(
        self,
        uri: str,
        *,
        content_type: str = "application/octet-stream",
        size_bytes: int | None = None,
        origin: str | None = None,
        create_only: bool = False,
    ) -> str:
        creds = await self._get_credentials()
        return await asyncio.to_thread(
            self._gcs_create_resumable_upload_url, uri, content_type, size_bytes, origin, creds, create_only
        )

    # -- Direct-upload sessions: GCS resumable sessions (11F/11G) --
    #
    # The session URL is a bearer credential: it is never logged. A status query is a PUT with
    # an empty body and ``Content-Range: bytes */*``; cancellation is a DELETE (answered 499).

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
        url = await self.create_resumable_upload_url(
            uri, content_type=content_type, size_bytes=size_bytes, origin=origin
        )
        return UploadSessionGrant(protocol="gcs_resumable", handle=url, url=url)

    async def finish_upload_session(self, uri: str, handle: str, parts: list[UploadedPart]) -> None:
        # A resumable session stores the object when its last byte arrives.
        return None

    async def inspect_upload_session(self, uri: str, handle: str) -> UploadSessionStatus:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_session_status, uri, handle, "PUT", creds)

    async def cancel_upload_session(self, uri: str, handle: str) -> UploadSessionStatus:
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_session_status, uri, handle, "DELETE", creds)

    def _gcs_session_request(self, method: str, url: str, headers: dict) -> tuple[int, dict]:
        import httpx

        response = httpx.request(method, url, headers=headers, timeout=30)
        return response.status_code, dict(response.headers)

    def _gcs_session_status(self, uri: str, handle: str, method: str, creds) -> UploadSessionStatus:
        headers = {"Content-Length": "0"}
        if method == "PUT":
            headers["Content-Range"] = "bytes */*"
        try:
            status, answer = self._gcs_session_request(method, handle, headers)
        except Exception as exc:
            logger.warning("Upload session %s did not answer (error_type=%s)", method.lower(), type(exc).__name__)
            return UploadSessionStatus(state=UploadSessionState.UNKNOWN)
        if status in (200, 201):
            return UploadSessionStatus(state=UploadSessionState.COMPLETED)
        if status == 308 and method == "PUT":
            received = 0
            match = re.match(r"bytes=0-(\d+)", answer.get("Range") or answer.get("range") or "")
            if match:
                received = int(match.group(1)) + 1
            return UploadSessionStatus(state=UploadSessionState.ACTIVE, received_bytes=received)
        if status in (404, 410, 499):
            # The session accepts nothing more. Its object may still have landed just before.
            try:
                stored = self._gcs_exists(uri, creds)
            except Exception as exc:
                logger.warning("Could not check an ended upload's object (error_type=%s)", type(exc).__name__)
                return UploadSessionStatus(state=UploadSessionState.UNKNOWN)
            return UploadSessionStatus(state=UploadSessionState.COMPLETED if stored else UploadSessionState.ENDED)
        logger.warning("Upload session %s answered %s", method.lower(), status)
        return UploadSessionStatus(state=UploadSessionState.UNKNOWN)

    # -- GCS-mode object-store helpers (run inside asyncio.to_thread) --

    def _gcs_read_bytes(self, uri: str, creds) -> bytes:
        from google.api_core.exceptions import NotFound

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        try:
            return blob.download_as_bytes()
        except NotFound as e:
            raise StorageObjectNotFound(uri) from e

    def _gcs_read_prefix(self, uri: str, length: int, creds) -> bytes:
        from google.api_core.exceptions import NotFound

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        try:
            # `end` is inclusive (length >= 1, checked by read_prefix), and an object
            # shorter than the range simply returns what it has.
            return blob.download_as_bytes(start=0, end=length - 1)
        except NotFound as e:
            raise StorageObjectNotFound(uri) from e

    def _gcs_write_bytes(self, uri: str, data: bytes, content_type: str, creds) -> None:
        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        blob.upload_from_string(data, content_type=content_type)

    def _gcs_write_bytes_create_only(
        self, uri: str, data: bytes, content_type: str, creds, metadata: dict[str, str] | None = None
    ) -> ObjectIdentity:
        """``ifGenerationMatch=0``: the service refuses the upload if any generation exists."""
        from google.api_core.exceptions import PreconditionFailed

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        blob.metadata = metadata  # custom metadata travels with the upload request itself
        try:
            blob.upload_from_string(data, content_type=content_type, if_generation_match=0)
        except PreconditionFailed as e:
            raise DestinationExists(uri) from e
        return ObjectIdentity(uri=uri, size_bytes=len(data), version=f"generation:{blob.generation}")

    def _gcs_upload_file(self, uri: str, file_obj, content_type, creds, metadata=None, size_bytes=None) -> None:
        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        blob.metadata = metadata  # custom metadata travels with the upload request itself
        seekable = _seekable(file_obj)
        if not seekable:
            # A forward-only stream: a resumable upload in bounded chunks, never rewound. (A GCS
            # resumable session expires on its own a week after it stops; nothing to record.)
            blob.chunk_size = STREAM_UPLOAD_CHUNK_BYTES
            if not isinstance(file_obj, ForwardStream):
                file_obj = ForwardStream(file_obj)
        # A forward-only stream's declared size is enforced by ForwardStream (overrun and short end
        # both raise before the session is finalized). Telling the SDK the size would make it stop at
        # that many bytes and finalize, without reading what follows.
        blob.upload_from_file(
            file_obj, content_type=content_type, rewind=seekable, size=size_bytes if seekable else None
        )

    def _gcs_upload_filename(self, uri: str, local_path: str, content_type, creds, metadata=None) -> None:
        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        blob.metadata = metadata
        blob.upload_from_filename(local_path, content_type=content_type)

    def _gcs_download_to_file(self, uri: str, file_obj, creds) -> None:
        from google.api_core.exceptions import NotFound

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        try:
            blob.download_to_file(file_obj)
        except NotFound as e:
            raise StorageObjectNotFound(uri) from e

    def _gcs_download_to_filename(self, uri: str, local_path: str, creds) -> None:
        from google.api_core.exceptions import NotFound

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
        try:
            blob.download_to_filename(local_path)
        except NotFound as e:
            raise StorageObjectNotFound(uri) from e

    def _gcs_delete(self, uri: str, creds) -> None:
        from google.api_core.exceptions import NotFound

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        try:
            blob.delete()
        except NotFound:
            pass  # idempotent

    def _gcs_exists(self, uri: str, creds) -> bool:
        bucket, key = self._parse_uri(uri)
        return self._get_gcs_client(creds).bucket(bucket).blob(key).exists()

    def _gcs_list_objects(self, uri_prefix: str, recursive: bool, max_results: int | None, creds) -> list[StoredObject]:
        bucket, key_prefix = self._parse_uri(uri_prefix)
        client = self._get_gcs_client(creds)
        kwargs: dict = {"prefix": key_prefix}
        if not recursive:
            kwargs["delimiter"] = "/"
        if max_results is not None:
            kwargs["max_results"] = max_results
        blobs = client.bucket(bucket).list_blobs(**kwargs)
        results: list[StoredObject] = []
        for blob in blobs:
            results.append(
                StoredObject(
                    filename=blob.name.split("/")[-1],
                    storage_uri=f"gs://{bucket}/{blob.name}",
                    size_bytes=blob.size,
                    md5_hash=blob.md5_hash,
                    # Listing-time metadata callers may need (e.g. age-based
                    # cleanup). Backend-specific, so kept in provider_details.
                    provider_details={
                        "time_created": blob.time_created,
                        "updated": blob.updated,
                        "generation": blob.generation,
                    },
                    uploaded_at=blob.time_created,
                )
            )
        return results

    def _gcs_list_object_versions(
        self, uri_prefix: str, page_token: str | None, page_size: int, creds
    ) -> ObjectVersionPage:
        """One page of live and noncurrent generations; a noncurrent one carries ``time_deleted``."""
        from google.cloud.storage.retry import DEFAULT_RETRY

        bucket, key_prefix = self._parse_uri(uri_prefix)
        listing = (
            self._get_gcs_client(creds)
            .bucket(bucket)
            .list_blobs(
                prefix=key_prefix,
                versions=True,
                page_token=page_token,
                page_size=min(page_size, VERSION_PAGE_SIZE),
                timeout=VERSION_LIST_TIMEOUT_SECONDS,
                retry=DEFAULT_RETRY.with_timeout(VERSION_LIST_RETRY_SECONDS),
            )
        )
        page = next(iter(listing.pages), None)
        blobs = list(page) if page is not None else []
        entries = [
            ObjectVersion(
                uri=f"gs://{bucket}/{blob.name}",
                version=f"generation:{blob.generation}",
                kind=ObjectVersionKind.OBJECT,
                size_bytes=blob.size,
                is_latest=getattr(blob, "time_deleted", None) is None,
            )
            for blob in blobs
        ]
        return ObjectVersionPage(versions=entries, next_page_token=listing.next_page_token or None)

    def _gcs_delete_object_versions(self, versions: list[ObjectVersion], creds) -> list[VersionDeleteResult]:
        """Each entry by its exact generation; NotFound is already gone, 403 (retention) is refused.

        GCS has no batch delete in this client: entries are deleted concurrently, each with an
        explicit per-attempt timeout and a bounded retry budget, so one slow or throttling call
        cannot hold the caller's tracked unit open for long.
        """
        from concurrent.futures import ThreadPoolExecutor

        from google.api_core.exceptions import Forbidden, NotFound
        from google.cloud.storage.retry import DEFAULT_RETRY

        client = self._get_gcs_client(creds)
        retry = DEFAULT_RETRY.with_timeout(VERSION_DELETE_RETRY_SECONDS)

        def delete_one(v: ObjectVersion) -> VersionDeleteResult:
            kind, _, value = v.version.partition(":")
            if kind != "generation" or not value.isdigit() or v.kind is not ObjectVersionKind.OBJECT:
                return VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.REFUSED, reason="not_a_version")
            bucket, key = self._parse_uri(v.uri)
            try:
                client.bucket(bucket).blob(key, generation=int(value)).delete(
                    timeout=VERSION_DELETE_TIMEOUT_SECONDS, retry=retry
                )
                return VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.DELETED)
            except NotFound:
                return VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.DELETED)
            except Forbidden:
                return VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.REFUSED, reason="Forbidden")
            except Exception as e:  # noqa: BLE001 - a failure whose effect is not known
                return VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.UNKNOWN, reason=type(e).__name__)

        if not versions:
            return []
        with ThreadPoolExecutor(max_workers=min(VERSION_DELETE_CONCURRENCY, len(versions))) as pool:
            return list(pool.map(delete_one, versions))

    def _gcs_copy(self, source_uri: str, dest_uri: str, creds) -> None:
        src_bucket_name, src_key = self._parse_uri(source_uri)
        dst_bucket_name, dst_key = self._parse_uri(dest_uri)
        client = self._get_gcs_client(creds)
        src_bucket = client.bucket(src_bucket_name)
        dst_bucket = client.bucket(dst_bucket_name)
        src_blob = src_bucket.blob(src_key)
        dst_bucket.copy_blob(src_blob, dst_bucket, dst_key)

    # A rewrite of a large object across locations or storage classes answers in several steps.
    _REWRITE_MAX_STEPS = 10_000

    @staticmethod
    def _generation_of(version: str | None, uri: str) -> int | None:
        if version is None:
            return None
        kind, _, value = version.partition(":")
        if kind != "generation" or not value.isdigit():
            raise ObjectChanged(uri)  # an identity of another backend never matches a GCS object
        return int(value)

    def _gcs_copy_create_only(
        self, source_uri: str, dest_uri: str, source_version: str | None, metadata, creds
    ) -> ObjectIdentity:
        """``Blob.rewrite`` with ``ifGenerationMatch=0`` and the source generation pinned, so the
        service refuses an occupied destination and a replaced source atomically. The destination's
        metadata and content headers are sent with the rewrite itself, never patched on after."""
        from google.api_core.exceptions import NotFound, PreconditionFailed

        src_bucket, src_key = self._parse_uri(source_uri)
        dst_bucket, dst_key = self._parse_uri(dest_uri)
        client = self._get_gcs_client(creds)
        source = client.bucket(src_bucket).blob(src_key)
        try:
            source.reload()
        except NotFound as e:
            if source_version is not None:
                raise ObjectChanged(source_uri) from e
            raise StorageObjectNotFound(source_uri) from e
        generation = self._generation_of(source_version, source_uri) or source.generation
        if source_version is not None and source.generation != generation:
            raise ObjectChanged(source_uri)
        dest = client.bucket(dst_bucket).blob(dst_key)
        dest.metadata = validate_object_metadata(owner_metadata(source.metadata, metadata))
        dest.content_type = source.content_type
        for attr in ("content_encoding", "content_disposition", "content_language", "cache_control"):
            value = getattr(source, attr, None)
            if isinstance(value, str):
                setattr(dest, attr, value)
        token = None
        try:
            for _ in range(self._REWRITE_MAX_STEPS):
                token, _done, _total = dest.rewrite(
                    source, token=token, if_generation_match=0, if_source_generation_match=generation
                )
                if token is None:
                    break
            else:
                raise RuntimeError("Storage copy did not finish")
        except PreconditionFailed as e:
            if client.bucket(dst_bucket).blob(dst_key).exists():
                raise DestinationExists(dest_uri) from e
            raise ObjectChanged(source_uri) from e
        except NotFound as e:
            raise ObjectChanged(source_uri) from e
        size = dest.size if dest.size is not None else source.size
        if source.size is not None and size != source.size:
            raise RuntimeError("Storage copy verification failed: size differs")
        # The name must still hold the generation this rewrite published, as on S3: a replacement
        # written in between is refused before the caller can retire its source.
        current = client.bucket(dst_bucket).blob(dst_key)
        try:
            current.reload()
        except NotFound as e:
            raise ObjectChanged(dest_uri) from e
        if current.generation != dest.generation:
            raise ObjectChanged(dest_uri)
        return ObjectIdentity(uri=dest_uri, size_bytes=size or 0, version=f"generation:{dest.generation}")

    def _gcs_delete_if_unchanged(self, identity: ObjectIdentity, creds) -> bool:
        from google.api_core.exceptions import NotFound, PreconditionFailed

        generation = self._generation_of(identity.version, identity.uri)
        bucket, key = self._parse_uri(identity.uri)
        try:
            self._get_gcs_client(creds).bucket(bucket).blob(key).delete(if_generation_match=generation)
        except NotFound:
            return False
        except PreconditionFailed as e:
            raise ObjectChanged(identity.uri) from e
        return True

    def _gcs_read_current(self, uri: str, max_bytes: int, creds) -> CurrentObject:
        """The live generation's metadata, then exactly that generation's bytes (``ifGenerationMatch``).

        A replacement between the two reads is read again, a bounded number of times.
        """
        from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        for _ in range(3):
            try:
                blob.reload(timeout=VERSION_LIST_TIMEOUT_SECONDS)
                if (blob.size or 0) > max_bytes:
                    raise ObjectTooLarge(uri)
                generation = blob.generation
                data = blob.download_as_bytes(if_generation_match=generation, timeout=VERSION_LIST_TIMEOUT_SECONDS)
            except NotFound as e:
                raise StorageObjectNotFound(uri) from e
            except Forbidden as e:
                raise StorageAccessDenied(uri, "Forbidden") from e
            except PreconditionFailed:
                continue
            if len(data) > max_bytes:
                raise ObjectTooLarge(uri)
            if blob.size is not None and len(data) != blob.size:
                raise IncompleteObjectRead(uri)
            return CurrentObject(uri=uri, data=data, condition=f"generation:{generation}")
        raise ObjectChanged(uri)

    def _gcs_delete_current(self, uri: str, condition: str, creds) -> bool:
        """Delete the live object (no generation targeted) with ``ifGenerationMatch``: on a versioned
        bucket it becomes noncurrent, so no older generation becomes live."""
        from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed

        kind, _, value = condition.partition(":")
        if kind != "generation" or not value.isdigit():
            raise ObjectChanged(uri)
        bucket, key = self._parse_uri(uri)
        try:
            self._get_gcs_client(creds).bucket(bucket).blob(key).delete(
                if_generation_match=int(value), timeout=VERSION_DELETE_TIMEOUT_SECONDS
            )
        except NotFound:
            return False
        except PreconditionFailed as e:
            raise ObjectChanged(uri) from e
        except Forbidden as e:
            raise StorageAccessDenied(uri, "Forbidden") from e
        except Exception as e:  # noqa: BLE001 - a transport or provider failure whose effect is not known
            raise StorageOutcomeUnknown(uri, type(e).__name__) from e
        return True

    def _gcs_inspect_object(self, uri: str, creds) -> ObjectObservation:
        """One metadata read: the generation, size, MD5 and custom metadata all describe one version."""
        from google.api_core.exceptions import Forbidden, NotFound

        from app.adapters.storage.digest import normalize_md5

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        try:
            blob.reload()
        except NotFound as e:
            raise StorageObjectNotFound(uri) from e
        except Forbidden as e:
            raise StorageAccessDenied(uri, "Forbidden") from e
        native = None
        if blob.md5_hash:
            try:
                native = normalize_md5(blob.md5_hash, allow_base64=True)
            except Exception:
                native = None
        identity = ObjectIdentity(
            uri=uri, size_bytes=blob.size or 0, version=f"generation:{blob.generation}", native_md5=native
        )
        return ObjectObservation(identity=identity, metadata=dict(blob.metadata or {}))

    def _gcs_move(self, source_uri: str, dest_uri: str, creds) -> None:
        # Fail-safe: copy, verify, then delete source (parity with the prior
        # GcsStorageService.move_file ordering).
        src_bucket_name, src_key = self._parse_uri(source_uri)
        dst_bucket_name, dst_key = self._parse_uri(dest_uri)
        client = self._get_gcs_client(creds)
        src_bucket = client.bucket(src_bucket_name)
        dst_bucket = client.bucket(dst_bucket_name)
        src_blob = src_bucket.blob(src_key)
        dst_bucket.copy_blob(src_blob, dst_bucket, dst_key)
        if not dst_bucket.blob(dst_key).exists():
            raise RuntimeError(f"Copy verification failed: {dest_uri} does not exist after copy")
        src_blob.delete()

    def _gcs_get_object_metadata(self, uri: str, creds) -> ObjectMetadata:
        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        if not blob.exists():
            raise StorageObjectNotFound(uri)
        blob.reload()
        return ObjectMetadata(
            uri=uri,
            size_bytes=blob.size,
            md5_hash=blob.md5_hash,
            content_type=blob.content_type,
            storage_class=blob.storage_class,
            updated=str(blob.updated) if blob.updated else None,
            metadata=dict(blob.metadata or {}),
        )

    def _gcs_object_identity(self, uri: str, creds) -> ObjectIdentity:
        from app.adapters.storage.digest import normalize_md5

        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        if not blob.exists():
            raise StorageObjectNotFound(uri)
        blob.reload()
        native = None
        # Composite objects carry no md5Hash; their CRC32C is not an MD5 and is never substituted.
        if blob.md5_hash:
            try:
                native = normalize_md5(blob.md5_hash, allow_base64=True)
            except Exception:
                native = None
        return ObjectIdentity(
            uri=uri, size_bytes=blob.size or 0, version=f"generation:{blob.generation}", native_md5=native
        )

    def _gcs_generation_reader(self, identity: ObjectIdentity, creds, *, start: int = 0):
        """Ordered ranged reads of exactly the identified generation (from ``start``); a replaced object is
        ObjectChanged."""
        from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed

        bucket, key = self._parse_uri(identity.uri)
        generation = int(identity.version.partition(":")[2])
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key, generation=generation)
        offset = start

        def read(n: int) -> bytes:
            nonlocal offset
            if offset >= identity.size_bytes:
                return b""
            end = min(offset + n, identity.size_bytes) - 1
            try:
                # raw_download: the stored bytes, never content the SDK decoded (a gzip
                # Content-Encoding would otherwise be decompressed, hashing the wrong bytes).
                chunk = blob.download_as_bytes(start=offset, end=end, checksum=None, raw_download=True)
            except (NotFound, PreconditionFailed) as e:
                raise ObjectChanged(identity.uri) from e
            except Forbidden as e:
                raise StorageAccessDenied(identity.uri, "Forbidden") from e
            if not chunk or len(chunk) > end - offset + 1:
                raise ObjectChanged(identity.uri)
            offset += len(chunk)
            return chunk

        return read, lambda: None

    def _gcs_generate_signed_url(self, uri: str, method: str, expiry_seconds: int, content_type, creds) -> str:
        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        kwargs: dict = {"version": "v4", "expiration": expiry_seconds, "method": method}
        if content_type is not None:
            kwargs["content_type"] = content_type
        return blob.generate_signed_url(**kwargs)

    def _gcs_soft_delete_retention_seconds(self, uri: str, creds) -> int:
        """The bucket's soft-delete retention; GCS applies 7 days to a bucket created without a policy."""
        from google.cloud.storage.retry import DEFAULT_RETRY

        bucket_name, _ = self._parse_uri(uri)
        bucket = self._get_gcs_client(creds).get_bucket(
            bucket_name,
            timeout=VERSION_LIST_TIMEOUT_SECONDS,
            retry=DEFAULT_RETRY.with_timeout(VERSION_LIST_RETRY_SECONDS),
        )
        policy = bucket.soft_delete_policy
        return int(policy.retention_duration_seconds or 0) if policy is not None else 0

    def _gcs_get_bucket_info(self, uri: str, creds) -> dict:
        bucket_name, _ = self._parse_uri(uri)
        bucket = self._get_gcs_client(creds).get_bucket(bucket_name)
        return {"versioning_enabled": bool(bucket.versioning_enabled)}

    def _gcs_inspect_container(self, bucket_name: str, creds) -> ContainerObservation:
        from google.api_core import exceptions as gexc

        try:
            bucket = self._get_gcs_client(creds).get_bucket(bucket_name)
        except gexc.NotFound:
            return ContainerObservation(presence=ContainerPresence.MISSING)
        except (gexc.Forbidden, gexc.Unauthorized):
            return ContainerObservation(presence=ContainerPresence.FORBIDDEN)
        except Exception as exc:
            logger.warning("Bucket inspection did not complete (error_type=%s)", type(exc).__name__)
            return ContainerObservation(presence=ContainerPresence.UNAVAILABLE)
        project_number = getattr(bucket, "project_number", None)
        return ContainerObservation(
            presence=ContainerPresence.PRESENT,
            owner=str(project_number) if project_number is not None else None,
            created_at=getattr(bucket, "time_created", None),
            labels=dict(getattr(bucket, "labels", None) or {}),
            limits=() if project_number is not None else ("owner",),
        )

    def _gcs_create_resumable_upload_url(
        self, uri: str, content_type, size_bytes, origin, creds, create_only: bool = False
    ) -> str:
        bucket, key = self._parse_uri(uri)
        blob = self._get_gcs_client(creds).bucket(bucket).blob(key)
        # create_only: the session can publish only where no object is (generation 0), never replace one.
        extra = {"if_generation_match": 0} if create_only else {}
        return blob.create_resumable_upload_session(content_type=content_type, size=size_bytes, origin=origin, **extra)

    # -- Local mode implementations --

    def _local_storage_metrics(self) -> dict:
        from app.config import settings

        total_monthly = settings.local_storage_cost_monthly
        # Distribute proportionally across buckets (raw ~55%, working ~27%, results ~18%)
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
                    "storage_class": "NEARLINE",
                    "cost_monthly_usd": 0.0,
                },
            ],
            "total_size_gb": 4.51,
            "total_cost_monthly_usd": total_monthly,
        }

    def _get_gcs_client(self, credentials=None):
        """Get a Google Cloud Storage client. Tests mock this method.

        ``credentials`` (resolved off the event loop via ``_get_credentials``)
        are injected when present so signing and authorized ops work; ADC is the
        fallback for unauthenticated environments.
        """
        from google.cloud import storage

        return storage.Client(credentials=credentials) if credentials else storage.Client()

    # -- GCS API implementations (production) --

    async def _read_storage_config(self) -> dict[str, str]:
        """Read storage_deployed + the per-store bucket-name keys.

        Self-contained (Phase 3): this replaces the read that previously lived
        in GcsStorageService, so the adapter no longer imports the service.
        """
        from app.database import async_session_factory
        from app.platform.platform_config_service import PlatformConfigService

        keys = ["storage_deployed", *[f"{s.value}_bucket_name" for s in _METRICS_STORES]]
        async with async_session_factory() as session:
            return await PlatformConfigService.get_many(session, keys)

    async def _gcs_storage_metrics(self) -> dict:
        """Compute live per-bucket metrics directly via the GCS client.

        The adapter is now the single owner of GCS object/bucket operations;
        bucket enumeration that previously lived in GcsStorageService moved
        here, reversing the adapter -> service layering inversion. Blocking SDK
        calls run off the event loop.
        """
        config = await self._read_storage_config()
        if config.get("storage_deployed", "false") != "true":
            raise ValidationError("Storage infrastructure has not been deployed yet")

        creds = await self._get_credentials()
        raw = await asyncio.to_thread(self._gcs_collect_bucket_metrics, config, creds)

        buckets: list[dict[str, object]] = []
        total_gb = 0.0
        total_cost = 0.0
        for name, size_bytes, object_count, storage_class in raw:
            size_gb = size_bytes / (1024**3)
            cost = round(size_gb * 0.026, 2)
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

    def _gcs_collect_bucket_metrics(self, config: dict, creds) -> list[tuple]:
        """Enumerate configured buckets and return (name, size_bytes, count, class)."""
        client = self._get_gcs_client(creds)
        out: list[tuple] = []
        for store in _METRICS_STORES:
            bucket_name = config.get(f"{store.value}_bucket_name", "")
            if not bucket_name or bucket_name == "null":
                continue
            bucket = client.get_bucket(bucket_name)
            blobs = list(client.list_blobs(bucket_name))
            total_size = sum(b.size or 0 for b in blobs)
            storage_class = bucket.storage_class or "STANDARD"
            out.append((bucket_name, total_size, len(blobs), storage_class))
        return out

    async def get_bucket_admin_metrics(self, bucket_name: str) -> BucketAdminMetrics:
        """Rich per-bucket admin metrics (size/lifecycle/versioning/created).

        Owns the bucket-level google-cloud-storage enumeration that previously
        lived in GcsStorageService.get_bucket_metrics (Phase 9 / Stage 3b). The
        blocking SDK walk runs off the event loop.
        """
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_bucket_admin_metrics, bucket_name, creds)

    async def delete_bucket(self, bucket_name: str) -> None:
        """Delete a bucket and all its contents (force=True). DESTRUCTIVE.

        Owns the whole-bucket delete that previously lived in
        OrphanedResourceService._cleanup_gcs_bucket (Phase 9 / Stage 3b.5).
        """
        creds = await self._get_credentials()
        await storage_workers.run("bucket delete", self._gcs_delete_bucket, bucket_name, creds)

    def _gcs_delete_bucket(self, bucket_name: str, creds) -> None:
        client = self._get_gcs_client(creds)
        client.bucket(bucket_name).delete(force=True)

    def _gcs_bucket_admin_metrics(self, bucket_name: str, creds) -> BucketAdminMetrics:
        client = self._get_gcs_client(creds)
        bucket = client.get_bucket(bucket_name)
        blobs = list(client.list_blobs(bucket_name))
        total_size = sum(b.size or 0 for b in blobs)
        return BucketAdminMetrics(
            size_bytes=total_size,
            object_count=len(blobs),
            storage_class=bucket.storage_class or "STANDARD",
            versioning_enabled=bool(bucket.versioning_enabled),
            lifecycle_summaries=self._summarize_lifecycle(bucket.lifecycle_rules or []),
            created_at=str(bucket.time_created) if bucket.time_created else None,
        )

    @staticmethod
    def _summarize_lifecycle(rules) -> list[str]:
        """Render GCS lifecycle rules into cloud-agnostic human summaries.

        The GCS-specific rule shape (action.type / condition.age) is parsed here
        so the service layer consumes neutral strings only.
        """
        summaries: list[str] = []
        for rule in rules:
            action = rule.get("action", {})
            condition = rule.get("condition", {})
            action_type = action.get("type", "")
            if action_type == "SetStorageClass":
                target = action.get("storageClass", "")
                age = condition.get("age", "?")
                summaries.append(f"Transition to {target} after {age} days")
            elif action_type == "Delete":
                age = condition.get("age", "?")
                summaries.append(f"Delete after {age} days")
        return summaries

    async def list_lifecycle_policies(self, prefix: str) -> list[dict]:
        """Project-level lifecycle enumeration for buckets matching ``prefix``.

        Owns the google-cloud-storage walk that previously lived in
        StorageService.get_lifecycle_policies (Phase 9 / Stage 3b). Off the loop.
        """
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_list_lifecycle_policies, prefix, creds)

    def _gcs_list_lifecycle_policies(self, prefix: str, creds) -> list[dict]:
        client = self._get_gcs_client(creds)
        policies: list[dict] = []
        for bucket in client.list_buckets(prefix=prefix):
            rules = [dict(rule) for rule in (bucket.lifecycle_rules or [])]
            policies.append(
                {
                    "bucket_name": bucket.name,
                    "rules": rules,
                    "enabled": len(rules) > 0,
                }
            )
        return policies

    async def query_bucket_stats(self, prefix: str) -> list[dict]:
        """Project-level per-bucket usage for buckets matching ``prefix``.

        Owns the google-cloud-storage walk that previously lived in
        StorageService._query_gcs_buckets (Phase 9 / Stage 3b). Off the loop.
        """
        creds = await self._get_credentials()
        return await asyncio.to_thread(self._gcs_query_bucket_stats, prefix, creds)

    def _gcs_query_bucket_stats(self, prefix: str, creds) -> list[dict]:
        client = self._get_gcs_client(creds)
        results: list[dict] = []
        for bucket in client.list_buckets(prefix=prefix):
            total_bytes = 0
            object_count = 0
            by_class: dict[str, int] = {}
            for blob in bucket.list_blobs():
                total_bytes += blob.size or 0
                object_count += 1
                sc = blob.storage_class or "STANDARD"
                by_class[sc] = by_class.get(sc, 0) + (blob.size or 0)
            results.append(
                {
                    "name": bucket.name,
                    "total_bytes": total_bytes,
                    "object_count": object_count,
                    "by_storage_class": by_class,
                }
            )
        return results
