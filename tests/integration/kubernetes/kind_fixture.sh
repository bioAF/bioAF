#!/usr/bin/env bash
# The EKS workload log collector and the head-pod trust boundary in a disposable kind cluster (plan step 12,
# Kubernetes fixture). One control plane and one worker, Kubernetes v1.36 (the AWS compute module's default
# minor). kind, kubectl and the node image are pinned by version and checksum or digest; the collector and test
# workload images are pulled onto the worker by digest before the checks. The shipped manifest builders, namespace owner and reconciliation entry point
# run unchanged against the cluster; only the fixture identity, the test workload and the collector's output
# destination (a local file instead of CloudWatch Logs) are substituted. Needs Docker.
#
#   tests/integration/kubernetes/kind_fixture.sh [EVIDENCE_DIR]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
CACHE="${BIOAF_FIXTURE_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/bioaf-fixtures}"
EVIDENCE="${1:-}"
PYTHON="${BIOAF_FIXTURE_PYTHON:-$REPO/backend/.venv/bin/python}"

KIND_VERSION="v0.33.0"
KUBECTL_VERSION="v1.36.4"
NODE_IMAGE="kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed"
# The collector image by digest, from its one definition (backend/app/log_collector.json).
COLLECTOR_IMAGE="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["image"])' "$REPO/backend/app/log_collector.json")"
WORKLOAD_IMAGE="busybox@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028"  # busybox:1.37
declare -A KIND_SHA256=(
    [darwin-arm64]=0c8c7dbe5e23594a198b786c4bc13dacc101fa6196b0cb0b23a1ca44e61f4b4f
    [linux-amd64]=aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
)
declare -A KUBECTL_SHA256=(
    [darwin-arm64]=c9e4f713d6fee0043a3d835cca13077cda2bc0973840eb9779360df0b5bdfc69
    [linux-amd64]=8b8f088da2dab964f853b38464033b1be15ede2839eca751482357c45abdd05a
)

command -v docker >/dev/null || { echo "docker is required" >&2; exit 1; }
os="$(uname -s | tr '[:upper:]' '[:lower:]')"
arch="$(uname -m)"; case "$arch" in x86_64) arch=amd64 ;; aarch64) arch=arm64 ;; esac
platform="$os-$arch"
[ -n "${KIND_SHA256[$platform]:-}" ] || { echo "no pinned kind for $platform" >&2; exit 1; }
sha() { if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }
fetch() {  # fetch URL FILE SHA256
    if [ ! -f "$2" ] || [ "$(sha "$2")" != "$3" ]; then curl -fsSL --max-time 300 -o "$2.part" "$1" && mv "$2.part" "$2"; fi
    [ "$(sha "$2")" = "$3" ] || { echo "checksum mismatch for $1" >&2; exit 1; }
    chmod +x "$2"
}
mkdir -p "$CACHE"
KIND="$CACHE/kind-$KIND_VERSION-$platform"
KUBECTL="$CACHE/kubectl-$KUBECTL_VERSION-$platform"
fetch "https://github.com/kubernetes-sigs/kind/releases/download/$KIND_VERSION/kind-$platform" "$KIND" "${KIND_SHA256[$platform]}"
fetch "https://dl.k8s.io/release/$KUBECTL_VERSION/bin/${os}/${arch}/kubectl" "$KUBECTL" "${KUBECTL_SHA256[$platform]}"

name="bioaf-fixture-$$"
work="$(mktemp -d "${TMPDIR:-/tmp}/bioaf-kind-fixture.XXXXXX")"
export KUBECONFIG="$work/kubeconfig"
remove_cluster() {  # fails when the cluster or its node containers survive the delete
    "$KIND" delete cluster --name "$name" >/dev/null 2>&1 || true
    if "$KIND" get clusters 2>/dev/null | grep -qx "$name" || [ -n "$(docker ps -aq --filter "label=io.x-k8s.kind.cluster=$name")" ]; then
        echo "the fixture cluster $name was not removed" >&2
        return 1
    fi
}
cleanup() {
    status=$?
    remove_cluster || status=1
    rm -rf "$work"
    exit "$status"
}
trap cleanup EXIT

# The export filter against the head-identity corpus (review round 4, finding 7): the pinned collector with synthetic
# metadata, no network and stdout only, before any cluster exists.
docker pull -q "$COLLECTOR_IMAGE" >/dev/null
identity_status=0
"$PYTHON" "$HERE/workload_identity.py" "$COLLECTOR_IMAGE" > "$work/identity.json" || identity_status=$?
cat "$work/identity.json"
if [ -n "$EVIDENCE" ]; then mkdir -p "$EVIDENCE"; cp "$work/identity.json" "$EVIDENCE/workload-identity.json"; fi
[ "$identity_status" -eq 0 ] || { echo "the workload filter exported an incomplete or ambiguous identity" >&2; exit 1; }

cat > "$work/kind.yaml" <<YAML
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
  - role: worker
    kubeadmConfigPatches:
      - |
        kind: JoinConfiguration
        nodeRegistration:
          kubeletExtraArgs:
            container-log-max-size: "64Ki"
            container-log-max-files: "3"
YAML
"$KIND" create cluster --name "$name" --image "$NODE_IMAGE" --config "$work/kind.yaml" --kubeconfig "$KUBECONFIG" --wait 120s >/dev/null
context="$("$KUBECTL" config current-context)"
[ "$context" = "kind-$name" ] || { echo "unexpected context $context" >&2; exit 1; }
server="$("$KUBECTL" config view --minify -o jsonpath='{.clusters[0].cluster.server}')"
case "$server" in https://127.0.0.1:*) ;; *) echo "unexpected API endpoint $server" >&2; exit 1 ;; esac
# The nodes pull the collector and workload images by their pinned digests (preparation traffic only). Loading a
# digest-only image archive into kind leaves an unnamed image entry that containerd then refuses to run.
for image in "$COLLECTOR_IMAGE" "$WORKLOAD_IMAGE"; do
    docker exec "$name-worker" crictl pull "$image" >/dev/null
done

# The backend's launcher identity: on EKS its access entry carries the launcher group and the cluster admin access
# policy; here the group is bound to cluster-admin, and the checks impersonate a role-session user in it.
"$KUBECTL" create clusterrolebinding bioaf-launchers --clusterrole=cluster-admin --group=bioaf:launchers >/dev/null

status=0
# The app code runs as a throwaway process: a fresh keyring and no installation metrics.
fixture_key="$("$PYTHON" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
BIOAF_ENCRYPTION_KEYS="$fixture_key" BIOAF_INSTALL_METRICS_DISABLED=1 \
BIOAF_COMPUTE_MODE=kubernetes KUBECTL="$KUBECTL" FIXTURE_CLUSTER="$name" WORKLOAD_IMAGE="$WORKLOAD_IMAGE" \
READBACK_FILE="$work/readback.json" \
    "$PYTHON" "$HERE/kind_checks.py" > "$work/result.json" || status=$?
cat "$work/result.json"
if [ -n "$EVIDENCE" ]; then mkdir -p "$EVIDENCE"; cp "$work/result.json" "$EVIDENCE/kind.json"; fi
[ "$status" -eq 0 ] || { echo "kind fixture failed" >&2; exit 1; }

# The reader, once the Jobs, their pods, the collector and the whole cluster are gone. Its kubeconfig still names
# the deleted cluster's endpoint (kind removes its own entry), as a backend's configuration would.
cp "$KUBECONFIG" "$work/kubeconfig.deleted"
remove_cluster || exit 1
KUBECONFIG="$work/kubeconfig.deleted" BIOAF_ENCRYPTION_KEYS="$fixture_key" BIOAF_INSTALL_METRICS_DISABLED=1 \
BIOAF_COMPUTE_MODE=kubernetes KUBECTL="$KUBECTL" FIXTURE_CLUSTER="$name" WORKLOAD_IMAGE="$WORKLOAD_IMAGE" \
    "$PYTHON" "$HERE/kind_checks.py" readback "$work/readback.json" > "$work/readback-result.json" || status=$?
cat "$work/readback-result.json"
if [ -n "$EVIDENCE" ]; then cp "$work/readback-result.json" "$EVIDENCE/kind-readback.json"; fi
[ "$status" -eq 0 ] || { echo "kind read-back after cluster deletion failed" >&2; exit 1; }
echo "kind fixture passed (kind $KIND_VERSION, Kubernetes $KUBECTL_VERSION)"
