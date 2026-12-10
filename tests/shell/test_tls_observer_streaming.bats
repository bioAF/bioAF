#!/usr/bin/env bats
# The observer's capture | decode stream (dec-sec step 04c), without Docker: scripts/security/tls_observer.py runs
# the capture and decoder commands it is given, so stand-in commands exercise its limits. A run that lost packets
# or decoder output must never read as a complete observation, and no observer container may hand packets to the
# Docker logging driver.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

# stream <decoder bytes> <packets captured> <packets dropped> [max decoder bytes]: run one stand-in observation and
# print the result as JSON (state, incomplete, line count).
stream() {
    run python3 -I -c '
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
size, captured, dropped, limit = (int(v) for v in sys.argv[2:6])
mod.MAX_DECODER_BYTES = limit
mod.MAX_PACKETS = 50
cap = [sys.executable, "-I", "-c", (
    "import sys\n"
    "sys.stderr.write(\"Capturing on 'any'\\nFile: -\\n\"); sys.stderr.flush()\n"
    "sys.stdout.write(\"pcap\"); sys.stdout.flush()\n"
    f"sys.stderr.write(\"\\rPackets captured: {captured}\\r\\n\")\n"
    f"sys.stderr.write(\"Packets received/dropped on interface any: {captured}/{dropped} (pcap:0)\\n\")\n"
)]
dec = [sys.executable, "-I", "-c", (
    "import sys\n"
    "sys.stdin.buffer.read()\n"
    f"sys.stdout.write(\"r\\n\" * {size // 2}); sys.stdout.flush()\n"
)]
result = mod._stream_observation(cap, dec, [], dict(os.environ), 5, None)
print(json.dumps({"state": result["state"], "incomplete": result.get("incomplete"), "lines": len(result["lines"])}))' \
        "$REPO/scripts/security/tls_observer.py" "$1" "$2" "$3" "${4:-1000}"
}

field() { printf '%s' "$output" | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

args_for() {
    python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
which = sys.argv[2]
if which == "capture":
    a = mod.capture_args("n", "target", "img", ["10.0.0.1"], 443, 5)
elif which == "decoder":
    a = mod.decoder_args("n", "img")
else:
    a = mod.resolve_args("target", "img", "peer", 443)
print(" ".join(a))' "$REPO/scripts/security/tls_observer.py" "$1"
}

@test "a run within every limit is complete" {
    stream 40 12 0
    [ "$status" -eq 0 ]
    [ "$(field state)" = ok ]
    [ "$(field incomplete)" = None ]
    [ "$(field lines)" = 20 ]
}

@test "decoder output past the limit in one chunk is oversized, never a successful partial observation" {
    stream 4000 12 0 1000
    [ "$status" -eq 0 ]
    [ "$(field state)" = oversized ]
    [ "$(field lines)" = 0 ]
}

@test "decoder output one byte past the limit is oversized" {
    stream 1002 12 0 1001
    [ "$(field state)" = oversized ]
}

@test "a capture that reached its packet limit is incomplete: later connections may be missing" {
    stream 40 50 0
    [ "$(field state)" = ok ]
    [ "$(field incomplete)" = packet_limit ]
}

@test "a capture that dropped packets is incomplete" {
    stream 40 12 3
    [ "$(field incomplete)" = packets_dropped ]
}

@test "a capture that never reported its packet count is incomplete" {
    run python3 -I -c '
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
cap = [sys.executable, "-I", "-c", "import sys; sys.stderr.write(\"Capturing on any\\n\"); sys.stderr.flush(); sys.stdout.write(\"p\")"]
dec = [sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read(); print(\"r\")"]
r = mod._stream_observation(cap, dec, [], dict(os.environ), 5, None)
print(json.dumps({"state": r["state"], "incomplete": r.get("incomplete"), "lines": len(r["lines"])}))' \
        "$REPO/scripts/security/tls_observer.py"
    [ "$(field incomplete)" = packet_count_unreported ]
}

@test "every observer container is run with Docker logging disabled" {
    for which in capture decoder resolve; do
        [[ " $(args_for "$which") " == *" --log-driver none "* ]]
    done
}

@test "an observation with more connections than the limit is incomplete, not observed" {
    run python3 -I -c '
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
rows = [l.split("\t") for l in open(sys.argv[2], encoding="utf-8").read().splitlines()]
def copy(stream, new, offset):
    return ["\t".join([("%.9f" % (float(r[0]) + offset)), str(new)] + r[2:]) for r in rows if r[1] == stream]
lines = [l for i in range(257) for l in copy("0", i, i)]  # 257 connections to the designated server
mod._stream_observation = lambda *a, **k: {"state": "ok", "lines": lines, "incomplete": None}
def run_tool(argv, timeout, stdin=None):
    out = {"inspect": "true\n", "image": "sha256:x\n"}.get(argv[1], "172.18.0.2\n")
    return {"state": "ok", "stdout": out if argv[1] != "ps" else ""}
row = mod.observe(target="client", peer_host="peer", peer_port=8443, seconds=5, base_id="sha256:" + "a" * 64,
    base_reference="x", allow_build=False, run_tool=run_tool, env=dict(os.environ), timeout=5)
print(row["status"], row["error"], len(row["connections"]))' \
        "$REPO/scripts/security/tls_observer.py" "$REPO/tests/shell/fixtures/crypto/tls_observer/three_connections.tsv"
    [ "$output" = "incomplete observation_incomplete_connection_limit 256" ]
}
