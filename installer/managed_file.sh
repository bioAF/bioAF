#!/usr/bin/env bash
# shellcheck shell=bash
# Reconcile one host file that bioAF manages (a service's config or unit file) with the template
# this release ships. Sourced by ./bioaf; the Ops Agent config is the first consumer (plan 22) and
# the update-agent systemd unit is the second (plan 23).
#
#   managed_file_reconcile <identity> <template> <dest> <legacy_sha256s> <validate_fn> <activate_fn> <detail_dir>
#
# The installed file is the template prefixed with one marker line:
#   # bioaf-managed: <identity> sha256=<sha256 of the template>
# What is at <dest> decides the outcome (MF_OUTCOME; return 0 for the first four, 1 otherwise):
#   unchanged         already the rendered template: nothing is validated, written or restarted
#   installed         nothing there: validated, installed atomically, activated
#   migrated          a known file (an intact managed marker of any version, or a whole-file hash in
#                     <legacy_sha256s>, space-separated) is replaced the same way
#   operator_managed  the file contains the line "# bioaf-managed: operator": left alone
#   custom            anything else, including a managed file edited after install: left alone; the
#                     rendered candidate is saved to <detail_dir> for the operator to merge
#   install_failed    staging, backing up or installing the file failed: the current file is unchanged
#                     and nothing was activated
#   invalid           <validate_fn> rejected the staged candidate: nothing installed
#   activation_failed <activate_fn> failed: the previous file was restored and reactivated
#   rollback_failed   the previous file could not be restored, or reactivating it failed too
#
# The callbacks are function names, called as `<fn> <path>` (validate gets the staged candidate,
# activate the installed path); no command string is evaluated. MF_PRIV, when set (e.g. sudo),
# prefixes the file operations at <dest>. Callers keep template rendering, legacy recognition,
# privileges and service policy.
#
# Output safety: <dest> and candidate content are never printed. Callback output goes to the
# terminal only when stdout is one; otherwise it goes to <detail_dir>/<identity>.log (mode 600).
# <detail_dir> must be host-only: not a directory the backend mounts (update-status, update-requests,
# backups). Under the update agent this script's output is captured into the agent's private
# host-only/agent.log, or into the service's stdout/stderr (the journal) when that log is unavailable;
# neither is web-visible, but raw detail still belongs only in <detail_dir>.

_mf_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi
}

managed_file_render() {
    # MF_SEALED=1 adds " sealed" to the marker: releases before plan step 12 do not recognize such a file as theirs
    # (their marker pattern ends at the hash), so a downgrade never replaces it with an older, broader version.
    local identity="$1" template="$2" seal=""
    [ "${MF_SEALED:-0}" = 1 ] && seal=" sealed"
    printf '# bioaf-managed: %s sha256=%s%s\n' "$identity" "$(_mf_sha256 < "$template")" "$seal"
    cat "$template"
}

# _mf_state <dest> <rendered> <legacy_sha256s>: absent | current | operator | known | custom
_mf_state() {
    local dest="$1" rendered="$2" legacy="$3" first marked_sha body_sha whole_sha h
    if ! ${MF_PRIV:-} test -e "$dest"; then echo absent; return; fi
    if ${MF_PRIV:-} cmp -s "$dest" "$rendered"; then echo current; return; fi
    if ${MF_PRIV:-} grep -qx '# bioaf-managed: operator' "$dest"; then echo operator; return; fi
    first=$(${MF_PRIV:-} head -n 1 "$dest")
    if [[ "$first" =~ ^#\ bioaf-managed:\ [^[:space:]]+\ sha256=([0-9a-f]{64})(\ sealed)?$ ]]; then
        marked_sha="${BASH_REMATCH[1]}"
        body_sha=$(${MF_PRIV:-} tail -n +2 "$dest" | _mf_sha256)
        if [ "$body_sha" = "$marked_sha" ]; then echo known; return; fi
        echo custom; return
    fi
    whole_sha=$(${MF_PRIV:-} cat "$dest" | _mf_sha256)
    for h in $legacy; do
        if [ "$h" = "$whole_sha" ]; then echo known; return; fi
    done
    echo custom
}

# _mf_quiet <log> <fn> <args...>: run a callback, its output to the terminal or to the restricted log.
_mf_quiet() {
    local log="$1"; shift
    if [ -t 1 ]; then "$@"; return; fi
    ( umask 077; : >> "$log" )
    chmod 600 "$log"
    "$@" >> "$log" 2>&1
}

# managed_file_reconcile <identity> <template> <dest> <legacy_sha256s> <validate_fn> <activate_fn> <detail_dir>
#     One file: managed_files_reconcile with a single entry (validate gets the staged file; activate runs once).
managed_file_reconcile() {
    # MF_VERIFY_FN (optional): confirms the running service after an activation, the restored one's included.
    MF_REACTIVATE_WITHOUT_PREVIOUS="${MF_REACTIVATE_WITHOUT_PREVIOUS:-1}" \
        managed_files_reconcile "$7" "$5" "$6" "${MF_VERIFY_FN:--}" -- "$1" "$2" "$3" "$4"
}

# managed_files_reconcile <detail_dir> <validate_fn> <activate_fn> <verify_fn|-> -- <identity> <template> <dest> <legacy> [-- ...]
#     A set of files that are only ever active together (a collector's config, filter and unit). Every file is
#     classified first; any custom file stops the set unchanged (its candidate saved), an operator-managed one
#     leaves the whole set to the operator, and a set that is entirely current changes nothing. Otherwise every
#     file is rendered and staged, <validate_fn> gets every staged path at once (in entry order), each known file
#     is backed up, all are installed, then <activate_fn> runs once with every destination and <verify_fn> (when
#     not -) must confirm the running service. On any failure the whole previous set is restored (new files
#     removed) and reactivated; with no previous file at all nothing is reactivated unless
#     MF_REACTIVATE_WITHOUT_PREVIOUS=1 (a service that runs without the file, like the Ops Agent); MF_DEACTIVATE_FN,
#     when set, is then called with every destination to stop what the failed activation started.
#     MF_UNSAFE_FN, when set, is called with each previous file before it is reactivated: a 0 status means that
#     predecessor must never run again (for example an older, broader collector config). Its replacement is then
#     MF_FALLBACK_TEMPLATE rendered with the same identity (safe until the next reconcile), or, without one, the
#     file is removed; the outcome is rolled_back_safe and the predecessor is kept at <dest>.bioaf-unsafe.
#     Outcomes in MF_OUTCOME as for one file, plus rolled_back_safe; status 0 for unchanged, installed, migrated
#     and operator_managed.
# shellcheck disable=SC2034  # MF_OUTCOME is read by the caller.
managed_files_reconcile() {
    local detail_dir="$1" validate_fn="$2" activate_fn="$3" verify_fn="$4"
    shift 4
    local -a ids=() templates=() dests=() legacies=() states=() rendered=()
    while [ "$#" -gt 0 ]; do
        [ "$1" = -- ] && shift
        ids+=("$1"); templates+=("$2"); dests+=("$3"); legacies+=("$4")
        shift 4
    done
    local n="${#ids[@]}" i name log state any_previous=false all_current=true changed_known=false
    MF_OUTCOME=""
    ( umask 077; mkdir -p "$detail_dir" )
    log="$detail_dir/${ids[0]//\//-}.log"
    local marker="${dests[0]}.bioaf-activating"
    # A pass that ended between recording the set and deciding its outcome (killed while replacing files or while
    # activating) left the record. The original set is put back first, whole, from that pass's backups (review round
    # 3, finding 5), so no mix of new and previous files is ever activated; then this pass reconciles as usual.
    if ${MF_PRIV:-} test -e "$marker"; then
        _mf_undo_unfinished || { MF_OUTCOME=rollback_failed; return 1; }
    fi
    for ((i = 0; i < n; i++)); do
        rendered[i]=$(mktemp) || { MF_OUTCOME=install_failed; echo "Could not render ${templates[i]}, so nothing was changed."; return 1; }
        if ! managed_file_render "${ids[i]}" "${templates[i]}" > "${rendered[i]}"; then
            rm -f "${rendered[@]}"
            MF_OUTCOME=install_failed
            echo "Could not render ${templates[i]}, so ${dests[i]} was not changed."
            return 1
        fi
        states[i]=$(_mf_state "${dests[i]}" "${rendered[i]}" "${legacies[i]}")
        [ "${states[i]}" = current ] || all_current=false
    done
    if [ "$all_current" = true ]; then
        MF_OUTCOME=unchanged; rm -f "${rendered[@]}"; return 0
    fi
    for ((i = 0; i < n; i++)); do
        if [ "${states[i]}" = operator ]; then
            MF_OUTCOME=operator_managed
            echo "${dests[i]} is marked operator-managed; bioAF left it unchanged. It must stay compatible with what this release expects."
            rm -f "${rendered[@]}"; return 0
        fi
    done
    for ((i = 0; i < n; i++)); do
        [ "${states[i]}" = custom ] || continue
        name="${ids[i]//\//-}"
        MF_OUTCOME=custom
        echo "${dests[i]} is not a file bioAF recognizes, so it was left unchanged."
        if ( umask 077; cp "${rendered[i]}" "$detail_dir/$name.candidate" ) && chmod 600 "$detail_dir/$name.candidate"; then
            if [ -t 1 ]; then ${MF_PRIV:-} diff -u "${dests[i]}" "$detail_dir/$name.candidate" || true; fi
            echo "Merge $detail_dir/$name.candidate into it (or replace it), then rerun."
        else
            echo "The candidate could not be saved to $detail_dir; render it with managed_file_render, merge it, then rerun."
        fi
        echo "To keep your own file, add the line '# bioaf-managed: operator' to it."
        rm -f "${rendered[@]}"; return 1
    done

    # Stage every file (each checked: callers run this on the left of `||`, where Bash ignores errexit).
    local -a staged=()
    for ((i = 0; i < n; i++)); do
        staged[i]="${dests[i]}.bioaf-staged"
        if ! { ${MF_PRIV:-} mkdir -p "$(dirname "${dests[i]}")" \
            && ${MF_PRIV:-} cp "${rendered[i]}" "${staged[i]}" \
            && ${MF_PRIV:-} chmod 644 "${staged[i]}"; }; then
            ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
            rm -f "${rendered[@]}"
            MF_OUTCOME=install_failed
            echo "Could not stage the new ${dests[i]}, so nothing was changed."
            return 1
        fi
    done
    rm -f "${rendered[@]}"
    if ! _mf_quiet "$log" "$validate_fn" "${staged[@]}"; then
        ${MF_PRIV:-} rm -f "${staged[@]}"
        MF_OUTCOME=invalid
        if [ "$n" -eq 1 ]; then
            echo "The new ${dests[0]} did not pass validation, so nothing was changed. Details: $log"
        else
            echo "The new ${ids[0]%%/*} files did not pass validation, so nothing was changed. Details: $log"
        fi
        return 1
    fi
    for ((i = 0; i < n; i++)); do
        [ "${states[i]}" = known ] || continue
        any_previous=true
        if ! ${MF_PRIV:-} cp -p "${dests[i]}" "${dests[i]}.bioaf-previous"; then
            ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
            MF_OUTCOME=install_failed
            echo "Could not keep a copy of the current ${dests[i]}, so nothing was changed."
            return 1
        fi
        changed_known=true
    done
    # Recorded before anything is replaced and cleared once the outcome is decided: a pass that ends in between
    # leaves it, and the next pass resumes the activation instead of taking the installed files as current.
    if ! printf '%s\n' "${states[@]}" | ${MF_PRIV:-} tee "$marker" > /dev/null; then
        ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
        MF_OUTCOME=install_failed
        echo "Could not record the update of ${dests[0]}, so nothing was changed."
        return 1
    fi
    local installed=0
    for ((i = 0; i < n; i++)); do
        if ! ${MF_PRIV:-} mv -f "${staged[i]}" "${dests[i]}"; then
            ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
            MF_OUTCOME=install_failed
            if [ "$installed" -eq 0 ]; then
                echo "Could not install the new ${dests[i]}; the current one is unchanged and still active."
                return 1
            fi
            echo "Could not install the new ${dests[i]}; restoring the files already replaced."
            _mf_restore "$installed" || { MF_OUTCOME=rollback_failed; return 1; }
            return 1
        fi
        installed=$((i + 1))
    done
    _mf_activate_set
}

# _mf_undo_unfinished: put back the whole original set an unfinished pass recorded (uses the caller's arrays): a
# file that was known gets its backup, one that was absent is removed, one that was current is left. Then the record
# is cleared. Fails, changing nothing further, when the record or a needed backup is missing.
_mf_undo_unfinished() {
    local -a recorded=()
    local i
    local line
    while IFS= read -r line; do recorded+=("$line"); done < <(${MF_PRIV:-} cat "$marker")  # Bash 3 as well (no Bash 4 array readers)
    if [ "${#recorded[@]}" -ne "$n" ]; then
        echo "An unfinished update of ${dests[0]} left a record that does not match this file set; nothing was changed."
        return 1
    fi
    for ((i = 0; i < n; i++)); do
        if [ "${recorded[i]}" = known ] && ! ${MF_PRIV:-} test -e "${dests[i]}.bioaf-previous"; then
            echo "An unfinished update of ${dests[0]} cannot be undone: the copy of ${dests[i]} it kept is missing."
            return 1
        fi
    done
    echo "A previous update of ${dests[0]} did not finish; restoring the files it replaced before continuing."
    for ((i = 0; i < n; i++)); do
        case "${recorded[i]}" in
            known) ${MF_PRIV:-} cp -p "${dests[i]}.bioaf-previous" "${dests[i]}" || return 1 ;;
            absent) ${MF_PRIV:-} rm -f "${dests[i]}" || return 1 ;;
        esac
        ${MF_PRIV:-} rm -f "${dests[i]}.bioaf-staged" 2>/dev/null || true
    done
    ${MF_PRIV:-} rm -f "$marker"
}

# _mf_activate_set: activate and verify the installed set of the running reconcile; on failure restore the previous
# set (or its safe fallback), reactivate it and verify that too. Uses the caller's arrays and settings, and clears
# the unfinished-update record once the outcome is decided.
_mf_activate_set() {
    local status=0
    _mf_activate_set_once || status=$?
    ${MF_PRIV:-} rm -f "$marker" 2>/dev/null || true
    return "$status"
}

_mf_activate_set_once() {
    if _mf_quiet "$log" "$activate_fn" "${dests[@]}" \
        && { [ "$verify_fn" = - ] || _mf_quiet "$log" "$verify_fn" "${dests[@]}"; }; then
        [ "$changed_known" = true ] && MF_OUTCOME=migrated || MF_OUTCOME=installed
        return 0
    fi

    if [ "$n" -eq 1 ]; then
        echo "Activating the new ${dests[0]} failed; restoring the previous one. Details: $log"
    else
        echo "Activating the new ${ids[0]%%/*} files failed; restoring the previous ones. Details: $log"
    fi
    _mf_restore "$n" || { MF_OUTCOME=rollback_failed; return 1; }
    if [ "$any_previous" = false ] && [ "${MF_REACTIVATE_WITHOUT_PREVIOUS:-0}" != 1 ]; then
        MF_OUTCOME=activation_failed
        # Nothing to go back to: MF_DEACTIVATE_FN (when set) stops whatever the failed activation started.
        if [ -n "${MF_DEACTIVATE_FN:-}" ]; then _mf_quiet "$log" "$MF_DEACTIVATE_FN" "${dests[@]}" || true; fi
        return 1
    fi
    if ! _mf_quiet "$log" "$activate_fn" "${dests[@]}"; then
        MF_OUTCOME=rollback_failed
        echo "Reactivating the previous file set also failed. Details: $log"
        return 1
    fi
    # The restored set must be running as well as written (review round 2, finding 5).
    if [ "$verify_fn" != - ] && ! _mf_quiet "$log" "$verify_fn" "${dests[@]}"; then
        MF_OUTCOME=rollback_failed
        echo "The previous file set was restored and reactivated but did not verify. Details: $log"
        return 1
    fi
    [ "$MF_OUTCOME" = rolled_back_safe ] || MF_OUTCOME=activation_failed
    return 1
}

# _mf_restore <count>: put back the previous version of the first <count> entries of the running reconcile (or
# remove a file that had none). An unsafe predecessor (MF_UNSAFE_FN) is replaced by its safe fallback instead,
# and MF_OUTCOME becomes rolled_back_safe. Fails when any file could not be put back.
_mf_restore() {
    local count="$1" i dest previous ok=true fallback
    for ((i = 0; i < count; i++)); do
        dest="${dests[i]}"
        previous="$dest.bioaf-previous"
        if [ "${states[i]}" = known ]; then
            if [ -n "${MF_UNSAFE_FN:-}" ] && "$MF_UNSAFE_FN" "$previous"; then
                ${MF_PRIV:-} mv -f "$previous" "$dest.bioaf-unsafe" || ok=false
                if [ -n "${MF_FALLBACK_TEMPLATE:-}" ]; then
                    fallback=$(mktemp)
                    if managed_file_render "${ids[i]}" "$MF_FALLBACK_TEMPLATE" > "$fallback" \
                        && ${MF_PRIV:-} cp "$fallback" "$dest.bioaf-staged" && ${MF_PRIV:-} chmod 644 "$dest.bioaf-staged" \
                        && ${MF_PRIV:-} mv -f "$dest.bioaf-staged" "$dest"; then :; else ok=false; fi
                    rm -f "$fallback"
                else
                    ${MF_PRIV:-} rm -f "$dest" || ok=false
                fi
                MF_OUTCOME=rolled_back_safe
                echo "The previous $dest collected more than this release allows, so it was not restored (kept at $dest.bioaf-unsafe)."
                continue
            fi
            ${MF_PRIV:-} mv -f "$previous" "$dest" || ok=false
        elif [ "${states[i]}" = absent ]; then
            ${MF_PRIV:-} rm -f "$dest" || ok=false
        fi
        # A current file was reinstalled byte for byte: it is already the previous version.
    done
    if [ "$ok" = false ]; then
        echo "Could not restore the previous file set; the new, failing files may still be in place."
        return 1
    fi
}
