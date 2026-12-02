#!/usr/bin/env bats
# Tests for the version-floor checks in tests/integration/service_image_packages.sh.
#
# The checks are shell snippets the script runs inside an image. Here they run on the host against stub `apk`,
# `dpkg-query` and `dpkg` tools, so a missing package, an empty version or a failed comparison is proven to fail
# closed without building an image.

SCRIPT="$BATS_TEST_DIRNAME/../integration/service_image_packages.sh"

setup() {
    TEST_DIR="$(mktemp -d)"
    STUBS="$TEST_DIR/stubs"
    mkdir -p "$STUBS"
    export PKG_DB="$TEST_DIR/packages"
    : > "$PKG_DB"

    # apk info -e -v <name>: "<name>-<version>" when installed, else nothing and exit 1.
    # apk version -t <a> <b>: "<", "=" or ">" (version sort; enough for these fixtures).
    cat > "$STUBS/apk" <<'STUB'
#!/usr/bin/env bash
case "$1 $2" in
    "info -e")
        line=$(grep -E "^$4 " "$PKG_DB" | head -1) || exit 1
        [ -n "$line" ] || exit 1
        printf '%s-%s\n' "$4" "${line#* }"
        ;;
    "version -t")
        [ -n "$3" ] && [ -n "$4" ] || exit 1
        if [ "$3" = "$4" ]; then echo "="
        elif [ "$(printf '%s\n%s\n' "$3" "$4" | sort -V | head -1)" = "$3" ]; then echo "<"
        else echo ">"; fi
        ;;
    *) exit 2 ;;
esac
STUB
    # dpkg-query -W -f <format> <name>: Status or Version for an installed package, else exit 1.
    cat > "$STUBS/dpkg-query" <<'STUB'
#!/usr/bin/env bash
line=$(grep -E "^$4 " "$PKG_DB" | head -1)
[ -n "$line" ] || { echo "dpkg-query: no packages found matching $4" >&2; exit 1; }
case "$3" in
    *Status*) printf 'install ok installed' ;;
    *) printf '%s' "${line#* }" ;;
esac
STUB
    # dpkg --compare-versions <a> ge <b> (version sort; enough for these fixtures).
    cat > "$STUBS/dpkg" <<'STUB'
#!/usr/bin/env bash
[ "$1" = --compare-versions ] && [ -n "$2" ] && [ "$3" = ge ] || exit 2
[ "$2" = "$4" ] || [ "$(printf '%s\n%s\n' "$2" "$4" | sort -V | head -1)" = "$4" ]
STUB
    chmod +x "$STUBS"/*
    # shellcheck source=/dev/null
    source "$SCRIPT"
}

teardown() {
    rm -rf "$TEST_DIR"
}

in_stub_image() {
    PATH="$STUBS:/usr/bin:/bin" sh -c "$1"
}

@test "an Alpine package above its floor passes" {
    echo "libssl3 3.5.10-r1" > "$PKG_DB"
    run in_stub_image "$(alpine_floor_script libssl3 3.5.10-r0)"
    [ "$status" -eq 0 ]
}

@test "an Alpine package exactly at its floor passes" {
    echo "libssl3 3.5.10-r0" > "$PKG_DB"
    run in_stub_image "$(alpine_floor_script libssl3 3.5.10-r0)"
    [ "$status" -eq 0 ]
}

@test "an Alpine package below its floor fails" {
    echo "libssl3 3.5.9-r0" > "$PKG_DB"
    run in_stub_image "$(alpine_floor_script libssl3 3.5.10-r0)"
    [ "$status" -ne 0 ]
}

@test "a missing Alpine package fails" {
    echo "busybox 1.37.0-r32" > "$PKG_DB"
    run in_stub_image "$(alpine_floor_script libssl3 3.5.10-r0)"
    [ "$status" -ne 0 ]
}

@test "an Alpine comparison that errors fails" {
    echo "libssl3 3.5.10-r0" > "$PKG_DB"
    run in_stub_image "$(alpine_floor_script libssl3 '')"
    [ "$status" -ne 0 ]
}

@test "a Debian package at or above its floor passes" {
    echo "libzstd1 1.5.7+dfsg-1+deb13u1" > "$PKG_DB"
    run in_stub_image "$(debian_floor_script libzstd1 1.5.7+dfsg-1+deb13u1)"
    [ "$status" -eq 0 ]
}

@test "a Debian package below its floor fails" {
    echo "libzstd1 1.5.7+dfsg-1" > "$PKG_DB"
    run in_stub_image "$(debian_floor_script libzstd1 1.5.7+dfsg-1+deb13u1)"
    [ "$status" -ne 0 ]
}

@test "a missing Debian package fails" {
    echo "passwd 1:4.17.4-2+deb13u1" > "$PKG_DB"
    run in_stub_image "$(debian_floor_script libzstd1 1.5.7+dfsg-1+deb13u1)"
    [ "$status" -ne 0 ]
}
