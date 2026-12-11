#!/usr/bin/env bats
# shellcheck disable=SC2016  # the bash -c scripts expand their own positional arguments
# Which backend serving image the transport fixtures exercise (dec-sec step 05). By default they build it from this
# checkout. With CRYPTO_BACKEND_IMAGE set to an immutable reference (repository@sha256:digest), they use exactly that
# image, such as the one a release just published, and never build: a tag-only or unavailable reference fails rather
# than falling back to a source build that would certify a different image. A fake docker records what would run.

setup() {
    FAKE="$BATS_TEST_TMPDIR/bin"
    mkdir -p "$FAKE"
    cat > "$FAKE/docker" <<'SH'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
    "image inspect") [ -f "$FAKE_HAVE" ] && grep -qxF -- "${@: -1}" "$FAKE_HAVE" ;;
    "pull "*|"pull") [ "${FAKE_PULL:-fail}" = ok ] ;;
    "build "*) exit 0 ;;
    *) exit 0 ;;
esac
SH
    chmod +x "$FAKE/docker"
    export FAKE_LOG="$BATS_TEST_TMPDIR/log" FAKE_HAVE="$BATS_TEST_TMPDIR/have"
    : > "$FAKE_LOG"
    REF="ghcr.io/bioaf/bioaf-backend@sha256:$(printf 'a%.0s' {1..64})"
}

build() {
    run env PATH="$FAKE:$PATH" CRYPTO_RUN_ID=t1 CRYPTO_PID=1 "$@" bash -c '
        source "$1"; crypto_build_backend "$2"' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash" "$BATS_TEST_DIRNAME/../.."
}

@test "without an injected image the backend is built from the checkout" {
    build
    [ "$status" -eq 0 ]
    [ "$output" = "bioaf-crypto-backend:t1" ]
    grep -q "^build " "$FAKE_LOG"
}

@test "an injected image present locally is used exactly and nothing is built" {
    echo "$REF" > "$FAKE_HAVE"
    build CRYPTO_BACKEND_IMAGE="$REF"
    [ "$status" -eq 0 ]
    [ "$output" = "$REF" ]
    [ "$(grep -c "^build " "$FAKE_LOG")" -eq 0 ]
}

@test "an injected image is pulled by digest when absent, then used" {
    build CRYPTO_BACKEND_IMAGE="$REF" FAKE_PULL=ok
    [ "$status" -eq 0 ]
    [ "$output" = "$REF" ]
    grep -qF "pull -q --platform linux/amd64 $REF" "$FAKE_LOG"
    [ "$(grep -c "^build " "$FAKE_LOG")" -eq 0 ]
}

@test "an injected image that cannot be pulled fails without a source build" {
    build CRYPTO_BACKEND_IMAGE="$REF" FAKE_PULL=fail
    [ "$status" -ne 0 ]
    [[ "$output" == *"$REF"* ]]
    [ "$(grep -c "^build " "$FAKE_LOG")" -eq 0 ]
}

@test "a tag-only injected image is refused before anything runs" {
    build CRYPTO_BACKEND_IMAGE="ghcr.io/bioaf/bioaf-backend:v2026.12.26"
    [ "$status" -ne 0 ]
    [[ "$output" == *"digest"* ]]
    [ ! -s "$FAKE_LOG" ]
}
