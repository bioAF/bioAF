"""Which saved files a session's output listing skips (every storage backend and listing path)."""

from __future__ import annotations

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
