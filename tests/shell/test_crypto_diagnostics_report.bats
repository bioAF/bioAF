#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# The cryptography diagnostics report contract (dec-sec step 01): schema version 1, documented by the sanitized
# example docs/operations/examples/crypto-diagnostics-v1.json. Later dec-sec steps extend this one shape. The
# collector's real output (tools are stubs replaying a sanitized real handshake) must have exactly the example's
# fields, so a field cannot be added, dropped or renamed without the documented example changing with it.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
EXAMPLE="$REPO/docs/operations/examples/crypto-diagnostics-v1.json"

setup() {
    TEST_DIR="$(mktemp -d)"
    STUBS="$TEST_DIR/bin"
    mkdir -p "$STUBS"
    ln -s "$(command -v python3)" "$STUBS/python3"
    ln -s "$(command -v cat)" "$STUBS/cat"
    printf '#!/bin/bash\ncase "$1" in\n  version) echo "OpenSSL 3.0.13 30 Jan 2024 (Library: OpenSSL 3.0.13 30 Jan 2024)" ;;\n  list) echo RSA ;;\n  s_client) cat "%s" ;;\nesac\n' \
        "$REPO/tests/shell/fixtures/crypto/s_client/classical.out" > "$STUBS/openssl"
    printf '#!/bin/bash\ncase "$1" in -V) echo "OpenSSH_9.6p1 Ubuntu-3ubuntu13.20, OpenSSL 3.0.13 30 Jan 2024" >&2 ;; -Q) echo sntrup761x25519-sha512@openssh.com ;; -v) cat "%s" >&2 ;; esac\n' \
        "$REPO/tests/shell/fixtures/crypto/ssh/hybrid.err" > "$STUBS/ssh"
    : > "$TEST_DIR/id_fixture"
    printf '[ssh.test]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLE\n' > "$TEST_DIR/known_hosts"
    printf '#!/bin/bash\ncase "$*" in\n  "info --format {{json .}}") echo "{\\"ServerVersion\\":\\"29.1.2\\",\\"Driver\\":\\"overlay2\\",\\"DriverStatus\\":[],\\"DockerRootDir\\":\\"/var/lib/docker\\"}" ;;\n  "version --format {{.Server.APIVersion}}") echo 1.52 ;;\n  "ps "*) echo "aaa111aaa111|nginx|docker|nginx:1.31.10-alpine" ;;\n  "inspect --format {{.Image}} aaa111aaa111") echo sha256:1111111111111111111111111111111111111111111111111111111111111111 ;;\n  "exec aaa111aaa111 nginx -V") echo "built with OpenSSL 3.5.9 29 Sep 2026" >&2 ;;\n  *) exit 1 ;;\nesac\n' > "$STUBS/docker"
    chmod +x "$STUBS/openssl" "$STUBS/ssh" "$STUBS/docker"  # not the linked system tools
    CHECKOUT="$TEST_DIR/checkout"
    mkdir -p "$CHECKOUT/host-state"
    : > "$CHECKOUT/bioaf"
    printf '%s\n' '{"current": {"tag": "v2026.12.15", "backend": "sha256:2222222222222222222222222222222222222222222222222222222222222222", "frontend": "sha256:3333333333333333333333333333333333333333333333333333333333333333"}}' > "$CHECKOUT/host-state/deployments.json"
}

teardown() {
    rm -rf "$TEST_DIR"
}

report() {
    env -i PATH="$STUBS" HOME="$TEST_DIR" python3 -I "$REPO/scripts/security/crypto_diagnostics.py" \
        --checkout "$CHECKOUT" --tls-target probe.test:443 --client host --client container \
        --ssh-target ssh.test:2222 --ssh-user probe --ssh-identity "$TEST_DIR/id_fixture" \
        --ssh-known-hosts "$TEST_DIR/known_hosts" > "$TEST_DIR/report.json" || true
}

# shape <file>: every key path in the JSON, with list items collapsed and rows keyed by client mode.
shape() {
    python3 -I - "$1" <<'PY'
import json, sys
def walk(value, path, out):
    if isinstance(value, dict):
        for key, item in value.items():
            walk(item, f"{path}.{key}" if path else key, out)
    elif isinstance(value, list) and value and isinstance(value[0], dict):
        for item in value:
            mode = item.get("client", {}).get("mode") if isinstance(item.get("client"), dict) else None
            kind = item.get("kind")
            walk(item, f"{path}[{kind + '/' if kind else ''}{mode or ''}]", out)
    else:
        out.add(path)
data = json.load(open(sys.argv[1]))
out = set()
walk(data, "", out)
print("\n".join(sorted(out)))
PY
}

@test "the example is schema version 1 with host and container TLS observations and an SSH observation" {
    run python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["schema"]==1; print(sorted(o["kind"] + "/" + o["client"]["mode"] for o in d["observations"]))' "$EXAMPLE"
    [ "$status" -eq 0 ]
    [ "$output" = "['ssh/host', 'tls/container', 'tls/host']" ]
}

@test "the collector's report has exactly the documented example's fields" {
    report
    run diff <(shape "$EXAMPLE") <(shape "$TEST_DIR/report.json")
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
}

@test "the example holds no secrets, session material or real hosts" {
    run grep -nE 'PRIVATE KEY|Resumption PSK|Session-ID|SECRET|@[a-z0-9.-]+\.(com|org|net):|bioaf-demo|[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}' "$EXAMPLE"
    [ "$status" -ne 0 ]
}
