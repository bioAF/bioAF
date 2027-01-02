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
    # A release upgrade must move Docker's source to the new release; bioAF does that only for its own source.
    [ "$(_hm_docker_source)" != custom ] || blockers+=(docker_source_custom)
    [ -z "${HM_DEPLOYMENT_BUSY:-}" ] || blockers+=(deployment_in_progress)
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
    # The backend refuses new launches with the maintenance message; the update's Work Node gate
    # (update-gate/, answered by nginx as "bioAF is updating") is the update's alone and is not used here.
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
    # hm_step_refuse <operation> <reason>: end the operation without changing the host further and give bioAF
    # back to its users. Decided first, before anything is reopened:
    # - nothing changed yet: bioAF restarts if it was stopped, the journal is discarded;
    # - an earlier stage completed and was validated, and the current stage has not changed anything yet: bioAF
    #   restarts on that release, what maintenance held or paused is released, and the journal closes as
    #   completed with the reason (the host stays on the release it reached);
    # - the host may be part-way through a change: refused, nothing reopened (Resume or Restore).
    local operation="$1" reason="${2:-refused}" phase mutated
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    phase="$(_hm_get phase)"
    mutated="$(_hm_get mutated)"
    if [ "$phase" = completed ]; then
        return 0
    fi
    if [ "$mutated" = True ]; then
        case "$phase" in
            stage_complete | quiescing | bundling | snapshotting | recovery_verified) ;;
            *)
                echo "The server may be part-way through a change, so maintenance stays open; resume or restore it."
                return "$HM_EX_REFUSED"
                ;;
        esac
    fi
    case "$phase" in
        quiescing | bundling | snapshotting | recovery_verified)
            # Services were stopped for the recovery point: bring bioAF back first.
            if ! ( BIOAF_MAINTENANCE_OPERATION="$operation" cmd_start ) >/dev/null 2>&1; then
                echo "bioAF could not be started again; the maintenance stays recorded."
                return "$HM_EX_REFUSED"
            fi
            ;;
    esac
    # Work reopens only when bioAF is ready, on every path; otherwise the operation stays open and can be
    # resumed (this step runs again).
    if ! wait_for_backend_ready >/dev/null 2>&1; then
        echo "bioAF is not ready, so new work was not reopened; the maintenance stays recorded."
        return "$HM_EX_REFUSED"
    fi
    _hm_release_host "$operation" || return "$HM_EX_REFUSED"
    _hm_journal set "$operation" reason "$reason" >/dev/null 2>&1 || true
    if [ "$mutated" = True ]; then
        _hm_journal close "$operation" || return "$HM_EX_REFUSED"
    else
        _hm_journal discard "$operation" || return "$HM_EX_REFUSED"
    fi
    host_os_publish_status >/dev/null 2>&1 || true
}

# ---------------------------------------------------------------------------
# Steps that prepare and change the host. Paths under / honor BIOAF_HOST_ROOT (tests).
# ---------------------------------------------------------------------------
HM_APT_WAIT_SECONDS="${HM_APT_WAIT_SECONDS:-600}"
HM_UPGRADE_POLL_SECONDS="${HM_UPGRADE_POLL_SECONDS:-30}"
HM_UPGRADE_STALL_SECONDS="${HM_UPGRADE_STALL_SECONDS:-2700}"
HM_SERVICES_STOP_ORDER="nginx frontend notebook-gateway backend db"
HM_PAUSED_UNITS="apt-daily.timer apt-daily-upgrade.timer bioaf-update-agent"
HM_UPGRADE_DROPIN="/etc/apt/apt.conf.d/99bioaf-release-upgrade"
HM_PROMPT_PATTERN='Configuration file .* ==> Modified|conffile-prompt|\(Y/I/N/O/D/Z\)'

_hm_root() { printf '%s%s\n' "${BIOAF_HOST_ROOT:-}" "$1"; }

_hm_get() {
    # _hm_get <field>: one journal field as text (JSON for structured fields).
    _hm_journal get 2>/dev/null | python3 -I -c '
import json, sys
v = json.load(sys.stdin).get(sys.argv[1])
print(json.dumps(v) if isinstance(v, (dict, list)) else ("" if v is None else v))' "$1"
}

_hm_fail() {
    # _hm_fail <operation> <phase> <reason> <message>: record the outcome and report it.
    _hm_journal set "$1" reason "$3" >/dev/null 2>&1 || true
    _hm_phase "$1" "$2" || true
    echo "$4"
    return "$HM_EX_REFUSED"
}

_hm_write_root_file() {
    # _hm_write_root_file <path> < content: replace a system file (root-owned, 0644).
    local path
    path="$(_hm_root "$1")"
    sudo -n mkdir -p "$(dirname "$path")" && sudo -n tee "$path" >/dev/null && sudo -n chmod 644 "$path"
}

_hm_runtime() {
    # Prints: engine store data_root (from docker info), the store from the one strict shared classifier
    # (scripts/docker_runtime.py): containerd, classic or unknown. Fails if Docker gave no readable answer.
    docker info --format '{{json .}}' 2>/dev/null | python3 -I "$SCRIPT_DIR/scripts/docker_runtime.py" maintenance-fields
}

_hm_package_manager_state() {
    # Prints busy | idle | unknown. busy: apt, dpkg or an unattended upgrade holds one of the locks they take.
    # Checked by lock, not by process name (unattended-upgrades' always-running shutdown helper is named like
    # the upgrader itself). Taking a lock that is free only probes it; it is released at once. A lock file that
    # does not exist is not held; one that cannot be opened, or a probe that cannot run, is unknown.
    local answer
    answer="$(sudo -n python3 -I -c '
import errno, fcntl, os, sys
for path in sys.argv[1:]:
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        continue
    except OSError:
        print("unknown")
        sys.exit(0)
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        print("busy" if exc.errno in (errno.EAGAIN, errno.EACCES) else "unknown")
        sys.exit(0)
    finally:
        os.close(fd)
print("idle")' "$(_hm_root /var/lib/dpkg/lock-frontend)" "$(_hm_root /var/lib/dpkg/lock)" \
        "$(_hm_root /var/lib/apt/lists/lock)" "$(_hm_root /var/cache/apt/archives/lock)" 2>/dev/null)"
    case "$answer" in
        busy | idle) echo "$answer" ;;
        *) echo unknown ;;
    esac
}

_hm_stop_services() {
    local svc
    for svc in $HM_SERVICES_STOP_ORDER; do
        $DC stop "$svc" >/dev/null 2>&1 || true
    done
}

_hm_still_running() {
    # _hm_still_running <service...>: print those Compose reports running, and those it could not report on
    # (marked "(unknown)"): a failed lookup is never taken as stopped.
    local svc ids
    for svc in "$@"; do
        if ! ids="$($DC ps -q --status running "$svc" 2>/dev/null)"; then
            printf '%s(unknown) ' "$svc"
        elif [ -n "$ids" ]; then
            printf '%s ' "$svc"
        fi
    done
}

_hm_stop_app_services() {
    # Everything but the database, verified: nothing can change bioAF's data any more, and the database stays up
    # for the backup and the evidence. Prints the services that did not stop and fails if there are any.
    local svc app=() still
    for svc in $HM_SERVICES_STOP_ORDER; do
        [ "$svc" = db ] && continue
        app+=("$svc")
        $DC stop "$svc" >/dev/null 2>&1 || true
    done
    still="$(_hm_still_running "${app[@]}")"
    [ -z "$still" ] || { printf '%s' "$still"; return 1; }
}

_hm_database_only() {
    # Start the database alone and wait until it accepts connections.
    local tries=0
    compose_up -d db >/dev/null || return 1
    until $DC exec -T db pg_isready -U bioaf >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "$tries" -lt "${HM_DB_READY_TRIES:-60}" ] || return 1
        sleep 2
    done
}

_hm_evidence_cli() {
    # A one-off backend container (no other service started) runs the evidence CLI against the database.
    $DC run --rm --no-deps -T backend python -m app.cli.host_maintenance "$@"
}

_hm_restore_units() {
    # Start the units quiesce paused that were active before, in the order they were paused.
    local units
    # shellcheck disable=SC2086  # fixed unit names
    units="$(_hm_get prior_services | python3 -I -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    data = {}
print(" ".join(u for u in sys.argv[1:] if isinstance(data.get(u), dict) and data[u].get("active") == "active"))' \
        $HM_PAUSED_UNITS 2>/dev/null)"
    if [ -n "$units" ]; then
        # shellcheck disable=SC2086  # fixed unit names recorded by quiesce
        sudo -n systemctl start $units >/dev/null 2>&1 || true
    fi
}

hm_step_quiesce() {
    # hm_step_quiesce <operation>: verified DB backup, record runtime and prior services, stop everything.
    local operation="$1" stage waited=0 tag runtime engine store root units_json unit evidence still
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    stage="$(_hm_get stage)"
    _hm_phase "$operation" quiescing
    while :; do
        case "$(_hm_package_manager_state)" in
            idle) break ;;
            busy) ;;
            *)
                echo "Package activity on the server could not be checked, so maintenance did not continue."
                return "$HM_EX_REFUSED"
                ;;
        esac
        if [ "$waited" -ge "$HM_APT_WAIT_SECONDS" ]; then
            echo "A package manager is still running on the server, so maintenance did not continue."
            return "$HM_EX_REFUSED"
        fi
        sleep 2
        waited=$((waited + 2))
    done
    # Validation must be able to prove Docker's image store is unchanged, so a store that cannot be read or
    # recognized refuses here, before anything is stopped.
    if ! runtime="$(_hm_runtime)"; then
        echo "Docker did not answer, so maintenance did not continue."
        return "$HM_EX_REFUSED"
    fi
    read -r engine store root <<< "$runtime"
    if [ "$store" = unknown ]; then
        echo "Docker's image store could not be recognized, so maintenance did not continue."
        return "$HM_EX_REFUSED"
    fi
    # Settle first: with everything but the database stopped, no save can land after the backup and the
    # evidence, so both describe exactly what the recovery point will hold. (If this step refuses from here on,
    # the refuse step starts bioAF again.)
    if ! still="$(_hm_stop_app_services)"; then
        echo "These bioAF services did not stop: ${still% }. Maintenance did not continue."
        return "$HM_EX_REFUSED"
    fi
    ensure_backups_dir >/dev/null 2>&1 || true
    if ! backup_database "$SCRIPT_DIR/backups/bioaf_pre_maintenance_${operation}_${stage}.sql.gz"; then
        echo "The database backup failed, so maintenance did not continue."
        return "$HM_EX_REFUSED"
    fi
    # Evidence of what bioAF serves, from that settled state, so validation after the upgrade or a restore can
    # prove it serves the same data. A baseline with a failed check is refused (the CLI exits non-zero).
    if ! evidence="$(_hm_evidence_cli evidence "$operation" 2>/dev/null)" \
        || ! _hm_journal record "$operation" evidence "$evidence" >/dev/null \
        || ! _hm_journal record "$operation" host_evidence "$(_hm_host_evidence)" >/dev/null; then
        echo "bioAF's data could not be recorded before maintenance, so maintenance did not continue."
        return "$HM_EX_REFUSED"
    fi
    # The pinned release, from the one pin reader (review round 16, finding 3).
    deploy_read_pin
    tag="$DEPLOY_PIN"
    [ -z "$tag" ] || _hm_journal set "$operation" pinned_tag "$tag" >/dev/null
    [ -z "$engine" ] || _hm_journal set "$operation" engine "$engine" >/dev/null
    _hm_journal set "$operation" image_store "$store" >/dev/null
    [ -z "$root" ] || _hm_journal set "$operation" data_root "$root" >/dev/null
    units_json="{"
    for unit in $HM_PAUSED_UNITS; do
        units_json="${units_json}$( [ "$units_json" = "{" ] || printf ', ')\"$unit\": {\"enabled\": \"$(systemctl is-enabled "$unit" 2>/dev/null | head -n 1)\", \"active\": \"$(systemctl is-active "$unit" 2>/dev/null | head -n 1)\"}"
    done
    _hm_journal record "$operation" prior_services "${units_json}}" >/dev/null
    # shellcheck disable=SC2086  # fixed unit names
    sudo -n systemctl stop $HM_PAUSED_UNITS >/dev/null 2>&1 || true
    $DC stop db >/dev/null 2>&1 || true  # the rest stopped before the backup
    if [ -n "$(_hm_still_running db)" ]; then
        echo "bioAF's database did not stop. Maintenance did not continue."
        return "$HM_EX_REFUSED"
    fi
    sync
}

hm_step_bundle() {
    # hm_step_bundle <operation> <recovery-public-key>: the encrypted recovery bundle for this stage.
    # Encrypt-then-MAC: AES-256-CTR and HMAC-SHA256 with fresh random keys, both keys wrapped together with
    # RSA-OAEP-SHA256 to the recovery boundary's public key. The host never holds the decryption key.
    local operation="$1" pub="$2" stage dir base work paths=() rel
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    # Only after quiesce completed: its evidence is recorded and bioAF, database included, is stopped.
    # shellcheck disable=SC2086  # fixed service names
    if [ "$(_hm_get phase)" != quiescing ] || [ -z "$(_hm_get evidence)" ] \
        || [ -n "$(_hm_still_running $HM_SERVICES_STOP_ORDER)" ]; then
        echo "bioAF has not been stopped for the recovery point yet, so no recovery bundle was made."
        return "$HM_EX_REFUSED"
    fi
    if [ ! -r "$pub" ]; then
        echo "The recovery key is not available on this server, so no recovery bundle was made."
        return "$HM_EX_REFUSED"
    fi
    if [ ! -f "$SCRIPT_DIR/docker/.env" ]; then
        echo "This server's keyring file is missing, so no recovery bundle was made."
        return "$HM_EX_REFUSED"
    fi
    stage="$(_hm_get stage)"
    _hm_phase "$operation" bundling
    dir="$(deploy_state_dir)/maintenance/bundles"
    ( umask 077; mkdir -p "$dir" ) || return "$HM_EX_REFUSED"
    base="$dir/${operation}-${stage}"
    work="$(mktemp -d)" || return "$HM_EX_REFUSED"
    for rel in docker/.env .bioaf-keyring docker/certs host-state/tls host-state/deployments.json \
        host-state/host-maintenance.json host-state/ssh; do
        [ -e "$SCRIPT_DIR/$rel" ] && paths+=("$rel")
    done
    if ! sudo -n tar -czf "$work/bundle.tgz" -C "$SCRIPT_DIR" "${paths[@]}" 2>/dev/null \
        || ! python3 -I - "$SCRIPT_DIR" "$work/manifest.json" "${paths[@]}" <<'PY'
import hashlib, json, os, sys
root, out, rels = sys.argv[1], sys.argv[2], sys.argv[3:]
files = []
for rel in rels:
    top = os.path.join(root, rel)
    walk = [(top, [], [])] if os.path.isfile(top) else os.walk(top)
    for base, _dirs, names in walk:
        for name in ([""] if os.path.isfile(base) else names):
            path = os.path.join(base, name) if name else base
            try:
                st = os.lstat(path)
                with open(path, "rb") as handle:
                    digest = hashlib.sha256(handle.read()).hexdigest()
            except OSError:
                digest = "unreadable"
                st = os.lstat(path)
            files.append({"path": os.path.relpath(path, root), "sha256": digest, "mode": oct(st.st_mode & 0o7777),
                          "uid": st.st_uid, "gid": st.st_gid, "size": st.st_size})
json.dump(files, open(out, "w"))
PY
    then
        rm -rf "$work"
        echo "The recovery bundle could not be assembled."
        return "$HM_EX_REFUSED"
    fi
    local enc mac iv
    if ! { enc="$(openssl rand -hex 32)" && mac="$(openssl rand -hex 32)" && iv="$(openssl rand -hex 16)"; }; then
        rm -rf "$work"
        echo "No random keys could be made for the recovery bundle."
        return "$HM_EX_REFUSED"
    fi
    if ! openssl enc -aes-256-ctr -K "$enc" -iv "$iv" -in "$work/bundle.tgz" -out "$work/bundle.bin" \
        || ! python3 -I -c 'import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1] + sys.argv[2]))' "$enc" "$mac" \
            | openssl pkeyutl -encrypt -pubin -inkey "$pub" -pkeyopt rsa_padding_mode:oaep \
                -pkeyopt rsa_oaep_md:sha256 -pkeyopt rsa_mgf1_md:sha256 -out "$work/wrapped" 2>/dev/null \
        || ! python3 -I - "$work" "$operation" "$stage" "$iv" "$mac" <<'PY'
import base64, datetime, hashlib, hmac, json, os, sys
work, operation, stage, iv, mac_key = sys.argv[1:]
data = open(os.path.join(work, "bundle.bin"), "rb").read()
header = {
    "schema": 1,
    "operation_id": operation,
    "stage": stage,
    "alg": "RSA-OAEP-256+A256CTR+HS256",
    "iv": iv,
    "mac": hmac.new(bytes.fromhex(mac_key), bytes.fromhex(iv) + data, hashlib.sha256).hexdigest(),
    "wrapped_key": base64.b64encode(open(os.path.join(work, "wrapped"), "rb").read()).decode(),
    "ciphertext_sha256": hashlib.sha256(data).hexdigest(),
    "manifest": json.load(open(os.path.join(work, "manifest.json"))),
    "created_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
}
json.dump(header, open(os.path.join(work, "header.json"), "w"), sort_keys=True)
PY
    then
        rm -rf "$work"
        echo "The recovery bundle could not be encrypted."
        return "$HM_EX_REFUSED"
    fi
    if ! { install -m 600 "$work/bundle.bin" "$base.bin" && install -m 600 "$work/header.json" "$base.json"; }; then
        rm -rf "$work"
        return "$HM_EX_REFUSED"
    fi
    rm -rf "$work"
    _hm_phase "$operation" snapshotting
}

hm_step_prereq() {
    # hm_step_prereq <operation>: hold the deferred runtime, bring the current release fully up to date.
    # The held runtime is brought up to date too (bioAF is stopped and the recovery point exists): Ubuntu's
    # release upgrader refuses while any package, held or not, has an update on the current release. An
    # upgrade clears a package's hold, so the runtime is held again before the release upgrade.
    local operation="$1" held to_hold=() installed=() pkg
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    _hm_phase "$operation" prereq_updating
    held=" $( { apt-mark showhold 2>/dev/null || true; } | tr '\n' ' ') "
    for pkg in $BIOAF_HOST_DEFERRED_PACKAGES; do
        dpkg -s "$pkg" >/dev/null 2>&1 || continue
        installed+=("$pkg")
        [[ "$held" == *" $pkg "* ]] || to_hold+=("$pkg")
    done
    if [ "${#to_hold[@]}" -gt 0 ]; then
        if ! sudo -n apt-mark hold "${to_hold[@]}" >/dev/null; then
            _hm_fail "$operation" failed_after_mutation hold_failed "The runtime packages could not be held."
            return
        fi
    fi
    # The operation owns every hold it made, across all hops: earlier hops' holds are already held now, so
    # they are kept from the journal rather than recomputed.
    _hm_journal record "$operation" held_packages "$(_hm_get held_packages | python3 -I -c '
import json, sys
text = sys.stdin.read().strip()
try:
    earlier = json.loads(text) if text else []
except ValueError:
    earlier = []
merged = [p for p in earlier if isinstance(p, str)]
merged += [p for p in sys.argv[1:] if p not in merged]
print(json.dumps(merged))' ${to_hold[@]+"${to_hold[@]}"})" >/dev/null
    if ! sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update >/dev/null 2>&1 \
        || { [ "${#installed[@]}" -gt 0 ] && ! { sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -y \
            -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold install --only-upgrade \
            --allow-change-held-packages "${installed[@]}" >/dev/null 2>&1 \
            && sudo -n apt-mark hold "${installed[@]}" >/dev/null; }; } \
        || ! sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confdef \
            -o Dpkg::Options::=--force-confold dist-upgrade >/dev/null 2>&1; then
        _hm_fail "$operation" failed_after_mutation prereq_update_failed \
            "Updating the current release failed; maintenance is kept so the server can be resumed or restored."
        return
    fi
    if [ -e "$(_hm_root /run/reboot-required)" ]; then
        _hm_phase "$operation" prereq_rebooting
        return "$HM_EX_REBOOT"
    fi
}

hm_step_apply_pending() {
    # hm_step_apply_pending <operation>: the deferred runtime updates and any other pending updates on the
    # current release, with the same configuration-file policy as an upgrade.
    local operation="$1" pkg installed=()
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    _hm_phase "$operation" prereq_updating
    for pkg in $BIOAF_HOST_DEFERRED_PACKAGES; do
        dpkg -s "$pkg" >/dev/null 2>&1 && installed+=("$pkg")
    done
    if ! {
        sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update >/dev/null 2>&1 \
            && { [ "${#installed[@]}" -eq 0 ] || sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -y \
                -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold install --only-upgrade \
                "${installed[@]}" >/dev/null 2>&1; } \
            && sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confdef \
                -o Dpkg::Options::=--force-confold dist-upgrade >/dev/null 2>&1
    }; then
        _hm_fail "$operation" failed_after_mutation pending_update_failed \
            "Installing the pending updates failed; maintenance is kept so the server can be resumed or restored."
        return
    fi
    if [ -e "$(_hm_root /run/reboot-required)" ]; then
        _hm_phase "$operation" rebooting
        return "$HM_EX_REBOOT"
    fi
}

hm_step_upgrade() {
    # hm_step_upgrade <operation>: one adjacent LTS transition with Ubuntu's release upgrader.
    local operation="$1" stage log pid rc=0 newest now
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    if ! grep -qE '^[[:space:]]*Prompt[[:space:]]*=[[:space:]]*lts' "$(_hm_root /etc/update-manager/release-upgrades)" 2>/dev/null; then
        _hm_journal set "$operation" reason release_upgrades_not_lts >/dev/null 2>&1 || true
        echo "Ubuntu's release upgrader is not set to offer LTS releases on this server, so the upgrade did not start."
        return "$HM_EX_REFUSED"
    fi
    stage="$(_hm_get stage)"
    _hm_phase "$operation" upgrading
    printf '%s\n' '// bioAF host maintenance (dec-sec step 00): keep modified configuration, take new defaults for' \
        '// untouched files, during a supervised release upgrade only. Removed when maintenance finishes.' \
        'Dpkg::Options { "--force-confdef"; "--force-confold"; };' | _hm_write_root_file "$HM_UPGRADE_DROPIN" || {
        _hm_fail "$operation" failed_after_mutation upgrade_setup_failed "The upgrade could not be prepared."
        return
    }
    ( umask 077; mkdir -p "$SCRIPT_DIR/host-only/maintenance" )
    log="$SCRIPT_DIR/host-only/maintenance/upgrade-${operation}-${stage}.log"
    # The log belongs to the checkout owner (host-only/), not root: the redirect is meant to run unprivileged.
    # shellcheck disable=SC2024
    sudo -n env DEBIAN_FRONTEND=noninteractive do-release-upgrade -f DistUpgradeViewNonInteractive \
        </dev/null >"$log" 2>&1 3>&- &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        sleep "$HM_UPGRADE_POLL_SECONDS"
        if grep -qE "$HM_PROMPT_PATTERN" "$log" 2>/dev/null; then
            _hm_fail "$operation" paused_needs_attention upgrade_prompt \
                "The upgrade is waiting on a question it cannot answer by itself; it was left running and needs attention."
            return
        fi
        newest="$(python3 -I -c '
import os, sys
times = [os.path.getmtime(sys.argv[1])]
for base, _d, names in os.walk(sys.argv[2]):
    times += [os.path.getmtime(os.path.join(base, n)) for n in names]
print(int(max(times)))' "$log" "${BIOAF_DIST_UPGRADE_LOG_DIR:-/var/log/dist-upgrade}" 2>/dev/null || date +%s)"
        now="$(date +%s)"
        if [ $((now - newest)) -ge "$HM_UPGRADE_STALL_SECONDS" ]; then
            _hm_fail "$operation" paused_needs_attention upgrade_stalled \
                "The upgrade has made no progress for a long time; it was left running and needs attention."
            return
        fi
    done
    wait "$pid" || rc=$?
    if grep -qE "$HM_PROMPT_PATTERN" "$log" 2>/dev/null; then
        _hm_fail "$operation" paused_needs_attention upgrade_prompt \
            "The upgrade stopped at a question it could not answer by itself and needs attention."
        return
    fi
    if [ "$rc" -ne 0 ]; then
        _hm_fail "$operation" failed_after_mutation upgrade_failed \
            "Ubuntu's release upgrade did not finish. Maintenance is kept so the server can be restored."
        return
    fi
    _hm_phase "$operation" rebooting
    return "$HM_EX_REBOOT"
}

_HM_BIOAF_DOCKER_LINE='^(#\ )?deb\ \[arch=[a-z0-9]+\ signed-by=/etc/apt/keyrings/docker\.gpg\]\ https://download\.docker\.com/linux/ubuntu\ [a-z]+\ stable(\ \#\ disabled\ on\ upgrade\ to\ [a-z]+)?$'

_hm_deb822_names_docker() {
    # _hm_deb822_names_docker <file>: whether any enabled entry of a deb822 .sources file names Docker. Entries
    # are separated by blank lines and each is enabled or disabled on its own ("Enabled: no", any case);
    # comment lines are ignored.
    awk '
        function finish() { if (docker && !disabled) found = 1; docker = 0; disabled = 0 }
        /^[[:space:]]*$/ { finish(); next }
        /^#/ { next }
        { line = tolower($0) }
        line ~ /^enabled:[[:space:]]*no[[:space:]]*$/ { disabled = 1 }
        line ~ /docker/ { docker = 1 }
        END { finish(); exit found ? 0 : 1 }
    ' "$1" 2>/dev/null
}

_hm_docker_source() {
    # How Docker's apt source is set up: none | bioaf (the one line bioAF's installer writes, for any release:
    # in docker.list, commented out there by the release upgrader, moved by the 26.04 upgrader to
    # docker.list.disabled under its "could not be migrated" notice, or removed by the 24.04 upgrader, which
    # keeps only its docker.list.distUpgrade backup) | custom (anything else, including any enabled deb822
    # .sources entry naming Docker: an organization's mirror, proxy or key, never rewritten by bioAF).
    local dir file content src
    dir="$(_hm_root /etc/apt/sources.list.d)"
    file="$dir/docker.list"
    # Any other active source naming Docker is the organization's, whatever bioAF's own file or leftovers say.
    for src in "$(_hm_root /etc/apt/sources.list)" "$dir"/*.list; do
        [ -f "$src" ] && [ "$src" != "$file" ] || continue
        if grep -qiE '^[[:space:]]*deb(-src)?[[:space:]].*docker' "$src" 2>/dev/null; then echo custom; return 0; fi
    done
    for src in "$dir"/*.sources; do
        [ -f "$src" ] || continue
        if _hm_deb822_names_docker "$src"; then echo custom; return 0; fi
    done
    if [ -e "$file" ]; then
        content="$(cat "$file" 2>/dev/null)"
    elif [ -e "$file.disabled" ]; then
        # Only the upgrader's notice lines and blank lines may surround the one line.
        content="$(grep -vE '^# (This file could not be automatically migrated|Please see sources\.list|for details on how to migrate)|^$' \
            "$file.disabled" 2>/dev/null)"
    elif [ -e "$file.distUpgrade" ]; then
        content="$(grep -vE '^$' "$file.distUpgrade" 2>/dev/null)"
    else
        content=""
    fi
    if [ -n "$content" ]; then
        if [[ "$content" =~ $_HM_BIOAF_DOCKER_LINE ]]; then echo bioaf; else echo custom; fi
        return 0
    fi
    echo none
}

_hm_docker_repo() {
    # Docker's apt repository for the observed release (the upgrader disables third-party sources), only
    # where bioAF manages that source. An organization's source is left exactly as it is, and none is added.
    local codename arch file line
    [ "$(_hm_docker_source)" = bioaf ] || return 0
    codename="$(sed -n 's/^VERSION_CODENAME=//p' "$(_hm_root /etc/os-release)" | tr -d '"' | head -n 1)"
    arch="$(dpkg --print-architecture 2>/dev/null)"
    [[ "$codename" =~ ^[a-z]+$ ]] && [[ "$arch" =~ ^[a-z0-9]+$ ]] || return 1
    file="$(_hm_root /etc/apt/sources.list.d/docker.list)"
    line="deb [arch=${arch} signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${codename} stable"
    sudo -n rm -f "$(_hm_root /etc/apt/sources.list.d/docker.list.disabled)"  # ours; replaced by the line below
    if [ "$(cat "$file" 2>/dev/null)" != "$line" ]; then
        printf '%s\n' "$line" | _hm_write_root_file /etc/apt/sources.list.d/docker.list || return 1
        sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update >/dev/null 2>&1 || true
    fi
}

_hm_check_host() {
    # _hm_check_host <operation> <when>: the checks that must pass before bioAF serves again after the host
    # changed (an upgrade) or was put back (a restore): packages healthy, Docker's source for this release,
    # Docker running, and the same image store, data directory and pinned images recorded before maintenance,
    # so bioAF never starts on different data. <when> words the messages ("after the upgrade").
    local operation="$1" when="$2" runtime engine store root tag recorded
    [ -z "$(sudo -n dpkg --audit 2>/dev/null)" ] || { _hm_fail "$operation" failed_after_mutation packages_unhealthy \
        "Some packages did not finish installing; bioAF was not started."; return; }
    _hm_docker_repo || { _hm_fail "$operation" failed_after_mutation docker_repository \
        "Docker's package source could not be set for this release; bioAF was not started."; return; }
    if ! systemctl is-active docker >/dev/null 2>&1; then
        sudo -n systemctl start docker >/dev/null 2>&1 || true
        systemctl is-active docker >/dev/null 2>&1 || { _hm_fail "$operation" failed_after_mutation docker_unavailable \
            "Docker is not running $when; bioAF was not started."; return; }
    fi
    runtime="$(_hm_runtime)" || { _hm_fail "$operation" failed_after_mutation docker_unavailable \
        "Docker did not answer $when; bioAF was not started."; return; }
    read -r engine store root <<< "$runtime"
    recorded="$(_hm_get image_store)"
    case "$store:$recorded" in
        unknown:* | *:unknown | *:)
            _hm_fail "$operation" failed_after_mutation image_store_unknown \
                "Docker's image store could not be confirmed as the one recorded before maintenance; bioAF was not started so no data is hidden."
            return
            ;;
    esac
    [ "$store" = "$recorded" ] || { _hm_fail "$operation" failed_after_mutation image_store_changed \
        "Docker's image store is not the one recorded before maintenance; bioAF was not started so no data is hidden."; return; }
    [ "$root" = "$(_hm_get data_root)" ] || { _hm_fail "$operation" failed_after_mutation data_root_changed \
        "Docker's data directory is not the one recorded before maintenance; bioAF was not started."; return; }
    tag="$(_hm_get pinned_tag)"
    if [ -n "$tag" ]; then
        docker image inspect "ghcr.io/bioaf/bioaf-backend:$tag" "ghcr.io/bioaf/bioaf-frontend:$tag" >/dev/null 2>&1 \
            || { _hm_fail "$operation" failed_after_mutation pinned_images_missing \
                "bioAF's images are missing $when; bioAF was not started."; return; }
    fi
}

_hm_fingerprint() {
    # _hm_fingerprint <file...>: one SHA-256 over the files' contents in the order given ("" if none exist).
    python3 -I -c '
import hashlib, os, sys
paths = [p for p in sys.argv[1:] if os.path.isfile(p)]
if paths:
    digest = hashlib.sha256()
    for p in paths:
        digest.update(open(p, "rb").read())
    print(digest.hexdigest())
else:
    print("")' "$@"
}

_hm_host_evidence() {
    # The host's identity as users and Work Nodes see it: its SSH host keys and bioAF's TLS certificate (the
    # installer's and nginx's path, installer/tls.sh).
    local keys=() key
    for key in "$(_hm_root /etc/ssh)"/ssh_host_*_key.pub; do
        [ -e "$key" ] && keys+=("$key")
    done
    python3 -I -c 'import json, sys; print(json.dumps({"ssh_host_keys": sys.argv[1], "certificate": sys.argv[2]}))' \
        "$(_hm_fingerprint ${keys[@]+"${keys[@]}"})" "$(_hm_fingerprint "$TLS_CERTS_DIR/tls.crt")"
}

_hm_certificate_served() {
    # nginx serves bioAF's certificate (the leaf it presents equals the one on disk).
    local served expected
    served="$(openssl s_client -connect 127.0.0.1:443 </dev/null 2>/dev/null | openssl x509 2>/dev/null)" || return 1
    expected="$(openssl x509 -in "$TLS_CERTS_DIR/tls.crt" 2>/dev/null)" || return 1
    [ -n "$served" ] && [ "$served" = "$expected" ]
}

_hm_verify_data() {
    # _hm_verify_data <operation> <when>: before bioAF serves anyone, with only the database running, compare
    # against the evidence recorded from the settled state before maintenance. Anything that differs keeps
    # bioAF stopped and admission closed.
    local operation="$1" when="$2" recorded host mismatches="" answer
    recorded="$(_hm_get evidence)"
    host="$(_hm_get host_evidence)"
    if [ -z "$recorded" ] || [ -z "$host" ]; then
        mismatches="evidence_missing"
    else
        mismatches="$(python3 -I -c '
import json, sys
before, now = json.loads(sys.argv[1]), json.loads(sys.argv[2])
print(" ".join(k for k in sorted(before) if before.get(k) != now.get(k)))' "$host" "$(_hm_host_evidence)")"
        if ! _hm_database_only; then
            mismatches="${mismatches:+$mismatches }database_unavailable"
        elif ! answer="$(_hm_evidence_cli evidence-compare "$operation" "$recorded" 2>/dev/null)"; then
            answer="$(printf '%s' "$answer" | python3 -I -c '
import json, sys
try:
    print(" ".join(json.load(sys.stdin).get("mismatches", [])) or "evidence_unavailable")
except ValueError:
    print("evidence_unavailable")')"
            mismatches="${mismatches:+$mismatches }$answer"
        fi
    fi
    if [ -n "$mismatches" ]; then
        _hm_stop_services
        _hm_fail "$operation" failed_after_mutation evidence_mismatch \
            "$when, this differs from before maintenance: $mismatches. bioAF was not started; the server can be resumed or restored."
        return
    fi
}

_hm_verify_served() {
    # _hm_verify_served <operation> <when>: once started, nginx presents bioAF's own certificate.
    _hm_certificate_served && return 0
    _hm_stop_services
    _hm_fail "$1" failed_after_mutation evidence_mismatch \
        "bioAF started $2, but nginx does not serve its certificate (certificate_served). It was stopped again; the server can be resumed or restored."
}

_hm_start_checked() {
    # _hm_start_checked <operation> <when>: start bioAF as the operation and wait until it is ready.
    if ! ( BIOAF_MAINTENANCE_OPERATION="$1" cmd_start ) >/dev/null 2>&1 || ! wait_for_backend_ready; then
        _hm_stop_services
        _hm_fail "$1" failed_after_mutation application_not_ready \
            "bioAF did not start correctly $2. It was stopped again; the server can be resumed or restored."
        return
    fi
}

hm_step_validate() {
    # hm_step_validate <operation>: after a reboot, prove the host before bioAF serves again.
    local operation="$1" stage observed
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    stage="$(_hm_get stage)"
    _hm_phase "$operation" validating
    observed="$(_hm_os_version)" || observed=""
    _hm_journal set "$operation" observed_os "${observed:-unknown}" >/dev/null 2>&1 || true
    [ "$observed" = "$stage" ] || { _hm_fail "$operation" failed_after_mutation os_mismatch \
        "The server is not on the expected Ubuntu release after the upgrade; bioAF was not started."; return; }
    _hm_check_host "$operation" "after the upgrade" || return
    _hm_verify_data "$operation" "After the upgrade" || return
    _hm_start_checked "$operation" "after the upgrade" || return
    _hm_verify_served "$operation" "after the upgrade" || return
    _hm_phase "$operation" stage_complete
}

hm_step_advance() {
    # hm_step_advance <operation>: move to the next stage after a completed one; 3 when none remains.
    local operation="$1" next
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    [ "$(_hm_get phase)" = stage_complete ] || { echo "The current stage has not completed."; return "$HM_EX_REFUSED"; }
    next="$(_hm_journal get | python3 -I -c '
import json, sys
j = json.load(sys.stdin)
stages, stage = j.get("stages", []), j.get("stage")
i = stages.index(stage) if stage in stages else len(stages)
print(stages[i + 1] if i + 1 < len(stages) else "")')"
    [ -n "$next" ] || { echo "No stage remains."; return "$HM_EX_REFUSED"; }
    _hm_journal set "$operation" stage "$next" >/dev/null
}

_hm_held_packages() {
    _hm_get held_packages | python3 -I -c '
import json, sys
text = sys.stdin.read().strip()
try:
    value = json.loads(text) if text else []
except ValueError:
    value = []
print(" ".join(p for p in value if isinstance(p, str)) if isinstance(value, list) else "")'
}

_hm_release_host() {
    # _hm_release_host <operation>: give the host back after maintenance. Every part is safe to repeat.
    local operation="$1" held
    held="$(_hm_held_packages)"
    if [ -n "$held" ]; then
        # shellcheck disable=SC2086  # package names from the policy
        sudo -n apt-mark unhold $held >/dev/null 2>&1 || true
    fi
    sudo -n rm -f "$(_hm_root "$HM_UPGRADE_DROPIN")"
    _hm_restore_units
    _hm_backend_admission admission-reopen "$operation" >/dev/null 2>&1 || {
        echo "bioAF could not reopen admission of new work; maintenance stays open and can be resumed."
        return "$HM_EX_REFUSED"
    }
}

hm_step_finish() {
    # hm_step_finish <operation> <target>: restore what maintenance paused and give bioAF back to its users,
    # only once the last stage is complete and the host is on the requested target release. A finish that
    # stopped part-way (phase finishing) continues; a finished operation answers done.
    local operation="$1" target="$2" observed phase
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    [[ "$target" =~ ^[0-9]{2}\.[0-9]{2}$ ]] || { echo "Invalid target release."; return "$HM_EX_REFUSED"; }
    observed="$(_hm_os_version)" || observed=""
    if [ "$observed" != "$target" ] || [ "$(_hm_get stage)" != "$target" ]; then
        echo "The server is not on Ubuntu $target; maintenance stays open."
        return "$HM_EX_REFUSED"
    fi
    phase="$(_hm_get phase)"
    case "$phase" in
        completed) return 0 ;;
        stage_complete) _hm_phase "$operation" finishing ;;
        finishing) ;;
        *) echo "The last stage has not completed."; return "$HM_EX_REFUSED" ;;
    esac
    _hm_release_host "$operation" || return "$HM_EX_REFUSED"
    _hm_journal close "$operation" || return "$HM_EX_REFUSED"
    host_os_publish_status >/dev/null 2>&1 || true  # after closing, so it shows the final state
}

hm_step_restored() {
    # hm_step_restored <operation>: after the maintenance portal put a recovery point back, prove the host
    # and give bioAF back. The restored disks carry the journal as it was at that recovery point, which may
    # already record changes from an earlier hop, so this path never discards it: it closes it as restored.
    local operation="$1" stage kind observed expected phase
    _hm_owned "$operation" || return "$HM_EX_REFUSED"
    phase="$(_hm_get phase)"
    if [ "$phase" = completed ]; then
        [ "$(_hm_get reason)" = restored ] && return 0
        echo "This maintenance already finished."
        return "$HM_EX_REFUSED"
    fi
    stage="$(_hm_get stage)"
    kind="$(_hm_get kind)"
    observed="$(_hm_os_version)" || observed=""
    # A recovery point is taken before its stage changes anything: the host is on the release before it.
    if [ "$kind" = os_upgrade ]; then
        expected="$(host_os_next_target "$observed" 2>/dev/null || true)"
        [ -n "$observed" ] && [ "$expected" = "$stage" ] || {
            echo "The restored server is not on the release its recovery point was taken on; bioAF was not started."
            return "$HM_EX_REFUSED"
        }
    elif [ "$observed" != "$stage" ]; then
        echo "The restored server is not on the release its recovery point was taken on; bioAF was not started."
        return "$HM_EX_REFUSED"
    fi
    _hm_check_host "$operation" "on the restored server" || return
    _hm_verify_data "$operation" "On the restored server" || return
    _hm_start_checked "$operation" "on the restored server" || return
    _hm_verify_served "$operation" "on the restored server" || return
    _hm_release_host "$operation" || return "$HM_EX_REFUSED"
    _hm_journal set "$operation" reason restored >/dev/null 2>&1 || true
    _hm_journal close "$operation" || return "$HM_EX_REFUSED"
    host_os_publish_status >/dev/null 2>&1 || true
}

host_maintenance_step() {
    local name="${1:-}" lock_status=0
    shift || true
    host_python_require || return 1
    # Every step holds the deployment lock (installer/deployments.sh) while it runs, so maintenance never
    # overlaps an update, build, setup or key recovery; deployments check the journal once they hold it. Begin
    # and preflight do not wait; later steps wait briefly (a concurrent ./bioaf stop holds it for seconds).
    if [ "${_BIOAF_DEPLOY_LOCK_HELD:-}" != 1 ]; then
        case "$name" in
            preflight | begin) DEPLOY_LOCK_WAIT=0 deploy_lock || lock_status=$? ;;
            *) DEPLOY_LOCK_WAIT="${HM_DEPLOY_LOCK_WAIT:-60}" deploy_lock || lock_status=$? ;;
        esac
        if [ "$lock_status" = 0 ]; then
            _BIOAF_DEPLOY_LOCK_HELD=1
        elif [ "$name" = preflight ]; then
            HM_DEPLOYMENT_BUSY=1
        else
            echo "Another bioAF update, build, setup or key recovery is running, so this maintenance step did not run."
            return "$HM_EX_REFUSED"
        fi
    fi
    case "$name" in
        preflight) [ $# -eq 2 ] && hm_step_preflight "$@" ;;
        begin) [ $# -eq 3 ] && hm_step_begin "$@" ;;
        close-admission) [ $# -eq 1 ] && hm_step_close_admission "$@" ;;
        readiness) [ $# -eq 1 ] && hm_step_readiness "$@" ;;
        refuse) [ $# -eq 2 ] && hm_step_refuse "$@" ;;
        quiesce) [ $# -eq 1 ] && hm_step_quiesce "$@" ;;
        bundle) [ $# -eq 2 ] && hm_step_bundle "$@" ;;
        prereq) [ $# -eq 1 ] && hm_step_prereq "$@" ;;
        upgrade) [ $# -eq 1 ] && hm_step_upgrade "$@" ;;
        apply-pending) [ $# -eq 1 ] && hm_step_apply_pending "$@" ;;
        validate) [ $# -eq 1 ] && hm_step_validate "$@" ;;
        advance) [ $# -eq 1 ] && hm_step_advance "$@" ;;
        finish) [ $# -eq 2 ] && hm_step_finish "$@" ;;
        restored) [ $# -eq 1 ] && hm_step_restored "$@" ;;
        *)
            red "Unknown host maintenance step: $name"
            return "$HM_EX_USAGE"
            ;;
    esac
}
