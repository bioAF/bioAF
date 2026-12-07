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


def _host(url):
    return urllib.parse.urlsplit(url).hostname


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
        if "condition" not in g.body:
            # Listing is checked against the project and cannot be scoped by name; it must only read.
            role_id = g.body["role"].rsplit("/", 1)[-1]
            perms = next(a.body["role"]["includedPermissions"] for a in plan if a.body.get("roleId") == role_id)
            assert all(perm.endswith(".list") for perm in perms)
            continue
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
        a.exists_url
        or a.method != "POST"
        or a.kind in ("iam_binding", "run_invoker", "iap_access", "deny", "enable_services", "verify_isolation")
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
        if url == "https://policytroubleshooter.googleapis.com/v3/iam:troubleshoot":
            return 200, {"overallAccessState": "CANNOT_ACCESS"}
        if url.split("?")[0].endswith("/iam") and _host(url) == "storage.googleapis.com":
            key = url.split("?")[0].removesuffix("/iam")
            if method == "PUT":
                self.policies[key] = body
                return 200, body
            return 200, self.policies.get(key, {"bindings": [], "etag": "e0", "version": 3})
        if url.split("?")[0].endswith(":getIamPolicy"):
            return 200, self.policies.get(
                url.split("?")[0].replace(":getIamPolicy", ""), {"bindings": [], "etag": "e0", "version": 3}
            )
        if method == "GET":
            if _host(url) == "serviceusage.googleapis.com":
                return 200, {"state": "ENABLED"}
            return (200, {}) if url in self.existing else (404, {})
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
    assert all(entry["outcome"] in ("created", "exists", "updated", "bound", "deferred", "verified") for entry in log)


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


# -- Review fixes: identity scope, API enablement, IAM policy reads -------------------------------------------


def test_the_maintenance_identity_may_sign_only_as_itself(plan):
    grants = [a for a in plan if a.kind == "iam_binding" and a.body["role"] == "roles/iam.serviceAccountTokenCreator"]
    assert grants, "bundle upload URLs are signed through IAM as the maintenance identity"
    sa = "bioaf-maintenance@bioaf-recovery-inst-1.iam.gserviceaccount.com"
    assert all(
        a.url == f"https://iam.googleapis.com/v1/projects/bioaf-recovery-inst-1/serviceAccounts/{sa}:setIamPolicy"
        for a in grants
    )
    assert all(a.body["member"] == f"serviceAccount:{sa}" for a in grants)


def test_no_project_wide_grant_lets_one_identity_act_as_another(plan):
    impersonation = {
        "roles/iam.serviceAccountTokenCreator",
        "roles/iam.serviceAccountUser",
        "roles/iam.serviceAccountKeyAdmin",
        "roles/iam.workloadIdentityUser",
        "roles/iam.serviceAccountOpenIdTokenCreator",
    }
    project_wide = [
        a
        for a in plan
        if a.kind == "iam_binding" and a.url.endswith(":setIamPolicy") and "/serviceAccounts/" not in a.url
    ]
    assert not [a.body["role"] for a in project_wide if a.body["role"] in impersonation]


class ServiceUsage(FakeGoogle):
    """Service Usage as it behaves: a lookup answers 200 for disabled services too; enabling is an operation."""

    def __init__(self, states, polls_until_done=2, enables=True):
        super().__init__()
        self.states = dict(states)
        self.polls = polls_until_done
        self.enables = enables

    def __call__(self, method, url, body=None):
        if "serviceusage.googleapis.com" not in url:
            return super().__call__(method, url, body)
        self.calls.append((method, url, body))
        if method == "GET" and "/services/" in url:
            return 200, {"name": url.split("/v1/", 1)[1], "state": self.states.get(url.rsplit("/", 1)[-1], "DISABLED")}
        if method == "POST" and url.endswith("services:batchEnable"):
            self.requested = body["serviceIds"]
            return 200, {"name": "operations/acf.enable", "done": False}
        if method == "GET" and url.endswith("/v1/operations/acf.enable"):
            self.polls -= 1
            if self.polls > 0:
                return 200, {"name": "operations/acf.enable", "done": False}
            if self.enables:
                self.states.update({s: "ENABLED" for s in self.requested})
            return 200, {"name": "operations/acf.enable", "done": True, "response": {}}
        raise AssertionError((method, url))


def _enable_only(plan):
    return [a for a in plan if a.kind == "enable_services"]


def test_disabled_services_are_enabled_and_waited_for_even_though_their_lookup_succeeds(plan):
    google = ServiceUsage({"run.googleapis.com": "DISABLED"})
    sleeps = []
    log = gcp_service.execute(_enable_only(plan), google, sleep=sleeps.append)
    assert set(google.requested) == {f"{a}.googleapis.com" for a in gcp_plan.APIS}
    assert sleeps, "the enablement operation was waited for"
    assert all(google.states[s] == "ENABLED" for s in google.requested)
    assert log[-1]["outcome"] == "created"


def test_only_services_not_yet_enabled_are_requested(plan):
    enabled = {f"{a}.googleapis.com": "ENABLED" for a in gcp_plan.APIS}
    google = ServiceUsage(dict(enabled, **{"workflows.googleapis.com": "DISABLED"}))
    gcp_service.execute(_enable_only(plan), google, sleep=lambda s: None)
    assert google.requested == ["workflows.googleapis.com"]
    google = ServiceUsage(enabled)
    log = gcp_service.execute(_enable_only(plan), google, sleep=lambda s: None)
    assert not any(u.endswith("batchEnable") for _, u, _ in google.calls)
    assert log[-1]["outcome"] == "exists"


def test_enablement_that_finishes_without_enabling_stops_the_run(plan):
    google = ServiceUsage({}, enables=False)
    with pytest.raises(gcp_service.ProvisioningFailed):
        gcp_service.execute(_enable_only(plan), google, sleep=lambda s: None)


def test_cloud_run_and_service_account_policies_are_read_the_way_each_api_expects():
    reads = []

    class Google(FakeGoogle):
        def __call__(self, method, url, body=None):
            if ":getIamPolicy" in url:
                reads.append(
                    (method, url.split("?")[0].rsplit("/", 1)[-1], url.split("?")[1] if "?" in url else "", body)
                )
                return 200, {"bindings": [], "etag": "e0", "version": 3}
            return super().__call__(method, url, body)

    plan = [
        a
        for a in gcp_plan.plan(PARAMS)
        if a.kind in ("iam_binding", "run_invoker")
        and (_host(a.url) == "run.googleapis.com" or "/serviceAccounts/" in a.url)
    ]
    gcp_service.execute(plan, Google())
    run = [r for r in reads if r[1].startswith("bioaf-maintenance-") and "@" not in r[1]]
    sa = [r for r in reads if "@" in r[1]]
    assert run and all(m == "GET" and q == "options.requestedPolicyVersion=3" and b is None for m, _, q, b in run)
    assert sa and all(m == "POST" and q == "options.requestedPolicyVersion=3" and b is None for m, _, q, b in sa)


def test_bucket_policies_use_cloud_storages_own_iam_calls():
    calls = []

    class Google(FakeGoogle):
        def __call__(self, method, url, body=None):
            if _host(url) == "storage.googleapis.com" and "/iam" in url:
                calls.append((method, url, body))
                if method == "GET":
                    return 200, {
                        "bindings": [{"role": "roles/storage.legacyBucketOwner", "members": ["projectOwner:p"]}],
                        "etag": "CAE=",
                    }
                return 200, body
            return super().__call__(method, url, body)

    plan = [a for a in gcp_plan.plan(PARAMS) if a.url.endswith("/iam")]
    assert plan
    gcp_service.execute(plan, Google())
    gets = [c for c in calls if c[0] == "GET"]
    puts = [c for c in calls if c[0] == "PUT"]
    assert gets and all(u.endswith("/iam?optionsRequestedPolicyVersion=3") and b is None for _, u, b in gets)
    assert len(puts) == len(plan) and all(u.endswith("/iam") for _, u, _ in puts)
    body = puts[-1][2]
    assert "policy" not in body and body["etag"] == "CAE=" and body["version"] == 3
    assert {"role": "roles/storage.legacyBucketOwner", "members": ["projectOwner:p"]} in body["bindings"]
    assert not any(":getIamPolicy" in u or ":setIamPolicy" in u for _, u, _ in calls)


def test_an_operation_without_a_done_field_is_unfinished_and_is_waited_for():
    polls = []

    def google(method, url, body=None):
        if method == "GET" and url == "https://cloudresourcemanager.googleapis.com/v3/projects/bioaf-recovery-inst-1":
            return 404, {}
        if method == "POST" and url == "https://cloudresourcemanager.googleapis.com/v3/projects":
            return 200, {"name": "operations/cp.123"}
        if method == "GET" and url.endswith("/v3/operations/cp.123"):
            polls.append(url)
            return 200, (
                {"name": "operations/cp.123", "done": True, "response": {}}
                if len(polls) > 1
                else {"name": "operations/cp.123"}
            )
        raise AssertionError((method, url))

    create = [a for a in gcp_plan.plan(PARAMS) if a.description == "Create the recovery project"]
    sleeps = []
    gcp_service.execute(create, google, sleep=sleeps.append)
    assert len(polls) == 2 and len(sleeps) == 2


def test_a_finished_resource_is_not_mistaken_for_an_operation():
    def google(method, url, body=None):
        if method == "GET":
            return 404, {}
        return 200, {"name": "projects/rec/serviceAccounts/bioaf-maintenance@rec.iam.gserviceaccount.com"}

    sa = [a for a in gcp_plan.plan(PARAMS) if a.url.endswith("/serviceAccounts")][:1]
    gcp_service.execute(sa, google, sleep=lambda s: (_ for _ in ()).throw(AssertionError("no wait expected")))


def test_recovery_administrators_are_granted_access_on_the_iap_resource_for_the_admin_service():
    iap = [a for a in gcp_plan.plan(PARAMS) if a.kind == "iap_access"]
    assert all(
        a.url
        == "https://iap.googleapis.com/v1/projects/PROJECT_NUMBER/iap_web/cloud_run-us-central1/services/bioaf-maintenance-admin:setIamPolicy"
        for a in iap
    )
    google = ServiceGoogle()
    log = gcp_service.execute(iap, google)
    resource = "https://iap.googleapis.com/v1/projects/987654321/iap_web/cloud_run-us-central1/services/bioaf-maintenance-admin"
    assert {"role": "roles/iap.httpsResourceAccessor", "members": ["user:admin@lab.org"]} in google.policies[resource][
        "bindings"
    ]
    assert log[-1]["outcome"] == "bound"
    run_policy = "https://run.googleapis.com/v2/projects/bioaf-recovery-inst-1/locations/us-central1/services/bioaf-maintenance-admin"
    assert "roles/iap.httpsResourceAccessor" not in json.dumps(google.policies.get(run_policy, {}))


# How each Google API reads a resource's IAM policy (method, where the version option goes).
POLICY_READS = {
    "cloudresourcemanager.googleapis.com": ("POST", "body"),
    "iap.googleapis.com": ("POST", "body"),
    "iam.googleapis.com": ("POST", "query"),
    "run.googleapis.com": ("GET", "query"),
    "secretmanager.googleapis.com": ("GET", "query"),
    "cloudkms.googleapis.com": ("GET", "query"),
    "storage.googleapis.com": ("GET", "storage"),
}


def test_every_policy_in_the_plan_is_read_the_way_its_api_requires():
    reads = []

    class Google(ServiceGoogle):
        def __call__(self, method, url, body=None):
            path = url.split("?")[0]
            if path.endswith(":getIamPolicy") or (path.endswith("/iam") and method == "GET"):
                reads.append((method, url, body))
                return 200, {"bindings": [], "etag": "e0", "version": 3}
            return super().__call__(method, url, body)

    actions = [a for a in gcp_plan.plan(PARAMS) if a.kind in ("iam_binding", "run_invoker", "iap_access")]
    hosts = {urllib.parse.urlsplit(a.url).netloc for a in actions}
    assert hosts <= set(POLICY_READS), hosts - set(POLICY_READS)
    gcp_service.execute(actions, Google())
    assert {urllib.parse.urlsplit(u).netloc for _, u, _ in reads} == hosts
    for method, url, body in reads:
        want, where = POLICY_READS[urllib.parse.urlsplit(url).netloc]
        assert method == want, url
        if where == "body":
            assert body == {"options": {"requestedPolicyVersion": 3}} and "?" not in url, url
        elif where == "query":
            assert body is None and url.endswith(":getIamPolicy?options.requestedPolicyVersion=3"), url
        else:
            assert body is None and url.endswith("/iam?optionsRequestedPolicyVersion=3"), url


def test_every_google_api_the_portal_calls_is_enabled_including_iam_credentials_for_signed_urls():
    import pathlib
    import re

    root = pathlib.Path(gcp_plan.__file__).resolve().parents[1]
    called = set()
    for path in [*root.glob("*.py"), *root.glob("providers/*.py")]:
        called |= set(re.findall(r"https://([a-z0-9]+)\.googleapis\.com", path.read_text()))
    called -= {"www"}  # Google's public certificates, not an API
    # Bundle upload URLs are V4-signed through IAM Credentials signBlob (no key file).
    called.add("iamcredentials")
    assert called <= set(gcp_plan.APIS), called - set(gcp_plan.APIS)


def test_portal_service_request_timeouts_bound_what_a_request_can_outlive(plan):
    from bioaf_maintenance import portal

    services = {a.url.rsplit("=", 1)[-1]: a.body for a in plan if "/services?serviceId=" in a.url}
    timeout = {name: int(body["template"]["timeout"].rstrip("s")) for name, body in services.items()}
    # Retention cannot outlive its claim: the platform ends the request before the claim can lapse.
    assert timeout["bioaf-maintenance-cleanup"] <= portal.RETENTION_WORK_LIMIT.total_seconds()
    # A tick may wait up to 15 minutes on a Compute Engine operation and must not be cut off first.
    assert timeout["bioaf-maintenance-coordinator"] > 900


def test_the_retention_schedule_uses_the_cleanup_services_root_as_the_token_audience():
    plan = gcp_plan.plan(PARAMS)
    services = {a.exists_url for a in plan if "/services/bioaf-maintenance-" in (a.exists_url or "")}
    google = ServiceGoogle(existing=services)
    gcp_service.execute(plan, google)
    job = next(b for m, u, b in google.calls if m == "POST" and u.endswith("/jobs"))
    assert job["httpTarget"]["oidcToken"]["audience"] == "https://bioaf-maintenance-cleanup-xyz.a.run.app"


# -- Isolation is verified, not assumed -------------------------------------------------------------------------

TROUBLESHOOT = "https://policytroubleshooter.googleapis.com/v3/iam:troubleshoot"
APP = "bioaf-app@app-p.iam.gserviceaccount.com"
BOOTSTRAP = "bioaf-bootstrap@app-p.iam.gserviceaccount.com"


def test_enrollment_ends_by_verifying_the_app_and_bootstrap_identities_are_shut_out(plan):
    verify = plan[-1] if plan[-1].kind == "verify_isolation" else next(a for a in plan if a.kind == "verify_isolation")
    assert plan.index(verify) > max(i for i, a in enumerate(plan) if a.kind in ("deny", "iam_binding", "create"))
    checks = {(c["principal"], c["resource"], c["permission"]) for c in verify.body["checks"]}
    rec, sa = "bioaf-recovery-inst-1", "bioaf-maintenance@bioaf-recovery-inst-1.iam.gserviceaccount.com"
    cleanup = "bioaf-maintenance-cleanup@bioaf-recovery-inst-1.iam.gserviceaccount.com"
    for who in (APP, BOOTSTRAP):
        assert (who, f"//cloudresourcemanager.googleapis.com/projects/{rec}", "compute.snapshots.delete") in checks
        assert (
            who,
            "//storage.googleapis.com/projects/_/buckets/bioaf-recovery-inst-1",
            "storage.objects.delete",
        ) in checks
        for identity in (sa, cleanup):
            for permission in (
                "iam.serviceAccounts.getAccessToken",
                "iam.serviceAccounts.actAs",
                "iam.serviceAccountKeys.create",
            ):
                assert (who, f"//iam.googleapis.com/projects/{rec}/serviceAccounts/{identity}", permission) in checks
        assert any(c[0] == who and "secretmanager" in c[1] for c in checks)
        assert any(c[0] == who and "cloudkms" in c[1] for c in checks)
        assert any(c[0] == who and "workflows" in c[1] for c in checks)


class Troubleshooter(FakeGoogle):
    def __init__(self, can=()):
        super().__init__()
        self.can = set(can)
        self.asked = []

    def __call__(self, method, url, body=None):
        if url == TROUBLESHOOT:
            t = body["accessTuple"]
            self.asked.append((t["principal"], t["fullResourceName"], t["permission"]))
            state = (
                self.can.get(t["permission"], "CAN_ACCESS")
                if isinstance(self.can, dict)
                else ("CAN_ACCESS" if t["permission"] in self.can else "CANNOT_ACCESS")
            )
            return 200, {"overallAccessState": state}
        return super().__call__(method, url, body)


def _verify_only():
    return [a for a in gcp_plan.plan(PARAMS) if a.kind == "verify_isolation"]


def test_verification_passes_only_when_every_check_cannot_access():
    google = Troubleshooter()
    log = gcp_service.execute(_verify_only(), google)
    assert log[-1]["outcome"] == "verified"
    assert len(google.asked) == len(_verify_only()[0].body["checks"])


def test_any_access_the_app_or_bootstrap_still_has_stops_enrollment_and_names_it():
    google = Troubleshooter(can={"iam.serviceAccounts.getAccessToken"})
    with pytest.raises(gcp_service.ProvisioningFailed) as failed:
        gcp_service.execute(_verify_only(), google)
    assert "iam.serviceAccounts.getAccessToken" in failed.value.step


def test_an_access_state_that_cannot_be_determined_is_not_treated_as_isolated():
    google = Troubleshooter()
    google.can = {"compute.snapshots.delete": "UNKNOWN_INFO"}

    def answer(method, url, body=None):
        if url == TROUBLESHOOT and body["accessTuple"]["permission"] != "compute.snapshots.delete":
            return 200, {"overallAccessState": "CANNOT_ACCESS"}
        return google(method, url, body)

    with pytest.raises(gcp_service.ProvisioningFailed):
        gcp_service.execute(_verify_only(), answer)


def test_the_maintenance_identity_can_keep_the_vm_address_but_only_reserve_bioaf_named_addresses(plan):
    # Before stopping the VM the coordinator reserves an ephemeral address in place so the stop keeps it.
    roles = {
        a.body["roleId"]: a.body["role"]["includedPermissions"]
        for a in plan
        if a.url.endswith("/roles") and "roleId" in a.body
    }
    assert "compute.addresses.create" in roles["bioafHostMaintenance"]
    assert any("compute.addresses.list" in perms for perms in roles.values())
    scoped = next(
        a for a in plan if a.kind == "iam_binding" and a.body["role"] == "projects/app-p/roles/bioafHostMaintenance"
    )
    assert (
        'startsWith("projects/app-p/regions/us-central1/addresses/bioaf-ip")' in scoped.body["condition"]["expression"]
    )
    listing = [
        a
        for a in plan
        if a.kind == "iam_binding"
        and a.body["member"].startswith("serviceAccount:bioaf-maintenance@")
        and any("compute.addresses.list" in perms for rid, perms in roles.items() if a.body["role"].endswith(rid))
    ]
    assert listing and all(
        "compute.addresses.create" not in roles[b.body["role"].rsplit("/", 1)[-1]]
        for b in listing
        if "condition" not in b.body
    )
