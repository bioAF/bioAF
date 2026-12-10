"""AWS runtime for the maintenance portal and coordinator (dec-sec step 00).

Lambda handlers ``agent``, ``admin`` and ``coordinator`` (see deploy/aws/maintenance-enrollment.yaml), all
running as the dedicated maintenance role. State lives under ``state/`` in the recovery bucket; bundles
under ``bundles/``. Clients are created lazily so tests can inject fakes.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import zlib
from collections.abc import Callable
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bioaf_maintenance import bundle
from bioaf_maintenance.objectstore import ObjectStore, PreconditionFailed

UPLOAD_TTL = 900
# The one secret version that holds the portal's signing key. Writing it with this client request token is
# create-once: a second writer with a different key gets ResourceExistsException and reads the first key.
SIGNING_KEY_VERSION = "bioaf-maintenance-portal-signing-key-v1"


class ConditionalFailed(Exception):
    """Raised by fakes; boto3 raises ClientError with PreconditionFailed / ConditionalRequestConflict."""


def _error_code(exc: Exception) -> str | None:
    response = getattr(exc, "response", None)
    return response.get("Error", {}).get("Code") if isinstance(response, dict) else None


def _conditional_error(exc: Exception) -> bool:
    return isinstance(exc, ConditionalFailed) or _error_code(exc) in (
        "PreconditionFailed",
        "ConditionalRequestConflict",
    )


class S3Blobs:
    """S3 objects with conditional writes. A generation here is a number standing for the ETag a read or
    write returned; a conditional write sends that exact ETag back (``If-Match``)."""

    def __init__(self, *, s3: Any, bucket: str, prefix: str) -> None:
        self.s3, self.bucket, self.prefix = s3, bucket, prefix
        self._etags: dict[tuple[str, int], str] = {}

    def _generation(self, name: str, etag: str) -> int:
        generation = zlib.crc32(f"{name}\n{etag}".encode()) or 1
        self._etags[(name, generation)] = etag
        return generation

    def get(self, name: str) -> tuple[bytes | None, int]:
        try:
            answer = self.s3.get_object(Bucket=self.bucket, Key=self.prefix + name)
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) in ("NoSuchKey", "404"):
                return None, 0
            raise  # anything else is a failure, never "absent"
        return answer["Body"].read(), self._generation(name, answer["ETag"])

    def put(self, name: str, data: bytes, *, if_generation: int | None = None) -> int:
        kwargs: dict[str, Any] = {}
        if if_generation == 0:
            kwargs["IfNoneMatch"] = "*"
        elif if_generation is not None:
            etag = self._etags.get((name, if_generation))
            if etag is None:
                raise PreconditionFailed(name)
            kwargs["IfMatch"] = etag
        try:
            answer = self.s3.put_object(Bucket=self.bucket, Key=self.prefix + name, Body=data, **kwargs)
        except Exception as exc:  # noqa: BLE001
            if _conditional_error(exc):
                raise PreconditionFailed(name) from None
            raise
        return self._generation(name, (answer or {}).get("ETag", ""))

    def list(self, prefix: str) -> list[str]:
        answer = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix + prefix)
        return [o["Key"][len(self.prefix) :] for o in answer.get("Contents", [])]

    def delete(self, name: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self.prefix + name)


class S3Bundles:
    def __init__(self, *, s3: Any, bucket: str, kms: Any, key_id: str) -> None:
        self.s3, self.bucket, self.kms, self.key_id = s3, bucket, kms, key_id

    def _key(self, operation_id: str, stage: str, ext: str) -> str:
        return f"bundles/{operation_id}-{stage}.{ext}"

    def upload_urls(self, operation_id: str, stage: str) -> tuple[str, str]:
        return tuple(  # type: ignore[return-value]
            self.s3.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": self._key(operation_id, stage, ext),
                    "ContentType": "application/octet-stream",
                },
                ExpiresIn=UPLOAD_TTL,
            )
            for ext in ("bin", "json")
        )

    def verify(self, operation_id: str, stage: str) -> bool:
        try:
            header = self.s3.get_object(Bucket=self.bucket, Key=self._key(operation_id, stage, "json"))["Body"].read()
            blob = self.s3.get_object(Bucket=self.bucket, Key=self._key(operation_id, stage, "bin"))["Body"].read()
        except Exception:  # noqa: BLE001 - a missing bundle is an unverified bundle
            return False

        def decrypt(wrapped: bytes) -> bytes:
            return self.kms.decrypt(
                KeyId=self.key_id, CiphertextBlob=wrapped, EncryptionAlgorithm="RSAES_OAEP_SHA_256"
            )["Plaintext"]

        return bundle.verify(header, blob, decrypt_key=decrypt, operation_id=operation_id, stage=stage).ok


def start_coordinator(sfn: Any, state_machine_arn: str) -> Callable[[str, int], None]:
    """One execution per attempt. Execution names cannot be reused for 90 days, so each attempt (start, and
    each Resume) has its own name; starting the same attempt twice is the same execution."""

    def start(operation_id: str, attempt: int) -> None:
        try:
            sfn.start_execution(
                stateMachineArn=state_machine_arn,
                name=f"{operation_id}-{attempt}",
                input=json.dumps({"operation_id": operation_id, "attempt": attempt}),
            )
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) != "ExecutionAlreadyExists":
                raise

    return start


def signing_key(read: Callable[[], str | None], create: Callable[[str], None]) -> Ed25519PrivateKey:
    """The portal's command-signing key: generated once, then always the same.

    ``read`` returns None only when the key is confirmed absent and raises on any other failure, so a
    transient error never mints a second key. ``create`` stores a key unless one is already stored; the key
    used is whatever is stored afterwards, so concurrent first starts all agree on the first key stored.
    """
    stored = read()
    if not stored:
        key = Ed25519PrivateKey.generate()
        create(
            base64.b64encode(
                key.private_bytes(
                    serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
                )
            ).decode()
        )
        stored = read()
        if not stored:
            raise RuntimeError("the portal signing key could not be stored")
    return Ed25519PrivateKey.from_private_bytes(base64.b64decode(stored))


def secret_reader(client: Any, secret_id: str) -> Callable[[], str | None]:
    def read() -> str | None:
        try:
            answer = client.get_secret_value(SecretId=secret_id, VersionId=SIGNING_KEY_VERSION)
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) == "ResourceNotFoundException":
                return None
            raise
        return answer.get("SecretString") or None

    return read


def secret_creator(client: Any, secret_id: str) -> Callable[[str], None]:
    def create(value: str) -> None:
        try:
            client.put_secret_value(SecretId=secret_id, SecretString=value, ClientRequestToken=SIGNING_KEY_VERSION)
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) != "ResourceExistsException":
                raise

    return create


def initial_installation(env: dict) -> dict:
    return {
        "installation_id": env["BIOAF_INSTALLATION_ID"],
        "admins": [a.strip() for a in env.get("BIOAF_RECOVERY_ADMINS", "").split(",") if a.strip()],
        "agent_public_key": None,
        "enrollment": "enrolling",
    }


def _portal(mode: str):  # pragma: no cover - deployed wiring, exercised in live rehearsal
    import boto3

    from bioaf_maintenance import hosting, identity
    from bioaf_maintenance import portal as portal_mod
    from bioaf_maintenance.providers.aws import AwsProvider

    env = os.environ
    s3, kms = boto3.client("s3"), boto3.client("kms")
    secrets = boto3.client("secretsmanager")
    secret_id = env["BIOAF_SIGNING_SECRET"]
    store = ObjectStore(S3Blobs(s3=s3, bucket=env["BIOAF_RECOVERY_BUCKET"], prefix="state/"))
    if store.get_installation() is None:
        store.create_installation(initial_installation(env))
    region = boto3.session.Session().region_name
    account = boto3.client("sts").get_caller_identity()["Account"]
    # AWS's published certificate for this region's instance identity signatures. The release build packages
    # it from AWS's documentation (certs/aws-identity/<region>.pem); without it no agent can register.
    cert = env.get("BIOAF_EC2_IDENTITY_CERT", "")
    if not cert:
        path = os.path.join(os.path.dirname(__file__), "certs", "aws-identity", f"{region}.pem")
        cert = open(path, encoding="ascii").read() if os.path.exists(path) else ""
    app = portal_mod.Portal(
        store=store,
        installation_id=env["BIOAF_INSTALLATION_ID"],
        instance_id=env["BIOAF_INSTANCE_ID"],
        signing_key=signing_key(secret_reader(secrets, secret_id), secret_creator(secrets, secret_id)),
        provider=AwsProvider(
            ec2=boto3.client("ec2"), instance_id=env["BIOAF_INSTANCE_ID"], installation_id=env["BIOAF_INSTALLATION_ID"]
        ),
        bundles=S3Bundles(s3=s3, bucket=env["BIOAF_RECOVERY_BUCKET"], kms=kms, key_id=env["BIOAF_BUNDLE_KEY"]),
        verify_instance_identity=lambda proof: identity.verify_ec2(
            proof, account=account, region=region, certificate_pem=cert
        ),
        now=lambda: datetime.datetime.now(datetime.timezone.utc),
        start_coordinator=start_coordinator(boto3.client("stepfunctions"), env.get("BIOAF_COORDINATOR_ARN", "")),
        recovery_public_key=lambda: (
            serialization.load_der_public_key(kms.get_public_key(KeyId=env["BIOAF_BUNDLE_KEY"])["PublicKey"])
            .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
            .decode()
        ),
    )
    return hosting.Router(app, mode=mode)


def agent(event, context):  # pragma: no cover
    from bioaf_maintenance import hosting

    return hosting.lambda_handler(_portal("agent"), event)


def admin(event, context):  # pragma: no cover
    from bioaf_maintenance import hosting

    return hosting.lambda_handler(_portal("admin"), event)


def coordinator(event, context):  # pragma: no cover
    attempt = event.get("attempt")
    attempt = attempt if isinstance(attempt, int) and not isinstance(attempt, bool) else None
    portal = _portal("coordinator").portal
    if event.get("failed") is True:
        return portal.coordinator_failed(str(event.get("operation_id", "")), attempt=attempt)
    return portal.tick(str(event.get("operation_id", "")), attempt=attempt)


def cleanup(event, context):  # pragma: no cover - runs as the separate cleanup role
    import boto3

    from bioaf_maintenance import portal as portal_mod
    from bioaf_maintenance.providers.aws import AwsProvider

    env = os.environ
    store = ObjectStore(S3Blobs(s3=boto3.client("s3"), bucket=env["BIOAF_RECOVERY_BUCKET"], prefix="state/"))
    provider = AwsProvider(
        ec2=boto3.client("ec2"), instance_id=env["BIOAF_INSTANCE_ID"], installation_id=env["BIOAF_INSTALLATION_ID"]
    )
    return portal_mod.Retention(
        store=store, provider=provider, now=lambda: datetime.datetime.now(datetime.timezone.utc)
    ).cleanup()
