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
import urllib.parse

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


def _configure_urls(google, services: dict[str, str], project: str | None) -> bool:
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
        status, _ = google("PATCH", url, service)
        if status >= 300:
            raise ProvisioningFailed("Configure the portal services' addresses", status)
    return True


def execute(plan: list, google) -> list[dict]:
    """Run the plan with the administrator's token. ``google(method, url, body) -> (status, json)``.

    Creates are skipped when their resource exists. IAM bindings are read-modify-write with the policy's
    etag and version 3 (conditions), adding one binding and dropping none. Values only known after
    creation (service addresses, the IAP service agent) are filled in as they become known; a step whose
    values are not known yet, and console steps (``guided``), are reported as deferred for the follow-up.
    The first failure stops the run; retrying is safe.
    """
    log: list[dict] = []
    services: dict[str, str] = {}
    for action in plan:
        if action.kind == "guided":
            log.append({"kind": action.kind, "step": action.description, "outcome": "deferred"})
            continue
        if action.kind == "configure_urls":
            done = _configure_urls(google, services, action.project)
            log.append({"kind": action.kind, "step": action.description, "outcome": "updated" if done else "deferred"})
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
            status, policy = google("POST", resource + ":getIamPolicy", {"options": {"requestedPolicyVersion": 3}})
            if status >= 300:
                raise ProvisioningFailed(action.description, status)
            binding = {"role": action.body.get("role", "roles/run.invoker"), "members": [member]}
            if "condition" in action.body:
                binding["condition"] = action.body["condition"]
            bindings = list(policy.get("bindings", []))
            if binding not in bindings:
                bindings.append(binding)
            new_policy = {"bindings": bindings, "etag": policy.get("etag"), "version": 3}
            status, _ = google("POST", resource + ":setIamPolicy", {"policy": new_policy})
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
        status, _ = google(action.method, action.url, body)
        if status >= 300:
            raise ProvisioningFailed(action.description, status)
        log.append(
            {
                "kind": action.kind,
                "step": action.description,
                "outcome": "created" if action.method == "POST" else "updated",
            }
        )
    return log
