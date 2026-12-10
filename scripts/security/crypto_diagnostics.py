"""bioAF cryptography diagnostics (dec-sec step 01).

Read-only, bounded inspection of what this host's bioAF actually uses for key establishment, and what real
connections negotiate, without reading secrets or changing anything. Run directly:

    python3 scripts/security/crypto_diagnostics.py [options]

Python 3.10 and the standard library only, so it runs on every supported host, from a release checkout or
from a separately copied bundle (this file plus ``scripts/docker_runtime.py`` in the same relative layout).
See ``docs/operations/crypto-diagnostics.md``.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import datetime
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import secrets
import signal
import ssl
import subprocess
import sys
import tempfile
import threading

# TLS key-establishment groups by class. Only these are classified; anything else is reported as seen and
# left unknown rather than guessed.
HYBRID_GROUPS = frozenset({"X25519MLKEM768", "SecP256r1MLKEM768", "SecP384r1MLKEM1024"})
CLASSICAL_GROUPS = frozenset(
    {
        "X25519",
        "X448",
        "secp256r1",
        "prime256v1",
        "P-256",
        "secp384r1",
        "P-384",
        "secp521r1",
        "P-521",
        "ffdhe2048",
        "ffdhe3072",
        "ffdhe4096",
        "ffdhe6144",
        "ffdhe8192",
    }
)

_PEM = re.compile(r"-----BEGIN CERTIFICATE-----\n(.*?)\n-----END CERTIFICATE-----", re.S)
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TEXT = re.compile(r"^[A-Za-z0-9 _.,:()/-]{1,120}$")


def _line_value(text: str, prefix: str) -> str | None:
    for line in text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def _safe(value: str | None, pattern: re.Pattern = _NAME) -> str | None:
    return value if value is not None and pattern.match(value) else None


def _der_element(data: bytes, offset: int) -> tuple[int, int, int]:
    """(tag, content start, content end) of the DER element at offset."""
    tag = data[offset]
    length = data[offset + 1]
    start = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4:
            raise ValueError("unsupported length")
        length = int.from_bytes(data[start : start + count], "big")
        start += count
    end = start + length
    if end > len(data):
        raise ValueError("truncated")
    return tag, start, end


def _der_time(tag: int, raw: bytes) -> str:
    text = raw.decode("ascii")
    if tag == 0x17:  # UTCTime YYMMDDHHMMSSZ
        when = datetime.datetime.strptime(text, "%y%m%d%H%M%SZ")
    elif tag == 0x18:  # GeneralizedTime YYYYMMDDHHMMSSZ
        when = datetime.datetime.strptime(text, "%Y%m%d%H%M%SZ")
    else:
        raise ValueError("not a time")
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def leaf_identity(der: bytes) -> tuple[str, str]:
    """(SHA-256 of the DER certificate, notAfter as UTC ISO 8601) for one X.509 certificate."""
    tag, start, end = _der_element(der, 0)
    if tag != 0x30 or end != len(der):
        raise ValueError("not a certificate")
    tag, tbs, tbs_end = _der_element(der, start)
    if tag != 0x30:
        raise ValueError("no tbsCertificate")
    pos = tbs
    tag, _, pos_end = _der_element(der, pos)
    if tag == 0xA0:  # explicit version
        pos = pos_end
    for _ in range(3):  # serialNumber, signature, issuer
        _, _, pos = _der_element(der, pos)
    tag, validity, _ = _der_element(der, pos)
    if tag != 0x30:
        raise ValueError("no validity")
    _, _, after = _der_element(der, validity)
    tag, a_start, a_end = _der_element(der, after)
    return hashlib.sha256(der).hexdigest(), _der_time(tag, der[a_start:a_end])


def _leaf_from_output(text: str) -> tuple[str | None, str | None]:
    marker = text.find("Server certificate\n")
    if marker < 0:
        return None, None
    match = _PEM.search(text, marker)
    if not match:
        return None, None
    try:
        der = base64.b64decode("".join(match.group(1).split()), validate=True)
        return leaf_identity(der)
    except (binascii.Error, ValueError, IndexError, UnicodeDecodeError):
        return None, None


def _group(text: str) -> str | None:
    negotiated = _line_value(text, "Negotiated TLS1.3 group:")
    if negotiated and negotiated != "<NULL>":
        return _safe(negotiated)
    for prefix in ("Peer Temp Key:", "Server Temp Key:"):
        value = _line_value(text, prefix)
        if value:
            parts = [p.strip() for p in value.split(",")]
            name = parts[1] if parts[0] in ("ECDH", "DH") and len(parts) > 1 else parts[0]
            return _safe(name)
    return None


def observe_tls(text: str, returncode: int) -> dict:
    """One TLS observation from ``openssl s_client`` stdout (without -brief) and its exit status.

    Only allowlisted facts are read; nothing else in the output (session IDs, resumption secrets, names)
    reaches the result. A negotiated group is reported only from a completed handshake whose certificate
    chain and peer name verified.
    """
    protocol = _safe(_line_value(text, "Protocol:"))
    cipher = None
    new_line = _line_value(text, "New, ")
    if new_line and ", Cipher is " in new_line:
        cipher = _safe(new_line.split(", Cipher is ", 1)[1])
    if cipher == "(NONE)":
        cipher = None
    signature = _safe(_line_value(text, "Peer signature type:"))
    group = _group(text)
    verify_error = _safe(_line_value(text, "Verification error:"), _TEXT)
    # TLS 1.3 output repeats the verify result at the top level; TLS 1.2 output has it only in the SSL-Session block.
    verify_code = _line_value(text, "Verify return code:") or _line_value(text, "    Verify return code:")
    verified = returncode == 0 and _line_value(text, "Verification:") == "OK" and (verify_code or "").startswith("0 ")
    result = {
        "status": "inspection_error",
        "protocol": None,
        "cipher": None,
        "negotiated_group": None,
        "unverified_group": None,
        "peer_signature_type": None,
        "trust": "unknown",
        "trust_error": None,
        "peer_leaf_sha256": None,
        "peer_leaf_not_after": None,
        "certificate_error": None,
        "error": None,
    }
    if verify_error is not None:
        result.update(trust="failed", trust_error=verify_error, error="trust_failed", unverified_group=group)
        return result
    if returncode != 0 or cipher is None:
        result["error"] = "handshake_failed"
        return result
    if not verified:
        result.update(error="trust_unobservable", unverified_group=group)
        return result
    sha, not_after = _leaf_from_output(text)
    result.update(
        trust="verified",
        protocol=protocol,
        cipher=cipher,
        peer_signature_type=signature,
        negotiated_group=group,
        peer_leaf_sha256=sha,
        peer_leaf_not_after=not_after,
        # The negotiation stands; the missing certificate identity is reported so the run is partial.
        certificate_error=None if sha and not_after else "leaf_unreadable",
    )
    if group is None:
        result.update(status="unknown", error="negotiation_unobservable")
    elif group in HYBRID_GROUPS:
        result["status"] = "hybrid_observed"
    elif group in CLASSICAL_GROUPS:
        result["status"] = "classical_observed"
    else:
        result.update(status="unknown", error="unclassified_group")
    return result


# --- SSH --------------------------------------------------------------------------------------------------

CLASSICAL_SSH_KEX = frozenset(
    {
        "curve25519-sha256",
        "curve25519-sha256@libssh.org",
        "ecdh-sha2-nistp256",
        "ecdh-sha2-nistp384",
        "ecdh-sha2-nistp521",
        "diffie-hellman-group14-sha256",
        "diffie-hellman-group16-sha512",
        "diffie-hellman-group18-sha512",
        "diffie-hellman-group-exchange-sha256",
        "diffie-hellman-group14-sha1",
        "diffie-hellman-group1-sha1",
    }
)
_SSH_FINGERPRINT = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}$")


def observe_ssh(text: str, returncode: int) -> dict:
    """One SSH observation from ``ssh -v`` stderr and its exit status.

    OpenSSH negotiates the key exchange before it verifies the host key and authenticates, so the algorithm is
    reported only for a connection whose host key verified and whose user authenticated.
    """
    kex = host_key_algorithm = host_key = None
    for line in text.splitlines():
        if line.startswith("debug1: kex: algorithm: "):
            kex = _safe(line[len("debug1: kex: algorithm: ") :].strip(), _KEX_NAME)
        elif line.startswith("debug1: kex: host key algorithm: "):
            host_key_algorithm = _safe(line[len("debug1: kex: host key algorithm: ") :].strip(), _KEX_NAME)
        elif line.startswith("debug1: Server host key: "):
            parts = line[len("debug1: Server host key: ") :].split()
            if len(parts) == 2 and _SSH_FINGERPRINT.match(parts[1]):
                host_key = parts[1]
    changed = "REMOTE HOST IDENTIFICATION HAS CHANGED" in text
    unknown = "host key is known for" in text and "requested strict checking" in text
    denied = "Permission denied (" in text
    authenticated = any(line.startswith("Authenticated to ") for line in text.splitlines())
    result = {
        "status": "inspection_error",
        "kex": None,
        "unverified_kex": None,
        "host_key_algorithm": host_key_algorithm,
        "host_key_sha256": host_key,
        "trust": "unknown",
        "authenticated": False,
        "error": None,
    }
    if changed or unknown or "Host key verification failed." in text:
        result.update(trust="failed", unverified_kex=kex, error="host_key_changed" if changed else "host_key_unknown")
        return result
    if host_key is not None:
        result["trust"] = "verified"
    if denied:
        result.update(error="authentication_failed", unverified_kex=kex)
        return result
    if returncode != 0 or not authenticated or host_key is None:
        result.update(
            error="authentication_unobservable" if returncode == 0 else "connection_failed", unverified_kex=kex
        )
        return result
    result.update(authenticated=True, kex=kex)
    if kex is None:
        result.update(status="unknown", error="negotiation_unobservable")
    elif kex in HYBRID_SSH_KEX:
        result["status"] = "hybrid_observed"
    elif kex in CLASSICAL_SSH_KEX:
        result["status"] = "classical_observed"
    else:
        result.update(status="unknown", error="unclassified_kex")
    return result


# --- invocation ----------------------------------------------------------------------------------------

SCHEMA_VERSION = 1
EXIT_COMPLETE, EXIT_PARTIAL, EXIT_USAGE, EXIT_FATAL = 0, 1, 2, 3
MAX_TARGETS = 8
MAX_OUTPUT_BYTES = 256 * 1024
MAX_CA_BYTES = 1024 * 1024
CLIENTS = ("host", "container")
HYBRID_SSH_KEX = frozenset({"mlkem768x25519-sha256", "sntrup761x25519-sha512", "sntrup761x25519-sha512@openssh.com"})
_LABEL = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_PORT = re.compile(r"^[0-9]{1,5}$")
_OPENSSL_VERSION = re.compile(
    r"^((?:OpenSSL|LibreSSL) [0-9][0-9A-Za-z.-]{0,30}(?: [0-9]{1,2} [A-Z][a-z]{2} [0-9]{4})?)"
)
_SSH_VERSION = re.compile(r"^OpenSSH_[0-9][0-9A-Za-z.]{0,20}(?:[ ,][A-Za-z0-9 ._,+()-]{0,100})?$")
_KEX_NAME = re.compile(r"^[a-z0-9@.+-]{1,64}$")
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_DIR))
COLLECTOR_FILES = (
    ("scripts/security/crypto_diagnostics.py", os.path.abspath(__file__)),
    ("scripts/docker_runtime.py", os.path.join(os.path.dirname(_SCRIPT_DIR), "docker_runtime.py")),
    # Needed only for --observe-container; a bundle without it still runs every other inspection.
    ("scripts/security/tls_observer.py", os.path.join(_SCRIPT_DIR, "tls_observer.py")),
)


class UsageError(Exception):
    """An invalid invocation. The message never repeats the rejected value."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # argparse would echo the offending argument
        raise UsageError("invalid arguments; see --help")


def _valid_host(host: str) -> str:
    """'dns' or 'ip' for a host name or address that is safe to pass to a probe, else UsageError."""
    try:
        ipaddress.ip_address(host)
        return "ip"
    except ValueError:
        pass
    if len(host) > 253 or not all(_LABEL.match(label) for label in host.split(".")):
        raise UsageError("a target host must be a DNS name or an IP address")
    return "dns"


def parse_target(text: str) -> dict:
    """host:port (or [IPv6]:port) into {host, port, host_kind}; anything else is a UsageError."""
    if text.startswith("["):
        host, sep, port = text[1:].partition("]:")
        if not sep or ":" not in host:
            raise UsageError("a target must be host:port")
    else:
        host, sep, port = text.rpartition(":")
        if not sep:
            raise UsageError("a target must be host:port")
    if not _PORT.match(port) or not 1 <= int(port) <= 65535:
        raise UsageError("a target port must be 1-65535")
    return {"host": host, "port": int(port), "host_kind": _valid_host(host)}


def _check_ca_file(path: str) -> str:
    if not os.path.isfile(path) or os.path.getsize(path) > MAX_CA_BYTES:
        raise UsageError("--ca-file must be a readable public PEM certificate bundle")
    try:
        with open(path, encoding="ascii") as handle:
            text = handle.read(MAX_CA_BYTES)
    except (OSError, UnicodeDecodeError):
        raise UsageError("--ca-file must be a readable public PEM certificate bundle") from None
    begins = re.findall(r"-----BEGIN ([A-Z0-9 ]+)-----", text)
    if not begins or any(kind != "CERTIFICATE" for kind in begins):
        raise UsageError("--ca-file must hold only public certificates")
    return os.path.abspath(path)


_SSH_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_CONTAINER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_OPERATION_REF = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _check_known_hosts(path: str) -> str:
    """A known_hosts file: public host keys only. The collector never reads the identity (ssh does)."""
    if not os.path.isfile(path) or os.path.getsize(path) > MAX_CA_BYTES:
        raise UsageError("--ssh-known-hosts must be a readable known_hosts file")
    try:
        with open(path, encoding="ascii") as handle:
            text = handle.read(MAX_CA_BYTES)
    except (OSError, UnicodeDecodeError):
        raise UsageError("--ssh-known-hosts must be a readable known_hosts file") from None
    if "PRIVATE KEY" in text or not text.strip():
        raise UsageError("--ssh-known-hosts must hold only public host keys")
    return os.path.abspath(path)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _Parser(
        prog="crypto_diagnostics.py",
        description="Read-only bioAF cryptography diagnostics (docs/operations/crypto-diagnostics.md).",
    )
    parser.add_argument("--tls-target", action="append", default=[], metavar="HOST:PORT")
    parser.add_argument("--client", action="append", default=[], choices=CLIENTS)
    parser.add_argument("--verify-name", metavar="NAME")
    parser.add_argument("--ca-file", metavar="PEM")
    parser.add_argument("--allow-pull", action="store_true")
    parser.add_argument("--image-metadata", metavar="JSON")
    parser.add_argument("--container-network", choices=("bridge", "host"), default="bridge")
    parser.add_argument("--timeout", type=int, metavar="SECONDS")
    parser.add_argument("--output", metavar="FILE")
    parser.add_argument("--checkout", metavar="DIR")
    parser.add_argument("--ssh-target", metavar="HOST:PORT")
    parser.add_argument("--ssh-user", metavar="NAME")
    parser.add_argument("--ssh-identity", metavar="FILE")
    parser.add_argument("--ssh-known-hosts", metavar="FILE")
    parser.add_argument("--observe-container", metavar="NAME")
    parser.add_argument("--observe-peer", metavar="HOST:PORT")
    parser.add_argument("--observe-seconds", type=int, metavar="SECONDS")
    parser.add_argument("--operation-ref", metavar="REF")
    parser.add_argument("--allow-build", action="store_true")
    args = parser.parse_args(argv)
    if len(args.tls_target) > MAX_TARGETS:
        raise UsageError(f"at most {MAX_TARGETS} targets")
    args.targets = [parse_target(t) for t in args.tls_target]
    if bool(args.targets) != bool(args.client):
        raise UsageError("--tls-target and --client are used together")
    args.client = sorted(set(args.client), key=CLIENTS.index)
    if (args.observe_container is None) != (args.observe_peer is None):
        raise UsageError("--observe-container and --observe-peer are used together")
    args.observe = None
    if args.observe_container is not None:
        if not _CONTAINER_NAME.match(args.observe_container):
            raise UsageError("--observe-container must be a container name or ID")
        seconds = 30 if args.observe_seconds is None else args.observe_seconds
        if not 1 <= seconds <= 120:
            raise UsageError("--observe-seconds must be 1-120")
        if args.operation_ref is not None and not _OPERATION_REF.match(args.operation_ref):
            raise UsageError("--operation-ref must be 1-64 letters, digits, '.', '_' or '-'")
        args.observe = {
            "container": args.observe_container,
            "peer": parse_target(args.observe_peer),
            "seconds": seconds,
        }
    elif args.observe_seconds is not None or args.operation_ref is not None or args.allow_build:
        raise UsageError("--observe-seconds, --operation-ref and --allow-build need --observe-container")
    if args.allow_pull and "container" not in args.client and args.observe is None:
        raise UsageError("--allow-pull needs --client container and a target")
    if args.verify_name is not None:
        _valid_host(args.verify_name)
    if args.ca_file is not None:
        args.ca_file = _check_ca_file(args.ca_file)
    ssh_args = (args.ssh_target, args.ssh_user, args.ssh_identity, args.ssh_known_hosts)
    if any(a is not None for a in ssh_args):
        if any(a is None for a in ssh_args):
            raise UsageError("--ssh-target needs --ssh-user, --ssh-identity and --ssh-known-hosts")
        args.ssh = parse_target(args.ssh_target)
        if not _SSH_USER.match(args.ssh_user):
            raise UsageError("--ssh-user must be a plain account name")
        if not os.path.isfile(args.ssh_identity):
            raise UsageError("--ssh-identity must be a readable key file")
        args.ssh_identity = os.path.abspath(args.ssh_identity)
        args.ssh_known_hosts = _check_known_hosts(args.ssh_known_hosts)
    else:
        args.ssh = None
    if args.checkout is not None:
        if not _is_checkout(args.checkout):
            raise UsageError("--checkout must be a bioAF checkout directory")
        args.checkout = os.path.abspath(args.checkout)
    elif _is_checkout(_ROOT):
        args.checkout = _ROOT
    if args.timeout is None:
        args.timeout = _default_timeout()
    elif not 1 <= args.timeout <= 120:
        raise UsageError("--timeout must be 1-120 seconds")
    return args


def _default_timeout() -> float:
    try:
        return min(120.0, max(0.1, float(os.environ.get("BIOAF_DIAG_PROBE_TIMEOUT", "10"))))
    except ValueError:
        return 10.0


# --- bounded tools -------------------------------------------------------------------------------------


# The docker CLI's daemon selection and its transport security. Dropping DOCKER_TLS_VERIFY or DOCKER_CERT_PATH
# while keeping DOCKER_HOST would silently turn a verified TLS connection into plaintext.
DOCKER_ENV = (
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)


def _tool_env(docker: bool = False) -> dict:
    """The only environment a tool sees: no credentials or application settings pass through. The docker CLI
    also gets the locations that select its daemon and its own config file (never their contents)."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "LANG": "C"}
    if docker:
        env.update({key: os.environ[key] for key in DOCKER_ENV if key in os.environ})
    return env


def _drain(stream, sink: list) -> None:
    size = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            return
        if size <= MAX_OUTPUT_BYTES:
            sink.append(chunk)
        size += len(chunk)


class Interrupted(Exception):
    """SIGINT or SIGTERM arrived: remove what this run started and deliver no report."""


def _interrupt(signum, frame) -> None:
    raise Interrupted()


def _kill_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()
    proc.wait()


def _feed(stream, data: bytes) -> None:
    try:
        stream.write(data)
        stream.close()
    except (OSError, ValueError):
        pass


def run_tool(args: list[str], timeout: float, stdin: bytes | None = None, docker: bool = False) -> dict:
    """Run one fixed-argument tool. {state: ok|absent|failed|timeout|oversized, code, stdout, stderr}."""
    env = _tool_env(docker=docker or args[0] == "docker")
    if shutil.which(args[0], path=env["PATH"]) is None:
        return {"state": "absent", "code": None, "stdout": "", "stderr": ""}
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
    except OSError:
        return {"state": "failed", "code": None, "stdout": "", "stderr": ""}
    out: list = []
    err: list = []
    readers = [
        threading.Thread(target=_drain, args=(proc.stdout, out)),
        threading.Thread(target=_drain, args=(proc.stderr, err)),
    ]
    if stdin is not None:
        # Fed from its own thread so the timeout below bounds the whole exchange, even with a tool that
        # stops reading; killing the tool ends the blocked write.
        readers.append(threading.Thread(target=_feed, args=(proc.stdin, stdin)))
    for reader in readers:
        reader.daemon = True
        reader.start()
    try:
        proc.wait(timeout=timeout)
    except Interrupted:
        _kill_group(proc)
        raise
    except subprocess.TimeoutExpired:
        _kill_group(proc)  # the tool and anything it started (its own session)
        return {"state": "timeout", "code": None, "stdout": "", "stderr": ""}
    for reader in readers:
        reader.join(timeout=2)
    stdout, stderr = b"".join(out), b"".join(err)
    if len(stdout) > MAX_OUTPUT_BYTES or len(stderr) > MAX_OUTPUT_BYTES:
        return {"state": "oversized", "code": proc.returncode, "stdout": "", "stderr": ""}
    return {
        "state": "ok" if proc.returncode == 0 else "failed",
        "code": proc.returncode,
        "stdout": stdout.decode("utf-8", "replace"),
        "stderr": stderr.decode("utf-8", "replace"),
    }


def _tool_error(name: str, result: dict, errors: list) -> None:
    category = {"timeout": "timeout", "oversized": "output_unreadable"}.get(result["state"], "failed")
    errors.append(f"{name}_{category}")


# --- local inspection ----------------------------------------------------------------------------------


def _docker_runtime_module():
    path = COLLECTOR_FILES[1][1]
    spec = importlib.util.spec_from_file_location("bioaf_docker_runtime", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inspect_openssl(timeout: float, errors: list) -> dict:
    tool = {"present": False, "version": None, "ml_kem": None, "evidence_class": "library_capability"}
    version = run_tool(["openssl", "version"], timeout)
    if version["state"] == "absent":
        return tool
    tool["present"] = True
    if version["state"] != "ok":
        _tool_error("openssl", version, errors)
        return tool
    match = _OPENSSL_VERSION.match(version["stdout"].splitlines()[0] if version["stdout"] else "")
    if not match:
        errors.append("openssl_output_unreadable")
        return tool
    tool["version"] = match.group(1)
    kems = run_tool(["openssl", "list", "-kem-algorithms"], timeout)
    if kems["state"] == "ok":
        tool["ml_kem"] = "ML-KEM-768" in kems["stdout"] or "MLKEM768" in kems["stdout"]
    return tool


def inspect_ssh(timeout: float, errors: list) -> dict:
    tool = {"present": False, "version": None, "hybrid_kex": None, "evidence_class": "library_capability"}
    version = run_tool(["ssh", "-V"], timeout)
    if version["state"] == "absent":
        return tool
    tool["present"] = True
    if version["state"] != "ok":
        _tool_error("ssh", version, errors)
        return tool
    line = (version["stderr"] or version["stdout"]).strip().splitlines()
    if not line or not _SSH_VERSION.match(line[0]):
        errors.append("ssh_output_unreadable")
        return tool
    tool["version"] = line[0]
    kex = run_tool(["ssh", "-Q", "kex"], timeout)
    if kex["state"] == "ok":
        names = [n.strip() for n in kex["stdout"].splitlines() if _KEX_NAME.match(n.strip())]
        tool["hybrid_kex"] = sorted(HYBRID_SSH_KEX.intersection(names))
    else:
        _tool_error("ssh_kex", kex, errors)
    return tool


def inspect_docker(timeout: float, errors: list) -> dict:
    docker = {"present": False, "engine": None, "api": None, "storage_driver": None, "image_store": "unknown"}
    info = run_tool(["docker", "info", "--format", "{{json .}}"], timeout)
    if info["state"] == "absent":
        return docker
    docker["present"] = True
    try:
        runtime = _docker_runtime_module()
    except (OSError, SyntaxError, ImportError):
        errors.append("docker_runtime_helper_missing")
        return docker
    parsed = runtime.parse_info(info["stdout"]) if info["state"] == "ok" else None
    if parsed is None:
        errors.append("docker_unavailable")
        return docker
    docker["engine"] = _safe(str(parsed.get("ServerVersion")).split(" ")[0])
    docker["storage_driver"] = _safe(str(parsed.get("Driver", "")))
    docker["image_store"] = runtime.classify_image_store(parsed)
    if docker["image_store"] == "unknown":
        errors.append("image_store_unrecognized")
    api = run_tool(["docker", "version", "--format", "{{.Server.APIVersion}}"], timeout)
    docker["api"] = _safe(api["stdout"].strip()) if api["state"] == "ok" else None
    return docker


# bioAF's Compose services and the fixed, read-only command that makes each one report the TLS library its own
# process loads. The database serves only the internal Compose network without TLS.
SERVING_COMMANDS = {
    "nginx": ["nginx", "-V"],
    "backend": ["python", "-I", "-c", "import ssl; print(ssl.OPENSSL_VERSION)"],
    "notebook-gateway": ["python", "-I", "-c", "import ssl; print(ssl.OPENSSL_VERSION)"],
    "frontend": ["node", "-p", "process.versions.openssl"],
    "db": None,
}
_CONTAINER_ID = re.compile(r"^[0-9a-f]{12,64}$")
_IMAGE_NAME = re.compile(r"^[A-Za-z0-9./:@_-]{1,255}$")
_NGINX_SSL = re.compile(
    r"^(running|built) with ((?:OpenSSL|LibreSSL|BoringSSL) [0-9][0-9A-Za-z.-]{0,30}(?: [0-9]{1,2} [A-Z][a-z]{2} [0-9]{4})?)\s*$"
)
_NODE_SSL = re.compile(r"^[0-9]{1,2}\.[0-9]{1,3}\.[0-9]{1,3}[a-z]?(?:\+[a-z]{1,10})?$")


def _serving_library(service: str, output: dict) -> str | None:
    if service == "nginx":
        found = {}
        for line in output["stderr"].splitlines():
            match = _NGINX_SSL.match(line.strip())
            if match:
                found[match.group(1)] = match.group(2)
        return found.get("running") or found.get("built")
    text = output["stdout"].strip()
    if service == "frontend":
        return f"OpenSSL {text}" if _NODE_SSL.match(text) else None
    match = _OPENSSL_VERSION.match(text)
    return match.group(1) if match and match.group(1) == text else None


def inspect_serving(docker: dict, timeout: float, errors: list) -> list:
    """bioAF's running Compose services, each with the TLS library its own process reports."""
    if not docker.get("present") or not docker.get("engine"):
        return []
    listing = run_tool(
        [
            "docker",
            "ps",
            "--filter",
            "label=com.docker.compose.service",
            "--format",
            '{{.ID}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.project"}}|{{.Image}}',
        ],
        timeout,
    )
    if listing["state"] != "ok":
        errors.append("serving_containers_unreadable")
        return []
    rows = []
    for line in listing["stdout"].splitlines()[:50]:
        parts = line.strip().split("|")
        if len(parts) != 4 or parts[1] not in SERVING_COMMANDS or not _CONTAINER_ID.match(parts[0]):
            continue
        container, service, project, image = parts
        row = {
            "service": service,
            "compose_project": _safe(project),
            "container": container[:12],
            "image": image if _IMAGE_NAME.match(image) else None,
            "image_id": None,
            "tls_library": None,
            "source": "not_applicable",
            "evidence_class": "library_capability",
            "error": None,
        }
        image_id = run_tool(["docker", "inspect", "--format", "{{.Image}}", container], timeout)
        if image_id["state"] == "ok" and _DIGEST.match(image_id["stdout"].strip()):
            row["image_id"] = image_id["stdout"].strip()
        command = SERVING_COMMANDS[service]
        if command is not None:
            row["source"] = " ".join(command[:2]) if service == "nginx" else command[0]
            result = run_tool(["docker", "exec", container] + command, timeout)
            row["tls_library"] = _serving_library(service, result) if result["state"] == "ok" else None
            if row["tls_library"] is None:
                row["error"] = "timeout" if result["state"] == "timeout" else "output_unreadable"
                errors.append(f"serving_{service.replace('-', '_')}_unreadable")
        rows.append(row)
    return rows


_GIT_REVISION = re.compile(r"^[0-9a-f]{40}$")
_RELEASE_TAG = re.compile(r"^v[0-9]{1,4}\.[0-9]{1,2}\.[0-9]{1,4}$|^v[0-9]+\.[0-9]+\.[0-9]+$")
_GENERATION_KEYS = ("tag", "backend", "frontend", "backend_init", "local_tag", "recorded_at")
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:+-]{1,128}$")


def _is_checkout(path: str) -> bool:
    return os.path.isdir(path) and os.path.isfile(os.path.join(path, "bioaf"))


def inspect_installation(checkout: str | None, timeout: float, errors: list) -> dict | None:
    """The installed checkout's source revision and the deployment generation its record says is running.

    Reads only git metadata and host-state/deployments.json's identity fields; never docker/.env or keys.
    """
    if checkout is None:
        return None
    found = {
        "checkout_revision": None,
        "checkout_tag": None,
        "deployment": None,
        "update_pending": False,
        "candidate_tag": None,
    }
    revision = run_tool(["git", "-C", checkout, "rev-parse", "HEAD"], timeout)
    if revision["state"] == "ok" and _GIT_REVISION.match(revision["stdout"].strip()):
        found["checkout_revision"] = revision["stdout"].strip()
        tag = run_tool(["git", "-C", checkout, "describe", "--tags", "--exact-match", "HEAD"], timeout)
        if tag["state"] == "ok" and _RELEASE_TAG.match(tag["stdout"].strip()):
            found["checkout_tag"] = tag["stdout"].strip()
    record_path = os.path.join(checkout, "host-state", "deployments.json")
    if not os.path.exists(record_path):
        return found
    try:
        if os.path.getsize(record_path) > 1024 * 1024:
            raise ValueError("too large")
        with open(record_path, encoding="utf-8") as handle:
            record = json.load(handle)
        if not isinstance(record, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        errors.append("deployment_record_unreadable")
        return found
    current = record.get("current")
    if isinstance(current, dict):
        found["deployment"] = {
            key: current[key] if isinstance(current.get(key), str) and _SAFE_VALUE.match(current[key]) else None
            for key in _GENERATION_KEYS
        }
    candidate = record.get("candidate")
    if isinstance(candidate, dict):
        found["update_pending"] = True
        tag = candidate.get("tag")
        found["candidate_tag"] = tag if isinstance(tag, str) and _SAFE_VALUE.match(tag) else None
    return found


def _os_release() -> dict:
    fields = {"id": None, "version_id": None}
    try:
        with open("/etc/os-release", encoding="utf-8", errors="replace") as handle:
            text = handle.read(65536)
    except OSError:
        return fields
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key in ("ID", "VERSION_ID"):
            fields[key.lower()] = _safe(value.strip().strip('"'))
    return fields


def _verification(target: dict, verify_name: str | None) -> tuple[str, str]:
    name = verify_name or target["host"]
    return name, _valid_host(name)


def _file_sha256(path: str) -> str | None:
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


def s_client_args(target: dict, verify_name: str, verify_kind: str, ca_path: str | None) -> list[str]:
    """Fixed arguments for one verified handshake: peer-name check, abort on any verification error."""
    host = f"[{target['host']}]" if ":" in target["host"] else target["host"]
    args = ["openssl", "s_client", "-connect", f"{host}:{target['port']}", "-verify_return_error"]
    if verify_kind == "dns":
        args += ["-servername", verify_name, "-verify_hostname", verify_name]
    else:
        args += ["-verify_ip", verify_name]
    if ca_path:
        args += ["-CAfile", ca_path]
    return args


def tls_row(target: dict, verify_name: str, verify_kind: str, client: dict, trust_store: str, route: str) -> dict:
    return {
        "id": f"tls:{target['host']}:{target['port']}:{client['mode']}",
        "kind": "tls",
        "evidence_class": "live_handshake",
        "observed_at": _now(),
        "target": {
            "host": target["host"],
            "port": target["port"],
            "verify_name": verify_name,
            "verify_kind": verify_kind,
        },
        "route": route,
        "client": client,
        "offered_groups": "client_default",
        "trust_store": trust_store,
    }


def probe_tls_host(target: dict, args: argparse.Namespace, openssl: dict) -> dict:
    verify_name, verify_kind = _verification(target, args.verify_name)
    trust_store = f"ca_file:{_file_sha256(args.ca_file)}" if args.ca_file else "client_default"
    client = {"mode": "host", "tool": "openssl", "version": openssl.get("version")}
    row = tls_row(target, verify_name, verify_kind, client, trust_store, "collector_host")
    result = run_tool(s_client_args(target, verify_name, verify_kind, args.ca_file), args.timeout)
    if result["state"] in ("ok", "failed"):
        row.update(observe_tls(result["stdout"], result["code"]))
    else:
        row.update(observe_tls("", 1))
        row["error"] = {"absent": "client_absent", "timeout": "timeout"}.get(result["state"], "output_unreadable")
    return row


# --- optional container probe --------------------------------------------------------------------------

PROBE_ENTRY = "tls-probe-client"
PROBE_PLATFORM = "linux/amd64"
PROBE_LABEL = "bioaf.diagnostics=probe"
PULL_TIMEOUT = 600
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_PIN = re.compile(r"^[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)*:[A-Za-z0-9._-]+@(sha256:[0-9a-f]{64})$")
_REPO_DIGEST = re.compile(r"^[a-z0-9./_-]{1,200}@sha256:[0-9a-f]{64}$")
_KINDS = {"classic": ("config",), "containerd": ("index", "manifest", "docker-archive-manifest")}
# Runs inside the probe container: an optional CA bundle arrives on stdin into private tmpfs (the daemon may
# be remote, so no host path is mounted), then exactly one handshake with the fixed arguments that follow.
_PROBE_SCRIPT = (
    'umask 077; head -c 1048576 > /tmp/ca.pem; [ -s /tmp/ca.pem ] && set -- "$@" -CAfile /tmp/ca.pem; '
    'exec openssl "$@" </dev/null'
)
ACTIVE_CONTAINERS: set = set()


class ProbeUnavailable(Exception):
    """The container probe cannot run; the argument is the sanitized error category."""


def default_metadata_path() -> str:
    return os.path.join(_ROOT, "docker", "image-inputs.json")


def load_probe_metadata(path: str) -> dict:
    """The approved probe entry with typed local identities, checked for internal consistency."""
    try:
        if os.path.getsize(path) > 2 * 1024 * 1024:
            raise ProbeUnavailable("probe_metadata_invalid")
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        raise ProbeUnavailable("probe_metadata_missing") from None
    images = data.get("images") if isinstance(data, dict) else None
    if not isinstance(images, list):
        raise ProbeUnavailable("probe_metadata_invalid")
    entries = [e for e in images if isinstance(e, dict) and e.get("name") == PROBE_ENTRY]
    if len(entries) != 1:
        raise ProbeUnavailable("probe_metadata_missing")
    entry = entries[0]
    pin = _PIN.match(str(entry.get("reference", "")))
    ids = entry.get("identities")
    try:
        index, manifest, config = ids["index_digest"], ids["manifest_digest"], ids["config_digest"]
        local = ids["local_ids"]
        ok = (
            pin is not None
            and ids["platform"] == PROBE_PLATFORM
            and index == pin.group(1)
            and manifest == entry.get("amd64_digest")
            and all(_DIGEST.match(d) for d in (index, manifest, config))
            and isinstance(local, list)
            and local
        )
        for item in local:
            store, kind, local_id = item["store"], item["kind"], item["id"]
            ok = ok and kind in _KINDS.get(store, ()) and bool(_DIGEST.match(local_id))
            ok = ok and {"config": local_id == config, "index": local_id == index}.get(kind, True)
            ok = ok and (kind != "manifest" or local_id == manifest)
    except (KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise ProbeUnavailable("probe_metadata_invalid")
    return {"reference": entry["reference"], "index": index, "manifest": manifest, "config": config, "local": local}


def _inspect(image: str, timeout: float, platform: bool) -> tuple[str, str, str, list] | None:
    fmt = "{{.Id}}|{{.Os}}|{{.Architecture}}|{{json .RepoDigests}}"
    args = (
        ["docker", "image", "inspect"] + (["--platform", PROBE_PLATFORM] if platform else []) + ["--format", fmt, image]
    )
    result = run_tool(args, timeout)
    if result["state"] != "ok":
        return None
    parts = result["stdout"].strip().split("|", 3)
    if len(parts) != 4 or not _DIGEST.match(parts[0]):
        return None
    try:
        digests = json.loads(parts[3]) or []
    except ValueError:
        digests = []
    return parts[0], parts[1], parts[2], sorted(d for d in digests if isinstance(d, str) and _REPO_DIGEST.match(d))


def find_probe_image(meta: dict, store: str, timeout: float) -> tuple[dict | None, list, bool]:
    """(approved local identity found, its observed repo digests, whether an approved ID lacked linux/amd64)."""
    mismatch = False
    for item in meta["local"]:
        if item["store"] != store:
            continue
        seen = _inspect(item["id"], timeout, platform=True)
        expected = meta["manifest"] if item["kind"] == "index" else item["id"]
        if seen and seen[0] == expected and f"{seen[1]}/{seen[2]}" == PROBE_PLATFORM:
            # An index ID is accepted only through its approved linux/amd64 manifest (checked just above).
            return item, seen[3], False
        if seen or _inspect(item["id"], timeout, platform=False):
            mismatch = True
    return None, [], mismatch


def _remove_container(name: str, timeout: float) -> bool:
    run_tool(["docker", "rm", "-f", "-v", name], timeout)
    left = run_tool(["docker", "ps", "-aq", "--filter", f"name=^{name}$"], timeout)
    gone = left["state"] == "ok" and not left["stdout"].strip()
    if gone:
        ACTIVE_CONTAINERS.discard(name)
    return gone


def run_probe_container(
    image_id: str, network: str, command: list[str], ca_bytes: bytes, timeout: float
) -> tuple[dict, bool]:
    """One fresh, locked-down, never-pulled container running a fixed command. (result, removed)."""
    name = f"bioaf-crypto-probe-{os.getpid()}-{secrets.token_hex(4)}"
    ACTIVE_CONTAINERS.add(name)
    args = [
        "docker",
        "run",
        "-i",
        "--rm",
        "--name",
        name,
        "--label",
        PROBE_LABEL,
        "--pull=never",
        "--platform",
        PROBE_PLATFORM,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=4m,mode=1777",
        "--user",
        "65532:65532",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "256m",
        "--pids-limit",
        "64",
        "--network",
        network,
        image_id,
        "sh",
        "-c",
        _PROBE_SCRIPT,
        "sh",
    ] + command
    result = run_tool(args, timeout, stdin=ca_bytes)
    removed = _remove_container(name, timeout)
    return result, removed


def prepare_container_client(args: argparse.Namespace, docker: dict) -> dict:
    """The verified probe client for this run, or the reason there is none (no execution in that case)."""
    client = {
        "mode": "container",
        "tool": "openssl",
        "platform": PROBE_PLATFORM,
        "image_reference": None,
        "approved_index_digest": None,
        "approved_manifest_digest": None,
        "approved_config_digest": None,
        "image_store": docker.get("image_store"),
        "engine": docker.get("engine"),
        "api": docker.get("api"),
        "local_id": None,
        "identity_kind": None,
        "repo_digests": None,
        "verification": None,
        "pulled": False,
        "openssl_version": None,
    }
    context = {"client": client, "image_id": None, "error": None, "cleanup_failed": False}
    try:
        meta = load_probe_metadata(args.image_metadata or default_metadata_path())
        client.update(
            image_reference=meta["reference"],
            approved_index_digest=meta["index"],
            approved_manifest_digest=meta["manifest"],
            approved_config_digest=meta["config"],
        )
        if not docker.get("present") or not docker.get("engine"):
            raise ProbeUnavailable("docker_unavailable")
        if docker.get("image_store") not in _KINDS:
            raise ProbeUnavailable("image_store_unrecognized")
        found, digests, mismatch = find_probe_image(meta, docker["image_store"], args.timeout)
        if found is None and args.allow_pull:
            client["pulled"] = (
                run_tool(["docker", "pull", "--platform", PROBE_PLATFORM, meta["reference"]], PULL_TIMEOUT)["state"]
                == "ok"
            )
            if not client["pulled"]:
                raise ProbeUnavailable("probe_image_pull_failed")
            found, digests, mismatch = find_probe_image(meta, docker["image_store"], args.timeout)
        if found is None:
            raise ProbeUnavailable("probe_image_platform_mismatch" if mismatch else "probe_image_missing")
        client.update(
            local_id=found["id"], identity_kind=found["kind"], repo_digests=digests, verification="typed_local_id"
        )
        context["image_id"] = found["id"]
        version, removed = run_probe_container(found["id"], "none", ["version"], b"", args.timeout)
        context["cleanup_failed"] = not removed
        match = _OPENSSL_VERSION.match(version["stdout"]) if version["state"] == "ok" else None
        client["openssl_version"] = match.group(1) if match else None
    except ProbeUnavailable as exc:
        context["error"] = str(exc)
    return context


def probe_tls_container(target: dict, args: argparse.Namespace, context: dict) -> dict:
    verify_name, verify_kind = _verification(target, args.verify_name)
    trust_store = f"ca_file:{_file_sha256(args.ca_file)}" if args.ca_file else "probe_image_default"
    route = "container_host_network" if args.container_network == "host" else "container_bridge"
    row = tls_row(target, verify_name, verify_kind, dict(context["client"]), trust_store, route)
    if context["error"] or context["image_id"] is None:
        row.update(observe_tls("", 1))
        row["error"] = context["error"] or "probe_image_missing"
        return row
    command = s_client_args(target, verify_name, verify_kind, None)[1:]
    ca_bytes = b""
    if args.ca_file:
        with open(args.ca_file, "rb") as handle:
            ca_bytes = handle.read(MAX_CA_BYTES)
    result, removed = run_probe_container(context["image_id"], args.container_network, command, ca_bytes, args.timeout)
    if result["state"] in ("ok", "failed"):
        row.update(observe_tls(result["stdout"], result["code"]))
    else:
        row.update(observe_tls("", 1))
        row["error"] = "timeout" if result["state"] == "timeout" else "output_unreadable"
    if not removed:
        row["cleanup"] = "failed"
        context["cleanup_failed"] = True
    return row


def ssh_args(target: dict, user: str, identity: str, known_hosts: str, timeout: float) -> list[str]:
    """One verbose, strict, agentless and config-free connection that runs `true` once authenticated."""
    return [
        "ssh", "-v", "-F", "/dev/null",
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "IdentitiesOnly=yes", "-o", f"IdentityFile={identity}", "-o", "IdentityAgent=none",
        "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
        "-o", f"ConnectTimeout={max(1, int(timeout))}",
        "-p", str(target["port"]), "-l", user, "--", target["host"], "true",
    ]  # fmt: skip


def probe_ssh(args: argparse.Namespace, ssh_tool: dict) -> dict:
    target = args.ssh
    row = {
        "id": f"ssh:{target['host']}:{target['port']}:host",
        "kind": "ssh",
        "evidence_class": "live_handshake",
        "observed_at": _now(),
        "target": {"host": target["host"], "port": target["port"], "user": args.ssh_user},
        "route": "collector_host",
        "client": {"mode": "host", "tool": "ssh", "version": ssh_tool.get("version")},
        "known_hosts": f"file:{_file_sha256(args.ssh_known_hosts)}",
    }
    result = run_tool(
        ssh_args(target, args.ssh_user, args.ssh_identity, args.ssh_known_hosts, args.timeout), args.timeout
    )
    if result["state"] in ("ok", "failed"):
        row.update(observe_ssh(result["stderr"], result["code"]))
    else:
        row.update(observe_ssh("", 255))
        row["error"] = {"absent": "client_absent", "timeout": "timeout"}.get(result["state"], "output_unreadable")
    return row


def _tls_observer_module():
    path = COLLECTOR_FILES[2][1]
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location("bioaf_tls_observer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _announce_observation(args: argparse.Namespace) -> None:
    peer = args.observe["peer"]
    print(
        f"crypto_diagnostics: observing {args.observe['container']} -> {peer['host']}:{peer['port']} for "
        f"{args.observe['seconds']} seconds; perform the operation now",
        file=sys.stderr,
        flush=True,
    )


def observe_connections(args: argparse.Namespace, context: dict) -> dict:
    """One passive observation of a running container's own TLS connections to the designated peer."""
    peer = args.observe["peer"]
    module = _tls_observer_module()
    if module is None or context.get("error") or not context.get("image_id"):
        error = "observer_module_missing" if module is None else (context.get("error") or "probe_image_missing")
        return {
            "kind": "tls_observation",
            "target_container": args.observe["container"],
            "peer": f"{peer['host']}:{peer['port']}",
            "operation_ref": args.operation_ref,
            "connections": [],
            "status": "inspection_error",
            "error": error,
            "cleanup_failed": False,
        }
    row = module.observe(
        target=args.observe["container"],
        peer_host=peer["host"],
        peer_port=int(peer["port"]),
        seconds=args.observe["seconds"],
        base_id=context["image_id"],
        base_reference=context["client"]["image_reference"],
        allow_build=args.allow_build,
        run_tool=run_tool,
        env=_tool_env(docker=True),
        timeout=args.timeout,
        on_ready=lambda: _announce_observation(args),
    )
    row["operation_ref"] = args.operation_ref
    return row


def _collector_identity() -> dict:
    files = []
    for rel, path in COLLECTOR_FILES:
        try:
            with open(path, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
        except OSError:
            digest = None
        files.append({"path": rel, "sha256": digest})
    return {"schema_version": SCHEMA_VERSION, "files": files}


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def collect(args: argparse.Namespace) -> dict:
    errors: list = []
    report = {
        "schema": SCHEMA_VERSION,
        "generated_at": _now(),
        "collector": _collector_identity(),
        "host": {
            "os_release": _os_release(),
            "python": {"version": sys.version.split()[0], "ssl_library": _safe(ssl.OPENSSL_VERSION, _TEXT)},
            "tools": {"openssl": inspect_openssl(args.timeout, errors), "ssh": inspect_ssh(args.timeout, errors)},
        },
        "docker": inspect_docker(args.timeout, errors),
        "observations": [],
    }
    report["serving_containers"] = inspect_serving(report["docker"], args.timeout, errors)
    report["installation"] = inspect_installation(args.checkout, args.timeout, errors)
    container = prepare_container_client(args, report["docker"]) if "container" in args.client else None
    for target in args.targets:
        for mode in args.client:
            if mode == "host":
                row = probe_tls_host(target, args, report["host"]["tools"]["openssl"])
            else:
                row = probe_tls_container(target, args, container)
            if row.get("certificate_error"):
                errors.append("tls_certificate_unreadable")
            if row["status"] in ("inspection_error", "unknown"):
                errors.append(f"tls_{row['error'] or row['status']}")
            report["observations"].append(row)
    if args.ssh is not None:
        row = probe_ssh(args, report["host"]["tools"]["ssh"])
        if row["status"] in ("inspection_error", "unknown"):
            errors.append(f"ssh_{row['error'] or row['status']}")
        report["observations"].append(row)
    if args.observe is not None:
        if container is None:
            container = prepare_container_client(args, report["docker"])
        row = observe_connections(args, container)
        if row["status"] != "observed":
            errors.append(row["error"] or f"observation_{row['status']}")
        if any(c["status"] in ("unknown", "not_established") for c in row["connections"]):
            errors.append("observation_connection_unknown")
        if row.pop("cleanup_failed"):
            errors.append("observer_cleanup_failed")
        report["observations"].append(row)
    if container and container["cleanup_failed"]:
        errors.append("probe_cleanup_failed")
    report["errors"] = sorted(set(errors))
    report["completeness"] = "partial" if errors else "complete"
    return report


def write_report(report: dict, path: str | None) -> None:
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if path is None:
        sys.stdout.write(text)
        return
    # A fresh, exclusively created temporary file in the destination directory, then an atomic rename that
    # replaces the final name itself: neither step follows a link someone planted there.
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".crypto-diagnostics-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv: list[str]) -> int:
    try:
        args = parse_args(argv)
    except UsageError as exc:
        print(f"crypto_diagnostics: {exc}", file=sys.stderr)
        return EXIT_USAGE
    signal.signal(signal.SIGTERM, _interrupt)
    signal.signal(signal.SIGINT, _interrupt)
    try:
        report = collect(args)
    except Interrupted:
        for name in sorted(ACTIVE_CONTAINERS):
            _remove_container(name, 10)
        print("crypto_diagnostics: interrupted", file=sys.stderr)
        return EXIT_FATAL
    except Exception:  # noqa: BLE001  any unexpected failure is fatal and reported without detail
        print("crypto_diagnostics: collector_failed", file=sys.stderr)
        return EXIT_FATAL
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        write_report(report, args.output)
    except OSError:
        print("crypto_diagnostics: report_output_failed", file=sys.stderr)
        return EXIT_FATAL
    return EXIT_PARTIAL if report["errors"] else EXIT_COMPLETE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
