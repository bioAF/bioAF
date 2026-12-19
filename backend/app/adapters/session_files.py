"""System files a backend's listing of a session's saved files skips (every storage backend and listing path).

Only the backend listing filter lives here; which listed files are a session's outputs is the application's
rule (``session_output_service.output_eligible``), built on these same sets.
"""

from __future__ import annotations

OUTPUT_SYSTEM_FILENAMES = frozenset(
    {
        ".bash_history",
        ".Rhistory",
        ".bash_logout",
        ".bashrc",
        ".profile",
        ".gitconfig",
        ".DS_Store",
    }
)
OUTPUT_SYSTEM_PREFIXES = (".git/", "__pycache__/", ".ipynb_checkpoints/", ".cache/", ".local/")


def listing_skips(filename: str) -> bool:
    """Whether a listing drops this file name (a system file or directory)."""
    return filename in OUTPUT_SYSTEM_FILENAMES or any(
        filename.startswith(prefix.rstrip("/")) for prefix in OUTPUT_SYSTEM_PREFIXES
    )


# The working bucket a launch falls back to when none is configured (the notebook adapter's historical default).
DEFAULT_WORKING_BUCKET = "bioaf-working"


def notebook_home_prefix(storage, working_bucket: str | None, user_id) -> str:
    """Where an interactive session's home is saved and restored: one rule for the application (which
    records it with the reservation, before anything is created) and the launch (which is given it)."""
    return storage.build_uri(working_bucket or DEFAULT_WORKING_BUCKET, f"notebooks/{user_id}/")
