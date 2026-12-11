#!/usr/bin/env bats
# What Chrome negotiates for a direct-to-storage transfer, observed over DevTools (dec-sec step 04b). Headless Chrome
# loads a page from one origin that PUTs a random object straight to a CORS storage stand-in on another origin and
# GETs it back (digests compared); scripts/security/browser_tls_observer.py watches the browser meanwhile. The
# stand-ins are Python/OpenSSL in the pinned probe image, one hybrid-preferring and one secp256r1-only; they are
# not Cloud Storage or S3, so this is fixture evidence for the browser, not provider negotiation.
#
# Chrome: $BIOAF_TEST_CHROME, else google-chrome / chromium on PATH, else macOS Google Chrome. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
CDP="$REPO/tests/shell/fixtures/crypto/cdp"
OBSERVER="$REPO/scripts/security/browser_tls_observer.py"

chrome_bin() {
    local c
    for c in "${BIOAF_TEST_CHROME:-}" "$(command -v google-chrome 2>/dev/null)" "$(command -v chromium 2>/dev/null)" \
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"; do
        [ -n "$c" ] && [ -x "$c" ] && { echo "$c"; return 0; }
    done
    return 1
}

free_port() { python3 -I -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }

# start_chrome <devtools port> <profile dir> [extra flags...]: headless Chrome with DevTools on loopback.
start_chrome() {
    local port="$1" profile="$2" tries=0
    shift 2
    "$(chrome_bin)" --headless=new --remote-debugging-port="$port" --remote-debugging-address=127.0.0.1 \
        --user-data-dir="$profile" --no-first-run --no-default-browser-check "$@" about:blank >/dev/null 2>&1 &
    echo $!
    until curl -fsS "http://127.0.0.1:$port/json/version" >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || return 1
        sleep 0.5
    done
}

setup_file() {
    chrome_bin >/dev/null || { echo "Chrome not found (set BIOAF_TEST_CHROME)" >&2; return 1; }
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local w="$CRYPTO_WORK/cdp" probe spki
    mkdir -p "$w"
    probe="$(crypto_image tls-probe-client)"
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$w:/w" -w /w --network none "$probe" sh -ec '
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout leaf.key -out leaf.pem -days 1 \
            -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost" 2>/dev/null
        openssl x509 -in leaf.pem -pubkey -noout | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64 > spki
        chmod 0644 leaf.pem leaf.key spki'
    cp "$CDP/storage_standin.py" "$CDP/page.html" "$w/"
    chmod 0644 "$w"/*
    spki="$(cat "$w/spki")"
    HYBRID_PORT="$(free_port)" CLASSICAL_PORT="$(free_port)" PAGE_PORT="$(free_port)"
    crypto_run -d -p "127.0.0.1:$HYBRID_PORT:8443" -v "$w:/w:ro" "$probe" python3 -u /w/storage_standin.py hybrid 8443 >/dev/null
    crypto_run -d -p "127.0.0.1:$CLASSICAL_PORT:8443" -v "$w:/w:ro" "$probe" python3 -u /w/storage_standin.py classical 8443 >/dev/null
    python3 -I -m http.server "$PAGE_PORT" --bind 127.0.0.1 --directory "$w" >/dev/null 2>&1 &
    PAGE_PID=$!
    TRUSTING_PORT="$(free_port)" REFUSING_PORT="$(free_port)"
    TRUSTING_PID="$(start_chrome "$TRUSTING_PORT" "$w/profile-trusting" --ignore-certificate-errors-spki-list="$spki")"
    REFUSING_PID="$(start_chrome "$REFUSING_PORT" "$w/profile-refusing")"
    local tries=0
    until curl -fsS --insecure "https://127.0.0.1:$HYBRID_PORT/none" -o /dev/null -w '' 2>/dev/null ||
        [ "$(curl -s --insecure -o /dev/null -w '%{http_code}' "https://127.0.0.1:$HYBRID_PORT/none")" = 404 ]; do
        tries=$((tries + 1)); [ "$tries" -lt 60 ] || { echo "store did not start" >&2; return 1; }; sleep 0.5
    done
    export HYBRID_PORT CLASSICAL_PORT PAGE_PORT PAGE_PID TRUSTING_PORT TRUSTING_PID REFUSING_PORT REFUSING_PID
    export CDP_WORK="$w"
}

teardown_file() {
    kill "${TRUSTING_PID:-}" "${REFUSING_PID:-}" "${PAGE_PID:-}" 2>/dev/null || true
    crypto_fixture_end
}

# observed_transfer <devtools port> <store port> [designated host]: observe while the page transfers one object.
observed_transfer() {
    local devtools="$1" store="$2" host="${3:-localhost:$2}" err="$CDP_WORK/observe.err" report="$CDP_WORK/report.json" pid tries=0
    : > "$err"
    local held="" driver=""
    if [ "${TAB:-new}" = held ]; then
        # A tab that another DevTools client (an open DevTools panel, an automation tool) is already attached to.
        held="$CDP_WORK/held"; rm -rf "$held"; mkdir -p "$held"
        python3 -I "$CDP/drive.py" "127.0.0.1:$devtools" "http://127.0.0.1:$PAGE_PORT/page.html${PAGE_QUERY:-}" \
            "https://localhost:$store" "$OBSERVER" held "$held" > "$held/out" &
        driver=$!
        until [ -e "$held/attached" ]; do
            tries=$((tries + 1)); [ "$tries" -lt 60 ] || return 1; sleep 0.5
        done
        tries=0
    fi
    python3 -I "$OBSERVER" --devtools "127.0.0.1:$devtools" --storage-host "$host" --seconds 8 \
        --operation-ref "cdp-$BATS_TEST_NUMBER" --output "$report" 2>"$err" &
    pid=$!
    until grep -q 'perform the transfer now' "$err"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 60 ] || ! kill -0 "$pid" 2>/dev/null; then cat "$err" >&2; return 1; fi
        sleep 0.5
    done
    if [ -n "$held" ]; then
        touch "$held/go"; wait "$driver"; TRANSFER="$(cat "$held/out")"
    else
        TRANSFER="$(python3 -I "$CDP/drive.py" "127.0.0.1:$devtools" "http://127.0.0.1:$PAGE_PORT/page.html${PAGE_QUERY:-}" \
            "https://localhost:$store" "$OBSERVER" "${TAB:-new}")"
    fi
    status=0
    wait "$pid" || status=$?
    output="$(cat "$report")"
}

column() { printf '%s' "$output" | python3 -c 'import json,sys; print(" ".join(str(r.get(sys.argv[1])) for r in json.load(sys.stdin)["requests"]))' "$1"; }
# Chrome reports a PUT before or after its CORS preflight depending on when it reads the body; compare as a set.
methods() { column method | tr ' ' '\n' | sort | tr '\n' ' '; }
field() { printf '%s' "$output" | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

@test "a direct transfer to a hybrid-preferring store negotiates X25519MLKEM768 and keeps the bytes" {
    observed_transfer "$TRUSTING_PORT" "$HYBRID_PORT"
    echo "transfer: $TRANSFER status: $status report: $output"
    [ "$TRANSFER" = "200:same" ]
    [ "$status" -eq 0 ]
    [ "$(field status)" = observed ]
    [ "$(field operation_ref)" = cdp-1 ]
    [ "$(methods)" = "GET OPTIONS PUT " ] || { echo "methods: $(column method) groups: $(column key_exchange_group) types: $(column type) conn: $(column connection_id)"; false; }
    [ "$(column key_exchange_group)" = "X25519MLKEM768 X25519MLKEM768 X25519MLKEM768" ]
    [ "$(column status)" = "hybrid_observed hybrid_observed hybrid_observed" ]
    [ "$(column tls_protocol)" = "TLS 1.3 TLS 1.3 TLS 1.3" ]
}

@test "a classical-only store is reported as classical P-256, and the bytes still match" {
    observed_transfer "$TRUSTING_PORT" "$CLASSICAL_PORT"
    [ "$TRANSFER" = "200:same" ] || { echo "transfer: $TRANSFER"; false; }
    [ "$(column key_exchange_group)" = "P-256 P-256 P-256" ]
    [ "$(column status)" = "classical_observed classical_observed classical_observed" ]
}

@test "a browser that refuses the store's certificate reports the error and never a protected transfer" {
    observed_transfer "$REFUSING_PORT" "$HYBRID_PORT"
    [ "$TRANSFER" = failed ]
    [ "$status" -eq 1 ]
    [[ "$(column error)" == *net::ERR_CERT_AUTHORITY_INVALID* ]]
    [[ "$(column status)" != *hybrid_observed* ]]
}

@test "a tab that was already open before observation started is observed too" {
    TAB=existing observed_transfer "$TRUSTING_PORT" "$HYBRID_PORT"
    [ "$TRANSFER" = "200:same" ]
    [ "$(methods)" = "GET OPTIONS PUT " ] || { echo "methods: $(column method) report: $output"; false; }
    [ "$(column status)" = "hybrid_observed hybrid_observed hybrid_observed" ]
}

@test "a tab another DevTools client is already attached to is observed too" {
    TAB=held observed_transfer "$TRUSTING_PORT" "$HYBRID_PORT"
    [ "$TRANSFER" = "200:same" ] || { echo "transfer: $TRANSFER"; false; }
    [ "$(methods)" = "GET OPTIONS PUT " ] || { echo "methods: $(column method) report: $output"; false; }
    [ "$(column status)" = "hybrid_observed hybrid_observed hybrid_observed" ]
}

@test "an upload larger than a DevTools message is reported without its body reaching the observer" {
    # Chrome sends a request body inside Network.requestWillBeSent unless the observer asks it not to; a 2 MiB body
    # would arrive as a message over the 4 MiB limit and the upload would go unreported.
    PAGE_QUERY="?size=2097152" observed_transfer "$TRUSTING_PORT" "$HYBRID_PORT"
    [ "$TRANSFER" = "200:same" ] || { echo "transfer: $TRANSFER"; false; }
    [ "$(field status)" = observed ] || { echo "report: $output"; false; }
    [ "$(methods)" = "GET OPTIONS PUT " ] || { echo "methods: $(column method)"; false; }
    [ "$(column status)" = "hybrid_observed hybrid_observed hybrid_observed" ]
}

@test "a response Chrome serves from its cache is reported as cached, never as a live negotiation" {
    # Warm the cache outside any observation, then fetch again while observing: the store is not contacted at all.
    warm="$(DRIVE_FUNCTION=cached python3 -I "$CDP/drive.py" "127.0.0.1:$TRUSTING_PORT" \
        "http://127.0.0.1:$PAGE_PORT/page.html" "https://localhost:$HYBRID_PORT" "$OBSERVER")"
    [[ "$warm" == cacheable:* ]] || { echo "warm: $warm"; false; }
    DRIVE_FUNCTION=cached observed_transfer "$TRUSTING_PORT" "$HYBRID_PORT"
    # The store served the object once (the warm-up), not again during the observation.
    [ "$TRANSFER" = "${warm}" ] || { echo "warm: $warm observed: $TRANSFER"; false; }
    echo "report: $output"
    first() { printf '%s' "$output" | python3 -c 'import json,sys; r=[x for x in json.load(sys.stdin)["requests"] if x["method"]=="GET"][0]; print(r[sys.argv[1]])' "$1"; }
    [ "$(first status)" = cached ]
    [ "$(first key_exchange_group)" = None ]
    # The second GET is the live no-store hit count, so it alone carries a negotiation.
    [ "$(column status)" = "cached hybrid_observed" ]
    [ "$status" -eq 1 ]
}

@test "transfers to hosts that were not designated are not reported" {
    observed_transfer "$TRUSTING_PORT" "$HYBRID_PORT" "storage.googleapis.com"
    [ "$TRANSFER" = "200:same" ] || { echo "transfer: $TRANSFER"; false; }
    [ "$(field status)" = none_seen ]
    [ "$status" -eq 1 ]
}

@test "a designated store that redirects to another store is reported with its own response, never the other's" {
    # The classical store answers 307 to the hybrid one, which is not designated: the classical store's hops must
    # carry its own P-256 response, never the hybrid store's ML-KEM response that Chrome reports under the same id.
    observed_transfer "$TRUSTING_PORT" "$CLASSICAL_PORT/redirect/$HYBRID_PORT" "localhost:$CLASSICAL_PORT"
    [ "$TRANSFER" = 200:same ]
    [ "$status" -eq 0 ]
    [[ " $(column http_status) " == *" 307 "* ]]
    [ "$(column key_exchange_group | tr ' ' '\n' | sort -u | tr -d '\n')" = P-256 ]
    [[ "$output" != *MLKEM* ]]
}

@test "the report carries no path, signed query or payload" {
    observed_transfer "$TRUSTING_PORT" "$HYBRID_PORT"
    [[ "$output" != *SECRETSIG* ]]
    [[ "$output" != *bucket* ]]
    [[ "$output" != *object-* ]]
}

@test "only a loopback DevTools endpoint and plain host names are accepted" {
    run python3 -I "$OBSERVER" --devtools 10.0.0.5:9222 --storage-host storage.googleapis.com
    [ "$status" -eq 2 ]
    run python3 -I "$OBSERVER" --devtools 127.0.0.1:9222
    [ "$status" -eq 2 ]
    run python3 -I "$OBSERVER" --devtools 127.0.0.1:9222 --storage-host 'https://storage.googleapis.com/b?sig=x'
    [ "$status" -eq 2 ]
    run python3 -I "$OBSERVER" --devtools 127.0.0.1:9222 --storage-host storage.googleapis.com --seconds 0
    [ "$status" -eq 2 ]
}
