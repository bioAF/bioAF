#!/usr/bin/env bash
# The Work Node Packer templates' provisioning, run on Ubuntu 26.04 (dec-sec step 03).
#
# Each template's shell provisioner lines (PACKER_VM_TEMPLATE for GCE, PACKER_VM_TEMPLATE_AWS for EC2) are read from
# backend/app/services/environment_build_service.py and run in order, as root with sudo, in a fresh linux/amd64
# container from the pinned ubuntu:26.04 image (tests/shell/fixtures/crypto/images/ubuntu-26.04.ref). The container
# first gets what the cloud image already has and the container lacks (sudo, curl, wget, lsb-release,
# software-properties-common, ca-certificates) and a systemctl stand-in that records calls, since there is no systemd.
# The environment.yml step uses a shipped environment instead of the bucket download (GCE) / file provisioner (AWS).
#
# Then it checks: the distribution OpenSSH offers and prefers mlkem768x25519-sha256; gcsfuse (GCE) or the AWS CLI
# (EC2) runs; the conda environment exists and its representative packages import; /etc/bioaf, /outputs, /scratch.
#
# This is not the cloud image or a Packer build: it proves the template's commands and the scientific environment
# on the release's packages. Needs Docker and network access (Ubuntu, Google and conda-forge repositories). A large
# environment under amd64 emulation can take an hour. Containers are this run's, labeled, and removed at the end.
#
#   tests/integration/worknode_image_provisioning.sh [gce|aws|both] [environment.yml] [import ...]
set -euo pipefail

TARGET="${1:-both}"
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
ENV_FILE="${2:-$REPO/scripts/environments/bioaf-scrna.yml}"
shift 2 2>/dev/null || shift $#
IMPORTS="${*:-scanpy anndata scvi leidenalg scvelo celltypist harmonypy matplotlib pandas numpy scipy sklearn umap h5py zarr loompy}"

# shellcheck source-path=SCRIPTDIR source=../shell/crypto_fixture.bash
source "$REPO/tests/shell/crypto_fixture.bash"
# shellcheck disable=SC2034  # read by crypto_fixture.bash
CRYPTO_IMAGES_DIR="$REPO/tests/shell/fixtures/crypto/images"
crypto_fixture_begin
# A run whose cleanup cannot be verified fails, whatever its checks found.
finish() {
    local status=$?
    if ! crypto_fixture_end; then
        echo "CLEANUP FAILED for run $CRYPTO_RUN_ID" >&2
        status=1
    fi
    exit "$status"
}
trap finish EXIT
crypto_require_images ubuntu-26.04

ENV_NAME="$(sed -n 's/^name:[[:space:]]*//p' "$ENV_FILE" | head -1)"
[ -n "$ENV_NAME" ] || { echo "environment file has no name" >&2; exit 2; }
cp "$ENV_FILE" "$CRYPTO_WORK/environment.yml"

# provisioning <template constant> <dir>: each shell provisioner's inline lines as <dir>/NN.sh, comments dropped.
# Packer writes each inline block to one script and runs it with /bin/sh -e; so does this.
provisioning() {
    python3 -I - "$REPO/backend/app/services/environment_build_service.py" "$1" "$2" <<'PY'
import ast, json, os, re, sys
source, name, out = sys.argv[1], sys.argv[2], sys.argv[3]
tree = ast.parse(open(source).read())
template = next(ast.literal_eval(n.value) for n in tree.body
                if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == name for t in n.targets))
os.makedirs(out, exist_ok=True)
blocks = re.findall(r'provisioner "shell" \{\s*inline = \[(.*?)\n    \]', template, re.S)
for number, block in enumerate(blocks, 1):
    lines = [json.loads(l.strip().rstrip(",")) for l in block.splitlines() if l.strip().startswith('"')]
    with open(os.path.join(out, f"{number:02d}.sh"), "w") as f:
        f.write("\n".join(lines) + "\n")
print(len(blocks))
PY
}

run_template() {
    local which="$1" constant
    case "$which" in
        gce) constant=PACKER_VM_TEMPLATE ;;
        aws) constant=PACKER_VM_TEMPLATE_AWS ;;
    esac
    local dir="$CRYPTO_WORK/provision-$which" count
    count="$(provisioning "$constant" "$dir")"
    # The bucket download (GCE) and the file provisioner (EC2) both leave environment.yml at /tmp.
    sed -i.bak "s#^__DOWNLOAD_ENV_YML__\$#cp /work/environment.yml /tmp/environment.yml#" "$dir"/*.sh && rm -f "$dir"/*.bak
    grep -l 'conda env create' "$dir"/*.sh >/dev/null || { echo "$which: no conda step found" >&2; exit 1; }
    printf '\n=== %s: %s shell provisioners\n' "$which" "$count"
    # shellcheck disable=SC2016  # the script runs inside the container
    crypto_deadline 7200 crypto_run --rm --network bridge -v "$CRYPTO_WORK:/work:ro" "$(crypto_image ubuntu-26.04)" bash -c '
        set -euo pipefail
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        apt-get install -y -qq --no-install-recommends sudo curl wget lsb-release software-properties-common ca-certificates >/dev/null
        printf "#!/bin/sh\necho \"systemctl \$*\" >> /var/log/systemctl-calls\n" > /usr/local/bin/systemctl
        chmod +x /usr/local/bin/systemctl
        for step in /work/provision-'"$which"'/*.sh; do
            case "$(cat "$step")" in *"conda env create"*) [ -f /tmp/environment.yml ] || cp /work/environment.yml /tmp/environment.yml ;; esac
            echo "step $(basename "$step")"
            sh -e "$step" > /tmp/provision.log 2>&1 || { echo "FAILED: $(basename "$step")"; tail -40 /tmp/provision.log; exit 1; }
        done
        echo "--- checks"
        . /etc/os-release; echo "os=$VERSION_ID"
        dpkg-query -W -f "openssh-server=\${Version}\n" openssh-server
        /usr/sbin/sshd -V 2>&1 | head -1
        ssh -Q kex | grep -qx mlkem768x25519-sha256 && echo "client_offers_mlkem=yes"
        mkdir -p /run/sshd
        echo "server_kex_first=$(/usr/sbin/sshd -T 2>/dev/null | sed -n "s/^kexalgorithms //p" | cut -d, -f1)"
        grep -h "systemctl" /var/log/systemctl-calls | sort -u
        if [ '"$which"' = gce ]; then gcsfuse --version | head -1; else aws --version; fi
        test -d /etc/bioaf && test -d /outputs && test -d /scratch && echo "dirs=ok"
        export PATH=/opt/conda/bin:$PATH
        conda --version
        conda env list | grep -q "^'"$ENV_NAME"' " && echo "env='"$ENV_NAME"'"
        conda run -n '"$ENV_NAME"' python -c "import sys, importlib
mods = sys.argv[1].split()
for m in mods: importlib.import_module(m)
print(\"imports_ok=\" + \",\".join(mods)); print(\"python=\" + sys.version.split()[0])" "'"$IMPORTS"'"
        case " '"$IMPORTS"' " in *" scanpy "*) ;; *) exit 0 ;; esac
        conda run -n '"$ENV_NAME"' python -c "import scanpy as sc, anndata as ad, numpy as np
a = ad.AnnData(np.random.default_rng(0).poisson(1.0, (200, 50)).astype(\"float32\"))
sc.pp.normalize_total(a); sc.pp.log1p(a); sc.pp.pca(a, n_comps=10); sc.pp.neighbors(a); sc.tl.leiden(a, flavor=\"igraph\", n_iterations=2)
print(\"scanpy_workflow=ok clusters=\" + str(a.obs[\"leiden\"].nunique()))"
    '
}

case "$TARGET" in
    gce | aws) run_template "$TARGET" ;;
    both) run_template gce; run_template aws ;;
    *) echo "usage: $0 [gce|aws|both] [environment.yml] [import ...]" >&2; exit 2 ;;
esac
echo "=== done (run $CRYPTO_RUN_ID)"
