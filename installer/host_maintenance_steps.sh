#!/usr/bin/env bash
# shellcheck shell=bash
# Fixed host maintenance steps (dec-sec step 00): `./bioaf host-os step <name> <operation> ...`.
# Run only by the host maintenance agent for one browser-started maintenance operation; never typed by a
# user. Each step checks that the open journal (scripts/host_maintenance_journal.py) belongs to its
# operation, is safe to repeat, and reports through its exit status:
#   0 done   2 usage   3 refused or blocking (with a reason)   4 unknown (cannot be checked)
#   10 the host must reboot before the next step
# Sourced by ./bioaf after installer/host_os.sh; defines functions only.

# shellcheck disable=SC2034  # the full exit-status contract, used by later steps and the agent
HM_EX_OK=0
HM_EX_USAGE=2
HM_EX_REFUSED=3
# shellcheck disable=SC2034
HM_EX_UNKNOWN=4
# shellcheck disable=SC2034
HM_EX_REBOOT=10
HM_READINESS_MAX_AGE=30
HM_MIN_FREE_BYTES=$((5 * 1024 * 1024 * 1024))
HM_MIN_FREE_PERCENT=15
HM_MIN_INODE_PERCENT=10

_hm_journal() {
    local command="$1"
    shift
    python3 -I "$SCRIPT_DIR/scripts/host_maintenance_journal.py" "$command" "$(deploy_state_dir)" "$@"
}

_hm_owned() {
    # _hm_owned <operation>: the open journal belongs to this operation.
    local current
    current="$(_hm_journal get 2>/dev/null | python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("operation_id",""))' 2>/dev/null)"
    if [ -z "$current" ] || [ "$current" != "$1" ]; then
        echo "No maintenance journal for operation $1 is open on this host."
        return 1
    fi
}

_hm_phase() { _hm_journal set "$1" phase "$2" >/dev/null; }

_hm_os_version() {
    local file="${BIOAF_HOST_ROOT:-}/etc/os-release" id="" version=""
    [ -r "$file" ] || return 1
    id="$(sed -n 's/^ID=//p' "$file" | tr -d '"' | head -n 1)"
    version="$(sed -n 's/^VERSION_ID=//p' "$file" | tr -d '"' | head -n 1)"
    [ "$id" = ubuntu ] || return 1
    printf '%s\n' "$version"
}

_hm_stages() {
    # _hm_stages <current> <target>: the adjacent LTS stages from current to target, comma-separated.
    local release="$1" target="$2" stages="" next
    while [ "$release" != "$target" ]; do
        next="$(host_os_next_target "$release")" || return 1
        [ -n "$next" ] || return 1
        stages="${stages:+$stages,}$next"
        release="$next"
    done
    [ -n "$stages" ] || return 1
    printf '%s\n' "$stages"
}

_hm_space_ok() {
    # _hm_space_ok <path>: free bytes >= max(5 GiB, 15% of the filesystem).
    local line total avail floor
    line="$(df -P -B1 "$1" 2>/dev/null | awk 'NR==2 {print $2, $4}')" || return 1
    read -r total avail <<< "$line"
    [[ "$total" =~ ^[0-9]+$ ]] && [[ "$avail" =~ ^[0-9]+$ ]] || return 1
    floor=$((total * HM_MIN_FREE_PERCENT / 100))
    [ "$floor" -gt "$HM_MIN_FREE_BYTES" ] || floor=$HM_MIN_FREE_BYTES
    [ "$avail" -ge "$floor" ]
}

_hm_inodes_ok() {
    local line total free
    line="$(df -P -i "$1" 2>/dev/null | awk 'NR==2 {print $2, $4}')" || return 1
    read -r total free <<< "$line"
    [[ "$total" =~ ^[0-9]+$ ]] && [[ "$free" =~ ^[0-9]+$ ]] || return 1
    [ "$total" -eq 0 ] && return 0
    [ $((free * 100 / total)) -ge "$HM_MIN_INODE_PERCENT" ]
}

hm_step_preflight() {
    # hm_step_preflight <operation> <target>: read-only checks. Prints {"ok", "stages", "blockers"}.
    local operation="$1" target="$2" current arch stages="" root state op
    local -a blockers=()
    arch="$(dpkg --print-architecture 2>/dev/null || true)"
    [ "$arch" = "$BIOAF_HOST_OS_ARCH" ] || blockers+=(unsupported_architecture)
    if ! current="$(_hm_os_version)" || ! host_os_release_supported "$current"; then
        blockers+=(unsupported_release)
    elif [ "$current" = "$target" ]; then
        blockers+=(already_current)
    elif ! stages="$(_hm_stages "$current" "$target")"; then
        blockers+=(unsupported_target)
    fi
    [ -z "$(sudo -n dpkg --audit 2>/dev/null)" ] || blockers+=(packages_unhealthy)
    root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
    for path in / ${root:+"$root"}; do
        _hm_space_ok "$path" || { blockers+=(disk_space_low); break; }
    done
    _hm_inodes_ok / || blockers+=(inodes_low)
    [ ! -e "$(key_recovery_marker)" ] || blockers+=(key_recovery_unfinished)
    [ ! -e "$(release_unknown_marker)" ] || blockers+=(release_unknown)
    read -r state op _ <<< "$(host_maintenance_state)"
    case "$state" in
        none | completed) ;;
        active) [ "$op" = "$operation" ] || blockers+=(maintenance_open) ;;
        *) blockers+=(maintenance_open) ;;
    esac
    python3 -I -c '
import json, sys
stages = [s for s in sys.argv[1].split(",") if s]
blockers = sys.argv[2:]
print(json.dumps({"ok": not blockers, "stages": stages, "blockers": blockers}))
' "$stages" ${blockers[@]+"${blockers[@]}"}
    [ "${#blockers[@]}" -eq 0 ] || return "$HM_EX_REFUSED"
}

hm_step_begin() {
    # hm_step_begin <operation> <kind> <target>: open the journal for the computed stages.
    local operation="$1" kind="$2" target="$3" current stages
    current="$(_hm_os_version)" || { echo "This host's release could not be read."; return "$HM_EX_REFUSED"; }
    if [ "$kind" = os_upgrade ]; then
        stages="$(_hm_stages "$current" "$target")" || { echo "No supported path to $target."; return "$HM_EX_REFUSED"; }
    else
        stages="$current"
    fi
    _hm_journal begin "$operation" "$kind" "$target" "$stages" || return "$HM_EX_REFUSED"
    _hm_phase "$operation" preflight
}

_hm_backend_admission() {
    # _hm_backend_admission <admission-close|admission-reopen> <operation>
    $DC exec -T backend python -m app.cli.host_maintenance "$1" "$2"
}

hm_step_close_admission() {
    local operation="$1"
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    _hm_backend_admission admission-close "$operation" || {
        echo "bioAF could not close admission of new work."
        return "$HM_EX_REFUSED"
    }
    ensure_update_gate_dir && : > "$(launch_gate_marker)"
    _hm_phase "$operation" draining
}

hm_step_readiness() {
    # hm_step_readiness <operation>: 0 ready; 3 blocking (items printed); 4 unknown (missing, stale, other).
    local operation="$1"
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    python3 -I - "$SCRIPT_DIR/update-status/host-maintenance-readiness.json" "$operation" "$HM_READINESS_MAX_AGE" <<'PY'
import datetime, json, sys
path, operation, max_age = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    computed = datetime.datetime.fromisoformat(data["computed_at"])
except (OSError, ValueError, KeyError, TypeError):
    print("Readiness is not available yet.")
    sys.exit(4)
age = (datetime.datetime.now(datetime.timezone.utc) - computed).total_seconds()
if data.get("schema") != 1 or data.get("operation_id") != operation or age > max_age or age < -5:
    print("Readiness is not current for this operation.")
    sys.exit(4)
if data.get("ready") is True:
    print("Ready: nothing is running that the maintenance would interrupt.")
    sys.exit(0)
for category in data.get("categories", []):
    if category.get("state") != "clear":
        items = category.get("items") or [category.get("reason") or category.get("state")]
        for item in items:
            print(f"{category.get('name')}: {item}")
sys.exit(3)
PY
}

hm_step_refuse() {
    # hm_step_refuse <operation> <reason>: before any change, give bioAF back to its users.
    local operation="$1" reason="${2:-refused}"
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    _hm_backend_admission admission-reopen "$operation" || {
        echo "bioAF could not reopen admission; the maintenance stays recorded."
        return "$HM_EX_REFUSED"
    }
    rm -f "$(launch_gate_marker)"
    _hm_journal set "$operation" reason "$reason" >/dev/null 2>&1 || true
    _hm_journal discard "$operation" || return "$HM_EX_REFUSED"
}

host_maintenance_step() {
    local name="${1:-}"
    shift || true
    host_python_require || return 1
    case "$name" in
        preflight) [ $# -eq 2 ] && hm_step_preflight "$@" ;;
        begin) [ $# -eq 3 ] && hm_step_begin "$@" ;;
        close-admission) [ $# -eq 1 ] && hm_step_close_admission "$@" ;;
        readiness) [ $# -eq 1 ] && hm_step_readiness "$@" ;;
        refuse) [ $# -eq 2 ] && hm_step_refuse "$@" ;;
        *)
            red "Unknown host maintenance step: $name"
            return "$HM_EX_USAGE"
            ;;
    esac
}
