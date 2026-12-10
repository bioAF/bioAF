"""Verify a VM's instance identity proof at agent registration (dec-sec step 00).

GCP: the metadata server identity token (``format=full``): RS256 from Google (keys from Google's published
certificates, fetched by the hosting adapter), audience = the agent endpoint, issuer
``https://accounts.google.com``, unexpired, and ``google.compute_engine.project_id`` = the application
project. AWS: the instance identity document and its RSA-SHA256 signature (the agent sends both), verified
with AWS's published certificate for the region, for this account and region. Each returns the instance
ID, or None. Containers on the same VM can obtain the same proof, so this binds registration to the VM,
not to the agent process; the agent's own key (kept in host-state/) does that.
"""

from __future__ import annotations

import base64
import datetime
import json
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")


def _b64(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def verify_gce(token: str, *, audience: str, project: str, keys: dict[str, Any], now: datetime.datetime) -> str | None:
    try:
        header_b64, claims_b64, sig_b64 = token.split(".")
        header = json.loads(_b64(header_b64))
        claims = json.loads(_b64(claims_b64))
        if header.get("alg") != "RS256":
            return None
        keys[header["kid"]].verify(
            _b64(sig_b64), f"{header_b64}.{claims_b64}".encode(), padding.PKCS1v15(), hashes.SHA256()
        )
    except (ValueError, KeyError, TypeError, InvalidSignature):
        return None
    if claims.get("aud") != audience or claims.get("iss") not in GOOGLE_ISSUERS:
        return None
    if int(claims.get("exp", 0)) <= int(now.timestamp()):
        return None
    compute = (claims.get("google") or {}).get("compute_engine") or {}
    if compute.get("project_id") != project:
        return None
    instance = compute.get("instance_id")
    return str(instance) if instance else None


def verify_ec2(proof: str, *, account: str, region: str, certificate_pem: str) -> str | None:
    try:
        envelope = json.loads(base64.b64decode(proof, validate=True))
        document = base64.b64decode(envelope["document"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        cert = x509.load_pem_x509_certificate(certificate_pem.encode())
        cert.public_key().verify(signature, document, padding.PKCS1v15(), hashes.SHA256())
        data = json.loads(document)
    except (ValueError, KeyError, TypeError, InvalidSignature):
        return None
    if data.get("accountId") != account or data.get("region") != region:
        return None
    instance = data.get("instanceId")
    return instance if isinstance(instance, str) and instance.startswith("i-") else None
