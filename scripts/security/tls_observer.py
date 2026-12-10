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
import re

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
    streams: dict[int, list[dict]] = {}
    for count, line in enumerate(lines):
        if count >= MAX_ROWS:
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
        out.append(conn)
    out.sort(key=lambda c: c["started_at"])
    return out[:MAX_CONNECTIONS]
