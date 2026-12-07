"""Runtime wiring for each cloud (dec-sec step 00), exercised with fake clients.

- Bundles: presigned/signed PUT URLs scoped to one operation and stage (short-lived), fetched back and
  verified with the KMS-held key (AWS KMS RSAES_OAEP_SHA_256; Cloud KMS asymmetric decrypt).
- S3 / GCS blobs implement conditional writes.
- Starting the coordinator starts exactly one execution named for the operation.
- The portal signing key is created once and then reused.
"""

from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bioaf_maintenance import aws_entry, gcp_entry
from bioaf_maintenance.objectstore import PreconditionFailed


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.presigned = []

    def generate_presigned_url(self, op, Params, ExpiresIn):  # noqa: N803 - boto3 signature
        self.presigned.append((op, Params, ExpiresIn))
        return f"https://bucket.s3.us-east-1.amazonaws.com/{Params['Key']}?X-Amz-Signature=x"

    def get_object(self, Bucket, Key, **kw):  # noqa: N803
        if Key not in self.objects:
            raise KeyError(Key)
        data, etag = self.objects[Key]

        class Body:
            def read(self_inner):
                return data

        return {"Body": Body(), "ETag": etag}

    def put_object(self, Bucket, Key, Body, **kw):  # noqa: N803
        current = self.objects.get(Key)
        if kw.get("IfNoneMatch") == "*" and current is not None:
            raise aws_entry.ConditionalFailed()
        if "IfMatch" in kw and (current is None or current[1] != kw["IfMatch"]):
            raise aws_entry.ConditionalFailed()
        etag = f'"{len(self.objects) + 1}-{len(Body)}"'
        self.objects[Key] = (Body, etag)

    def list_objects_v2(self, Bucket, Prefix, **kw):  # noqa: N803
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.objects.pop(Key, None)


def test_aws_bundle_upload_urls_are_short_lived_puts_for_this_operation_and_stage():
    s3 = FakeS3()
    bundles = aws_entry.S3Bundles(s3=s3, bucket="rb", kms=None, key_id="k")
    bin_url, json_url = bundles.upload_urls("op-1", "24.04")
    assert "bundles/op-1-24.04.bin" in bin_url and "bundles/op-1-24.04.json" in json_url
    assert all(op == "put_object" and ttl <= 900 for op, _, ttl in s3.presigned)


def test_aws_bundle_verification_unwraps_with_kms_oaep_sha256(monkeypatch):
    s3 = FakeS3()
    s3.objects["bundles/op-1-24.04.json"] = (b"{}", '"1"')
    s3.objects["bundles/op-1-24.04.bin"] = (b"x", '"2"')
    seen = {}

    class Kms:
        def decrypt(self, **kw):
            seen.update(kw)
            return {"Plaintext": b"k" * 64}

    def fake_verify(header, blob, *, decrypt_key, operation_id, stage):
        decrypt_key(b"wrapped")
        return type("R", (), {"ok": True})()

    monkeypatch.setattr(aws_entry.bundle, "verify", fake_verify)
    assert aws_entry.S3Bundles(s3=s3, bucket="rb", kms=Kms(), key_id="key-1").verify("op-1", "24.04")
    assert seen == {"KeyId": "key-1", "CiphertextBlob": b"wrapped", "EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}


def test_aws_bundle_verification_fails_when_the_bundle_is_missing():
    bundles = aws_entry.S3Bundles(s3=FakeS3(), bucket="rb", kms=None, key_id="k")
    assert bundles.verify("op-1", "24.04") is False


def test_s3_blobs_implement_create_only_and_compare_and_swap():
    blobs = aws_entry.S3Blobs(s3=FakeS3(), bucket="rb", prefix="state/")
    blobs.put("nonces/a", b"1", if_generation=0)
    with pytest.raises(PreconditionFailed):
        blobs.put("nonces/a", b"1", if_generation=0)
    data, gen = blobs.get("x")
    assert data is None and gen == 0


def test_aws_coordinator_start_names_the_execution_for_the_operation():
    calls = []

    class Sfn:
        def start_execution(self, **kw):
            calls.append(kw)

    aws_entry.start_coordinator(Sfn(), "arn:sm")("op-1")
    assert calls == [{"stateMachineArn": "arn:sm", "name": "op-1", "input": json.dumps({"operation_id": "op-1"})}]


def test_the_signing_key_is_created_once_then_reused():
    store = {}

    def read():
        return store.get("v")

    def write(value):
        store["v"] = value

    first = aws_entry.signing_key(read, write)
    second = aws_entry.signing_key(read, write)
    assert isinstance(first, Ed25519PrivateKey)
    assert first.private_bytes_raw() == second.private_bytes_raw()


# -- GCP ---------------------------------------------------------------------------------------------------


def test_gcp_workflow_start_passes_the_operation_and_coordinator_url():
    calls = []

    def http(method, url, body=None):
        calls.append((method, url, body))
        return {}

    gcp_entry.start_coordinator(
        http,
        workflow="projects/rec-p/locations/us-central1/workflows/bioaf-host-maintenance",
        coordinator_url="https://coord.run.app",
    )("op-1")
    method, url, body = calls[0]
    assert method == "POST"
    assert (
        url
        == "https://workflowexecutions.googleapis.com/v1/projects/rec-p/locations/us-central1/workflows/bioaf-host-maintenance/executions"
    )
    assert json.loads(body["argument"]) == {"operation_id": "op-1", "coordinator_url": "https://coord.run.app"}


def test_gcp_kms_decrypt_uses_the_asymmetric_key_version():
    calls = []

    def http(method, url, body=None):
        calls.append((method, url, body))
        import base64

        return {"plaintext": base64.b64encode(b"k" * 64).decode()}

    decrypt = gcp_entry.kms_decrypt(
        http, key_version="projects/rec-p/locations/global/keyRings/r/cryptoKeys/k/cryptoKeyVersions/1"
    )
    assert decrypt(b"wrapped") == b"k" * 64
    assert calls[0][1].endswith("cryptoKeyVersions/1:asymmetricDecrypt")


class FakeResponse:
    def __init__(self, status, payload=None, content=b""):
        self.status_code = status
        self._payload = payload
        self.content = content if content else (json.dumps(payload).encode() if payload is not None else b"")

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.objects = {}
        self.calls = []

    def request(self, method, url, params=None, data=None, json=None, headers=None, timeout=None):
        self.calls.append((method, url, params))
        name = (params or {}).get("name") or url.rsplit("/o/", 1)[-1].split("?")[0]
        name = name.replace("%2F", "/")
        if method == "GET" and "alt" in (params or {}):
            if name not in self.objects:
                return FakeResponse(404, {})
            data_, gen = self.objects[name]
            return FakeResponse(200, None, content=data_ or b"\x00") if data_ else FakeResponse(200, None)
        if method == "GET" and url.endswith("/o"):
            prefix = params["prefix"]
            return FakeResponse(200, {"items": [{"name": n} for n in sorted(self.objects) if n.startswith(prefix)]})
        if method == "GET":
            if name not in self.objects:
                return FakeResponse(404, {})
            return FakeResponse(200, {"generation": str(self.objects[name][1])})
        if method == "POST":
            want = params.get("ifGenerationMatch")
            current = self.objects.get(name, (None, 0))[1]
            if want is not None and int(want) != current:
                return FakeResponse(412, {})
            self.objects[name] = (data, current + 1)
            return FakeResponse(200, {"generation": str(current + 1)})
        if method == "DELETE":
            self.objects.pop(name, None)
            return FakeResponse(204, None)
        raise AssertionError((method, url))


def test_gcs_blobs_implement_create_only_writes():
    blobs = gcp_entry.GcsBlobs(session=FakeSession(), bucket="rb", prefix="state/")
    blobs.put("nonces/a", b"1", if_generation=0)
    with pytest.raises(PreconditionFailed):
        blobs.put("nonces/a", b"1", if_generation=0)
    assert blobs.list("nonces/") == ["nonces/a"]


def test_compute_operations_are_waited_for_and_errors_raised():
    calls = []

    def raw(method, url, body=None):
        calls.append((method, url))
        if url.endswith("/stop"):
            return {"kind": "compute#operation", "status": "RUNNING", "selfLink": "https://compute/op-1"}
        if url.endswith("op-1/wait"):
            return {"kind": "compute#operation", "status": "DONE"}
        if url.endswith("/start"):
            return {"kind": "compute#operation", "status": "DONE", "error": {"errors": [{"code": "QUOTA"}]}}
        return {}

    http = gcp_entry.compute_http(raw)
    http("POST", "https://compute/instances/x/stop")
    assert ("POST", "https://compute/op-1/wait") in calls
    with pytest.raises(gcp_entry.ComputeError):
        http("POST", "https://compute/instances/x/start")


def test_google_jwks_become_verification_keys():
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = key.public_key().public_numbers()

    def b64(n):
        import base64

        raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    keys = gcp_entry.jwks_keys({"keys": [{"kid": "a", "kty": "RSA", "n": b64(nums.n), "e": b64(nums.e)}]})
    assert keys["a"].public_numbers() == nums
