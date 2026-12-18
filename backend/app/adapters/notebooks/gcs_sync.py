"""gsutil ls output parsing for the K8s notebook adapter.

Parses the ``gsutil ls -l -r`` listing of a session's outputs at teardown. Lives
in the adapter package (not in ``app.services``) so the notebook adapter does not
invert the BAL layering rule by importing a service (BAL rework, Phase 5).

The directory-sync command builders that used to live here moved to the storage
backend's CopyStager seam (``StorageProvider.sync_in_command`` /
``sync_out_command``), so the notebook adapter names no cloud CLI (Stage 4d.4).
The ``gsutil ls`` exec + this parser are the remaining GCS-coupled teardown
island (their S3 ``aws s3 ls`` shape is a Stage 6e follow-up).
"""

from __future__ import annotations

import re

# Output files to skip when registering a session's results.
_EXCLUDED_FILENAMES = {
    ".bash_history",
    ".Rhistory",
    ".bash_logout",
    ".bashrc",
    ".profile",
    ".gitconfig",
    ".DS_Store",
}
_EXCLUDED_PREFIXES = (".git/", "__pycache__/", ".ipynb_checkpoints/", ".cache/", ".local/")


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
            if not filename or filename in _EXCLUDED_FILENAMES:
                continue
            if any(filename.startswith(p.rstrip("/")) for p in _EXCLUDED_PREFIXES):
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
