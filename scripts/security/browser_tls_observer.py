"""What Chrome negotiates for direct storage transfers (dec-sec step 04b).

Uploads and downloads of research data go from the browser straight to Cloud Storage or S3 with signed URLs; nginx
never sees them, so the ingress measurements do not cover them. This attaches to a Chrome the operator started with
remote debugging on loopback, watches the Network domain of its pages for a bounded window, and reports, for each
request to a designated storage host, only:

    host, method, request type, HTTP status, HTTP protocol (http/1.1, h2, h3), Chrome's connection id, and the TLS
    protocol, key-exchange group and cipher Chrome attached to that response, or Chrome's net error.

Paths, signed query strings, headers, cookies, bodies and certificate details are never kept. Chrome's group field is
optional: a response without it is ``unknown``. HTTP/3 (QUIC) responses are reported as such; nothing disables QUIC.

    python3 scripts/security/browser_tls_observer.py --devtools 127.0.0.1:9222 \\
        --storage-host storage.googleapis.com --seconds 120 --operation-ref upload-fastq --output report.json

Python 3.10+, standard library only. See docs/operations/crypto-diagnostics.md.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import importlib.util
import json
import os
import re
import secrets
import socket
import struct
import sys
import time
import urllib.parse
import urllib.request

SCHEMA = "bioaf-browser-tls/1"
HYBRID_GROUPS = frozenset({"X25519MLKEM768", "SecP256r1MLKEM768", "SecP384r1MLKEM1024"})
# Chrome's names for classical groups.
CLASSICAL_GROUPS = frozenset({"X25519", "P-256", "P-384", "P-521", "X448"})
MAX_SECONDS = 600
MAX_REQUESTS = 5000
# One DevTools message, and everything read in one observation. Events are reduced as they arrive, so memory is
# bounded by one message; the total bounds the work. Reaching either makes the observation incomplete.
MAX_MESSAGE = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
_NAME = re.compile(r"^[A-Za-z0-9 ._/()+-]{1,64}$")
_NET_ERROR = re.compile(r"^net::ERR_[A-Z0-9_]{1,64}$")
_HOST_PATTERN = re.compile(r"^(\*\.)?[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})(?::[0-9]{1,5})?$")
_REF = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_METHODS = frozenset({"GET", "PUT", "POST", "HEAD", "OPTIONS", "DELETE", "PATCH"})
_TYPES = frozenset({"Fetch", "XHR", "Preflight", "Document", "Other", "Media", "Image"})
_PROTOCOLS = frozenset({"http/1.0", "http/1.1", "h2", "h3", "h3-29"})


def _clean(value, pattern=_NAME):
    return value if isinstance(value, str) and pattern.match(value) else None


def _host_port(url: str) -> str | None:
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        port = parts.port or {"https": 443, "http": 80, "wss": 443, "ws": 80}.get(parts.scheme)
    except ValueError:
        return None
    if not host or not port:
        return None
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def host_matcher(patterns):
    """A predicate over ``host:port``. ``name`` or ``name:port`` match exactly; ``*.suffix`` matches subdomains only."""
    rules = []
    for pattern in patterns:
        name, _, port = pattern.partition(":") if not pattern.startswith("[") else (pattern, "", "")
        rules.append((name.lower(), port))

    def match(host_port: str) -> bool:
        host, _, port = host_port.rpartition(":")
        host = host.lower()
        for name, want_port in rules:
            if want_port and want_port != port:
                continue
            if name.startswith("*."):
                if host.endswith(name[1:]) and len(host) > len(name) - 1:
                    return True
            elif host == name:
                return True
        return False

    return match


def _classify(group: str | None, error: str | None) -> str:
    if error:
        return "not_established"
    if group in HYBRID_GROUPS:
        return "hybrid_observed"
    if group in CLASSICAL_GROUPS:
        return "classical_observed"
    return "unknown"


_CACHE_FLAGS = ("fromDiskCache", "fromMemoryCache", "fromPrefetchCache", "fromServiceWorker", "fromEarlyHints")


def _apply_response(row: dict, response, kind=None) -> None:
    """Copy only the allowlisted facts of one hop's response (its status, protocol and TLS details) into ``row``."""
    response = response if isinstance(response, dict) else {}
    security = response.get("securityDetails") or {}
    security = security if isinstance(security, dict) else {}
    status = response.get("status")
    row["http_status"] = status if isinstance(status, int) else None
    protocol = response.get("protocol")
    row["http_protocol"] = protocol if protocol in _PROTOCOLS else None
    connection = response.get("connectionId")
    row["connection_id"] = connection if isinstance(connection, int) else None
    row["tls_protocol"] = _clean(security.get("protocol"))
    row["key_exchange_group"] = _clean(security.get("keyExchangeGroup")) or None
    row["cipher"] = _clean(security.get("cipher"))
    # A response from Chrome's caches (or a service worker) repeats TLS facts of an earlier connection, if any: it is
    # not a negotiation that happened in this window.
    if any(response.get(flag) is True for flag in _CACHE_FLAGS):
        row["from_cache"] = True
    # Chrome labels a CORS preflight only on its response.
    if kind in _TYPES:
        row["type"] = kind


class Summary:
    """Reduces DevTools Network events as they arrive to one allowlisted record per request hop to a designated host.

    Nothing else from an event is held: no URL, path, query, header or body. Chrome reuses a request id across
    redirects, sending the previous hop's response as ``redirectResponse`` on the next ``requestWillBeSent``, so each
    hop is its own record, takes only its own response, and a hop to an undesignated host stops the attribution.
    ``incomplete`` names a limit that cut the observation short.
    """

    def __init__(self, patterns):
        self._match = host_matcher(patterns)
        self._rows: list[dict] = []
        self._active: dict[str, int] = {}  # session/request id -> the designated hop that request is on now
        self.incomplete: str | None = None

    def feed(self, event) -> None:
        if not isinstance(event, dict):
            return
        method, params = event.get("method"), event.get("params")
        if not isinstance(params, dict):
            return
        key = f"{event.get('sessionId', '')}/{params.get('requestId', '')}"
        if method == "Network.requestWillBeSent":
            hop = self._active.pop(key, None)
            if hop is not None and "redirectResponse" in params:
                _apply_response(self._rows[hop], params.get("redirectResponse"))
            request = params.get("request")
            request = request if isinstance(request, dict) else {}
            host = _host_port(str(request.get("url", "")))
            if host is None or not self._match(host):
                return
            if len(self._rows) >= MAX_REQUESTS:
                self.incomplete = self.incomplete or "request_limit"
                return
            verb = request.get("method")
            kind = params.get("type")
            self._rows.append(
                {
                    "host": host,
                    "method": verb if verb in _METHODS else None,
                    "type": kind if kind in _TYPES else None,
                    "http_status": None,
                    "http_protocol": None,
                    "connection_id": None,
                    "tls_protocol": None,
                    "key_exchange_group": None,
                    "cipher": None,
                    "error": None,
                    "from_cache": False,
                    "status": "unknown",
                }
            )
            self._active[key] = len(self._rows) - 1
        elif method == "Network.responseReceived" and key in self._active:
            _apply_response(self._rows[self._active[key]], params.get("response"), params.get("type"))
        elif method == "Network.requestServedFromCache" and key in self._active:
            self._rows[self._active[key]]["from_cache"] = True
        elif method == "Network.loadingFailed" and key in self._active:
            row = self._rows[self._active.pop(key)]
            row["error"] = _clean(params.get("errorText"), _NET_ERROR) or "net::ERR_UNKNOWN"

    def requests(self) -> list[dict]:
        """The records in the order Chrome sent the requests, each classified."""
        out = []
        for row in self._rows:
            row = dict(row)
            # A request that failed after its response arrived (a download Chrome hands to its download manager ends
            # in net::ERR_ABORTED) was established: its response carries the group. Without a response, it was not.
            if row["from_cache"]:
                # No connection was made for it in this window: never live evidence, and no TLS facts are kept.
                row.update(connection_id=None, tls_protocol=None, key_exchange_group=None, cipher=None, status="cached")
                out.append(row)
                continue
            established = row["http_status"] is not None
            if row["error"] and not established:
                row["key_exchange_group"] = None
            row["status"] = _classify(row["key_exchange_group"], None if established else row["error"])
            out.append(row)
        return out


def summarize(events, patterns) -> list[dict]:
    """One allowlisted record per request hop to a designated host, in the order Chrome sent them."""
    summary = Summary(patterns)
    for event in events:
        summary.feed(event)
    return summary.requests()


# --- a minimal DevTools WebSocket client (loopback only) -------------------------------------------------


class DevToolsError(Exception):
    """The browser could not be observed; the argument is the sanitized category."""


class DevToolsVolumeLimit(DevToolsError):
    """More than MAX_TOTAL_BYTES came from DevTools: what was reduced so far stands, but the window is incomplete."""

    def __init__(self) -> None:
        super().__init__("devtools_volume_limit")


class _Socket:
    def __init__(self, url: str, timeout: float):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "ws" or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise DevToolsError("devtools_not_loopback")
        self.sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        self.sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk or len(head) > 65536:
                raise DevToolsError("devtools_handshake_failed")
            head += chunk
        head, rest = head.split(b"\r\n\r\n", 1)
        if not head.startswith(b"HTTP/1.1 101"):
            raise DevToolsError("devtools_handshake_failed")
        self._start(self.sock, rest)

    @classmethod
    def wrap(cls, sock, buffer: bytes = b"") -> _Socket:
        """A reader over an already connected WebSocket ``sock`` (``buffer``: bytes already read past the handshake)."""
        self = cls.__new__(cls)
        self._start(sock, buffer)
        return self

    def _start(self, sock, buffer: bytes) -> None:
        self.sock = sock
        self.buffer = bytearray(buffer)
        self.received = 0
        # Frame state survives a timeout: a frame is consumed only once whole, a message's earlier fragments and an
        # oversized message's remaining bytes to skip are kept here, so a retry continues exactly where it stopped.
        self._message = bytearray()
        self._oversized = False
        self._skip_left = 0
        self._skip_fin = False

    def _fill(self, n: int) -> None:
        """Have at least ``n`` bytes buffered. A timeout leaves everything read so far in the buffer."""
        while len(self.buffer) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise DevToolsError("devtools_closed")
            self.received += len(chunk)
            if self.received > MAX_TOTAL_BYTES:
                raise DevToolsVolumeLimit()
            self.buffer += chunk

    def _header(self) -> tuple[int, int, bool, int]:
        """(header size, opcode, final, payload length) of the frame at the head of the buffer, not consumed."""
        self._fill(2)
        first, second = self.buffer[0], self.buffer[1]
        size, length = 2, second & 0x7F
        if length == 126:
            self._fill(4)
            size, length = 4, struct.unpack("!H", self.buffer[2:4])[0]
        elif length == 127:
            self._fill(10)
            size, length = 10, struct.unpack("!Q", self.buffer[2:10])[0]
        return size, first & 0x0F, bool(first & 0x80), length

    def send(self, message: dict) -> None:
        payload = json.dumps(message).encode()
        mask = secrets.token_bytes(4)
        header = bytes([0x81])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def receive(self) -> dict | None:
        """The next JSON message, None on a control frame, or ``{"_oversized": True}`` for a message over
        MAX_MESSAGE, which is read past without being kept. A socket timeout may interrupt it at any byte; calling
        it again resumes the same frame."""
        while True:
            if self._skip_left:
                self._fill(1)
                take = min(self._skip_left, len(self.buffer))
                del self.buffer[:take]
                self._skip_left -= take
                if self._skip_left:
                    continue
                if self._skip_fin:
                    self._oversized = self._skip_fin = False
                    return {"_oversized": True}
                continue
            size, opcode, final, length = self._header()
            if opcode == 0x8:
                raise DevToolsError("devtools_closed")
            if opcode in (0x9, 0xA):
                if length > 125:
                    raise DevToolsError("devtools_protocol_error")
                self._fill(size + length)
                del self.buffer[: size + length]
                return None
            if self._oversized or len(self._message) + length > MAX_MESSAGE:
                self._oversized = True
                self._message = bytearray()
                del self.buffer[:size]
                self._skip_left, self._skip_fin = length, final
                if length == 0 and final:
                    self._oversized = False
                    return {"_oversized": True}
                continue
            self._fill(size + length)
            self._message += self.buffer[size : size + length]
            del self.buffer[: size + length]
            if final:
                message, self._message = bytes(self._message), bytearray()
                return json.loads(message.decode("utf-8", "replace"))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def observe(devtools: str, patterns, seconds: int, timeout: float = 10.0, on_ready=None) -> dict:
    """Watch every page of the browser at ``devtools`` (host:port, loopback) for ``seconds``."""
    row = {"requests": [], "status": "inspection_error", "error": None, "browser": None}
    try:
        with urllib.request.urlopen(f"http://{devtools}/json/version", timeout=timeout) as reply:  # noqa: S310
            version = json.loads(reply.read(65536))
    except (OSError, ValueError):
        row["error"] = "devtools_unreachable"
        return row
    row["browser"] = _clean(str(version.get("Browser", "")), re.compile(r"^[A-Za-z0-9 ./_-]{1,64}$"))
    summary = Summary(patterns)
    conn = None
    try:
        conn = _Socket(str(version.get("webSocketDebuggerUrl", "")), timeout)
        next_id = [0]
        # Network.enable requests not yet acknowledged; the window opens only when every page is being watched.
        pending: set = set()

        def send(method, params=None, session=None) -> int:
            next_id[0] += 1
            message = {"id": next_id[0], "method": method, "params": params or {}}
            if session:
                message["sessionId"] = session
            conn.send(message)
            return next_id[0]

        # New pages start paused until their Network domain is on, so their first requests are not missed;
        # pages already open are attached explicitly from the discovery events.
        startup = {
            send("Target.setDiscoverTargets", {"discover": True}),
            send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}),
        }
        attaching: set = set()
        watched: dict = {}
        sessions: set = set()
        ready_at = None
        give_up = time.monotonic() + timeout
        deadline = None
        conn.sock.settimeout(0.5)
        while deadline is None or time.monotonic() < deadline:
            if deadline is None and time.monotonic() > give_up:
                raise DevToolsError("devtools_attach_timeout")
            try:
                message = conn.receive()
            except (TimeoutError, socket.timeout):
                message = None
            if message and message.get("_oversized"):
                summary.incomplete = summary.incomplete or "devtools_message_too_large"
            elif message:
                reply = message.get("id")
                startup.discard(reply)
                pending.discard(reply)
                attaching.discard(reply)
                method, params = message.get("method"), message.get("params") or {}
                if method == "Target.targetCreated":
                    info = params.get("targetInfo") or {}
                    target = info.get("targetId")
                    if info.get("type") == "page" and not info.get("attached") and target not in watched:
                        attaching.add(send("Target.attachToTarget", {"targetId": target, "flatten": True}))
                elif method == "Target.attachedToTarget":
                    # Auto-attach and the explicit attach can both reach one page: watch each page through exactly
                    # one session, or every request would be counted twice.
                    session = params.get("sessionId")
                    info = params.get("targetInfo") or {}
                    target = info.get("targetId")
                    if info.get("type") != "page" or target in watched:
                        send("Runtime.runIfWaitingForDebugger", {}, session)
                        send("Target.detachFromTarget", {"sessionId": session})
                        continue
                    watched[target] = session
                    sessions.add(session)
                    # No request bodies in the events: they are never kept, so do not have Chrome send them. Chrome
                    # reads 0 as "no limit" (a 1 MiB upload arrives as a 5.6 MB message), so ask for at most 1 byte.
                    pending.add(send("Network.enable", {"maxPostDataSize": 1}, session))
                    send("Runtime.runIfWaitingForDebugger", {}, session)
                elif (
                    method
                    in (
                        "Network.requestWillBeSent",
                        "Network.responseReceived",
                        "Network.requestServedFromCache",
                        "Network.loadingFailed",
                    )
                    and message.get("sessionId") in sessions
                ):
                    summary.feed(message)
            if ready_at is None and not startup and not pending and not attaching:
                ready_at = time.monotonic()
                deadline = ready_at + seconds
                if on_ready is not None:
                    on_ready()
    except DevToolsVolumeLimit:
        summary.incomplete = summary.incomplete or "devtools_volume_limit"
    except DevToolsError as exc:
        row["error"] = str(exc)
    except (OSError, ValueError):
        row["error"] = "devtools_failed"
    finally:
        if conn is not None:
            conn.close()
    if row["error"] is None:
        row["requests"] = summary.requests()
        if summary.incomplete:
            # What was reduced is kept, but the window may be missing requests, so it is never a result.
            row["status"] = "incomplete"
            row["error"] = f"incomplete_{summary.incomplete}"
        else:
            row["status"] = "observed" if row["requests"] else "none_seen"
    return row


def _collector():
    """The diagnostics collector beside this file, for its report writer: a fresh, exclusively created temporary
    file in the destination directory renamed over the final name, so a link planted there is never followed."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crypto_diagnostics.py")
    spec = importlib.util.spec_from_file_location("bioaf_crypto_diagnostics", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise SystemExit(2)


def main(argv: list[str]) -> int:
    parser = _Parser(prog="browser_tls_observer.py")
    parser.add_argument("--devtools", default="127.0.0.1:9222")
    parser.add_argument("--storage-host", action="append", default=[])
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--operation-ref")
    parser.add_argument("--output")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        print("browser_tls_observer: invalid arguments; see --help", file=sys.stderr)
        return 2
    host, _, port = args.devtools.rpartition(":")
    valid = (
        host in ("127.0.0.1", "localhost", "[::1]")
        and port.isdigit()
        and 1 <= int(port) <= 65535
        and args.storage_host
        and len(args.storage_host) <= 8
        and all(_HOST_PATTERN.match(h) for h in args.storage_host)
        and 1 <= args.seconds <= MAX_SECONDS
        and (args.operation_ref is None or _REF.match(args.operation_ref))
    )
    if not valid:
        print("browser_tls_observer: invalid arguments; see --help", file=sys.stderr)
        return 2

    def ready():
        print(
            f"browser_tls_observer: observing for {args.seconds} seconds; perform the transfer now",
            file=sys.stderr,
            flush=True,
        )

    row = observe(args.devtools, args.storage_host, args.seconds, on_ready=ready)
    report = {
        "schema": SCHEMA,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "operation_ref": args.operation_ref,
        "storage_hosts": args.storage_host,
        **row,
    }
    _collector().write_report(report, args.output)
    unknown = any(r["status"] in ("unknown", "not_established", "cached") for r in row["requests"])
    return 0 if row["status"] == "observed" and not unknown else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
