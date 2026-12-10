"""bioAF host maintenance agent (dec-sec step 00).

Runs on the application VM as ``bioaf-host-maintenance.service`` (the checkout owner; ``./bioaf`` uses
``sudo`` itself). It does not depend on Docker, so it still runs when Docker fails after an upgrade.

The agent only ever makes outbound HTTPS requests to the Installation's maintenance portal (it never
listens). Every request is signed with the agent's Ed25519 key (``host-state/maintenance/agent.key``,
readable only by the checkout owner; containers never see ``host-state/``) and, on a cloud VM, carries the
provider's instance identity proof. Every command the portal returns must be signed with the portal's key
pinned at enrollment, be for this Installation, carry a command identity not already run and an unexpired deadline,
and name one fixed step; the agent maps it to exactly one ``./bioaf host-os step`` call. No shell text,
path or free-form argument ever travels in a command.

Usage: ``python3 -I scripts/host_maintenance_agent.py <command> <repo>`` where command is one of
``keygen`` (create the key if missing and publish its public half), ``enroll`` (pin the portal offered
by bioAF and register), ``poll-once`` (one poll: run at most one command and acknowledge it), ``run``
(poll forever). Python 3.10 standard library plus the host's ``openssl``.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

STATE = os.path.join("host-state", "maintenance")
STATUS_DIR = "update-status"
OFFER_FILE = "host-maintenance-enrollment-offer.json"
PUBLIC_FILE = "host-maintenance-agent.json"
POLL_SECONDS = int(os.environ.get("BIOAF_MAINTENANCE_POLL_SECONDS", "30"))
HTTP_TIMEOUT = 20
MAX_OUTPUT = 4096
MAX_RESPONSE = 256 * 1024

OPERATION = re.compile(r"[A-Za-z0-9-]{1,64}")
COMMAND_ID = re.compile(r"[0-9a-f]{32}")
# Results kept for recently run commands, so a repeated command is answered without running it again.
RECENT_RESULTS = 32
VERSION = re.compile(r"[0-9]{2}\.[0-9]{2}")
IDENT = re.compile(r"[a-z_]{1,64}")
INSTALLATION = re.compile(r"[A-Za-z0-9._:-]{1,128}")
KINDS = ("os_upgrade", "pending_maintenance", "restore")

# Each command: its fixed step and how each argument is validated, in order.
COMMANDS: dict[str, tuple[str | None, tuple[tuple[str, re.Pattern | tuple | str], ...]]] = {
    "status": (None, ()),
    "preflight": ("preflight", (("target", VERSION),)),
    "begin": ("begin", (("kind", KINDS), ("target", VERSION))),
    "close-admission": ("close-admission", ()),
    "readiness": ("readiness", ()),
    "refuse": ("refuse", (("reason", IDENT),)),
    "quiesce": ("quiesce", ()),
    "bundle": ("bundle", ()),
    "prereq": ("prereq", ()),
    "upgrade": ("upgrade", ()),
    "apply-pending": ("apply-pending", ()),
    "validate": ("validate", ()),
    "advance": ("advance", ()),
    "finish": ("finish", (("target", VERSION),)),
    "restored": ("restored", ()),
    "upload-bundle": (None, (("stage", VERSION), ("bin_url", "storage_url"), ("json_url", "storage_url"))),
    "reboot": (None, ()),
}
# Signed upload addresses may point only at the providers' object storage endpoints.
STORAGE_HOST = re.compile(r"(storage\.googleapis\.com|[a-z0-9.-]+\.s3(\.[a-z0-9-]+)?\.amazonaws\.com)")


class Rejected(Exception):
    """A command or offer that must not run; the reason is fixed text."""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _state_dir(repo: str) -> str:
    path = os.path.join(repo, STATE)
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write_private(path: str, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp.")
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _write_public(path: str, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp.")
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _load(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _openssl(args: list[str], data: bytes | None = None) -> bytes:
    done = subprocess.run(["openssl", *args], input=data, capture_output=True, timeout=30, check=False)
    if done.returncode != 0:
        raise Rejected("a cryptographic operation failed")
    return done.stdout


# -- Keys ----------------------------------------------------------------------------------------


def keygen(repo: str) -> dict:
    state = _state_dir(repo)
    key = os.path.join(state, "agent.key")
    if not os.path.exists(key):
        pem = _openssl(["genpkey", "-algorithm", "ed25519"])
        _write_private(key, pem)
    public_pem = _openssl(["pkey", "-in", key, "-pubout"]).decode("ascii")
    der = _openssl(["pkey", "-in", key, "-pubout", "-outform", "DER"])
    info = {"schema": 1, "public_key": public_pem, "fingerprint": "sha256:" + hashlib.sha256(der).hexdigest()}
    status_dir = os.path.join(repo, STATUS_DIR)
    os.makedirs(status_dir, exist_ok=True)
    _write_public(os.path.join(status_dir, PUBLIC_FILE), (json.dumps(info, sort_keys=True) + "\n").encode())
    return info


def _sign(repo: str, message: bytes) -> str:
    key = os.path.join(repo, STATE, "agent.key")
    with tempfile.NamedTemporaryFile(dir=os.path.join(repo, STATE), prefix=".msg.") as handle:
        handle.write(message)
        handle.flush()
        signature = _openssl(["pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", handle.name])
    return base64.b64encode(signature).decode("ascii")


def _verify(public_pem: str, message: bytes, signature_b64: str) -> bool:
    try:
        signature = base64.b64decode(signature_b64, validate=True)
    except (ValueError, TypeError):
        return False
    with tempfile.TemporaryDirectory() as work:
        pub, msg, sig = (os.path.join(work, n) for n in ("pub.pem", "msg", "sig"))
        open(pub, "w").write(public_pem)
        open(msg, "wb").write(message)
        open(sig, "wb").write(signature)
        done = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", pub, "-in", msg, "-sigfile", sig],
            capture_output=True,
            timeout=30,
            check=False,
        )
    return done.returncode == 0


# -- Enrollment ----------------------------------------------------------------------------------


def _portal_url(url: object) -> str:
    if not isinstance(url, str) or len(url) > 512:
        raise Rejected("invalid portal address")
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        raise Rejected("invalid portal address")
    if parts.scheme == "https":
        return url.rstrip("/")
    if parts.scheme == "http" and os.environ.get("BIOAF_MAINTENANCE_LOOPBACK_TEST") == "1":
        try:
            if ipaddress.ip_address(parts.hostname).is_loopback:
                return url.rstrip("/")
        except ValueError:
            pass
    raise Rejected("the portal must use HTTPS")


def _storage_url(url: object) -> bool:
    if not isinstance(url, str) or len(url) > 4096:
        return False
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password or parts.fragment or not parts.hostname:
        return False
    if parts.scheme == "https" and STORAGE_HOST.fullmatch(parts.hostname):
        return True
    if parts.scheme == "http" and os.environ.get("BIOAF_MAINTENANCE_LOOPBACK_TEST") == "1":
        try:
            return ipaddress.ip_address(parts.hostname).is_loopback
        except ValueError:
            return False
    return False


def _upload(path: str, url: str) -> None:
    with open(path, "rb") as handle:
        data = handle.read()
    req = urllib.request.Request(url, data=data, method="PUT", headers={"Content-Type": "application/octet-stream"})
    try:
        with urllib.request.urlopen(req, timeout=300) as response:  # noqa: S310 - validated storage URL
            response.read(1024)
    except (OSError, urllib.error.URLError):
        raise Rejected("the recovery bundle could not be uploaded") from None


def _public_key(pem: object) -> str:
    if not isinstance(pem, str) or len(pem) > 4096 or "PRIVATE" in pem:
        raise Rejected("invalid portal key")
    if not pem.startswith("-----BEGIN PUBLIC KEY-----"):
        raise Rejected("invalid portal key")
    return pem


def _fetch_keys(portal: str) -> dict:
    try:
        with urllib.request.urlopen(portal + "/agent/keys", timeout=HTTP_TIMEOUT) as response:  # noqa: S310
            data = json.loads(response.read(MAX_RESPONSE))
    except (OSError, urllib.error.URLError, ValueError):
        raise Rejected("the portal's keys could not be fetched") from None
    if not isinstance(data, dict):
        raise Rejected("the portal's keys could not be fetched")
    return {"portal_public_key": data.get("portal_public_key"), "recovery_public_key": data.get("recovery_public_key")}


def enroll(repo: str) -> dict:
    """Pin the portal bioAF offered (trust on first use), then register this agent's key with it."""
    offer = _load(os.path.join(repo, STATUS_DIR, OFFER_FILE))
    if not offer or offer.get("schema") != 1:
        raise Rejected("no enrollment offer")
    portal = _portal_url(offer.get("portal_url"))
    if not offer.get("portal_public_key"):
        # bioAF passed only the address: fetch the portal's public keys from it over HTTPS and pin them.
        offer = dict(offer, **_fetch_keys(portal))
    portal_key = _public_key(offer.get("portal_public_key"))
    recovery_key = _public_key(offer.get("recovery_public_key"))
    installation = offer.get("installation_id")
    provider = offer.get("provider", "none")
    if not isinstance(installation, str) or not INSTALLATION.fullmatch(installation):
        raise Rejected("invalid installation")
    if provider not in ("gcp", "aws", "none"):
        raise Rejected("invalid provider")
    path = os.path.join(_state_dir(repo), "enrollment.json")
    pinned = _load(path)
    if pinned and pinned.get("portal_public_key") != portal_key:
        raise Rejected("a different maintenance portal is already pinned")
    record = {
        "schema": 1,
        "state": "enrolling",
        "portal_url": portal,
        "portal_public_key": portal_key,
        "installation_id": installation,
        "provider": provider,
    }
    _write_private(path, (json.dumps(record, sort_keys=True) + "\n").encode())
    _write_private(os.path.join(_state_dir(repo), "recovery-public.pem"), recovery_key.encode("ascii"))
    info = keygen(repo)
    _request(repo, record, "POST", "/agent/register", {"public_key": info["public_key"]})
    record["state"] = "enrolled"
    _write_private(path, (json.dumps(record, sort_keys=True) + "\n").encode())
    return record


# -- Requests ------------------------------------------------------------------------------------


def _instance_identity(provider: str, audience: str) -> str | None:
    """The provider's signed proof that this request comes from this VM (not available in tests)."""
    try:
        if provider == "gcp":
            query = urllib.parse.urlencode({"audience": audience, "format": "full"})
            req = urllib.request.Request(
                "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?" + query,
                headers={"Metadata-Flavor": "Google"},
            )
            with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310 - fixed metadata address
                return response.read(8192).decode("ascii")
        if provider == "aws":
            token_req = urllib.request.Request(
                "http://169.254.169.254/latest/api/token",
                method="PUT",
                headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
            )
            with urllib.request.urlopen(token_req, timeout=5) as response:  # noqa: S310
                token = response.read(256).decode("ascii")
            parts = {}
            for part in ("document", "signature"):
                req = urllib.request.Request(
                    f"http://169.254.169.254/latest/dynamic/instance-identity/{part}",
                    headers={"X-aws-ec2-metadata-token": token},
                )
                with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310
                    raw = response.read(16384)
                # The document travels base64-encoded; the signature already is.
                parts[part] = base64.b64encode(raw).decode("ascii") if part == "document" else raw.decode("ascii").strip()
            return base64.b64encode(json.dumps(parts).encode()).decode("ascii")
    except (OSError, urllib.error.URLError):
        return None
    return None


def _request(repo: str, enrollment: dict, method: str, path: str, body: dict) -> dict:
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    timestamp = _now().replace(microsecond=0).isoformat()
    nonce = secrets.token_hex(16)
    installation = enrollment["installation_id"]
    canonical = "\n".join([method, path, hashlib.sha256(raw).hexdigest(), timestamp, nonce, installation]).encode()
    headers = {
        "Content-Type": "application/json",
        "X-Bioaf-Installation": installation,
        "X-Bioaf-Timestamp": timestamp,
        "X-Bioaf-Nonce": nonce,
        "X-Bioaf-Signature": _sign(repo, canonical),
    }
    identity = _instance_identity(enrollment.get("provider", "none"), enrollment["portal_url"])
    if identity:
        headers["X-Bioaf-Instance-Identity"] = identity
    req = urllib.request.Request(enrollment["portal_url"] + path, data=raw, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as response:  # noqa: S310 - validated portal URL
            data = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        raise Rejected(f"the portal answered {exc.code}") from None
    except (OSError, urllib.error.URLError):
        raise Rejected("the portal could not be reached") from None
    if len(data) > MAX_RESPONSE:
        raise Rejected("the portal answer was too large")
    try:
        answer = json.loads(data) if data else {}
    except ValueError:
        raise Rejected("the portal answer was not JSON") from None
    return answer if isinstance(answer, dict) else {}


# -- Commands ------------------------------------------------------------------------------------


def verify_command(enrollment: dict, envelope: dict, recent: dict[str, dict]) -> dict:
    command, signature = envelope.get("command"), envelope.get("signature")
    if not isinstance(command, dict) or not isinstance(signature, str):
        raise Rejected("unsigned command")
    canonical = json.dumps(command, sort_keys=True, separators=(",", ":")).encode()
    if not _verify(enrollment["portal_public_key"], canonical, signature):
        raise Rejected("bad command signature")
    if command.get("installation_id") != enrollment["installation_id"]:
        raise Rejected("command for another installation")
    name = command.get("name")
    if name not in COMMANDS:
        raise Rejected("unknown command")
    operation = command.get("operation_id")
    if not isinstance(operation, str) or not OPERATION.fullmatch(operation):
        raise Rejected("invalid operation")
    sequence = command.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise Rejected("invalid sequence")
    command_id = command.get("command_id")
    if not isinstance(command_id, str) or not COMMAND_ID.fullmatch(command_id):
        raise Rejected("invalid command identity")
    try:
        expires = datetime.datetime.fromisoformat(command["expires_at"])
    except (KeyError, TypeError, ValueError):
        raise Rejected("invalid deadline") from None
    if expires.tzinfo is None or expires <= _now():
        raise Rejected("expired command")
    args = command.get("args", {})
    if not isinstance(args, dict) or set(args) != {a for a, _ in COMMANDS[name][1]}:
        raise Rejected("invalid arguments")
    for arg, rule in COMMANDS[name][1]:
        value = args[arg]
        if rule == "storage_url":
            ok = _storage_url(value)
        elif isinstance(rule, tuple):
            ok = value in rule
        else:
            ok = isinstance(value, str) and bool(rule.fullmatch(value))
        if not ok:
            raise Rejected("invalid arguments")
    # Duplicates are recognized by the command's own random identity, never by sequence numbers: sequences
    # restart with each operation, and a restored disk brings back older agent state.
    if command_id in recent:
        command["duplicate"] = True
    return command


def _clean_output(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")[-MAX_OUTPUT:]
    return "".join(ch if ch.isprintable() or ch == "\n" else " " for ch in text)


def execute(repo: str, command: dict) -> dict:
    name = command["name"]
    step, rules = COMMANDS[name]
    if name == "status":
        argv = [os.path.join(repo, "bioaf"), "host-os", "status", "--json"]
    elif name == "reboot":
        return {"exit_code": 0, "output": "rebooting"}
    elif name == "upload-bundle":
        base = os.path.join(repo, STATE, "bundles", f"{command['operation_id']}-{command['args']['stage']}")
        try:
            _upload(base + ".bin", command["args"]["bin_url"])
            _upload(base + ".json", command["args"]["json_url"])
        except (OSError, Rejected) as exc:
            return {"exit_code": 3, "output": str(exc) if isinstance(exc, Rejected) else "the bundle is missing"}
        return {"exit_code": 0, "output": "uploaded"}
    else:
        argv = [os.path.join(repo, "bioaf"), "host-os", "step", step, command["operation_id"]]
        argv += [command["args"][arg] for arg, _ in rules]
        if name == "bundle":
            argv.append(os.path.join(repo, STATE, "recovery-public.pem"))
    done = subprocess.run(argv, cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, check=False)
    return {"exit_code": done.returncode, "output": _clean_output(done.stdout + done.stderr)}


def _boot_id() -> str | None:
    """This boot's identity: a reboot or VM restart changes it, so the portal knows the host came back."""
    try:
        with open(os.environ.get("BIOAF_BOOT_ID_FILE", "/proc/sys/kernel/random/boot_id"), encoding="ascii") as handle:
            value = handle.read(64).strip()
    except OSError:
        return None
    return value if re.fullmatch(r"[0-9a-f-]{8,64}", value) else None


def _journal_phase(repo: str) -> str | None:
    journal = _load(os.path.join(repo, "host-state", "os-upgrade.json"))
    return journal.get("phase") if journal else None


def poll_once(repo: str) -> str:
    """One poll. Returns what happened: idle | executed | duplicate | rejected | not_enrolled."""
    state_dir = _state_dir(repo)
    enrollment = _load(os.path.join(state_dir, "enrollment.json"))
    if not enrollment or enrollment.get("state") != "enrolled":
        return "not_enrolled"
    agent_state_path = os.path.join(state_dir, "agent-state.json")
    stored = _load(agent_state_path) or {}
    # Oldest first; a list, so the order survives the file (its keys are written sorted).
    history = [e for e in stored.get("recent", []) if isinstance(e, dict) and "command_id" in e and "ack" in e]
    recent = {e["command_id"]: e["ack"] for e in history}
    reboot = stored.get("reboot") if isinstance(stored.get("reboot"), dict) else None
    boot = _boot_id()

    def save() -> None:
        state = {"recent": history}
        if reboot:
            state["reboot"] = reboot
        _write_private(agent_state_path, (json.dumps(state, sort_keys=True) + "\n").encode())

    if reboot and reboot.get("boot_id") != boot:
        reboot = None  # the host restarted: the reboot this agent asked for happened
        save()
    answer = _request(repo, enrollment, "POST", "/agent/poll", {"phase": _journal_phase(repo), "boot_id": boot})
    if not answer.get("command"):
        if reboot:
            _request_reboot()  # asked for before, but this is still the same boot
        return "idle"
    try:
        command = verify_command(enrollment, answer, recent)
    except Rejected as reason:
        _ack(repo, enrollment, {"rejected": str(reason)})
        return "rejected"
    if command.get("duplicate"):
        _ack(repo, enrollment, recent[command["command_id"]])
        if reboot and reboot.get("command_id") == command["command_id"]:
            _request_reboot()
        return "duplicate"
    result = execute(repo, command)
    ack = {
        "operation_id": command["operation_id"],
        "command_id": command["command_id"],
        "sequence": command["sequence"],
        "name": command["name"],
        "exit_code": result["exit_code"],
        "output": result["output"],
        "phase": _journal_phase(repo),
    }
    history = (history + [{"command_id": command["command_id"], "ack": ack}])[-RECENT_RESULTS:]
    if command["name"] == "reboot":
        # Recorded before anything is sent: until the boot identity changes, every poll asks again, so a lost
        # acknowledgement or a failed request never leaves the host waiting for a reboot that never comes.
        reboot = {"command_id": command["command_id"], "boot_id": boot}
    save()
    _ack(repo, enrollment, ack)
    if reboot:
        _request_reboot()
    return "executed"


def _ack(repo: str, enrollment: dict, ack: dict) -> None:
    """Send a result. A lost acknowledgement is not fatal: the portal serves the command again and the
    agent answers it from its recorded result without running it twice."""
    try:
        _request(repo, enrollment, "POST", "/agent/ack", ack)
    except Rejected:
        pass


def _request_reboot() -> None:
    subprocess.run(["sudo", "-n", "systemctl", "reboot"], check=False)


def run(repo: str) -> int:
    while True:
        try:
            poll_once(repo)
        except Rejected as reason:
            print(f"host maintenance agent: {reason}", file=sys.stderr, flush=True)
        except Exception as exc:  # noqa: BLE001 - the agent must keep polling
            print(f"host maintenance agent: unexpected {type(exc).__name__}", file=sys.stderr, flush=True)
        time.sleep(POLL_SECONDS)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("keygen", "enroll", "poll-once", "run"):
        print(__doc__, file=sys.stderr)
        return 2
    command, repo = argv
    try:
        if command == "keygen":
            print(keygen(repo)["fingerprint"])
        elif command == "enroll":
            enroll(repo)
            print("enrolled")
        elif command == "poll-once":
            print(poll_once(repo))
        else:
            return run(repo)
    except Rejected as reason:
        print(f"Refused: {reason}.", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
