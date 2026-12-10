"""Instance identity proofs at agent registration (dec-sec step 00).

GCP: the metadata server's identity token, an RS256 JWT from Google with ``format=full``, whose audience is
the portal and whose ``google.compute_engine`` claims name the project and instance. AWS: the instance
identity document with its RSA-SHA256 signature, verified with AWS's published regional certificate.
Either way the result is the instance ID, or None.
"""

from __future__ import annotations

import base64
import datetime
import json

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from bioaf_maintenance import identity

T0 = datetime.datetime(2026, 12, 10, 9, 0, tzinfo=datetime.timezone.utc)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@pytest.fixture
def google():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key, {"g1": key.public_key()}


def _gce_token(key, **over):
    claims = {
        "iss": "https://accounts.google.com",
        "aud": "https://agent.example.run.app",
        "exp": int((T0 + datetime.timedelta(minutes=10)).timestamp()),
        "iat": int(T0.timestamp()),
        "google": {"compute_engine": {"project_id": "app-p", "instance_id": "123456789", "zone": "us-central1-a"}},
    }
    claims.update(over)
    signing = f"{_b64(json.dumps({'alg': 'RS256', 'kid': 'g1'}).encode())}.{_b64(json.dumps(claims).encode())}"
    sig = key.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing}.{_b64(sig)}"


def test_a_gce_identity_token_for_this_portal_and_project_yields_the_instance(google):
    key, keys = google
    token = _gce_token(key)
    got = identity.verify_gce(token, audience="https://agent.example.run.app", project="app-p", keys=keys, now=T0)
    assert got == "123456789"


@pytest.mark.parametrize(
    "over",
    [
        {"aud": "https://other"},
        {"iss": "https://evil"},
        {"exp": int(T0.timestamp()) - 1},
        {"google": {"compute_engine": {"project_id": "other-p", "instance_id": "123456789"}}},
        {"google": {}},
    ],
)
def test_gce_tokens_for_another_audience_project_issuer_or_expired_are_refused(google, over):
    key, keys = google
    token = _gce_token(key, **over)
    assert (
        identity.verify_gce(token, audience="https://agent.example.run.app", project="app-p", keys=keys, now=T0) is None
    )


def test_a_gce_token_signed_by_another_key_is_refused(google):
    _, keys = google
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert (
        identity.verify_gce(
            _gce_token(other), audience="https://agent.example.run.app", project="app-p", keys=keys, now=T0
        )
        is None
    )


@pytest.fixture
def aws_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "aws-identity-test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(T0 - datetime.timedelta(days=1))
        .not_valid_after(T0 + datetime.timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    return key, cert.public_bytes(serialization.Encoding.PEM).decode()


def _aws_proof(key, **over):
    doc = {"accountId": "123456789012", "instanceId": "i-0abc", "region": "us-east-1", "pendingTime": T0.isoformat()}
    doc.update(over)
    raw = json.dumps(doc).encode()
    sig = key.sign(raw, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(
        json.dumps({"document": base64.b64encode(raw).decode(), "signature": base64.b64encode(sig).decode()}).encode()
    ).decode()


def test_an_aws_identity_document_signed_by_aws_for_this_account_yields_the_instance(aws_cert):
    key, pem = aws_cert
    assert (
        identity.verify_ec2(_aws_proof(key), account="123456789012", region="us-east-1", certificate_pem=pem)
        == "i-0abc"
    )


@pytest.mark.parametrize("over", [{"accountId": "999999999999"}, {"region": "eu-west-1"}])
def test_aws_documents_for_another_account_or_region_are_refused(aws_cert, over):
    key, pem = aws_cert
    assert (
        identity.verify_ec2(_aws_proof(key, **over), account="123456789012", region="us-east-1", certificate_pem=pem)
        is None
    )


def test_an_aws_document_with_a_forged_signature_is_refused(aws_cert):
    _, pem = aws_cert
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert (
        identity.verify_ec2(_aws_proof(other), account="123456789012", region="us-east-1", certificate_pem=pem) is None
    )
    assert identity.verify_ec2("not-base64!", account="123456789012", region="us-east-1", certificate_pem=pem) is None
