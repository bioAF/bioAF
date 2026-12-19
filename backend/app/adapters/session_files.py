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
