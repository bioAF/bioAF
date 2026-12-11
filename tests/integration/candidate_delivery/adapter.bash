# shellcheck shell=bash
# Test-only S7 candidate delivery (dec-sec step 05). NEVER shipped and never part of a normal installation.
#
# Sourced by a baseline ./bioaf patched with inject.sh, and only when BIOAF_TEST_ARTIFACT_SOURCE names a directory
# staged by package.sh (manifest.json, verify.py, images/*.tar, source.bundle). It replaces exactly the released
# updater's delivery inputs:
#   - release discovery: get_latest_github_version answers the staged candidate version;
#   - image availability: verify_image_available checks the staged archive (0 available, 1 missing, 2 check failed);
#   - the candidate image pull: $DC_PULL loads each verified archive with docker load and checks the loaded image;
#     a pull for any other tag still runs the release's own registry pull;
#   - the Git fetch source: a verified bundle answers fetches of origin (url.<bundle>.insteadOf, environment only).
# Everything else the update does (backup, locks, settings preflight, Work Node gate, schema upgrade, readiness,
# status) is the baseline's own code. A failed check fails closed: nothing is loaded and the update stops. A bundle that
# cannot be verified or installed stops ./bioaf while it loads, before any update starts.

_bioaf_candidate_dir="$BIOAF_TEST_ARTIFACT_SOURCE"
_bioaf_candidate_verify() { python3 -I "$_bioaf_candidate_dir/verify.py" --dir "$_bioaf_candidate_dir" "$@"; }

get_latest_github_version() {
    local version
    version="$(_bioaf_candidate_verify version)" || {
        red "ERROR: The staged test candidate could not be read."
        exit 1
    }
    echo "$version"
}

verify_image_available() {
    _bioaf_candidate_verify image "$1" "$2"
}

_bioaf_candidate_release_pull="$DC_PULL"

bioaf_candidate_pull() {
    local candidate service repo archive
    candidate="v$(_bioaf_candidate_verify version)" || return 1
    if [ "${BIOAF_IMAGE_TAG:-}" != "$candidate" ]; then
        # shellcheck disable=SC2086 # the release's own pull command, word-split as the release splits it
        $_bioaf_candidate_release_pull "$@"
        return $?
    fi
    for service in "$@"; do
        case "$service" in
            backend) repo=bioaf/bioaf-backend ;;
            backend-init) repo=bioaf/bioaf-backend-init ;;
            frontend) repo=bioaf/bioaf-frontend ;;
            *) echo "The staged test candidate has no image for service $service." >&2; return 1 ;;
        esac
        archive="$(_bioaf_candidate_verify archive "$repo")" || return 1
        docker load -i "$archive" >/dev/null || return 1
        docker image inspect "ghcr.io/$repo:$candidate" | _bioaf_candidate_verify loaded "$repo" || return 1
    done
}
DC_PULL=bioaf_candidate_pull

# The candidate's source must come from its verified bundle, never silently from the normal origin: any failure here
# stops ./bioaf before it does anything.
_bioaf_candidate_stop() {
    echo "ERROR: test candidate delivery: $*; stopping before any update." >&2
    exit 1
}
_bioaf_candidate_bundle="$(_bioaf_candidate_verify bundle)" ||
    _bioaf_candidate_stop "the staged Git bundle is missing or failed its checksum"
_bioaf_candidate_origin="$(git -C "$SCRIPT_DIR" remote get-url origin 2>/dev/null)" ||
    _bioaf_candidate_stop "this checkout has no origin remote to redirect to the bundle"
[ -z "${GIT_CONFIG_COUNT:-}" ] ||
    _bioaf_candidate_stop "GIT_CONFIG_COUNT is already set, so the bundle redirect cannot be installed"
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="url.$_bioaf_candidate_bundle.insteadOf" \
    GIT_CONFIG_VALUE_0="$_bioaf_candidate_origin"
