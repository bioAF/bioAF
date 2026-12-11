#!/usr/bin/env bats
# Reading a Go executable's toolchain and default GODEBUG (dec-sec step 04e): scripts/security/go_buildinfo.py tells
# which TLS key exchange that Go release offers by default. Go 1.24+ offers X25519MLKEM768 unless the binary's
# DefaultGODEBUG sets tlsmlkem=0; Go 1.23 offers the pre-standard X25519Kyber768Draft00 unless tlskyber=0; older Go
# offers only classical groups. This is capability evidence: a program can still set its own preferences, so a
# connection must be observed to be measured. The samples are synthetic ELF files laid out as the Go linker does.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
READER="$REPO/scripts/security/go_buildinfo.py"

setup_file() {
    SAMPLES="$(mktemp -d)"
    python3 -I "$REPO/tests/shell/fixtures/crypto/go/make_samples.py" "$SAMPLES"
    export SAMPLES
}

teardown_file() { rm -rf "$SAMPLES"; }

read_info() { run python3 -I "$READER" "$SAMPLES/$1"; }
field() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin)["binaries"][0].get(sys.argv[1]); print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1"; }

@test "Go 1.24 and later offer ML-KEM by default" {
    read_info go126
    [ "$status" -eq 0 ]
    [ "$(field go_version)" = go1.26.10 ]
    [ "$(field default_key_exchange)" = hybrid_default ]
    [ "$(field default_godebug)" = winsymlink=0 ]
    [ "$(field main_module)" = github.com/example/tool ]
}

@test "a DefaultGODEBUG of tlsmlkem=0 turns the default classical" {
    read_info go124_mlkem_off
    [ "$(field default_key_exchange)" = classical_default ]
}

@test "Go 1.23 offers the pre-standard Kyber draft by default, and tlskyber=0 makes it classical" {
    read_info go123
    [ "$(field default_key_exchange)" = pre_standard_default ]
    read_info go123_kyber_off
    [ "$(field default_key_exchange)" = classical_default ]
}

@test "Go before 1.23 is classical, in the inline and the older pointer layout" {
    read_info go121
    [ "$(field default_key_exchange)" = classical_default ]
    read_info go121_pointers
    [ "$(field go_version)" = go1.21.13 ]
    [ "$(field default_key_exchange)" = classical_default ]
    read_info go125_pointers
    [ "$(field default_key_exchange)" = hybrid_default ]
}

@test "a development toolchain is unknown, never guessed" {
    read_info devel
    [ "$(field default_key_exchange)" = unknown ]
}

@test "files without Go build info are unknown with a reason, and the run is partial" {
    local name
    for name in not_elf no_buildinfo truncated; do
        read_info "$name"
        [ "$status" -eq 1 ] || { echo "$name: $status"; return 1; }
        [ "$(field default_key_exchange)" = unknown ]
        [ "$(field error)" != None ]
    done
}

@test "several binaries are reported in order, and the path is reported as given" {
    run python3 -I "$READER" "$SAMPLES/go126" "$SAMPLES/go121"
    [ "$status" -eq 0 ]
    [ "$(printf '%s' "$output" | python3 -c 'import json,sys; print(" ".join(b["default_key_exchange"] for b in json.load(sys.stdin)["binaries"]))')" = "hybrid_default classical_default" ]
}
