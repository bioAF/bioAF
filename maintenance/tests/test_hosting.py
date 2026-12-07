"""Hosting the maintenance portal outside the VM (dec-sec step 00).

- Object-storage state with conditional writes (GCS generations / S3 conditional puts): nonces are
  create-only so a replayed agent request is refused even across portal instances.
- One router for every deployment mode: ``agent`` (public, signature-authenticated), ``admin`` (behind
  the platform's sign-in: IAP on Cloud Run, Cognito on API Gateway), ``coordinator`` (callable only by the
  maintenance identity). Each mode serves only its own routes.
- IAP's signed header is verified (ES256, audience, issuer, expiry) before an email is trusted.
- The coordinator definitions loop on the portal's tick with the maintenance identity and stop when the
  operation is finished.
"""

from __future__ import annotations

import base64
import datetime
import io
import json
import pathlib

import pytest
import yaml
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from bioaf_maintenance import hosting
from bioaf_maintenance.objectstore import MemoryBlobs, ObjectStore, PreconditionFailed

ROOT = pathlib.Path(__file__).resolve().parents[1]
T0 = datetime.datetime(2026, 12, 10, 9, 0, tzinfo=datetime.timezone.utc)


# -- Object store --------------------------------------------------------------------------------------


def test_object_store_round_trips_records_and_finds_the_open_operation():
    store = ObjectStore(MemoryBlobs())
    store.create_installation({"installation_id": "i", "admins": []})
    store.admit_operation({"id": "op-1", "state": "completed"})
    store.admit_operation({"id": "op-2", "state": "draining"})
    assert store.get_installation()["installation_id"] == "i"
    assert store.open_operation()["id"] == "op-2"
    store.add_recovery_point({"id": "rp-1", "created_at": "2026-12-01T00:00:00+00:00"})
    assert [p["id"] for p in store.list_recovery_points()] == ["rp-1"]


def test_nonces_are_create_only_across_instances():
    blobs = MemoryBlobs()
    a, b = ObjectStore(blobs), ObjectStore(blobs)
    assert a.use_nonce("abc123abc123abc1", T0) is True
    assert b.use_nonce("abc123abc123abc1", T0) is False


def test_conditional_writes_refuse_a_stale_update():
    blobs = MemoryBlobs()
    blobs.put("x", b"1", if_generation=0)
    _, gen = blobs.get("x")
    blobs.put("x", b"2", if_generation=gen)
    with pytest.raises(PreconditionFailed):
        blobs.put("x", b"3", if_generation=gen)


# -- IAP identity ------------------------------------------------------------------------------------


def _jwt(key, claims, kid="k1"):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    signing_input = f"{b64({'alg': 'ES256', 'kid': kid})}.{b64(claims)}"
    der = key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = base64.urlsafe_b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).rstrip(b"=").decode()
    return f"{signing_input}.{sig}"


@pytest.fixture
def iap():
    key = ec.generate_private_key(ec.SECP256R1())
    return key, {"k1": key.public_key()}


def _claims(**over):
    claims = {
        "aud": "/projects/1/global/backendServices/2",
        "iss": "https://cloud.google.com/iap",
        "exp": int((T0 + datetime.timedelta(minutes=5)).timestamp()),
        "iat": int(T0.timestamp()),
        "email": "admin@lab.org",
    }
    claims.update(over)
    return claims


def test_a_valid_iap_assertion_yields_the_email(iap):
    key, keys = iap
    token = _jwt(key, _claims())
    assert (
        hosting.verify_iap(token, audience="/projects/1/global/backendServices/2", keys=keys, now=T0) == "admin@lab.org"
    )


@pytest.mark.parametrize("over", [{"aud": "other"}, {"iss": "https://evil"}, {"exp": int(T0.timestamp()) - 1}])
def test_iap_assertions_with_wrong_audience_issuer_or_expiry_are_refused(iap, over):
    key, keys = iap
    token = _jwt(key, _claims(**over))
    assert hosting.verify_iap(token, audience="/projects/1/global/backendServices/2", keys=keys, now=T0) is None


def test_an_iap_assertion_signed_by_another_key_is_refused(iap):
    _, keys = iap
    other = ec.generate_private_key(ec.SECP256R1())
    token = _jwt(other, _claims())
    assert hosting.verify_iap(token, audience="/projects/1/global/backendServices/2", keys=keys, now=T0) is None


# -- Router ------------------------------------------------------------------------------------------


class FakePortal:
    def __init__(self):
        self.calls = []

    def agent_poll(self, headers, raw):
        self.calls.append(("poll", raw))
        return {}

    def agent_ack(self, headers, raw):
        return {"accepted": True}

    def agent_register(self, headers, raw):
        return {"registered": True}

    def public_keys(self):
        return {"portal_public_key": "P", "recovery_public_key": "R"}

    def status(self, email):
        self.calls.append(("status", email))
        return {"enrollment": "enrolled"}

    def start(self, email, *, kind, target):
        self.calls.append(("start", email, kind, target))
        return {"id": "op-1"}

    def resume(self, email, operation_id):
        return {"id": operation_id}

    def restore(self, email, *, point_id, confirm):
        return {"id": "op-2"}

    def tick(self, operation_id, attempt=None):
        self.calls.append(("tick", operation_id))
        return {"done": False}


def call(router, method, path, body=b"", headers=None, identity=None):
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
        "QUERY_STRING": "",
    }
    for k, v in (headers or {}).items():
        environ["HTTP_" + k.upper().replace("-", "_")] = v
    status = {}

    def start_response(s, h):
        status["code"] = int(s.split()[0])

    out = b"".join(router.wsgi(environ, start_response, identity=identity))
    return status["code"], json.loads(out or b"{}")


@pytest.mark.parametrize(
    "mode,path,allowed",
    [
        ("agent", "/agent/poll", True),
        ("agent", "/api/status", False),
        ("agent", "/coordinator/tick", False),
        ("admin", "/api/status", True),
        ("admin", "/agent/poll", False),
        ("admin", "/coordinator/tick", False),
        ("coordinator", "/coordinator/tick", True),
        ("coordinator", "/agent/poll", False),
        ("coordinator", "/api/status", False),
    ],
)
def test_each_mode_serves_only_its_routes(mode, path, allowed):
    router = hosting.Router(FakePortal(), mode=mode)
    method = "GET" if path == "/api/status" else "POST"
    body = json.dumps({"operation_id": "op-1"}).encode() if "tick" in path else b"{}"
    code, _ = call(router, method, path, body, identity="admin@lab.org")
    assert (code != 404) is allowed


def test_admin_routes_use_only_the_verified_identity():
    portal = FakePortal()
    router = hosting.Router(portal, mode="admin")
    code, _ = call(
        router,
        "POST",
        "/api/start",
        json.dumps({"kind": "os_upgrade", "target": "26.04"}).encode(),
        headers={"X-Bioaf-User": "spoofed@evil.org", "Authorization": "Bearer app-jwt"},
        identity=None,
    )
    assert code == 401
    code, _ = call(
        router,
        "POST",
        "/api/start",
        json.dumps({"kind": "os_upgrade", "target": "26.04"}).encode(),
        identity="admin@lab.org",
    )
    assert code == 200
    assert portal.calls[-1] == ("start", "admin@lab.org", "os_upgrade", "26.04")


def test_portal_errors_map_to_plain_statuses():
    from bioaf_maintenance import portal as portal_mod

    class Raising(FakePortal):
        def start(self, email, *, kind, target):
            raise portal_mod.Conflict("another maintenance operation is in progress")

        def agent_poll(self, headers, raw):
            raise portal_mod.Unauthorized("nonce")

    admin = hosting.Router(Raising(), mode="admin")
    code, body = call(admin, "POST", "/api/start", b'{"kind": "os_upgrade", "target": "26.04"}', identity="a@b.c")
    assert code == 409 and "another maintenance" in body["detail"]
    agent = hosting.Router(Raising(), mode="agent")
    code, body = call(agent, "POST", "/agent/poll", b"{}")
    assert code == 401 and body == {"detail": "unauthorized"}


def test_lambda_events_reach_the_same_router_with_the_cognito_email():
    portal = FakePortal()
    router = hosting.Router(portal, mode="admin")
    event = {
        "rawPath": "/api/status",
        "requestContext": {
            "http": {"method": "GET"},
            "authorizer": {"jwt": {"claims": {"email": "admin@lab.org", "email_verified": "true"}}},
        },
        "headers": {},
        "body": None,
        "isBase64Encoded": False,
    }
    answer = hosting.lambda_handler(router, event)
    assert answer["statusCode"] == 200
    assert portal.calls[-1] == ("status", "admin@lab.org")


# -- Coordinator definitions ----------------------------------------------------------------------------


def test_the_gcp_workflow_loops_on_tick_with_the_maintenance_identity_until_done():
    wf = yaml.safe_load((ROOT / "deploy" / "gcp" / "coordinator-workflow.yaml").read_text())
    text = json.dumps(wf)
    assert "OIDC" in text
    assert "/coordinator/tick" in text
    assert "sys.sleep" in text
    assert "done" in text
    assert "max_ticks" in text


def test_the_aws_state_machine_loops_on_tick_with_a_bounded_number_of_ticks():
    sm = json.loads((ROOT / "deploy" / "aws" / "coordinator-state-machine.json").read_text())
    states = sm["States"]
    assert states[sm["StartAt"]]["Type"] in ("Pass", "Task")
    assert any(s["Type"] == "Wait" for s in states.values())
    assert any(s["Type"] == "Choice" for s in states.values())
    tasks = [s for s in states.values() if s["Type"] == "Task"]
    assert all("Retry" in t for t in tasks)
    assert any(s["Type"] == "Fail" for s in states.values())


def test_the_agent_endpoint_publishes_the_portal_keys():
    code, body = call(hosting.Router(FakePortal(), mode="agent"), "GET", "/agent/keys")
    assert code == 200 and body == {"portal_public_key": "P", "recovery_public_key": "R"}


def test_cleanup_is_its_own_mode_and_the_coordinator_cannot_delete():
    class P(FakePortal):
        def cleanup(self):
            return {"deleted": []}

    assert call(hosting.Router(P(), mode="cleanup"), "POST", "/coordinator/cleanup")[0] == 200
    assert call(hosting.Router(P(), mode="coordinator"), "POST", "/coordinator/cleanup")[0] == 404
    assert call(hosting.Router(P(), mode="cleanup"), "POST", "/coordinator/tick", b'{"operation_id": "x"}')[0] == 404


def test_coordinator_ticks_carry_the_execution_attempt():
    seen = []

    class P(FakePortal):
        def tick(self, operation_id, attempt=None):
            seen.append((operation_id, attempt))
            return {"state": "draining", "done": False}

    router = hosting.Router(P(), mode="coordinator")
    assert call(router, "POST", "/coordinator/tick", b'{"operation_id": "op-1", "attempt": 2}')[0] == 200
    assert call(router, "POST", "/coordinator/tick", b'{"operation_id": "op-1", "attempt": "2"}')[0] == 400
    assert seen == [("op-1", 2)]


def test_both_coordinator_definitions_pass_their_attempt_to_every_tick():
    wf = (ROOT / "deploy" / "gcp" / "coordinator-workflow.yaml").read_text()
    assert "attempt: ${args.attempt}" in wf.replace("- attempt", "attempt")
    assert "attempt: ${attempt}" in wf
    sm = json.loads((ROOT / "deploy" / "aws" / "coordinator-state-machine.json").read_text())
    assert sm["States"]["Init"]["Parameters"]["attempt.$"] == "$.attempt"
    assert sm["States"]["Tick"]["Parameters"]["Payload"]["attempt.$"] == "$.attempt"
    assert sm["States"]["Count"]["Parameters"]["attempt.$"] == "$.attempt"


def test_the_retention_router_needs_only_the_store_and_the_provider():
    from bioaf_maintenance.store import MemoryStore

    deleted = []

    class Provider:
        def delete_snapshot(self, snapshot_id):
            deleted.append(snapshot_id)

    store = MemoryStore()
    old = (T0 - datetime.timedelta(days=90)).isoformat()
    mid = (T0 - datetime.timedelta(days=45)).isoformat()
    store.add_recovery_point({"id": "rp-old", "created_at": old, "locked_until": old, "disks": [{"snapshot": "s-old"}]})
    store.add_recovery_point({"id": "rp-mid", "created_at": mid, "locked_until": mid, "disks": [{"snapshot": "s-mid"}]})
    router = hosting.cleanup_router(store=store, provider=Provider(), now=lambda: T0)
    assert call(router, "POST", "/coordinator/cleanup") == (200, {"deleted": ["rp-old"]})
    assert deleted == ["s-old"]


def test_contention_in_the_store_is_a_retryable_conflict_not_a_server_error():
    from bioaf_maintenance.objectstore import Busy

    class Contended(FakePortal):
        def start(self, email, *, kind, target):
            raise Busy("installation")

    router = hosting.Router(Contended(), mode="admin")
    code, body = call(router, "POST", "/api/start", b'{"kind": "os_upgrade", "target": "26.04"}', identity="a@b.c")
    assert code == 409 and "try again" in body["detail"]


def test_a_coordinator_that_gives_up_reports_it_on_both_clouds():
    wf = (ROOT / "deploy" / "gcp" / "coordinator-workflow.yaml").read_text()
    assert "/coordinator/failed" in wf and "except:" in wf
    sm = json.loads((ROOT / "deploy" / "aws" / "coordinator-state-machine.json").read_text())
    states = sm["States"]
    assert states["Tick"]["Catch"][0]["Next"] == "ReportFailure"
    report = states["ReportFailure"]
    assert report["Parameters"]["Payload"]["failed"] is True
    assert report["Parameters"]["Payload"]["attempt.$"] == "$.attempt"
    assert any(c.get("Next") == "ReportFailure" for c in states["Finished"]["Choices"])
    assert report["Next"] == "TooLong" or states[report["Next"]]["Type"] == "Fail"


def test_the_coordinator_mode_routes_failure_reports():
    seen = []

    class P(FakePortal):
        def coordinator_failed(self, operation_id, attempt=None):
            seen.append((operation_id, attempt))
            return {"state": "stopping_vm", "done": True}

    router = hosting.Router(P(), mode="coordinator")
    assert call(router, "POST", "/coordinator/failed", b'{"operation_id": "op-1", "attempt": 3}')[0] == 200
    assert seen == [("op-1", 3)]


def test_workflow_requests_use_the_coordinator_services_root_as_the_token_audience():
    wf = yaml.safe_load((ROOT / "deploy" / "gcp" / "coordinator-workflow.yaml").read_text())
    calls = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("call") == "http.post":
                calls.append(node["args"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(wf)
    assert len(calls) == 2
    assert all(c["auth"] == {"type": "OIDC", "audience": "${args.coordinator_url}"} for c in calls)
