#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# bioAF GCP Installer
#
# One-command setup for running bioAF on a Google Cloud VM.
# Designed to run on the user's local machine (macOS or Linux).
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/bioAF/bioAF/main/install-gcp.sh | bash
#
# What this script does:
#   1. Checks for (or installs) the gcloud CLI
#   2. Authenticates with Google Cloud
#   3. Selects or creates a GCP project
#   4. Enables required APIs
#   5. Creates a firewall rule for web traffic (ports 80, 443, and 8443 for notebooks)
#   6. Creates the bioaf-managed Resource Manager tag and a custom IAM role
#   7. Creates the bioaf-bootstrap and bioaf-app service accounts (no keys)
#   8. Creates a VM with bioaf-app attached and the bootstrap email in metadata
#   9. Prints the SSH command and next steps
#
# What this script does NOT do:
#   - Store any passwords or credentials
#   - Modify your local machine beyond installing gcloud (if needed); on
#     macOS that means Homebrew too, added to your shell profile
#   - Install bioAF itself (that happens on the VM)
# ---------------------------------------------------------------------------

set -euo pipefail

# Read the whole script before running any of it. Under `curl ... | bash`
# bash reads this script from stdin, and attach_terminal (below) points
# stdin at the terminal instead. The matching brace is at the end of the file.
{

# >>> bioaf helper loader
# The same block is in install-gcp.sh and install-aws.sh. It stays in each installer (not in a
# helper) because it is what loads the first helper.
#
# Helpers come from installer/ beside this script only when it runs from a script file that has
# them (a clone). Run any other way, including `curl ... | bash`, they are downloaded from the ref
# this installer came from: --ref or BIOAF_INSTALLER_REF, else main (the rolling one-liner; a piped
# script cannot tell which URL it was fetched from). The current directory is never searched. A
# download that fails, is empty, is not valid shell, or lacks a function the installer needs is
# never used, and a selected ref is never replaced by main.
BIOAF_RAW_BASE="https://raw.githubusercontent.com/bioAF/bioAF"
BIOAF_SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    BIOAF_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

bioaf_ref_valid() {
    # A branch, tag or commit name: no path tricks, spaces, shell syntax or option-like values.
    case "$1" in "" | -* | *..* | *//* | */ | *.lock) return 1 ;; esac
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$ ]]
}

_bioaf_helper_error() {
    # _bioaf_helper_error <required|optional> <source> <problem>
    if [ "$1" = required ]; then
        printf 'Could not load %s: it %s.\n' "$2" "$3" >&2
        printf 'Check your network. A pinned installer needs its ref: --ref <tag or commit> (see --help).\n' >&2
    else
        printf '  Skipping optional helper %s: it %s.\n' "$2" "$3" >&2
    fi
}

bioaf_load_helper() {
    # bioaf_load_helper <installer/file> <required|optional> <function>...: load one helper and check
    # that it defines every named function. Returns 1, after a message, instead of using a bad one.
    local rel="$1" need="$2" origin payload fn
    shift 2
    if [ -n "$BIOAF_SCRIPT_DIR" ] && [ -f "$BIOAF_SCRIPT_DIR/$rel" ]; then
        origin="$BIOAF_SCRIPT_DIR/$rel"
        # shellcheck disable=SC1090
        source "$origin" || { _bioaf_helper_error "$need" "$origin" "failed to load"; return 1; }
    else
        origin="$BIOAF_RAW_BASE/$BIOAF_INSTALLER_REF/$rel"
        if ! payload="$(curl -fsSL "$origin")"; then
            _bioaf_helper_error "$need" "$origin" "could not be downloaded"; return 1
        elif [ -z "$payload" ]; then
            _bioaf_helper_error "$need" "$origin" "was empty"; return 1
        elif ! "${BASH:-bash}" -n -c "$payload" 2>/dev/null; then
            _bioaf_helper_error "$need" "$origin" "is not valid shell"; return 1
        elif ! eval "$payload"; then
            _bioaf_helper_error "$need" "$origin" "failed to load"; return 1
        fi
    fi
    for fn in "$@"; do
        if ! declare -F "$fn" >/dev/null; then
            _bioaf_helper_error "$need" "$origin" "does not define $fn (a different bioAF version?)"; return 1
        fi
    done
}
# <<< bioaf helper loader

# ---------------------------------------------------------------------------
# CLI flags (parsed before any output so --verbose disables log redirect, and
# before any download so a bad flag stops the run first)
# ---------------------------------------------------------------------------
BIOAF_VERBOSE=0
BIOAF_INSTALLER_REF="${BIOAF_INSTALLER_REF:-}"
ADMIN_SSH_KEY=ask
gcp_usage() {
    cat <<'USAGE'
Usage: install-gcp.sh [--admin-ssh-key] [--ref <ref>] [--verbose]

Options:
  --admin-ssh-key Require this computer's SSH key for administrator access to the
                  bioAF server (asked interactively when not given). The private
                  key stays here; this does not limit which networks reach SSH.
  --ref <ref>     The bioAF branch, tag or commit this script came from. Its
                  helpers are downloaded from the same ref when there is no
                  installer/ folder beside the script (e.g. run as curl | bash).
                  Defaults to $BIOAF_INSTALLER_REF, else main. A pinned install:
                    curl -fsSL https://raw.githubusercontent.com/bioAF/bioAF/<ref>/install-gcp.sh \
                      | bash -s -- --ref <ref>
  --verbose, -v   Print all command output inline instead of routing it to
                  the install log. Use when debugging a failed step.

The full transcript of each run is always written to:
  ~/.bioaf/install-gcp.log
USAGE
}
while [ $# -gt 0 ]; do
    case "$1" in
        --verbose|-v) BIOAF_VERBOSE=1 ;;
        --admin-ssh-key) ADMIN_SSH_KEY=yes ;;
        --ref)
            if [ $# -lt 2 ] || [ -z "$2" ] || [[ "$2" == -* ]]; then
                printf 'install-gcp.sh: --ref needs a value (see --help)\n' >&2; exit 2
            fi
            BIOAF_INSTALLER_REF="$2"; shift ;;
        --ref=*)
            BIOAF_INSTALLER_REF="${1#*=}"
            if [ -z "$BIOAF_INSTALLER_REF" ]; then printf 'install-gcp.sh: --ref needs a value (see --help)\n' >&2; exit 2; fi ;;
        --help|-h) gcp_usage; exit 0 ;;
        *) printf 'install-gcp.sh: unknown option %q (see --help)\n' "$1" >&2; exit 2 ;;
    esac
    shift
done
BIOAF_INSTALLER_REF="${BIOAF_INSTALLER_REF:-main}"
if ! bioaf_ref_valid "$BIOAF_INSTALLER_REF"; then
    printf 'install-gcp.sh: %q is not a branch, tag or commit name (see --help)\n' "$BIOAF_INSTALLER_REF" >&2
    exit 2
fi
export BIOAF_VERBOSE
export BIOAF_INSTALL_LOG="${HOME}/.bioaf/install-gcp.log"

# ---------------------------------------------------------------------------
# Output and display helpers (red/green/.../step/section/warn/io_finish).
# ---------------------------------------------------------------------------
bioaf_load_helper installer/output.sh required io_init io_finish step maybe_step section say note warn \
    fail_line red green yellow bold dim || exit 1
io_init

# ---------------------------------------------------------------------------
# Laptop prerequisites (terminal input, Homebrew, gcloud's Python). Same
# local-or-HTTPS loading as the output helper.
# ---------------------------------------------------------------------------
bioaf_load_helper installer/local_prereqs.sh required attach_terminal ensure_homebrew ensure_gcloud_python \
    use_cask_python_for_gcloud || exit 1
# The supported Ubuntu host policy and its image lookup (dec-sec step 00).
bioaf_load_helper installer/host_os_policy.sh required host_os_label host_os_next_target || exit 1
bioaf_load_helper installer/host_images.sh required gcp_resolve_ubuntu_image || exit 1
HOST_OS_LABEL="$(host_os_label "$BIOAF_HOST_OS_TARGET")"
# Prompts and interactive commands (sudo, gcloud auth login, ssh) all read
# from the terminal from here on.
attach_terminal || exit 1

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
VM_NAME="bioaf"
MACHINE_TYPE="e2-medium"
BOOT_DISK_SIZE="30GB"
FIREWALL_RULE_NAME="bioaf-allow-web"
NETWORK_TAG="bioaf"
SA_NAME_PREFIX="bioaf-app"
SA_DISPLAY_NAME="bioAF Application"

# Regions that tend to have lower costs and good availability
SUGGESTED_REGIONS=("us-central1" "us-east1" "us-west1" "europe-west1" "asia-east1")

# Zone lookup -- not every region has a "-a" zone (e.g. us-east1, europe-west1).
# Must stay in sync with backend/app/gcp_zones.py.
zones_for_region() {
    local region="$1"
    case "$region" in
        us-central1)    echo "us-central1-a us-central1-b us-central1-c us-central1-f" ;;
        us-east1)       echo "us-east1-b us-east1-c us-east1-d" ;;
        us-east4)       echo "us-east4-a us-east4-b us-east4-c" ;;
        us-west1)       echo "us-west1-a us-west1-b us-west1-c" ;;
        us-west2)       echo "us-west2-a us-west2-b us-west2-c" ;;
        us-west3)       echo "us-west3-a us-west3-b us-west3-c" ;;
        us-west4)       echo "us-west4-a us-west4-b us-west4-c" ;;
        europe-west1)   echo "europe-west1-b europe-west1-c europe-west1-d" ;;
        europe-west2)   echo "europe-west2-a europe-west2-b europe-west2-c" ;;
        europe-west3)   echo "europe-west3-a europe-west3-b europe-west3-c" ;;
        europe-west4)   echo "europe-west4-a europe-west4-b europe-west4-c" ;;
        europe-west6)   echo "europe-west6-a europe-west6-b europe-west6-c" ;;
        asia-east1)     echo "asia-east1-a asia-east1-b asia-east1-c" ;;
        asia-east2)     echo "asia-east2-a asia-east2-b asia-east2-c" ;;
        asia-northeast1) echo "asia-northeast1-a asia-northeast1-b asia-northeast1-c" ;;
        asia-south1)    echo "asia-south1-a asia-south1-b asia-south1-c" ;;
        asia-southeast1) echo "asia-southeast1-a asia-southeast1-b asia-southeast1-c" ;;
        *)              echo "${region}-b ${region}-c ${region}-d" ;;
    esac
}

# GCP APIs required by bioAF
REQUIRED_APIS=(
    "compute.googleapis.com"
    "storage.googleapis.com"
    "iam.googleapis.com"
    "cloudresourcemanager.googleapis.com"
    "pubsub.googleapis.com"
    "container.googleapis.com"
    "bigquery.googleapis.com"
    "artifactregistry.googleapis.com"
    "cloudbuild.googleapis.com"
    "secretmanager.googleapis.com"
    # Cloud recovery SSH through Identity-Aware Proxy (plan 03B).
    "iap.googleapis.com"
    "serviceusage.googleapis.com"
    "logging.googleapis.com"
    "cloudquotas.googleapis.com"
)

# SA hardening (see documentation/sa-hardening/03-consolidated-plan.md):
# - bioaf-bootstrap holds the broad project-level roles. Impersonated by
#   bioaf-app via roles/iam.serviceAccountTokenCreator on bioaf-bootstrap only.
# - bioaf-app is attached to the GCE VM and holds a small set of scoped
#   roles. Storage / SAs / compute scoping uses IAM Conditions on resource
#   names; container.admin uses a Resource Manager tag; pubsub.subscriber
#   and secretmanager.secretAccessor use per-resource bindings created by
#   Terraform.
# Must match installer/roles_manifest.yaml.
BOOTSTRAP_SA_NAME="bioaf-bootstrap"
APP_SA_NAME="bioaf-app"
READER_SA_NAME="bioaf-reader"
BIOAF_TAG_KEY="bioaf-managed"
BIOAF_TAG_VALUE="true"
BIOAFSAMANAGER_ROLE_ID="bioafSaManager"

BOOTSTRAP_ROLES=(
    "roles/storage.admin"
    "roles/pubsub.admin"
    "roles/container.admin"
    "roles/iam.serviceAccountUser"
    "roles/iam.serviceAccountAdmin"
    "roles/compute.admin"
    "roles/resourcemanager.projectIamAdmin"
    "roles/bigquery.dataEditor"
    "roles/artifactregistry.admin"
    "roles/cloudbuild.builds.editor"
    "roles/logging.logWriter"
    "roles/serviceusage.serviceUsageAdmin"
    "roles/viewer"
)

# bioaf-app: unconditioned bindings (low blast radius / read-only).
APP_UNCONDITIONED_ROLES=(
    "roles/logging.logWriter"
    "roles/monitoring.metricWriter"
    "roles/browser"
    "roles/serviceusage.serviceUsageViewer"
    "roles/secretmanager.viewer"
    "roles/bigquery.jobUser"
)

# ---------------------------------------------------------------------------
# Introduction
# ---------------------------------------------------------------------------
echo ""
bold "======================================"
bold "  bioAF GCP Installer"
bold "======================================"
echo ""
echo "This script will set up the Google Cloud infrastructure needed"
echo "to run bioAF. Here is what it will do:"
echo ""
echo "  1. Verify or install the Google Cloud CLI (gcloud), and on a Mac,"
echo "     Homebrew to install it with"
echo "  2. Authenticate your Google account"
echo "  3. Select your GCP project"
echo "  4. Enable required GCP APIs"
echo "  5. Create a firewall rule for web traffic (ports 80, 443, and 8443 for notebooks)"
echo "  6. Create two scoped service accounts (no JSON keys are downloaded)"
echo "  7. Create an e2-medium VM with ${HOST_OS_LABEL} (30GB disk)"
echo ""
echo "Estimated monthly cost: ~\$27/month for the VM + disk."
echo "You can stop the VM at any time to pause billing."
echo ""
read -rp "Continue? [Y/n] " confirm
if [ "$confirm" = "n" ] || [ "$confirm" = "N" ]; then
    echo "Cancelled."
    exit 0
fi

# ---------------------------------------------------------------------------
# Step 1: Check for gcloud CLI
# ---------------------------------------------------------------------------
echo ""
bold "Step 1: Google Cloud CLI"

if command -v gcloud &>/dev/null; then
    green "  gcloud CLI found: $(gcloud version 2>/dev/null | head -1)"
else
    echo ""
    yellow "  gcloud CLI is not installed."
    echo ""
    echo "  On a Mac this installs it with Homebrew, installing Homebrew first if"
    echo "  needed. On Linux it runs Google's installer."
    echo "  Details: https://cloud.google.com/sdk/docs/install"
    echo ""
    read -rp "  Install gcloud now? [Y/n] " install_gcloud
    if [ "$install_gcloud" = "n" ] || [ "$install_gcloud" = "N" ]; then
        echo ""
        echo "  Install gcloud manually, then re-run this script."
        exit 0
    fi

    os="$(uname -s)"
    case "$os" in
        Darwin)
            ensure_homebrew || exit 1
            echo "  Installing gcloud via Homebrew..."
            brew install --cask "$GCLOUD_CASK"
            # Run gcloud on the Python its cask depends on, not whatever
            # python3 is first on PATH (Apple's is too old on some Macs).
            use_cask_python_for_gcloud || exit 1
            ;;
        Linux)
            echo "  Running Google's installer..."
            gcloud_installer="$(curl -fsSL https://sdk.cloud.google.com)"
            # Fixed install dir so this process can put it on PATH and carry
            # on, instead of asking the user to open a new shell.
            bash -c "$gcloud_installer" gcloud-installer --install-dir="$HOME"
            export PATH="$HOME/google-cloud-sdk/bin:$PATH"
            ;;
        *)
            red "  Unsupported OS: $os"
            echo "  Install gcloud manually: https://cloud.google.com/sdk/docs/install"
            exit 1
            ;;
    esac

    # Verify installation
    if ! command -v gcloud &>/dev/null; then
        red "  gcloud installation did not complete."
        echo "  You may need to restart your terminal, then re-run this script."
        exit 1
    fi
    green "  gcloud CLI installed."

    # Pre-generate the GCE SSH key so we control whether it has a
    # passphrase. If we don't, gcloud creates one lazily on the first
    # `gcloud compute ssh` call and prompts interactively, which the
    # later VM-readiness wait can't influence. We only do this when we
    # just installed gcloud -- existing installs keep their key untouched.
    GCE_SSH_KEY="$HOME/.ssh/google_compute_engine"
    if [ ! -f "$GCE_SSH_KEY" ]; then
        echo ""
        bold "  GCE SSH key"
        echo ""
        echo "  This key is used to SSH into your bioAF VM (and any other GCE"
        echo "  VM). You can protect it with a passphrase or leave it unprotected:"
        echo ""
        echo "    With passphrase:    you'll be prompted on each SSH connection"
        echo "                        unless ssh-agent caches it. Stronger"
        echo "                        protection if your laptop is compromised."
        echo "    Without passphrase: zero prompts, equivalent to your old laptop"
        echo "                        if you never set one there."
        echo ""
        read -rp "  Protect the GCE SSH key with a passphrase? [y/N] " add_pass
        mkdir -p "$HOME/.ssh"
        chmod 700 "$HOME/.ssh"
        sa_account="$(gcloud config get-value account 2>/dev/null || whoami)"
        if [ "$add_pass" = "y" ] || [ "$add_pass" = "Y" ]; then
            ssh-keygen -t rsa -b 4096 -f "$GCE_SSH_KEY" -C "$sa_account"
        else
            ssh-keygen -t rsa -b 4096 -f "$GCE_SSH_KEY" -N "" -C "$sa_account"
        fi
        green "  GCE SSH key generated at $GCE_SSH_KEY."
    fi
fi

# ---------------------------------------------------------------------------
# Step 1b: Verify gcloud CLI is recent enough
#
# bioAF depends on flags and behaviors only available in recent gcloud
# releases (e.g. `gcloud alpha quotas info describe`, Cloud Quotas API
# submission, IAM Conditions on resource names). The minimums below are the
# oldest versions we have tested end-to-end. If the user is below them, the
# installer aborts rather than silently failing partway through.
# ---------------------------------------------------------------------------
GCLOUD_MIN_COMPONENTS=(
    "Google Cloud SDK|563.0.0"
    "alpha|2026.03.27"
    "bq|2.1.31"
    "core|2026.03.27"
    "gcloud-crc32c|1.0.0"
    "gke-gcloud-auth-plugin|0.5.12"
    "gsutil|5.36"
)

_gcloud_python() {
    if command -v python3 >/dev/null 2>&1; then echo python3
    elif command -v python >/dev/null 2>&1; then echo python
    fi
}

# Return 0 if $1 >= $2. Works for both dotted versions (563.0.0) and
# date-style component versions (2026.03.27) because both sort correctly
# with `sort -V`.
_version_ge() {
    [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]
}

# Compare installed component versions against GCLOUD_MIN_COMPONENTS.
# Populates the globals:
#   gcloud_meets_minimums  true | false
#   gcloud_failing         array of "<component> <current> < <min>" strings
check_gcloud_minimums() {
    gcloud_failing=()
    gcloud_meets_minimums=true
    local py json
    py=$(_gcloud_python)
    json=$(gcloud version --format=json 2>/dev/null || echo '{}')
    if [ -z "$py" ]; then
        # No python available. We can't reliably parse the JSON output;
        # assume meets minimum and let the user catch any issues at runtime.
        return 0
    fi
    local pair key min cur
    for pair in "${GCLOUD_MIN_COMPONENTS[@]}"; do
        key="${pair%%|*}"
        min="${pair##*|}"
        cur=$(GCLOUD_KEY="$key" "$py" -c '
import json, os, sys
try:
    data = json.loads(sys.stdin.read() or "{}")
except Exception:
    data = {}
print(data.get(os.environ["GCLOUD_KEY"], ""))
' <<<"$json")
        if [ -z "$cur" ]; then
            gcloud_failing+=("$key not installed (need $min)")
            gcloud_meets_minimums=false
            continue
        fi
        if ! _version_ge "$cur" "$min"; then
            gcloud_failing+=("$key $cur < $min")
            gcloud_meets_minimums=false
        fi
    done
}

# Return 0 if gcloud reports that one or more installed components have a
# newer version available. Works for brew installs of the modern
# google-cloud-cli cask because that cask defers updates to gcloud itself.
gcloud_has_updates() {
    gcloud components list 2>/dev/null | grep -q 'Update Available'
}

# Run a gcloud self-update. Returns non-zero if update is disabled (apt /
# snap installs); the caller surfaces a manual-update message in that case.
do_gcloud_update() {
    local out
    out=$(gcloud components update --quiet 2>&1) && { echo "$out"; return 0; }
    echo "$out"
    if echo "$out" | grep -qiE 'managed by an external package manager|disabled'; then
        return 2
    fi
    return 1
}

echo ""
bold "Step 1b: gcloud version check"

# An existing gcloud may run on an old system Python.
ensure_gcloud_python || exit 1

if gcloud_has_updates; then
    yellow "  A newer version of gcloud is available."
    echo "  Current: $(gcloud version 2>/dev/null | head -1)"
    echo ""
    read -rp "  Update gcloud now? [Y/n] " update_gcloud
    if [ "$update_gcloud" = "n" ] || [ "$update_gcloud" = "N" ]; then
        check_gcloud_minimums
        if [ "$gcloud_meets_minimums" = false ]; then
            echo ""
            red "  Your gcloud is below the minimum required for bioAF:"
            for f in "${gcloud_failing[@]}"; do
                echo "    - $f"
            done
            echo ""
            red "  Update gcloud and re-run this script."
            exit 1
        fi
        yellow "  Continuing with current gcloud (meets minimum)."
    else
        if ! do_gcloud_update; then
            rc=$?
            if [ "$rc" = "2" ]; then
                yellow "  gcloud is managed by an external package manager."
                echo "  Update with one of:"
                echo "    brew upgrade --cask gcloud-cli"
                echo "    sudo apt-get update && sudo apt-get install --only-upgrade google-cloud-cli"
                echo "    sudo snap refresh google-cloud-cli"
                echo ""
                read -rp "  Continue anyway? [y/N] " continue_anyway
                if [ "$continue_anyway" != "y" ] && [ "$continue_anyway" != "Y" ]; then
                    exit 1
                fi
            else
                red "  gcloud update failed."
                exit 1
            fi
        fi
        check_gcloud_minimums
        if [ "$gcloud_meets_minimums" = false ]; then
            echo ""
            red "  After update, gcloud is still below the minimum required for bioAF:"
            for f in "${gcloud_failing[@]}"; do
                echo "    - $f"
            done
            exit 1
        fi
        green "  gcloud updated."
    fi
else
    check_gcloud_minimums
    if [ "$gcloud_meets_minimums" = false ]; then
        echo ""
        red "  Your gcloud is below the minimum required for bioAF:"
        for f in "${gcloud_failing[@]}"; do
            echo "    - $f"
        done
        echo ""
        red "  Update gcloud and re-run this script."
        exit 1
    fi
    green "  gcloud version meets bioAF's minimum requirements."
fi

# ---------------------------------------------------------------------------
# Step 2: Authenticate
# ---------------------------------------------------------------------------
echo ""
bold "Step 2: Google Cloud Authentication"

# A "current account" only means a row exists in the auth list; the access
# and refresh tokens may still be expired. Verify both, and force a fresh
# login on failure -- this is much friendlier than letting a downstream
# gcloud command die with "Reauthentication failed".
verify_credentials_or_relogin() {
    local label="$1"
    if gcloud auth print-access-token --quiet >/dev/null 2>&1; then
        return 0
    fi
    yellow "  ${label} -- credentials appear expired."
    echo "  Opening browser to re-authenticate..."
    gcloud auth login
    if ! gcloud auth print-access-token --quiet >/dev/null 2>&1; then
        red "  Re-authentication did not produce a working token. Aborting."
        exit 1
    fi
}

# Check if already authenticated
current_account=$(gcloud config get-value account 2>/dev/null || true)
if [ -n "$current_account" ] && [ "$current_account" != "(unset)" ]; then
    echo "  Currently authenticated as: $current_account"
    read -rp "  Use this account? [Y/n] " use_current
    if [ "$use_current" = "n" ] || [ "$use_current" = "N" ]; then
        echo "  Opening browser for Google sign-in..."
        gcloud auth login
    fi
else
    echo "  Opening browser for Google sign-in..."
    gcloud auth login
fi
verify_credentials_or_relogin "Cached login for $(gcloud config get-value account 2>/dev/null)"
green "  Authenticated as: $(gcloud config get-value account 2>/dev/null)"

# ---------------------------------------------------------------------------
# Step 3: Select GCP project
# ---------------------------------------------------------------------------
echo ""
bold "Step 3: Select GCP Project"
echo ""
echo "  Your available projects:"
echo ""
if ! gcloud projects list --format="table(projectId, name)"; then
    red "  Failed to list projects. The auth token may have expired."
    exit 1
fi
echo ""

current_project=$(gcloud config get-value project 2>/dev/null || true)
if [ -n "$current_project" ] && [ "$current_project" != "(unset)" ]; then
    echo "  Current project: $current_project"
    read -rp "  Use this project? [Y/n] " use_project
    if [ "$use_project" != "n" ] && [ "$use_project" != "N" ]; then
        PROJECT_ID="$current_project"
    else
        read -rp "  Enter project ID: " PROJECT_ID
    fi
else
    read -rp "  Enter project ID: " PROJECT_ID
fi

if [ -z "$PROJECT_ID" ]; then
    red "  No project selected."
    exit 1
fi

if ! gcloud config set project "$PROJECT_ID"; then
    red "  Failed to set project to $PROJECT_ID."
    exit 1
fi
green "  Using project: $PROJECT_ID"

# Verify billing is enabled
billing_status=$(gcloud billing projects describe "$PROJECT_ID" --format="value(billingEnabled)" 2>/dev/null || echo "")
if [ "$billing_status" != "True" ]; then
    echo ""
    yellow "  WARNING: Billing does not appear to be enabled for this project."
    echo "  VM creation requires an active billing account."
    echo "  Enable billing at: https://console.cloud.google.com/billing/linkedaccount?project=$PROJECT_ID"
    echo ""
    read -rp "  Continue anyway? [y/N] " continue_anyway
    if [ "$continue_anyway" != "y" ] && [ "$continue_anyway" != "Y" ]; then
        exit 0
    fi
fi

# ---------------------------------------------------------------------------
# Step 4: Enable required APIs
# ---------------------------------------------------------------------------
section "Step 4: Enabling Required APIs"

for api in "${REQUIRED_APIS[@]}"; do
    maybe_step "Enable $api" \
        gcloud services enable "$api" --project="$PROJECT_ID"
done

# ---------------------------------------------------------------------------
# Step 5: Select region and zone
# ---------------------------------------------------------------------------
echo ""
bold "Step 5: Select Region"
echo ""
echo "  Suggested regions (lower cost, good availability):"
echo ""
for i in "${!SUGGESTED_REGIONS[@]}"; do
    echo "    $((i+1)). ${SUGGESTED_REGIONS[$i]}"
done
echo ""
read -rp "  Choose a number (1-${#SUGGESTED_REGIONS[@]}) or enter a region name: " region_input

if [[ "$region_input" =~ ^[0-9]+$ ]] && [ "$region_input" -ge 1 ] && [ "$region_input" -le "${#SUGGESTED_REGIONS[@]}" ]; then
    REGION="${SUGGESTED_REGIONS[$((region_input-1))]}"
else
    REGION="${region_input:-us-central1}"
fi

# Read the zone list for this region into an array
read -ra REGION_ZONES <<< "$(zones_for_region "$REGION")"
ZONE="${REGION_ZONES[0]}"

green "  Using region: $REGION"

# ---------------------------------------------------------------------------
# Step 5b: Auto-request GCP quota increases
#
# Fresh GCP projects ship with very tight default quotas (12 vCPUs and
# 250 GB regional SSD). Even one bioAF pipeline pod cannot be scheduled
# under those defaults. The Cloud Quotas API accepts programmatic
# QuotaPreference submissions and -- on paid billing accounts -- auto-
# approves typical bumps in seconds. On free-trial billing accounts the
# request goes to human review (1-2 business days).
#
# This step asks for the bumps bioAF needs and tells the user what is
# happening at each phase. The install does not abort if a request is
# denied or stuck pending: pipeline launches that depend on the quota
# will surface the underlying QUOTA_EXCEEDED reason in the run logs.
# ---------------------------------------------------------------------------
echo ""
bold "Step 5b: GCP Quota Auto-Request"

# Optional: without it the install continues and quota requests are left to the operator.
if bioaf_load_helper installer/quota.sh optional bioaf_quota_ensure_all; then
    bioaf_quota_ensure_all "$PROJECT_ID" "$REGION"
else
    yellow "  Skipping auto-quota-request."
    yellow "  If pipeline runs hit QUOTA_EXCEEDED later, request increases in"
    yellow "  the Cloud Console: IAM & Admin -> Quotas."
fi

# ---------------------------------------------------------------------------
# Step 6: Create firewall rule
# ---------------------------------------------------------------------------
section "Step 6: Firewall Rule"

existing_fw=$(gcloud compute firewall-rules describe "$FIREWALL_RULE_NAME" --project="$PROJECT_ID" --format="value(name)" 2>/dev/null || echo "")
if [ -n "$existing_fw" ]; then
    # Existing installations gain the notebook gateway port (plan 03.5A); same sources as 443.
    step "Update firewall rule '$FIREWALL_RULE_NAME' (tcp:80, tcp:443, tcp:8443)" -- \
        gcloud compute firewall-rules update "$FIREWALL_RULE_NAME" \
            --project="$PROJECT_ID" \
            --allow=tcp:80,tcp:443,tcp:8443 \
            --quiet
else
    step "Create firewall rule '$FIREWALL_RULE_NAME' (tcp:80, tcp:443, tcp:8443)" -- \
        gcloud compute firewall-rules create "$FIREWALL_RULE_NAME" \
            --project="$PROJECT_ID" \
            --allow=tcp:80,tcp:443,tcp:8443 \
            --target-tags="$NETWORK_TAG" \
            --source-ranges=0.0.0.0/0 \
            --description="Allow web traffic to bioAF" \
            --quiet
fi

# Cloud recovery access (plan 03B): SSH from Google's IAP range to this host only, at priority 850 so
# an optional SSH filter's denies (priority 1000) never block it. bioAF keeps it in place afterwards;
# your Google Cloud permissions are still required to use it.
existing_iap=$(gcloud compute firewall-rules describe bioaf-ssh-recovery-iap --project="$PROJECT_ID" --format="value(name)" 2>/dev/null || echo "")
if [ -n "$existing_iap" ]; then
    step "Cloud recovery rule 'bioaf-ssh-recovery-iap' already exists" -- true
else
    step "Create cloud recovery rule 'bioaf-ssh-recovery-iap' (tcp:22 from IAP)" -- \
        gcloud compute firewall-rules create bioaf-ssh-recovery-iap \
            --project="$PROJECT_ID" \
            --direction=INGRESS \
            --priority=850 \
            --action=ALLOW \
            --rules=tcp:22 \
            --source-ranges=35.235.240.0/20 \
            --target-tags="$NETWORK_TAG" \
            --description="Managed by bioAF (plan 03B): application-host SSH access." \
            --quiet
fi

# ---------------------------------------------------------------------------
# Step 7a: Service accounts (bioaf-bootstrap + bioaf-app) and tag
# ---------------------------------------------------------------------------
section "Step 7a: Service accounts and tag"
say ""
say "  Creating two scoped SAs (no JSON keys are generated):"
say "    - bioaf-app:       attached to the VM as the runtime data plane"
say "    - bioaf-bootstrap: impersonated for IAM/Terraform/Cloud Build"
say ""

BOOTSTRAP_SA_EMAIL="${BOOTSTRAP_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
APP_SA_EMAIL="${APP_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

# 1. Resource Manager tag (project-scoped). Idempotent.
if gcloud resource-manager tags keys describe "${PROJECT_ID}/${BIOAF_TAG_KEY}" \
        --quiet >/dev/null 2>&1; then
    step "Tag key ${BIOAF_TAG_KEY} already exists" -- true
else
    maybe_step "Create tag key ${BIOAF_TAG_KEY}" -- \
        gcloud resource-manager tags keys create "${BIOAF_TAG_KEY}" \
            --parent="projects/${PROJECT_ID}" \
            --description="Marks resources managed by bioAF" \
            --quiet
fi

if gcloud resource-manager tags values describe "${PROJECT_ID}/${BIOAF_TAG_KEY}/${BIOAF_TAG_VALUE}" \
        --quiet >/dev/null 2>&1; then
    step "Tag value ${BIOAF_TAG_VALUE} already exists" -- true
else
    maybe_step "Create tag value ${BIOAF_TAG_VALUE}" -- \
        gcloud resource-manager tags values create "${BIOAF_TAG_VALUE}" \
            --parent="${PROJECT_ID}/${BIOAF_TAG_KEY}" \
            --description="bioAF-owned resource" \
            --quiet
fi

# 2. Custom IAM role bioafSaManager (project-scoped). Idempotent.
if gcloud iam roles describe "${BIOAFSAMANAGER_ROLE_ID}" --project="${PROJECT_ID}" \
        --quiet >/dev/null 2>&1; then
    step "Custom role ${BIOAFSAMANAGER_ROLE_ID} already exists" -- true
else
    step "Create custom role ${BIOAFSAMANAGER_ROLE_ID}" -- \
        gcloud iam roles create "${BIOAFSAMANAGER_ROLE_ID}" \
            --project="${PROJECT_ID}" \
            --title="bioAF SA Manager" \
            --description="Lookup/list/delete bioAF-prefixed service accounts" \
            --permissions="iam.serviceAccounts.get,iam.serviceAccounts.list,iam.serviceAccounts.delete" \
            --stage=GA \
            --quiet
fi

# Wait for an SA to be globally visible to IAM before granting roles. Newly
# created SAs can take 5-30 seconds to propagate; until then,
# `add-iam-policy-binding` returns "Service account ... does not exist".
# shellcheck disable=SC2329 # called below; the { } script wrapper hides that
wait_for_sa() {
    local sa_email="$1"
    local attempts=20
    local delay=3
    for ((i=1; i<=attempts; i++)); do
        if gcloud iam service-accounts describe "${sa_email}" \
                --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
            # Probe a getIamPolicy call -- describe sometimes succeeds before
            # IAM policy operations on the SA do.
            if gcloud iam service-accounts get-iam-policy "${sa_email}" \
                    --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
                return 0
            fi
        fi
        sleep "${delay}"
    done
    red "  Timed out waiting for ${sa_email} to propagate."
    return 1
}

# IAM calls retry propagation lag and Google Cloud rate limits (installer/gcp_iam.sh).
bioaf_load_helper installer/gcp_iam.sh required retry_iam || exit 1

# 3. Create bioaf-bootstrap (idempotent).
if gcloud iam service-accounts describe "${BOOTSTRAP_SA_EMAIL}" \
        --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
    step "${BOOTSTRAP_SA_NAME} already exists" -- true
else
    step "Create service account ${BOOTSTRAP_SA_NAME}" -- \
        gcloud iam service-accounts create "${BOOTSTRAP_SA_NAME}" \
            --project="${PROJECT_ID}" \
            --display-name="bioAF Bootstrap" \
            --description="Impersonated by bioAF backend for IAM/Terraform/Cloud Build" \
            --quiet
fi
step "Wait for ${BOOTSTRAP_SA_NAME} to propagate" -- wait_for_sa "${BOOTSTRAP_SA_EMAIL}"

# 4. Create bioaf-app (idempotent).
if gcloud iam service-accounts describe "${APP_SA_EMAIL}" \
        --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
    step "${APP_SA_NAME} already exists" -- true
else
    step "Create service account ${APP_SA_NAME}" -- \
        gcloud iam service-accounts create "${APP_SA_NAME}" \
            --project="${PROJECT_ID}" \
            --display-name="bioAF Application" \
            --description="Attached to the bioAF VM; runtime data-plane SA" \
            --quiet
fi
step "Wait for ${APP_SA_NAME} to propagate" -- wait_for_sa "${APP_SA_EMAIL}"

# 5. Grant the broad set to bioaf-bootstrap.
for role in "${BOOTSTRAP_ROLES[@]}"; do
    step "Grant ${role} to ${BOOTSTRAP_SA_NAME}" -- \
        retry_iam gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
            --member="serviceAccount:${BOOTSTRAP_SA_EMAIL}" \
            --role="${role}" \
            --condition=None \
            --quiet
done

# 6. Grant the unconditioned bindings to bioaf-app.
for role in "${APP_UNCONDITIONED_ROLES[@]}"; do
    step "Grant ${role} to ${APP_SA_NAME}" -- \
        retry_iam gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
            --member="serviceAccount:${APP_SA_EMAIL}" \
            --role="${role}" \
            --condition=None \
            --quiet
done

# 7. Conditioned bindings for bioaf-app.
step "Grant scoped roles/storage.admin (bioaf- buckets) to ${APP_SA_NAME}" -- \
    retry_iam gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
        --member="serviceAccount:${APP_SA_EMAIL}" \
        --role="roles/storage.admin" \
        --condition='expression=resource.name.startsWith("projects/_/buckets/bioaf-"),title=bioaf_buckets_only,description=bioaf_buckets_only' \
        --quiet

step "Grant scoped ${BIOAFSAMANAGER_ROLE_ID} (bioaf- SAs) to ${APP_SA_NAME}" -- \
    retry_iam gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
        --member="serviceAccount:${APP_SA_EMAIL}" \
        --role="projects/${PROJECT_ID}/roles/${BIOAFSAMANAGER_ROLE_ID}" \
        --condition="expression=resource.name.startsWith(\"projects/${PROJECT_ID}/serviceAccounts/bioaf-\"),title=bioaf_sas_only,description=bioaf_sas_only" \
        --quiet

step "Grant scoped roles/compute.instanceAdmin.v1 (bioaf- VMs) to ${APP_SA_NAME}" -- \
    retry_iam gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
        --member="serviceAccount:${APP_SA_EMAIL}" \
        --role="roles/compute.instanceAdmin.v1" \
        --condition='expression=resource.name.extract("/instances/{name}").startsWith("bioaf-"),title=bioaf_worknodes_only,description=bioaf_worknodes_only' \
        --quiet

# container.admin: scope by GKE cluster name prefix. We previously tried a
# matchTag() condition referencing a Resource Manager tag, but GKE clusters
# are regional resources and google_tags_tag_binding (the global tag API)
# does not accept them. The extract/startsWith pattern matches both
# container.clusters.* (where resource.name ends in /clusters/<name>) and
# container.nodePools.* (which IAM-checks against the parent cluster).
step "Grant scoped roles/container.admin (bioaf- clusters) to ${APP_SA_NAME}" -- \
    retry_iam gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
        --member="serviceAccount:${APP_SA_EMAIL}" \
        --role="roles/container.admin" \
        --condition='expression=resource.name.extract("/clusters/{name}").startsWith("bioaf-"),title=bioaf_clusters_only,description=bioaf_clusters_only' \
        --quiet

# 8. Resource-scoped tokenCreator on bioaf-bootstrap only.
step "Grant tokenCreator on ${BOOTSTRAP_SA_NAME} to ${APP_SA_NAME}" -- \
    retry_iam gcloud iam service-accounts add-iam-policy-binding "${BOOTSTRAP_SA_EMAIL}" \
        --project="${PROJECT_ID}" \
        --member="serviceAccount:${APP_SA_EMAIL}" \
        --role="roles/iam.serviceAccountTokenCreator" \
        --quiet

# 8a. Sheets reader SA (keyless). bioaf-app impersonates this SA to read
#     Google Sheets the user has shared with READER_SA_EMAIL. No JSON key
#     is created; the SA is reachable via short-lived impersonated tokens.
READER_SA_EMAIL="${READER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
SHEETS_READER_PROVISIONED=false

if gcloud iam service-accounts describe "${READER_SA_EMAIL}" \
        --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
    step "${READER_SA_NAME} already exists" -- true
    SHEETS_READER_PROVISIONED=true
else
    step "Create service account ${READER_SA_NAME}" -- \
        gcloud iam service-accounts create "${READER_SA_NAME}" \
            --project="${PROJECT_ID}" \
            --display-name="bioAF Sheets Reader" \
            --description="Read-only access to Google Sheets shared with this email" \
            --quiet
    SHEETS_READER_PROVISIONED=true
fi

if [ "${SHEETS_READER_PROVISIONED}" = true ]; then
    step "Wait for ${READER_SA_NAME} to propagate" -- wait_for_sa "${READER_SA_EMAIL}"

    # Grant bioaf-app tokenCreator on bioaf-reader so the runtime can mint
    # impersonated tokens for it. Resource-scoped to this SA only.
    step "Grant tokenCreator on ${READER_SA_NAME} to ${APP_SA_NAME}" -- \
        retry_iam gcloud iam service-accounts add-iam-policy-binding "${READER_SA_EMAIL}" \
            --project="${PROJECT_ID}" \
            --member="serviceAccount:${APP_SA_EMAIL}" \
            --role="roles/iam.serviceAccountTokenCreator" \
            --quiet

    # Enable the Sheets API so impersonated calls succeed.
    maybe_step "Enable sheets.googleapis.com" -- \
        gcloud services enable sheets.googleapis.com \
            --project="${PROJECT_ID}" \
            --quiet
fi

# 9. tagUser on the bioaf-managed tag VALUE for bioaf-bootstrap so Terraform
#    can attach the tag to GKE resources it creates.
step "Grant tagUser on ${BIOAF_TAG_KEY}/${BIOAF_TAG_VALUE} to ${BOOTSTRAP_SA_NAME}" -- \
    retry_iam gcloud resource-manager tags values add-iam-policy-binding \
        "${PROJECT_ID}/${BIOAF_TAG_KEY}/${BIOAF_TAG_VALUE}" \
        --member="serviceAccount:${BOOTSTRAP_SA_EMAIL}" \
        --role="roles/resourcemanager.tagUser" \
        --quiet

# ---------------------------------------------------------------------------
# Step 7: Create VM
# ---------------------------------------------------------------------------
section "Step 7: Create VM"
echo ""
echo "  How will you access bioAF?"
echo ""
echo "    1. Public IP -- accessible from anywhere over the internet"
echo "    2. Private IP -- accessible only through a VPN or internal network"
echo ""
read -rp "  Choose (1 or 2): [1] " access_choice
access_choice="${access_choice:-1}"

USE_PUBLIC_IP=true
if [ "$access_choice" = "2" ]; then
    USE_PUBLIC_IP=false
    echo ""
    yellow "  You chose private IP. The VM will not be reachable from the internet."
    echo "  You will need a VPN or other connectivity to your GCP VPC to access"
    echo "  the VM. This script cannot set up a VPN for you."
    echo ""
    read -rp "  Continue with private IP? [Y/n] " confirm_private
    if [ "$confirm_private" = "n" ] || [ "$confirm_private" = "N" ]; then
        echo "  Switching to public IP."
        USE_PUBLIC_IP=true
    fi
fi

echo ""
echo "  Configuration:"
echo "    Name:         $VM_NAME"
echo "    Machine type: $MACHINE_TYPE (~\$25/month)"
echo "    Disk:         $BOOT_DISK_SIZE SSD (~\$2/month)"
echo "    OS:           ${HOST_OS_LABEL}"
echo "    Region:       $REGION"
if [ "$USE_PUBLIC_IP" = true ]; then
    echo "    Network:      Public IP (internet-accessible)"
else
    echo "    Network:      Private IP only (VPN required)"
fi
echo ""

# Check if VM already exists in any zone for this region
existing_vm=""
for z in "${REGION_ZONES[@]}"; do
    existing_vm=$(gcloud compute instances describe "$VM_NAME" --zone="$z" --project="$PROJECT_ID" --format="value(name)" 2>/dev/null || echo "")
    if [ -n "$existing_vm" ]; then
        ZONE="$z"
        break
    fi
done

if [ -n "$existing_vm" ]; then
    warn "VM '$VM_NAME' already exists in $ZONE -- skipping VM creation."
    note "  Its operating system is not changed by this installer. Check it in bioAF under Settings > Host Maintenance."
else
    read -rp "  Create this VM? [Y/n] " create_vm
    if [ "$create_vm" = "n" ] || [ "$create_vm" = "N" ]; then
        say "  Skipping VM creation."
    else
        # One exact image from the host policy, resolved before any zone attempt; no fallback.
        if ! GCP_IMAGE_RESOLVED="$(gcp_resolve_ubuntu_image "$PROJECT_ID")"; then
            fail_line "$GCP_IMAGE_RESOLVED"
            io_finish
            exit 1
        fi
        GCP_IMAGE_NAME="$(printf '%s\n' "$GCP_IMAGE_RESOLVED" | cut -f1)"
        GCP_IMAGE_CREATED="$(printf '%s\n' "$GCP_IMAGE_RESOLVED" | cut -f3)"
        note "  ${HOST_OS_LABEL} image: ${GCP_IMAGE_NAME} (${GCP_IMAGE_CREATED})"

        # Materialise the Docker startup script once. Re-used across zone
        # attempts.
        STARTUP_TMP="$(mktemp -t bioaf-startup-XXXXXX)"
        cat >"${STARTUP_TMP}" <<'BIOAF_STARTUP_EOF'
#!/bin/bash
# Install Docker on first boot
if ! command -v docker &>/dev/null; then
    apt-get update -qq
    apt-get install -y -qq ca-certificates curl gnupg
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    chmod a+r /etc/apt/keyrings/docker.gpg
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" > /etc/apt/sources.list.d/docker.list
    apt-get update -qq
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    usermod -aG docker $(ls /home/ | head -1)
fi

# Install certbot + create webroot for Let's Encrypt HTTP-01 challenges.
# The Settings -> Networking page instructs the operator to run certbot
# certonly --webroot -w /var/www/letsencrypt, and nginx serves
# /.well-known/acme-challenge/ from that path. Both must exist before the
# first run.
if ! command -v certbot &>/dev/null; then
    apt-get install -y -qq certbot
fi
mkdir -p /var/www/letsencrypt
chmod 755 /var/www /var/www/letsencrypt
BIOAF_STARTUP_EOF

        vm_created=false
        for try_zone in "${REGION_ZONES[@]}"; do
            create_args=(
                --project="$PROJECT_ID"
                --zone="$try_zone"
                --machine-type="$MACHINE_TYPE"
                --image="$GCP_IMAGE_NAME"
                --image-project="$BIOAF_GCP_IMAGE_PROJECT"
                --boot-disk-size="$BOOT_DISK_SIZE"
                --boot-disk-type=pd-standard
                --tags="$NETWORK_TAG"
                --scopes=cloud-platform
                --service-account="${APP_SA_EMAIL}"
            )
            if [ "$USE_PUBLIC_IP" = false ]; then
                create_args+=(--no-address)
            fi

            if step "Create VM '$VM_NAME' in $try_zone (~30s)" -- \
                gcloud compute instances create "$VM_NAME" \
                    "${create_args[@]}" \
                    --metadata="bioaf_bootstrap_sa_email=${BOOTSTRAP_SA_EMAIL},enable-guest-attributes=TRUE" \
                    --metadata-from-file="startup-script=${STARTUP_TMP}" \
                    --quiet; then
                ZONE="$try_zone"
                vm_created=true
                break
            fi
            # Step has already rendered the [x] and tailed the log. Note the
            # retry intent and move on to the next zone.
            warn "Could not create VM in $try_zone; trying next zone in $REGION."
        done
        rm -f "${STARTUP_TMP}"

        if [ "$vm_created" = false ]; then
            say ""
            fail_line "Could not create the VM in any zone in $REGION."
            say ""
            say "  Google Cloud does not have enough capacity for $MACHINE_TYPE VMs"
            say "  in this region right now. This is a temporary GCP limitation,"
            say "  not a bioAF issue."
            say ""
            say "  You can:"
            say "    1. Wait a few minutes and try again"
            say "    2. Re-run this script and select a different region"
            io_finish
            exit 1
        fi
    fi
fi

# Get the VM's IP address
if [ "$USE_PUBLIC_IP" = true ]; then
    VM_IP=$(gcloud compute instances describe "$VM_NAME" \
        --zone="$ZONE" \
        --project="$PROJECT_ID" \
        --format="value(networkInterfaces[0].accessConfigs[0].natIP)" 2>/dev/null || echo "")
else
    VM_IP=$(gcloud compute instances describe "$VM_NAME" \
        --zone="$ZONE" \
        --project="$PROJECT_ID" \
        --format="value(networkInterfaces[0].networkIP)" 2>/dev/null || echo "")
fi

# Keep the public address: the HTTPS certificate names it (plan 03.5A). Same address, no restart.
# Loaded once a VM exists (like the SSH recovery helper); optional: without it the address stays as it is.
if [ "$USE_PUBLIC_IP" = true ] && [ -n "$VM_IP" ] \
    && bioaf_load_helper installer/static_ip.sh optional gcp_keep_public_ip; then
    step "Keep this server's public address ${VM_IP} (static)" -- \
        gcp_keep_public_ip "$VM_NAME" "${ZONE%-*}" "$PROJECT_ID" "$VM_IP" \
        || warn "The address could not be made static; if it changes, run ./bioaf tls-issue-ip on the server."
fi

# ---------------------------------------------------------------------------
# Wait for VM readiness
# ---------------------------------------------------------------------------
if [ -n "$VM_IP" ]; then
    section "Waiting for VM to finish booting"
    # Fixed 2-minute wait. The previous SSH/Docker liveness probes each
    # forked a fresh ssh process and prompted for the user's
    # ~/.ssh/google_compute_engine passphrase up to three times. A flat
    # sleep is generous enough for both sshd and the Docker startup-script
    # to come up on an e2-medium and avoids the prompts entirely.
    note "  Sleeping 120s for sshd + Docker startup. Ctrl-C to skip if your"
    note "  GCE SSH key is already cached in ssh-agent."
    step "Wait 120s for sshd + Docker startup script" -- sleep 120
fi

# ---------------------------------------------------------------------------
# Build a prefill YAML so the setup wizard can pre-populate everything we
# already know. Used by both the auto-handoff path and the worksheet path.
# ---------------------------------------------------------------------------
PREFILL_LOCAL="${HOME}/.bioaf/prefill.yaml"
mkdir -p "${HOME}/.bioaf"
cat >"${PREFILL_LOCAL}" <<EOF
# bioAF setup prefill -- generated by install-gcp.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)
gcp_project_id: ${PROJECT_ID}
gcp_region: ${REGION}
gcp_zone: ${ZONE}
gcp_credential_source: vm_default
gcp_bootstrap_sa_email: ${BOOTSTRAP_SA_EMAIL}
EOF

if [ "${SHEETS_READER_PROVISIONED}" = true ]; then
    cat >>"${PREFILL_LOCAL}" <<EOF
sheets_reader_sa_email: ${READER_SA_EMAIL}
sheets_reader_sa_created: "true"
EOF
fi

# ---------------------------------------------------------------------------
# SSH recovery access (plan 03B): the optional administrator key, the automatic recovery probe under
# your own Google Cloud identity, and the saved non-secret access sheet. Loaded only once a VM exists.
# ---------------------------------------------------------------------------
ACCESS_SHEET=""
ACCESS_URL=""
if [ -n "$VM_IP" ] && bioaf_load_helper installer/ssh_access.sh optional ssh_access_console_url \
    ssh_access_write_sheet ssh_access_admin_key ssh_access_admin_policy_script ssh_access_probe_gcp \
    ssh_access_prefill_probe ssh_access_gcp_host_keys_published; then
    section "SSH recovery access"
    INSTANCE_ID=$(gcloud compute instances describe "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" \
        --format="value(id)" 2>/dev/null || echo "")
    PLACEMENT=private; [ "$USE_PUBLIC_IP" = true ] && PLACEMENT=public

    if [ "$ADMIN_SSH_KEY" = ask ]; then
        say "  $SSH_ACCESS_ADMIN_KEY_HELP"
        read -rp "  $SSH_ACCESS_ADMIN_KEY_QUESTION [y/N] " admin_answer || true
        case "$admin_answer" in y|Y|yes|Yes) ADMIN_SSH_KEY=yes ;; *) ADMIN_SSH_KEY=no ;; esac
    fi
    # The VM publishes its SSH host keys as guest attributes (created with enable-guest-attributes);
    # both checks below verify the server strictly against them, so without them neither can run.
    HOST_KEYS=true
    if ! ssh_access_gcp_host_keys_published "$VM_NAME" "$ZONE" "$PROJECT_ID"; then
        HOST_KEYS=false
        warn "$SSH_ACCESS_GCP_HOST_KEYS_MISSING"
    fi
    if [ "$ADMIN_SSH_KEY" = yes ] && [ "$HOST_KEYS" = true ]; then
        ADMIN_KEY=""; ADMIN_USER=""; ADMIN_OK=false
        if ADMIN_KEY="$(ssh_access_admin_key)"; then
            OSLOGIN=$(gcloud compute instances describe "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" \
                --format="value(metadata.items.enable-oslogin)" 2>/dev/null || echo "")
            [ -z "$OSLOGIN" ] && OSLOGIN=$(gcloud compute project-info describe --project="$PROJECT_ID" \
                --format="value(commonInstanceMetadata.items.enable-oslogin)" 2>/dev/null || echo "")
            if [ "$(printf '%s' "$OSLOGIN" | tr '[:upper:]' '[:lower:]')" = true ]; then
                # Your own OS Login profile; nothing project-wide changes.
                gcloud compute os-login ssh-keys add --key-file="${ADMIN_KEY}.pub" --quiet >/dev/null 2>&1 \
                    && ADMIN_USER=$(gcloud compute os-login describe-profile --format="value(posixAccounts[0].username)" 2>/dev/null || echo "")
            else
                # This instance's own ssh-keys metadata, merged (other keys kept); never project-wide keys.
                ADMIN_USER="$(id -un | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"
                KEYS_TMP="$(mktemp)"
                gcloud compute instances describe "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" \
                    --format="value(metadata.items.ssh-keys)" 2>/dev/null > "$KEYS_TMP" || true
                if ! grep -qF "$(awk '{print $2}' "${ADMIN_KEY}.pub")" "$KEYS_TMP"; then
                    printf '%s:%s\n' "$ADMIN_USER" "$(cat "${ADMIN_KEY}.pub")" >> "$KEYS_TMP"
                    gcloud compute instances add-metadata "$VM_NAME" --zone="$ZONE" --project="$PROJECT_ID" \
                        --metadata-from-file=ssh-keys="$KEYS_TMP" --quiet >/dev/null 2>&1 || ADMIN_USER=""
                fi
                rm -f "$KEYS_TMP"
            fi
            if [ -n "$ADMIN_USER" ] && POLICY="$(ssh_access_admin_policy_script "$ADMIN_USER")" \
                && gcloud compute ssh "${ADMIN_USER}@${VM_NAME}" --zone="$ZONE" --project="$PROJECT_ID" \
                    --ssh-key-file="$ADMIN_KEY" --strict-host-key-checking=yes --command='sudo bash -s' \
                    -- -o IdentitiesOnly=yes <<< "$POLICY" 2>/dev/null | grep -q BIOAF_ADMIN_POLICY=applied \
                && gcloud compute ssh "${ADMIN_USER}@${VM_NAME}" --zone="$ZONE" --project="$PROJECT_ID" \
                    --ssh-key-file="$ADMIN_KEY" --strict-host-key-checking=yes --command=true \
                    -- -o IdentitiesOnly=yes -o PreferredAuthentications=publickey </dev/null >/dev/null 2>&1; then
                ADMIN_OK=true
            fi
        fi
        if [ "$ADMIN_OK" = true ]; then
            ADMIN_FP="$(ssh-keygen -lf "${ADMIN_KEY}.pub" | awk '{print $2}')"
            printf "admin_ssh_key: '{\"fingerprint\": \"%s\", \"account\": \"%s\", \"instance_id\": \"%s\"}'\n" \
                "$ADMIN_FP" "$ADMIN_USER" "$INSTANCE_ID" >> "$PREFILL_LOCAL"
            step "Administrator login as ${ADMIN_USER} now requires ${ADMIN_KEY} (${ADMIN_FP})" -- true
        else
            warn "The administrator key could not be required; the server's previous SSH login settings were kept."
        fi
    fi

    PROBE=unavailable
    [ "$HOST_KEYS" = true ] && PROBE="$(ssh_access_probe_gcp "$VM_NAME" "$ZONE" "$PROJECT_ID")"
    case "$PROBE" in
        succeeded) step "Recovery login check (temporary key through IAP)" -- true ;;
        unavailable) [ "$HOST_KEYS" = true ] && warn "The recovery login check could not start on this computer. bioAF shows Needs attention in Settings until it is checked." ;;
        *) warn "The recovery login check through IAP did not succeed (your account needs IAP tunnel and SSH access). bioAF shows Needs attention in Settings until it is fixed." ;;
    esac
    [ -n "$INSTANCE_ID" ] && ssh_access_prefill_probe "$PREFILL_LOCAL" "$INSTANCE_ID" gcp_iap "$PROBE"

    ACCESS_SHEET="${HOME}/.bioaf/access-gcp-${PROJECT_ID}-${VM_NAME}.txt"
    if ssh_access_write_sheet "$ACCESS_SHEET" gcp "$PROJECT_ID" "$REGION" "$ZONE" "${INSTANCE_ID:-unknown}" "$VM_NAME" "$PLACEMENT" "${ADMIN_USER:-}"; then
        ACCESS_URL="$(ssh_access_console_url gcp "$PROJECT_ID" "$ZONE" "$VM_NAME")"
    else
        ACCESS_SHEET=""
    fi
fi

gcp_print_restore_access() {
    [ -n "$ACCESS_URL" ] || return 0
    echo ""
    bold "  Restore SSH access (bookmark this; it works while bioAF is down):"
    green "     ${ACCESS_URL}"
    echo "     $(ssh_access_instruction gcp "$PLACEMENT")"
    [ "$PLACEMENT" = public ] && echo "     $(ssh_access_gcp_command "$VM_NAME" "$PROJECT_ID" "$ZONE")"
    echo "     Access sheet saved: ${ACCESS_SHEET}"
}

# ---------------------------------------------------------------------------
# Offer to finish the setup automatically: SCP the prefill, SSH in, clone
# bioAF, and run `./bioaf setup --prefill ...`. The user gets dropped into
# the same setup wizard with values already populated.
# ---------------------------------------------------------------------------
echo ""
bold "======================================"
bold "  GCP Infrastructure Ready"
bold "======================================"
echo ""

if [ -n "$VM_IP" ]; then
    echo "  VM external IP: $VM_IP"
    echo ""
    bold "  How would you like to finish setup?"
    echo ""
    echo "    1. Automatic -- I'll SSH in for you, clone bioAF, run setup,"
    echo "       and pre-populate the wizard with the values from this run."
    echo "    2. Manual    -- print a worksheet and you'll SSH in yourself."
    echo ""
    read -rp "  Choose (1 or 2): [1] " finish_choice
    finish_choice="${finish_choice:-1}"
fi

REMOTE_SETUP_SUCCEEDED=false

if [ "${finish_choice:-2}" = "1" ] && [ -n "$VM_IP" ]; then
    section "Auto-handoff: copying prefill and starting setup on the VM"
    # Copy the prefill into the VM's user home. /tmp would be readable by
    # other users on the same VM, so prefer ~/.bioaf-prefill.yaml.
    if step "Copy prefill to ${VM_NAME}:~/.bioaf-prefill.yaml" -- \
        gcloud compute scp "${PREFILL_LOCAL}" \
            "${VM_NAME}:~/.bioaf-prefill.yaml" \
            --zone="${ZONE}" --project="${PROJECT_ID}" --quiet; then
        :
    else
        warn "Failed to copy prefill to the VM; falling back to the worksheet."
        finish_choice=2
    fi
fi

# A trusted certificate for a public address (plan 03.5A); private installations upload their own.
TLS_REMOTE_STEP="true"
if [ "$USE_PUBLIC_IP" = true ]; then
    TLS_REMOTE_STEP='./bioaf tls-issue-ip || echo "HTTPS still uses the temporary certificate. Run ./bioaf tls-issue-ip on the server to retry."'
fi
if [ "${finish_choice:-2}" = "1" ] && [ -n "$VM_IP" ] && [ -f "${PREFILL_LOCAL}" ]; then
    echo ""
    echo "  Cloning bioAF and running setup on the VM. This will take a few minutes."
    echo "  You'll see the bioAF setup output stream below; the script ends with a"
    echo "  one-time setup code and the wizard URL."
    echo ""
    # Run setup non-interactively. The remote command:
    #   - clones bioAF (idempotent: skip if already there)
    #   - runs ./bioaf setup --prefill ~/.bioaf-prefill.yaml
    if gcloud compute ssh "${VM_NAME}" --zone="${ZONE}" --project="${PROJECT_ID}" --command='
set -euo pipefail
if [ ! -d "$HOME/bioAF/.git" ]; then
    git clone https://github.com/bioAF/bioAF.git "$HOME/bioAF"
fi
cd "$HOME/bioAF"
git pull --ff-only origin main 2>/dev/null || true
./bioaf setup --prefill "$HOME/.bioaf-prefill.yaml"
'"$TLS_REMOTE_STEP"'
'; then
        REMOTE_SETUP_SUCCEEDED=true
    else
        red "  Remote setup failed. Falling back to the worksheet so you can run it yourself."
    fi
fi

if [ "$REMOTE_SETUP_SUCCEEDED" = true ]; then
    echo ""
    bold "======================================"
    bold "  Done"
    bold "======================================"
    echo ""
    echo "  Open bioAF in your browser:"
    echo ""
    green "     https://${VM_IP}"
    echo ""
    dim "     (Your browser will show a certificate warning for the self-signed cert."
    dim "      This is expected. Click 'Advanced' then 'Proceed' to continue.)"
    echo ""
    echo "  Use the setup code printed above to finish in the wizard. The wizard"
    echo "  will already have your project, region, and service account values"
    echo "  pre-populated from this installer run."
    gcp_print_restore_access
    io_finish
    exit 0
fi

# ---------------------------------------------------------------------------
# Manual path: print the worksheet and walk the user through the steps.
# ---------------------------------------------------------------------------
echo ""
bold "  Manual Next Steps"
echo ""
if [ -n "$VM_IP" ]; then
    echo "  1. Copy the prefill file we generated locally to the VM:"
    echo ""
    green "     gcloud compute scp ${PREFILL_LOCAL} ${VM_NAME}:~/.bioaf-prefill.yaml \\"
    green "         --zone=${ZONE} --project=${PROJECT_ID}"
    echo ""
    echo "  2. SSH into your VM:"
    echo ""
    green "     gcloud compute ssh $VM_NAME --zone=$ZONE --project=$PROJECT_ID"
    echo ""
    echo "  3. On the VM, clone bioAF and run setup:"
    echo ""
    green "     git clone https://github.com/bioAF/bioAF.git"
    green "     cd bioAF"
    green "     ./bioaf setup --prefill ~/.bioaf-prefill.yaml"
    echo ""
    echo "  4. Open bioAF in your browser:"
    echo ""
    green "     https://$VM_IP"
    echo ""
    dim "     (Your browser will show a certificate warning for the self-signed cert."
    dim "      This is expected. Click 'Advanced' then 'Proceed' to continue.)"
else
    echo "  1. Copy the prefill file we generated locally to the VM:"
    echo ""
    green "     gcloud compute scp ${PREFILL_LOCAL} ${VM_NAME}:~/.bioaf-prefill.yaml \\"
    green "         --zone=${ZONE} --project=${PROJECT_ID}"
    echo ""
    echo "  2. SSH into your VM:"
    echo ""
    green "     gcloud compute ssh $VM_NAME --zone=$ZONE --project=$PROJECT_ID"
    echo ""
    echo "  3. On the VM, clone bioAF and run setup:"
    echo ""
    green "     git clone https://github.com/bioAF/bioAF.git"
    green "     cd bioAF"
    green "     ./bioaf setup --prefill ~/.bioaf-prefill.yaml"
fi

echo ""
bold "  Setup Worksheet"
bold "  ----------------"
echo ""
echo "  Prefill file (also embedded above):"
echo ""
green "     ${PREFILL_LOCAL}"
echo ""
echo "  Contents:"
echo ""
sed 's/^/     /' "${PREFILL_LOCAL}"
echo ""
dim "  The setup wizard will detect the VM's attached identity and skip the"
dim "  key-upload step. Pre-populated values come from the prefill file."
gcp_print_restore_access

io_finish
exit
}
