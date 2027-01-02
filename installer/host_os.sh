#!/usr/bin/env bash
# shellcheck shell=bash
# Host OS maintenance helpers for ./bioaf (dec-sec step 00). Sourcing defines functions and changes
# nothing. Needs SCRIPT_DIR, installer/host_os_policy.sh and installer/deployments.sh (deploy_state_dir).
#
#   ./bioaf host-os status [--json]    the read-only report (scripts/host_os_status.py)
#   ./bioaf host-os publish-status     the report into update-status/host-os.json for the backend
#   ./bioaf host-os policy-reconcile [--best-effort]
#                                      bioAF's automatic security-update drop-ins, when bioAF owns them
#   ./bioaf host-os set-owner bioaf|organization
#                                      who manages the host's automatic update configuration
#
# These are internal host operations run by bioAF's agents; no end user is asked to type them.

host_os_status_json() {
    python3 -I "$SCRIPT_DIR/scripts/host_os_status.py" --state-dir "$(deploy_state_dir)" \
        --policy "$(host_os_policy_json)"
}

_host_os_summary() {
    # Plain-language lines for an engineer at the terminal, from the JSON report on stdin.
    python3 -I -c '
import json, sys
r = json.load(sys.stdin)
o, e, u, rt = r["os"], r["eligibility"], r["updates"], r["runtime"]
label = lambda v: "Ubuntu %s LTS" % v if v else "unknown"
print("Operating system:   %s (%s), kernel %s" % (label(o["version"]) if o["id"] == "ubuntu" else (o["id"] or "unknown"), o["architecture"] or "unknown", o["kernel"] or "unknown"))
print("Standard support:   until %s (%s)" % (o["support_end"] or "unknown", o["support_state"]))
if e["state"] == "upgrade_available":
    print("Next step:          upgrade to %s" % label(e["next_target"]))
else:
    print("Upgrade:            %s" % e["state"].replace("_", " "))
fmt = lambda v: "unknown" if v is None else v
print("Updates managed by: %s" % u["owner"])
print("Security updates:   %s waiting" % fmt(u["security_pending"]))
print("Runtime updates:    %s" % (", ".join(u["deferred_pending"]) if u["deferred_pending"] else ("none" if u["deferred_pending"] is not None else "unknown")))
print("Restart required:   %s" % ("yes" if u["reboot_required"] else "no"))
print("Docker:             %s, %s image store" % (rt["engine"] or "unknown", rt["image_store"]))
if r["errors"]:
    print("Not observed:       %s" % ", ".join(r["errors"]))
'
}

host_os_publish_status() {
    # Replace update-status/host-os.json (0644: the backend reads it, possibly as another UID).
    local dir="$SCRIPT_DIR/update-status" tmp report
    report="$(host_os_status_json)" || return 1
    [ -d "$dir" ] || mkdir -m 755 "$dir" || return 1
    tmp="$(mktemp "$dir/.host-os.json.tmp.XXXXXX")" || return 1
    if printf '%s\n' "$report" > "$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$dir/host-os.json"; then
        # The update agent refreshes the status on an interval from this record (scripts/update-agent.sh).
        ( umask 077; mkdir -p "$SCRIPT_DIR/host-only" ) && date +%s > "$SCRIPT_DIR/host-only/host-os-status.last"
        return 0
    fi
    rm -f "$tmp"
    return 1
}

# ---------------------------------------------------------------------------
# Automatic security-update policy. bioAF owns three drop-ins when it manages updates; each goes through
# managed_file_reconcile (installer/managed_file.sh), so a file bioAF does not recognize is never replaced.
# ---------------------------------------------------------------------------
HOST_APT_CONF_DIR="${BIOAF_APT_CONF_DIR:-/etc/apt/apt.conf.d}"
HOST_NEEDRESTART_CONF_DIR="${BIOAF_NEEDRESTART_CONF_DIR:-/etc/needrestart/conf.d}"
HOST_APT_AUTO_FILE="52bioaf-auto-upgrades"
HOST_APT_UU_FILE="52bioaf-unattended-upgrades"
HOST_NEEDRESTART_FILE="50-bioaf.conf"
# APT keys whose value a later-sorting file would silently override.
HOST_POLICY_KEYS='Unattended-Upgrade::Automatic-Reboot|Unattended-Upgrade::Package-Blacklist|APT::Periodic::Unattended-Upgrade|APT::Periodic::Update-Package-Lists'

_host_state_file() { echo "$(deploy_state_dir)/host-maintenance.json"; }

_host_state() {
    # _host_state get-owner | set-owner <owner> | record <json-outcomes>: host-state/host-maintenance.json,
    # replaced atomically (0600 in the 0700 host-state directory).
    local dir
    dir="$(deploy_state_dir)"
    { [ -d "$dir" ] || mkdir -m 700 "$dir"; } || return 1
    python3 -I - "$(_host_state_file)" "$@" <<'PY'
import datetime, json, os, sys, tempfile
path, command, args = sys.argv[1], sys.argv[2], sys.argv[3:]
try:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        data = {}
except (OSError, ValueError):
    data = {}
if command == "get-owner":
    owner = data.get("updates_owner")
    print(owner if owner in ("bioaf", "organization", "conflict") else "unknown")
    sys.exit(0)
if command == "set-owner":
    data["updates_owner"] = args[0]
elif command == "record":
    data["policy"] = json.loads(args[0])
    data["reconciled_at"] = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
else:
    sys.exit(2)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".host-maintenance.")
with os.fdopen(fd, "w", encoding="utf-8") as handle:
    json.dump(data, handle, sort_keys=True)
    handle.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PY
}

_host_render_uu() {
    # The unattended-upgrades drop-in, rendered from the policy's deferred packages.
    local pkg
    printf '%s\n' '// bioAF host update policy (dec-sec step 00): no automatic reboot, and the container runtime is never' \
        '// upgraded unattended (its upgrade restarts every bioAF container). Ubuntu'"'"'s default security' \
        '// origins are kept as they are. Deferred packages are applied through browser-started maintenance.' \
        'Unattended-Upgrade::Automatic-Reboot "false";' 'Unattended-Upgrade::Package-Blacklist {'
    for pkg in $BIOAF_HOST_DEFERRED_PACKAGES; do
        printf '    "%s";\n' "$pkg"
    done
    printf '};\n'
}

_host_policy_validate_apt() { apt-config -c "$1" dump >/dev/null; }
_host_policy_validate_perl() { perl -c "$1" >/dev/null 2>&1; }
_host_policy_activate() { return 0; }  # APT and needrestart read their configuration on each run.

_host_policy_targets() {
    # One line per bioAF policy file: <identity> <template> <destination> <validate fn>.
    local work="$1"
    _host_render_uu > "$work/uu" || return 1
    printf '%s\t%s\t%s\t%s\n' apt-auto-upgrades "$SCRIPT_DIR/installer/host-policy/apt-auto-upgrades" \
        "$HOST_APT_CONF_DIR/$HOST_APT_AUTO_FILE" _host_policy_validate_apt
    printf '%s\t%s\t%s\t%s\n' apt-unattended-upgrades "$work/uu" "$HOST_APT_CONF_DIR/$HOST_APT_UU_FILE" \
        _host_policy_validate_apt
    if command -v needrestart >/dev/null 2>&1; then
        printf '%s\t%s\t%s\t%s\n' needrestart "$SCRIPT_DIR/installer/host-policy/needrestart.conf" \
            "$HOST_NEEDRESTART_CONF_DIR/$HOST_NEEDRESTART_FILE" _host_policy_validate_perl
    fi
}

_host_policy_override_elsewhere() {
    # Succeeds when a file sorting after bioAF's drop-ins sets one of the same keys.
    local file name
    for file in "$HOST_APT_CONF_DIR"/*; do
        [ -f "$file" ] || continue
        name="${file##*/}"
        case "$name" in "$HOST_APT_AUTO_FILE" | "$HOST_APT_UU_FILE") continue ;; esac
        [[ "$name" > "$HOST_APT_UU_FILE" ]] || continue
        if ${MF_PRIV:-} grep -Eq "$HOST_POLICY_KEYS" "$file" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

host_os_policy_reconcile() {
    # host_os_policy_reconcile [--best-effort]: bring bioAF's update policy files to this release when
    # bioAF owns update configuration; adopt ownership on a host where nothing conflicts. Never prompts
    # for a password. --best-effort (start) turns every failure into a warning.
    local best_effort=false owner work identity template dest validate state outcomes="" status=0 rendered
    [ "${1:-}" = "--best-effort" ] && best_effort=true
    MF_PRIV="sudo -n"
    if ! sudo -n true 2>/dev/null; then
        yellow "Automatic update settings could not be checked: this account cannot use sudo without a password."
        [ "$best_effort" = true ] && return 0
        return 1
    fi
    owner="$(_host_state get-owner)" || owner=unknown
    if [ "$owner" = organization ]; then
        return 0
    fi
    work="$(mktemp -d)" || return 1
    if ! _host_policy_targets "$work" > "$work/targets"; then
        rm -rf "$work"
        return 1
    fi

    if [ "$owner" = unknown ] || [ "$owner" = conflict ]; then
        # Adopt only where every target is absent or bioAF's, and nothing sorting later overrides the keys.
        local conflict=false
        while IFS=$'\t' read -r identity template dest validate; do
            rendered="$work/$identity.rendered"
            managed_file_render "$identity/v1" "$template" > "$rendered"
            state="$(_mf_state "$dest" "$rendered" "")"
            case "$state" in absent | current | known) ;; *) conflict=true ;; esac
        done < "$work/targets"
        _host_policy_override_elsewhere && conflict=true
        if [ "$conflict" = true ]; then
            _host_state set-owner conflict
            yellow "This host already has its own automatic update settings, so bioAF did not change them."
            yellow "In bioAF, choose whether bioAF or your organization manages updates (Settings > Host Maintenance)."
            rm -rf "$work"
            [ "$best_effort" = true ] && return 0
            return 0
        fi
        if [ "$owner" = unknown ]; then
            _host_state set-owner bioaf || { rm -rf "$work"; return 1; }
        else
            rm -rf "$work"
            return 0
        fi
    fi

    while IFS=$'\t' read -r identity template dest validate; do
        managed_file_reconcile "$identity/v1" "$template" "$dest" "" "$validate" _host_policy_activate \
            "$SCRIPT_DIR/host-only" || status=1
        outcomes="${outcomes:+$outcomes, }\"$identity\": \"${MF_OUTCOME:-install_failed}\""
    done < "$work/targets"
    rm -rf "$work"
    _host_state record "{${outcomes}}" || status=1
    if [ "$status" != 0 ]; then
        yellow "Some automatic update settings could not be brought to this release (above)."
        [ "$best_effort" = true ] && return 0
    fi
    return "$status"
}

host_os_set_owner() {
    case "${1:-}" in
        bioaf | organization) _host_state set-owner "$1" ;;
        *)
            red "The update owner must be bioaf or organization."
            return 1
            ;;
    esac
}

# ---------------------------------------------------------------------------
# The host maintenance agent's unit (scripts/host_maintenance_agent.py), reconciled like the update agent's.
# ---------------------------------------------------------------------------
HOST_MAINTENANCE_SERVICE="bioaf-host-maintenance"
HOST_MAINTENANCE_UNIT="${HOST_MAINTENANCE_UNIT:-/etc/systemd/system/bioaf-host-maintenance.service}"

_host_maintenance_validate() {
    local dir status=0
    dir=$(mktemp -d) || return 1
    cp "$1" "$dir/$HOST_MAINTENANCE_SERVICE.service" && systemd-analyze verify "$dir/$HOST_MAINTENANCE_SERVICE.service" || status=$?
    rm -rf "$dir"
    return "$status"
}

_host_maintenance_activate() {
    sudo -n systemctl daemon-reload && sudo -n systemctl enable "$HOST_MAINTENANCE_SERVICE" \
        && sudo -n systemctl restart "$HOST_MAINTENANCE_SERVICE"
}

host_maintenance_agent_reconcile() {
    # Install or bring the agent's unit to this checkout's template; an operator's own unit is kept.
    local work status=0
    update_agent_identity || return 1
    work=$(mktemp -d) || return 1
    if ! update_agent_render "$SCRIPT_DIR/docker/$HOST_MAINTENANCE_SERVICE.service" "$SCRIPT_DIR" \
        "$UPDATE_AGENT_USER" "$UPDATE_AGENT_GROUP" > "$work/unit"; then
        rm -rf "$work"
        return 1
    fi
    MF_PRIV="sudo -n" managed_file_reconcile host-maintenance-unit/v1 "$work/unit" "$HOST_MAINTENANCE_UNIT" "" \
        _host_maintenance_validate _host_maintenance_activate "$SCRIPT_DIR/host-only" || status=$?
    rm -rf "$work"
    case "$MF_OUTCOME" in
        installed | migrated | unchanged) return 0 ;;
        operator_managed)
            yellow "The host maintenance agent's unit is operator-managed; bioAF did not change it."
            return 0
            ;;
        *)
            yellow "The host maintenance agent's unit was not updated (${MF_OUTCOME})."
            return "$(( status == 0 ? 1 : status ))"
            ;;
    esac
}

host_maintenance_agent() {
    # host_maintenance_agent <keygen|enroll>: the fixed agent operations the backend may request.
    host_python_require || return 1
    python3 -I "$SCRIPT_DIR/scripts/host_maintenance_agent.py" "$1" "$SCRIPT_DIR"
}

ensure_host_maintenance() {
    # ensure_host_maintenance [--best-effort]: this release's host maintenance pieces, safe on every setup,
    # start and update: update policy where bioAF owns it, then a fresh status for the backend. Never
    # upgrades the operating system or reboots. --best-effort (start) never fails. A host without systemd
    # (a developer machine, a container) is not a managed host: nothing is checked or written.
    command -v systemctl >/dev/null 2>&1 || return 0
    host_python_require || { [ "${1:-}" = "--best-effort" ] && return 0; return 1; }
    local status=0
    host_os_policy_reconcile "$@" || status=1
    if ! host_maintenance_agent_reconcile; then
        yellow "The host maintenance agent could not be configured; browser maintenance stays unavailable until it is."
        [ "${1:-}" = "--best-effort" ] || status=1
    fi
    if ! host_os_publish_status; then
        yellow "The host status could not be published for bioAF; Settings > Host Maintenance shows it as unknown."
        [ "${1:-}" = "--best-effort" ] || status=1
    fi
    return "$status"
}

host_os_policy_release() {
    # When an administrator hands updates to the organization, bioAF's own files stop applying: each policy
    # file that is still exactly bioAF's (current or a known earlier version) is removed. A file anyone changed
    # is left as it is. Choosing bioAF again writes them back.
    #
    # One observation per file decides its ownership (review round 10, finding 4; round 11, finding 5): every file is
    # observed, classified and kept as a private snapshot before any is removed, and one that cannot be inspected
    # stops the handoff with all of them in place. Right before each removal the file must still be the one observed
    # (an operator edit made meanwhile is never deleted). A removal that fails restores every file already removed
    # from its snapshot. On success the snapshots stay in HOST_POLICY_RELEASE_WORK until the caller has recorded the
    # new owner (_host_policy_release_restore puts them back if that fails; _host_policy_release_done discards them).
    local work identity template dest validate rendered state snap observed n=0 status=0
    sudo -n true 2>/dev/null || return 1
    work="$( (umask 077; mktemp -d) )" || return 1
    if ! _host_policy_targets "$work" > "$work/targets"; then
        rm -rf "$work"
        return 1
    fi
    : > "$work/removable"
    while IFS=$'\t' read -r identity template dest validate; do
        n=$((n + 1))
        rendered="$work/$identity.rendered"
        snap="$work/snapshot.$n"
        managed_file_render "$identity/v1" "$template" > "$rendered"
        observed=$(MF_PRIV="sudo -n" _mf_observe "$dest" "$snap")
        state=$(_mf_classify "$snap" "$observed" "$rendered" "")
        case "$state" in
            current | known) printf '%s\t%s\t%s\n' "$dest" "$observed" "$snap" >> "$work/removable" ;;
            unreadable)
                red "bioAF's update settings file $dest could not be inspected, so updates were not handed over and no file was removed."
                status=1
                ;;
        esac
    done < "$work/targets"
    if [ "$status" -ne 0 ]; then
        rm -rf "$work"
        return 1
    fi
    : > "$work/removed"
    while IFS=$'\t' read -r dest observed snap; do
        if [ "$(MF_PRIV="sudo -n" _mf_identity "$dest")" != "$observed" ]; then
            red "$dest changed while updates were being handed over, so it was left as it is and nothing else was removed."
            status=1
            break
        fi
        # Recorded before the removal: a removal whose acknowledgement or readback fails may still have removed the
        # file, so the restore considers it too (review round 12, finding 3).
        printf '%s\t%s\t%s\n' "$dest" "$observed" "$snap" >> "$work/removed"
        if ! sudo -n rm -f "$dest" 2>/dev/null || [ "$(MF_PRIV="sudo -n" _mf_presence "$dest")" != absent ]; then
            red "bioAF's update settings file $dest could not be removed."
            status=1
            break
        fi
    done < "$work/removable"
    HOST_POLICY_RELEASE_WORK="$work"
    if [ "$status" -ne 0 ]; then
        if _host_policy_release_restore; then _host_policy_release_done; else _host_policy_release_done keep; fi
        return 1
    fi
    return 0
}

_host_policy_release_restore() {
    # Put back every policy file the last release removed, from its snapshot, confirmed by its identity. Fails,
    # naming the file, when one cannot be restored (choosing bioAF again writes it from its template).
    local dest observed snap status=0
    [ -n "${HOST_POLICY_RELEASE_WORK:-}" ] && [ -f "$HOST_POLICY_RELEASE_WORK/removed" ] || return 0
    # The restore keeps the same ownership rule as the removal (review round 12, finding 3): a file is written back
    # only where the destination is confirmed absent; one still holding bioAF's file needs nothing; one anyone
    # replaced meanwhile is never overwritten; one that cannot be observed is reported.
    local current
    while IFS=$'\t' read -r dest observed snap; do
        current=$(MF_PRIV="sudo -n" _mf_identity "$dest")
        case "$current" in
            "$observed") continue ;;
            absent) ;;
            unreadable)
                red "bioAF's update settings file $dest could not be checked, so it was not restored; choose bioAF in Settings > Host Maintenance to write it again."
                status=1; continue ;;
            *)
                red "$dest was replaced while updates were being handed over, so bioAF left the new file as it is."
                status=1; continue ;;
        esac
        # The snapshot must still be the bytes observed before anything is copied from it (review round 13, finding
        # 5); a changed one is never put in place.
        if [ "$(_mf_sha256 < "$snap" 2>/dev/null)" != "$observed" ]; then
            red "The saved copy of $dest changed, so it was not restored; choose bioAF in Settings > Host Maintenance to write it again."
            status=1; continue
        fi
        if ! { sudo -n cp "$snap" "$dest" && sudo -n chmod 644 "$dest"; } 2>/dev/null \
            || [ "$(MF_PRIV="sudo -n" _mf_identity "$dest")" != "$observed" ]; then
            red "bioAF's update settings file $dest could not be restored; choose bioAF in Settings > Host Maintenance to write it again."
            status=1
        fi
    done < "$HOST_POLICY_RELEASE_WORK/removed"
    return "$status"
}

_host_policy_release_done() {
    # Discard the snapshots once the outcome is settled; with "keep", an unresolved restore keeps them as evidence and
    # says where (review round 13, finding 5).
    if [ "${1:-}" = keep ] && [ -n "${HOST_POLICY_RELEASE_WORK:-}" ]; then
        yellow "The saved copies of bioAF's update settings are kept in $HOST_POLICY_RELEASE_WORK."
    elif [ -n "${HOST_POLICY_RELEASE_WORK:-}" ]; then
        rm -rf "$HOST_POLICY_RELEASE_WORK"
    fi
    HOST_POLICY_RELEASE_WORK=""
}

_host_policy_release_undo() {
    # _host_policy_release_undo <owner read before the handoff>: the handoff did not complete, and the persisted owner
    # decides (review round 13, finding 5; round 14, finding 6). An owner record that reads back as the organization
    # stands (its write landed though its acknowledgement was lost), and bioAF's files stay removed. The files are
    # restored only when the record reads back successfully and unchanged from before the handoff, which shows the
    # write did not land. Anything else leaves every file as it is now, keeps the saved copies, and says so.
    local before="$1" persisted
    if ! persisted=$(_host_state get-owner 2>/dev/null); then persisted=""; fi
    if [ "$persisted" = organization ]; then
        yellow "The new update owner was recorded though its confirmation was lost; the organization now manages updates."
        _host_policy_release_done
        return 0
    fi
    # Restoring is only right when bioAF is affirmatively still the owner (review round 14, finding 6): an owner record
    # that cannot be read back, or reads as anything else, leaves every file as it is now, keeps the saved copies and
    # says the ownership is unresolved.
    # Only bioAF's own ownership, read before the handoff and read back unchanged, authorizes putting its files back:
    # "unknown" is never confirmation, even read twice (review round 15, finding 6), and "conflict" means an operator's
    # settings were found, which the normal reconcile defers to (review round 16, finding 7).
    if [ "$before" != bioaf ] || [ "$persisted" != bioaf ]; then
        red "The update owner could not be confirmed after the handoff failed, so bioAF restored nothing. Check Settings > Host Maintenance and choose the owner again."
        _host_policy_release_done keep
        return 1
    fi
    if _host_policy_release_restore; then
        red "The new update owner could not be recorded, so bioAF's update settings were put back."
        _host_policy_release_done
    else
        red "The new update owner could not be recorded, and some of bioAF's update settings could not be restored (above)."
        _host_policy_release_done keep
    fi
    return 1
}

host_updates_by() {
    # host_updates_by <bioaf|organization>: the fixed update-agent operations the backend may request.
    host_python_require || return 1
    # The organization takes over only once bioAF's own files no longer apply: if they could not be removed,
    # bioAF stays the owner (its settings are still in effect) and the failure is reported.
    local status=0
    if [ "$1" = organization ]; then
        local before_owner
        before_owner=$(_host_state get-owner 2>/dev/null) || before_owner=""
        if host_os_policy_release; then
            # The new owner is recorded only with bioAF's files gone; if it cannot be, they are put back and bioAF
            # stays the owner (review round 11, finding 5).
            if host_os_set_owner organization; then
                _host_policy_release_done
            else
                _host_policy_release_undo "$before_owner" || status=1
            fi
        else
            status=1
        fi
    else
        host_os_set_owner "$1" || return 1
        # A file someone else changed is never overwritten; that shows as the policy state in the status.
        host_os_policy_reconcile || true
    fi
    host_os_publish_status || status=1
    return "$status"
}

cmd_host_os() {
    local sub="${1:-status}"
    shift || true
    host_python_require || exit 1
    case "$sub" in
        status)
            if [ "${1:-}" = "--json" ]; then
                host_os_status_json
            else
                host_os_status_json | _host_os_summary
            fi
            ;;
        publish-status) host_os_publish_status ;;
        policy-reconcile) host_os_policy_reconcile "$@" ;;
        set-owner) host_os_set_owner "$@" ;;
        step) host_maintenance_step "$@" ;;
        *)
            red "Unknown host-os command: $sub"
            exit 1
            ;;
    esac
}
