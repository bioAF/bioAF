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
from collections.abc import Callable
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bioaf_maintenance import bundle
from bioaf_maintenance.objectstore import ObjectStore, PreconditionFailed

UPLOAD_TTL = 900


class ConditionalFailed(Exception):
    """Raised by fakes; boto3 raises ClientError with PreconditionFailed / ConditionalRequestConflict."""


def _conditional_error(exc: Exception) -> bool:
    if isinstance(exc, ConditionalFailed):
        return True
    code = getattr(exc, "response", {}).get("Error", {}).get("Code") if hasattr(exc, "response") else None
    return code in ("PreconditionFailed", "ConditionalRequestConflict")


class S3Blobs:
    def __init__(self, *, s3: Any, bucket: str, prefix: str) -> None:
        self.s3, self.bucket, self.prefix = s3, bucket, prefix

    def get(self, name: str) -> tuple[bytes | None, int]:
        try:
            answer = self.s3.get_object(Bucket=self.bucket, Key=self.prefix + name)
        except Exception:  # noqa: BLE001 - NoSuchKey and friends: absent
            return None, 0
        # The ETag stands in for a generation; callers pass it back unchanged.
        self._etags = getattr(self, "_etags", {})
        self._etags[name] = answer["ETag"]
        return answer["Body"].read(), hash(answer["ETag"]) & 0x7FFFFFFF or 1

    def put(self, name: str, data: bytes, *, if_generation: int | None = None) -> None:
        kwargs: dict[str, Any] = {}
        if if_generation == 0:
            kwargs["IfNoneMatch"] = "*"
        elif if_generation is not None:
            kwargs["IfMatch"] = getattr(self, "_etags", {}).get(name, "")
        try:
            self.s3.put_object(Bucket=self.bucket, Key=self.prefix + name, Body=data, **kwargs)
        except Exception as exc:  # noqa: BLE001
            if _conditional_error(exc):
                raise PreconditionFailed(name) from None
            raise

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


def start_coordinator(sfn: Any, state_machine_arn: str) -> Callable[[str], None]:
    def start(operation_id: str) -> None:
        sfn.start_execution(
            stateMachineArn=state_machine_arn, name=operation_id, input=json.dumps({"operation_id": operation_id})
        )

    return start


def signing_key(read: Callable[[], str | None], write: Callable[[str], None]) -> Ed25519PrivateKey:
    """The portal's command-signing key: generated once, then always the same."""
    stored = read()
    if stored:
        return Ed25519PrivateKey.from_private_bytes(base64.b64decode(stored))
    key = Ed25519PrivateKey.generate()
    write(
        base64.b64encode(
            key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
        ).decode()
    )
    return key


def _portal(mode: str):  # pragma: no cover - deployed wiring, exercised in live rehearsal
    import boto3

    from bioaf_maintenance import hosting, identity
    from bioaf_maintenance import portal as portal_mod
    from bioaf_maintenance.providers.aws import AwsProvider

    env = os.environ
    s3, kms = boto3.client("s3"), boto3.client("kms")
    secrets = boto3.client("secretsmanager")
    secret_id = env["BIOAF_SIGNING_SECRET"]

    def read_secret() -> str | None:
        try:
            return secrets.get_secret_value(SecretId=secret_id).get("SecretString") or None
        except Exception:  # noqa: BLE001
            return None

    store = ObjectStore(S3Blobs(s3=s3, bucket=env["BIOAF_RECOVERY_BUCKET"], prefix="state/"))
    if store.get_installation() is None:
        store.put_installation(
            {
                "installation_id": env["BIOAF_INSTALLATION_ID"],
                "admins": [a.strip() for a in env.get("BIOAF_RECOVERY_ADMINS", "").split(",") if a.strip()],
                "agent_public_key": None,
                "enrollment": "enrolling",
            }
        )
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
        signing_key=signing_key(read_secret, lambda v: secrets.put_secret_value(SecretId=secret_id, SecretString=v)),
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
    return _portal("coordinator").portal.tick(str(event.get("operation_id", "")))


def cleanup(event, context):  # pragma: no cover - runs as the separate cleanup role
    import boto3

    from bioaf_maintenance import portal as portal_mod
    from bioaf_maintenance.providers.aws import AwsProvider

    env = os.environ
    store = ObjectStore(S3Blobs(s3=boto3.client("s3"), bucket=env["BIOAF_RECOVERY_BUCKET"], prefix="state/"))
    app = portal_mod.Portal(
        store=store,
        installation_id=env["BIOAF_INSTALLATION_ID"],
        instance_id=env["BIOAF_INSTANCE_ID"],
        signing_key=Ed25519PrivateKey.generate(),  # never used: cleanup issues no commands
        provider=AwsProvider(
            ec2=boto3.client("ec2"), instance_id=env["BIOAF_INSTANCE_ID"], installation_id=env["BIOAF_INSTALLATION_ID"]
        ),
        bundles=None,  # type: ignore[arg-type]
        verify_instance_identity=lambda proof: None,
        now=lambda: datetime.datetime.now(datetime.timezone.utc),
        start_coordinator=lambda operation_id: None,
    )
    return app.cleanup()
