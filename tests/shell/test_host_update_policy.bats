#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# Automatic security-update policy (dec-sec step 00): `./bioaf host-os policy-reconcile` and
# `./bioaf host-os set-owner`. bioAF owns three drop-in files when it manages updates: daily
# unattended security updates, no automatic reboot, deferred Docker/containerd packages, and no
# needrestart-driven restart of the runtime or bioAF's agents. An organization that manages updates
# keeps its configuration; an unrecognized file is never overwritten. File operations go through
# managed_file_reconcile with sudo, which is a pass-through stub here; destinations are test directories.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    TEST_DIR="$(mktemp -d)"
    STUBS="$TEST_DIR/bin"
    export CALL_LOG="$TEST_DIR/calls.log"
    export BIOAF_APT_CONF_DIR="$TEST_DIR/etc/apt/apt.conf.d"
    export BIOAF_NEEDRESTART_CONF_DIR="$TEST_DIR/etc/needrestart/conf.d"
    mkdir -p "$STUBS" "$BIOAF_APT_CONF_DIR" "$BIOAF_NEEDRESTART_CONF_DIR"
    : > "$CALL_LOG"
    ln -s "$(command -v python3)" "$STUBS/python3"
    stub sudo 'if [ "$1" = -n ]; then shift; [ "${FAKE_SUDO:-ok}" = ok ] || exit 1; fi; "$@"'
    stub apt-config '[ "${FAKE_APT_CONFIG:-ok}" = ok ]'
    stub perl '[ "${FAKE_PERL:-ok}" = ok ]'
    stub needrestart 'exit 0'

    CHECKOUT="$TEST_DIR/checkout"
    mkdir -p "$CHECKOUT/scripts" "$CHECKOUT/docker"
    cp "$REPO/bioaf" "$CHECKOUT/"
    cp -R "$REPO/installer" "$CHECKOUT/"
    cp "$REPO/scripts/"*.py "$CHECKOUT/scripts/"
}

teardown() {
    rm -rf "$TEST_DIR"
}

stub() {
    printf '#!/usr/bin/env bash\necho "%s $*" >> "$CALL_LOG"\n%s\n' "$1" "$2" > "$STUBS/$1"
    chmod +x "$STUBS/$1"
}

bioaf() {
    run env PATH="$STUBS:/usr/bin:/bin" bash "$CHECKOUT/bioaf" host-os "$@"
}

auto_file() { printf '%s' "$BIOAF_APT_CONF_DIR/52bioaf-auto-upgrades"; }
uu_file() { printf '%s' "$BIOAF_APT_CONF_DIR/52bioaf-unattended-upgrades"; }
nr_file() { printf '%s' "$BIOAF_NEEDRESTART_CONF_DIR/50-bioaf.conf"; }
owner() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("updates_owner"))' "$CHECKOUT/host-state/host-maintenance.json"; }

@test "a fresh host adopts bioAF ownership and gets all three policy files" {
    bioaf policy-reconcile
    [ "$status" -eq 0 ]
    [ "$(owner)" = bioaf ]
    grep -q 'APT::Periodic::Unattended-Upgrade "1";' "$(auto_file)"
    grep -q 'APT::Periodic::Update-Package-Lists "1";' "$(auto_file)"
    grep -q 'Unattended-Upgrade::Automatic-Reboot "false";' "$(uu_file)"
    grep -q '^# bioaf-managed: ' "$(uu_file)"
    [ -f "$(nr_file)" ]
}

@test "the deferred runtime packages are exactly the policy's list, and no origin is added" {
    bioaf policy-reconcile
    local pkg
    for pkg in docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
        docker-ce-rootless-extras docker.io containerd runc; do
        grep -qF "\"$pkg\";" "$(uu_file)"
    done
    run grep -i 'Allowed-Origins\|Origins-Pattern' "$(uu_file)"
    [ "$status" -ne 0 ]
}

@test "needrestart never restarts Docker, containerd or bioAF's agents automatically" {
    bioaf policy-reconcile
    local svc
    for svc in docker containerd bioaf-update-agent bioaf-host-maintenance; do
        grep -q "override_rc}{qr(^${svc}" "$(nr_file)"
    done
}

@test "without needrestart installed, no needrestart file is written" {
    rm "$STUBS/needrestart"
    bioaf policy-reconcile
    [ "$status" -eq 0 ]
    [ ! -e "$(nr_file)" ]
    [ -f "$(uu_file)" ]
}

@test "reconciling again changes nothing" {
    bioaf policy-reconcile
    local before
    before="$(cat "$(uu_file)" "$(auto_file)" "$(nr_file)" | shasum)"
    : > "$CALL_LOG"
    bioaf policy-reconcile
    [ "$status" -eq 0 ]
    [ "$(cat "$(uu_file)" "$(auto_file)" "$(nr_file)" | shasum)" = "$before" ]
    run grep -E '^sudo (-n )?(mv|cp)' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "an existing file bioAF does not recognize means conflict: nothing is written or removed" {
    printf 'Unattended-Upgrade::Automatic-Reboot "true";\n' > "$(uu_file)"
    bioaf policy-reconcile
    [ "$(owner)" = conflict ]
    [ "$(cat "$(uu_file)")" = 'Unattended-Upgrade::Automatic-Reboot "true";' ]
    [ ! -e "$(auto_file)" ]
    [[ "$output" == *"organization"* ]]
}

@test "a later-sorting organization file that sets the same keys means conflict" {
    printf 'Unattended-Upgrade::Automatic-Reboot "true";\n' > "$BIOAF_APT_CONF_DIR/99-company-updates"
    bioaf policy-reconcile
    [ "$(owner)" = conflict ]
    [ ! -e "$(uu_file)" ]
}

@test "an earlier distribution file is overridden, not a conflict" {
    printf 'APT::Periodic::Unattended-Upgrade "1";\n' > "$BIOAF_APT_CONF_DIR/20auto-upgrades"
    printf 'Unattended-Upgrade::Automatic-Reboot "false";\n' > "$BIOAF_APT_CONF_DIR/50unattended-upgrades"
    bioaf policy-reconcile
    [ "$(owner)" = bioaf ]
    [ -f "$(uu_file)" ]
    [ "$(cat "$BIOAF_APT_CONF_DIR/20auto-upgrades")" = 'APT::Periodic::Unattended-Upgrade "1";' ]
}

@test "organization ownership writes nothing and leaves bioAF's earlier files in place" {
    bioaf policy-reconcile
    bioaf set-owner organization
    [ "$status" -eq 0 ]
    [ "$(owner)" = organization ]
    printf '# bioaf-managed: x sha256=0\nchanged by the organization\n' > "$(uu_file)"
    : > "$CALL_LOG"
    bioaf policy-reconcile
    [ "$status" -eq 0 ]
    [ "$(sed -n 2p "$(uu_file)")" = "changed by the organization" ]
    run grep -E '^sudo (-n )?(mv|cp|rm)' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "choosing bioAF ownership after a conflict replaces nothing it does not recognize" {
    printf 'Unattended-Upgrade::Automatic-Reboot "true";\n' > "$(uu_file)"
    bioaf policy-reconcile
    bioaf set-owner bioaf
    [ "$(owner)" = bioaf ]
    bioaf policy-reconcile
    [ "$status" -ne 0 ]
    [ "$(cat "$(uu_file)")" = 'Unattended-Upgrade::Automatic-Reboot "true";' ]
}

@test "set-owner accepts only bioaf or organization" {
    local value
    for value in "" root conflict "bioaf;x"; do
        bioaf set-owner "$value"
        [ "$status" -ne 0 ]
    done
    [ ! -e "$CHECKOUT/host-state/host-maintenance.json" ]
}

@test "a candidate apt rejects is not installed" {
    FAKE_APT_CONFIG=bad bioaf policy-reconcile
    [ "$status" -ne 0 ]
    [ ! -e "$(uu_file)" ]
    [ ! -e "$(auto_file)" ]
}

@test "best-effort mode without passwordless sudo warns and succeeds, writing nothing" {
    FAKE_SUDO=denied bioaf policy-reconcile --best-effort
    [ "$status" -eq 0 ]
    [[ "$output" == *"could not"* ]]
    [ ! -e "$(uu_file)" ]
    run grep -E '^sudo [^-]' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "the outcome of each policy file is recorded for status" {
    bioaf policy-reconcile
    python3 - "$CHECKOUT/host-state/host-maintenance.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["policy"] == {"apt-auto-upgrades": "installed", "apt-unattended-upgrades": "installed",
                       "needrestart": "installed"}, d
assert d["reconciled_at"]
PY
}

@test "choosing the organization in bioAF removes bioAF's own unchanged files, so its settings no longer apply" {
    # Found live: bioAF's 52bioaf-* files sort after the distribution's and kept overriding the organization.
    bioaf policy-reconcile
    [ -f "$(uu_file)" ]
    printf '# bioaf-managed: needrestart/v1 sha256=0\nedited by the organization\n' > "$BIOAF_NEEDRESTART_CONF_DIR/50-bioaf.conf"
    run env PATH="$STUBS:/usr/bin:/bin" bash "$CHECKOUT/bioaf" host-updates-by-organization
    [ "$status" -eq 0 ]
    [ "$(owner)" = organization ]
    [ ! -e "$(uu_file)" ]
    [ ! -e "$BIOAF_APT_CONF_DIR/52bioaf-auto-upgrades" ]
    grep -q "edited by the organization" "$BIOAF_NEEDRESTART_CONF_DIR/50-bioaf.conf"
    run env PATH="$STUBS:/usr/bin:/bin" bash "$CHECKOUT/bioaf" host-updates-by-bioaf
    [ "$status" -eq 0 ]
    [ -f "$(uu_file)" ]
}

@test "the agent operations set the owner, reconcile for bioAF, and publish a fresh status" {
    run env PATH="$STUBS:/usr/bin:/bin" bash "$CHECKOUT/bioaf" host-updates-by-organization
    [ "$status" -eq 0 ]
    [ "$(owner)" = organization ]
    [ ! -e "$(uu_file)" ]
    grep -q '"owner": "organization"' "$CHECKOUT/update-status/host-os.json"
    run env PATH="$STUBS:/usr/bin:/bin" bash "$CHECKOUT/bioaf" host-updates-by-bioaf
    [ "$status" -eq 0 ]
    [ "$(owner)" = bioaf ]
    [ -f "$(uu_file)" ]
    grep -q '"owner": "bioaf"' "$CHECKOUT/update-status/host-os.json"
}

@test "a failed removal of bioAF's files keeps bioAF as the owner and reports the failure" {
    [ "$(id -u)" -ne 0 ] || skip "file permissions do not bind root"
    # If bioAF's settings could not be removed they still apply, so ownership must not claim the organization.
    bioaf policy-reconcile
    [ -f "$(uu_file)" ]
    chmod 555 "$BIOAF_APT_CONF_DIR"
    run env PATH="$STUBS:/usr/bin:/bin" bash "$CHECKOUT/bioaf" host-updates-by-organization
    chmod 755 "$BIOAF_APT_CONF_DIR"
    [ "$status" -ne 0 ]
    [ "$(owner)" = bioaf ]
    [ -f "$(uu_file)" ]
    grep -q '"owner": "bioaf"' "$CHECKOUT/update-status/host-os.json"
}

# Review round 9, finding 4: a policy file whose ownership cannot be established (its privileged read fails) stops
# the handoff; bioAF stays the owner and its file stays in place. The readable control hands over.
@test "a bioAF policy file that cannot be inspected keeps bioAF as the owner and reports the failure" {
    bioaf policy-reconcile
    [ -f "$(uu_file)" ]
    stub sudo 'if [ "$1" = -n ]; then shift; fi; if [ "$1" = cat ] && [ "$2" = "$FAKE_DENY" ]; then exit 1; fi; "$@"'
    run env PATH="$STUBS:/usr/bin:/bin" FAKE_DENY="$(uu_file)" bash "$CHECKOUT/bioaf" host-updates-by-organization
    [ "$status" -ne 0 ] || { echo "$output"; false; }
    [[ "$output" == *"could not be inspected"* ]] || { echo "$output"; false; }
    [ "$(owner)" = bioaf ]
    [ -f "$(uu_file)" ]
    grep -q '"owner": "bioaf"' "$CHECKOUT/update-status/host-os.json"
    run env PATH="$STUBS:/usr/bin:/bin" bash "$CHECKOUT/bioaf" host-updates-by-organization
    [ "$status" -eq 0 ] && [ "$(owner)" = organization ] && [ ! -e "$(uu_file)" ]
}

# Review round 10, finding 4: every policy file is observed before any is removed; one that cannot be inspected
# leaves all of them in place.
@test "a handoff that cannot inspect one policy file removes none of them" {
    bioaf policy-reconcile
    before=$(cd "$BIOAF_APT_CONF_DIR" && ls; cd "$BIOAF_NEEDRESTART_CONF_DIR" && ls)
    for denied in "$(uu_file)" "$BIOAF_APT_CONF_DIR/52bioaf-auto-upgrades" "$BIOAF_NEEDRESTART_CONF_DIR/50-bioaf.conf"; do
        [ -f "$denied" ] || continue
        stub sudo 'if [ "$1" = -n ]; then shift; fi; if [ "$1" = cat ] && [ "$2" = "$FAKE_DENY" ]; then exit 1; fi; "$@"'
        run env PATH="$STUBS:/usr/bin:/bin" FAKE_DENY="$denied" bash "$CHECKOUT/bioaf" host-updates-by-organization
        [ "$status" -ne 0 ] && [ "$(owner)" = bioaf ] || { echo "$denied: $output"; false; }
        [ "$(cd "$BIOAF_APT_CONF_DIR" && ls; cd "$BIOAF_NEEDRESTART_CONF_DIR" && ls)" = "$before" ] || { echo "$denied removed files"; false; }
    done
}

# Review round 11, finding 5: ownership holds throughout the handoff. An edit made during the preflight is never
# deleted; a removal or an owner record that fails puts back every file already removed and keeps bioAF the owner.
@test "a handoff never deletes an edit made meanwhile, and a failed removal or owner record restores every file" {
    for failure in takeover remove owner; do
        bioaf policy-reconcile
        files="$(uu_file) $BIOAF_APT_CONF_DIR/52bioaf-auto-upgrades"
        [ -f "$BIOAF_NEEDRESTART_CONF_DIR/50-bioaf.conf" ] && files="$files $BIOAF_NEEDRESTART_CONF_DIR/50-bioaf.conf"
        first="${files%% *}"; last="${files##* }"
        before=""; for f in $files; do before="$before $(shasum -a 256 < "$f")"; done
        case "$failure" in
            # An operator marks the first file while the last one is being observed.
            takeover) stub sudo 'if [ "$1" = -n ]; then shift; fi; if [ "$1" = cat ] && [ "$2" = "$FAKE_LAST" ] && [ ! -e "$FAKE_DONE" ]; then printf "# bioaf-managed: operator\nlocal\n" > "$FAKE_FIRST"; touch "$FAKE_DONE"; fi; "$@"' ;;
            remove) stub sudo 'if [ "$1" = -n ]; then shift; fi; if [ "$*" = "rm -f $FAKE_LAST" ]; then exit 1; fi; "$@"' ;;
            owner) stub sudo 'if [ "$1" = -n ]; then shift; fi; "$@"' ;;
        esac
        if [ "$failure" = owner ]; then
            [ "$(id -u)" -ne 0 ] || skip "file permissions do not bind root"
            chmod 555 "$CHECKOUT/host-state"  # the owner record cannot be written
        fi
        run env PATH="$STUBS:/usr/bin:/bin" FAKE_FIRST="$first" FAKE_LAST="$last" FAKE_DONE="$TEST_DIR/done-$failure" \
            bash "$CHECKOUT/bioaf" host-updates-by-organization
        [ "$failure" != owner ] || chmod 755 "$CHECKOUT/host-state"
        [ "$status" -ne 0 ] || { echo "$failure: $output"; false; }
        if [ "$failure" = owner ]; then
            [[ "$output" == *"owner could not be recorded"* ]] || { echo "$output"; false; }
        fi
        if [ "$failure" = takeover ]; then
            grep -q '^local$' "$first" || { echo "the operator's edit was deleted"; false; }
        else
            after=""; for f in $files; do after="$after $(shasum -a 256 < "$f" 2>/dev/null || echo missing)"; done
            [ "$after" = "$before" ] || { echo "$failure: files not restored: $output"; false; }
        fi
        [ "$(owner)" = bioaf ] || { echo "$failure: owner $(owner)"; false; }
        stub sudo 'if [ "$1" = -n ]; then shift; [ "${FAKE_SUDO:-ok}" = ok ] || exit 1; fi; "$@"'
    done
}

# Review round 12, finding 3: the rollback keeps the ownership rule. A file replaced while the owner record failed is
# never overwritten, and a removal whose acknowledgement or readback failed is still restored.
@test "a handoff rollback never overwrites a replaced file and restores one whose removal was not acknowledged" {
    for blocked in late-takeover readback-failure lost-ack; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'
source "$(dirname "$1")/managed_file.sh"
source "$1"
review_block="$2"
echo bioaf > owner
echo enabled > template
for f in first middle last; do managed_file_render "$f/v1" template > "$f"; done
host_python_require() { return 0; }
host_os_set_owner() {
    if [ "$review_block" = late-takeover ] && [ "$1" = organization ]; then
        printf '# bioaf-managed: operator\nlocal settings\n' > first
        touch changed
        return 1
    fi
    if [ "$review_block" = owner-failure ] && [ "$1" = organization ]; then return 1; fi
    echo "$1" > owner
}
host_os_publish_status() { return 0; }
_host_policy_targets() {
    local item
    for item in first middle last; do printf '%s\t%s/template\t%s/%s\tcheck\n' "$item" "$PWD" "$PWD" "$item"; done
}
sudo() {
    [ "$1" != "-n" ] || shift
    if [ "$1" = cat ] && [ "$2" = "$PWD/$review_block" ]; then return 1; fi
    if [ "$review_block" = takeover ] && [ "$*" = "cat $PWD/last" ]; then
        printf '# bioaf-managed: operator\nlocal settings\n' > first
        touch changed
    fi
    if [ "$review_block" = remove-failure ] && [ "$*" = "rm -f $PWD/middle" ]; then return 1; fi
    if [ "$*" = "rm -f $PWD/middle" ] && [ "$review_block" = lost-ack ]; then
        command "$@" || return 1
        return 1
    fi
    if [ "$review_block" = readback-failure ] && [ "$*" = "test ! -e $PWD/middle" ] && [ ! -e missed ]; then
        touch missed
        return 1
    fi
    case "$1" in true|test|rm|cat|cmp|head|tail|grep|cp|chmod) command "$@" ;; *) return 1 ;; esac
}
rc=0
host_updates_by organization || rc=$?
echo "result $rc"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BATS_TEST_DIRNAME/../../installer/host_os.sh" "$blocked"
        present=""; for f in first middle last; do [ -e "$tmp/$f" ] && present="$present $f"; done
        if [ "$blocked" = late-takeover ]; then
            [ -e "$tmp/changed" ] && grep -q 'local settings' "$tmp/first" || { echo "$blocked: $output"; false; }
        else
            [ "$(cat "$tmp/owner")" = bioaf ] && [ "$present" = " first middle last" ] && [[ "$output" != *"result 0"* ]]                 || { echo "$blocked: owner=$(cat "$tmp/owner") present=$present $output"; false; }
        fi
    done
}

# Review rounds 13 to 15, findings 5 and 6: the persisted owner decides the outcome; files are restored only when the
# owner reads back unchanged and was a known owner before; "unknown", even read twice, is never confirmation; a changed
# snapshot is never restored; a partial restoration is reported once, as such.
@test "a handoff reports the owner it persisted and restores only verified snapshots" {
    # Owner-approved change (review round 16, finding 7): a conflicting owner never authorizes a restore.
    for failure in not-written lost-ack incomplete-restore changed-snapshot lost-ack-no-read lost-ack-unknown lost-ack-both-unknown conflicting-owner; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$(dirname "$1")/managed_file.sh"
source "$1"
review_failure="$2"
red() { printf '%s\n' "$*"; }
yellow() { printf '%s\n' "$*"; }
export TMPDIR="$PWD"
host_python_require() { return 0; }
deploy_state_dir() { echo "$PWD/state"; }
host_os_publish_status() { return 0; }
python3() {
    if [ "$4" = get-owner ] && [ "$review_failure" = lost-ack-both-unknown ] && [ ! -f finished ]; then
        echo unknown
        return 0
    fi
    if [ "$4" = get-owner ] && [ -f work-path ] && [ ! -f reread ]; then
        touch reread
        if [ "$review_failure" = lost-ack-no-read ]; then return 1; fi
        if [ "$review_failure" = lost-ack-unknown ]; then echo unknown; return 0; fi
    fi
    command python3 "$@"
}
_host_policy_targets() {
    local item
    for item in first middle last; do printf '%s\t%s/template\t%s/%s\tcheck\n' "$item" "$PWD" "$PWD" "$item"; done
}
sudo() {
    [ "$1" != "-n" ] || shift
    if [ "$review_failure" = incomplete-restore ] && [ "$1" = cp ] && [ "$3" = "$PWD/middle" ]; then return 1; fi
    case "$1" in true|test|rm|cat|cmp|head|tail|grep|cp|chmod) command "$@" ;; *) return 1 ;; esac
}
echo enabled > template
for f in first middle last; do managed_file_render "$f/v1" template > "$f"; cp "$f" "original-$f"; done
if [ "$review_failure" = conflicting-owner ]; then
    _host_state set-owner conflict || exit 2
else
    _host_state set-owner bioaf || exit 2
fi
host_os_set_owner() {
    if [ "$1" = organization ]; then
        echo "$HOST_POLICY_RELEASE_WORK" > work-path
        if [[ "$review_failure" == lost-ack* ]]; then _host_state set-owner organization || exit 3; fi
        if [ "$review_failure" = changed-snapshot ]; then echo invalid > "$HOST_POLICY_RELEASE_WORK/snapshot.2"; fi
        return 1
    fi
    _host_state set-owner "$1"
}
rc=0
host_updates_by organization || rc=$?
echo "result $rc"
touch finished
_host_state get-owner > resulting-owner
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BATS_TEST_DIRNAME/../../installer/host_os.sh" "$failure"
        owner="$(cat "$tmp/resulting-owner")"
        present=""; for f in first middle last; do [ -e "$tmp/$f" ] && present="$present $f"; done
        if [ "$owner" = organization ]; then
            [ -z "$present" ] || { echo "$failure: $present $output"; false; }
        elif [ "$failure" = conflicting-owner ]; then
            # Nothing is put back; the snapshots are kept as evidence.
            [ "$owner" = conflict ] && [ -z "$present" ] && [ -d "$(cat "$tmp/work-path")" ] && [[ "$output" != *"result 0"* ]] \
                || { echo "$failure: $owner [$present] $output"; false; }
        else
            [ "$owner" = bioaf ] && [[ "$output" != *"result 0"* ]] || { echo "$failure: $owner $output"; false; }
            for f in first middle last; do
                [ ! -e "$tmp/$f" ] || cmp -s "$tmp/$f" "$tmp/original-$f" || { echo "$failure: $f differs"; false; }
            done
            if [ "$present" != " first middle last" ]; then
                [[ "$output" != *"settings were put back"* && "$output" == *"could not be restored"* ]] || { echo "$failure: $output"; false; }
            fi
        fi
    done
}
