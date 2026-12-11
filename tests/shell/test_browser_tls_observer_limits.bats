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

@test "a download Chrome aborts after its response keeps that response's group" {
    # A signed-link download is a navigation Chrome hands to its download manager: the response (and its TLS) is
    # received, then the request ends in loadingFailed net::ERR_ABORTED. The connection was established.
    summarize_py '
hosts = ["storage.googleapis.com"]
events = [
    sent("1", "https://storage.googleapis.com/a"),
    received("1", 200, "X25519MLKEM768"),
    {"method": "Network.loadingFailed", "sessionId": "S", "params": {"requestId": "1", "errorText": "net::ERR_ABORTED"}},
]'
    [ "$(req 0 status)" = hybrid_observed ]
    [ "$(req 0 key_exchange_group)" = X25519MLKEM768 ]
    [ "$(req 0 error)" = net::ERR_ABORTED ]
}

@test "a request Chrome reports as served from its memory cache is cached, without TLS facts" {
    summarize_py '
hosts = ["storage.googleapis.com"]
events = [
    sent("1", "https://storage.googleapis.com/a"),
    {"method": "Network.requestServedFromCache", "sessionId": "S", "params": {"requestId": "1"}},
    received("1", 200, "X25519MLKEM768"),
]'
    [ "$(req 0 status)" = cached ]
    [ "$(req 0 key_exchange_group)" = None ]
    [ "$(req 0 tls_protocol)" = None ]
}

@test "a request that fails before any response is not established" {
    summarize_py '
hosts = ["storage.googleapis.com"]
events = [
    sent("1", "https://storage.googleapis.com/a"),
    {"method": "Network.loadingFailed", "sessionId": "S", "params": {"requestId": "1", "errorText": "net::ERR_CERT_AUTHORITY_INVALID"}},
]'
    [ "$(req 0 status)" = not_established ]
    [ "$(req 0 key_exchange_group)" = None ]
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
conn = mod._Socket.wrap(a)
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
conn = mod._Socket.wrap(a)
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
    [ "$(stat -c %a "$dir/report.json" 2>/dev/null || stat -f %Lp "$dir/report.json")" = 600 ]
    rm -rf "$dir"
}

# paused <python sending frames on b with pauses>: receive with a short timeout, retrying on timeouts the way the
# observer's loop does, and print each message received.
paused() {
    run python3 -I -c '
import importlib.util, json, socket, struct, sys, threading, time
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
def frame(payload, fin=True, opcode=0x1):
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    head += bytes([n]) if n < 126 else bytes([126]) + struct.pack("!H", n)
    return head + payload
a, b = socket.socketpair()
conn = mod._Socket.wrap(a)
a.settimeout(0.1)
def pause():
    time.sleep(0.4)
def writer():
    exec(sys.argv[2])
threading.Thread(target=writer, daemon=True).start()
got, timeouts, deadline = [], 0, time.monotonic() + 10
while len(got) < int(sys.argv[3]) and time.monotonic() < deadline:
    try:
        m = conn.receive()
    except (TimeoutError, socket.timeout):
        timeouts += 1
        continue
    if m is not None:
        got.append(m)
print(json.dumps(got, sort_keys=True), "timeouts" if timeouts else "no-timeouts")' "$OBSERVER" "$1" "$2"
}

@test "a pause inside a frame's payload does not corrupt the stream" {
    paused '
data = frame(json.dumps({"id": 1, "pad": "x" * 300}).encode())
b.sendall(data[:6]); pause(); b.sendall(data[6:])
b.sendall(frame(json.dumps({"id": 2}).encode()))' 2
    [ "$status" -eq 0 ]
    [[ "$output" == *'"id": 1'*'"id": 2'*timeouts ]]
}

@test "a pause inside a frame's extended length does not corrupt the stream" {
    paused '
data = frame(json.dumps({"id": 1, "pad": "x" * 300}).encode())
b.sendall(data[:3]); pause(); b.sendall(data[3:])' 1
    [[ "$output" == *'"id": 1'*timeouts ]]
}

@test "a pause between the fragments of one message keeps the message whole" {
    paused '
body = json.dumps({"id": 1, "pad": "y" * 50}).encode()
b.sendall(frame(body[:20], fin=False)); pause(); b.sendall(frame(body[20:], fin=True, opcode=0x0))' 1
    [[ "$output" == *'"id": 1'*timeouts ]]
}

@test "a pause while an oversized message is being skipped still skips exactly that message" {
    paused '
mod.MAX_MESSAGE = 64
big = frame(json.dumps({"pad": "z" * 300}).encode())
b.sendall(big[:100]); pause(); b.sendall(big[100:])
b.sendall(frame(json.dumps({"id": 3}).encode()))' 2
    [[ "$output" == *'"_oversized": true'*'"id": 3'*timeouts ]]
}
