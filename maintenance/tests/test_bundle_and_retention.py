"""Recovery bundle verification and recovery-point retention (dec-sec step 00)."""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import io
import json
import os
import tarfile

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from bioaf_maintenance import bundle, retention

T0 = datetime.datetime(2026, 12, 10, tzinfo=datetime.timezone.utc)


def _make(files: dict[str, bytes], *, key, tamper: str | None = None):
    """A bundle in the host's format (installer/host_maintenance_steps.sh hm_step_bundle)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    plain = buf.getvalue()
    enc, mac, iv = os.urandom(32), os.urandom(32), os.urandom(16)
    encryptor = Cipher(algorithms.AES(enc), modes.CTR(iv)).encryptor()
    blob = encryptor.update(plain) + encryptor.finalize()
    wrapped = key.public_key().encrypt(
        enc + mac, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    )
    header = {
        "schema": 1,
        "operation_id": "op-1",
        "stage": "24.04",
        "alg": "RSA-OAEP-256+A256CTR+HS256",
        "iv": iv.hex(),
        "mac": hmac.new(mac, iv + blob, hashlib.sha256).hexdigest(),
        "wrapped_key": base64.b64encode(wrapped).decode(),
        "ciphertext_sha256": hashlib.sha256(blob).hexdigest(),
        "manifest": [{"path": n, "sha256": hashlib.sha256(d).hexdigest()} for n, d in files.items()],
    }
    if tamper == "blob":
        blob = blob[:-1] + bytes([blob[-1] ^ 1])
    if tamper == "manifest":
        header["manifest"][0]["sha256"] = "0" * 64
    if tamper == "alg":
        header["alg"] = "none"
    return json.dumps(header).encode(), blob


@pytest.fixture
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=3072)


def _decrypt(key):
    return lambda wrapped: key.decrypt(
        wrapped, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    )


FILES = {"docker/.env": b"BIOAF_ENCRYPTION_KEYS=k\n", "docker/certs/server.crt": b"cert\n"}


def test_a_bundle_from_the_host_verifies_and_lists_its_files(key):
    header, blob = _make(FILES, key=key)
    result = bundle.verify(header, blob, decrypt_key=_decrypt(key), operation_id="op-1", stage="24.04")
    assert result.ok, result.reason
    assert set(result.files) == set(FILES)


@pytest.mark.parametrize(
    "tamper,reason", [("blob", "mac_mismatch"), ("manifest", "content_mismatch"), ("alg", "unsupported")]
)
def test_a_damaged_or_altered_bundle_fails_verification(key, tamper, reason):
    header, blob = _make(FILES, key=key, tamper=tamper)
    result = bundle.verify(header, blob, decrypt_key=_decrypt(key), operation_id="op-1", stage="24.04")
    assert not result.ok
    assert result.reason == reason


def test_a_bundle_without_the_keyring_fails(key):
    header, blob = _make({"docker/certs/server.crt": b"c"}, key=key)
    result = bundle.verify(header, blob, decrypt_key=_decrypt(key), operation_id="op-1", stage="24.04")
    assert result.reason == "keyring_missing"


def test_a_bundle_for_another_operation_or_stage_fails(key):
    header, blob = _make(FILES, key=key)
    assert (
        bundle.verify(header, blob, decrypt_key=_decrypt(key), operation_id="op-2", stage="24.04").reason
        == "wrong_bundle"
    )
    assert (
        bundle.verify(header, blob, decrypt_key=_decrypt(key), operation_id="op-1", stage="26.04").reason
        == "wrong_bundle"
    )


def test_a_key_that_cannot_unwrap_fails(key):
    other = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    header, blob = _make(FILES, key=key)
    assert (
        bundle.verify(header, blob, decrypt_key=_decrypt(other), operation_id="op-1", stage="24.04").reason
        == "unwrap_failed"
    )


# -- Retention ---------------------------------------------------------------------------------------


def _point(pid, days_ago, op="op-1"):
    return {
        "id": pid,
        "operation_id": op,
        "created_at": (T0 - datetime.timedelta(days=days_ago)).isoformat(),
        "locked_until": (T0 - datetime.timedelta(days=days_ago) + datetime.timedelta(days=30)).isoformat(),
    }


def test_the_latest_point_is_always_kept():
    points = [_point("rp-a", 400)]
    assert retention.eligible(points, operations=[], now=T0) == []


def test_superseded_points_go_after_thirty_days_and_their_locks():
    points = [_point("rp-old", 90), _point("rp-mid", 45), _point("rp-new", 1)]
    assert retention.eligible(points, operations=[], now=T0) == ["rp-old"]


def test_points_of_open_failed_or_restoring_operations_are_kept():
    points = [_point("rp-old", 60, op="op-failed"), _point("rp-new", 1, op="op-2")]
    operations = [{"id": "op-failed", "state": "needs_attention"}]
    assert retention.eligible(points, operations=operations, now=T0) == []
    operations = [{"id": "op-r", "state": "restore_disks", "restore_point": {"id": "rp-old"}}]
    assert retention.eligible(points, operations=operations, now=T0) == []


def test_a_point_still_under_its_provider_lock_is_kept():
    p = _point("rp-old", 60)
    p["locked_until"] = (T0 + datetime.timedelta(days=5)).isoformat()
    assert retention.eligible([p, _point("rp-new", 1)], operations=[], now=T0) == []
