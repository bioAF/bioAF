#!/usr/bin/env bats
# shellcheck disable=SC2016  # the bash -c scripts expand their own positional arguments
# Test-only S7 candidate delivery (dec-sec step 05; tests/integration/candidate_delivery/).
#
# A released ./bioaf finds releases on GitHub and images on ghcr.io, and has no test channel. inject.sh commits one
# guarded hook into a baseline checkout, before its command dispatch; with BIOAF_TEST_ARTIFACT_SOURCE naming a staged
# directory, the hook sources adapter.bash, which replaces exactly release discovery, image availability, the candidate
# image pull (a verified docker load) and the Git fetch source (a verified bundle). Without the variable the baseline
# behaves as released. These tests patch the real v2026.12.25 and v2026.12.26 ./bioaf in throwaway repositories and use
# a fake docker; real git fetches from a real bundle.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
CD="$REPO/tests/integration/candidate_delivery"
VERSION=2026.12.9001

git_env() {
    export GIT_CONFIG_NOSYSTEM=1 HOME="$BATS_TEST_TMPDIR/home" GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid \
        GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
    mkdir -p "$HOME"
}

# baseline <tag>: a throwaway checkout holding that release's ./bioaf and installer/ at one commit.
baseline() {
    local dir="$BATS_TEST_TMPDIR/install-$1"
    mkdir -p "$dir"
    git -C "$dir" init -q -b main
    git -C "$REPO" archive "$1" bioaf installer | tar -x -C "$dir"
    git -C "$dir" add -A && git -C "$dir" commit -qm "release $1"
    git -C "$dir" remote add origin https://github.com/bioAF/bioAF.git
    echo "$dir"
}

stage() {
    local staged="$BATS_TEST_TMPDIR/staged"
    mkdir -p "$staged/images"
    cp "$CD/adapter.bash" "$CD/verify.py" "$staged/"
    python3 -I - "$staged" "$VERSION" <<'PY'
import hashlib, io, json, sys, tarfile
staged, version = sys.argv[1], sys.argv[2]
manifest = {"version": version, "tag": "v" + version, "images": {}}
for repo in ("bioaf/bioaf-backend", "bioaf/bioaf-backend-init", "bioaf/bioaf-frontend", "bioaf/bioaf-cellxgene"):
    layers = [b"l1-" + repo.encode(), b"l2"]
    diff_ids = ["sha256:" + hashlib.sha256(x).hexdigest() for x in layers]
    config = json.dumps({"architecture": "amd64", "os": "linux", "rootfs": {"type": "layers", "diff_ids": diff_ids}}).encode()
    name = "blobs/sha256/" + hashlib.sha256(config).hexdigest()
    ref = f"ghcr.io/{repo}:v{version}"
    path = f"{staged}/images/{repo.split('/')[1]}.tar"
    with tarfile.open(path, "w") as tar:
        for n, data in ((name, config), ("manifest.json", json.dumps([{"Config": name, "RepoTags": [ref]}]).encode())):
            info = tarfile.TarInfo(n); info.size = len(data); tar.addfile(info, io.BytesIO(data))
    manifest["images"][repo] = {"archive": f"images/{repo.split('/')[1]}.tar", "platform": "linux/amd64",
        "reference": ref, "diff_ids": diff_ids, "sha256": hashlib.sha256(open(path, "rb").read()).hexdigest()}
json.dump(manifest, open(f"{staged}/manifest.json", "w"))
PY
    add_bundle "$staged" >/dev/null
    echo "$staged"
}

# add_bundle <staged>: a verified Git bundle holding the candidate tag (package.sh always writes one); prints its source.
add_bundle() {
    local staged="$1" src="$BATS_TEST_TMPDIR/bundle-src-$RANDOM"
    git init -q -b main "$src"
    echo candidate > "$src/CANDIDATE"
    git -C "$src" add CANDIDATE && git -C "$src" commit -qm candidate && git -C "$src" tag "v$VERSION"
    git -C "$src" bundle create -q "$staged/source.bundle" "v$VERSION"
    python3 -I -c 'import hashlib,json,sys; p=sys.argv[1]; m=json.load(open(p+"/manifest.json")); m["bundle"]={"file":"source.bundle","sha256":hashlib.sha256(open(p+"/source.bundle","rb").read()).hexdigest()}; json.dump(m,open(p+"/manifest.json","w"))' "$staged"
    echo "$src"
}

# load_bioaf <checkout>: source that checkout's ./bioaf with the staged candidate, keeping its error output.
load_bioaf() {
    run env PATH="$BATS_TEST_TMPDIR/bin:$PATH" bash -c 'cd "$1" && source ./bioaf >/dev/null && echo loaded' _ "$1"
}

# A fake docker: `load` records the archive it was given; `image inspect` answers from the staged manifest's record
# unless FAKE_WRONG_LAYERS is set; everything else is logged.
fake_docker() {
    mkdir -p "$BATS_TEST_TMPDIR/bin"
    cat > "$BATS_TEST_TMPDIR/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
if [ "$1" = load ]; then exit 0; fi
if [ "$1 $2" = "image inspect" ]; then
    python3 -I - "$STAGED" "${@: -1}" "${FAKE_WRONG_LAYERS:-}" <<'PY'
import json, sys
staged, ref, wrong = sys.argv[1:4]
repo = ref.split(":")[0].removeprefix("ghcr.io/")
rec = json.load(open(staged + "/manifest.json"))["images"][repo]
layers = rec["diff_ids"][:1] if wrong else rec["diff_ids"]
print(json.dumps([{"Os": "linux", "Architecture": "amd64", "RootFS": {"Layers": layers}}]))
PY
    exit $?
fi
exit 0
SH
    chmod +x "$BATS_TEST_TMPDIR/bin/docker"
    export FAKE_LOG="$BATS_TEST_TMPDIR/docker.log"
    : > "$FAKE_LOG"
}

# in_bioaf <checkout> <script>: source that checkout's ./bioaf (dispatch skipped) and run the script.
in_bioaf() {
    local dir="$1" script="$2"
    shift 2
    run env PATH="$BATS_TEST_TMPDIR/bin:$PATH" bash -c 'cd "$1" && source ./bioaf >/dev/null 2>&1 || exit 97; shift; eval "$1"' \
        _ "$dir" "$script" "$@"
}

setup() {
    git_env
}

@test "inject commits one guarded hook before the dispatch of each source release" {
    local tag dir
    for tag in v2026.12.25 v2026.12.26; do
        dir="$(baseline "$tag")"
        run "$CD/inject.sh" "$dir"
        [ "$status" -eq 0 ]
        [[ "$output" == *"diff sha256 "* ]]
        [ "$(grep -c 'BIOAF_TEST_ARTIFACT_SOURCE' "$dir/bioaf")" -ge 1 ]
        [ "$(grep -n 'bioaf-test-artifact-source' "$dir/bioaf" | head -1 | cut -d: -f1)" -lt \
            "$(grep -nxF 'if [ "${BASH_SOURCE[0]}" != "${0}" ]; then' "$dir/bioaf" | cut -d: -f1)" ]
        [ -z "$(git -C "$dir" status --porcelain)" ]
        [ "$(git -C "$dir" rev-list --count HEAD)" -eq 2 ]
        [ -x "$dir/bioaf" ]
        [ "$(git -C "$dir" diff --stat HEAD~1 HEAD -- . ':!bioaf' | wc -l | tr -d ' ')" -eq 0 ]
    done
}

@test "inject refuses a checkout without exactly one dispatch anchor, or one already patched" {
    local dir
    dir="$(baseline v2026.12.26)"
    "$CD/inject.sh" "$dir" >/dev/null
    run "$CD/inject.sh" "$dir"
    [ "$status" -ne 0 ]
    [[ "$output" == *"already"* ]]
    dir="$(baseline v2026.12.25)"
    sed -i.bak '/^if \[ "\${BASH_SOURCE\[0\]}" != "\${0}" \]; then$/d' "$dir/bioaf" && rm "$dir/bioaf.bak"
    git -C "$dir" commit -qam "no anchor"
    run "$CD/inject.sh" "$dir"
    [ "$status" -ne 0 ]
    [[ "$output" == *"anchor"* ]]
    [ "$(git -C "$dir" rev-list --count HEAD)" -eq 2 ]
}

@test "without the variable the patched baseline keeps its own delivery functions" {
    local dir before after
    dir="$(baseline v2026.12.26)"
    before="$(cd "$dir" && bash -c 'source ./bioaf >/dev/null 2>&1; declare -f verify_image_available get_latest_github_version; echo "$DC_PULL"')"
    "$CD/inject.sh" "$dir" >/dev/null
    after="$(cd "$dir" && env -u BIOAF_TEST_ARTIFACT_SOURCE bash -c 'source ./bioaf >/dev/null 2>&1; declare -f verify_image_available get_latest_github_version; echo "$DC_PULL"')"
    [ "$before" = "$after" ]
}

@test "with a staged candidate, discovery and image availability come from the verified artifacts" {
    local dir staged
    dir="$(baseline v2026.12.25)"; "$CD/inject.sh" "$dir" >/dev/null
    staged="$(stage)"; fake_docker
    STAGED="$staged" BIOAF_TEST_ARTIFACT_SOURCE="$staged" in_bioaf "$dir" \
        'get_latest_github_version; verify_release_images "$(get_latest_github_version)"; echo "verify=$?"'
    [ "$status" -eq 0 ]
    [[ "$output" == *"$VERSION"* ]]
    [[ "$output" == *"verify=0"* ]]
}

@test "a missing candidate archive reports unpublished images and a corrupt one a failed check" {
    local dir staged
    dir="$(baseline v2026.12.26)"; "$CD/inject.sh" "$dir" >/dev/null
    staged="$(stage)"; fake_docker
    rm "$staged/images/bioaf-frontend.tar"
    BIOAF_TEST_ARTIFACT_SOURCE="$staged" in_bioaf "$dir" 'rc=0; verify_release_images '"$VERSION"' || rc=$?; echo "verify=$rc"'
    [[ "$output" == *"verify=1"* ]]
    [[ "$output" == *"ghcr.io/bioaf/bioaf-frontend:v$VERSION"* ]]
    staged="$(stage)"
    printf 'x' >> "$staged/images/bioaf-backend.tar"
    BIOAF_TEST_ARTIFACT_SOURCE="$staged" in_bioaf "$dir" 'rc=0; verify_release_images '"$VERSION"' || rc=$?; echo "verify=$rc"'
    [[ "$output" == *"verify=2"* ]]
}

@test "the candidate pull loads each verified archive and checks the loaded image" {
    local dir staged
    dir="$(baseline v2026.12.26)"; "$CD/inject.sh" "$dir" >/dev/null
    staged="$(stage)"; fake_docker
    STAGED="$staged" BIOAF_TEST_ARTIFACT_SOURCE="$staged" in_bioaf "$dir" \
        'BIOAF_IMAGE_TAG=v'"$VERSION"' $DC_PULL backend frontend backend-init; echo "pull=$?"'
    [[ "$output" == *"pull=0"* ]]
    grep -q "^load -i $staged/images/bioaf-backend.tar" "$FAKE_LOG"
    grep -q "^load -i $staged/images/bioaf-backend-init.tar" "$FAKE_LOG"
    grep -q "^load -i $staged/images/bioaf-frontend.tar" "$FAKE_LOG"
    [ "$(grep -c "compose" "$FAKE_LOG")" -eq 0 ]
    STAGED="$staged" FAKE_WRONG_LAYERS=1 BIOAF_TEST_ARTIFACT_SOURCE="$staged" in_bioaf "$dir" \
        'rc=0; BIOAF_IMAGE_TAG=v'"$VERSION"' $DC_PULL backend || rc=$?; echo "pull=$rc"'
    [[ "$output" != *"pull=0"* ]]
}

@test "a pull for any other tag still uses the release's own registry pull" {
    local dir staged
    dir="$(baseline v2026.12.26)"; "$CD/inject.sh" "$dir" >/dev/null
    staged="$(stage)"; fake_docker
    STAGED="$staged" BIOAF_TEST_ARTIFACT_SOURCE="$staged" in_bioaf "$dir" \
        'BIOAF_IMAGE_TAG=v2026.12.26 $DC_PULL backend; echo "pull=$?"'
    [[ "$output" == *"pull=0"* ]]
    grep -q "compose .* pull backend" "$FAKE_LOG"
    [ "$(grep -c "^load" "$FAKE_LOG")" -eq 0 ]
}

@test "the release's own git fetch gets the candidate tag from the verified bundle" {
    local dir staged src
    dir="$(baseline v2026.12.26)"; "$CD/inject.sh" "$dir" >/dev/null
    staged="$(stage)"
    src="$(add_bundle "$staged")"
    BIOAF_TEST_ARTIFACT_SOURCE="$staged" in_bioaf "$dir" \
        'git -C "$SCRIPT_DIR" fetch --tags --force && git -C "$SCRIPT_DIR" rev-parse "v'"$VERSION"'"'
    [ "$status" -eq 0 ]
    [ "$(git -C "$dir" rev-parse "v$VERSION")" = "$(git -C "$src" rev-parse "v$VERSION")" ]
}

@test "a bundle that fails its check stops ./bioaf before any update can start" {
    local dir staged
    dir="$(baseline v2026.12.26)"; "$CD/inject.sh" "$dir" >/dev/null
    staged="$(stage)"
    printf 'x' >> "$staged/source.bundle"
    BIOAF_TEST_ARTIFACT_SOURCE="$staged" load_bioaf "$dir"
    [ "$status" -ne 0 ]
    [[ "$output" != *"loaded"* ]]
    [[ "$output" == *"bundle"* ]]
}

@test "a candidate without a bundle record, without an origin or with Git config already in the environment stops" {
    local dir staged
    dir="$(baseline v2026.12.26)"; "$CD/inject.sh" "$dir" >/dev/null
    staged="$(stage)"
    python3 -I -c 'import json,sys; p=sys.argv[1]+"/manifest.json"; m=json.load(open(p)); del m["bundle"]; json.dump(m,open(p,"w"))' "$staged"
    BIOAF_TEST_ARTIFACT_SOURCE="$staged" load_bioaf "$dir"
    [ "$status" -ne 0 ] && [[ "$output" != *"loaded"* ]]
    staged="$(stage)"
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.pager GIT_CONFIG_VALUE_0=cat BIOAF_TEST_ARTIFACT_SOURCE="$staged" load_bioaf "$dir"
    [ "$status" -ne 0 ] && [[ "$output" != *"loaded"* ]]
    git -C "$dir" remote remove origin
    BIOAF_TEST_ARTIFACT_SOURCE="$staged" load_bioaf "$dir"
    [ "$status" -ne 0 ] && [[ "$output" != *"loaded"* ]]
}

@test "remove deletes the local tag and the staged directory and reports what it removed" {
    local dir staged
    dir="$(baseline v2026.12.26)"
    staged="$(stage)"
    git -C "$dir" tag "v$VERSION"
    run "$CD/remove.sh" --checkout "$dir" --staged "$staged" --version "$VERSION"
    [ "$status" -eq 0 ]
    [[ "$output" == *"removed tag v$VERSION"* ]] && [[ "$output" == *"removed $staged"* ]]
    [ ! -e "$staged" ]
    run git -C "$dir" rev-parse -q --verify "refs/tags/v$VERSION"
    [ "$status" -ne 0 ]
}
