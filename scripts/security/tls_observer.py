"""Passive TLS key-establishment observation for one designated peer (dec-sec step 04c).

The diagnostics collector (crypto_diagnostics.py) uses this to report what a running bioAF service's own client
connections actually negotiated, without changing the service. A short-lived capture container joins the service's
network namespace with only NET_RAW (non-promiscuous, read-only root, no new privileges) and streams packets for one
TCP port to a decoder container that has no network, no capabilities and no root. tshark decodes the TLS handshake
(including TCP reassembly); this module keeps only allowlisted facts per connection. Nothing is written to disk:
no packet capture, key log or payload is kept anywhere.

What it can and cannot say:
- The group comes from the final ServerHello of each TLS 1.3 connection (a HelloRetryRequest is recorded apart).
- ``client_outcome`` is what the client did next: ``continued`` (it sent encrypted records and no alert) or
  ``refused`` (it sent an alert). It is not proof that the certificate verified; pair it with the operation's own
  result.
- TLS 1.2, a missing ServerHello, an unrecognized or pre-standard group: ``unknown``, never guessed.

Python 3.10+, standard library only (it runs on the host, like the collector).
"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import subprocess
import threading
import time

HYBRID_GROUP_IDS = {4588: "X25519MLKEM768", 4587: "SecP256r1MLKEM768", 4589: "SecP384r1MLKEM1024"}
CLASSICAL_GROUP_IDS = {
    23: "secp256r1",
    24: "secp384r1",
    25: "secp521r1",
    29: "X25519",
    30: "X448",
    256: "ffdhe2048",
    257: "ffdhe3072",
    258: "ffdhe4096",
    259: "ffdhe6144",
    260: "ffdhe8192",
}
# Draft Kyber code points some clients still offer. Named so an operator can see them, never counted as ML-KEM.
PRE_STANDARD_GROUP_IDS = {25497: "X25519Kyber768Draft00", 25498: "SecP256r1Kyber768Draft00"}

# RFC 8446 4.1.3: a ServerHello with this random is a HelloRetryRequest.
HRR_RANDOM = "cf21ad74e59a6111be1d8c021e65b891c2a211167abb8c5e079e09e2c8a8339c"

# The tshark fields, in this order (``-T fields -E separator=/t -E occurrence=a -E aggregator=,``).
FIELDS = (
    "frame.time_epoch",
    "tcp.stream",
    "ip.src",
    "ipv6.src",
    "tcp.srcport",
    "ip.dst",
    "ipv6.dst",
    "tcp.dstport",
    "tls.record.content_type",
    "tls.record.opaque_type",
    "tls.handshake.type",
    "tls.handshake.random",
    "tls.handshake.extensions_key_share_group",
    "tls.handshake.extensions_key_share_selected_group",
    "tls.handshake.extensions.supported_version",
)

_TIME = re.compile(r"^[0-9]{1,12}\.[0-9]{1,9}$")
_INT = re.compile(r"^[0-9]{1,6}$")
_INTS = re.compile(r"^[0-9]{1,6}(?:,[0-9]{1,6}){0,63}$")
_HEX32 = re.compile(r"^[0-9a-f]{64}(?:,[0-9a-f]{64}){0,3}$")
_VERSIONS = re.compile(r"^0x[0-9a-f]{4}(?:,0x[0-9a-f]{4}){0,15}$")
MAX_ROWS = 20000
MAX_CONNECTIONS = 256


def group_name(group_id: int) -> str:
    for table in (HYBRID_GROUP_IDS, CLASSICAL_GROUP_IDS, PRE_STANDARD_GROUP_IDS):
        if group_id in table:
            return table[group_id]
    return f"0x{group_id:04x}"


def _address(v4: str, v6: str) -> str | None:
    text = v4 or v6
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _ints(text: str) -> list[int] | None:
    if text == "":
        return []
    if not _INTS.match(text):
        return None
    return [int(v) for v in text.split(",")]


def _row(line: str) -> dict | None:
    cols = line.split("\t")
    if len(cols) != len(FIELDS):
        return None
    f = dict(zip(FIELDS, cols))
    if not _TIME.match(f["frame.time_epoch"]) or not _INT.match(f["tcp.stream"]):
        return None
    src, dst = _address(f["ip.src"], f["ipv6.src"]), _address(f["ip.dst"], f["ipv6.dst"])
    if src is None or dst is None or not _INT.match(f["tcp.srcport"]) or not _INT.match(f["tcp.dstport"]):
        return None
    content, opaque = _ints(f["tls.record.content_type"]), _ints(f["tls.record.opaque_type"])
    handshake = _ints(f["tls.handshake.type"])
    shares, selected = (
        _ints(f["tls.handshake.extensions_key_share_group"]),
        _ints(f["tls.handshake.extensions_key_share_selected_group"]),
    )
    random, versions = f["tls.handshake.random"], f["tls.handshake.extensions.supported_version"]
    if None in (content, opaque, handshake, shares, selected):
        return None
    if random and not _HEX32.match(random):
        return None
    if versions and not _VERSIONS.match(versions):
        return None
    return {
        "time": float(f["frame.time_epoch"]),
        "stream": int(f["tcp.stream"]),
        "src": (src, int(f["tcp.srcport"])),
        "dst": (dst, int(f["tcp.dstport"])),
        "content": content,
        "opaque": opaque,
        "handshake": handshake,
        "randoms": random.split(",") if random else [],
        "shares": shares,
        "selected": selected,
        "versions": versions.split(",") if versions else [],
    }


def _endpoint(addr: tuple[str, int]) -> str:
    host, port = addr
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _connection(rows: list[dict]) -> dict | None:
    client = server = None
    offered: list[int] = []
    hello_retry, retry_group, final = False, None, None
    for row in rows:
        if 1 in row["handshake"] and client is None:
            client, server = row["src"], row["dst"]
            offered = row["shares"]
        if 2 in row["handshake"]:
            server = server or row["src"]
            client = client or row["dst"]
            if HRR_RANDOM in row["randoms"]:
                hello_retry = True
                retry_group = row["selected"][0] if row["selected"] else None
            else:
                final = row
    if server is None:
        return None
    result = {
        "started_at": rows[0]["time"],
        "server": _endpoint(server),
        "client_port": client[1] if client else None,
        "client_offered_key_shares": [group_name(g) for g in offered],
        "hello_retry": hello_retry,
        "retry_group": group_name(retry_group) if retry_group is not None else None,
        "protocol": None,
        "group": None,
        "group_id": None,
        "client_outcome": "unknown",
        "status": "unknown",
        "error": None,
    }
    if final is None:
        result["error"] = "server_hello_not_seen"
        return result
    after = [r for r in rows if r["time"] >= final["time"] and r["src"] == client and r is not final]
    if any(21 in r["content"] for r in after):
        result["client_outcome"] = "refused"
    elif any(23 in r["opaque"] or 23 in r["content"] for r in after):
        result["client_outcome"] = "continued"
    versions = final["versions"]
    if "0x0304" not in versions:
        result.update(protocol="TLSv1.2" if not versions or "0x0303" in versions else None, error="not_tls13")
        return result
    result["protocol"] = "TLSv1.3"
    if len(final["shares"]) != 1:
        result["error"] = "group_not_seen"
        return result
    gid = final["shares"][0]
    result.update(group=group_name(gid), group_id=gid)
    if result["client_outcome"] == "refused":
        result["status"] = "not_established"
    elif gid in PRE_STANDARD_GROUP_IDS:
        result["error"] = "pre_standard_group"
    elif gid not in HYBRID_GROUP_IDS and gid not in CLASSICAL_GROUP_IDS:
        result["error"] = "unclassified_group"
    elif result["client_outcome"] != "continued":
        result["error"] = "completion_not_seen"
    else:
        result["status"] = "hybrid_observed" if gid in HYBRID_GROUP_IDS else "classical_observed"
    return result


def parse_fields(lines, peer_port: int | None = None) -> list[dict]:
    """One fact set per TCP connection, oldest first, from tshark field rows. Malformed rows are dropped."""
    return parse_connections(lines, peer_port)[0]


def parse_connections(lines, peer_port: int | None = None, servers=None) -> tuple[list[dict], str | None]:
    """(connections, why incomplete): the connections to ``peer_port`` (and, if given, to one of ``servers``),
    oldest first, at most MAX_CONNECTIONS. More rows than MAX_ROWS (``row_limit``) or more connections than
    MAX_CONNECTIONS (``connection_limit``) is reported, never silently dropped: a later connection may be the one
    that was not protected."""
    incomplete = None
    streams: dict[int, list[dict]] = {}
    for count, line in enumerate(lines):
        if count >= MAX_ROWS:
            incomplete = "row_limit"
            break
        row = _row(line.rstrip("\r\n"))
        if row is not None:
            streams.setdefault(row["stream"], []).append(row)
    out = []
    for rows in streams.values():
        rows.sort(key=lambda r: r["time"])
        conn = _connection(rows)
        if conn is None:
            continue
        if peer_port is not None and not conn["server"].endswith(f":{peer_port}"):
            continue
        if servers is not None and conn["server"] not in servers:
            continue
        out.append(conn)
    out.sort(key=lambda c: c["started_at"])
    if len(out) > MAX_CONNECTIONS:
        incomplete = incomplete or "connection_limit"
    return out[:MAX_CONNECTIONS], incomplete


# --- running an observation ------------------------------------------------------------------------------

# Debian trixie's Wireshark, exactly this version, on the verified probe base (docs/operations/crypto-diagnostics.md).
TSHARK_VERSION = "4.4.19-0+deb13u1"
OBSERVER_LABEL = "bioaf.diagnostics=observer"
PLATFORM = "linux/amd64"
MAX_SECONDS = 120
MAX_PACKETS = 20000
MAX_DECODER_BYTES = 4 * 1024 * 1024
BUILD_TIMEOUT = 900
READY_TIMEOUT = 30
# Packets stream over the capture container's stdout. Docker's logging driver would otherwise keep a copy of
# that stream (and could forward it to an installation's log destination), so no observer container logs.
NO_LOGS = ("--log-driver", "none")
_PACKET_COUNT = re.compile(rb"^Packets captured: (\d+)\s*$")
_RECEIVED_DROPPED = re.compile(rb"^Packets received/dropped on interface .*: (\d+)/(\d+)")
_CONTAINER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_PINNED = re.compile(r"^[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")


class ObserverUnavailable(Exception):
    """The observation cannot run; the argument is the sanitized error category."""


def observer_tag(base_id: str) -> str:
    if not _IMAGE_ID.match(base_id):
        raise ObserverUnavailable("observer_base_invalid")
    return f"bioaf-tls-observer:tshark-{TSHARK_VERSION.replace('+', '-')}-{base_id.split(':', 1)[1][:12]}"


def observer_recipe(base_reference: str) -> str:
    """The observer image: the verified, digest-pinned probe base plus Debian's tshark at exactly TSHARK_VERSION.
    BuildKit resolves FROM by reference, not by local image ID; the digest pins the same content."""
    if not _PINNED.match(base_reference):
        raise ObserverUnavailable("observer_base_invalid")
    return (
        f"FROM {base_reference}\n"
        "RUN apt-get -o Acquire::Retries=5 update -qq \\\n"
        "    && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \\\n"
        f"       tshark={TSHARK_VERSION} wireshark-common={TSHARK_VERSION} \\\n"
        "    && rm -rf /var/lib/apt/lists/*\n"
    )


def capture_args(name: str, target: str, image: str, addresses: list[str], port: int, seconds: int) -> list[str]:
    """Capture in the target's network namespace: NET_RAW only, non-promiscuous, read-only, packets to stdout."""
    hosts = " or ".join(f"host {a}" for a in addresses)
    bpf = f"tcp port {port} and ({hosts})"
    return [
        "docker", "run", "--rm", "-i", "--name", name, "--label", OBSERVER_LABEL, "--pull=never", *NO_LOGS,
        "--platform", PLATFORM, "--network", f"container:{target}", "--cap-drop", "ALL", "--cap-add", "NET_RAW",
        "--security-opt", "no-new-privileges", "--read-only", "--memory", "128m", "--pids-limit", "16",
        image, "dumpcap", "-q", "-p", "-i", "any", "-f", bpf, "-a", f"duration:{seconds}", "-c", str(MAX_PACKETS),
        "-w", "-",
    ]  # fmt: skip


def decoder_args(name: str, image: str) -> list[str]:
    """Decode from stdin with no network, no capabilities, not root, read-only: field rows only."""
    fields = []
    for field in FIELDS:
        fields += ["-e", field]
    return [
        "docker", "run", "--rm", "-i", "--name", name, "--label", OBSERVER_LABEL, "--pull=never", *NO_LOGS,
        "--platform", PLATFORM, "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--read-only", "--user", "65532:65532", "--memory", "512m", "--pids-limit", "16",
        image, "tshark", "-n", "-r", "-", "-Y", "tls", "-T", "fields", "-E", "separator=/t", "-E", "occurrence=a",
        "-E", "aggregator=,",
    ] + fields  # fmt: skip


_RESOLVE = (
    "import socket,sys\n"
    "a=sorted({i[4][0] for i in socket.getaddrinfo(sys.argv[1],int(sys.argv[2]),proto=socket.IPPROTO_TCP)})\n"
    "print(' '.join(a[:8]))"
)


def resolve_args(target: str, image: str, host: str, port: int) -> list[str]:
    """Resolve the peer the way the target does (its namespace and resolver), with no privileges."""
    return [
        "docker", "run", "--rm", "--label", OBSERVER_LABEL, "--pull=never", *NO_LOGS, "--platform", PLATFORM,
        "--network", f"container:{target}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--read-only", "--user", "65532:65532", "--memory", "64m", image, "python3", "-I", "-c", _RESOLVE, host,
        str(port),
    ]  # fmt: skip


def _addresses(text: str) -> list[str]:
    out = []
    for item in text.split():
        try:
            out.append(str(ipaddress.ip_address(item)))
        except ValueError:
            return []
    return out


def _drain(stream, sink: list, limit: int, state: dict) -> None:
    """Keep at most ``limit`` bytes; anything past it sets ``state["overflow"]`` (never a silent truncation)."""
    size = 0
    try:
        for chunk in iter(lambda: stream.read(65536), b""):
            if size + len(chunk) > limit:
                state["overflow"] = True
                sink.append(chunk[: max(0, limit - size)])
                size = limit
                continue
            size += len(chunk)
            sink.append(chunk)
    except (OSError, ValueError):
        state["read_error"] = True


def _stream_observation(cap: list[str], dec: list[str], names: list[str], env: dict, seconds: int, on_ready) -> dict:
    """Run capture | decode. {state: ok|not_ready|timeout|failed|oversized|incomplete, lines, incomplete}.
    ``incomplete`` names why a decoded run may be missing connections: packet_limit, packets_dropped or
    packet_count_unreported. Decoder output past its limit, or not fully read, is never returned as lines."""
    capture = subprocess.Popen(cap, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)
    decoder = subprocess.Popen(
        dec, stdin=capture.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, start_new_session=True
    )
    capture.stdout.close()  # the decoder owns the pipe now
    out: list = []
    drained: dict = {}
    reader = threading.Thread(target=_drain, args=(decoder.stdout, out, MAX_DECODER_BYTES, drained), daemon=True)
    reader.start()
    ready = threading.Event()
    counts: dict = {}

    def watch_ready() -> None:
        for raw in iter(capture.stderr.readline, b""):
            raw = raw.strip(b"\r\n ")  # dumpcap rewrites its count line in place: "\rPackets captured: N"
            if raw.startswith(b"Capturing on"):
                ready.set()
            elif match := _PACKET_COUNT.match(raw):
                counts["captured"] = int(match.group(1))
            elif match := _RECEIVED_DROPPED.match(raw):
                counts["dropped"] = int(match.group(2))
        ready.set()

    watcher = threading.Thread(target=watch_ready, daemon=True)
    watcher.start()
    try:
        if not ready.wait(READY_TIMEOUT) or capture.poll() is not None:
            return {"state": "not_ready", "lines": []}
        if on_ready is not None:
            on_ready()
        deadline = time.monotonic() + seconds + READY_TIMEOUT
        for proc in (capture, decoder):
            try:
                proc.wait(timeout=max(1.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                return {"state": "timeout", "lines": []}
        reader.join(timeout=5)
        watcher.join(timeout=5)
    finally:
        for proc in (capture, decoder):
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        for name in names:
            subprocess.run(["docker", "rm", "-f", name], env=env, capture_output=True, timeout=30, check=False)
    if drained.get("overflow"):
        return {"state": "oversized", "lines": [], "incomplete": "decoder_output_limit"}
    if reader.is_alive() or drained.get("read_error"):
        return {"state": "incomplete", "lines": [], "incomplete": "decoder_output_unread"}
    if capture.returncode != 0 or decoder.returncode != 0:
        return {"state": "failed", "lines": []}
    incomplete = None
    if watcher.is_alive() or "captured" not in counts:
        incomplete = "packet_count_unreported"
    elif counts["captured"] >= MAX_PACKETS:
        incomplete = "packet_limit"
    elif counts.get("dropped", 0) > 0:
        incomplete = "packets_dropped"
    return {"state": "ok", "lines": b"".join(out).decode("utf-8", "replace").splitlines(), "incomplete": incomplete}


def observe(
    *,
    target: str,
    peer_host: str,
    peer_port: int,
    seconds: int,
    base_id: str,
    base_reference: str,
    allow_build: bool,
    run_tool,
    env: dict,
    timeout: float,
    on_ready=None,
) -> dict:
    """One passive observation of ``target``'s connections to the peer for ``seconds``. Never raises for an
    unavailable observation: the row says why."""
    row = {
        "kind": "tls_observation",
        "target_container": target,
        "peer": f"{peer_host}:{peer_port}",
        "peer_addresses": [],
        "seconds": seconds,
        "observer": {
            "tshark": TSHARK_VERSION,
            "image": None,
            "built": False,
            "capture": "NET_RAW only, non-promiscuous",
        },
        "connections": [],
        "status": "inspection_error",
        "error": None,
        "cleanup_failed": False,
    }
    names: list[str] = []
    try:
        if not _CONTAINER.match(target) or not 1 <= seconds <= MAX_SECONDS:
            raise ObserverUnavailable("observer_arguments_invalid")
        running = run_tool(["docker", "inspect", "--format", "{{.State.Running}}", target], timeout)
        if running["state"] != "ok" or running["stdout"].strip() != "true":
            raise ObserverUnavailable("target_not_running")
        tag = observer_tag(base_id)
        present = run_tool(["docker", "image", "inspect", "--format", "{{.Id}}", tag], timeout)["state"] == "ok"
        if not present:
            if not allow_build:
                raise ObserverUnavailable("observer_image_missing")
            built = run_tool(
                ["docker", "build", "-q", "--pull=false", "--platform", PLATFORM, "--label", OBSERVER_LABEL,
                 "-t", tag, "-"],
                BUILD_TIMEOUT,
                stdin=observer_recipe(base_reference).encode(),
            )  # fmt: skip
            if built["state"] != "ok":
                raise ObserverUnavailable("observer_image_build_failed")
            row["observer"]["built"] = True
        row["observer"]["image"] = tag
        resolved = run_tool(resolve_args(target, tag, peer_host, peer_port), timeout)
        addresses = _addresses(resolved["stdout"]) if resolved["state"] == "ok" else []
        if not addresses:
            raise ObserverUnavailable("peer_unresolved")
        row["peer_addresses"] = addresses
        run = f"{os.getpid()}-{secrets.token_hex(4)}"
        names = [f"bioaf-tls-capture-{run}", f"bioaf-tls-decode-{run}"]
        result = _stream_observation(
            capture_args(names[0], target, tag, addresses, peer_port, seconds),
            decoder_args(names[1], tag),
            names,
            env,
            seconds,
            on_ready,
        )
        if result["state"] != "ok":
            raise ObserverUnavailable(f"observation_{result['state']}")
        allowed = {f"[{a}]:{peer_port}" if ":" in a else f"{a}:{peer_port}" for a in addresses}
        row["connections"], cut = parse_connections(result["lines"], peer_port=peer_port, servers=allowed)
        incomplete = result.get("incomplete") or cut
        if incomplete:
            # What was decoded is kept, but the window may be missing connections, so it is never a result.
            row["status"] = "incomplete"
            row["error"] = f"observation_incomplete_{incomplete}"
        else:
            row["status"] = "observed" if row["connections"] else "none_seen"
    except ObserverUnavailable as exc:
        row["error"] = str(exc)
    finally:
        for name in names:
            left = run_tool(["docker", "ps", "-aq", "--filter", f"name=^{name}$"], timeout)
            if left["state"] != "ok" or left["stdout"].strip():
                row["cleanup_failed"] = True
    return row
