#!/usr/bin/env bats
# Tests for installer/managed_file.sh: version/content-aware reconciliation of a host file bioAF
# manages. Synthetic files and stub callbacks only; nothing here touches a real service.

HELPER="$BATS_TEST_DIRNAME/../../installer/managed_file.sh"

setup() {
    T="$(mktemp -d)"
    mkdir -p "$T/etc" "$T/detail"
    printf 'logging:\n  version: 2\n' > "$T/template.yaml"
    printf 'logging:\n  version: 1\n' > "$T/legacy.yaml"
    LEGACY_SHA="$(shasum -a 256 < "$T/legacy.yaml" | cut -d' ' -f1)"
    DEST="$T/etc/config.yaml"
    : > "$T/calls"
}

# run_reconcile [validate_status] [activate_statuses...]: activate statuses are consumed in order.
run_reconcile() {
    local validate_status="${1:-0}"; shift || true
    printf '%s\n' "$@" > "$T/activate_plan"
    run bash -c "
        source '$HELPER'
        validate() { echo \"validate \$(head -1 \"\$1\")\" >> '$T/calls'; echo 'VALIDATOR-OUTPUT-MARKER'; return $validate_status; }
        activate() {
            local s; s=\$(head -1 '$T/activate_plan'); sed -i.bak 1d '$T/activate_plan'
            echo \"activate \$(tail -1 '$DEST' 2>/dev/null)\" >> '$T/calls'; echo 'ACTIVATOR-OUTPUT-MARKER'
            return \${s:-0}
        }
        MF_PRIV=''
        managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '$LEGACY_SHA' validate activate '$T/detail'
        rc=\$?
        echo \"outcome=\$MF_OUTCOME rc=\$rc\"
        exit \$rc
    " </dev/null
}

rendered() {
    bash -c "source '$HELPER'; managed_file_render test-config/v2 '$T/template.yaml'"
}

@test "rendering prefixes the template with its identity and content hash" {
    run rendered
    [ "$status" -eq 0 ]
    sha="$(shasum -a 256 < "$T/template.yaml" | cut -d' ' -f1)"
    [ "${lines[0]}" = "# bioaf-managed: test-config/v2 sha256=$sha" ]
    [ "${lines[1]}" = "logging:" ]
}

@test "a fresh host gets the file validated, installed and activated" {
    run_reconcile 0 0
    [ "$status" -eq 0 ]
    [[ "$output" == *"outcome=installed"* ]]
    cmp -s "$DEST" <(rendered)
    grep -q '^validate # bioaf-managed: test-config/v2' "$T/calls"
    grep -q '^activate   version: 2$' "$T/calls"
}

@test "the known legacy file is migrated" {
    cp "$T/legacy.yaml" "$DEST"
    run_reconcile 0 0
    [ "$status" -eq 0 ]
    [[ "$output" == *"outcome=migrated"* ]]
    cmp -s "$DEST" <(rendered)
}

@test "an older managed version with intact content is migrated" {
    { printf '# bioaf-managed: test-config/v1 sha256=%s\n' "$LEGACY_SHA"; cat "$T/legacy.yaml"; } > "$DEST"
    run_reconcile 0 0
    [ "$status" -eq 0 ]
    [[ "$output" == *"outcome=migrated"* ]]
    cmp -s "$DEST" <(rendered)
}

@test "the current file is left alone and nothing is validated or restarted" {
    rendered > "$DEST"
    run_reconcile 0 0
    [ "$status" -eq 0 ]
    [[ "$output" == *"outcome=unchanged"* ]]
    [ ! -s "$T/calls" ]
}

@test "repeated runs are idempotent" {
    run_reconcile 0 0
    : > "$T/calls"
    run_reconcile 0 0
    [[ "$output" == *"outcome=unchanged"* ]]
    [ ! -s "$T/calls" ]
}

@test "a managed file edited after install is drift, not silently replaced or accepted" {
    rendered > "$DEST"
    echo "  operator_edit: true" >> "$DEST"
    cp "$DEST" "$T/before"
    run_reconcile 0 0
    [ "$status" -ne 0 ]
    [[ "$output" == *"outcome=custom"* ]]
    cmp -s "$DEST" "$T/before"
    [ ! -s "$T/calls" ]
}

@test "a custom file is preserved and a restricted candidate is saved without printing either" {
    printf 'logging:\n  secret_ish: CUSTOM-CONTENT-MARKER\n' > "$DEST"
    cp "$DEST" "$T/before"
    run_reconcile 0 0
    [ "$status" -ne 0 ]
    [[ "$output" == *"outcome=custom"* ]]
    cmp -s "$DEST" "$T/before"
    [[ "$output" != *"CUSTOM-CONTENT-MARKER"* ]]
    [[ "$output" != *"version: 2"* ]]
    candidate="$T/detail/test-config-v2.candidate"
    cmp -s "$candidate" <(rendered)
    [ "$(stat -c %a "$candidate" 2>/dev/null || stat -f %Lp "$candidate")" = "600" ]
    [[ "$output" == *"$candidate"* ]]
}

@test "an operator-managed file is left alone and reported" {
    printf '# bioaf-managed: operator\nlogging: {}\n' > "$DEST"
    cp "$DEST" "$T/before"
    run_reconcile 0 0
    [ "$status" -eq 0 ]
    [[ "$output" == *"outcome=operator_managed"* ]]
    cmp -s "$DEST" "$T/before"
    [ ! -s "$T/calls" ]
}

@test "a candidate that fails validation is never installed" {
    cp "$T/legacy.yaml" "$DEST"
    run_reconcile 1 0
    [ "$status" -ne 0 ]
    [[ "$output" == *"outcome=invalid"* ]]
    cmp -s "$DEST" "$T/legacy.yaml"
    ! grep -q '^activate' "$T/calls"
    [ -z "$(ls "$T/etc" | grep -v '^config.yaml$')" ]
}

@test "an activation failure restores and reactivates the previous file" {
    cp "$T/legacy.yaml" "$DEST"
    run_reconcile 0 1 0
    [ "$status" -ne 0 ]
    [[ "$output" == *"outcome=activation_failed"* ]]
    cmp -s "$DEST" "$T/legacy.yaml"
    [ "$(grep -c '^activate' "$T/calls")" -eq 2 ]
    # Owner-approved change (review round 4, finding 2): the restored file is validated before it is reactivated.
    [ "$(sed -n 3p "$T/calls")" = "validate logging:" ]
    [ "$(sed -n 4p "$T/calls")" = "activate   version: 1" ]
}

@test "a failed rollback is reported as such" {
    cp "$T/legacy.yaml" "$DEST"
    run_reconcile 0 1 1
    [ "$status" -ne 0 ]
    [[ "$output" == *"outcome=rollback_failed"* ]]
    cmp -s "$DEST" "$T/legacy.yaml"
}

@test "a fresh install whose activation fails leaves no file behind" {
    run_reconcile 0 1 0
    [ "$status" -ne 0 ]
    [[ "$output" == *"outcome=activation_failed"* ]]
    [ ! -e "$DEST" ]
}

@test "callback output stays out of unattended output and in the restricted detail log" {
    cp "$T/legacy.yaml" "$DEST"
    run_reconcile 0 0
    [[ "$output" != *"VALIDATOR-OUTPUT-MARKER"* ]]
    [[ "$output" != *"ACTIVATOR-OUTPUT-MARKER"* ]]
    log="$T/detail/test-config-v2.log"
    grep -q VALIDATOR-OUTPUT-MARKER "$log"
    [ "$(stat -c %a "$log" 2>/dev/null || stat -f %Lp "$log")" = "600" ]
}

# run_failing <op> [activate statuses...]: like production, the helper runs on the left of || under
# set -euo pipefail (which disables errexit inside it); MF_PRIV is a wrapper that fails one operation.
run_failing() {
    local op="$1"; shift
    printf '%s\n' "$@" > "$T/activate_plan"
    cat > "$T/priv" <<'PRIV'
#!/usr/bin/env bash
case "$FAIL_OP:$1:$*" in
    mkdir:mkdir:*) exit 1 ;;
    cp-stage:cp:*bioaf-staged*) exit 1 ;;
    chmod-stage:chmod:*bioaf-staged*) exit 1 ;;
    cp-backup:cp:*bioaf-previous*) exit 1 ;;
    mv-install:mv:*bioaf-staged*) exit 1 ;;
    cp-restore:cp:*bioaf-previous*bioaf-staged*) exit 1 ;;
esac
exec "$@"
PRIV
    chmod +x "$T/priv"
    run env FAIL_OP="$op" bash -c "
        set -euo pipefail
        source '$HELPER'
        validate() { return 0; }
        activate() {
            local s; s=\$(head -1 '$T/activate_plan'); sed -i.bak 1d '$T/activate_plan'
            echo \"activate \$(tail -1 '$DEST' 2>/dev/null)\" >> '$T/calls'
            return \${s:-0}
        }
        reconcile() {
            local rc=0
            MF_PRIV='$T/priv' managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '$LEGACY_SHA' validate activate '$T/detail' || rc=\$?
            echo \"outcome=\$MF_OUTCOME rc=\$rc\"
        }
        reconcile
    " </dev/null
}

@test "a staging failure stops before activation and reports failure" {
    for op in mkdir cp-stage chmod-stage; do
        cp "$T/legacy.yaml" "$DEST"; : > "$T/calls"
        run_failing "$op" 0
        [[ "$output" == *"outcome=install_failed rc=1"* ]]
        cmp -s "$DEST" "$T/legacy.yaml"
        ! grep -q '^activate' "$T/calls"
        [ ! -e "$DEST.bioaf-staged" ]
    done
}

@test "a backup failure stops before replacing the file" {
    cp "$T/legacy.yaml" "$DEST"
    run_failing cp-backup 0
    [[ "$output" == *"outcome=install_failed rc=1"* ]]
    cmp -s "$DEST" "$T/legacy.yaml"
    ! grep -q '^activate' "$T/calls"
}

@test "a failed install rename is never reported as migrated and the old file is not reactivated" {
    cp "$T/legacy.yaml" "$DEST"
    run_failing mv-install 0
    [[ "$output" == *"outcome=install_failed rc=1"* ]]
    cmp -s "$DEST" "$T/legacy.yaml"
    ! grep -q '^activate' "$T/calls"
    [ ! -e "$DEST.bioaf-staged" ]
}

@test "a failed restore is reported as a failed rollback without reactivating" {
    cp "$T/legacy.yaml" "$DEST"
    # Owner-approved change (review round 4, finding 3): a restore copies its backup (kept until the record is
    # retired), so the failing operation is that copy rather than a move of the backup.
    run_failing cp-restore 1 0
    [[ "$output" == *"outcome=rollback_failed rc=1"* ]]
    [ "$(grep -c '^activate' "$T/calls")" -eq 1 ]
}

# ---------------------------------------------------------------------------
# A file set (plan step 12, review round 1): validated together, installed together, activated once, verified,
# and restored together. The activation double refuses to run unless every file of the set is in place, as
# systemd does for a unit whose config is missing.
# ---------------------------------------------------------------------------

set_files() {
    mkdir -p "$T/set"
    printf 'conf: 2\n' > "$T/set/conf.tpl"; printf 'lua: 2\n' > "$T/set/lua.tpl"; printf 'unit: 2\n' > "$T/set/unit.tpl"
}

# run_set [validate_status] [verify_statuses] [activate statuses...]: verify statuses (space-separated) are consumed
# in order, the last repeating; an activate status of "exit" ends the whole process there, as a killed run would.
# Owner-approved change (review round 2, finding 5): verify takes a sequence, since a restored set is verified too.
run_set() {
    local validate_status="${1:-0}" verify_status="${2:-0}"; shift 2 || true
    printf '%s\n' "$@" > "$T/activate_plan"
    printf '%s\n' $verify_status > "$T/verify_plan"
    run bash -c "
        source '$HELPER'
        validate() {
            echo \"validate \$#\" >> '$T/calls'
            for f in \"\$@\"; do [ -s \"\$f\" ] || { echo 'missing staged file' >> '$T/calls'; return 9; }; done
            return $validate_status
        }
        activate() {
            local s; s=\$(head -1 '$T/activate_plan'); sed -i.bak 1d '$T/activate_plan'
            for f in '$T/etc/c.conf' '$T/etc/c.lua' '$T/etc/c.service'; do
                [ -e \"\$f\" ] || { echo 'activate with an incomplete set' >> '$T/calls'; return 5; }
            done
            echo \"activate \$(tail -1 '$T/etc/c.conf')\" >> '$T/calls'
            [ \"\$s\" = exit ] && exit 137
            return \${s:-0}
        }
        verify() {
            local s; s=\$(head -1 '$T/verify_plan')
            [ \"\$(wc -l < '$T/verify_plan')\" -gt 1 ] && sed -i.bak 1d '$T/verify_plan'
            echo verify >> '$T/calls'; return \${s:-0}
        }
        MF_PRIV=''
        managed_files_reconcile '$T/detail' validate activate verify \
            -- c-config/v1 '$T/set/conf.tpl' '$T/etc/c.conf' '' \
            -- c-lua/v1 '$T/set/lua.tpl' '$T/etc/c.lua' '' \
            -- c-unit/v1 '$T/set/unit.tpl' '$T/etc/c.service' ''
        rc=\$?
        echo \"outcome=\$MF_OUTCOME rc=\$rc\"
        exit \$rc
    " </dev/null
}

@test "a fresh set is validated whole, installed whole and activated once" {
    set_files
    run_set 0 0
    [ "$status" -eq 0 ] && [[ "$output" == *"outcome=installed"* ]]
    [ "$(cat "$T/calls")" = "$(printf 'validate 3\nactivate conf: 2\nverify')" ]
}

@test "a set whose last file is rejected installs nothing and activates nothing" {
    set_files
    run_set 1 0
    [ "$status" -ne 0 ] && [[ "$output" == *"outcome=invalid"* ]]
    [ ! -e "$T/etc/c.conf" ] && [ ! -e "$T/etc/c.lua" ] && [ ! -e "$T/etc/c.service" ]
    ! grep -q '^activate' "$T/calls"
}

@test "a fresh set whose activation fails is removed whole and never reactivated half-installed" {
    set_files
    run_set 0 0 1
    [ "$status" -ne 0 ] && [[ "$output" == *"outcome=activation_failed"* ]]
    [ ! -e "$T/etc/c.conf" ] && [ ! -e "$T/etc/c.lua" ] && [ ! -e "$T/etc/c.service" ]
    ! grep -q 'incomplete set' "$T/calls"
    [ "$(grep -c '^activate' "$T/calls")" -eq 1 ]
}

@test "a running service that fails verification restores the whole previous set and reactivates it" {
    set_files
    run_set 0 0
    printf 'conf: 3\n' > "$T/set/conf.tpl"; printf 'unit: 3\n' > "$T/set/unit.tpl"; : > "$T/calls"
    run_set 0 "1 0" 0 0
    [ "$status" -ne 0 ] && [[ "$output" == *"outcome=activation_failed"* ]] || { echo "$output"; cat "$T/calls"; false; }
    [ "$(tail -1 "$T/etc/c.conf")" = "conf: 2" ] && [ "$(tail -1 "$T/etc/c.service")" = "unit: 2" ]
    [ "$(grep -c '^activate' "$T/calls")" -eq 2 ]
    # Owner-approved change (review round 4, finding 2): the restored set is validated before it is started.
    [ "$(sed -n 4p "$T/calls")" = "validate 3" ]
    [ "$(sed -n 5p "$T/calls")" = "activate conf: 2" ]
    # Owner-approved change (review round 2, finding 5): the restored set is verified too.
    [ "$(sed -n 6p "$T/calls")" = "verify" ]
}

@test "a restored set that does not verify is a failed rollback" {
    set_files
    run_set 0 0
    printf 'conf: 3\n' > "$T/set/conf.tpl"; : > "$T/calls"
    run_set 0 "1 1" 0 0
    [ "$status" -ne 0 ] && [[ "$output" == *"outcome=rollback_failed"* ]] || { echo "$output"; cat "$T/calls"; false; }
    [[ "$output" == *"did not verify"* ]]
    # Owner-approved change (review round 4, finding 2): the restored set is validated before it is started.
    [ "$(cat "$T/calls")" = "$(printf 'validate 3\nactivate conf: 3\nverify\nvalidate 3\nactivate conf: 2\nverify')" ]
}

@test "an activation cut short by a process exit is resumed by the next pass, and a healthy repeat does no work" {
    set_files
    run_set 0 0
    printf 'conf: 3\n' > "$T/set/conf.tpl"; : > "$T/calls"
    run_set 0 0 exit
    [ "$status" -eq 137 ]
    [ "$(tail -1 "$T/etc/c.conf")" = "conf: 3" ]  # installed, but the running service never took it
    : > "$T/calls"
    run_set 0 0 0
    [ "$status" -eq 0 ] && [[ "$output" == *"outcome=migrated"* ]] || { echo "$output"; cat "$T/calls"; false; }
    # Review round 3: the unfinished pass is undone first, then the set is validated, installed and activated again.
    # Owner-approved change (review round 5, finding 4): the interrupted pass is undone by restoring, restarting and verifying the previous set.
    [ "$(cat "$T/calls")" = "$(printf 'validate 3\nactivate conf: 2\nverify\nvalidate 3\nactivate conf: 3\nverify')" ]
    : > "$T/calls"
    run_set 0 0
    [[ "$output" == *"outcome=unchanged"* ]] && [ ! -s "$T/calls" ]
}

@test "a resumed activation that fails restores what the interrupted pass replaced" {
    set_files
    run_set 0 0
    printf 'conf: 3\n' > "$T/set/conf.tpl"
    run_set 0 0 exit
    : > "$T/calls"
    # Owner-approved change (review round 5, finding 4): the interrupted pass is undone by restoring, restarting and
    # verifying the previous set.
    run_set 0 "0 1 0" 0 0 0
    [ "$status" -ne 0 ] && [[ "$output" == *"outcome=activation_failed"* ]] || { echo "$output"; cat "$T/calls"; false; }
    [ "$(tail -1 "$T/etc/c.conf")" = "conf: 2" ]
    # Owner-approved change (review round 4, finding 2): the restored set is validated before it is started.
    [ "$(cat "$T/calls")" = "$(printf 'validate 3\nactivate conf: 2\nverify\nvalidate 3\nactivate conf: 3\nverify\nvalidate 3\nactivate conf: 2\nverify')" ]
}

@test "an interrupted migration from an unsafe predecessor never leaves the predecessor running" {
    printf 'collect: everything\n' > "$T/broad.yaml"
    cp "$T/broad.yaml" "$DEST"
    BROAD_SHA="$(shasum -a 256 < "$T/broad.yaml" | cut -d' ' -f1)"
    printf 'collect: nothing\n' > "$T/fallback.yaml"
    reconcile_broad() {  # reconcile_broad ACTIVATE_STATUSES...
        printf '%s\n' "$@" > "$T/activate_plan"
        run bash -c "
            source '$HELPER'
            validate() { return 0; }
            activate() {
                local s; s=\$(head -1 '$T/activate_plan'); sed -i.bak 1d '$T/activate_plan'
                echo \"activate \$(tail -1 '$DEST')\" >> '$T/calls'
                [ \"\$s\" = exit ] && exit 137
                return \${s:-0}
            }
            unsafe() { grep -q 'everything' \"\$1\"; }
            MF_PRIV='' MF_UNSAFE_FN=unsafe MF_FALLBACK_TEMPLATE='$T/fallback.yaml'
            managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '$BROAD_SHA' validate activate '$T/detail'
            echo \"outcome=\$MF_OUTCOME\"
        " </dev/null
    }
    reconcile_broad exit
    [ "$status" -eq 137 ]
    : > "$T/calls"
    # Owner-approved change (review round 5, finding 4): the interrupted pass is undone by restoring, restarting and verifying the previous set: here, the safe fallback.
    reconcile_broad 0 1 0
    [[ "$output" == *"outcome=rolled_back_safe"* ]] || { echo "$output"; cat "$T/calls"; false; }
    [ "$(cat "$T/calls")" = "$(printf 'activate collect: nothing\nactivate   version: 2\nactivate collect: nothing')" ]
    ! grep -q everything "$DEST"
}

# Review round 6, finding 2: a pass cut after recording its update but before its first rename leaves the unsafe
# predecessor in place, untouched; going back reactivates the set, so the safety decision applies to it too.
@test "a migration cut before its first rename never reactivates the unsafe predecessor" {
    printf 'collect: everything\n' > "$T/broad.yaml"
    cp "$T/broad.yaml" "$DEST"
    BROAD_SHA="$(shasum -a 256 < "$T/broad.yaml" | cut -d' ' -f1)"
    printf 'collect: nothing\n' > "$T/fallback.yaml"
    reconcile_cut() {  # reconcile_cut [cut]: with "cut", the pass exits at its first rename
        run bash -c "
            source '$HELPER'
            validate() { return 0; }
            activate() { echo \"activate \$(tail -1 '$DEST')\" >> '$T/calls'; }
            unsafe() { grep -q 'everything' \"\$1\"; }
            if [ '${1:-}' = cut ]; then
                mv() { if [ \"\$2\" = '$DEST.bioaf-staged' ]; then exit 92; fi; command mv \"\$@\"; }
            fi
            MF_PRIV='' MF_UNSAFE_FN=unsafe MF_FALLBACK_TEMPLATE='$T/fallback.yaml'
            managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '$BROAD_SHA' validate activate '$T/detail'
            echo \"outcome=\$MF_OUTCOME\"
        " </dev/null
    }
    reconcile_cut cut
    [ "$status" -eq 92 ] && [ -e "$DEST.bioaf-activating" ] && grep -q everything "$DEST"
    [ ! -s "$T/calls" ]
    reconcile_cut
    [ "$status" -eq 0 ] || { echo "$output"; cat "$T/calls"; false; }
    # Every attempted activation: the safe fallback first (the pass cut short is undone), then the new file.
    [ "$(cat "$T/calls")" = "$(printf 'activate collect: nothing\nactivate   version: 2')" ] || { cat "$T/calls"; false; }
    ! grep -q everything "$DEST" && [ ! -e "$DEST.bioaf-activating" ]
    grep -q everything "$DEST.bioaf-unsafe"
}

@test "a failed set is retried cleanly and a healthy second pass changes nothing" {
    set_files
    run_set 0 0 1
    : > "$T/calls"
    run_set 0 0 0
    [ "$status" -eq 0 ] && [[ "$output" == *"outcome=installed"* ]]
    : > "$T/calls"
    run_set 0 0
    [[ "$output" == *"outcome=unchanged"* ]] && [ ! -s "$T/calls" ]
}

@test "an unsafe predecessor is never reactivated: the safe fallback is, and the predecessor is kept aside" {
    printf 'collect: everything\n' > "$T/broad.yaml"
    cp "$T/broad.yaml" "$DEST"
    BROAD_SHA="$(shasum -a 256 < "$T/broad.yaml" | cut -d' ' -f1)"
    printf 'collect: nothing\n' > "$T/fallback.yaml"
    printf '%s\n' 1 0 > "$T/activate_plan"
    run bash -c "
        source '$HELPER'
        validate() { return 0; }
        activate() {
            local s; s=\$(head -1 '$T/activate_plan'); sed -i.bak 1d '$T/activate_plan'
            echo \"activate \$(tail -1 '$DEST')\" >> '$T/calls'; return \${s:-0}
        }
        unsafe() { grep -q 'everything' \"\$1\"; }
        MF_PRIV='' MF_UNSAFE_FN=unsafe MF_FALLBACK_TEMPLATE='$T/fallback.yaml'
        managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '$BROAD_SHA' validate activate '$T/detail'
        echo \"outcome=\$MF_OUTCOME\"
    " </dev/null
    [[ "$output" == *"outcome=rolled_back_safe"* ]]
    [ "$(cat "$T/calls")" = "$(printf 'activate   version: 2\nactivate collect: nothing')" ]
    ! grep -q everything "$DEST"
    grep -q everything "$DEST.bioaf-unsafe"
    # The fallback carries this identity's marker: the next reconcile replaces it like any managed file.
    head -1 "$DEST" | grep -q '^# bioaf-managed: test-config/v2 sha256='
}

# Review round 7, finding 3: a predecessor that could not be inspected is never reactivated; only a confirmed safe
# one (MF_UNSAFE_FN status 1) is put back.
@test "a predecessor that cannot be inspected is handled as unsafe, and only a confirmed safe one is put back" {
    printf 'collect: everything\n' > "$T/broad.yaml"
    BROAD_SHA="$(shasum -a 256 < "$T/broad.yaml" | cut -d' ' -f1)"
    printf 'collect: nothing\n' > "$T/fallback.yaml"
    for verdict in 2 1; do
        cp "$T/broad.yaml" "$DEST"; rm -f "$DEST.bioaf-unsafe" "$T/calls"
        printf '%s\n' 1 0 > "$T/activate_plan"
        run bash -c "
            source '$HELPER'
            validate() { return 0; }
            activate() {
                local s; s=\$(head -1 '$T/activate_plan'); sed -i.bak 1d '$T/activate_plan'
                echo \"activate \$(tail -1 '$DEST')\" >> '$T/calls'; return \${s:-0}
            }
            inspect() { return $verdict; }
            MF_PRIV='' MF_UNSAFE_FN=inspect MF_FALLBACK_TEMPLATE='$T/fallback.yaml'
            managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '$BROAD_SHA' validate activate '$T/detail'
            echo \"outcome=\$MF_OUTCOME\"
        " </dev/null
        if [ "$verdict" = 2 ]; then
            [[ "$output" == *"outcome=rolled_back_safe"* && "$output" == *"could not be inspected"* ]] || { echo "$output"; false; }
            [ "$(cat "$T/calls")" = "$(printf 'activate   version: 2\nactivate collect: nothing')" ]
            grep -q everything "$DEST.bioaf-unsafe"
        else
            # The control: a confirmed safe predecessor is restored as it was.
            [ "$(cat "$T/calls")" = "$(printf 'activate   version: 2\nactivate collect: everything')" ] || { echo "$output"; false; }
            [ ! -e "$DEST.bioaf-unsafe" ]
        fi
    done
}

# Review round 8, finding 4: ownership and fingerprint come from one observation; a file that cannot be observed
# (an existence check that fails, or a file that appears between checks) is refused before any change.
@test "a destination that cannot be observed consistently is never replaced" {
    for phase in created denied; do
        rm -f "$DEST" "$DEST".bioaf-* "$T/first-check" "$T/running"
        [ "$phase" = created ] || printf '# bioaf-managed: operator\nprivate\n' > "$DEST"
        run bash -c "
            source '$HELPER'
            probe() {
                if [ \"\$*\" = \"test -e $DEST\" ] && [ ! -f '$T/first-check' ]; then
                    touch '$T/first-check'
                    [ '$phase' = created ] && printf '# bioaf-managed: operator\\nprivate\\n' > '$DEST'
                    return 1
                fi
                command \"\$@\"
            }
            validate() { return 0; }
            activate() { echo started > '$T/running'; }
            MF_PRIV=probe managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '' validate activate '$T/detail'
            echo \"rc=\$? outcome=\$MF_OUTCOME\"
        " </dev/null
        [[ "$output" == *"rc=1 outcome=install_failed"* ]] || { echo "$phase: $output"; false; }
        [ "$(cat "$DEST")" = "$(printf '# bioaf-managed: operator\nprivate')" ] && [ ! -e "$T/running" ]
    done
}

# Review round 8, finding 6: retiring the record is checked; a verified activation whose record could not be removed
# is reported, and the next pass retires the record instead of undoing the activation.
@test "a verified activation whose record cannot be retired is reported, and the retry does not undo it" {
    printf 'old\n' > "$T/old"
    bash -c "source '$HELPER'; managed_file_render test-config/v1 '$T/old'" > "$DEST"
    reconcile() {
        run bash -c "
            source '$HELPER'
            privileged() {
                if [ '${1:-}' = fail ] && [ \"\$*\" = \"rm -f $DEST.bioaf-activating\" ]; then return 1; fi
                command \"\$@\"
            }
            validate() { return 0; }
            activate() { tail -1 \"\$1\" >> '$T/calls'; }
            MF_PRIV=privileged managed_file_reconcile test-config/v2 '$T/template.yaml' '$DEST' '' validate activate '$T/detail'
            echo \"rc=\$? outcome=\$MF_OUTCOME\"
        " </dev/null
    }
    reconcile fail
    [[ "$output" == *"rc=1 outcome=record_kept"* ]] || { echo "$output"; false; }
    [[ "$output" == *"could not remove"* ]]
    reconcile
    [[ "$output" == *"rc=0 outcome=unchanged"* ]] || { echo "$output"; false; }
    # One activation in all: the verified one; the retry neither restores nor restarts anything.
    [ "$(cat "$T/calls")" = "  version: 2" ] || { cat "$T/calls"; false; }
    [ ! -e "$DEST.bioaf-activating" ] && [ ! -e "$DEST.bioaf-activating.committed" ]
}

# Review round 9, finding 1: recovery acts only on state it could establish (_mf_presence, _mf_observe). Each script
# runs in its own directory with conf as the managed file; every attempted activation is asserted.
run_script() {  # run_script <script>: bash <script> <helper>, in $T/work
    mkdir -p "$T/work"
    run bash -c 'cd "$1" && bash "$2" "$3"' _ "$T/work" "$1" "$HELPER"
}

@test "an unfinished update whose record cannot be checked stops, and the next pass recovers it" {
    cat > "$T/script.sh" <<'SCRIPT'
source "$1"
echo old > old; echo new > new
managed_file_render conf/v1 old > conf
echo old > running
validate() { return 0; }
activate() { exit 76; }
( managed_file_reconcile conf/v1 new conf "" validate activate detail ) || [ "$?" = 76 ] || exit 12
[ -e conf.bioaf-activating ] || exit 13
privileged() { if [ -e blocked ] && [ "$*" = "test -e conf.bioaf-activating" ]; then return 1; fi; command "$@"; }
activate() { tail -1 "$1" > running; echo "start $(tail -1 "$1")" >> starts; }
touch blocked
rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
echo "blocked $rc $MF_OUTCOME $(test -e conf.bioaf-activating && echo kept)"
rm blocked
rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
echo "retry $rc $MF_OUTCOME $(cat running) $(test -e conf.bioaf-activating && echo kept)"
SCRIPT
    run_script "$T/script.sh"
    [[ "$output" == *"blocked 1 rollback_failed kept"* ]] || { echo "$output"; false; }
    [[ "$output" == *"retry 0 migrated new"* ]] || { echo "$output"; false; }
    # Nothing started while the record could not be checked; the retry restarted the old file, then the new one.
    [ "$(cat "$T/work/starts")" = "$(printf 'start old\nstart new')" ] || { cat "$T/work/starts"; false; }
}

@test "a committed record whose file cannot be read is kept with its mark, and a later pass retires it" {
    cat > "$T/script.sh" <<'SCRIPT'
source "$1"
echo old > old; echo new > new
managed_file_render conf/v1 old > conf
pass=1
privileged() {
    if [ "$pass" = 1 ] && [ "$*" = "rm -f conf.bioaf-activating" ]; then return 1; fi
    if [ "$pass" = 2 ] && [ "$*" = "cat conf" ]; then return 1; fi
    command "$@"
}
validate() { return 0; }
activate() { tail -1 "$1" >> starts; }
apply() { rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?; echo "pass$pass $rc $MF_OUTCOME"; }
apply
pass=2; apply
[ -e conf.bioaf-activating ] && [ -e conf.bioaf-activating.committed ] && echo "evidence kept"
pass=3; apply
SCRIPT
    run_script "$T/script.sh"
    [[ "$output" == *"pass1 1 record_kept"* && "$output" == *"pass2 1 record_kept"* ]] || { echo "$output"; false; }
    [[ "$output" == *"evidence kept"* && "$output" == *"pass3 0 unchanged"* ]] || { echo "$output"; false; }
    [ "$(cat "$T/work/starts")" = new ] || { cat "$T/work/starts"; false; }
    [ ! -e "$T/work/conf.bioaf-activating" ] && [ ! -e "$T/work/conf.bioaf-activating.committed" ]
}

@test "a restored file whose presence cannot be confirmed is never started unvalidated" {
    cat > "$T/script.sh" <<'SCRIPT'
source "$1"
echo old > old; echo new > new
managed_file_render conf/v1 old > conf
privileged() {
    if [ -e failed ] && [ "$*" = "rm -f conf.bioaf-staged" ]; then touch recovered; fi
    if [ -e recovered ] && [ ! -e released ] && [ "$*" = "test -e conf" ]; then return 1; fi
    command "$@"
}
# The validator rejects the old file: starting it would need validation to be skipped.
validate() { ! grep -qx old "$1"; }
activate() { tail -1 "$1" >> starts; if grep -qx new "$1" && [ ! -e released ]; then touch failed; return 1; fi; }
rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
echo "first $rc $MF_OUTCOME $(test -e conf.bioaf-activating && echo kept)"
touch released
rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
echo "retry $rc $MF_OUTCOME"
SCRIPT
    run_script "$T/script.sh"
    [[ "$output" == *"first 1 rollback_failed kept"* ]] || { echo "$output"; false; }
    # Only the new file was ever started in the first pass; the old one, which validation rejects, never was.
    [ "$(head -1 "$T/work/starts")" = new ] && ! grep -qx old "$T/work/starts" || { cat "$T/work/starts"; false; }
    [[ "$output" == *"retry 1 "* ]] || { echo "$output"; false; }
}

# Review round 10, finding 6: a commit mark that cannot be written is reported as commit_failed, never record_kept;
# the next pass then undoes and reinstalls, as the guide says.
@test "a verified activation whose commit mark cannot be written is commit_failed, and the retry reinstalls" {
    cat > "$T/script.sh" <<'SCRIPT'
source "$1"
echo old > old; echo new > new
managed_file_render conf/v1 old > conf
fail=True
privileged() { if [ "$fail" = True ] && [ "$*" = "touch conf.bioaf-activating.committed" ]; then return 1; fi; command "$@"; }
validate() { return 0; }
activate() { tail -1 "$1" >> starts; }
rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
echo "pass1 $rc $MF_OUTCOME $(test -e conf.bioaf-activating && echo kept) $(test -e conf.bioaf-activating.committed && echo committed)"
fail=False
rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
echo "pass2 $rc $MF_OUTCOME"
SCRIPT
    run_script "$T/script.sh"
    # The record is kept and no commit mark exists.
    grep -qx 'pass1 1 commit_failed kept ' <<< "$output" || { echo "$output"; false; }
    [[ "$output" == *"pass2 0 migrated"* ]] || { echo "$output"; false; }
    [ "$(cat "$T/work/starts")" = "$(printf 'new\nold\nnew')" ] || { cat "$T/work/starts"; false; }
}

# Review round 11, finding 7: the outcome says what the next pass will do. A commit mark that was written but cannot be
# confirmed is commit_unconfirmed (the next pass finishes without restarting once it can read the mark); a mark left
# without its record is removed, so no orphan survives a successful retry.
@test "an unconfirmed commit mark is reported as such, and an orphan commit mark is removed by the next pass" {
    cat > "$T/script.sh" <<'SCRIPT'
source "$1"
for case in lost-confirmation retire-mark; do
    rm -rf "$case"; mkdir "$case"; cd "$case"
    echo old > old; echo new > new
    managed_file_render conf/v1 old > conf
    fail="$case"
    privileged() {
        if [ -f conf.bioaf-activating.committed ]; then
            if [ "$fail" = lost-confirmation ] && [ "$*" = "test -e conf.bioaf-activating.committed" ]; then return 1; fi
            if [ "$fail" = retire-mark ] && [ "$*" = "rm -f conf.bioaf-activating.committed" ]; then return 1; fi
        fi
        command "$@"
    }
    validate() { return 0; }
    activate() { tail -1 "$1" >> starts; }
    rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
    echo "$case pass1 $rc $MF_OUTCOME"
    fail=none
    rc=0; MF_PRIV=privileged managed_file_reconcile conf/v1 new conf "" validate activate detail || rc=$?
    echo "$case pass2 $rc $MF_OUTCOME $(cat starts | tr '\n' ' ')$(test -e conf.bioaf-activating.committed && echo orphan)"
    cd ..
done
SCRIPT
    run_script "$T/script.sh"
    [[ "$output" == *"lost-confirmation pass1 1 commit_unconfirmed"* ]] || { echo "$output"; false; }
    [[ "$output" == *"lost-confirmation pass2 0 unchanged new "* ]] || { echo "$output"; false; }
    [[ "$output" == *"retire-mark pass1 1 record_kept"* ]] || { echo "$output"; false; }
    [[ "$output" == *"retire-mark pass2 0 unchanged new "* ]] || { echo "$output"; false; }
    [[ "$output" != *orphan* ]] || { echo "$output"; false; }
}

@test "a sealed file is not recognized as their own by releases before step 12" {
    run bash -c "source '$HELPER'; MF_SEALED=1 managed_file_render test-config/v3 '$T/template.yaml'"
    printf '%s\n' "$output" > "$DEST"
    head -1 "$DEST" | grep -q ' sealed$'
    old="$T/old_managed_file.sh"
    git -C "$BATS_TEST_DIRNAME/../.." show 703b76ac:installer/managed_file.sh > "$old"
    run bash -c "source '$old'; _mf_state '$DEST' /dev/null ''"
    [ "$output" = custom ]
    run bash -c "source '$HELPER'; _mf_state '$DEST' /dev/null ''"
    [ "$output" = known ]
}

# Review round 3, finding 5 (the reviewer's probe): a pass killed between two file replacements must never lead to
# a mix of new and previous files being activated; the next pass's rollback restores the whole previous set.
@test "a pass killed between file replacements is undone whole before the next pass" {
    run bash -c '
        cd "$1" || exit 9
        source "$2" || exit 1
        for f in conf policy unit; do
            echo "previous-$f" > "$f-old"; echo "desired-$f" > "$f-new"
            managed_file_render "$f/v1" "$f-old" > "$f" || exit 2
        done
        validate() { return 0; }
        activate() { tail -1 conf >> activations; }
        verify() { tail -1 conf | grep -q previous; }
        reconcile() {
            MF_PRIV="" managed_files_reconcile "$PWD/detail" validate activate verify \
                -- conf/v2 conf-new conf "" -- policy/v2 policy-new policy "" -- unit/v2 unit-new unit ""
        }
        ( mv() { [ "$2" = "policy.bioaf-staged" ] && exit 92; command mv "$@"; }; reconcile )
        [ "$?" -eq 92 ] || exit 3
        reconcile && exit 4
        echo "outcome=$MF_OUTCOME"
        for f in conf policy unit; do echo "$f=$(tail -1 "$f")"; done
        echo "activations: $(tr "\n" " " < activations)"
    ' _ "$T" "$HELPER"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" == *"outcome=activation_failed"* ]]
    [[ "$output" == *"conf=previous-conf"* && "$output" == *"policy=previous-policy"* && "$output" == *"unit=previous-unit"* ]]
    # The only activations: the whole previous set, the new set once, then the whole previous set; never conf without
    # its filter and unit. Owner-approved change (review round 5, finding 4): the interrupted pass is undone by restoring, restarting and verifying the previous set.
    [[ "$output" == *"activations: previous-conf desired-conf previous-conf "* ]]
}

@test "the unfinished-update record is read without Bash 4 features (the reviewer's probe ran /bin/bash 3.2)" {
    ! grep -nE '\bmapfile\b|\breadarray\b' "$HELPER"
}

# ---------------------------------------------------------------------------
# Review round 4: one recovery rule (_mf_recover) for a failed install, a failed activation and an unfinished pass.
# ---------------------------------------------------------------------------

# files_review <script> [args...]: the script runs in $T with the helper sourced ($1 is the helper).
files_review() {
    local script="$1"; shift
    run bash -c 'cd "$T" || exit 9; source "$1" || exit 1; shift; '"$script" _ "$HELPER" "$@"
}

ownership_script='
echo safe-previous > old
echo safe-next > new
managed_file_render conf/v1 old > conf || exit 2
scenario="$1"
takeover() { printf "# bioaf-managed: operator\ncustom-settings\n" > conf; }
validate() { [ "$scenario" = before_install ] && takeover; return 0; }
activate() {
    tail -1 conf >> activations
    if [ "$scenario" = rollback ] && [ "$(tail -1 conf)" = safe-next ]; then takeover; return 1; fi
    [ "$scenario" = kill ] && exit 92
    return 0
}
run_it() { MF_PRIV="" managed_file_reconcile conf/v2 new conf "" validate activate detail; }
if [ "$scenario" = retry ]; then
    ( scenario=kill; run_it )
    [ "$?" -eq 92 ] || exit 3
    takeover
fi
run_it || true
echo "outcome=$MF_OUTCOME"
echo "last=$(tail -1 conf)"
'

@test "a file taken over during validation, a failed activation or before a retry is never overwritten" {
    export T
    for scenario in before_install rollback retry; do
        rm -rf "$T"/*; files_review "$ownership_script" "$scenario"
        [ "$status" -eq 0 ] || { echo "$scenario: $output"; false; }
        [[ "$output" == *"last=custom-settings"* ]] || { echo "$scenario: $output"; false; }
    done
    # A failed activation or an unfinished pass keeps its recovery evidence for the operator.
    [ -e "$T/conf.bioaf-activating" ] && [ -e "$T/conf.bioaf-previous" ]
    [[ "$output" == *"outcome=rollback_failed"* ]]
}

@test "the ownership control: an untouched file is migrated" {
    export T
    files_review "$ownership_script" control
    [[ "$output" == *"outcome=migrated"* && "$output" == *"last=safe-next"* ]] || { echo "$output"; false; }
    [ ! -e "$T/conf.bioaf-activating" ]
}

unsafe_retry_script='
echo "/var/lib/docker/containers/*/*.log" > old
echo bioaf_admit > new
echo safe-fallback > fallback
MF_SEALED=1 managed_file_render ops-agent-config/v2 old > conf || exit 2
unsafe() { grep -q /var/lib/docker/containers "$1" && ! grep -q bioaf_admit "$1"; }
validate() { [ "$scenario" != invalid ] || ! grep -q bioaf_admit "$1"; }  # rejects only the candidate
activate() { [ "$scenario" = kill ] && exit 92; grep -q safe-fallback "$1"; }
run_it() {
    MF_PRIV="" MF_SEALED=1 MF_UNSAFE_FN=unsafe MF_FALLBACK_TEMPLATE=fallback \
        managed_file_reconcile ops-agent-config/v3 new conf "" validate activate detail
}
scenario=failed_activation
if [ "$1" = interrupted ]; then
    ( scenario=kill; run_it )
    [ "$?" -eq 92 ] || exit 3
    grep -q bioaf_admit conf || exit 4
    scenario=invalid
fi
run_it && exit 5
echo "outcome=$MF_OUTCOME"
'

@test "an unsafe predecessor never reaches the active path, after a failed activation or a rejected retry" {
    export T
    for path in failed interrupted; do
        rm -rf "$T"/*; files_review "$unsafe_retry_script" "$path"
        [ "$status" -eq 0 ] || { echo "$path: $output"; false; }
        ! grep -q /var/lib/docker/containers "$T/conf" || { echo "$path: $output"; false; }
        grep -q safe-fallback "$T/conf"
        grep -q /var/lib/docker/containers "$T/conf.bioaf-unsafe"
    done
    [[ "$output" == *"outcome=invalid"* ]]
}

set3_script='
if [ ! -e conf ]; then
    for f in conf policy unit; do
        echo "previous-$f" > "$f-old"; echo "desired-$f" > "$f-new"
        managed_file_render "$f/v1" "$f-old" > "$f" || exit 2
    done
fi
validate() { return 0; }
activate() { return 0; }
run_it() {
    MF_PRIV="" managed_files_reconcile "$PWD/detail" validate activate - \
        -- conf/v2 conf-new conf "" -- policy/v2 policy-new policy "" -- unit/v2 unit-new unit ""
}
'

@test "a returned file replacement error is recovered whole and the next pass retries cleanly" {
    export T
    files_review "$set3_script"'
        ( mv() { [ "$2" = policy.bioaf-staged ] && return 1; command mv "$@"; }; run_it && exit 4; [ "$MF_OUTCOME" = install_failed ] ) || exit 6
        for f in conf policy unit; do grep -q "previous-$f" "$f" || exit 7; done
        [ ! -e conf.bioaf-activating ] || exit 8
        run_it; echo "outcome=$MF_OUTCOME"
        for f in conf policy unit; do grep -q "desired-$f" "$f" || exit 10; done
    '
    [ "$status" -eq 0 ] && [[ "$output" == *"outcome=migrated"* ]] || { echo "$output"; false; }
}

@test "a recovery that is itself interrupted is recovered again by the next pass" {
    export T
    files_review "$set3_script"'
        ( mv() { [ "$2" = policy.bioaf-staged ] && exit 92; command mv "$@"; }; run_it )
        [ "$?" -eq 92 ] || exit 3
        # The next pass is killed while restoring conf (after the record was read, before it was retired).
        ( mv() { [ "$1" = -f ] && [ "$2" = conf.bioaf-staged ] && [ "$3" = conf ] && grep -q previous-conf conf.bioaf-staged && exit 93; command mv "$@"; }; run_it )
        [ "$?" -eq 93 ] || exit 4
        [ -e conf.bioaf-activating ] && [ -e conf.bioaf-previous ] || exit 5
        run_it; echo "outcome=$MF_OUTCOME"
        for f in conf policy unit; do grep -q "desired-$f" "$f" || exit 10; done
    '
    [ "$status" -eq 0 ] && [[ "$output" == *"outcome=migrated"* ]] || { echo "$output"; false; }
}

@test "a missing or changed backup stops recovery with every file and the record left as they are" {
    export T
    files_review "$set3_script"'
        ( mv() { [ "$2" = policy.bioaf-staged ] && exit 92; command mv "$@"; }; run_it )
        echo tampered > conf.bioaf-previous
        run_it && exit 4
        echo "outcome=$MF_OUTCOME"
        grep -q desired-conf conf && grep -q previous-policy policy && [ -e conf.bioaf-activating ] || exit 5
    '
    [ "$status" -eq 0 ] && [[ "$output" == *"outcome=rollback_failed"* ]] || { echo "$output"; false; }
    [[ "$output" == *"missing or changed"* ]]
}

# ---------------------------------------------------------------------------
# Review round 5: going back ends with the service settled (findings 4 and 5). The simulated service keeps running
# what it loaded at its last activation, as systemd does until the next restart.
# ---------------------------------------------------------------------------

running_script='
echo previous > old
echo candidate > new
managed_file_render conf/v1 old > conf || exit 2
tail -1 conf > running
validate() { [ "$phase" != reject ] || ! grep -q candidate "$1"; }
activate() { tail -1 "$1" > running; echo "activate $(tail -1 "$1")" >> calls; }
verify() { [ "$phase" = interrupt ] && exit 92; [ "$(tail -1 "$1")" = "$(cat running)" ]; }
run_it() { MF_PRIV="" managed_files_reconcile detail validate activate verify -- conf/v2 "$1" conf ""; }
( phase=interrupt; run_it new )
[ "$?" -eq 92 ] && [ "$(cat running)" = candidate ] || exit 3
phase=normal
case "$1" in
    rejected) phase=reject; run_it new && exit 4 ;;
    previous-release) MF_PRIV="" managed_files_reconcile detail validate activate verify -- conf/v1 old conf "" || exit 5 ;;
    resumed) run_it new || exit 6 ;;
esac
echo "outcome=$MF_OUTCOME installed=$(tail -1 conf) running=$(cat running)"
'

@test "after an activation cut short, the service runs what is installed whether the retry is rejected, older or resumed" {
    export T
    for path in rejected previous-release resumed; do
        rm -rf "$T"/*; files_review "$running_script" "$path"
        [ "$status" -eq 0 ] || { echo "$path: $output"; false; }
        case "$path" in
            rejected) [[ "$output" == *"outcome=invalid installed=previous running=previous"* ]] ;;
            previous-release) [[ "$output" == *"outcome=unchanged installed=previous running=previous"* ]] ;;
            resumed) [[ "$output" == *"outcome=migrated installed=candidate running=candidate"* ]] ;;
        esac || { echo "$path: $output"; false; }
        [ ! -e "$T/conf.bioaf-activating" ]
    done
}

@test "a fresh install cut short is stopped before its record is retired, and a failed stop keeps the record" {
    export T
    script='
        echo candidate > new
        validate() { [ "$phase" != reject ]; }
        activate() { echo candidate > running; }
        verify() { [ "$phase" = interrupt ] && exit 92; return 1; }
        deactivate() { [ "${STOP_FAILS:-0}" = 1 ] && return 1; echo stopped > running; }
        run_it() { MF_PRIV="" MF_DEACTIVATE_FN=deactivate managed_files_reconcile detail validate activate verify -- conf/v1 new conf ""; }
        ( phase=interrupt; run_it )
        [ "$?" -eq 92 ] || exit 3
        phase=reject
        run_it && exit 4
        echo "outcome=$MF_OUTCOME running=$(cat running)"
    '
    files_review "$script"
    [[ "$output" == *"outcome=invalid running=stopped"* ]] || { echo "$output"; false; }
    [ ! -e "$T/conf" ] && [ ! -e "$T/conf.bioaf-activating" ]
    rm -rf "$T"/*
    STOP_FAILS=1 files_review "$script"
    [[ "$output" == *"outcome=rollback_failed running=candidate"* ]] || { echo "$output"; false; }
    [ -e "$T/conf.bioaf-activating" ]
}

@test "a file changed during the health check is never reported installed, after an activation or a rollback" {
    export T
    script='
        echo previous > old; echo candidate > new
        managed_file_render conf/v1 old > conf || exit 2
        validate() { return 0; }
        activate() { return 0; }
        verify() {
            if [ "$1" = activation ] || { [ "$1" = rollback ] && grep -q previous conf; }; then
                printf "# bioaf-managed: operator\nOPERATOR\n" > conf; return 0
            fi
            [ "$1" = rollback ] && return 1
            return 0
        }
        checked() { verify "$when"; }
        when="$1"
        MF_PRIV="" managed_files_reconcile detail validate activate checked -- conf/v2 new conf "" && echo success
        echo "outcome=$MF_OUTCOME"
    '
    for when in activation rollback none; do
        rm -rf "$T"/*; files_review "$script" "$when"
        case "$when" in
            none) [[ "$output" == *success* && "$output" == *"outcome=migrated"* ]] ;;
            *) [[ "$output" != *success* && "$output" == *"outcome=rollback_failed"* ]] && grep -q OPERATOR "$T/conf" \
                && [ -e "$T/conf.bioaf-activating" ] ;;
        esac || { echo "$when: $output"; false; }
    done
}
