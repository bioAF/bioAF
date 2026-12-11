#!/usr/bin/env bash
# Build the private S7 candidate package (dec-sec step 05). Test-only; nothing is pushed or published.
#
#   tests/integration/candidate_delivery/package.sh --commit <sha> --version <YYYY.M.N> --out <new dir> [--repo <dir>]
#
# From one immutable commit:
#   1. a temporary worktree gets the release's own version stamping (backend/pyproject.toml, frontend/package.json,
#      `uv lock`), committed locally as the packaging commit and tagged v<version> (a local tag only);
#   2. the four release images are built for linux/amd64 from that worktree, tagged ghcr.io/bioaf/<image>:v<version>
#      exactly as the release names them (backend serving and maintenance targets, frontend, cellxgene);
#   3. each is saved to <out>/images/<image>.tar and its platform and layers recorded; the tag is bundled into
#      <out>/source.bundle; adapter.bash and verify.py are copied beside them;
#   4. <out>/manifest.json records the source and packaging commits, version, archive SHA-256s, platforms, layers, the
#      bundle checksum and the adapter files' checksums.
# The local tag, the worktree and the local image tags are removed on every exit, so nothing can be pushed by accident
# and the staged archives are the only copy. Refuses an existing output directory, a malformed version or a version
# whose tag already exists. Use a version no release will take, such as <year>.<month>.9001.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
repo="$(git -C "$HERE" rev-parse --show-toplevel)"
commit="" version="" out=""
while [ $# -gt 0 ]; do
    case "$1" in
        --repo) repo="$2"; shift 2 ;;
        --commit) commit="$2"; shift 2 ;;
        --version) version="$2"; shift 2 ;;
        --out) out="$2"; shift 2 ;;
        *) echo "package: unknown argument $1" >&2; exit 2 ;;
    esac
done
fail() { echo "package: $*" >&2; exit 1; }
[ -n "$commit" ] && [ -n "$version" ] && [ -n "$out" ] || fail "--commit, --version and --out are required"
[[ "$version" =~ ^[0-9]{4}\.[0-9]{1,2}\.[0-9]+$ ]] || fail "version must be YYYY.M.N: $version"
[ ! -e "$out" ] || fail "$out already exists"
tag="v$version"
git -C "$repo" rev-parse -q --verify "refs/tags/$tag" >/dev/null && fail "tag $tag already exists"
source_commit="$(git -C "$repo" rev-parse --verify "$commit^{commit}")" || fail "unknown commit $commit"

work="$(mktemp -d "${TMPDIR:-/tmp}/bioaf-candidate.XXXXXX")"
images=(
    "bioaf/bioaf-backend|backend|docker/Dockerfile.backend|serving"
    "bioaf/bioaf-backend-init|backend|docker/Dockerfile.backend|maintenance"
    "bioaf/bioaf-frontend|frontend|docker/Dockerfile.frontend|"
    "bioaf/bioaf-cellxgene|backend/app/services/cellxgene_recipe|docker/Dockerfile.cellxgene|"
)
cleanup() {
    local status=$?
    for spec in "${images[@]}"; do
        docker image rm "ghcr.io/${spec%%|*}:$tag" >/dev/null 2>&1 || true
    done
    git -C "$repo" tag -d "$tag" >/dev/null 2>&1 || true
    git -C "$repo" worktree remove --force "$work/src" >/dev/null 2>&1 || true
    rm -rf "$work"
    if [ "$status" -ne 0 ]; then
        rm -rf "$out"
        echo "package: failed; no package was written" >&2
    fi
    return "$status"
}
trap cleanup EXIT

git -C "$repo" worktree add -q --detach "$work/src" "$source_commit"
src="$work/src"
# The release's version stamping (release.yml "Update version in source files" and "Refresh the lock").
sed -i.bak -E 's/^(version = ")[^"]*(")/\1'"$version"'\2/' "$src/backend/pyproject.toml" && rm -f "$src/backend/pyproject.toml.bak"
python3 -I - "$src/frontend/package.json" "$version" <<'PY'
import json, sys
path, version = sys.argv[1], sys.argv[2]
data = json.load(open(path))
data["version"] = version
open(path, "w").write(json.dumps(data, indent=2) + "\n")
PY
(cd "$src/backend" && uv lock >/dev/null && uv lock --check >/dev/null)
git -C "$src" add backend/pyproject.toml backend/uv.lock frontend/package.json
git -C "$src" -c user.name="bioAF test candidate" -c user.email="test-candidate@bioaf.invalid" -c commit.gpgsign=false \
    commit -q --allow-empty -m "test-only: candidate $version packaging (never push)"
packaging_commit="$(git -C "$src" rev-parse HEAD)"
git -C "$repo" tag "$tag" "$packaging_commit"

mkdir -p "$out/images"
git -C "$repo" bundle create -q "$out/source.bundle" "$tag"
refresh="candidate-$version"
for spec in "${images[@]}"; do
    IFS='|' read -r image context dockerfile target <<< "$spec"
    ref="ghcr.io/$image:$tag"
    args=(build --platform linux/amd64)
    [ -n "$target" ] && args+=(--target "$target")
    args+=(-f "$src/$dockerfile" --build-arg "SECURITY_REFRESH=$refresh")
    [ "$image" = bioaf/bioaf-frontend ] && args+=(--build-arg NEXT_PUBLIC_API_URL=)
    args+=(-t "$ref" "$src/$context")
    docker "${args[@]}"
    docker save -o "$out/images/${image#bioaf/}.tar" "$ref"
    docker image inspect --format '{{json .RootFS.Layers}}' "$ref" > "$work/${image#bioaf/}.layers"
done
cp "$HERE/adapter.bash" "$HERE/verify.py" "$out/"

python3 -I - "$out" "$work" "$version" "$source_commit" "$packaging_commit" <<'PY'
import hashlib, io, json, os, sys, tarfile
out, work, version, source, packaging = sys.argv[1:6]
def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()
manifest = {"version": version, "tag": "v" + version, "source_commit": source, "packaging_commit": packaging,
            "images": {}, "bundle": {"file": "source.bundle", "sha256": sha(f"{out}/source.bundle")},
            "adapter": {name: sha(f"{out}/{name}") for name in ("adapter.bash", "verify.py")}}
for name in ("bioaf-backend", "bioaf-backend-init", "bioaf-frontend", "bioaf-cellxgene"):
    archive = f"{out}/images/{name}.tar"
    with tarfile.open(archive) as tar:
        saved = json.load(tar.extractfile("manifest.json"))[0]
        config = json.load(tar.extractfile(saved["Config"]))
    platform = f"{config.get('os')}/{config.get('architecture')}"
    if platform != "linux/amd64":
        sys.exit(f"package: {name} was built for {platform}, not linux/amd64")
    layers = json.load(open(f"{work}/{name}.layers"))
    if layers != config["rootfs"]["diff_ids"]:
        sys.exit(f"package: {name}'s saved layers differ from the built image")
    manifest["images"]["bioaf/" + name] = {"archive": f"images/{name}.tar", "sha256": sha(archive),
        "platform": platform, "reference": f"ghcr.io/bioaf/{name}:v{version}", "diff_ids": layers}
json.dump(manifest, open(f"{out}/manifest.json", "w"), indent=2)
PY
for spec in "${images[@]}"; do
    python3 -I "$HERE/verify.py" --dir "$out" image "${spec%%|*}" "$tag"
done
echo "candidate $tag packaged in $out (source $source_commit, packaging $packaging_commit)"
