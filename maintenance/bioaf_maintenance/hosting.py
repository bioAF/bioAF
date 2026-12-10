"""HTTP hosting for the maintenance portal (dec-sec step 00): one router, three deployment modes.

- ``agent``: public; every request is authenticated by the agent's signature inside ``Portal``.
- ``admin``: behind the platform's sign-in (IAP on Cloud Run, Cognito on API Gateway). The hosting layer
  passes only the platform-verified email as ``identity``; headers a caller sets (including any bioAF
  application token) are never an identity.
- ``coordinator``: reachable only by the maintenance identity (Cloud Run IAM invoker / Lambda invoke).

``verify_iap`` checks IAP's signed header (ES256 over the configured audience and issuer, unexpired) with
Google's published keys before an email is trusted.
"""

from __future__ import annotations

import base64
import datetime
import json
from collections.abc import Callable, Iterable
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from bioaf_maintenance import portal as portal_mod
from bioaf_maintenance.objectstore import Busy, PreconditionFailed

IAP_ISSUER = "https://cloud.google.com/iap"
MAX_BODY = 64 * 1024
ROUTES = {
    "agent": {("GET", "/agent/keys"), ("POST", "/agent/register"), ("POST", "/agent/poll"), ("POST", "/agent/ack")},
    "admin": {("GET", "/api/status"), ("POST", "/api/start"), ("POST", "/api/resume"), ("POST", "/api/restore")},
    "coordinator": {("POST", "/coordinator/tick"), ("POST", "/coordinator/failed")},
    # Retention cleanup runs as its own identity, the only one allowed to delete recovery snapshots.
    "cleanup": {("POST", "/coordinator/cleanup")},
}


def _b64(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def verify_iap(token: str, *, audience: str, keys: dict[str, Any], now: datetime.datetime) -> str | None:
    """The verified email in an IAP assertion, or None."""
    try:
        header_b64, claims_b64, sig_b64 = token.split(".")
        header = json.loads(_b64(header_b64))
        claims = json.loads(_b64(claims_b64))
        raw = _b64(sig_b64)
        key = keys[header["kid"]]
        if header.get("alg") != "ES256" or len(raw) != 64:
            return None
        signature = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        key.verify(signature, f"{header_b64}.{claims_b64}".encode(), ec.ECDSA(hashes.SHA256()))
    except (ValueError, KeyError, TypeError, InvalidSignature):
        return None
    if claims.get("aud") != audience or claims.get("iss") != IAP_ISSUER:
        return None
    if int(claims.get("exp", 0)) <= int(now.timestamp()):
        return None
    email = claims.get("email")
    return email if isinstance(email, str) and "@" in email else None


class Router:
    def __init__(self, portal: Any, *, mode: str) -> None:
        if mode not in ROUTES:
            raise ValueError(mode)
        self.portal = portal
        self.mode = mode

    def handle(self, method: str, path: str, headers: dict, raw: bytes, identity: str | None) -> tuple[int, dict]:
        if (method, path) not in ROUTES[self.mode]:
            return 404, {"detail": "not found"}
        if len(raw) > MAX_BODY:
            return 413, {"detail": "too large"}
        try:
            if self.mode == "agent" and path == "/agent/keys":
                return 200, self.portal.public_keys()
            if self.mode == "agent":
                handler = {
                    "/agent/register": self.portal.agent_register,
                    "/agent/poll": self.portal.agent_poll,
                    "/agent/ack": self.portal.agent_ack,
                }[path]
                return 200, handler(headers, raw)
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                return 400, {"detail": "bad request"}
            if self.mode == "cleanup":
                return 200, self.portal.cleanup()
            if self.mode == "coordinator":
                attempt = body.get("attempt")
                if attempt is not None and (not isinstance(attempt, int) or isinstance(attempt, bool)):
                    return 400, {"detail": "bad request"}
                if path == "/coordinator/failed":
                    return 200, self.portal.coordinator_failed(str(body.get("operation_id", "")), attempt=attempt)
                return 200, self.portal.tick(str(body.get("operation_id", "")), attempt=attempt)
            if not identity:
                return 401, {"detail": "sign in to the maintenance portal"}
            if path == "/api/status":
                return 200, self.portal.status(identity)
            if path == "/api/start":
                return 200, self.portal.start(identity, kind=str(body.get("kind")), target=str(body.get("target")))
            if path == "/api/resume":
                return 200, self.portal.resume(identity, str(body.get("operation_id", "")))
            return 200, self.portal.restore(
                identity, point_id=str(body.get("point_id", "")), confirm=body.get("confirm") is True
            )
        except portal_mod.Unauthorized:
            return 401, {"detail": "unauthorized"}
        except portal_mod.Forbidden as exc:
            return 403, {"detail": str(exc)}
        except portal_mod.NotFound:
            return 404, {"detail": "not found"}
        except portal_mod.Conflict as exc:
            return 409, {"detail": str(exc)}
        except (Busy, PreconditionFailed):
            return 409, {"detail": "maintenance state changed at the same time; try again"}
        except ValueError:
            return 400, {"detail": "bad request"}

    def wsgi(self, environ: dict, start_response: Callable, *, identity: str | None) -> Iterable[bytes]:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        raw = environ["wsgi.input"].read(min(length, MAX_BODY + 1)) if length else b""
        headers = {k[5:].replace("_", "-").lower(): v for k, v in environ.items() if k.startswith("HTTP_")}
        code, body = self.handle(environ["REQUEST_METHOD"], environ["PATH_INFO"], headers, raw, identity)
        out = json.dumps(body).encode()
        start_response(
            f"{code} {'OK' if code == 200 else 'Error'}",
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(out))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
        return [out]


def cleanup_router(*, store: Any, provider: Any, now: Callable[[], datetime.datetime]) -> Router:
    """The retention service: only the store and the provider (no signing key, bundles or identity checks)."""
    return Router(portal_mod.Retention(store=store, provider=provider, now=now), mode="cleanup")


def lambda_handler(router: Router, event: dict) -> dict:
    """API Gateway HTTP API (v2) event: the Cognito authorizer's verified email is the only identity."""
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims") or {}
    identity = claims.get("email") if str(claims.get("email_verified")).lower() == "true" else None
    raw = event.get("body") or ""
    data = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode()
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    code, body = router.handle(event["requestContext"]["http"]["method"], event["rawPath"], headers, data, identity)
    return {
        "statusCode": code,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(body),
    }
