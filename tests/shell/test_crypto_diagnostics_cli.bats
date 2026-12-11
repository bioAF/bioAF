#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# The cryptography diagnostics command line (dec-sec step 01): python3 scripts/security/crypto_diagnostics.py.
# Every argument and target is checked before anything runs (exit 2, the rejected value never echoed). With
# no targets it only inspects local capabilities: no network, no image pull, no container. Exit 0 means every
# requested inspection completed, 1 a valid partial report, 3 no report could be delivered. The tools are stubs
# on a PATH that holds nothing else, so a call that should not happen is visible in the call log.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    TEST_DIR="$(mktemp -d)"
    STUBS="$TEST_DIR/bin"
    export CALL_LOG="$TEST_DIR/calls.log"
    FAKE="$TEST_DIR/fake"
    mkdir -p "$STUBS" "$FAKE"
    : > "$CALL_LOG"
    ln -s "$(command -v python3)" "$STUBS/python3"
    local tool
    for tool in cat sleep; do ln -s "$(command -v "$tool")" "$STUBS/$tool"; done
    stub openssl 'case "$1" in
        version) echo "OpenSSL 3.5.9 29 Sep 2026 (Library: OpenSSL 3.5.9 29 Sep 2026)" ;;
        list) printf "  { 2.16.840.1.101.3.4.4.2, id-alg-ml-kem-768, ML-KEM-768, MLKEM768 } @ default\n" ;;
        *) echo "unexpected openssl $*" >&2; exit 9 ;;
    esac'
    stub ssh 'case "$1" in
        -V) echo "OpenSSH_10.0p2 Ubuntu-5, OpenSSL 3.5.3 16 Sep 2025" >&2 ;;
        -Q) printf "curve25519-sha256\nsntrup761x25519-sha512\nmlkem768x25519-sha256\necdh-sha2-nistp256\n" ;;
        *) exit 9 ;;
    esac'
    stub docker 'case "$*" in
        "info --format {{json .}}") echo "{\"ServerVersion\":\"29.1.2\",\"Driver\":\"overlayfs\",\"DriverStatus\":[[\"driver-type\",\"io.containerd.snapshotter.v1\"]],\"DockerRootDir\":\"/var/lib/docker\"}" ;;
        "version --format {{.Server.APIVersion}}") echo 1.52 ;;
        "ps --filter label=com.docker.compose.service --format "*) : ;;
        *) echo "unexpected docker $*" >&2; exit 9 ;;
    esac'
}

teardown() {
    rm -rf "$TEST_DIR"
}

# stub <tool> <body>: a logging stand-in. The collector passes tools no environment beyond PATH and locale, so
# the log path is baked in and failure switches are files: fake <TOOL>_STATUS <code>, fake <TOOL>_SLEEP <s>.
stub() {
    local name
    name="$(upper "$1")"
    printf '#!/bin/bash\necho "%s $*" >> "%s"\n[ ! -f "%s/%s_SLEEP" ] || sleep "$(cat "%s/%s_SLEEP")"\n[ ! -f "%s/%s_STATUS" ] || exit "$(cat "%s/%s_STATUS")"\n%s\n' \
        "$1" "$CALL_LOG" "$FAKE" "$name" "$FAKE" "$name" "$FAKE" "$name" "$FAKE" "$name" "$2" > "$STUBS/$1"
    chmod +x "$STUBS/$1"
}

fake() { printf '%s' "$2" > "$FAKE/$1"; }

upper() { printf '%s' "$1" | tr 'a-z-' 'A-Z_'; }

diag() {
    run env -i PATH="$STUBS" HOME="$TEST_DIR" ${EXTRA_ENV:-} \
        python3 -I "$REPO/scripts/security/crypto_diagnostics.py" "$@"
}

field() { printf '%s' "$output" | python3 -c "import json,sys; d=json.load(sys.stdin); v=d
for k in sys.argv[1].split('.'):
    v=v[k] if not isinstance(v,list) else v[int(k)]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)" "$1"; }

@test "invalid invocations and unsafe targets exit 2 before anything runs, without echoing the input" {
    local args
    while IFS= read -r args; do
        : > "$CALL_LOG"
        eval "diag $args"
        [ "$status" -eq 2 ] || { echo "args: $args gave $status"; return 1; }
        [ ! -s "$CALL_LOG" ] || { echo "args: $args ran: $(cat "$CALL_LOG")"; return 1; }
        [[ "$output" != *SECRETPW* ]] || { echo "args: $args echoed the secret"; return 1; }
    done <<'CASES'
--tls-target 'admin:SECRETPW@example.org:443' --client host
--tls-target 'https://example.org:443' --client host
--tls-target 'example.org:443/path?token=SECRETPW' --client host
--tls-target 'example.org;rm -rf /:443' --client host
--tls-target 'exa mple.org:443' --client host
--tls-target 'example.org' --client host
--tls-target 'example.org:0' --client host
--tls-target 'example.org:65536' --client host
--tls-target 'example.org:44x' --client host
--tls-target '-bad.example.org:443' --client host
--tls-target example.org:443
--client host
--client sideways --tls-target example.org:443
--allow-pull
--allow-pull --client host --tls-target example.org:443
--tls-target a.org:1 --tls-target b.org:1 --tls-target c.org:1 --tls-target d.org:1 --tls-target e.org:1 --tls-target f.org:1 --tls-target g.org:1 --tls-target h.org:1 --tls-target i.org:1 --client host
--timeout 0
--timeout 3600
--verify-name 'bad name' --tls-target example.org:443 --client host
--unknown-option
--ca-file /nonexistent/ca.pem --tls-target example.org:443 --client host
CASES
}

@test "a CA file holding a private key is refused, and its contents are not echoed" {
    printf -- '-----BEGIN PRIVATE KEY-----\nSECRETPW\n-----END PRIVATE KEY-----\n' > "$TEST_DIR/bundle.pem"
    diag --ca-file "$TEST_DIR/bundle.pem" --tls-target example.org:443 --client host
    [ "$status" -eq 2 ]
    [ ! -s "$CALL_LOG" ]
    [[ "$output" != *SECRETPW* ]]
}

@test "the default run reports schema 1 local capabilities without network, pulls or containers" {
    diag
    [ "$status" -eq 0 ]
    [ "$(field schema)" = 1 ]
    [ "$(field completeness)" = complete ]
    [ "$(field host.tools.openssl.version)" = "OpenSSL 3.5.9 29 Sep 2026" ]
    [ "$(field host.tools.openssl.ml_kem)" = True ]
    [ "$(field host.tools.openssl.evidence_class)" = library_capability ]
    [ "$(field host.tools.ssh.version)" = "OpenSSH_10.0p2 Ubuntu-5, OpenSSL 3.5.3 16 Sep 2025" ]
    [ "$(field host.tools.ssh.hybrid_kex)" = '["mlkem768x25519-sha256", "sntrup761x25519-sha512"]' ]
    [ "$(field docker.image_store)" = containerd ]
    [ "$(field docker.engine)" = 29.1.2 ]
    [ "$(field observations)" = '[]' ]
    run grep -E 's_client|docker (run|pull|create|load)|ssh -v' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "the report identifies the collector files it ran from" {
    diag
    [ "$status" -eq 0 ]
    [ "$(field collector.schema_version)" = 1 ]
    [ "$(field collector.files.0.path)" = scripts/security/crypto_diagnostics.py ]
    [ "$(field collector.files.0.sha256)" = "$(shasum -a 256 "$REPO/scripts/security/crypto_diagnostics.py" | cut -d' ' -f1)" ]
    [ "$(field collector.files.1.path)" = scripts/docker_runtime.py ]
}

@test "a missing tool is reported absent and the inspection still completes" {
    rm "$STUBS/openssl" "$STUBS/ssh" "$STUBS/docker"
    diag
    [ "$status" -eq 0 ]
    [ "$(field host.tools.openssl.present)" = False ]
    [ "$(field host.tools.ssh.present)" = False ]
    [ "$(field docker.present)" = False ]
    [ "$(field docker.image_store)" = unknown ]
}

@test "a tool that fails, hangs or answers nonsense makes a partial report with exit 1" {
    fake DOCKER_STATUS 1
    diag
    [ "$status" -eq 1 ]
    [ "$(field completeness)" = partial ]
    [[ "$(field errors)" == *docker_unavailable* ]]
    [ "$(field docker.image_store)" = unknown ]

    rm "$FAKE/DOCKER_STATUS"
    fake OPENSSL_SLEEP 5
    EXTRA_ENV="BIOAF_DIAG_PROBE_TIMEOUT=1" diag
    [ "$status" -eq 1 ]
    [[ "$(field errors)" == *openssl_timeout* ]]
    [ "$(field host.tools.openssl.version)" = None ]

    rm "$FAKE/OPENSSL_SLEEP"
    stub ssh 'case "$1" in -V) echo "\$(curl evil) <script>" >&2 ;; -Q) printf "curve25519-sha256\n" ;; esac'
    diag
    [ "$status" -eq 1 ]
    [ "$(field host.tools.ssh.version)" = None ]
    [[ "$(field errors)" == *ssh_output_unreadable* ]]
    [[ "$output" != *evil* ]]
}

@test "oversized tool output is bounded and does not reach the report" {
    stub openssl 'case "$1" in version) head -c 3000000 /dev/zero | tr "\0" A ;; list) : ;; esac'
    ln -s "$(command -v head)" "$STUBS/head"
    ln -s "$(command -v tr)" "$STUBS/tr"
    diag
    [ "$status" -eq 1 ]
    [[ "$(field errors)" == *openssl_output_unreadable* ]]
    [ "${#output}" -lt 200000 ]
}

@test "the report can be written to an explicitly named file; an unwritable one exits 3" {
    diag --output "$TEST_DIR/report.json"
    [ "$status" -eq 0 ]
    python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))["schema"] == 1' "$TEST_DIR/report.json"
    diag --output "$TEST_DIR/no/such/dir/report.json"
    [ "$status" -eq 3 ]
    [[ "$output" == *report_output_failed* ]]
}

@test "secret-bearing environment never reaches the tools or the report" {
    stub openssl 'declare -x >> "$CALL_LOG"; case "$1" in version) echo "OpenSSL 3.5.9 29 Sep 2026" ;; esac'
    EXTRA_ENV="BIOAF_JWT_SECRET_KEY=SECRETPW AWS_SECRET_ACCESS_KEY=SECRETPW" diag
    [ "$status" -eq 0 ]
    [[ "$output" != *SECRETPW* ]]
    grep -q '^openssl version' "$CALL_LOG"
    run grep -c SECRETPW "$CALL_LOG"
    [ "$output" = 0 ]
}

@test "the docker CLI gets only the settings that locate its daemon, never other environment" {
    stub docker 'declare -x >> "'"$TEST_DIR"'/docker-env"; case "$*" in
        "info --format {{json .}}") echo "{\"ServerVersion\":\"29.1.2\",\"Driver\":\"overlay2\",\"DriverStatus\":[],\"DockerRootDir\":\"/var/lib/docker\"}" ;;
        "version --format {{.Server.APIVersion}}") echo 1.52 ;;
        "ps "*) : ;;
    esac'
    EXTRA_ENV="DOCKER_HOST=tcp://daemon.test:2375 BIOAF_JWT_SECRET_KEY=SECRETPW AWS_SECRET_ACCESS_KEY=SECRETPW" diag
    [ "$status" -eq 0 ]
    [ "$(field docker.image_store)" = classic ]
    grep -q 'DOCKER_HOST="tcp://daemon.test:2375"' "$TEST_DIR/docker-env"
    run grep -c SECRETPW "$TEST_DIR/docker-env"
    [ "$output" = 0 ]
}

# serving_stub [nginx -V stderr]: a docker stand-in with bioAF's Compose services running.
serving_stub() {
    printf '%s\n' "${1:-built with OpenSSL 3.5.9 29 Sep 2026}" > "$FAKE/nginx-V"
    stub docker 'case "$*" in
        "info --format {{json .}}") echo "{\"ServerVersion\":\"29.1.2\",\"Driver\":\"overlay2\",\"DriverStatus\":[],\"DockerRootDir\":\"/var/lib/docker\"}" ;;
        "version --format {{.Server.APIVersion}}") echo 1.52 ;;
        "ps --filter label=com.docker.compose.service --format "*)
            printf "%s\n" "aaa111aaa111|nginx|docker|nginx:1.31.10-alpine@sha256:7fc0" "bbb222bbb222|backend|docker|ghcr.io/bioaf/bioaf-backend:v2026.12.15" \
                "ccc333ccc333|frontend|docker|ghcr.io/bioaf/bioaf-frontend:v2026.12.15" "ddd444ddd444|db|docker|postgres:16" "eee555eee555|unrelated|other|busybox" ;;
        "inspect --format {{.Image}} aaa111aaa111") echo sha256:1111111111111111111111111111111111111111111111111111111111111111 ;;
        "inspect --format {{.Image}} bbb222bbb222") echo sha256:2222222222222222222222222222222222222222222222222222222222222222 ;;
        "inspect --format {{.Image}} ccc333ccc333") echo sha256:3333333333333333333333333333333333333333333333333333333333333333 ;;
        "inspect --format {{.Image}} ddd444ddd444") echo sha256:4444444444444444444444444444444444444444444444444444444444444444 ;;
        "exec aaa111aaa111 nginx -V") printf "nginx version: nginx/1.31.10\n" >&2; cat "'"$FAKE"'/nginx-V" >&2 ;;
        "exec bbb222bbb222 python -I -c import ssl; print(ssl.OPENSSL_VERSION)") echo "OpenSSL 3.5.9 29 Sep 2026" ;;
        "exec ccc333ccc333 node -p process.versions.openssl") echo "3.5.9" ;;
        *) echo "unexpected docker $*" >&2; exit 9 ;;
    esac'
}

service() { printf '%s' "$output" | python3 -c 'import json,sys
rows=[r for r in json.load(sys.stdin)["serving_containers"] if r["service"]==sys.argv[1]]
v=rows[0] if rows else None
for k in sys.argv[2].split(".") if v is not None else []: v=v[k]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1" "$2"; }

@test "running bioAF services report the TLS library their own process loads, by fixed read-only commands" {
    serving_stub
    diag
    [ "$status" -eq 0 ]
    [ "$(service nginx tls_library)" = "OpenSSL 3.5.9 29 Sep 2026" ]
    [ "$(service nginx source)" = "nginx -V" ]
    [ "$(service nginx image_id)" = sha256:1111111111111111111111111111111111111111111111111111111111111111 ]
    [ "$(service nginx evidence_class)" = library_capability ]
    [ "$(service backend tls_library)" = "OpenSSL 3.5.9 29 Sep 2026" ]
    [ "$(service backend image)" = ghcr.io/bioaf/bioaf-backend:v2026.12.15 ]
    [ "$(service frontend tls_library)" = "OpenSSL 3.5.9" ]
    [ "$(service db tls_library)" = None ]
    [ "$(service db source)" = not_applicable ]
    [ "$(service unrelated service)" = None ]
    run grep -E 'exec ddd444ddd444|eee555eee555' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "a library nginx loads at run time wins over the one it was built with" {
    serving_stub "$(printf 'built with OpenSSL 3.5.9 29 Sep 2026\nrunning with OpenSSL 3.5.10 1 Jan 2027')"
    diag
    [ "$(service nginx tls_library)" = "OpenSSL 3.5.10 1 Jan 2027" ]
}

@test "a serving container that cannot be read is a partial result, never another process's library" {
    serving_stub "garbage"
    diag
    [ "$status" -eq 1 ]
    [ "$(service nginx tls_library)" = None ]
    [ "$(service nginx error)" = output_unreadable ]
    [[ "$(field errors)" == *serving_nginx_unreadable* ]]
    [ "$(service backend tls_library)" = "OpenSSL 3.5.9 29 Sep 2026" ]
}

# install_checkout: an installed checkout with its deployment record and a docker/.env holding a sentinel secret.
install_checkout() {
    CHECKOUT="$TEST_DIR/checkout"
    mkdir -p "$CHECKOUT/host-state" "$CHECKOUT/docker"
    : > "$CHECKOUT/bioaf"
    printf 'BIOAF_JWT_SECRET_KEY=SECRETPW\nPOSTGRES_PASSWORD=SECRETPW\n' > "$CHECKOUT/docker/.env"
    printf '%s\n' '{"current": {"tag": "v2026.12.14", "backend": "sha256:1111111111111111111111111111111111111111111111111111111111111111", "frontend": "sha256:2222222222222222222222222222222222222222222222222222222222222222", "backend_init": "sha256:3333333333333333333333333333333333333333333333333333333333333333", "local_tag": "gen-111111111111-222222222222-333333333333", "recorded_at": "2026-12-08T00:00:00Z", "recovery": {"backups": ["SECRETPW-path"]}}}' > "$CHECKOUT/host-state/deployments.json"
    stub git 'case "$*" in
        *"rev-parse HEAD") echo 0123456789abcdef0123456789abcdef01234567 ;;
        *"describe --tags --exact-match HEAD") echo v2026.12.15 ;;
        *) exit 9 ;;
    esac'
}

@test "the installed checkout and the running deployment are reported separately from the collector" {
    install_checkout
    diag --checkout "$CHECKOUT"
    [ "$status" -eq 0 ]
    [ "$(field installation.checkout_revision)" = 0123456789abcdef0123456789abcdef01234567 ]
    [ "$(field installation.checkout_tag)" = v2026.12.15 ]
    [ "$(field installation.deployment.tag)" = v2026.12.14 ]
    [ "$(field installation.deployment.backend)" = sha256:1111111111111111111111111111111111111111111111111111111111111111 ]
    [ "$(field installation.deployment.backend_init)" = sha256:3333333333333333333333333333333333333333333333333333333333333333 ]
    [ "$(field installation.update_pending)" = False ]
    [[ "$output" != *SECRETPW* ]]
}

@test "an interrupted update is visible as a pending candidate next to what is actually running" {
    install_checkout
    python3 -c 'import json,sys; p=sys.argv[1]; d=json.load(open(p)); d["candidate"]={"operation":"update","tag":"v2026.12.15","started_at":"2026-12-08T01:00:00Z"}; json.dump(d,open(p,"w"))' "$CHECKOUT/host-state/deployments.json"
    diag --checkout "$CHECKOUT"
    [ "$status" -eq 0 ]
    [ "$(field installation.update_pending)" = True ]
    [ "$(field installation.candidate_tag)" = v2026.12.15 ]
    [ "$(field installation.deployment.tag)" = v2026.12.14 ]
}

@test "a fresh checkout before setup has no deployment and still completes" {
    install_checkout
    rm -rf "$CHECKOUT/host-state"
    diag --checkout "$CHECKOUT"
    [ "$status" -eq 0 ]
    [ "$(field installation.deployment)" = None ]
    [ "$(field completeness)" = complete ]
}

@test "a damaged deployment record is a partial result, never treated as no deployment" {
    install_checkout
    printf '{"current": ' > "$CHECKOUT/host-state/deployments.json"
    diag --checkout "$CHECKOUT"
    [ "$status" -eq 1 ]
    [[ "$(field errors)" == *deployment_record_unreadable* ]]
    [ "$(field installation.deployment)" = None ]
}

@test "--checkout must name a bioAF checkout" {
    diag --checkout "$TEST_DIR/nowhere"
    [ "$status" -eq 2 ]
    mkdir -p "$TEST_DIR/plain"
    diag --checkout "$TEST_DIR/plain"
    [ "$status" -eq 2 ]
    [ ! -s "$CALL_LOG" ]
}

@test "the docker CLI keeps the caller's TLS transport settings for its daemon" {
    stub docker 'declare -x >> "'"$TEST_DIR"'/docker-env"; case "$*" in
        "info --format {{json .}}") echo "{\"ServerVersion\":\"29.1.2\",\"Driver\":\"overlay2\",\"DriverStatus\":[],\"DockerRootDir\":\"/var/lib/docker\"}" ;;
        "version --format {{.Server.APIVersion}}") echo 1.52 ;;
        "ps "*) : ;;
    esac'
    EXTRA_ENV="DOCKER_HOST=tcp://daemon.test:2376 DOCKER_TLS_VERIFY=1 DOCKER_CERT_PATH=/etc/docker-client DOCKER_TLS=1" diag
    [ "$status" -eq 0 ]
    grep -q 'DOCKER_TLS_VERIFY="1"' "$TEST_DIR/docker-env"
    grep -q 'DOCKER_CERT_PATH="/etc/docker-client"' "$TEST_DIR/docker-env"
    grep -q 'DOCKER_TLS="1"' "$TEST_DIR/docker-env"
}

# module: load the collector in-process for checks below the command line.
module_run() {
    run python3 -I - "$REPO/scripts/security/crypto_diagnostics.py" "$@"
}

@test "a command that stops reading its input still times out within its bound" {
    module_run <<'PY'
import importlib.util, sys, time
spec = importlib.util.spec_from_file_location("cd", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
start = time.monotonic()
result = m.run_tool(["sleep", "30"], 1, stdin=b"x" * (4 * 1024 * 1024))
elapsed = time.monotonic() - start
print(result["state"], round(elapsed))
assert result["state"] == "timeout", result
assert elapsed < 10, elapsed
PY
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
}

@test "writing the report never follows a link planted at its temporary or final name" {
    module_run "$TEST_DIR" <<'PY'
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("cd", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
work = sys.argv[2]
victim = os.path.join(work, "victim")
open(victim, "w").write("SENTINEL")
target = os.path.join(work, "report.json")
for name in (f"{target}.tmp-{os.getpid()}", f"{target}.tmp", f"{target}~"):
    os.symlink(victim, name)
m.write_report({"schema": 1}, target)
assert open(victim).read() == "SENTINEL", "a planted temporary link was followed"
os.remove(target)
os.symlink(victim, target)
m.write_report({"schema": 1}, target)
assert open(victim).read() == "SENTINEL", "the final name's link was followed"
assert not os.path.islink(target) and '"schema": 1' in open(target).read()
PY
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
}

@test "a negotiation whose certificate cannot be read keeps its result but the run is partial" {
    awk '/BEGIN CERTIFICATE/{print; print "AAAA"; skip=1; next} /END CERTIFICATE/{skip=0} !skip' \
        "$REPO/tests/shell/fixtures/crypto/s_client/hybrid.out" > "$TEST_DIR/badcert.out"
    stub openssl 'case "$1" in version) echo "OpenSSL 3.5.9 29 Sep 2026" ;; list) echo MLKEM768 ;; s_client) cat "'"$TEST_DIR"'/badcert.out" ;; esac'
    diag --tls-target probe.test:443 --client host
    [ "$status" -eq 1 ]
    [ "$(field completeness)" = partial ]
    [[ "$(field errors)" == *tls_certificate_unreadable* ]]
    [ "$(field observations.0.status)" = hybrid_observed ]
    [ "$(field observations.0.certificate_error)" = leaf_unreadable ]
    [ "$(field observations.0.peer_leaf_sha256)" = None ]
}

@test "malformed probe metadata is a sanitized metadata error that keeps the other observations" {
    stub openssl 'case "$1" in version) echo "OpenSSL 3.5.9 29 Sep 2026" ;; list) echo MLKEM768 ;; s_client) cat "'"$REPO"'/tests/shell/fixtures/crypto/s_client/hybrid.out" ;; esac'
    local meta
    for meta in '[]' '{"images": null}' '{"images": "x"}' '{"images": [7, null]}' \
        '{"images": [{"name": "tls-probe-client", "reference": 5, "identities": []}]}' \
        '{"images": [{"name": "tls-probe-client", "reference": "a:b@sha256:0", "identities": {"local_ids": "x"}}]}' 'null' '"text"'; do
        printf '%s' "$meta" > "$TEST_DIR/meta.json"
        diag --tls-target probe.test:443 --client host --client container --image-metadata "$TEST_DIR/meta.json"
        [ "$status" -eq 1 ] || { echo "$meta: $status $output"; return 1; }
        printf '%s' "$output" | python3 -c 'import json,sys
d=json.load(sys.stdin)
rows={o["client"]["mode"]: o for o in d["observations"]}
assert rows["host"]["status"] == "hybrid_observed", rows["host"]
assert rows["container"]["error"] in ("probe_metadata_invalid", "probe_metadata_missing"), rows["container"]
assert d["completeness"] == "partial"' || { echo "metadata: $meta"; return 1; }
    done
}

# ssh_files: an identity path and a known_hosts file for SSH observation arguments.
ssh_files() {
    : > "$TEST_DIR/id_test"
    printf '[ssh.test]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLEEXAMPLE\n' > "$TEST_DIR/known_hosts"
}

@test "SSH observation needs a user, an identity and a known_hosts file, all checked before anything runs" {
    ssh_files
    printf -- '-----BEGIN OPENSSH PRIVATE KEY-----\nSECRETPW\n-----END OPENSSH PRIVATE KEY-----\n' > "$TEST_DIR/bad_hosts"
    local args
    while IFS= read -r args; do
        : > "$CALL_LOG"
        eval "diag $args"
        [ "$status" -eq 2 ] || { echo "args: $args gave $status"; return 1; }
        [ ! -s "$CALL_LOG" ] || { echo "args: $args ran: $(cat "$CALL_LOG")"; return 1; }
        [[ "$output" != *SECRETPW* ]]
    done <<CASES
--ssh-target ssh.test:2222
--ssh-target ssh.test:2222 --ssh-user probe --ssh-identity $TEST_DIR/id_test
--ssh-target ssh.test:2222 --ssh-user probe --ssh-known-hosts $TEST_DIR/known_hosts
--ssh-target ssh.test:2222 --ssh-identity $TEST_DIR/id_test --ssh-known-hosts $TEST_DIR/known_hosts
--ssh-target ssh.test:2222 --ssh-user 'root;id' --ssh-identity $TEST_DIR/id_test --ssh-known-hosts $TEST_DIR/known_hosts
--ssh-target ssh.test:2222 --ssh-user probe --ssh-identity $TEST_DIR/missing --ssh-known-hosts $TEST_DIR/known_hosts
--ssh-target ssh.test:2222 --ssh-user probe --ssh-identity $TEST_DIR/id_test --ssh-known-hosts $TEST_DIR/bad_hosts
--ssh-target 'u@ssh.test:2222' --ssh-user probe --ssh-identity $TEST_DIR/id_test --ssh-known-hosts $TEST_DIR/known_hosts
--ssh-user probe --ssh-identity $TEST_DIR/id_test --ssh-known-hosts $TEST_DIR/known_hosts
CASES
}

@test "an SSH observation runs strict, agentless, config-free ssh and records the authenticated key exchange" {
    ssh_files
    stub ssh 'case "$1" in
        -V) echo "OpenSSH_10.0p2 Debian-7+deb13u4, OpenSSL 3.5.9 29 Sep 2026" >&2 ;;
        -Q) echo mlkem768x25519-sha256 ;;
        -v) cat "'"$REPO"'/tests/shell/fixtures/crypto/ssh/hybrid.err" >&2 ;;
    esac'
    diag --ssh-target ssh.test:2222 --ssh-user probe --ssh-identity "$TEST_DIR/id_test" --ssh-known-hosts "$TEST_DIR/known_hosts"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field observations.0.kind)" = ssh ]
    [ "$(field observations.0.status)" = hybrid_observed ]
    [ "$(field observations.0.kex)" = mlkem768x25519-sha256 ]
    [[ "$(field observations.0.known_hosts)" == file:* ]]
    local call
    call="$(grep '^ssh -v' "$CALL_LOG")"
    for opt in "-F /dev/null" "BatchMode=yes" "StrictHostKeyChecking=yes" "GlobalKnownHostsFile=/dev/null" \
        "IdentitiesOnly=yes" "IdentityAgent=none" "PasswordAuthentication=no" "-p 2222" "-l probe" "-- ssh.test true"; do
        [[ "$call" == *"$opt"* ]] || { echo "missing $opt in: $call"; return 1; }
    done
}

@test "an SSH host-key failure is a partial result" {
    ssh_files
    stub ssh 'case "$1" in -V) echo "OpenSSH_10.0p2 Debian-7+deb13u4, OpenSSL 3.5.9 29 Sep 2026" >&2 ;; -Q) : ;; -v) cat "'"$REPO"'/tests/shell/fixtures/crypto/ssh/wronghost.err" >&2; exit 255 ;; esac'
    diag --ssh-target ssh.test:2222 --ssh-user probe --ssh-identity "$TEST_DIR/id_test" --ssh-known-hosts "$TEST_DIR/known_hosts"
    [ "$status" -eq 1 ]
    [ "$(field observations.0.trust)" = failed ]
    [[ "$(field errors)" == *ssh_host_key_changed* ]]
}

# --- passive observation (dec-sec step 04c) ------------------------------------------------------------

@test "observation options are checked before anything runs, without echoing the input" {
    local args
    while IFS= read -r args; do
        : > "$CALL_LOG"
        eval "diag $args"
        [ "$status" -eq 2 ] || { echo "args: $args gave $status"; return 1; }
        [ ! -s "$CALL_LOG" ] || { echo "args: $args ran: $(cat "$CALL_LOG")"; return 1; }
        [[ "$output" != *SECRETPW* ]] || { echo "args: $args echoed the secret"; return 1; }
    done <<'CASES'
--observe-container backend
--observe-peer kube.example:443
--observe-container 'backend;SECRETPW' --observe-peer kube.example:443
--observe-container backend --observe-peer 'kube.example:443/SECRETPW'
--observe-container backend --observe-peer kube.example
--observe-container backend --observe-peer kube.example:443 --observe-seconds 0
--observe-container backend --observe-peer kube.example:443 --observe-seconds 121
--observe-container backend --observe-peer kube.example:443 --operation-ref 'open notebook SECRETPW!'
--operation-ref ref1
--observe-seconds 10
--allow-build
CASES
}

@test "the report names the observer module among the collector files" {
    diag
    [ "$status" -eq 0 ]
    [ "$(field collector.files.2.path)" = scripts/security/tls_observer.py ]
    [ "$(field collector.files.2.sha256)" = "$(shasum -a 256 "$REPO/scripts/security/tls_observer.py" | cut -d' ' -f1)" ]
}
