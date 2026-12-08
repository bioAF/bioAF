"""Verify a host's encrypted recovery bundle inside the recovery boundary (dec-sec step 00).

Format (installer/host_maintenance_steps.sh ``hm_step_bundle``): a JSON header and a ciphertext. The
ciphertext is AES-256-CTR; the header carries its IV, an HMAC-SHA256 over IV and ciphertext, and both
32-byte keys wrapped together with RSA-OAEP-SHA256 to the recovery key, whose private half never leaves
the provider's KMS. ``decrypt_key`` is that KMS decrypt call. Verification checks the binding to the
operation and stage, the MAC before decrypting, and that the archive matches the manifest and holds the
keyring (``docker/.env``). Nothing decrypted is stored or returned except the file names.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import tarfile
from collections.abc import Callable
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ALG = "RSA-OAEP-256+A256CTR+HS256"
REQUIRED = ("docker/.env",)
MAX_ARCHIVE = 256 * 1024 * 1024


@dataclass
class Result:
    ok: bool
    reason: str | None = None
    files: list[str] = field(default_factory=list)


def verify(
    header_raw: bytes,
    blob: bytes,
    *,
    decrypt_key: Callable[[bytes], bytes],
    operation_id: str,
    stage: str,
) -> Result:
    try:
        header = json.loads(header_raw)
    except ValueError:
        return Result(False, "unreadable")
    if not isinstance(header, dict) or header.get("schema") != 1 or header.get("alg") != ALG:
        return Result(False, "unsupported")
    if header.get("operation_id") != operation_id or header.get("stage") != stage:
        return Result(False, "wrong_bundle")
    if hashlib.sha256(blob).hexdigest() != header.get("ciphertext_sha256"):
        return Result(False, "mac_mismatch")
    try:
        keys = decrypt_key(base64.b64decode(header["wrapped_key"]))
    except Exception:  # noqa: BLE001 - any KMS or padding failure means the key does not open this bundle
        return Result(False, "unwrap_failed")
    if len(keys) != 64:
        return Result(False, "unwrap_failed")
    enc, mac = keys[:32], keys[32:]
    try:
        iv = bytes.fromhex(header["iv"])
    except (KeyError, ValueError):
        return Result(False, "unsupported")
    expected = hmac.new(mac, iv + blob, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, str(header.get("mac", ""))):
        return Result(False, "mac_mismatch")
    decryptor = Cipher(algorithms.AES(enc), modes.CTR(iv)).decryptor()
    plain = decryptor.update(blob) + decryptor.finalize()
    digests: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(plain), mode="r:gz") as tar:
            total = 0
            for member in tar:
                if not member.isfile():
                    continue
                total += member.size
                if total > MAX_ARCHIVE:
                    return Result(False, "too_large")
                handle = tar.extractfile(member)
                digests[member.name] = hashlib.sha256(handle.read() if handle else b"").hexdigest()
    except (tarfile.TarError, OSError, EOFError):
        return Result(False, "unreadable_archive")
    manifest = header.get("manifest") or []
    for entry in manifest:
        if not isinstance(entry, dict):
            return Result(False, "content_mismatch")
        if entry.get("sha256") == "unreadable":
            continue
        if digests.get(entry.get("path")) != entry.get("sha256"):
            return Result(False, "content_mismatch")
    if any(name not in digests for name in REQUIRED):
        return Result(False, "keyring_missing")
    return Result(True, files=sorted(digests))
