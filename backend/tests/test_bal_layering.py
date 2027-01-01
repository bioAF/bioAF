"""BAL import guardrail (BAL rework, Phase 0; AWS-readiness extensions).

The governing rule of the BioAF Adapter Layer: no module outside
``backend/app/adapters/`` may let a cloud concern escape the adapter seam, and no
module inside ``backend/app/adapters/`` may import from ``backend/app/services/``
(the layering inversion). ``install-gcp.sh`` is the one sanctioned exception and
lives outside ``backend/app``, so it is not scanned here.

A cloud concern escapes the seam in four ways, each with its own monotonically
shrinking allowlist (freeze today's set; fail the build on any NEW leak; fail on
a stale entry whose leak is already gone; pin the count so changes are reviewed):

1. Service SDK imports (``google.cloud`` / ``kubernetes`` / ``boto3``) -- the
   original guard; drains in Phase 9. See ``SDK_IMPORT_ALLOWLIST``.
2. Credential SDK imports (``google.auth`` / ``google.oauth2`` /
   ``google.api_core``) -- a tier the original AST scan missed entirely; drains
   with the backend-aware credential seam. See ``CREDENTIAL_SDK_ALLOWLIST``.
3. GCP CLI shell strings (``gsutil`` / ``gcloud``) -- string-built commands the
   AST scan is structurally blind to; the most dangerous leak because nothing
   caught it. See ``SHELL_CLI_ALLOWLIST``.
4. ``gs://`` scheme literals -- callers baking in the scheme instead of asking
   the adapter to mint URIs via ``resolve_uri``. See ``GS_URI_LITERAL_ALLOWLIST``.

Those four GCP tiers SHRINK toward 0 as the GCP leaks drain. The AWS-readiness
tiers at the bottom of this file do the inverse: they are seeded EMPTY and FROZEN
at 0 (multi-platform plan, Stage 0), so the first AWS leak in a non-adapter path
fails the build immediately, holding the AWS column to the GCP column's standard
from its first line of code. The escape routes mirror the GCP ones: boto3 /
botocore SDK imports (already covered by ``FORBIDDEN_SDK_PREFIXES`` above),
``s3://`` scheme literals (``S3_URI_LITERAL_ALLOWLIST``), and ``aws `` CLI shell
strings (``AWS_CLI_ALLOWLIST``).

Together these make "is bioAF AWS-ready?" a green/red CI signal instead of a
manual grep hunt, and stop new GCP assumptions taking root while AWS is built.

Detection for (1) and (2) is a static AST scan of import statements, not a runtime
import, so it catches imports at any nesting depth (module level, inside functions,
inside ``TYPE_CHECKING`` blocks). Dynamic, string-based imports
(``importlib.import_module("google.cloud.storage")``) are a known blind spot.
Detection for (3) and (4) is a substring scan of source text, so it is file-level
and deliberately broad (it also freezes mentions in comments/docstrings); a NEW
``gs://`` added to an already-allowlisted file is not caught until that file drains.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path

import pytest

# Top-level packages no non-adapter module may import. boto3/botocore are
# forbidden pre-emptively: there is no AWS code yet, so it costs nothing now and
# prevents the leak from ever taking root.
FORBIDDEN_SDK_PREFIXES = (
    "google.cloud",
    "kubernetes",
    "boto3",
    "botocore",
)

# Credential / auth SDK prefixes. These sit one tier apart from the service SDKs
# above: they are drained by the credential-seam workstream (generalize
# ``load_gcp_credentials`` into a backend-aware GCP-ADC-vs-AWS-role seam), not by
# the Phase 9 object-store / platform-service drain. They therefore get their own
# allowlist and pinned count below, while sharing this AST scanner via the
# ``prefixes`` argument. The original scanner was blind to these (they are not
# ``google.cloud.*``), so the GCP credential surface escaped the guard entirely.
CREDENTIAL_SDK_PREFIXES = (
    "google.auth",
    "google.oauth2",
    "google.api_core",
)


def _forbidden_sdk_imports_in_source(source: str, prefixes: tuple[str, ...] = FORBIDDEN_SDK_PREFIXES) -> set[str]:
    """Return the precise forbidden dotted paths imported by ``source``.

    ``prefixes`` selects which SDK tier to scan for (service SDKs by default,
    or ``CREDENTIAL_SDK_PREFIXES`` for the credential tier). Matching is identical
    either way:

    ``import google.cloud.storage`` -> ``{"google.cloud.storage"}``.
    ``from google.cloud import storage`` -> ``{"google.cloud.storage"}`` (the
    imported name is a submodule of the bare prefix, so it is appended).
    ``from kubernetes import client`` -> ``{"kubernetes.client"}``.
    ``from google.cloud.storage import Blob`` -> ``{"google.cloud.storage"}``
    (the module itself already extends past the prefix).
    """
    found: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden(alias.name, prefixes):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
            if not _is_forbidden(module, prefixes):
                continue
            if module in prefixes:
                # `from google.cloud import storage` / `from kubernetes import client`
                for alias in node.names:
                    found.add(f"{module}.{alias.name}")
            else:
                # `from google.cloud.storage import Blob` -- module is the leak.
                found.add(module)
    return found


def _is_forbidden(name: str, prefixes: tuple[str, ...] = FORBIDDEN_SDK_PREFIXES) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


# --- Detector unit tests (no real files; prove the scanner works) -----------


def test_synthetic_new_leak_is_detected():
    source = "import os\nfrom google.cloud import storage\n"
    assert _forbidden_sdk_imports_in_source(source) == {"google.cloud.storage"}


def test_detects_plain_import_form():
    assert _forbidden_sdk_imports_in_source("import google.cloud.storage") == {"google.cloud.storage"}


def test_detects_kubernetes_submodule_import():
    source = "from kubernetes import client, config\nimport kubernetes.stream\n"
    assert _forbidden_sdk_imports_in_source(source) == {
        "kubernetes.client",
        "kubernetes.config",
        "kubernetes.stream",
    }


def test_detects_deferred_import_inside_function():
    source = "def f():\n    from google.cloud import bigquery\n    return bigquery\n"
    assert _forbidden_sdk_imports_in_source(source) == {"google.cloud.bigquery"}


def test_detects_import_under_type_checking_block():
    source = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from google.cloud import compute_v1\n"
    assert _forbidden_sdk_imports_in_source(source) == {"google.cloud.compute_v1"}


def test_clean_source_has_no_leaks():
    source = "import os\nfrom app.services.foo import Bar\nimport googleapiclient\n"
    assert _forbidden_sdk_imports_in_source(source) == set()


# --- Tree scan: no SDK imports outside adapters ------------------------------

_BACKEND_APP = Path(__file__).resolve().parent.parent / "app"


def _iter_app_modules(*, exclude_adapters: bool):
    """Yield (posix-relative-path, source) for every module under app/.

    When ``exclude_adapters`` is true, modules under ``app/adapters/`` are
    skipped: adapters are the one place allowed to import SDKs.
    """
    for path in sorted(_BACKEND_APP.rglob("*.py")):
        rel = path.relative_to(_BACKEND_APP)
        if exclude_adapters and rel.parts and rel.parts[0] == "adapters":
            continue
        yield rel.as_posix(), path.read_text()


@functools.cache
def _findings_outside_adapters(detector, *args) -> frozenset[tuple[str, str]]:
    """(module, finding) for every finding ``detector`` reports in a module outside adapters/.

    Computed once per test process and shared by a guard and its stale-entry check: the app tree
    is read-only while the suite runs. Synthetic detector cases call the detectors directly."""
    return frozenset(
        (rel, item) for rel, source in _iter_app_modules(exclude_adapters=True) for item in detector(source, *args)
    )


@functools.cache
def _modules_outside_adapters_where(predicate) -> frozenset[str]:
    """Modules outside adapters/ for which ``predicate`` holds, computed once per test process."""
    return frozenset(rel for rel, source in _iter_app_modules(exclude_adapters=True) if predicate(source))


# Every cloud/k8s SDK import that exists today outside adapters/, as
# (module path relative to app/, forbidden dotted import). This set ONLY
# SHRINKS: each later phase drains the leaks it owns and deletes the matching
# entries. A new leak not listed here fails the build; an entry whose import is
# gone fails the build as stale (see the stale-entry test below).
# Phase 9 (Stage 3b) drained the last GCP cloud-SDK imports out of the service
# layer. Provenance of every former entry (the set is now EMPTY, frozen at 0; a
# new google.cloud/k8s SDK import outside adapters/ must route through an adapter,
# not get added here):
#   - gcs_storage.py / storage_service.py: bucket metrics + lifecycle/stat
#     enumeration -> adapters/storage/gcs.py (Stage 3b.2).
#   - gcp_config.py: the whole GCP account-validation routine (+ its 4 SDK
#     clients) relocated to adapters/validation/gcp.py (Stage 3b.3); the service
#     module is a re-export shim.
#   - stack_deployment.py container_v1: cluster status -> ComputeProvider.
#     get_cluster_detail (Stage 3b.4).
#   - orphaned_resource_service.py storage + container_v1: whole-bucket +
#     whole-cluster deletes -> StorageProvider.delete_bucket /
#     ComputeProvider.list_cluster_names/probe_cluster/delete_cluster (3b.5).
#   - reference_data_service.py: resumable-upload + blob helpers + the URL importer
#     used StorageProvider.native_upload_client (Stage 3b.1) until they moved onto typed
#     adapter operations (removed with dec-aws step 02, owner-approved 2026-12-04).
#   - GCE capacity probe -> adapters/work_nodes/gce_capacity.py (Phase 6);
#     iam_admin_v1 -> adapters/iam (Phase 9B); bigquery -> adapters/billing (9D).
SDK_IMPORT_ALLOWLIST: set[tuple[str, str]] = set()


def test_no_cloud_sdk_imports_outside_adapters():
    violations = _findings_outside_adapters(_forbidden_sdk_imports_in_source)

    new_leaks = sorted(violations - SDK_IMPORT_ALLOWLIST)
    assert not new_leaks, (
        "New cloud/k8s SDK import(s) outside backend/app/adapters/. Route through "
        "an adapter, or (if intentional and pending a later phase) add to "
        "SDK_IMPORT_ALLOWLIST:\n" + "\n".join(f"  {rel}: imports {sdk}" for rel, sdk in new_leaks)
    )


def test_sdk_allowlist_has_no_stale_entries():
    """Every allowlisted leak must still really leak.

    When a phase removes a leak it must also delete the allowlist entry. This
    forces the allowlist to shrink monotonically instead of accumulating dead
    exemptions.
    """
    actual = _findings_outside_adapters(_forbidden_sdk_imports_in_source)

    stale = sorted(SDK_IMPORT_ALLOWLIST - actual)
    assert not stale, (
        "Stale SDK_IMPORT_ALLOWLIST entr(ies): the leak is gone but the "
        "allowlist still exempts it. Delete these entries:\n" + "\n".join(f"  {rel}: {sdk}" for rel, sdk in stale)
    )


def test_sdk_allowlist_count_is_pinned():
    """Pin the leak count so any change to it is deliberate and reviewed.

    Decrement this as phases drain leaks; it must reach 0 by end of Phase 9.
    """
    assert len(SDK_IMPORT_ALLOWLIST) == 0


# --- Tree scan: no adapter imports services (the layering inversion) ---------

_ADAPTERS = _BACKEND_APP / "adapters"


def _service_imports_in_source(source: str) -> set[str]:
    """Return the ``app.services`` modules imported by ``source``.

    ``from app.services import x`` -> ``{"app.services.x"}``.
    ``from app.services.x import Y`` -> ``{"app.services.x"}``.
    ``import app.services.x`` -> ``{"app.services.x"}``.
    """
    found: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app.services" or alias.name.startswith("app.services."):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
            if module == "app.services":
                for alias in node.names:
                    found.add(f"app.services.{alias.name}")
            elif module.startswith("app.services."):
                found.add(module)
    return found


def _iter_adapter_modules():
    for path in sorted(_ADAPTERS.rglob("*.py")):
        yield path.relative_to(_BACKEND_APP).as_posix(), path.read_text()


# Every adapter -> service import that remains, as (adapter path relative to
# app/, imported app.services module). Phase 1 relocated config/credentials
# into app/platform/ and drained those entries. Phase 3 folded GcsStorageService's
# bucket metrics into storage/gcs.py, draining its entry. Phase 5 drained the
# last two (notebooks' session_persistence command builders + session_output_service
# gsutil parser, moved into the adapter package / app.pipeline). The inversion is
# now fully closed: adapters depend only on app.platform / app.pipeline leaves.
ADAPTER_SERVICE_IMPORT_ALLOWLIST: set[tuple[str, str]] = set()


def test_service_import_detector_matches_both_forms():
    source = (
        "from app.services import session_persistence\n"
        "from app.services.gcs_storage import GcsStorageService\n"
        "import app.services.foo\n"
        "from app.platform import cloud_provider\n"
    )
    assert _service_imports_in_source(source) == {
        "app.services.session_persistence",
        "app.services.gcs_storage",
        "app.services.foo",
    }


def test_service_import_detector_ignores_non_service_imports():
    source = "from app.platform import config\nfrom app.models import User\n"
    assert _service_imports_in_source(source) == set()


def test_no_adapter_imports_services():
    violations: set[tuple[str, str]] = set()
    for rel, source in _iter_adapter_modules():
        for svc in _service_imports_in_source(source):
            violations.add((rel, svc))

    new_inversions = sorted(violations - ADAPTER_SERVICE_IMPORT_ALLOWLIST)
    assert not new_inversions, (
        "Adapter(s) import from app.services (layering inversion). Depend on "
        "app.platform instead, or (pending Phase 1) add to "
        "ADAPTER_SERVICE_IMPORT_ALLOWLIST:\n" + "\n".join(f"  {rel}: imports {svc}" for rel, svc in new_inversions)
    )


def test_adapter_service_allowlist_has_no_stale_entries():
    actual: set[tuple[str, str]] = set()
    for rel, source in _iter_adapter_modules():
        for svc in _service_imports_in_source(source):
            actual.add((rel, svc))

    stale = sorted(ADAPTER_SERVICE_IMPORT_ALLOWLIST - actual)
    assert not stale, (
        "Stale ADAPTER_SERVICE_IMPORT_ALLOWLIST entr(ies): the inversion is "
        "gone but the allowlist still exempts it. Delete these entries:\n"
        + "\n".join(f"  {rel}: {svc}" for rel, svc in stale)
    )


def test_adapter_service_allowlist_count_is_pinned():
    """Pin the inversion count. Phase 1 drained config/credentials (11 -> 3);
    Phase 3 drained storage/gcs.py (3 -> 2); Phase 5 drained the last two (2 -> 0).
    The adapter->service inversion is now fully closed."""
    assert len(ADAPTER_SERVICE_IMPORT_ALLOWLIST) == 0


# --- Tree scan: the platform layer is leaf-ward (Phase 1) --------------------

_PLATFORM = _BACKEND_APP / "platform"


def _upward_imports_in_source(source: str) -> set[str]:
    """Return any app.services / app.adapters modules imported by ``source``.

    The platform layer sits beneath both services and adapters: it may import
    app.config, app.database, app.models and leaf helpers, but never reach up
    into app.services or app.adapters.
    """
    found: set[str] = set()
    tree = ast.parse(source)
    upward = ("app.services", "app.adapters")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if any(alias.name == u or alias.name.startswith(u + ".") for u in upward):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
            if module in upward:
                for alias in node.names:
                    found.add(f"{module}.{alias.name}")
            elif any(module.startswith(u + ".") for u in upward):
                found.add(module)
    return found


def test_platform_layer_has_no_upward_imports():
    """app/platform/ must not import app.services or app.adapters.

    This is what makes app.platform a layer adapters may depend on without
    creating a cycle. There is no allowlist: the platform layer is clean by
    construction from Phase 1 onward.
    """
    violations: list[str] = []
    if _PLATFORM.exists():
        for path in sorted(_PLATFORM.rglob("*.py")):
            rel = path.relative_to(_BACKEND_APP).as_posix()
            for mod in _upward_imports_in_source(path.read_text()):
                violations.append(f"  {rel}: imports {mod}")
    assert not violations, (
        "app/platform/ must not import app.services or app.adapters (it is a "
        "leaf-ward layer):\n" + "\n".join(sorted(violations))
    )


# --- Tree scan: no GCP credential SDK imports outside adapters ----------------
#
# A second SDK tier the original import guard missed. ``google.auth`` /
# ``google.oauth2`` / ``google.api_core`` are not ``google.cloud.*``, so every
# credential-resolution import outside adapters/ was invisible to the build.
# Same monotonically-shrinking allowlist contract as SDK_IMPORT_ALLOWLIST; this
# one drains when the backend-aware credential seam lands (GCP ADC / SA-key vs
# AWS role / keys), at which point GCP credential SDK use moves under adapters/.

CREDENTIAL_SDK_ALLOWLIST: set[tuple[str, str]] = set()


def test_credential_sdk_detector_finds_auth_imports():
    source = (
        "import google.auth as _ga\n"
        "from google.auth import impersonated_credentials\n"
        "import google.auth.transport.requests\n"
        "from google.oauth2 import service_account\n"
        "from google.api_core.exceptions import Forbidden\n"
    )
    assert _forbidden_sdk_imports_in_source(source, CREDENTIAL_SDK_PREFIXES) == {
        "google.auth",
        "google.auth.impersonated_credentials",
        "google.auth.transport.requests",
        "google.oauth2.service_account",
        "google.api_core.exceptions",
    }


def test_credential_detector_ignores_service_sdk_and_clean_imports():
    # The credential scan must not double-count google.cloud.* (owned by the
    # service-SDK guard) and must ignore unrelated third-party auth libraries.
    source = "from google.cloud import storage\nimport authlib\nimport os\n"
    assert _forbidden_sdk_imports_in_source(source, CREDENTIAL_SDK_PREFIXES) == set()


def test_no_credential_sdk_imports_outside_adapters():
    violations = _findings_outside_adapters(_forbidden_sdk_imports_in_source, CREDENTIAL_SDK_PREFIXES)

    new_leaks = sorted(violations - CREDENTIAL_SDK_ALLOWLIST)
    assert not new_leaks, (
        "New GCP credential SDK import(s) outside backend/app/adapters/. Route "
        "credential resolution through the credential seam, or (if pending the "
        "credential-seam workstream) add to CREDENTIAL_SDK_ALLOWLIST:\n"
        + "\n".join(f"  {rel}: imports {sdk}" for rel, sdk in new_leaks)
    )


def test_credential_sdk_allowlist_has_no_stale_entries():
    actual = _findings_outside_adapters(_forbidden_sdk_imports_in_source, CREDENTIAL_SDK_PREFIXES)

    stale = sorted(CREDENTIAL_SDK_ALLOWLIST - actual)
    assert not stale, (
        "Stale CREDENTIAL_SDK_ALLOWLIST entr(ies): the leak is gone but the "
        "allowlist still exempts it. Delete these entries:\n" + "\n".join(f"  {rel}: {sdk}" for rel, sdk in stale)
    )


def test_credential_sdk_allowlist_count_is_pinned():
    """Pin the credential-leak count so any change to it is deliberate and reviewed.

    Decrement this as the credential seam drains leaks; target 0 once all
    credential resolution is backend-aware and behind adapters/.
    """
    assert len(CREDENTIAL_SDK_ALLOWLIST) == 0


# --- Tree scan: no GCP CLI shell strings outside adapters --------------------
#
# Leak 2 in the AWS readiness audit, and the most dangerous because nothing
# caught it: the SDK guards are AST import scans and are structurally blind to
# `gsutil` / `gcloud` invocations built as plain strings (f-strings, argv lists,
# Dockerfile RUN lines). They shell out to the GCP CLIs and fail silently on a
# non-GCP install. Substring match is deliberately broad: it also freezes
# mentions in comments/docstrings, which is fine -- the contract is "freeze
# today's set, fail the build on any NEW file." Drains as callers move to
# adapter methods (or cloud_provider-selected commands).

SHELL_CLI_TOKENS = ("gsutil", "gcloud")

SHELL_CLI_ALLOWLIST: set[tuple[str, str]] = set()


def _shell_cli_tokens_in_source(source: str) -> set[str]:
    """Return the GCP CLI tokens (``gsutil`` / ``gcloud``) present in ``source``."""
    return {token for token in SHELL_CLI_TOKENS if token in source}


def test_shell_cli_detector_finds_command_strings():
    assert _shell_cli_tokens_in_source('cmd = "gsutil cp src dst"') == {"gsutil"}
    assert _shell_cli_tokens_in_source('run(f"gcloud storage cp {x} {y}")') == {"gcloud"}
    assert _shell_cli_tokens_in_source('argv = ["gcloud", "auth"]\nlog("gsutil")') == {"gcloud", "gsutil"}


def test_shell_cli_detector_ignores_non_gcp_shell():
    assert _shell_cli_tokens_in_source('subprocess.run(["aws", "s3", "cp", src, dst])') == set()


def test_no_gcp_cli_shell_strings_outside_adapters():
    violations = _findings_outside_adapters(_shell_cli_tokens_in_source)

    new_leaks = sorted(violations - SHELL_CLI_ALLOWLIST)
    assert not new_leaks, (
        "New GCP CLI shell string(s) outside backend/app/adapters/. Replace with "
        "an adapter method (or a cloud_provider-selected command), or (if pending "
        "the Leak-2 drain) add to SHELL_CLI_ALLOWLIST:\n"
        + "\n".join(f"  {rel}: builds {token}" for rel, token in new_leaks)
    )


def test_shell_cli_allowlist_has_no_stale_entries():
    actual = _findings_outside_adapters(_shell_cli_tokens_in_source)

    stale = sorted(SHELL_CLI_ALLOWLIST - actual)
    assert not stale, (
        "Stale SHELL_CLI_ALLOWLIST entr(ies): the shell string is gone but the "
        "allowlist still exempts it. Delete these entries:\n" + "\n".join(f"  {rel}: {token}" for rel, token in stale)
    )


def test_shell_cli_allowlist_count_is_pinned():
    """Pin the shell-string leak count; decrement as Leak 2 drains. Target 0."""
    assert len(SHELL_CLI_ALLOWLIST) == 0


# --- Tree scan: no gs:// literals outside adapters ---------------------------
#
# Leak 3. The storage adapter treats gs:// as an opaque scheme and exposes
# resolve_uri(store, key) to mint URIs; callers that bake the literal in defeat
# that and break on an S3 install. The adapter is the one place gs:// legitimately
# appears, so the scan excludes it. File-level granularity (same coarse contract
# as the SDK guards): a file stays allowlisted until ALL its gs:// literals are
# gone via resolve_uri(). Known limitation, accepted: a NEW gs:// added to an
# already-allowlisted file is not caught until that file is drained.

GS_URI_LITERAL_ALLOWLIST: set[str] = set()


def _uri_literal_in_source(source: str, scheme: str) -> bool:
    """True if ``source`` MINTS a ``scheme`` URI, as opposed to writing about one.

    A plain substring scan cannot tell the two apart, and bioAF's code spans both clouds, so it
    must: `pipeline_run_service` quotes `star_index: s3://ngi-igenomes/...` in a docstring because
    that is the literal string Nextflow's own params dump recorded when iGenomes hijacked a run.
    Explaining an AWS path is how a GCP-only reader learns why the guard exists; it is not a leak,
    and flagging it teaches people to delete the explanation rather than the coupling.

    So: parse, and look only at string values the program actually USES. Comments never reach the
    AST at all, and a bare string expression statement is documentation by construction (module,
    class, function and attribute docstrings alike), so both drop out. An f-string still fails,
    because its literal half is a real Constant: ``f"{scheme}{bucket}/{key}"`` mints a URI.

    Unparseable source falls back to the substring scan. A file this cannot read is a file this
    cannot vouch for, and the guard fails closed.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return scheme in source

    documentation = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }
    return any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and scheme in node.value
        and id(node) not in documentation
        for node in ast.walk(tree)
    )


def _gs_uri_in_source(source: str) -> bool:
    """True if ``source`` mints a hardcoded ``gs://`` URI."""
    return _uri_literal_in_source(source, "gs://")


def test_gs_uri_detector_matches_only_gcs_scheme():
    assert _gs_uri_in_source('uri = "gs://bucket/key"') is True
    assert _gs_uri_in_source('uri = "s3://bucket/key"') is False
    assert _gs_uri_in_source("path = '/local/gs/file'") is False


def test_no_gs_uri_literals_outside_adapters():
    violations = _modules_outside_adapters_where(_gs_uri_in_source)

    new_leaks = sorted(violations - GS_URI_LITERAL_ALLOWLIST)
    assert not new_leaks, (
        "New gs:// literal(s) outside backend/app/adapters/. Mint URIs via "
        "get_storage_adapter().resolve_uri(store, key) instead, or (if pending "
        "the Leak-3 drain) add to GS_URI_LITERAL_ALLOWLIST:\n" + "\n".join(f"  {rel}" for rel in new_leaks)
    )


def test_gs_uri_allowlist_has_no_stale_entries():
    actual = _modules_outside_adapters_where(_gs_uri_in_source)

    stale = sorted(GS_URI_LITERAL_ALLOWLIST - actual)
    assert not stale, (
        "Stale GS_URI_LITERAL_ALLOWLIST entr(ies): the file no longer contains a "
        "gs:// literal. Delete these entries:\n" + "\n".join(f"  {rel}" for rel in stale)
    )


def test_gs_uri_allowlist_count_is_pinned():
    """Pin the gs:// leak file count; decrement as Leak 3 drains. Target 0."""
    assert len(GS_URI_LITERAL_ALLOWLIST) == 0


# =============================================================================
# AWS-readiness guards (multi-platform plan, Stage 0): close the guard to AWS.
#
# The GCP tiers above shrink toward 0 as the GCP leaks drain. These AWS tiers do
# the inverse job: they are seeded EMPTY and FROZEN at 0, so the first AWS leak
# that lands in a non-adapter path (a stray ``s3://`` literal or ``aws`` CLI
# shell string) fails the build immediately. This holds the AWS column to the
# same "no cloud concern escapes the seam" standard as the GCP column from the
# very first line of AWS code, instead of letting leaks accumulate and then
# draining them later. boto3/botocore are already covered by the SDK guard
# (they live in FORBIDDEN_SDK_PREFIXES and are absent from SDK_IMPORT_ALLOWLIST,
# so any boto3 import outside adapters/ already fails as a new leak); the unit
# test below locks that behavior in so it cannot silently regress.
# =============================================================================


# --- AWS SDK imports: boto3 / botocore are forbidden pre-emptively -----------


def test_detects_boto3_and_botocore_imports():
    """The service-SDK scanner already forbids boto3/botocore (they are in
    FORBIDDEN_SDK_PREFIXES and not in SDK_IMPORT_ALLOWLIST). Lock that in: any
    boto3/botocore import outside adapters/ is caught by
    test_no_cloud_sdk_imports_outside_adapters exactly like google.cloud.*."""
    source = "import boto3\nfrom botocore.config import Config\nfrom boto3.session import Session\n"
    assert _forbidden_sdk_imports_in_source(source) == {
        "boto3",
        "botocore.config",
        "boto3.session",
    }


# --- Tree scan: no s3:// literals outside adapters ---------------------------
#
# The AWS analog of the gs:// guard (Leak 3). The S3 storage provider treats
# s3:// as an opaque scheme and mints URIs via build_uri/resolve_uri; any caller
# baking the literal in defeats that. Seeded EMPTY: there is no AWS storage code
# yet, so the correct frozen count is 0, and the first stray s3:// in the service
# layer fails the build. Same file-level substring contract as the gs:// guard.


S3_URI_LITERAL_ALLOWLIST: set[str] = set()


def _s3_uri_in_source(source: str) -> bool:
    """True if ``source`` mints a hardcoded ``s3://`` URI."""
    return _uri_literal_in_source(source, "s3://")


def test_s3_uri_detector_matches_only_s3_scheme():
    assert _s3_uri_in_source('uri = "s3://bucket/key"') is True
    assert _s3_uri_in_source('uri = "gs://bucket/key"') is False
    assert _s3_uri_in_source("path = '/local/s3/file'") is False


# --- Both guards read code, not prose ----------------------------------------
#
# bioAF runs on GCP and on AWS from one codebase, so a module explaining an S3 behaviour to a GCP
# reader, or a GCS behaviour to an AWS reader, is the codebase working as intended. The guard is
# about who MINTS a URI, and prose mints nothing.


@pytest.mark.parametrize("detector,scheme", [(_gs_uri_in_source, "gs"), (_s3_uri_in_source, "s3")])
def test_a_scheme_named_in_a_docstring_is_not_a_leak(detector, scheme):
    source = f'''
def why_igenomes_is_disabled():
    """Nextflow's params dump recorded `star_index: {scheme}://ngi-igenomes/igenomes/`."""
    return True
'''
    assert detector(source) is False


@pytest.mark.parametrize("detector,scheme", [(_gs_uri_in_source, "gs"), (_s3_uri_in_source, "s3")])
def test_a_scheme_named_in_a_comment_is_not_a_leak(detector, scheme):
    assert detector(f"# the adapter mints {scheme}://bucket/key for us\nvalue = 1\n") is False


@pytest.mark.parametrize("detector,scheme", [(_gs_uri_in_source, "gs"), (_s3_uri_in_source, "s3")])
def test_a_scheme_a_module_docstring_names_is_not_a_leak(detector, scheme):
    assert detector(f'"""Storage URIs look like {scheme}://bucket/key."""\n\nX = 1\n') is False


@pytest.mark.parametrize("detector,scheme", [(_gs_uri_in_source, "gs"), (_s3_uri_in_source, "s3")])
def test_an_f_string_that_mints_a_uri_is_still_a_leak(detector, scheme):
    """The half that matters is a real string constant, and the result is a real URI."""
    assert detector(f'uri = f"{scheme}://{{bucket}}/{{key}}"\n') is True


@pytest.mark.parametrize("detector,scheme", [(_gs_uri_in_source, "gs"), (_s3_uri_in_source, "s3")])
def test_a_scheme_in_an_argument_or_a_constant_is_still_a_leak(detector, scheme):
    assert detector(f'PREFIX = "{scheme}://bioaf-results"\n') is True
    assert detector(f'download("{scheme}://bucket/key")\n') is True


@pytest.mark.parametrize("detector,scheme", [(_gs_uri_in_source, "gs"), (_s3_uri_in_source, "s3")])
def test_source_this_cannot_parse_fails_closed(detector, scheme):
    """A file the guard cannot read is a file it cannot vouch for."""
    assert detector(f'def broken(:\n    uri = "{scheme}://bucket/key"\n') is True


def test_no_s3_uri_literals_outside_adapters():
    violations = _modules_outside_adapters_where(_s3_uri_in_source)

    new_leaks = sorted(violations - S3_URI_LITERAL_ALLOWLIST)
    assert not new_leaks, (
        "New s3:// literal(s) outside backend/app/adapters/. Mint URIs via "
        "get_storage_adapter().build_uri(bucket, key) (or resolve_uri) instead, "
        "so the scheme stays the storage adapter's concern:\n" + "\n".join(f"  {rel}" for rel in new_leaks)
    )


def test_s3_uri_allowlist_has_no_stale_entries():
    actual = _modules_outside_adapters_where(_s3_uri_in_source)

    stale = sorted(S3_URI_LITERAL_ALLOWLIST - actual)
    assert not stale, (
        "Stale S3_URI_LITERAL_ALLOWLIST entr(ies): the file no longer contains an "
        "s3:// literal. Delete these entries:\n" + "\n".join(f"  {rel}" for rel in stale)
    )


def test_s3_uri_allowlist_count_is_pinned():
    """Frozen at 0: AWS storage URIs must never be hardcoded outside adapters/."""
    assert len(S3_URI_LITERAL_ALLOWLIST) == 0


# --- Tree scan: no AWS CLI shell strings outside adapters --------------------
#
# The AWS analog of the gsutil/gcloud shell guard (Leak 2). Detection is a
# case-sensitive substring match for ``aws `` (the CLI binary followed by a
# subcommand, e.g. ``aws s3 cp ...`` / ``aws ec2 ...``), seeded EMPTY and frozen.
#
# It deliberately does NOT match the bare token ``aws`` / ``"aws"``: that is the
# legitimate ``cloud_provider`` config VALUE, used throughout the resolution
# policy (``POLICY["aws"]``, ``== "aws"``, dict subscripts), so matching it would
# be a perpetual false positive. The trailing space distinguishes a command
# invocation from a quoted config value (``"aws"`` has no following space).
# Case-sensitivity means prose should say "AWS" (uppercase), which is ignored.
# Known blind spot (accepted, mirroring the guard's other documented limits): the
# argv-list form ``["aws", ...]`` is indistinguishable from a ``POLICY["aws"]``
# subscript by substring, so it is not caught here; the boto3 SDK ban is the
# primary protection against AWS shell-outs, this is a secondary tripwire.


AWS_CLI_ALLOWLIST: set[str] = set()


def _aws_cli_in_source(source: str) -> bool:
    """True if ``source`` contains an ``aws <subcommand>`` CLI invocation."""
    return "aws " in source


def test_aws_cli_detector_finds_command_form():
    assert _aws_cli_in_source('cmd = f"aws s3 cp {src} {dst}"') is True
    assert _aws_cli_in_source("RUN aws ecr get-login-password") is True


def test_aws_cli_detector_ignores_config_value_and_sdk_and_prose():
    # The cloud_provider config value and policy subscripts must not match.
    assert _aws_cli_in_source('cloud_provider = "aws"') is False
    assert _aws_cli_in_source('backend = POLICY["aws"]["store"]') is False
    assert _aws_cli_in_source('if provider == "aws":') is False
    # boto3 SDK usage is the SDK guard's job, not this one.
    assert _aws_cli_in_source('client = boto3.client("s3")') is False
    # Prose written as "AWS" (uppercase) is ignored (case-sensitive scan).
    assert _aws_cli_in_source("# AWS-readiness: route through the adapter") is False


def test_no_aws_cli_shell_strings_outside_adapters():
    violations = _modules_outside_adapters_where(_aws_cli_in_source)

    new_leaks = sorted(violations - AWS_CLI_ALLOWLIST)
    assert not new_leaks, (
        "New AWS CLI shell string(s) outside backend/app/adapters/. Replace with "
        "an adapter method (or a cloud_provider-selected command), not a raw "
        "`aws ...` invocation in the service layer:\n" + "\n".join(f"  {rel}" for rel in new_leaks)
    )


def test_aws_cli_allowlist_has_no_stale_entries():
    actual = _modules_outside_adapters_where(_aws_cli_in_source)

    stale = sorted(AWS_CLI_ALLOWLIST - actual)
    assert not stale, (
        "Stale AWS_CLI_ALLOWLIST entr(ies): the file no longer contains an `aws ` "
        "CLI string. Delete these entries:\n" + "\n".join(f"  {rel}" for rel in stale)
    )


def test_aws_cli_allowlist_count_is_pinned():
    """Frozen at 0: AWS CLI calls must go through an adapter, never the service layer."""
    assert len(AWS_CLI_ALLOWLIST) == 0


# -- Provider implementations stay behind the BAL contract (ADR-065) --------------------------------------
#
# Services decide through the provider interface and the normalized models; they never import a concrete
# provider implementation (``app/adapters/<kind>/<provider>.py``). Review of 7cb40c8d finding 6.

_PROVIDER_MODULES = frozenset({"kubernetes", "gcs", "s3", "ec2", "gce", "local"})


def _provider_implementation_imports(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        for name in names:
            parts = name.split(".")
            if len(parts) == 4 and parts[:2] == ["app", "adapters"] and parts[3] in _PROVIDER_MODULES:
                found.add(name)
    return found


def test_provider_implementation_detector_matches_concrete_modules_only():
    assert _provider_implementation_imports("from app.adapters.cellxgene.kubernetes import x") == {
        "app.adapters.cellxgene.kubernetes"
    }
    assert _provider_implementation_imports("def f():\n    import app.adapters.storage.gcs\n") == {
        "app.adapters.storage.gcs"
    }
    assert _provider_implementation_imports("from app.adapters.models import ViewerWorkload") == set()
    assert _provider_implementation_imports("from app.adapters.kubernetes.connection import k8s_call") == set()


def test_no_service_imports_a_provider_implementation():
    leaks = {}
    for path in sorted((_BACKEND_APP / "services").rglob("*.py")):
        found = _provider_implementation_imports(path.read_text())
        if found:
            leaks[str(path.relative_to(_BACKEND_APP))] = sorted(found)
    assert leaks == {}


# -- Provider-independent decision owners (ADR-065; step 11 addendum) -----------------------------------------
#
# Every owner in the step 11 decision map (build, machine choice, deployment and VM, launch lifecycle, contact,
# session state, outputs) decides on normalized evidence the adapters supply, never on which provider recorded
# it: no comparison against a cloud or backend name. The names are the policy's own (every cloud and every
# backend ``cloud_provider.POLICY`` knows, so a new provider is covered the day it is added), and the owners are
# matched by pattern (a new owner module is covered the day it is added).

_DECISION_OWNER_PATTERNS = (
    "app/platform/work_node_*.py",
    "app/services/work_node_*.py",
    "app/services/session_credential_service.py",
    "app/services/session_output_service.py",
    "app/services/backend_sync_route.py",
    "app/services/machine_types.py",
    "app/services/cluster_catalog.py",
    "app/services/environment_build_service.py",
    "app/services/environment_service.py",
    "app/services/image_build_platform.py",
    "app/api/work_nodes.py",
    "app/api/environments.py",
)


def _provider_names() -> frozenset[str]:
    from app.platform.cloud_provider import POLICY

    return frozenset(POLICY) | frozenset(backend for seams in POLICY.values() for backend in seams.values())


def _decision_owner_files() -> list:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    return sorted({path for pattern in _DECISION_OWNER_PATTERNS for path in root.glob(pattern)})


# The only provider names a decision owner may carry: catalog data, never a selection. Each entry is a file, the
# constructor call and its keyword whose constant value is the record's own provider tag; any other occurrence in
# that file (a comparison, a mapping key, a default, an argument) fails like it would anywhere else.
#   cluster_catalog: the step 06 cluster catalogs are records tagged with their cloud; which one applies is chosen
#   from the tag and the policy's default, never by naming a provider.
DECISION_OWNER_PROVIDER_DATA: dict[str, tuple[str, str]] = {
    "app/services/cluster_catalog.py": ("ClusterCatalog", "provider"),
}


def _provider_names_in(source: str, names=None, *, data: tuple[str, str] | None = None) -> list[int]:
    """Lines where ``source`` names a provider in code, in any form: a comparison, a mapping key or value, an
    argument, a constant. Docstrings are prose and do not count; with ``data`` (a constructor and keyword), neither
    does a constant that is exactly that keyword's value in a call to that constructor."""
    import ast

    names = _provider_names() if names is None else names
    tree = ast.parse(source)
    skipped = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    if data is not None:
        constructor, keyword = data
        skipped |= {
            id(kw.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == constructor
            for kw in node.keywords
            if kw.arg == keyword and isinstance(kw.value, ast.Constant)
        }
    return sorted(
        {
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value in names and id(node) not in skipped
        }
    )


def test_the_provider_names_are_the_policys_own():
    names = _provider_names()
    assert {"gcp", "aws", "gce", "ec2", "gcs", "s3", "cloud_build", "codebuild"} <= names


def test_the_provider_name_detector_is_independent_of_syntax():
    assert _provider_names_in('if provider == "gce":\n    pass\n') == [1]
    assert _provider_names_in('ok = "ec2" != backend\n') == [1]
    assert _provider_names_in('ok = provider in ("codebuild", "other")\n') == [1]
    assert _provider_names_in('ROUTES = {"aws": a, "gcp": b}\n') == [1]  # dispatch through a mapping
    assert _provider_names_in('x = catalog_for("aws")\n') == [1]  # an argument
    assert _provider_names_in('KIND = "gce"\n') == [1]  # a constant
    assert _provider_names_in('def f():\n    """gce and ec2 differ."""\n    return field\n') == []
    data = ("ClusterCatalog", "provider")
    assert _provider_names_in('A = ClusterCatalog(provider="aws", x=1)\n', data=data) == []  # the record's own tag
    # Anything else in an exempt file still counts: a selection by name, a default, a mapping key, another keyword.
    assert _provider_names_in('A = ClusterCatalog(provider="aws")\nB = {"aws": A}\n', data=data) == [2]
    assert _provider_names_in('def f(p):\n    return C.get(p or "gcp")\n', data=data) == [2]
    assert _provider_names_in('if p == "aws":\n    pass\n', data=data) == [1]
    assert _provider_names_in('A = ClusterCatalog(kind="aws")\n', data=data) == [1]
    assert _provider_names_in('A = Other(provider="aws")\n', data=data) == [1]


def test_the_decision_map_is_scanned_in_full():
    names = {path.name for path in _decision_owner_files()}
    for owner in (
        "work_node_inventory.py",
        "work_node_lifecycle.py",
        "work_node_service.py",
        "machine_types.py",
        "environment_build_service.py",
        "backend_sync_route.py",
        "image_build_platform.py",
        "work_node_images.py",
    ):
        assert owner in names


def test_no_decision_owner_names_a_provider():
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    found = {
        rel: lines
        for path in _decision_owner_files()
        if (
            lines := _provider_names_in(
                path.read_text(), data=DECISION_OWNER_PROVIDER_DATA.get(rel := str(path.relative_to(root)))
            )
        )
    }
    assert not found, f"a decision owner names a provider (move the mechanics behind the BAL): {found}"


def test_the_catalog_data_exemption_is_exactly_one_tag_per_cloud():
    """The exemption carries data only: each cloud's record is tagged once, and the file is a decision owner."""
    import ast

    from app.platform.cloud_provider import POLICY

    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    assert set(DECISION_OWNER_PROVIDER_DATA) == {"app/services/cluster_catalog.py"}
    owners = {str(p.relative_to(root)) for p in _decision_owner_files()}
    for rel, (constructor, keyword) in DECISION_OWNER_PROVIDER_DATA.items():
        assert rel in owners
        tags = [
            kw.value.value
            for node in ast.walk(ast.parse((root / rel).read_text()))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == constructor
            for kw in node.keywords
            if kw.arg == keyword and isinstance(kw.value, ast.Constant)
        ]
        assert sorted(str(t) for t in tags) == sorted(POLICY), tags


@pytest.mark.parametrize("adapter", ["gce", "ec2"])
def test_no_work_node_adapter_decides_a_launch_outcome(adapter):
    """Providers collect facts only: the launch outcome is the shared verdict's (``settle_launch`` is the BAL's own
    template over ``launch_facts`` and ``work_node_evidence.launch_verdict``), never a provider's override."""
    from app.adapters.base import WorkNodeProvider
    from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
    from app.adapters.work_nodes.gce import GCEWorkNodeProvider

    impl = {"gce": GCEWorkNodeProvider, "ec2": Ec2WorkNodeProvider}[adapter]
    assert impl.settle_launch is WorkNodeProvider.settle_launch


@pytest.mark.parametrize("method", ["send_request", "launch_facts"])
@pytest.mark.parametrize("adapter", ["gce", "ec2"])
def test_both_work_node_adapters_implement_the_declared_launch_evidence_contract(adapter, method):
    """Rule 1: the BAL declares the typed launch evidence contract (typed requests in, a reporting callback, typed
    outcomes out) and both production adapters implement exactly that signature, names, kinds, defaults and
    annotations alike."""
    import inspect

    from app.adapters.base import WorkNodeProvider
    from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
    from app.adapters.work_nodes.gce import GCEWorkNodeProvider

    impl = {"gce": GCEWorkNodeProvider, "ec2": Ec2WorkNodeProvider}[adapter]
    declared = inspect.signature(getattr(WorkNodeProvider, method))
    implemented = inspect.signature(getattr(impl, method))
    assert getattr(impl, method) is not getattr(WorkNodeProvider, method), "implemented, not inherited"

    def shape(sig):
        return [(p.name, p.kind, p.default, str(p.annotation).replace("'", "")) for p in sig.parameters.values()], str(
            sig.return_annotation
        ).replace("'", "")

    assert shape(implemented) == shape(declared)


# --- step 12: the shared logging decision owners ----------------------------------------------
#
# The same rule for direct log delivery, in-cluster component reconciliation and the System Logs read: shared
# code decides on typed facts the BAL supplies, never on a provider name. Whole modules that are only decision
# owners are listed by path; in mixed modules the named functions (and the shared helpers they own) are scanned.

_LOGGING_DECISION_MODULES = (
    "app/logging_config.py",
    "app/services/cluster_components.py",
    "app/adapters/compute/retained_logs.py",
    "app/adapters/observability/base.py",
)
_LOGGING_DECISION_FUNCTIONS: dict[str, tuple[str, ...]] = {
    "app/startup.py": ("cloud_logging", "_close_log_sink"),
    "app/services/infra_update_service.py": ("run_update_check",),
    "app/services/pipeline_monitor_service.py": ("logs_for_run", "_get_custom_run_logs", "_safe_pod_logs"),
    "app/api/pipeline_runs.py": ("get_run_logs", "get_process_logs"),
    "app/adapters/compute/kubernetes.py": (
        "_k8s_get_job_logs",
        "_cloud_logging",
        "_read_cloud_logging",
        "_bind_retained",
        "_read_bound",
        "_retained_log_source",
        "reconcile_cluster_components",
        "_ensure_autoscaler_if_aws",
    ),
}


def _function_sources(source: str, names: tuple[str, ...]) -> dict[str, str]:
    import ast

    tree = ast.parse(source)
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            found[node.name] = ast.get_source_segment(source, node) or ""
    return found


def test_every_named_logging_owner_exists():
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    for rel in _LOGGING_DECISION_MODULES:
        assert (root / rel).is_file(), rel
    for rel, names in _LOGGING_DECISION_FUNCTIONS.items():
        found = _function_sources((root / rel).read_text(), names)
        assert set(found) == set(names), f"{rel}: missing {set(names) - set(found)}"


def test_the_function_scan_catches_a_provider_branch_in_a_named_owner():
    """The detector control: a provider comparison inside a scanned function is found, one outside it is not."""
    import textwrap

    source = textwrap.dedent(
        '''
        def owner(cloud):
            """Decides."""
            if cloud == "aws":
                return 1

        def elsewhere(cloud):
            return cloud == "gcp"
        '''
    )
    sources = _function_sources(source, ("owner",))
    assert _provider_names_in(textwrap.dedent(sources["owner"])) == [3]
    assert set(sources) == {"owner"}


def test_no_shared_logging_owner_names_a_provider():
    import textwrap

    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    found: dict[str, list[int]] = {}
    for rel in _LOGGING_DECISION_MODULES:
        if lines := _provider_names_in((root / rel).read_text()):
            found[rel] = lines
    for rel, names in _LOGGING_DECISION_FUNCTIONS.items():
        for name, segment in _function_sources((root / rel).read_text(), names).items():
            if lines := _provider_names_in(textwrap.dedent(segment)):
                found[f"{rel}:{name}"] = lines
    assert not found, f"a shared logging owner names a provider (move the mechanics behind the BAL): {found}"


@pytest.mark.asyncio
async def test_live_and_retained_reads_share_one_immutable_settings_snapshot(monkeypatch):
    """Review round 6, finding 5: a diagnostic read loads the settings once, before any client, and the retained
    fallback reads that snapshot (read-only) even when the loaded settings are replaced during the live lookup."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.adapters.compute import kubernetes as k8s
    from tests.support.bound_cluster import bind, with_identity

    provider = k8s.KubernetesComputeProvider()
    provider._cluster_config = with_identity(
        {"gcp_project_id": "project-a", "gke_cluster_name": "a", "gke_cluster_location": "us-west1-a"}
    )
    loads = []

    async def fresh():
        loads.append(dict(provider._cluster_config))
        return True

    async def head(*_args, **_kwargs):
        # A reload during the live lookup replaces the loaded settings with another project.
        provider._cluster_config = dict(provider._cluster_config, gcp_project_id="project-b")
        return None

    monkeypatch.setattr("app.platform.cloud_provider.backend_for", lambda seam: "gke")
    monkeypatch.setattr(provider, "_fresh_settings", fresh)
    monkeypatch.setattr(
        provider, "_acquire", AsyncMock(return_value=bind(provider, SimpleNamespace(), provider._cluster_config))
    )
    monkeypatch.setattr(provider, "_head_pod", head)
    monkeypatch.setattr(provider, "_read_saved_log", AsyncMock(return_value="saved"))
    bindings = []
    bind_retained = provider._bind_retained

    def spy(launch, config):
        bindings.append(bind_retained(launch, config))
        return bindings[-1]

    monkeypatch.setattr(provider, "_bind_retained", spy)
    source = provider._retained_log_source()
    destinations = []

    def entries(config, scope, *args, **kwargs):
        destinations.append(scope.destination)
        return iter(())

    monkeypatch.setattr(source, "prepare", AsyncMock(return_value=None))
    monkeypatch.setattr(source, "entries", entries)
    assert await provider._k8s_get_job_logs("head", run_id=5, job_uid="job-uid") == "saved"
    assert len(loads) == 1 and destinations == ["project-a"]
    from typing import Any

    config: Any = bindings[0].config  # read-only at run time; typed loosely to prove it refuses the write
    with pytest.raises(TypeError):
        config["gcp_project_id"] = "project-c"


def test_a_retained_read_binds_its_source_configuration_and_scope_in_one_place():
    """Review round 2, finding 2: only ``_bind_retained`` reads the installation's configuration or selects the
    source; acquisition and the worker use the binding, and the sources take their destination from the scope."""
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    adapter = (root / "app/adapters/compute/kubernetes.py").read_text()
    readers = _function_sources(adapter, ("_cloud_logging", "_read_bound", "_bind_retained"))
    for name in ("_cloud_logging", "_read_bound"):
        assert "_cluster_config" not in readers[name], name
        assert "_retained_log_source" not in readers[name], name
        assert "scope(" not in readers[name], name
    # Owner-approved change (review round 6, finding 5): ``_bind_retained`` no longer looks the configuration up; it
    # binds the diagnostic operation's one snapshot (proved by behavior in the test below), and selects the scope.
    assert "scope(" in readers["_bind_retained"]
    for rel in ("app/adapters/compute/retained_logs_eks.py", "app/adapters/compute/retained_logs_gke.py"):
        entries = _function_sources((root / rel).read_text(), ("entries",))["entries"]
        assert "scope.destination" in entries, rel
        assert "log_group_name" not in entries and "gcp_project_id" not in entries, rel
