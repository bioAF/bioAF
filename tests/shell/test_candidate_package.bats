#!/usr/bin/env bats
# shellcheck disable=SC2016  # the fake tools expand their own arguments
# Building the private S7 candidate package (dec-sec step 05; tests/integration/candidate_delivery/package.sh).
#
# From one commit: a local packaging commit with the release's own version stamping, a local tag, four linux/amd64
# images tagged as the release would tag them, docker-save archives, a Git bundle and manifest.json recording source and
# packaging commits, checksums, platforms and layers. The local tag and images are removed once saved; nothing is
# pushed. Fake docker and uv stand in for the builds; git is real.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
PKG="$REPO/tests/integration/candidate_delivery/package.sh"
VERIFY="$REPO/tests/integration/candidate_delivery/verify.py"
VERSION=2026.12.9001

setup() {
    export GIT_CONFIG_NOSYSTEM=1 HOME="$BATS_TEST_TMPDIR/home" GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid \
        GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
    mkdir -p "$HOME" "$BATS_TEST_TMPDIR/bin"
    SRC="$BATS_TEST_TMPDIR/src"
    mkdir -p "$SRC/backend" "$SRC/frontend" "$SRC/docker" "$SRC/backend/app/services/cellxgene_recipe"
    printf '[project]\nname = "bioaf-backend"\nversion = "2026.12.26"\n' > "$SRC/backend/pyproject.toml"
    printf 'version = 1\n' > "$SRC/backend/uv.lock"
    printf '{\n  "name": "bioaf-frontend",\n  "version": "2026.12.26"\n}\n' > "$SRC/frontend/package.json"
    git -C "$SRC" init -q -b main && git -C "$SRC" add -A && git -C "$SRC" commit -qm base
    git -C "$SRC" remote add origin https://github.com/bioAF/bioAF.git
    cat > "$BATS_TEST_TMPDIR/bin/uv" <<'SH'
#!/usr/bin/env bash
echo "uv $*" >> "$FAKE_LOG"
SH
    cat > "$BATS_TEST_TMPDIR/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
case "$1" in
    build|buildx) exit 0 ;;
    push) exit 9 ;;
    save)
        out="$3"; ref="$4"
        python3 -I - "$out" "$ref" "${FAKE_ARCH:-amd64}" <<'PY'
import hashlib, io, json, sys, tarfile
out, ref, arch = sys.argv[1:4]
diff_ids = ["sha256:" + hashlib.sha256(ref.encode()).hexdigest()]
config = json.dumps({"architecture": arch, "os": "linux", "rootfs": {"type": "layers", "diff_ids": diff_ids}}).encode()
name = "blobs/sha256/" + hashlib.sha256(config).hexdigest()
with tarfile.open(out, "w") as tar:
    for n, data in ((name, config), ("manifest.json", json.dumps([{"Config": name, "RepoTags": [ref]}]).encode())):
        info = tarfile.TarInfo(n); info.size = len(data); tar.addfile(info, io.BytesIO(data))
PY
        ;;
    image)
        if [ "$2" = inspect ]; then
            ref="${@: -1}"
            python3 -I -c 'import hashlib,json,sys; print(json.dumps(["sha256:"+hashlib.sha256(sys.argv[1].encode()).hexdigest()]))' "$ref"
        fi ;;
esac
exit 0
SH
    chmod +x "$BATS_TEST_TMPDIR/bin/"*
    export FAKE_LOG="$BATS_TEST_TMPDIR/log" PATH="$BATS_TEST_TMPDIR/bin:$PATH"
    : > "$FAKE_LOG"
    OUT="$BATS_TEST_TMPDIR/out"
}

@test "the package records a stamped candidate whose artifacts verify" {
    local commit
    commit="$(git -C "$SRC" rev-parse HEAD)"
    run "$PKG" --repo "$SRC" --commit "$commit" --version "$VERSION" --out "$OUT"
    [ "$status" -eq 0 ]
    python3 -I - "$OUT/manifest.json" "$commit" "$VERSION" <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))
assert m["version"] == sys.argv[3] and m["tag"] == "v" + sys.argv[3], m
assert m["source_commit"] == sys.argv[2] and m["packaging_commit"] != sys.argv[2]
assert set(m["images"]) == {"bioaf/bioaf-backend", "bioaf/bioaf-backend-init", "bioaf/bioaf-frontend", "bioaf/bioaf-cellxgene"}
assert all(i["platform"] == "linux/amd64" and len(i["sha256"]) == 64 for i in m["images"].values())
assert m["bundle"]["file"] == "source.bundle" and len(m["adapter"]["adapter.bash"]) == 64
PY
    for repo in bioaf-backend bioaf-backend-init bioaf-frontend bioaf-cellxgene; do
        python3 -I "$VERIFY" --dir "$OUT" image "bioaf/$repo" "v$VERSION"
    done
    python3 -I "$VERIFY" --dir "$OUT" bundle >/dev/null
    [ -f "$OUT/adapter.bash" ] && [ -f "$OUT/verify.py" ]
    # The bundle carries the stamped versions at the candidate tag.
    git clone -q "$OUT/source.bundle" "$BATS_TEST_TMPDIR/check" -b "v$VERSION" 2>/dev/null
    grep -qx "version = \"$VERSION\"" "$BATS_TEST_TMPDIR/check/backend/pyproject.toml"
    grep -q "\"version\": \"$VERSION\"" "$BATS_TEST_TMPDIR/check/frontend/package.json"
    grep -q "^uv lock" "$FAKE_LOG"
}

@test "builds target linux/amd64 with the release's targets and tags, and nothing is pushed" {
    run "$PKG" --repo "$SRC" --commit "$(git -C "$SRC" rev-parse HEAD)" --version "$VERSION" --out "$OUT"
    [ "$status" -eq 0 ]
    [ "$(grep -c '^docker build' "$FAKE_LOG")" -eq 4 ]
    [ "$(grep '^docker build' "$FAKE_LOG" | grep -vc -- '--platform linux/amd64')" -eq 0 ]
    grep -q -- "--target serving .*-t ghcr.io/bioaf/bioaf-backend:v$VERSION" "$FAKE_LOG"
    grep -q -- "--target maintenance .*-t ghcr.io/bioaf/bioaf-backend-init:v$VERSION" "$FAKE_LOG"
    [ "$(grep -c '^docker push' "$FAKE_LOG")" -eq 0 ]
    [ "$(git -C "$SRC" tag -l "v$VERSION" | wc -l | tr -d ' ')" -eq 0 ]
    [ "$(git -C "$SRC" worktree list | wc -l | tr -d ' ')" -eq 1 ]
    grep -q "^docker image rm ghcr.io/bioaf/bioaf-backend:v$VERSION" "$FAKE_LOG"
}

@test "an existing output directory, a released version form clash or a bad version is refused" {
    mkdir -p "$OUT"
    run "$PKG" --repo "$SRC" --commit HEAD --version "$VERSION" --out "$OUT"
    [ "$status" -ne 0 ]
    rmdir "$OUT"
    run "$PKG" --repo "$SRC" --commit HEAD --version "not-a-version" --out "$OUT"
    [ "$status" -ne 0 ]
    git -C "$SRC" tag "v$VERSION"
    run "$PKG" --repo "$SRC" --commit HEAD --version "$VERSION" --out "$OUT"
    [ "$status" -ne 0 ]
    [[ "$output" == *"exists"* ]]
    [ "$(grep -c '^docker build' "$FAKE_LOG")" -eq 0 ]
}

@test "a wrong-platform build is refused and leaves no tag behind" {
    FAKE_ARCH=arm64 run "$PKG" --repo "$SRC" --commit HEAD --version "$VERSION" --out "$OUT"
    [ "$status" -ne 0 ]
    [ "$(git -C "$SRC" tag -l "v$VERSION" | wc -l | tr -d ' ')" -eq 0 ]
}
