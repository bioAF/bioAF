"""GCP maintenance enrollment (dec-sec step 00).

The provisioning plan is the exact, ordered list of Google API calls enrollment makes with the signed-in
cloud administrator's short-lived token: a separate recovery project the bioAF app and bootstrap identities
cannot reach, the maintenance service account with narrowly scoped grants in the application project,
storage, keys, the coordinator workflow and the three portal services. The enrollment service handles the
Google sign-in (authorization code with PKCE and state) and never stores the administrator's token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse

import pytest

from bioaf_maintenance.enrollment import gcp_plan, gcp_service

PARAMS = gcp_plan.Params(
    installation_id="inst-1",
    app_project="app-p",
    zone="us-central1-a",
    instance_name="bioaf",
    instance_id="123456789",
    recovery_project="bioaf-recovery-inst-1",
    create_recovery_project=True,
    billing_account="billingAccounts/0000-1111-2222",
    parent="organizations/42",
    region="us-central1",
    portal_image="us-docker.pkg.dev/bioaf-releases/maintenance/portal@sha256:" + "a" * 64,
    recovery_admins=["admin@lab.org"],
    iap_audience_external=False,
)


@pytest.fixture(scope="module")
def plan():
    return gcp_plan.plan(PARAMS)


def _actions(plan, fragment):
    return [a for a in plan if fragment in a.url]


def test_the_recovery_project_is_created_under_the_chosen_parent_and_billing(plan):
    create = _actions(plan, "cloudresourcemanager.googleapis.com/v3/projects")[0]
    assert create.body["projectId"] == "bioaf-recovery-inst-1"
    assert create.body["parent"] == "organizations/42"
    billing = _actions(plan, "/billingInfo")[0]
    assert billing.body["billingAccountName"] == "billingAccounts/0000-1111-2222"
    assert plan.index(create) < plan.index(billing)


def test_the_app_and_bootstrap_identities_are_denied_everything_in_the_recovery_project(plan):
    deny = _actions(plan, "iam.googleapis.com/v2/policies")[0]
    text = json.dumps(deny.body)
    assert "bioaf-app@app-p.iam.gserviceaccount.com" in text
    assert "bioaf-bootstrap@app-p.iam.gserviceaccount.com" in text
    for service in ("iam", "storage", "cloudkms", "secretmanager", "compute", "run", "workflows"):
        assert f"{service}.googleapis.com/*" in text


def test_maintenance_grants_in_the_application_project_are_scoped_to_the_vm_and_its_zone(plan):
    grants = [a for a in plan if a.kind == "iam_binding" and a.project == "app-p"]
    assert grants
    for g in grants:
        member = g.body["member"]
        assert member == "serviceAccount:bioaf-maintenance@bioaf-recovery-inst-1.iam.gserviceaccount.com"
        assert g.body["role"] not in ("roles/owner", "roles/editor", "roles/compute.admin", "roles/iam.securityAdmin")
        assert "condition" in g.body
        assert "bioaf" in g.body["condition"]["expression"]


def test_nothing_grants_the_app_identity_any_role(plan):
    assert "bioaf-app@" not in json.dumps([a.body for a in plan if a.kind == "iam_binding"])


def test_the_bundle_key_is_an_oaep_decrypt_key_and_the_bucket_is_private(plan):
    key = _actions(plan, "/cryptoKeys?cryptoKeyId=")[0]
    assert key.body["purpose"] == "ASYMMETRIC_DECRYPT"
    assert key.body["versionTemplate"]["algorithm"] == "RSA_DECRYPT_OAEP_3072_SHA256"
    bucket = _actions(plan, "storage/v1/b?project=")[0]
    assert bucket.body["iamConfiguration"]["publicAccessPrevention"] == "enforced"
    assert bucket.body["iamConfiguration"]["uniformBucketLevelAccess"]["enabled"] is True
    assert bucket.body["versioning"]["enabled"] is True


def test_three_portal_services_from_the_pinned_image_with_the_right_access(plan):
    services = _actions(
        plan, "run.googleapis.com/v2/projects/bioaf-recovery-inst-1/locations/us-central1/services?serviceId="
    )
    modes = {}
    for s in services:
        container = s.body["template"]["containers"][0]
        assert container["image"] == PARAMS.portal_image
        env = {e["name"]: e["value"] for e in container["env"]}
        modes[env["BIOAF_PORTAL_MODE"]] = s
        expected = "bioaf-maintenance-cleanup" if env["BIOAF_PORTAL_MODE"] == "cleanup" else "bioaf-maintenance"
        assert s.body["template"]["serviceAccount"] == f"{expected}@bioaf-recovery-inst-1.iam.gserviceaccount.com"
    assert set(modes) == {"agent", "admin", "coordinator", "cleanup"}
    assert modes["admin"].body.get("iapEnabled") is True
    invokers = [a for a in plan if a.kind == "run_invoker"]
    by_service = {a.body["service"]: a.body["member"] for a in invokers}
    assert by_service["bioaf-maintenance-agent"] == "allUsers"
    assert by_service["bioaf-maintenance-coordinator"].startswith("serviceAccount:bioaf-maintenance@")


def test_recovery_administrators_get_iap_access_only(plan):
    iap = [a for a in plan if a.kind == "iap_access"]
    assert [a.body["member"] for a in iap] == ["user:admin@lab.org"]
    assert iap[0].body["role"] == "roles/iap.httpsResourceAccessor"


def test_every_create_is_idempotent(plan):
    assert all(
        a.exists_url or a.method != "POST" or a.kind in ("iam_binding", "run_invoker", "iap_access", "deny")
        for a in plan
    )


def test_external_or_no_organization_audiences_need_a_guided_custom_oauth_client():
    external = gcp_plan.plan(gcp_plan.Params(**{**PARAMS.__dict__, "iap_audience_external": True, "parent": None}))
    steps = [a for a in external if a.kind == "guided"]
    assert steps and "OAuth" in steps[0].description


# -- The enrollment service's Google sign-in ---------------------------------------------------------------


@pytest.fixture
def service():
    return gcp_service.EnrollmentService(
        client_id="client.apps.googleusercontent.com",
        redirect_uri="https://enroll.bioaf.example/oauth/callback",
        state_secret=b"s" * 32,
    )


def test_sign_in_uses_pkce_and_a_bound_state_and_the_narrow_scope(service):
    url, session = service.begin(
        {"installation_id": "inst-1", "return_url": "https://203.0.113.7/settings/host-maintenance"}
    )
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert q["code_challenge_method"] == "S256"
    assert (
        q["code_challenge"]
        == base64.urlsafe_b64encode(hashlib.sha256(session["verifier"].encode()).digest()).rstrip(b"=").decode()
    )
    assert q["scope"] == "https://www.googleapis.com/auth/cloud-platform"
    assert q["redirect_uri"] == "https://enroll.bioaf.example/oauth/callback"
    assert q["access_type"] == "online"
    assert q["state"] == session["state"]


def test_the_callback_refuses_a_mismatched_state(service):
    _, session = service.begin({"installation_id": "inst-1", "return_url": "https://203.0.113.7/x"})
    with pytest.raises(gcp_service.Refused):
        service.check_callback(session, {"state": "other", "code": "c"})
    assert service.check_callback(session, {"state": session["state"], "code": "c"}) == "c"


@pytest.mark.parametrize(
    "url", ["http://203.0.113.7/x", "https://user:pw@host/x", "javascript:alert(1)", "https://host/x#frag"]
)
def test_return_addresses_must_be_plain_https(service, url):
    with pytest.raises(gcp_service.Refused):
        service.begin({"installation_id": "inst-1", "return_url": url})


def test_the_completion_redirect_carries_only_public_values(service):
    redirect = service.complete(
        "https://203.0.113.7/settings/host-maintenance",
        portal_url="https://bioaf-maintenance-agent-xyz.a.run.app",
        portal_public_key="-----BEGIN PUBLIC KEY-----\nAAA\n-----END PUBLIC KEY-----\n",
        recovery_public_key="-----BEGIN PUBLIC KEY-----\nBBB\n-----END PUBLIC KEY-----\n",
        admin_portal_url="https://bioaf-maintenance-admin-xyz.a.run.app",
    )
    assert redirect.startswith("https://203.0.113.7/settings/host-maintenance#")
    fragment = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(redirect).fragment))
    assert set(fragment) == {"portal_url", "portal_public_key", "recovery_public_key", "admin_portal_url", "provider"}
    assert "token" not in redirect and "code" not in fragment


# -- Executing the plan ------------------------------------------------------------------------------------


class FakeGoogle:
    def __init__(self, existing=()):
        self.existing = set(existing)
        self.calls = []
        self.policies = {}

    def __call__(self, method, url, body=None):
        self.calls.append((method, url, body))
        if method == "GET":
            return (200, {}) if url in self.existing else (404, {})
        if url.endswith(":getIamPolicy"):
            return 200, self.policies.get(
                url.replace(":getIamPolicy", ""), {"bindings": [], "etag": "e0", "version": 3}
            )
        if url.endswith(":setIamPolicy"):
            self.policies[url.replace(":setIamPolicy", "")] = body["policy"]
            return 200, body["policy"]
        return 200, {}


def test_execution_skips_what_exists_and_merges_iam_bindings_without_dropping_others():
    plan = gcp_plan.plan(PARAMS)
    exists = next(a for a in plan if a.kind == "create").exists_url
    google = FakeGoogle(existing={exists})
    google.policies["https://cloudresourcemanager.googleapis.com/v3/projects/app-p"] = {
        "bindings": [{"role": "roles/viewer", "members": ["user:keep@lab.org"]}],
        "etag": "e1",
        "version": 3,
    }
    log = gcp_service.execute(plan, google)
    created_urls = [u for m, u, _ in google.calls if m == "POST" and not u.endswith("IamPolicy")]
    assert plan[0].url not in created_urls
    app_policy = google.policies["https://cloudresourcemanager.googleapis.com/v3/projects/app-p"]
    assert {"role": "roles/viewer", "members": ["user:keep@lab.org"]} in app_policy["bindings"]
    assert any(
        b["role"] == "projects/app-p/roles/bioafHostMaintenance" and "condition" in b for b in app_policy["bindings"]
    )
    assert app_policy["version"] == 3
    assert [entry["outcome"] for entry in log if entry["kind"] == "guided"] == []
    assert all(entry["outcome"] in ("created", "exists", "updated", "bound", "deferred") for entry in log)


def test_execution_stops_at_the_first_failure_and_reports_it():
    plan = gcp_plan.plan(PARAMS)

    def failing(method, url, body=None):
        if method == "GET":
            return 404, {}
        return 403, {"error": {"status": "PERMISSION_DENIED"}}

    with pytest.raises(gcp_service.ProvisioningFailed) as err:
        gcp_service.execute(plan, failing)
    assert err.value.step == plan[0].description


def test_only_the_retention_identity_may_delete_recovery_snapshots(plan):
    roles = {
        a.body["roleId"]: a.body["role"]["includedPermissions"]
        for a in plan
        if a.url.endswith("/roles") and "roleId" in a.body
    }
    assert "compute.snapshots.delete" in roles["bioafRecoveryCleanup"]
    assert "compute.snapshots.delete" not in roles["bioafRecoverySnapshots"]
    assert all("compute.snapshots.delete" not in perms for rid, perms in roles.items() if rid != "bioafRecoveryCleanup")
    maint = [
        a for a in plan if a.kind == "iam_binding" and a.body["member"].startswith("serviceAccount:bioaf-maintenance@")
    ]
    assert not any(a.body["role"] in ("roles/compute.storageAdmin", "roles/compute.admin") for a in maint)


class ServiceGoogle(FakeGoogle):
    """Answers service and project lookups the way Cloud Run and Resource Manager do."""

    def __call__(self, method, url, body=None):
        if method == "GET" and "/services/bioaf-maintenance-" in url and url in self.existing:
            name = url.rsplit("/", 1)[-1]
            return 200, {"uri": f"https://{name}-xyz.a.run.app", "template": {"containers": [{"env": []}]}}
        if method == "GET" and url.endswith("/v3/projects/bioaf-recovery-inst-1"):
            return 200, {"name": "projects/987654321"}
        return super().__call__(method, url, body)


def test_execution_fills_in_service_addresses_the_iap_agent_and_the_verification_urls():
    plan = gcp_plan.plan(PARAMS)
    services = {a.exists_url for a in plan if "/services/bioaf-maintenance-" in (a.exists_url or "")}
    google = ServiceGoogle(existing=services)
    gcp_service.execute(plan, google)
    scheduler = [b for m, u, b in google.calls if m == "POST" and u.endswith("/jobs")]
    assert scheduler[0]["httpTarget"]["uri"] == "https://bioaf-maintenance-cleanup-xyz.a.run.app/coordinator/cleanup"
    admin_policy = google.policies[
        "https://run.googleapis.com/v2/projects/bioaf-recovery-inst-1/locations/us-central1/services/bioaf-maintenance-admin"
    ]
    members = {m for b in admin_policy["bindings"] for m in b["members"]}
    assert "serviceAccount:service-987654321@gcp-sa-iap.iam.gserviceaccount.com" in members
    patches = {u.rsplit("/", 1)[-1]: b for m, u, b in google.calls if m == "PATCH"}
    env = {e["name"]: e["value"] for e in patches["bioaf-maintenance-agent"]["template"]["containers"][0]["env"]}
    assert env["BIOAF_AGENT_AUDIENCE"] == "https://bioaf-maintenance-agent-xyz.a.run.app"
    env = {e["name"]: e["value"] for e in patches["bioaf-maintenance-admin"]["template"]["containers"][0]["env"]}
    assert env["BIOAF_IAP_AUDIENCE"] == "/projects/987654321/locations/us-central1/services/bioaf-maintenance-admin"
    assert env["BIOAF_COORDINATOR_URL"] == "https://bioaf-maintenance-coordinator-xyz.a.run.app"


# -- The enrollment service's web flow ---------------------------------------------------------------------


def _wsgi(app, method, path, *, query="", cookie=None, body=b""):
    import io

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "wsgi.input": io.BytesIO(body),
        "CONTENT_LENGTH": str(len(body)),
    }
    if cookie:
        environ["HTTP_COOKIE"] = cookie
    out = {}

    def start_response(status, headers):
        out["status"] = int(status.split()[0])
        out["headers"] = dict(headers)

    out["body"] = b"".join(app(environ, start_response)).decode()
    return out


ENROLL_QUERY = urllib.parse.urlencode(
    {
        "installation_id": "inst-1",
        "app_project": "app-p",
        "zone": "us-central1-a",
        "instance_name": "bioaf",
        "instance_id": "123456789",
        "recovery_admin": "admin@lab.org",
        "return_url": "https://203.0.113.7/settings/host-maintenance",
    }
)


@pytest.fixture
def web():
    calls = []

    def token_exchange(body):
        calls.append(body)
        return "ya29.short-lived"

    executed = []

    def run(plan, token):
        executed.append((len(plan), token))
        return {
            "portal_url": "https://bioaf-maintenance-agent-xyz.a.run.app",
            "admin_portal_url": "https://bioaf-maintenance-admin-xyz.a.run.app",
        }

    app = gcp_service.WebApp(
        service=gcp_service.EnrollmentService(
            client_id="c", redirect_uri="https://enroll.bioaf.example/oauth/callback", state_secret=b"s" * 32
        ),
        cookie_secret=b"k" * 32,
        portal_image=PARAMS.portal_image,
        token_exchange=token_exchange,
        run=run,
    )
    return app, calls, executed


def test_the_plan_is_shown_before_any_sign_in(web):
    app, calls, executed = web
    page = _wsgi(app, "GET", "/enroll", query=ENROLL_QUERY)
    assert page["status"] == 200
    assert "bioaf-recovery-inst-1" in page["body"]
    assert "Snapshot storage" in page["body"]
    assert calls == [] and executed == []


def test_approving_signs_in_with_google_and_keeps_the_session_in_a_signed_cookie(web):
    app, *_ = web
    start = _wsgi(app, "POST", "/enroll/approve", body=ENROLL_QUERY.encode())
    assert start["status"] == 302
    assert start["headers"]["Location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    cookie = start["headers"]["Set-Cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Lax" in cookie


def test_the_callback_runs_the_plan_with_the_token_once_and_returns_public_values(web):
    app, calls, executed = web
    start = _wsgi(app, "POST", "/enroll/approve", body=ENROLL_QUERY.encode())
    cookie = start["headers"]["Set-Cookie"].split(";")[0]
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(start["headers"]["Location"]).query))["state"]
    done = _wsgi(
        app, "GET", "/oauth/callback", query=urllib.parse.urlencode({"state": state, "code": "abc"}), cookie=cookie
    )
    assert done["status"] == 302
    assert done["headers"]["Location"].startswith("https://203.0.113.7/settings/host-maintenance#")
    assert "ya29" not in done["headers"]["Location"] and "ya29" not in done["body"]
    assert executed and executed[0][1] == "ya29.short-lived"
    assert "Max-Age=0" in done["headers"]["Set-Cookie"]


def test_a_forged_or_missing_session_cookie_is_refused(web):
    app, calls, executed = web
    refused = _wsgi(app, "GET", "/oauth/callback", query="state=x&code=y", cookie="bioaf_enroll=forged")
    assert refused["status"] == 400
    assert calls == [] and executed == []
