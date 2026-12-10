#!/usr/bin/env bats
# The browser observer's redirect attribution, memory bound and report file (dec-sec step 04b), without Chrome:
# scripts/security/browser_tls_observer.py must attribute each redirect hop to its own host and its own response,
# keep nothing from an event beyond the allowlisted fields, say so when a limit cut the observation short, and never
# write its report through a link planted at the output path.
#
# The redirect events follow Chrome's DevTools protocol: a redirect is a second Network.requestWillBeSent with the
# same requestId, carrying the previous hop's response (with its securityDetails) as ``redirectResponse``.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
OBSERVER="$REPO/scripts/security/browser_tls_observer.py"

# summarize_py <python building `events` and `hosts`>: run summarize and print its JSON.
summarize_py() {
    run python3 -I -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

def sent(rid, url, redirect=None, method="GET"):
    p = {"requestId": rid, "type": "Fetch", "request": {"url": url, "method": method, "headers": {"Authorization": "SECRETHEADER"}}}
    if redirect is not None:
        p["redirectResponse"] = redirect
    return {"method": "Network.requestWillBeSent", "sessionId": "S", "params": p}

def response(status, group):
    return {"status": status, "protocol": "http/1.1", "connectionId": 7,
            "securityDetails": {"protocol": "TLS 1.3", "keyExchangeGroup": group, "cipher": "AES_128_GCM"}}

def received(rid, status, group):
    return {"method": "Network.responseReceived", "sessionId": "S",
            "params": {"requestId": rid, "type": "Fetch", "response": response(status, group)}}

exec(sys.argv[2])
print(json.dumps(mod.summarize(events, hosts), sort_keys=True))' "$OBSERVER" "$1"
}

req() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin)[int(sys.argv[1])].get(sys.argv[2]); print(v)' "$1" "$2"; }
count() { printf '%s' "$output" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'; }

@test "a redirect from a designated host to another host is reported with the designated hop's own response" {
    summarize_py '
hosts = ["storage.googleapis.com"]
events = [
    sent("1", "https://storage.googleapis.com/b/o?X-Goog-Signature=SECRETSIG"),
    sent("1", "https://elsewhere.example/o", redirect=response(307, "P-256")),
    received("1", 200, "X25519MLKEM768"),
]'
    [ "$status" -eq 0 ]
    [ "$(count)" = 1 ]
    [ "$(req 0 host)" = storage.googleapis.com:443 ]
    [ "$(req 0 http_status)" = 307 ]
    [ "$(req 0 key_exchange_group)" = P-256 ]
    [ "$(req 0 status)" = classical_observed ]
}

@test "each designated hop of a redirect chain is its own request with its own response" {
    summarize_py '
hosts = ["storage.googleapis.com", "*.s3.amazonaws.com"]
events = [
    sent("1", "https://storage.googleapis.com/b/o"),
    sent("1", "https://b.s3.amazonaws.com/o", redirect=response(302, "P-256")),
    received("1", 200, "X25519MLKEM768"),
]'
    [ "$(count)" = 2 ]
    [ "$(req 0 http_status)" = 302 ]
    [ "$(req 0 status)" = classical_observed ]
    [ "$(req 1 host)" = b.s3.amazonaws.com:443 ]
    [ "$(req 1 http_status)" = 200 ]
    [ "$(req 1 status)" = hybrid_observed ]
}

@test "a redirect into a designated host reports only the designated hop" {
    summarize_py '
hosts = ["storage.googleapis.com"]
events = [
    sent("1", "https://elsewhere.example/o"),
    sent("1", "https://storage.googleapis.com/b/o", redirect=response(307, "X25519MLKEM768")),
    received("1", 200, "P-256"),
]'
    [ "$(count)" = 1 ]
    [ "$(req 0 http_status)" = 200 ]
    [ "$(req 0 key_exchange_group)" = P-256 ]
}

@test "a hop whose final response never arrives is unknown, never the earlier hop's group" {
    summarize_py '
hosts = ["storage.googleapis.com"]
events = [
    sent("1", "https://storage.googleapis.com/a"),
    sent("1", "https://storage.googleapis.com/b", redirect=response(307, "X25519MLKEM768")),
]'
    [ "$(count)" = 2 ]
    [ "$(req 0 status)" = hybrid_observed ]
    [ "$(req 1 status)" = unknown ]
}

@test "events are reduced as they arrive: nothing but allowlisted fields is held" {
    run python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
s = mod.Summary(["storage.googleapis.com"])
s.feed({"method": "Network.requestWillBeSent", "sessionId": "S", "params": {"requestId": "1", "type": "Fetch",
        "request": {"url": "https://storage.googleapis.com/b/o?X-Goog-Signature=SECRETSIG", "method": "PUT",
                    "headers": {"Authorization": "SECRETHEADER"}, "postData": "SECRETBODY"}}})
s.feed({"method": "Network.requestWillBeSent", "sessionId": "S", "params": {"requestId": "2", "type": "Fetch",
        "request": {"url": "https://other.example/SECRETOTHER", "method": "GET"}}})
held = repr(vars(s))
print("leak" if any(w in held for w in ("SECRETSIG", "SECRETHEADER", "SECRETBODY", "SECRETOTHER", "/b/o")) else "clean")
print(len(s.requests()))' "$OBSERVER"
    [ "${lines[0]}" = clean ]
    [ "${lines[1]}" = 1 ]
}

@test "reaching the request limit marks the observation incomplete" {
    run python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.MAX_REQUESTS = 3
s = mod.Summary(["storage.googleapis.com"])
for i in range(5):
    s.feed({"method": "Network.requestWillBeSent", "sessionId": "S", "params": {"requestId": str(i),
            "request": {"url": "https://storage.googleapis.com/o", "method": "GET"}}})
print(len(s.requests()), s.incomplete)' "$OBSERVER"
    [ "$output" = "3 request_limit" ]
}

@test "a DevTools message over the size limit is skipped and marks the observation incomplete" {
    run python3 -I -c '
import importlib.util, json, socket, struct, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.MAX_MESSAGE = 64
def frame(payload):
    n = len(payload)
    head = bytes([0x81, n]) if n < 126 else bytes([0x81, 126]) + struct.pack("!H", n)
    return head + payload
a, b = socket.socketpair()
conn = object.__new__(mod._Socket)
conn.sock, conn.buffer, conn.received = a, b"", 0
b.sendall(frame(json.dumps({"method": "Network.requestWillBeSent", "params": {"x": "y" * 200}}).encode()))
b.sendall(frame(json.dumps({"id": 1}).encode()))
first = conn.receive()
second = conn.receive()
print(first, second)' "$OBSERVER"
    [ "$output" = "{'_oversized': True} {'id': 1}" ]
}

@test "the total volume read from DevTools is bounded" {
    run python3 -I -c '
import importlib.util, json, socket, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.MAX_TOTAL_BYTES = 100
a, b = socket.socketpair()
conn = object.__new__(mod._Socket)
conn.sock, conn.buffer, conn.received = a, b"", 0
payload = json.dumps({"id": 1, "pad": "z" * 80}).encode()
b.sendall((bytes([0x81, len(payload)]) + payload) * 2)
try:
    conn.receive()
    conn.receive()
    print("unbounded")
except mod.DevToolsVolumeLimit:
    print("bounded")' "$OBSERVER"
    [ "$output" = bounded ]
}

@test "the report is never written through a link planted at the output path" {
    local dir victim
    dir="$(mktemp -d)"
    victim="$dir/victim.txt"
    printf 'keep me\n' > "$victim"
    ln -s "$victim" "$dir/report.json"
    run python3 -I "$OBSERVER" --devtools 127.0.0.1:9 --storage-host storage.googleapis.com --seconds 1 \
        --output "$dir/report.json"
    [ "$status" -eq 1 ]
    [ "$(cat "$victim")" = "keep me" ]
    [ ! -L "$dir/report.json" ]
    grep -q devtools_unreachable "$dir/report.json"
    [ "$(stat -f %Lp "$dir/report.json" 2>/dev/null || stat -c %a "$dir/report.json")" = 600 ]
    rm -rf "$dir"
}
