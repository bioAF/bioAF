"""A test-owned Custom Pipeline that reads two selected Reference Datasets explicitly (step 08, stage 6).

bioAF does not mount or stage Reference Datasets for Custom Pipelines: the launch dialog's picker
supplies the string ``/data/references/<gcs_prefix>`` as a variable value, and that is all the Job
receives. This fixture proves consumption by pipeline code that reads the files itself:

1. ``bind`` turns a ``GET /api/references/{id}`` detail response (read with ``pipelines:view``)
   into the exact picker value and the exact authorized file list (storage URI, relative name,
   size, MD5). Only an active dataset in the installation's references bucket, every file under the
   dataset's own prefix (its operation component included), passes. Registered metadata is never
   taken as a grant beyond that.
2. ``reader_script`` is the workload: it refuses unless each variable equals its bound picker
   value exactly, copies each bound object with the storage adapter's own ``cli_copy_in`` into
   private scratch space, checks size and MD5 as read, and writes a deterministic summary under
   ``/outputs``. It never accepts a URI from a parameter.

Explicit reads prove consumption by this pipeline only; they are not automatic staging.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.platform.run_output_layout import uri_within
from app.platform.shell_args import ShellExpr, shell_word

SUMMARY = "/outputs/reference-consumption.tsv"
WRONG_SELECTION = 64
MISMATCH = 65


class BindingRefused(ValueError):
    """The detail response does not describe a readable, authorized fixture."""


@dataclass(frozen=True)
class BoundFile:
    storage_uri: str
    relative_name: str
    size_bytes: int
    md5: str


@dataclass(frozen=True)
class ReferenceBinding:
    dataset_id: int
    picker_value: str
    files: tuple[BoundFile, ...]


def bind(detail: dict, *, storage, references_bucket: str, category: str) -> ReferenceBinding:
    """The picker value and authorized files of one dataset, from its detail response.

    ``category`` is the variable's ``reference_category`` (``any`` accepts every category). The
    prefix must be exactly the one a transfer writes: ``<category>/<name>/<version>/<operation>/``
    with this dataset's own slugged name and version and a 32-hex operation token.
    """
    from app.services.reference_data_service import _slugify

    if detail.get("status") != "active":
        raise BindingRefused(f"dataset {detail.get('id')} is {detail.get('status')!r}, not active")
    if category != "any" and detail.get("category") != category:
        raise BindingRefused(f"dataset {detail.get('id')} is category {detail.get('category')!r}, not {category!r}")
    prefix = detail["gcs_prefix"]
    parts = prefix.split("/")
    if len(parts) != 5 or parts[4] != "":
        raise BindingRefused(f"prefix {prefix!r} has no operation component")
    expected = [detail["category"], _slugify(detail["name"]), _slugify(detail["version"])]
    if parts[:3] != expected:
        raise BindingRefused(f"prefix {prefix!r} is not this dataset's ({'/'.join(expected)}/...)")
    if not re.fullmatch(r"[0-9a-f]{32}", parts[3]):
        raise BindingRefused(f"prefix {prefix!r} does not end in a transfer operation token")
    directory = storage.build_uri(references_bucket, prefix)
    files = []
    for f in detail.get("files") or []:
        uri = f["storage_uri"]
        if not uri_within(storage, uri, directory):
            raise BindingRefused(f"{uri} is outside {directory}")
        relative = uri[len(directory.rstrip("/")) + 1 :]
        if relative != f["filename"]:
            raise BindingRefused(f"{uri} is recorded as {f['filename']!r}")
        if f.get("size_bytes") is None or not f.get("md5_checksum"):
            raise BindingRefused(f"{uri} has no recorded size and MD5")
        files.append(BoundFile(uri, relative, int(f["size_bytes"]), f["md5_checksum"]))
    if not files:
        raise BindingRefused(f"dataset {detail.get('id')} lists no files")
    return ReferenceBinding(
        detail["id"], f"/data/references/{prefix}", tuple(sorted(files, key=lambda b: b.relative_name))
    )


def param_env(variable: str) -> str:
    from app.services.custom_pipeline_service import PARAM_NAME_SANITIZER

    return f"PARAM_{PARAM_NAME_SANITIZER.sub('_', variable.upper())}"


def reader_script(storage, bindings: dict[str, ReferenceBinding]) -> str:
    """The workload: verify the selections, read every bound file, summarize what was read."""
    # No EXIT trap of its own: the entrypoint runs inside the Job wrapper's shell, whose EXIT trap saves
    # /outputs, and a second trap would replace it.
    from app.services.custom_pipeline_service import CustomPipelineService

    lines = ["set -eu", 'scratch="$(mktemp -d)"', "summary=$(mktemp)"]
    # The same guarded key activation the Job's own storage commands use: on GCS key mode the key file
    # is mounted and must be activated; otherwise (Workload Identity, IRSA) it is a no-op or absent.
    auth = CustomPipelineService._optional_auth(storage, "/secrets/gcp/key.json")
    if auth:
        lines.append(auth)
    for variable, binding in sorted(bindings.items()):
        env = param_env(variable)
        lines.append(
            f'[ "${{{env}:-}}" = {shell_word(binding.picker_value)} ] || '
            f"{{ echo {shell_word(f'bioAF fixture: {variable} is not the bound selection')} >&2; exit {WRONG_SELECTION}; }}"
        )
    for variable, binding in sorted(bindings.items()):
        for index, bound in enumerate(binding.files):
            check = shell_word(f"bioAF fixture: {bound.relative_name} does not match its recorded size and MD5")
            lines += [
                f'local_file="$scratch/{binding.dataset_id}-{index}"',
                storage.cli_copy_in(bound.storage_uri, ShellExpr('"$local_file"')),
                'size=$(wc -c < "$local_file" | tr -d " ")',
                'md5=$(md5sum "$local_file" | cut -d" " -f1)',
                'sha=$(sha256sum "$local_file" | cut -d" " -f1)',
                f'[ "$size" = {bound.size_bytes} ] && [ "$md5" = {shell_word(bound.md5)} ] || '
                f"{{ echo {check} >&2; exit {MISMATCH}; }}",
                f'printf "%s\\t%s\\t%s\\t%s\\t%s\\n" {shell_word(variable)} {shell_word(bound.relative_name)} '
                '"$size" "$md5" "$sha" >> "$summary"',
            ]
    lines += ["mkdir -p /outputs", f'LC_ALL=C sort "$summary" > {SUMMARY}', 'rm -rf "$summary" "$scratch"']
    return "\n".join(lines) + "\n"
