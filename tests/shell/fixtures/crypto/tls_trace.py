"""Key-share facts of one TLS handshake, read from `openssl s_client -trace` output on stdin (dec-sec step 02).

Prints one JSON object: the groups the first ClientHello offered, the key shares it sent, whether the server
answered with a HelloRetryRequest and for which group, how many ClientHellos were sent, and the protocol and
group finally negotiated. Group names are normalized by their IANA code point, so the trace's `ecdh_x25519`
and the summary's `X25519` compare equal. Exits non-zero when the output holds no handshake at all.
"""

from __future__ import annotations

import json
import re
import sys

# IANA TLS Supported Groups code points to the names the rest of the diagnostics use.
GROUPS = {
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
    4587: "SecP256r1MLKEM768",
    4588: "X25519MLKEM768",
    4589: "SecP384r1MLKEM1024",
}

# RFC 8446 4.1.3: a HelloRetryRequest is a ServerHello whose random is this fixed value.
HRR_TIME = "0xCF21AD74"
HRR_BYTES = "E59A6111BE1D8C021E65B891C2A211167ABB8C5E079E09E2C8A8339C"

_MESSAGE = re.compile(r"^\s+([A-Za-z]+), Length=\d+$")
_EXTENSION = re.compile(r"^\s+extension_type=([a-z_]+)\(\d+\)")
# "ecdh_x25519 (29)", "secp256r1 (P-256) (23)", "NamedGroup: X25519MLKEM768 (4588)": the code point is last.
_ENTRY = re.compile(r"^\s+(?:NamedGroup: )?\S+(?: \([^)]*\))? \((\d+)\)$")


def _name(code: str) -> str:
    return GROUPS.get(int(code), f"unknown({code})")


def _value(lines: list[str], prefix: str) -> str | None:
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def read(text: str) -> dict:
    lines = text.splitlines()
    hellos = []  # [kind, {"groups": [...], "shares": [...], "time": ..., "bytes": ...}]
    message = extension = None
    for line in lines:
        start = _MESSAGE.match(line)
        if start:
            message = start.group(1)
            extension = None
            if message in ("ClientHello", "ServerHello"):
                hellos.append((message, {"groups": [], "shares": [], "time": None, "bytes": None}))
            continue
        if message not in ("ClientHello", "ServerHello") or not hellos:
            continue
        facts = hellos[-1][1]
        ext = _EXTENSION.match(line)
        if ext:
            extension = ext.group(1)
            continue
        stripped = line.strip()
        if stripped.startswith("gmt_unix_time="):
            facts["time"] = stripped.split("=", 1)[1]
        elif stripped.startswith("random_bytes (len=28): "):
            facts["bytes"] = stripped.rsplit(" ", 1)[1]
        entry = _ENTRY.match(line)
        if entry and extension == "supported_groups":
            facts["groups"].append(_name(entry.group(1)))
        elif entry and extension == "key_share" and stripped.startswith("NamedGroup: "):
            facts["shares"].append(_name(entry.group(1)))

    client = [facts for kind, facts in hellos if kind == "ClientHello"]
    server = [facts for kind, facts in hellos if kind == "ServerHello"]
    if not client or not server:
        raise ValueError("no TLS handshake in the output")
    retries = [s for s in server if s["time"] == HRR_TIME and s["bytes"] == HRR_BYTES]

    final = _value(lines, "Negotiated TLS1.3 group:")
    if final is None:
        temp = _value(lines, "Peer Temp Key:") or _value(lines, "Server Temp Key:")
        final = temp.split(",")[0].strip() if temp else None
    return {
        "offered_groups": client[0]["groups"],
        "initial_key_shares": client[0]["shares"],
        "hello_retry": bool(retries),
        "retry_group": retries[0]["shares"][0] if retries and retries[0]["shares"] else None,
        "client_hellos": len(client),
        "protocol": _value(lines, "Protocol:"),
        "final_group": final,
    }


def main() -> int:
    try:
        facts = read(sys.stdin.read())
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(facts, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
