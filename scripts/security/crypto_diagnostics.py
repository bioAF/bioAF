"""bioAF cryptography diagnostics (dec-sec step 01).

Read-only, bounded inspection of what this host's bioAF actually uses for key establishment, and what real
connections negotiate, without reading secrets or changing anything. Run directly:

    python3 scripts/security/crypto_diagnostics.py [options]

Python 3.10 and the standard library only, so it runs on every supported host, from a release checkout or
from a separately copied bundle (this file plus ``scripts/docker_runtime.py`` in the same relative layout).
See ``docs/operations/crypto-diagnostics.md``.
"""

from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import re

# TLS key-establishment groups by class. Only these are classified; anything else is reported as seen and
# left unknown rather than guessed.
HYBRID_GROUPS = frozenset({"X25519MLKEM768", "SecP256r1MLKEM768", "SecP384r1MLKEM1024"})
CLASSICAL_GROUPS = frozenset(
    {
        "X25519",
        "X448",
        "secp256r1",
        "prime256v1",
        "P-256",
        "secp384r1",
        "P-384",
        "secp521r1",
        "P-521",
        "ffdhe2048",
        "ffdhe3072",
        "ffdhe4096",
        "ffdhe6144",
        "ffdhe8192",
    }
)

_PEM = re.compile(r"-----BEGIN CERTIFICATE-----\n(.*?)\n-----END CERTIFICATE-----", re.S)
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TEXT = re.compile(r"^[A-Za-z0-9 _.,:()/-]{1,120}$")


def _line_value(text: str, prefix: str) -> str | None:
    for line in text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def _safe(value: str | None, pattern: re.Pattern = _NAME) -> str | None:
    return value if value is not None and pattern.match(value) else None


def _der_element(data: bytes, offset: int) -> tuple[int, int, int]:
    """(tag, content start, content end) of the DER element at offset."""
    tag = data[offset]
    length = data[offset + 1]
    start = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4:
            raise ValueError("unsupported length")
        length = int.from_bytes(data[start : start + count], "big")
        start += count
    end = start + length
    if end > len(data):
        raise ValueError("truncated")
    return tag, start, end


def _der_time(tag: int, raw: bytes) -> str:
    text = raw.decode("ascii")
    if tag == 0x17:  # UTCTime YYMMDDHHMMSSZ
        when = datetime.datetime.strptime(text, "%y%m%d%H%M%SZ")
    elif tag == 0x18:  # GeneralizedTime YYYYMMDDHHMMSSZ
        when = datetime.datetime.strptime(text, "%Y%m%d%H%M%SZ")
    else:
        raise ValueError("not a time")
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def leaf_identity(der: bytes) -> tuple[str, str]:
    """(SHA-256 of the DER certificate, notAfter as UTC ISO 8601) for one X.509 certificate."""
    tag, start, end = _der_element(der, 0)
    if tag != 0x30 or end != len(der):
        raise ValueError("not a certificate")
    tag, tbs, tbs_end = _der_element(der, start)
    if tag != 0x30:
        raise ValueError("no tbsCertificate")
    pos = tbs
    tag, _, pos_end = _der_element(der, pos)
    if tag == 0xA0:  # explicit version
        pos = pos_end
    for _ in range(3):  # serialNumber, signature, issuer
        _, _, pos = _der_element(der, pos)
    tag, validity, _ = _der_element(der, pos)
    if tag != 0x30:
        raise ValueError("no validity")
    _, _, after = _der_element(der, validity)
    tag, a_start, a_end = _der_element(der, after)
    return hashlib.sha256(der).hexdigest(), _der_time(tag, der[a_start:a_end])


def _leaf_from_output(text: str) -> tuple[str | None, str | None]:
    marker = text.find("Server certificate\n")
    if marker < 0:
        return None, None
    match = _PEM.search(text, marker)
    if not match:
        return None, None
    try:
        der = base64.b64decode("".join(match.group(1).split()), validate=True)
        return leaf_identity(der)
    except (binascii.Error, ValueError, IndexError, UnicodeDecodeError):
        return None, None


def _group(text: str) -> str | None:
    negotiated = _line_value(text, "Negotiated TLS1.3 group:")
    if negotiated and negotiated != "<NULL>":
        return _safe(negotiated)
    for prefix in ("Peer Temp Key:", "Server Temp Key:"):
        value = _line_value(text, prefix)
        if value:
            parts = [p.strip() for p in value.split(",")]
            name = parts[1] if parts[0] in ("ECDH", "DH") and len(parts) > 1 else parts[0]
            return _safe(name)
    return None


def observe_tls(text: str, returncode: int) -> dict:
    """One TLS observation from ``openssl s_client`` stdout (without -brief) and its exit status.

    Only allowlisted facts are read; nothing else in the output (session IDs, resumption secrets, names)
    reaches the result. A negotiated group is reported only from a completed handshake whose certificate
    chain and peer name verified.
    """
    protocol = _safe(_line_value(text, "Protocol:"))
    cipher = None
    new_line = _line_value(text, "New, ")
    if new_line and ", Cipher is " in new_line:
        cipher = _safe(new_line.split(", Cipher is ", 1)[1])
    if cipher == "(NONE)":
        cipher = None
    signature = _safe(_line_value(text, "Peer signature type:"))
    group = _group(text)
    verify_error = _safe(_line_value(text, "Verification error:"), _TEXT)
    verified = (
        returncode == 0
        and _line_value(text, "Verification:") == "OK"
        and (_line_value(text, "Verify return code:") or "").startswith("0 ")
    )
    result = {
        "status": "inspection_error",
        "protocol": None,
        "cipher": None,
        "negotiated_group": None,
        "unverified_group": None,
        "peer_signature_type": None,
        "trust": "unknown",
        "trust_error": None,
        "peer_leaf_sha256": None,
        "peer_leaf_not_after": None,
        "error": None,
    }
    if verify_error is not None:
        result.update(trust="failed", trust_error=verify_error, error="trust_failed", unverified_group=group)
        return result
    if returncode != 0 or cipher is None:
        result["error"] = "handshake_failed"
        return result
    if not verified:
        result.update(error="trust_unobservable", unverified_group=group)
        return result
    sha, not_after = _leaf_from_output(text)
    result.update(
        trust="verified",
        protocol=protocol,
        cipher=cipher,
        peer_signature_type=signature,
        negotiated_group=group,
        peer_leaf_sha256=sha,
        peer_leaf_not_after=not_after,
    )
    if group is None:
        result.update(status="unknown", error="negotiation_unobservable")
    elif group in HYBRID_GROUPS:
        result["status"] = "hybrid_observed"
    elif group in CLASSICAL_GROUPS:
        result["status"] = "classical_observed"
    else:
        result.update(status="unknown", error="unclassified_group")
    return result
