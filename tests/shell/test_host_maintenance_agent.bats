#!/usr/bin/env bats
# The host maintenance agent (dec-sec step 00): scripts/host_maintenance_agent.py. It talks only outbound to
# the Installation's maintenance portal, signs every request with its own key, pins the portal's key at
# enrollment, and runs only signed, unexpired commands it has not already run for this Installation, each mapped to
# one fixed `./bioaf host-os step`. A loopback fake portal stands in; ./bioaf is a stub that logs.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
# OpenSSL 3 or newer (Ed25519 raw signing): Homebrew's on macOS, the system one on Linux.
OPENSSL="$(for c in /opt/homebrew/bin/openssl "$(command -v openssl)"; do
    [ -x "$c" ] && "$c" version 2>/dev/null | grep -qE '^OpenSSL [3-9]' && { echo "$c"; break; }; done)"

setup() {
    [ -n "$OPENSSL" ] || skip "needs OpenSSL 3 with Ed25519 raw signing"
    TEST_DIR="$(mktemp -d)"
    BIN="$TEST_DIR/bin"
    PORTAL="$TEST_DIR/portal"
    CHECKOUT="$TEST_DIR/checkout"
    mkdir -p "$BIN" "$PORTAL" "$CHECKOUT/update-status" "$CHECKOUT/scripts"
    ln -s "$OPENSSL" "$BIN/openssl"
    ln -s "$(command -v python3)" "$BIN/python3"
    printf '#!/usr/bin/env bash\necho "$*" >> "%s/reboots"\n' "$TEST_DIR" > "$BIN/sudo"
    chmod +x "$BIN/sudo"
    printf '6f1c2d3e-0000-0000-0000-000000000001\n' > "$TEST_DIR/boot_id"
    cp "$REPO/scripts/host_maintenance_agent.py" "$CHECKOUT/scripts/"
    printf '#!/usr/bin/env bash\necho "$*" >> "%s/bioaf-calls"\nexit "${FAKE_STEP_STATUS:-0}"\n' "$CHECKOUT" > "$CHECKOUT/bioaf"
    chmod +x "$CHECKOUT/bioaf"
    "$OPENSSL" genpkey -algorithm ed25519 -out "$PORTAL/portal.key"
    "$OPENSSL" pkey -in "$PORTAL/portal.key" -pubout -out "$PORTAL/portal.pub"
    "$OPENSSL" genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$PORTAL/recovery.key" 2>/dev/null
    "$OPENSSL" pkey -in "$PORTAL/recovery.key" -pubout -out "$PORTAL/recovery.pub"
    python3 "$BATS_TEST_DIRNAME/fixtures/fake_maintenance_portal.py" "$PORTAL" "$PORTAL/portal.key" "$OPENSSL" &
    PORTAL_PID=$!
    for _ in $(seq 50); do [ -s "$PORTAL/port" ] && break; sleep 0.1; done
    PORT="$(cat "$PORTAL/port")"
    offer "http://127.0.0.1:$PORT" "$PORTAL/portal.pub"
}

teardown() {
    [ -n "${PORTAL_PID:-}" ] && kill "$PORTAL_PID" 2>/dev/null || true
    [ -n "${TEST_DIR:-}" ] && rm -rf "$TEST_DIR"
}

offer() {
    python3 - "$CHECKOUT/update-status/host-maintenance-enrollment-offer.json" "$1" "$2" <<'PY'
import json, sys
rsa = open(sys.argv[3].replace("portal.pub", "recovery.pub")).read() if len(sys.argv) > 3 else ""
json.dump({"schema": 1, "portal_url": sys.argv[2], "portal_public_key": open(sys.argv[3]).read(),
           "recovery_public_key": rsa,
           "installation_id": "inst-1", "provider": "none"}, open(sys.argv[1], "w"))
PY
}

agent() {
    run env PATH="$BIN:/usr/bin:/bin" BIOAF_MAINTENANCE_LOOPBACK_TEST=1 BIOAF_BOOT_ID_FILE="$TEST_DIR/boot_id" \
        python3 -I "$CHECKOUT/scripts/host_maintenance_agent.py" "$1" "$CHECKOUT"
}

reboots() { [ -e "$TEST_DIR/reboots" ] && wc -l < "$TEST_DIR/reboots" | tr -d ' ' || echo 0; }

queue() { printf '%s' "$1" > "$PORTAL/queue.json"; }

command_json() {
    # command_json <name> <sequence> [args-json] [expires-in-seconds] [installation] [command-id] [operation]
    python3 - "$@" <<'PY'
import datetime, json, secrets, sys
name, seq = sys.argv[1], int(sys.argv[2])
args = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
ttl = int(sys.argv[4]) if len(sys.argv) > 4 else 600
inst = sys.argv[5] if len(sys.argv) > 5 else "inst-1"
cid = sys.argv[6] if len(sys.argv) > 6 and sys.argv[6] else secrets.token_hex(16)
operation = sys.argv[7] if len(sys.argv) > 7 else "op-1"
exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=ttl)).isoformat()
print(json.dumps({"name": name, "operation_id": operation, "command_id": cid, "sequence": seq, "expires_at": exp,
                  "installation_id": inst, "args": args}))
PY
}

last_request() { tail -n 1 "$PORTAL/requests.jsonl"; }

@test "keygen keeps the private key private and publishes only the public key" {
    agent keygen
    [ "$status" -eq 0 ]
    [[ "$output" == sha256:* ]]
    [ "$(stat -f %Lp "$CHECKOUT/host-state/maintenance/agent.key" 2>/dev/null || stat -c %a "$CHECKOUT/host-state/maintenance/agent.key")" = 600 ]
    [ "$(stat -f %Lp "$CHECKOUT/host-state/maintenance" 2>/dev/null || stat -c %a "$CHECKOUT/host-state/maintenance")" = 700 ]
    grep -q 'BEGIN PUBLIC KEY' "$CHECKOUT/update-status/host-maintenance-agent.json"
    run grep -rl 'PRIVATE KEY' "$CHECKOUT/update-status"
    [ "$status" -ne 0 ]
    agent keygen
    [ "$status" -eq 0 ]
}

@test "enrollment pins the portal, registers with a signed request, and marks the agent enrolled" {
    agent enroll
    [ "$status" -eq 0 ]
    [[ "$(head -n 1 "$PORTAL/requests.jsonl")" == *'"path": "/agent/register"'*'"signature_ok": true'* ]]
    grep -q '"state": "enrolled"' "$CHECKOUT/host-state/maintenance/enrollment.json"
}

@test "a different portal key offered later is refused" {
    agent enroll
    "$OPENSSL" genpkey -algorithm ed25519 -out "$PORTAL/other.key"
    "$OPENSSL" pkey -in "$PORTAL/other.key" -pubout -out "$PORTAL/other.pub"
    offer "http://127.0.0.1:$PORT" "$PORTAL/other.pub"
    agent enroll
    [ "$status" -eq 3 ]
    [[ "$output" == *"different maintenance portal"* ]]
}

@test "a portal address that is not HTTPS (other than the loopback test) is refused" {
    offer "http://portal.example.com" "$PORTAL/portal.pub"
    agent enroll
    [ "$status" -eq 3 ]
    [ ! -e "$CHECKOUT/host-state/maintenance/enrollment.json" ]
}

@test "without enrollment the agent does nothing" {
    agent poll-once
    [ "$output" = not_enrolled ]
    [ ! -e "$PORTAL/requests.jsonl" ]
}

@test "a signed command runs exactly its fixed step, and the result is acknowledged" {
    agent enroll
    queue "[{\"command\": $(command_json begin 1 '{"kind": "os_upgrade", "target": "26.04"}')}]"
    agent poll-once
    [ "$output" = executed ]
    [ "$(cat "$CHECKOUT/bioaf-calls")" = "host-os step begin op-1 os_upgrade 26.04" ]
    [[ "$(last_request)" == *'"path": "/agent/ack"'*'"exit_code": 0'*'"signature_ok": true'* ]]
}

@test "the bundle step is given only the pinned recovery key path" {
    agent enroll
    queue "[{\"command\": $(command_json bundle 1)}]"
    agent poll-once
    [ "$(cat "$CHECKOUT/bioaf-calls")" = "host-os step bundle op-1 $CHECKOUT/host-state/maintenance/recovery-public.pem" ]
}

@test "a failing step reports its exit status without stopping the agent" {
    agent enroll
    queue "[{\"command\": $(command_json quiesce 1)}]"
    FAKE_STEP_STATUS=3 agent poll-once
    [ "$output" = executed ]
    [[ "$(last_request)" == *'"exit_code": 3'* ]]
}

@test "unsigned, forged, expired, other-installation, unknown and bad-argument commands never run" {
    agent enroll
    local forged
    forged="$(command_json quiesce 1)"
    queue "[{\"raw\": {\"command\": $forged}},
            {\"raw\": {\"command\": $forged, \"signature\": \"AAAA\"}},
            {\"command\": $(command_json quiesce 2 '{}' -5)},
            {\"command\": $(command_json quiesce 3 '{}' 600 inst-2)},
            {\"command\": $(command_json shell 4)},
            {\"command\": $(command_json begin 5 '{"kind": "os_upgrade", "target": "26.04; reboot"}')},
            {\"command\": $(command_json refuse 6 '{"reason": "x", "extra": "y"}')}]"
    for _ in 1 2 3 4 5 6 7; do
        agent poll-once
        [ "$output" = rejected ]
    done
    [ ! -e "$CHECKOUT/bioaf-calls" ]
    [ "$(grep -c '"rejected"' "$PORTAL/requests.jsonl")" -eq 7 ]
}

@test "a repeated command is acknowledged again with its first result but not executed again" {
    agent enroll
    local cid=0123456789abcdef0123456789abcdef
    queue "[{\"command\": $(command_json quiesce 1 '{}' 600 inst-1 $cid)}, {\"command\": $(command_json quiesce 1 '{}' 600 inst-1 $cid)}]"
    agent poll-once
    agent poll-once
    [ "$output" = duplicate ]
    [ "$(wc -l < "$CHECKOUT/bioaf-calls" | tr -d ' ')" = 1 ]
    [[ "$(last_request)" == *'"command_id": "'$cid'"'*'"path": "/agent/ack"'* || "$(last_request)" == *'"path": "/agent/ack"'*'"command_id": "'$cid'"'* ]]
}

@test "a new operation's first command runs even though an earlier operation used the same sequence number" {
    agent enroll
    queue "[{\"command\": $(command_json quiesce 1)}, {\"command\": $(command_json quiesce 1 '{}' 600 inst-1 '' op-2)}]"
    agent poll-once
    [ "$output" = executed ]
    agent poll-once
    [ "$output" = executed ]
    [ "$(wc -l < "$CHECKOUT/bioaf-calls" | tr -d ' ')" = 2 ]
    grep -q 'step quiesce op-2' "$CHECKOUT/bioaf-calls"
}

@test "after the host's disks are restored to an older state, new commands still run" {
    agent enroll
    queue "[{\"command\": $(command_json quiesce 7)}]"
    agent poll-once
    cp "$CHECKOUT/host-state/maintenance/agent-state.json" "$TEST_DIR/older-state.json"
    queue "[{\"command\": $(command_json validate 9)}]"
    agent poll-once
    cp "$TEST_DIR/older-state.json" "$CHECKOUT/host-state/maintenance/agent-state.json"
    queue "[{\"command\": $(command_json refuse 1 '{"reason": "restored"}' 600 inst-1 '' op-9)}]"
    agent poll-once
    [ "$output" = executed ]
    grep -q 'step refuse op-9 restored' "$CHECKOUT/bioaf-calls"
}

@test "a command without its identity never runs" {
    agent enroll
    local cmd
    cmd="$(command_json quiesce 1 | python3 -c 'import json,sys; c=json.load(sys.stdin); c.pop("command_id"); print(json.dumps(c))')"
    queue "[{\"command\": $cmd}]"
    agent poll-once
    [ "$output" = rejected ]
    [ ! -e "$CHECKOUT/bioaf-calls" ]
}

@test "an empty poll does nothing and reports the journal phase" {
    agent enroll
    mkdir -p "$CHECKOUT/host-state"
    printf '{"operation_id": "op-1", "phase": "rebooting"}' > "$CHECKOUT/host-state/os-upgrade.json"
    agent poll-once
    [ "$output" = idle ]
    [[ "$(last_request)" == *'"phase": "rebooting"'* ]]
}


@test "enrollment pins the recovery public key the bundle step encrypts to" {
    agent enroll
    cmp "$PORTAL/recovery.pub" "$CHECKOUT/host-state/maintenance/recovery-public.pem"
}

@test "upload-bundle sends this stage's encrypted bundle to the signed storage addresses only" {
    agent enroll
    mkdir -p "$CHECKOUT/host-state/maintenance/bundles"
    printf 'CIPHERTEXT' > "$CHECKOUT/host-state/maintenance/bundles/op-1-24.04.bin"
    printf '{"alg": "x"}' > "$CHECKOUT/host-state/maintenance/bundles/op-1-24.04.json"
    queue "[{\"command\": $(command_json upload-bundle 1 "{\"stage\": \"24.04\", \"bin_url\": \"http://127.0.0.1:$PORT/upload/bin\", \"json_url\": \"http://127.0.0.1:$PORT/upload/json\"}")}]"
    agent poll-once
    [ "$output" = executed ]
    [ "$(cat "$PORTAL/upload-bin")" = CIPHERTEXT ]
    [ "$(cat "$PORTAL/upload-json")" = '{"alg": "x"}' ]
    [[ "$(last_request)" == *'"exit_code": 0'* ]]
}

@test "upload-bundle refuses addresses outside cloud storage" {
    agent enroll
    queue "[{\"command\": $(command_json upload-bundle 1 '{"stage": "24.04", "bin_url": "https://evil.example.com/x", "json_url": "https://storage.googleapis.com/b/o"}')}]"
    agent poll-once
    [ "$output" = rejected ]
}

@test "each poll reports this boot's identity so the portal can tell the host restarted" {
    agent enroll
    printf '6f1c2d3e-1111-2222-3333-444455556666\n' > "$TEST_DIR/boot_id"
    BIOAF_BOOT_ID_FILE="$TEST_DIR/boot_id" run env PATH="$BIN:/usr/bin:/bin" BIOAF_MAINTENANCE_LOOPBACK_TEST=1 \
        BIOAF_BOOT_ID_FILE="$TEST_DIR/boot_id" python3 -I "$CHECKOUT/scripts/host_maintenance_agent.py" poll-once "$CHECKOUT"
    [[ "$(last_request)" == *'"boot_id": "6f1c2d3e-1111-2222-3333-444455556666"'* ]]
}

@test "an offer with only the portal address makes the agent fetch and pin the portal's keys itself" {
    python3 - "$CHECKOUT/update-status/host-maintenance-enrollment-offer.json" "http://127.0.0.1:$PORT" <<'PY'
import json, sys
json.dump({"schema": 1, "portal_url": sys.argv[2], "installation_id": "inst-1", "provider": "none"}, open(sys.argv[1], "w"))
PY
    agent enroll
    [ "$status" -eq 0 ]
    grep -q "$(sed -n 2p "$PORTAL/portal.pub")" "$CHECKOUT/host-state/maintenance/enrollment.json"
    cmp "$PORTAL/recovery.pub" "$CHECKOUT/host-state/maintenance/recovery-public.pem"
}

@test "a reboot is requested even when its acknowledgement is lost, and again until the boot changes" {
    agent enroll
    local cid=fedcba9876543210fedcba9876543210
    : > "$PORTAL/fail-ack"
    queue "[{\"command\": $(command_json reboot 4 '{}' 600 inst-1 $cid)}]"
    agent poll-once
    [ "$output" = executed ]
    [ "$(reboots)" = 1 ]
    grep -q 'systemctl reboot' "$TEST_DIR/reboots"
    agent poll-once
    [ "$(reboots)" = 2 ]
    rm -f "$PORTAL/fail-ack"
    printf '6f1c2d3e-0000-0000-0000-000000000002\n' > "$TEST_DIR/boot_id"
    queue "[{\"command\": $(command_json reboot 4 '{}' 600 inst-1 $cid)}]"
    agent poll-once
    [ "$output" = duplicate ]
    [ "$(reboots)" = 2 ]
    [[ "$(last_request)" == *'"path": "/agent/ack"'* ]]
    agent poll-once
    [ "$(reboots)" = 2 ]
}

@test "a lost acknowledgement for an ordinary step is sent again on the next delivery" {
    agent enroll
    local cid=00112233445566778899aabbccddeeff
    : > "$PORTAL/fail-ack"
    queue "[{\"command\": $(command_json quiesce 2 '{}' 600 inst-1 $cid)}]"
    agent poll-once
    [ "$output" = executed ]
    rm -f "$PORTAL/fail-ack"
    queue "[{\"command\": $(command_json quiesce 2 '{}' 600 inst-1 $cid)}]"
    agent poll-once
    [ "$output" = duplicate ]
    [ "$(wc -l < "$CHECKOUT/bioaf-calls" | tr -d ' ')" = 1 ]
}
