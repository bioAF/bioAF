"""OpenSSH SHA256 fingerprints of public key lines (``SHA256:<base64>``), shared by every caller."""

from __future__ import annotations

import base64
import hashlib


def key_fingerprint(public_key: str | None) -> str | None:
    """OpenSSH SHA256 fingerprint of a public key line, or None."""
    if not public_key:
        return None
    try:
        blob = base64.b64decode(public_key.split()[1])
    except (IndexError, ValueError):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
