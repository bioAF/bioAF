"""GCP runtime for the maintenance portal and coordinator (dec-sec step 00).

Three Cloud Run services from one image, selected by ``BIOAF_PORTAL_MODE``: ``agent`` (public; requests are
signature-authenticated), ``admin`` (IAP; the verified IAP assertion is the only identity) and
``coordinator`` (IAM invoker: the maintenance service account only). All run as the maintenance service
account in the separate recovery project. ``http`` is an authorized session for that account.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from cryptography.hazmat.primitives.asymmetric import rsa

from bioaf_maintenance.objectstore import ObjectStore, PreconditionFailed

Http = Callable[..., dict]


def start_coordinator(http: Http, *, workflow: str, coordinator_url: str) -> Callable[[str, int], None]:
    """One Workflows execution per attempt (Workflows names executions itself); the attempt rides along so a
    superseded execution stops at its next tick."""

    def start(operation_id: str, attempt: int) -> None:
        http(
            "POST",
            f"https://workflowexecutions.googleapis.com/v1/{workflow}/executions",
            {
                "argument": json.dumps(
                    {"operation_id": operation_id, "attempt": attempt, "coordinator_url": coordinator_url}
                )
            },
        )

    return start


def kms_decrypt(http: Http, *, key_version: str) -> Callable[[bytes], bytes]:
    """Cloud KMS asymmetric decrypt (RSA_DECRYPT_OAEP_3072_SHA256): the private key never leaves KMS."""

    def decrypt(wrapped: bytes) -> bytes:
        answer = http(
            "POST",
            f"https://cloudkms.googleapis.com/v1/{key_version}:asymmetricDecrypt",
            {"ciphertext": base64.b64encode(wrapped).decode()},
        )
        return base64.b64decode(answer["plaintext"])

    return decrypt


class ComputeError(Exception):
    """A Compute Engine operation finished with an error."""


def compute_http(raw: Http, *, max_wait_seconds: int = 900) -> Http:
    """Wrap Compute Engine calls so each returned operation is waited for and its error raised."""

    def call(method: str, url: str, body: dict | None = None) -> dict:
        answer = raw(method, url, body)
        if answer.get("kind") != "compute#operation":
            return answer
        deadline = time.monotonic() + max_wait_seconds
        while answer.get("status") != "DONE":
            if time.monotonic() > deadline:
                raise ComputeError("operation did not finish in time")
            answer = raw("POST", answer["selfLink"] + "/wait", None)
        if answer.get("error"):
            codes = [e.get("code") for e in answer["error"].get("errors", [])]
            raise ComputeError(",".join(str(c) for c in codes) or "error")
        return answer

    return call


def jwks_keys(document: dict) -> dict[str, Any]:
    """RSA verification keys from a JWKS document (Google's oauth2/v3/certs)."""

    def num(value: str) -> int:
        return int.from_bytes(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)), "big")

    return {
        k["kid"]: rsa.RSAPublicNumbers(num(k["e"]), num(k["n"])).public_key()
        for k in document.get("keys", [])
        if k.get("kty") == "RSA" and k.get("kid")
    }


class GcsBlobs:
    """Objects in the recovery bucket via the GCS JSON API, with generation preconditions."""

    API = "https://storage.googleapis.com"

    def __init__(self, *, session: Any, bucket: str, prefix: str) -> None:
        self.session, self.bucket, self.prefix = session, bucket, prefix

    def _object_url(self, name: str) -> str:
        return f"{self.API}/storage/v1/b/{self.bucket}/o/{urllib.parse.quote(self.prefix + name, safe='')}"

    def get(self, name: str) -> tuple[bytes | None, int]:
        meta = self.session.request("GET", self._object_url(name), timeout=30)
        if meta.status_code == 404:
            return None, 0
        if meta.status_code != 200:
            raise RuntimeError(f"storage read failed ({meta.status_code})")  # never mistaken for "absent"
        generation = int(meta.json()["generation"])
        body = self.session.request(
            "GET", self._object_url(name), params={"alt": "media", "generation": generation}, timeout=30
        )
        if body.status_code != 200:
            raise RuntimeError(f"storage read failed ({body.status_code})")
        return body.content, generation

    def put(self, name: str, data: bytes, *, if_generation: int | None = None) -> int:
        params: dict[str, Any] = {"uploadType": "media", "name": self.prefix + name}
        if if_generation is not None:
            params["ifGenerationMatch"] = if_generation
        answer = self.session.request(
            "POST",
            f"{self.API}/upload/storage/v1/b/{self.bucket}/o",
            params=params,
            data=data,
            headers={"Content-Type": "application/octet-stream"},
            timeout=60,
        )
        if answer.status_code == 412:
            raise PreconditionFailed(name)
        if answer.status_code >= 300:
            raise RuntimeError(f"storage write failed ({answer.status_code})")
        return int(answer.json()["generation"])

    def list(self, prefix: str) -> list[str]:
        answer = self.session.request(
            "GET", f"{self.API}/storage/v1/b/{self.bucket}/o", params={"prefix": self.prefix + prefix}, timeout=30
        )
        return [i["name"][len(self.prefix) :] for i in answer.json().get("items", [])]

    def delete(self, name: str) -> None:
        self.session.request("DELETE", self._object_url(name), timeout=30)


class GcsBundles:
    """Recovery bundles: V4-signed PUT URLs (signed through IAM, no key file) and verification via Cloud KMS."""

    def __init__(
        self, *, bucket: Any, signer_email: str, access_token: Callable[[], str], decrypt: Callable[[bytes], bytes]
    ):
        self.bucket, self.signer_email, self.access_token, self.decrypt = bucket, signer_email, access_token, decrypt

    def _name(self, operation_id: str, stage: str, ext: str) -> str:
        return f"bundles/{operation_id}-{stage}.{ext}"

    def upload_urls(self, operation_id: str, stage: str) -> tuple[str, str]:
        return tuple(  # type: ignore[return-value]
            self.bucket.blob(self._name(operation_id, stage, ext)).generate_signed_url(
                version="v4",
                method="PUT",
                expiration=datetime.timedelta(minutes=15),
                content_type="application/octet-stream",
                service_account_email=self.signer_email,
                access_token=self.access_token(),
            )
            for ext in ("bin", "json")
        )

    def verify(self, operation_id: str, stage: str) -> bool:
        from bioaf_maintenance import bundle

        try:
            header = self.bucket.blob(self._name(operation_id, stage, "json")).download_as_bytes()
            blob = self.bucket.blob(self._name(operation_id, stage, "bin")).download_as_bytes()
        except Exception:  # noqa: BLE001 - a missing bundle is an unverified bundle
            return False
        return bundle.verify(header, blob, decrypt_key=self.decrypt, operation_id=operation_id, stage=stage).ok


SECRET_API = "https://secretmanager.googleapis.com/v1"


def secret_reader(session: Any, secret: str) -> Callable[[], str | None]:
    """The signing key is the secret's first version: concurrent first starts may add more versions, but
    every instance reads version 1, so all agree. Only a 404 means absent; any other failure raises."""

    def read() -> str | None:
        answer = session.request("GET", f"{SECRET_API}/{secret}/versions/1:access", timeout=30)
        if answer.status_code == 404:
            return None
        if answer.status_code != 200:
            raise RuntimeError(f"signing key read failed ({answer.status_code})")
        return base64.b64decode(answer.json()["payload"]["data"]).decode()

    return read


def _http(session: Any) -> Http:
    from bioaf_maintenance.providers.gcp import HttpError

    def raw(method: str, url: str, body: dict | None = None) -> dict:
        answer = session.request(method, url, json=body, timeout=60)
        if answer.status_code >= 400:
            raise HttpError(answer.status_code, f"{method} {url.split('?')[0]} failed ({answer.status_code})")
        return answer.json() if answer.content else {}

    return raw


def _provider(http: Http):
    from bioaf_maintenance.providers.gcp import GcpProvider

    env = os.environ
    return GcpProvider(
        http=compute_http(http),
        app_project=env["BIOAF_APP_PROJECT"],
        zone=env["BIOAF_ZONE"],
        instance=env["BIOAF_INSTANCE_NAME"],
        recovery_project=env["BIOAF_RECOVERY_PROJECT"],
        installation_id=env["BIOAF_INSTALLATION_ID"],
    )


def _cleanup_router():  # pragma: no cover - deployed wiring, exercised in live rehearsal
    """The retention service, as the cleanup identity: state and snapshots only. That identity cannot read
    the signing key or use the bundle key, so none of that is touched here."""
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    from bioaf_maintenance import hosting

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(creds)
    store = ObjectStore(GcsBlobs(session=session, bucket=os.environ["BIOAF_RECOVERY_BUCKET"], prefix="state/"))
    return hosting.cleanup_router(
        store=store, provider=_provider(_http(session)), now=lambda: datetime.datetime.now(datetime.timezone.utc)
    )


def _router(mode: str):  # pragma: no cover - deployed wiring, exercised in live rehearsal
    if mode == "cleanup":
        return _cleanup_router()
    import google.auth
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.cloud import storage

    from bioaf_maintenance import hosting, identity
    from bioaf_maintenance import portal as portal_mod
    from bioaf_maintenance.aws_entry import initial_installation, signing_key

    env = os.environ
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(creds)

    raw = _http(session)

    def token() -> str:
        creds.refresh(Request())
        return creds.token

    secret = env["BIOAF_SIGNING_SECRET"]

    def add_secret_version(value: str) -> None:
        raw(
            "POST",
            f"{SECRET_API}/{secret}:addVersion",
            {"payload": {"data": base64.b64encode(value.encode()).decode()}},
        )

    store = ObjectStore(GcsBlobs(session=session, bucket=env["BIOAF_RECOVERY_BUCKET"], prefix="state/"))
    if store.get_installation() is None:
        store.create_installation(initial_installation(env))
    google_keys = jwks_keys(raw("GET", "https://www.googleapis.com/oauth2/v3/certs"))
    app = portal_mod.Portal(
        store=store,
        installation_id=env["BIOAF_INSTALLATION_ID"],
        instance_id=env["BIOAF_INSTANCE_ID"],
        signing_key=signing_key(secret_reader(session, secret), add_secret_version),
        provider=_provider(raw),
        bundles=GcsBundles(
            bucket=storage.Client(credentials=creds, project=env["BIOAF_RECOVERY_PROJECT"]).bucket(
                env["BIOAF_RECOVERY_BUCKET"]
            ),
            signer_email=env["BIOAF_MAINTENANCE_SA"],
            access_token=token,
            decrypt=kms_decrypt(raw, key_version=env["BIOAF_BUNDLE_KEY_VERSION"]),
        ),
        verify_instance_identity=lambda tok: identity.verify_gce(
            tok,
            audience=env["BIOAF_AGENT_AUDIENCE"],
            project=env["BIOAF_APP_PROJECT"],
            keys=google_keys,
            now=datetime.datetime.now(datetime.timezone.utc),
        ),
        now=lambda: datetime.datetime.now(datetime.timezone.utc),
        start_coordinator=start_coordinator(
            raw, workflow=env["BIOAF_WORKFLOW"], coordinator_url=env["BIOAF_COORDINATOR_URL"]
        ),
        recovery_public_key=lambda: raw(
            "GET", f"https://cloudkms.googleapis.com/v1/{env['BIOAF_BUNDLE_KEY_VERSION']}/publicKey"
        )["pem"],
    )
    return hosting.Router(app, mode=mode)


def _iap_keys() -> dict:  # pragma: no cover
    import urllib.request

    from cryptography.hazmat.primitives import serialization

    with urllib.request.urlopen("https://www.gstatic.com/iap/verify/public_key", timeout=10) as response:  # noqa: S310
        keys = json.loads(response.read())
    return {kid: serialization.load_pem_public_key(pem.encode()) for kid, pem in keys.items()}


def hard_deadline(seconds: float, end: Callable[[int], None] = os._exit):
    """End this process after ``seconds``, whatever it is doing. Cloud Run's request timeout only ends the
    response; a stalled worker could otherwise go on deleting after its retention claim lapsed."""
    import threading

    timer = threading.Timer(seconds, end, (75,))
    timer.daemon = True
    timer.start()
    return timer


def wsgi_app(environ: dict, start_response: Any):
    from bioaf_maintenance import hosting
    from bioaf_maintenance.portal import RETENTION_WORK_LIMIT

    mode = os.environ["BIOAF_PORTAL_MODE"]
    deadline = hard_deadline(RETENTION_WORK_LIMIT.total_seconds()) if mode == "cleanup" else None
    router = _router(mode)
    identity = None
    if mode == "admin":
        identity = hosting.verify_iap(
            environ.get("HTTP_X_GOOG_IAP_JWT_ASSERTION", ""),
            audience=os.environ["BIOAF_IAP_AUDIENCE"],
            keys=_iap_keys(),
            now=datetime.datetime.now(datetime.timezone.utc),
        )
    try:
        return router.wsgi(environ, start_response, identity=identity)
    finally:
        if deadline is not None:
            deadline.cancel()  # finished in time: nothing is left to stop
