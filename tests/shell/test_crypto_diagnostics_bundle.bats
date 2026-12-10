#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# Delivering the cryptography diagnostics (dec-sec step 01). The collector is a fixed file set run with the host's
# own python3: scripts/security/crypto_diagnostics.py and scripts/docker_runtime.py in the same relative layout,
# standard library only. A release checkout carries both; an existing Installation that is not upgraded gets the
# same two files copied into a fresh directory outside its checkout, and container probes then also need the
# reviewed docker/image-inputs.json passed explicitly. The older checkout supplies nothing.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
BUNDLE_FILES="scripts/security/crypto_diagnostics.py scripts/docker_runtime.py"

setup() {
    TEST_DIR="$(mktemp -d)"
    STUBS="$TEST_DIR/bin"
    mkdir -p "$STUBS"
    ln -s "$(command -v python3)" "$STUBS/python3"
    printf '#!/bin/bash\ncase "$*" in\n  "info --format {{json .}}") echo "{\\"ServerVersion\\":\\"29.1.2\\",\\"Driver\\":\\"overlay2\\",\\"DriverStatus\\":[],\\"DockerRootDir\\":\\"/var/lib/docker\\"}" ;;\n  "version --format {{.Server.APIVersion}}") echo 1.52 ;;\n  "ps "*) : ;;\n  *) exit 1 ;;\nesac\n' > "$STUBS/docker"
    chmod +x "$STUBS/docker"
    # An older release's checkout: no shared Docker helper, no probe entry, no diagnostics.
    OLD="$TEST_DIR/old-checkout"
    mkdir -p "$OLD/scripts" "$OLD/docker" "$OLD/host-state"
    : > "$OLD/bioaf"
    printf '{"images": []}\n' > "$OLD/docker/image-inputs.json"
    printf '%s\n' '{"current": {"tag": "v2026.11.0", "backend": "sha256:1111111111111111111111111111111111111111111111111111111111111111", "frontend": "sha256:2222222222222222222222222222222222222222222222222222222222222222"}}' > "$OLD/host-state/deployments.json"
    # The bundle: exactly the fixed file set, copied into a fresh directory outside any checkout.
    BUNDLE="$TEST_DIR/bundle-$$"
    local f
    for f in $BUNDLE_FILES; do
        mkdir -p "$BUNDLE/$(dirname "$f")"
        cp "$REPO/$f" "$BUNDLE/$f"
    done
}

teardown() {
    rm -rf "$TEST_DIR"
}

bundle() {
    run env -i PATH="$STUBS" HOME="$TEST_DIR" python3 -I "$BUNDLE/scripts/security/crypto_diagnostics.py" "$@"
}

field() { printf '%s' "$output" | python3 -c "import json,sys; v=json.load(sys.stdin)
for k in sys.argv[1].split('.'):
    v=v[k] if not isinstance(v,list) else v[int(k)]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)" "$1"; }

@test "the fixed file set is tracked in the checkout and imports only the standard library and its helper" {
    local f
    for f in $BUNDLE_FILES; do
        git -C "$REPO" ls-files --error-unmatch "$f" >/dev/null
    done
    run python3 -I - "$REPO" $BUNDLE_FILES <<'PY'
import ast, sys
root, files = sys.argv[1], sys.argv[2:]
stdlib = set(sys.stdlib_module_names)
for rel in files:
    tree = ast.parse(open(f"{root}/{rel}").read())
    for node in ast.walk(tree):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
        for name in names:
            top = name.split(".")[0]
            if top not in stdlib and top != "__future__":
                print(f"{rel} imports {name}")
PY
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "the copied bundle inspects an older Installation it is not part of" {
    bundle --checkout "$OLD"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field installation.deployment.tag)" = v2026.11.0 ]
    [ "$(field docker.image_store)" = classic ]
    [ "$(field collector.files.0.sha256)" = "$(shasum -a 256 "$REPO/scripts/security/crypto_diagnostics.py" | cut -d' ' -f1)" ]
    [ "$(field collector.files.1.sha256)" = "$(shasum -a 256 "$REPO/scripts/docker_runtime.py" | cut -d' ' -f1)" ]
    [ ! -e "$OLD/scripts/docker_runtime.py" ]
}

@test "container probes from the bundle need the reviewed metadata passed explicitly, never the old checkout's" {
    bundle --checkout "$OLD" --tls-target example.org:443 --client container
    [ "$status" -eq 1 ]
    [ "$(field observations.0.error)" = probe_metadata_missing ]
    bundle --checkout "$OLD" --tls-target example.org:443 --client container --image-metadata "$OLD/docker/image-inputs.json"
    [ "$(field observations.0.error)" = probe_metadata_missing ]
    bundle --checkout "$OLD" --tls-target example.org:443 --client container --image-metadata "$REPO/docker/image-inputs.json"
    [ "$status" -eq 1 ]
    [ "$(field observations.0.error)" = probe_image_missing ]
    [ "$(field observations.0.client.approved_index_digest)" = sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 ]
}

@test "approved metadata whose digests do not agree with its own pin is refused" {
    python3 -c 'import json,sys; d=json.load(open(sys.argv[1]))
for e in d["images"]:
    if e["name"]=="tls-probe-client": e["identities"]["local_ids"][0]["id"]="sha256:"+"0"*64
json.dump(d,open(sys.argv[2],"w"))' "$REPO/docker/image-inputs.json" "$TEST_DIR/tampered.json"
    bundle --tls-target example.org:443 --client container --image-metadata "$TEST_DIR/tampered.json"
    [ "$status" -eq 1 ]
    [ "$(field observations.0.error)" = probe_metadata_invalid ]
}

@test "a bundle missing its shared helper reports the Docker store as unknown rather than guessing" {
    rm "$BUNDLE/scripts/docker_runtime.py"
    bundle --checkout "$OLD"
    [ "$status" -eq 1 ]
    [[ "$(field errors)" == *docker_runtime_helper_missing* ]]
    [ "$(field docker.image_store)" = unknown ]
}

@test "removing the bundle leaves the Installation exactly as it was" {
    local before after
    before="$(cd "$OLD" && find . -type f -exec shasum -a 256 {} + | sort)"
    bundle --checkout "$OLD"
    bundle --checkout "$OLD"
    rm -rf "$BUNDLE"
    after="$(cd "$OLD" && find . -type f -exec shasum -a 256 {} + | sort)"
    [ "$before" = "$after" ]
}
