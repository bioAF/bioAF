"""The bioAF GCP enrollment service (dec-sec step 00): Google sign-in for a cloud administrator.

A bioAF-operated web service on a fixed bioAF domain (Google does not allow raw-IP OAuth redirects). It
signs the administrator in with the authorization-code flow, PKCE (S256) and a bound state, requests only
``cloud-platform`` with ``access_type=online`` (no refresh token), shows the provisioning plan, executes it
with the short-lived token held only for that request, and returns to the Installation with public values
in the URL fragment. It stores no administrator token and no secret of the Installation; production
domain, client, owner and Google verification are release gates (see the step's status).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.parse
from collections.abc import Callable

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
INSTALLATION = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class Refused(Exception):
    pass


def _https(url: object) -> str:
    if not isinstance(url, str) or len(url) > 2048:
        raise Refused("return address")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise Refused("return address")
    return url


class EnrollmentService:
    def __init__(self, *, client_id: str, redirect_uri: str, state_secret: bytes) -> None:
        self.client_id = client_id
        self.redirect_uri = _https(redirect_uri)
        self.state_secret = state_secret

    def begin(self, request: dict) -> tuple[str, dict]:
        installation = request.get("installation_id")
        if not isinstance(installation, str) or not INSTALLATION.fullmatch(installation):
            raise Refused("installation")
        return_url = _https(request.get("return_url"))
        verifier = secrets.token_urlsafe(64)
        nonce = secrets.token_urlsafe(24)
        state = (
            nonce
            + "."
            + hmac.new(self.state_secret, f"{nonce}|{installation}|{return_url}".encode(), hashlib.sha256).hexdigest()
        )
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = urllib.parse.urlencode(
            {
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "response_type": "code",
                "scope": SCOPE,
                "access_type": "online",
                "include_granted_scopes": "false",
                "prompt": "consent select_account",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
            }
        )
        session = {"verifier": verifier, "state": state, "installation_id": installation, "return_url": return_url}
        return f"{AUTH_URL}?{query}", session

    def check_callback(self, session: dict, query: dict) -> str:
        state = query.get("state")
        if not isinstance(state, str) or not hmac.compare_digest(state, session.get("state", "")):
            raise Refused("state")
        code = query.get("code")
        if not isinstance(code, str) or not code:
            raise Refused("code")
        return code

    def token_request(self, session: dict, code: str) -> dict:
        """The token exchange body (PKCE; no client secret held by the browser). The token is used once."""
        return {
            "client_id": self.client_id,
            "code": code,
            "code_verifier": session["verifier"],
            "grant_type": "authorization_code",
            "redirect_uri": self.redirect_uri,
        }

    def complete(
        self,
        return_url: str,
        *,
        portal_url: str,
        portal_public_key: str,
        recovery_public_key: str,
        admin_portal_url: str,
    ) -> str:
        values = {
            "portal_url": portal_url,
            "portal_public_key": portal_public_key,
            "recovery_public_key": recovery_public_key,
            "admin_portal_url": admin_portal_url,
            "provider": "gcp",
        }
        return _https(return_url) + "#" + urllib.parse.urlencode(values)


class ProvisioningFailed(Exception):
    def __init__(self, step: str, status: int):
        super().__init__(f"{step} failed ({status})")
        self.step = step
        self.status = status


def _service_uri(google, services: dict[str, str], name: str) -> str | None:
    url = services.get(name)
    if not url:
        return None
    status, body = google("GET", url, None)
    return body.get("uri") if status == 200 and isinstance(body, dict) else None


def _project_number(google, project: str | None) -> str | None:
    if not project:
        return None
    status, body = google("GET", f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}", None)
    name = body.get("name", "") if status == 200 and isinstance(body, dict) else ""
    return name.split("/", 1)[1] if name.startswith("projects/") else None


def _substitute(google, services: dict[str, str], body: dict) -> dict | None:
    """Replace SERVICE_URL:<name> with that service's address; None if one is not known yet."""
    text = json.dumps(body)
    for name in re.findall(r"SERVICE_URL:([a-z0-9-]+)", text):
        uri = _service_uri(google, services, name)
        if not uri:
            return None
        text = text.replace(f"SERVICE_URL:{name}", uri)
    return json.loads(text)


def _configure_urls(
    google, services: dict[str, str], project: str | None, sleep: Callable[[float], None] = time.sleep
) -> bool:
    """Give each service the addresses it verifies against; False if they are not all known yet."""
    uris = {name: _service_uri(google, services, name) for name in services}
    number = _project_number(google, project)
    if not all(uris.values()) or not number:
        return False
    region = next(iter(services.values())).split("/locations/", 1)[1].split("/", 1)[0]
    extra = {
        "BIOAF_AGENT_AUDIENCE": uris.get("bioaf-maintenance-agent", ""),
        "BIOAF_COORDINATOR_URL": uris.get("bioaf-maintenance-coordinator", ""),
        "BIOAF_IAP_AUDIENCE": f"/projects/{number}/locations/{region}/services/bioaf-maintenance-admin",
    }
    for url in services.values():
        status, service = google("GET", url, None)
        if status != 200:
            return False
        container = service["template"]["containers"][0]
        env = [e for e in container.get("env", []) if e["name"] not in extra]
        container["env"] = env + [{"name": k, "value": v} for k, v in extra.items()]
        status, answer = google("PATCH", url, service)
        if status >= 300:
            raise ProvisioningFailed("Configure the portal services' addresses", status)
        _await_operation(google, url, answer, sleep, "Configure the portal services' addresses")
    return True


OPERATION_POLL_SECONDS = 5
OPERATION_MAX_POLLS = 120


def _await_operation(google, action_url: str, answer: dict, sleep: Callable[[float], None], step: str) -> dict:
    """Wait for a Google long-running operation an action returned (Service Usage, Resource Manager, Cloud
    Run, Workflows all answer this way); a body that is not an unfinished operation is returned as is."""
    name = answer.get("name") if isinstance(answer, dict) else None
    # Unfinished operations often omit "done" entirely; only done == true means finished.
    if not isinstance(name, str) or "operations/" not in name or answer.get("done") is True:
        if isinstance(answer, dict) and answer.get("error"):
            raise ProvisioningFailed(step, 500)
        return answer
    parts = urllib.parse.urlsplit(action_url)
    version = parts.path.lstrip("/").split("/", 1)[0]
    poll = f"{parts.scheme}://{parts.netloc}/{version}/{name}"
    for _ in range(OPERATION_MAX_POLLS):
        sleep(OPERATION_POLL_SECONDS)
        status, answer = google("GET", poll, None)
        if status >= 300:
            raise ProvisioningFailed(step, status)
        if answer.get("done"):
            if answer.get("error"):
                raise ProvisioningFailed(step, 500)
            return answer
    raise ProvisioningFailed(step, 504)


def _is_bucket(resource: str) -> bool:
    return resource.startswith("https://storage.googleapis.com/storage/v1/b/")


# How each API reads a policy: Cloud Run, Secret Manager and Cloud KMS by GET with the version option as a
# query parameter; IAM (service accounts) by POST with it as a query parameter and no body; Resource Manager
# and IAP by POST with options in the body; Cloud Storage by GET on the bucket's /iam.
_POLICY_BY_GET = ("run.googleapis.com", "secretmanager.googleapis.com", "cloudkms.googleapis.com")
_POLICY_BY_POST_QUERY = ("iam.googleapis.com",)
_POLICY_BY_POST_BODY = ("cloudresourcemanager.googleapis.com", "iap.googleapis.com")


def _get_policy(google, resource: str) -> tuple[int, dict]:
    host = urllib.parse.urlsplit(resource).netloc
    if _is_bucket(resource):
        return google("GET", resource + "/iam?optionsRequestedPolicyVersion=3", None)
    if host in _POLICY_BY_GET:
        return google("GET", resource + ":getIamPolicy?options.requestedPolicyVersion=3", None)
    if host in _POLICY_BY_POST_QUERY:
        return google("POST", resource + ":getIamPolicy?options.requestedPolicyVersion=3", None)
    if host in _POLICY_BY_POST_BODY:
        return google("POST", resource + ":getIamPolicy", {"options": {"requestedPolicyVersion": 3}})
    raise ValueError(f"no known IAM policy read for {host}")


def _set_policy(google, resource: str, policy: dict) -> tuple[int, dict]:
    """Cloud Storage replaces a bucket policy with PUT on /iam and the policy itself as the body; the others
    POST :setIamPolicy with {"policy": ...}."""
    if _is_bucket(resource):
        return google("PUT", resource + "/iam", policy)
    return google("POST", resource + ":setIamPolicy", {"policy": policy})


def _enable_services(google, action, sleep: Callable[[float], None]) -> str:
    base = action.url.removesuffix(":batchEnable")
    wanted = action.body["serviceIds"]

    def disabled() -> list[str]:
        out = []
        for service in wanted:
            status, answer = google("GET", f"{base}/{service}", None)
            if status >= 300 and status != 404:
                raise ProvisioningFailed(action.description, status)
            if status == 404 or answer.get("state") != "ENABLED":
                out.append(service)
        return out

    missing = disabled()
    if not missing:
        return "exists"
    status, answer = google("POST", action.url, {"serviceIds": missing})
    if status >= 300:
        raise ProvisioningFailed(action.description, status)
    _await_operation(google, action.url, answer, sleep, action.description)
    if disabled():
        raise ProvisioningFailed(action.description, 409)
    return "created"


def _verify_isolation(google, action) -> None:
    """Every check must come back CANNOT_ACCESS. Access, or an access state Google cannot determine, stops
    enrollment and names the check: isolation is never assumed. (The deployed caller bills these calls to
    the enrollment service's own project, where Policy Troubleshooter is enabled.)"""
    for check in action.body["checks"]:
        status, answer = google(
            "POST",
            action.url,
            {
                "accessTuple": {
                    "principal": check["principal"],
                    "fullResourceName": check["resource"],
                    "permission": check["permission"],
                }
            },
        )
        state = answer.get("overallAccessState") if status < 300 and isinstance(answer, dict) else None
        if state != "CANNOT_ACCESS":
            who = check["principal"].split("@", 1)[0]
            raise ProvisioningFailed(
                f"Isolation check: {who} {'can' if state == 'CAN_ACCESS' else 'may be able to'} use "
                f"{check['permission']} on {check['resource'].rsplit('/', 1)[-1]}",
                status if status >= 300 else 409,
            )


def execute(plan: list, google, *, sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """Run the plan with the administrator's token. ``google(method, url, body) -> (status, json)``.

    Creates are skipped when their resource exists. IAM bindings are read-modify-write with the policy's
    etag and version 3 (conditions), adding one binding and dropping none. Values only known after
    creation (service addresses, the IAP service agent) are filled in as they become known; a step whose
    values are not known yet, and console steps (``guided``), are reported as deferred for the follow-up.
    Long-running operations are waited for before the next step. The first failure stops the run;
    retrying is safe.
    """
    log: list[dict] = []
    services: dict[str, str] = {}
    for action in plan:
        if action.kind == "guided":
            log.append({"kind": action.kind, "step": action.description, "outcome": "deferred"})
            continue
        if action.kind == "configure_urls":
            done = _configure_urls(google, services, action.project, sleep)
            log.append({"kind": action.kind, "step": action.description, "outcome": "updated" if done else "deferred"})
            continue
        if action.kind == "verify_isolation":
            _verify_isolation(google, action)
            log.append({"kind": action.kind, "step": action.description, "outcome": "verified"})
            continue
        if action.kind == "enable_services":
            outcome = _enable_services(google, action, sleep)
            log.append({"kind": action.kind, "step": action.description, "outcome": outcome})
            continue
        if action.kind in ("iam_binding", "run_invoker", "iap_access"):
            member = action.body["member"]
            if member == "iap-service-agent":
                number = _project_number(google, action.project)
                if not number:
                    log.append({"kind": action.kind, "step": action.description, "outcome": "deferred"})
                    continue
                member = f"serviceAccount:service-{number}@gcp-sa-iap.iam.gserviceaccount.com"
            resource = action.url.removesuffix(":setIamPolicy").removesuffix("/iam")
            if "/projects/PROJECT_NUMBER/" in resource:
                number = _project_number(google, action.project)
                if not number:
                    log.append({"kind": action.kind, "step": action.description, "outcome": "deferred"})
                    continue
                resource = resource.replace("/projects/PROJECT_NUMBER/", f"/projects/{number}/")
            status, policy = _get_policy(google, resource)
            if status >= 300:
                raise ProvisioningFailed(action.description, status)
            binding = {"role": action.body.get("role", "roles/run.invoker"), "members": [member]}
            if "condition" in action.body:
                binding["condition"] = action.body["condition"]
            bindings = list(policy.get("bindings", []))
            if binding not in bindings:
                bindings.append(binding)
            new_policy = {"bindings": bindings, "etag": policy.get("etag"), "version": 3}
            status, _ = _set_policy(google, resource, new_policy)
            if status >= 300:
                raise ProvisioningFailed(action.description, status)
            log.append({"kind": action.kind, "step": action.description, "outcome": "bound"})
            continue
        if "/services?serviceId=" in action.url and action.exists_url:
            services[action.exists_url.rsplit("/", 1)[-1]] = action.exists_url
        if action.exists_url:
            status, _ = google("GET", action.exists_url, None)
            if status == 200:
                log.append({"kind": action.kind, "step": action.description, "outcome": "exists"})
                continue
        body = _substitute(google, services, action.body)
        if body is None:
            log.append({"kind": action.kind, "step": action.description, "outcome": "deferred"})
            continue
        status, answer = google(action.method, action.url, body)
        if status >= 300:
            raise ProvisioningFailed(action.description, status)
        _await_operation(google, action.url, answer, sleep, action.description)
        log.append(
            {
                "kind": action.kind,
                "step": action.description,
                "outcome": "created" if action.method == "POST" else "updated",
            }
        )
    return log


# -- Web flow --------------------------------------------------------------------------------------------------
# Page wording and layout are placeholders pending the step's UI review; the behavior is what is tested.

COOKIE = "bioaf_enroll"
COOKIE_TTL = 900
COST_CATEGORIES = ("Snapshot storage", "Portal and coordinator services", "Recovery key", "Recovery storage")


def _sign_cookie(secret: bytes, data: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(data, sort_keys=True).encode()).decode()
    mac = hmac.new(secret, raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{mac}"


def _read_cookie(secret: bytes, header: str | None) -> dict | None:
    for part in (header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name != COOKIE or "." not in value:
            continue
        raw, mac = value.rsplit(".", 1)
        if not hmac.compare_digest(mac, hmac.new(secret, raw.encode(), hashlib.sha256).hexdigest()):
            return None
        try:
            return json.loads(base64.urlsafe_b64decode(raw))
        except ValueError:
            return None
    return None


def _params_from(request: dict, portal_image: str):
    from bioaf_maintenance.enrollment import gcp_plan

    installation = request.get("installation_id", "")
    if not INSTALLATION.fullmatch(installation or ""):
        raise Refused("installation")
    for key in ("app_project", "zone", "instance_name", "instance_id"):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", request.get(key, "") or ""):
            raise Refused(key)
    admin = request.get("recovery_admin", "")
    if not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,255}", admin or ""):
        raise Refused("recovery administrator")
    return gcp_plan.Params(
        installation_id=installation,
        app_project=request["app_project"],
        zone=request["zone"],
        instance_name=request["instance_name"],
        instance_id=request["instance_id"],
        recovery_project=f"bioaf-recovery-{installation}".lower()[:30].rstrip("-"),
        create_recovery_project=True,
        billing_account=request.get("billing_account") or None,
        parent=request.get("parent") or None,
        region=request["zone"].rsplit("-", 1)[0],
        portal_image=portal_image,
        recovery_admins=[admin],
        iap_audience_external=not request.get("parent"),
    )


class WebApp:
    """WSGI app for the enrollment service. ``token_exchange`` and ``run`` are injected (Google calls)."""

    def __init__(self, *, service: EnrollmentService, cookie_secret: bytes, portal_image: str, token_exchange, run):
        self.service = service
        self.cookie_secret = cookie_secret
        self.portal_image = portal_image
        self.token_exchange = token_exchange
        self.run = run

    def __call__(self, environ, start_response):
        method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        try:
            if method == "GET" and path == "/enroll":
                return self._show_plan(environ, start_response)
            if method == "POST" and path == "/enroll/approve":
                return self._approve(environ, start_response)
            if method == "GET" and path == "/oauth/callback":
                return self._callback(environ, start_response)
        except Refused as reason:
            return self._page(start_response, 400, f"<p>This enrollment request is not valid ({reason}).</p>")
        except ProvisioningFailed as failure:
            return self._page(
                start_response, 502, f"<p>Setup stopped at: {failure.step}. Nothing is lost; try again.</p>"
            )
        return self._page(start_response, 404, "<p>Not found.</p>")

    def _page(self, start_response, status, html, headers=()):
        body = f"<!doctype html><meta charset=utf-8><title>bioAF maintenance setup</title>{html}".encode()
        start_response(
            f"{status} {'OK' if status == 200 else 'Error'}",
            [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("Referrer-Policy", "no-referrer"),
                ("Content-Security-Policy", "default-src 'none'; form-action 'self'; style-src 'unsafe-inline'"),
                *headers,
            ],
        )
        return [body]

    def _show_plan(self, environ, start_response):
        import html as html_mod

        request = dict(urllib.parse.parse_qsl(environ.get("QUERY_STRING", "")))
        params = _params_from(request, self.portal_image)
        _https(request.get("return_url"))
        from bioaf_maintenance.enrollment import gcp_plan

        steps = "".join(f"<li>{html_mod.escape(a.description)}</li>" for a in gcp_plan.plan(params))
        costs = "".join(f"<li>{c}</li>" for c in COST_CATEGORIES)
        hidden = "".join(
            f'<input type=hidden name="{html_mod.escape(k)}" value="{html_mod.escape(v)}">' for k, v in request.items()
        )
        return self._page(
            start_response,
            200,
            (
                f"<h1>Set up bioAF maintenance</h1><p>Recovery project: {html_mod.escape(params.recovery_project)}</p>"
                f"<h2>What will be created</h2><ol>{steps}</ol><h2>Recurring costs</h2><ul>{costs}</ul>"
                f'<form method=post action="/enroll/approve">{hidden}<button>Approve and sign in with Google</button></form>'
            ),
        )

    def _approve(self, environ, start_response):
        length = int(environ.get("CONTENT_LENGTH") or 0)
        request = dict(urllib.parse.parse_qsl(environ["wsgi.input"].read(min(length, 16384)).decode()))
        _params_from(request, self.portal_image)
        url, session = self.service.begin(request)
        session["request"] = request
        cookie = (
            f"{COOKIE}={_sign_cookie(self.cookie_secret, session)}; Max-Age={COOKIE_TTL}; Path=/; "
            "HttpOnly; Secure; SameSite=Lax"
        )
        start_response("302 Found", [("Location", url), ("Set-Cookie", cookie), ("Cache-Control", "no-store")])
        return [b""]

    def _callback(self, environ, start_response):
        from bioaf_maintenance.enrollment import gcp_plan

        session = _read_cookie(self.cookie_secret, environ.get("HTTP_COOKIE"))
        if not session:
            raise Refused("session")
        query = dict(urllib.parse.parse_qsl(environ.get("QUERY_STRING", "")))
        code = self.service.check_callback(session, query)
        request = session["request"]
        params = _params_from(request, self.portal_image)
        token = self.token_exchange(self.service.token_request(session, code))
        try:
            result = self.run(gcp_plan.plan(params), token)
        finally:
            del token  # used for this request only; never stored or returned
        redirect = self.service.complete(
            session["return_url"],
            portal_url=result["portal_url"],
            portal_public_key=result.get("portal_public_key", ""),
            recovery_public_key=result.get("recovery_public_key", ""),
            admin_portal_url=result["admin_portal_url"],
        )
        clear = f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax"
        start_response("302 Found", [("Location", redirect), ("Set-Cookie", clear), ("Cache-Control", "no-store")])
        return [b""]
