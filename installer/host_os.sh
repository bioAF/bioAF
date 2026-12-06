#!/usr/bin/env bash
# shellcheck shell=bash
# Host OS maintenance helpers for ./bioaf (dec-sec step 00). Sourcing defines functions and changes
# nothing. Needs SCRIPT_DIR, installer/host_os_policy.sh and installer/deployments.sh (deploy_state_dir).
#
#   ./bioaf host-os status [--json]    the read-only report (scripts/host_os_status.py)
#   ./bioaf host-os publish-status     the report into update-status/host-os.json for the backend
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
        return 0
    fi
    rm -f "$tmp"
    return 1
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
        *)
            red "Unknown host-os command: $sub"
            exit 1
            ;;
    esac
}
