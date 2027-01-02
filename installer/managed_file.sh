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
#   rollback_failed   the previous file could not be restored (or a file was changed by someone else during the
#                     update: everything is then left as it is, with its record and backups), or the restored
#                     file did not validate, reactivate or verify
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

# _mf_observe <path> <snapshot>: one privileged observation of <path> (review round 8, finding 4). Prints its sha256
# and leaves its bytes in <snapshot> (a private local file); prints "absent" only when its absence is confirmed by a
# successful check, and "unreadable" otherwise (a failed privileged command, or a file that appeared meanwhile).
# Ownership and fingerprint always come from the same observation.
_mf_observe() {
    case "$(_mf_presence "$1")" in
        present)
            ${MF_PRIV:-} cat "$1" > "$2" 2>/dev/null || { echo unreadable; return; }
            _mf_sha256 < "$2" ;;
        absent) echo absent ;;
        *) echo unreadable ;;
    esac
}

# _mf_presence <path>: present | absent | unknown, the one presence decision (review round 9, finding 1). Each answer
# needs a successful privileged check of its own: a failed command (or a path that changed between the two checks)
# is unknown, never absent. Every record, commit mark and destination check uses it.
_mf_presence() {
    if ${MF_PRIV:-} test -e "$1"; then echo present
    elif ${MF_PRIV:-} test ! -e "$1"; then echo absent
    else echo unknown; fi
}

# _mf_classify <snapshot> <identity> <rendered> <legacy_sha256s>: absent | current | operator | known | custom |
# unreadable, decided from one observation (_mf_observe), without reading the destination again.
_mf_classify() {
    local snap="$1" identity="$2" rendered="$3" legacy="$4" first marked_sha body_sha h
    case "$identity" in absent | unreadable) echo "$identity"; return ;; esac
    if cmp -s "$snap" "$rendered"; then echo current; return; fi
    if grep -qx '# bioaf-managed: operator' "$snap"; then echo operator; return; fi
    first=$(head -n 1 "$snap")
    if [[ "$first" =~ ^#\ bioaf-managed:\ [^[:space:]]+\ sha256=([0-9a-f]{64})(\ sealed)?$ ]]; then
        marked_sha="${BASH_REMATCH[1]}"
        body_sha=$(tail -n +2 "$snap" | _mf_sha256)
        if [ "$body_sha" = "$marked_sha" ]; then echo known; return; fi
        echo custom; return
    fi
    for h in $legacy; do
        if [ "$h" = "$identity" ]; then echo known; return; fi
    done
    echo custom
}

# _mf_state <dest> <rendered> <legacy_sha256s>: the classification of one observation of <dest>.
_mf_state() {
    local snap identity
    snap=$( (umask 077; mktemp) ) || { echo unreadable; return; }
    identity=$(_mf_observe "$1" "$snap")
    _mf_classify "$snap" "$identity" "$2" "$3"
    rm -f "$snap"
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
#     removed) by _mf_recover, the one recovery rule (it also recovers a pass that was cut short), then validated
#     and reactivated; with no previous file at all nothing is reactivated unless
#     MF_REACTIVATE_WITHOUT_PREVIOUS=1 (a service that runs without the file, like the Ops Agent); MF_DEACTIVATE_FN,
#     when set, is then called with every destination to stop what the failed activation started.
#     MF_UNSAFE_FN, when set, is called with each previous file before it is reactivated: a 0 status means that
#     predecessor must never run again (for example an older, broader collector config), 1 that it is confirmed
#     safe, and any other status that it could not be inspected, which is handled as unsafe. Its replacement is then
#     MF_FALLBACK_TEMPLATE rendered with the same identity (safe until the next reconcile), or, without one, the
#     file is removed; the outcome is rolled_back_safe and the predecessor is kept at <dest>.bioaf-unsafe.
#     Outcomes in MF_OUTCOME as for one file, plus rolled_back_safe; status 0 for unchanged, installed, migrated
#     and operator_managed.
# shellcheck disable=SC2034  # MF_OUTCOME is read by the caller.
managed_files_reconcile() {
    local detail_dir="$1" validate_fn="$2" activate_fn="$3" verify_fn="$4"
    shift 4
    local -a ids=() templates=() dests=() legacies=() states=() rendered=() origs=() news=() fallbacks=() restored=()
    while [ "$#" -gt 0 ]; do
        [ "$1" = -- ] && shift
        ids+=("$1"); templates+=("$2"); dests+=("$3"); legacies+=("$4")
        shift 4
    done
    local n="${#ids[@]}" i name log state snapshot any_previous=false all_current=true changed_known=false
    MF_OUTCOME=""
    ( umask 077; mkdir -p "$detail_dir" )
    log="$detail_dir/${ids[0]//\//-}.log"
    local marker="${dests[0]}.bioaf-activating"
    # A pass that ended between recording the set and deciding its outcome (killed while replacing files, activating
    # or restoring) left the record, and the service may be running anything it installed. The pass is undone first
    # by the same owner as a failed activation (_mf_return_to_previous): the previous set is restored (no mix, no
    # unsafe predecessor, no file changed since), then running again and verified, or a fresh install is stopped,
    # before the record is retired (review round 5, finding 4); then this pass reconciles as usual.
    # Evidence of an earlier pass decides before anything else, and only evidence that could be established (review
    # round 9, finding 1): a record or commit mark whose presence cannot be checked stops the pass with both kept.
    local record committed
    record=$(_mf_presence "$marker")
    committed=$(_mf_presence "$marker.committed")
    if [ "$record" = unknown ] || [ "$committed" = unknown ]; then
        MF_OUTCOME=rollback_failed
        echo "bioAF could not check for an unfinished update of ${dests[0]} ($marker), so nothing was changed. Rerun once it is readable."
        return 1
    fi
    if [ "$record" = present ]; then
        _mf_load_record || { MF_OUTCOME=rollback_failed; return 1; }
    fi
    # A pass that verified its activation but could not retire the record marked it committed: with every file still
    # what it installed, the record is retired, never undone (review round 8, finding 6). A file that cannot be read,
    # or one changed since (for example taken over by an operator), keeps the record and its commit mark.
    # A commit mark without its record is what a retirement that removed the record but not the mark leaves: it is
    # removed (checked) before anything else (review round 11, finding 7).
    if [ "$record" = absent ] && [ "$committed" = present ]; then
        if ! ${MF_PRIV:-} rm -f "$marker.committed" || [ "$(_mf_presence "$marker.committed")" != absent ]; then
            MF_OUTCOME=record_kept
            echo "bioAF could not remove $marker.committed, left by an earlier update of ${dests[0]}. Remove it, then rerun."
            return 1
        fi
        committed=absent
    fi
    if [ "$record" = present ] && [ "$committed" = present ]; then
        if ! _mf_is_set news >/dev/null; then
            MF_OUTCOME=record_kept
            echo "${dests[0]} could not be confirmed as the update bioAF verified, so its record ($marker) was kept. Rerun once it is readable, or resolve it and remove the record."
            return 1
        fi
        _mf_retire_record || { MF_OUTCOME=record_kept; return 1; }
        record=absent
    fi
    if [ "$record" = present ]; then
        echo "A previous update of ${dests[0]} did not finish; restoring and restarting what it replaced before continuing."
        _mf_return_to_previous || { MF_OUTCOME=rollback_failed; return 1; }
    fi
    for ((i = 0; i < n; i++)); do
        rendered[i]=$(mktemp) || { MF_OUTCOME=install_failed; echo "Could not render ${templates[i]}, so nothing was changed."; return 1; }
        if ! managed_file_render "${ids[i]}" "${templates[i]}" > "${rendered[i]}"; then
            rm -f "${rendered[@]}"
            MF_OUTCOME=install_failed
            echo "Could not render ${templates[i]}, so ${dests[i]} was not changed."
            return 1
        fi
        # State and fingerprint from one observation (review round 8, finding 4).
        snapshot=$( (umask 077; mktemp) ) || { rm -f "${rendered[@]}"; MF_OUTCOME=install_failed; return 1; }
        origs[i]=$(_mf_observe "${dests[i]}" "$snapshot")
        states[i]=$(_mf_classify "$snapshot" "${origs[i]}" "${rendered[i]}" "${legacies[i]}")
        rm -f "$snapshot"
        news[i]=$(_mf_sha256 < "${rendered[i]}")
        if [ "${states[i]}" = unreadable ]; then
            rm -f "${rendered[@]}"
            MF_OUTCOME=install_failed
            echo "${dests[i]} could not be inspected, so bioAF left every file as it is. Rerun once it is readable."
            return 1
        fi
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
    # Every file must still be the one classified (review round 4, finding 2): a file changed meanwhile (for example
    # marked operator-managed during validation) is never backed up over or replaced.
    if ! _mf_unchanged_since_classified; then
        ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
        MF_OUTCOME=install_failed
        return 1
    fi
    for ((i = 0; i < n; i++)); do
        fallbacks[i]=-
        [ "${states[i]}" = known ] || continue
        any_previous=true
        if ! ${MF_PRIV:-} cp -p "${dests[i]}" "${dests[i]}.bioaf-previous" \
            || [ "$(_mf_identity "${dests[i]}.bioaf-previous")" != "${origs[i]}" ]; then
            ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
            MF_OUTCOME=install_failed
            echo "Could not keep a copy of the current ${dests[i]}, so nothing was changed."
            return 1
        fi
        changed_known=true
        if [ -n "${MF_FALLBACK_TEMPLATE:-}" ]; then
            fallbacks[i]=$(managed_file_render "${ids[i]}" "$MF_FALLBACK_TEMPLATE" | _mf_sha256)
        fi
    done
    # Recorded before anything is replaced and retired only once the outcome is decided or the set is recovered: a
    # pass that ends in between leaves it, and the next pass recovers the set it describes before anything else.
    if ! { ${MF_PRIV:-} rm -f "$marker.committed" && [ "$(_mf_presence "$marker.committed")" = absent ] && _mf_write_record; }; then
        ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
        MF_OUTCOME=install_failed
        echo "Could not record the update of ${dests[0]}, so nothing was changed."
        return 1
    fi
    local installed=0
    for ((i = 0; i < n; i++)); do
        if [ "$(_mf_identity "${dests[i]}")" != "${origs[i]}" ] || ! ${MF_PRIV:-} mv -f "${staged[i]}" "${dests[i]}"; then
            ${MF_PRIV:-} rm -f "${staged[@]}" 2>/dev/null || true
            MF_OUTCOME=install_failed
            if [ "$installed" -eq 0 ]; then
                echo "Could not install the new ${dests[i]}; the current one is unchanged and still active."
            else
                echo "Could not install the new ${dests[i]}; restoring the files already replaced."
            fi
            # Nothing of this pass was activated: the files are recovered and the record retired.
            _mf_recover || { MF_OUTCOME=rollback_failed; return 1; }
            _mf_retire_record || { MF_OUTCOME=rollback_failed; return 1; }
            MF_OUTCOME=install_failed
            return 1
        fi
        installed=$((i + 1))
    done
    _mf_activate_set
}

# _mf_identity <path>: the sha256 of a file, "absent" when its absence is confirmed, else "unreadable" (which
# matches no recorded identity, so every check it feeds refuses).
_mf_identity() {
    local snap identity
    snap=$( (umask 077; mktemp) ) || { echo unreadable; return; }
    identity=$(_mf_observe "$1" "$snap")
    rm -f "$snap"
    echo "$identity"
}

# _mf_retire_record: the one owner of retiring the record (review round 8, finding 6), on every completion path.
# Succeeds only when the record and its commit mark are confirmed gone; otherwise says so and fails.
_mf_retire_record() {
    if ${MF_PRIV:-} rm -f "$marker" && [ "$(_mf_presence "$marker")" = absent ] \
        && ${MF_PRIV:-} rm -f "$marker.committed" && [ "$(_mf_presence "$marker.committed")" = absent ]; then
        return 0
    fi
    echo "bioAF could not remove $marker, the record of its update of ${dests[0]}. Remove it once the files are settled."
    return 1
}

# _mf_unchanged_since_classified: every destination is still what this pass classified (uses the caller's arrays).
_mf_unchanged_since_classified() {
    local i
    for ((i = 0; i < n; i++)); do
        if [ "$(_mf_identity "${dests[i]}")" != "${origs[i]}" ]; then
            echo "${dests[i]} changed while bioAF was updating it, so nothing was changed. Rerun once it is settled."
            return 1
        fi
    done
}

# The record of an update in progress, one line per member in entry order:
#   <state> <original sha256|absent> <new sha256> <fallback sha256|->
# It names the only contents each destination may have while the update is undone, and what its backup must be.
_mf_write_record() {
    local i
    for ((i = 0; i < n; i++)); do
        printf '%s %s %s %s\n' "${states[i]}" "${origs[i]}" "${news[i]}" "${fallbacks[i]}"
    done | ${MF_PRIV:-} tee "$marker" > /dev/null
}

_mf_load_record() {
    local line st o nw fb count=0
    states=(); origs=(); news=(); fallbacks=()
    while IFS= read -r line; do  # Bash 3 as well (no Bash 4 array readers)
        read -r st o nw fb <<< "$line"
        case "$st" in known | absent | current) ;; *) count=-1; break ;; esac
        [ -n "$fb" ] || { count=-1; break; }
        states+=("$st"); origs+=("$o"); news+=("$nw"); fallbacks+=("$fb")
        count=$((count + 1))
    done < <(${MF_PRIV:-} cat "$marker")
    if [ "$count" -ne "$n" ]; then
        echo "An unfinished update of ${dests[0]} left a record that does not match this file set; nothing was changed. Resolve it, then remove $marker."
        return 1
    fi
}

# _mf_recover: put back the whole set the record describes (uses the caller's arrays): a known file gets its backup,
# an absent one is removed, a current one (and any member never replaced) is left. The one rule for a failed install, a failed activation and an
# unfinished pass. Nothing is written until every member and every backup is verified against the record: a member
# that is neither its original, the new file nor its fallback was changed by someone else, and recovery stops with
# the record and backups kept. An unsafe predecessor (MF_UNSAFE_FN) is never put back: its safe fallback
# (MF_FALLBACK_TEMPLATE, rendered with the same identity) is, or the file is removed; MF_OUTCOME becomes
# rolled_back_safe and the predecessor is kept at <dest>.bioaf-unsafe. Restores copy (backups stay until the record is
# retired), so an interrupted recovery is recovered again by the next pass. Every member is confirmed restored, and
# what it now is goes to the caller's ``restored`` array; the record is kept (its caller retires it once the running
# service is settled). Fails when anything could not be verified, restored or confirmed.
_mf_recover() {
    local i dest previous current target fallback verdict
    restored=()
    for ((i = 0; i < n; i++)); do
        dest="${dests[i]}"
        current=$(_mf_identity "$dest")
        if [ "$current" != "${origs[i]}" ] && [ "$current" != "${news[i]}" ] && [ "$current" != "${fallbacks[i]}" ]; then
            echo "$dest changed while bioAF was updating it, so bioAF left every file as it is. The files it replaced are kept beside each one (.bioaf-previous); once settled, remove $marker and rerun."
            return 1
        fi
        if [ "${states[i]}" = known ] && [ "$(_mf_identity "$dest.bioaf-previous")" != "${origs[i]}" ]; then
            echo "The copy bioAF kept of $dest is missing or changed, so it could not be restored; every file was left as it is. Once settled, remove $marker and rerun."
            return 1
        fi
    done
    for ((i = 0; i < n; i++)); do
        dest="${dests[i]}"
        previous="$dest.bioaf-previous"
        restored[i]="${origs[i]}"
        case "${states[i]}" in
            absent) ${MF_PRIV:-} rm -f "$dest" || return 1 ;;
            known)
                # The safety decision comes first (review round 6, finding 2): an unsafe predecessor is replaced even
                # when this update never replaced it, because going back reactivates the set. A safe member this
                # update never replaced is left as it was (nothing new of it was ever active).
                # MF_UNSAFE_FN: 0 unsafe, 1 confirmed safe, anything else could not be determined (review round 7,
                # finding 3); only a confirmed safe predecessor is ever put back.
                verdict=1
                if [ -n "${MF_UNSAFE_FN:-}" ]; then "$MF_UNSAFE_FN" "$previous"; verdict=$?; fi
                if [ "$verdict" -ne 1 ]; then
                    ${MF_PRIV:-} cp -p "$previous" "$dest.bioaf-unsafe" || return 1
                    if [ -n "${MF_FALLBACK_TEMPLATE:-}" ]; then
                        fallback=$(mktemp) || return 1
                        if ! { managed_file_render "${ids[i]}" "$MF_FALLBACK_TEMPLATE" > "$fallback" \
                            && ${MF_PRIV:-} cp "$fallback" "$dest.bioaf-staged" && ${MF_PRIV:-} chmod 644 "$dest.bioaf-staged" \
                            && ${MF_PRIV:-} mv -f "$dest.bioaf-staged" "$dest"; }; then
                            rm -f "$fallback"; return 1
                        fi
                        restored[i]=$(_mf_sha256 < "$fallback")
                        rm -f "$fallback"
                    else
                        ${MF_PRIV:-} rm -f "$dest" || return 1
                        restored[i]=absent
                    fi
                    MF_OUTCOME=rolled_back_safe
                    if [ "$verdict" -eq 0 ]; then
                        echo "The previous $dest collected more than this release allows, so it was not restored (kept at $dest.bioaf-unsafe)."
                    else
                        echo "The previous $dest could not be inspected, so it was not restored (kept at $dest.bioaf-unsafe)."
                    fi
                elif [ "$(_mf_identity "$dest")" = "${origs[i]}" ]; then
                    :
                else
                    ${MF_PRIV:-} cp -p "$previous" "$dest.bioaf-staged" && ${MF_PRIV:-} mv -f "$dest.bioaf-staged" "$dest" || return 1
                fi ;;
        esac
        # A current file was reinstalled byte for byte: it is already the previous version.
    done
    for ((i = 0; i < n; i++)); do
        target="${restored[i]}"
        if [ "$(_mf_identity "${dests[i]}")" != "$target" ]; then
            echo "Could not restore the previous ${dests[i]}; the files are as the failed update left them and $marker is kept."
            return 1
        fi
        ${MF_PRIV:-} rm -f "${dests[i]}.bioaf-staged" 2>/dev/null || true
    done
}

# _mf_is_set <array name of sha256s>: every destination still has the identity that array names for it (review round
# 5, finding 5): what an activation installed, or what a recovery restored. Says which one changed otherwise.
_mf_is_set() {
    local i expected
    for ((i = 0; i < n; i++)); do
        eval "expected=\${$1[i]}"
        if [ "$(_mf_identity "${dests[i]}")" != "$expected" ]; then
            echo "${dests[i]} changed while bioAF was starting it, so bioAF left it as it is and kept $marker. Once settled, remove $marker and rerun."
            return 1
        fi
    done
}

# _mf_return_to_previous: the one owner of going back (uses the caller's arrays and settings), after a failed
# activation and for a pass that was cut short. The previous set is restored (_mf_recover); then, with no previous
# file at all and no MF_REACTIVATE_WITHOUT_PREVIOUS, MF_DEACTIVATE_FN (when set) must stop what was started;
# otherwise the restored set is validated (when it is whole), reactivated, verified and read back. Only then is the
# record retired. Fails, keeping the record and backups, when any step fails.
_mf_return_to_previous() {
    local i previous_exists=false restored_all=true
    _mf_recover || return 1
    # Recovery confirmed every member through the shared observation; a member it deliberately left absent is
    # recorded as such in ``restored`` (review round 9, finding 1), so no presence is queried again here.
    for ((i = 0; i < n; i++)); do
        [ "${states[i]}" = known ] && previous_exists=true
        [ "${restored[i]}" = absent ] && restored_all=false
    done
    if [ "$previous_exists" = false ] && [ "${MF_REACTIVATE_WITHOUT_PREVIOUS:-0}" != 1 ]; then
        # Nothing to go back to: what the activation started is stopped, and that must succeed.
        if [ -n "${MF_DEACTIVATE_FN:-}" ] && ! _mf_quiet "$log" "$MF_DEACTIVATE_FN" "${dests[@]}"; then
            echo "The files were removed, but what the failed activation started could not be stopped. Details: $log"
            return 1
        fi
        _mf_retire_record
        return
    fi
    # The restored set is validated before it is started (review round 4, finding 2), when it is a whole set.
    if [ "$restored_all" = true ] && ! _mf_quiet "$log" "$validate_fn" "${dests[@]}"; then
        echo "The previous file set was restored but did not pass validation, so it was not started. Details: $log"
        return 1
    fi
    if ! _mf_quiet "$log" "$activate_fn" "${dests[@]}"; then
        echo "Reactivating the previous file set failed. Details: $log"
        return 1
    fi
    # The restored set must be running as well as written (review round 2, finding 5), and still be what was restored.
    if [ "$verify_fn" != - ] && ! _mf_quiet "$log" "$verify_fn" "${dests[@]}"; then
        echo "The previous file set was restored and reactivated but did not verify. Details: $log"
        return 1
    fi
    _mf_is_set restored || return 1
    _mf_retire_record
}

# _mf_activate_set: activate and verify the installed set of the running reconcile, and read it back (review round 5,
# finding 5) before the record is retired; on failure go back to the previous set (_mf_return_to_previous). Uses the
# caller's arrays and settings.
_mf_activate_set() {
    if _mf_quiet "$log" "$activate_fn" "${dests[@]}" \
        && { [ "$verify_fn" = - ] || _mf_quiet "$log" "$verify_fn" "${dests[@]}"; }; then
        if ! _mf_is_set news; then
            MF_OUTCOME=rollback_failed
            return 1
        fi
        # Verified: marked committed before the record is retired, so a retirement that fails is reported and the
        # next pass retires the record instead of undoing a verified activation (review round 8, finding 6).
        # Two distinct failures (review round 10, finding 6): a commit mark that cannot be written, or confirmed, leaves
        # an uncommitted record, which the next pass must undo (commit_failed); a confirmed commit whose record cannot be
        # retired is kept committed and retired by the next pass without any restart (record_kept).
        # What the next pass does follows from the commit mark alone, so the outcome says what it is (review round 11,
        # finding 7): absent after the attempt, the record is uncommitted and will be undone (commit_failed); present,
        # the record is retired below; unknown, the next pass decides once the mark can be read (commit_unconfirmed).
        ${MF_PRIV:-} touch "$marker.committed" 2>/dev/null
        case "$(_mf_presence "$marker.committed")" in
            present) ;;
            absent)
                MF_OUTCOME=commit_failed
                echo "The new ${dests[0]} is active and verified, but bioAF could not mark its update complete ($marker.committed). The next run restores and restarts the previous version, then installs this one again."
                return 1 ;;
            *)
                MF_OUTCOME=commit_unconfirmed
                echo "The new ${dests[0]} is active and verified, but bioAF could not confirm that it marked its update complete ($marker.committed). The next run checks again: with the mark in place it finishes without restarting anything; without it, it restores the previous version and installs this one again."
                return 1 ;;
        esac
        if ! _mf_retire_record; then
            MF_OUTCOME=record_kept
            return 1
        fi
        [ "$changed_known" = true ] && MF_OUTCOME=migrated || MF_OUTCOME=installed
        return 0
    fi

    if [ "$n" -eq 1 ]; then
        echo "Activating the new ${dests[0]} failed; restoring the previous one. Details: $log"
    else
        echo "Activating the new ${ids[0]%%/*} files failed; restoring the previous ones. Details: $log"
    fi
    if ! _mf_return_to_previous; then
        MF_OUTCOME=rollback_failed
        return 1
    fi
    [ "$MF_OUTCOME" = rolled_back_safe ] || MF_OUTCOME=activation_failed
    return 1
}

managed_file_publish() {
    # managed_file_publish <dest> <expected> <new>: replace the file <dest> with the content <new>, only while it still
    # holds exactly <expected> (review rounds 16 and 17, findings 1, 5 and 6). Contents are passed and compared in
    # memory. The new content is staged in a private (0600) file beside <dest>; before the rename the file being
    # replaced is kept under a second name (a hard link), so the rename's effect is known from what was displaced and
    # what landed, not from a last look: an edit that reached the file at the rename, or a staged file changed at that
    # moment, is put back (the displaced file returns), never lost. Every extra name is removed on every path,
    # including TERM, INT and HUP, after which the signal is delivered again (to this shell too, so the caller's own
    # traps run); only a displaced file that differs from <expected> and could not be put back is kept, as evidence.
    # Sets MF_OUTCOME and returns 0 only for "published":
    #   published  <dest> holds <new> (when <new> is <expected>, nothing was written and <dest> was confirmed unchanged)
    #   unchanged  <dest> holds <expected>: the new content could not be staged, did not land, or was put back
    #   changed    <dest> changed meanwhile and was left as it is (an edit at the rename is put back in place)
    #   unknown    <dest> could not be read back
    # bioAF's writers of docker/.env run under the deployment lock, so they never meet here. What remains is an
    # uncoordinated writer (an operator's editor) at the instant of the rename: one that replaces <dest> by its own
    # rename between the last look and this rename is displaced without a trace, and one that changes the new file
    # right after it lands (or the private staged file as it lands) is reported as "changed" and left as it is,
    # with the replaced file kept beside it.
    local dest="$1" expected="$2" new="$3" rc=0 now
    if [ "$new" != "$expected" ]; then
        (
            tmp="$dest.publish.$BASHPID" landing="$dest.landing.$BASHPID" held="$dest.held.$BASHPID" owned="" release=""
            _mf_publish_cleanup() {
                # The held name goes once it is <dest> itself (no rename happened), or once what it holds is known to be
                # safe to drop (release); otherwise it may be the only copy of the displaced file, and is kept.
                [ -z "$owned" ] || rm -f "$tmp" "$landing" 2>/dev/null
                if [ -e "$held" ] && { [ "$held" -ef "$dest" ] || [ -n "$release" ]; }; then rm -f "$held" 2>/dev/null; fi
                owned=""
            }
            trap '_mf_publish_cleanup; trap - TERM; kill -TERM "$BASHPID"' TERM
            trap '_mf_publish_cleanup; trap - INT; kill -INT "$BASHPID"' INT
            trap '_mf_publish_cleanup; trap - HUP; kill -HUP "$BASHPID"' HUP
            if ! (umask 077; set -C; : > "$tmp") 2>/dev/null; then exit 3; fi
            owned=1
            printf '%s' "$new" > "$tmp" 2>/dev/null || { _mf_publish_cleanup; exit 3; }
            if ! readback=$(cat "$tmp" 2>/dev/null && printf x) || [ "${readback%x}" != "$new" ] \
                || ! ln "$tmp" "$landing" 2>/dev/null; then
                _mf_publish_cleanup
                exit 3
            fi
            # The file being replaced keeps a second name, and its content must still be what the caller read.
            if ! ln "$dest" "$held" 2>/dev/null; then _mf_publish_cleanup; exit 3; fi
            current=$(cat "$held" 2>/dev/null && printf x) || { _mf_publish_cleanup; exit 4; }
            [ "${current%x}" = "$expected" ] || { _mf_publish_cleanup; exit 5; }
            mv -f "$tmp" "$dest" 2>/dev/null  # what happened is read below, whatever mv reports
            if [ "$held" -ef "$dest" ]; then
                _mf_publish_cleanup
                exit 10  # the rename did not land
            fi
            displaced=$(cat "$held" 2>/dev/null && printf x) || { _mf_publish_cleanup; exit 12; }
            displaced="${displaced%x}"
            if [ "$dest" -ef "$landing" ]; then
                landed=$(cat "$dest" 2>/dev/null && printf x) || { _mf_publish_cleanup; exit 12; }
                if [ "$displaced" = "$expected" ] && [ "${landed%x}" = "$new" ]; then
                    release=1
                    _mf_publish_cleanup
                    exit 0
                fi
                if [ "$displaced" != "$expected" ]; then
                    # An edit reached the file as it was being replaced: the displaced file, with that edit, returns.
                    if mv -f "$held" "$dest" 2>/dev/null; then
                        _mf_publish_cleanup
                        exit 11
                    fi
                    { _mf_publish_cleanup; exit 12; }
                fi
                # The file changed after the rename (or the staged file changed as it landed): whoever changed it is
                # not undone; the file it replaced is kept beside it, so the change can be checked and reverted.
                printf 'The file it replaced is kept as %s.\n' "$held" >&2
                _mf_publish_cleanup
                exit 11
            fi
            # Something else replaced the file after the rename: it is left as it is (the displaced file is kept unless it
            # was only what the caller read).
            [ "$displaced" != "$expected" ] || release=1
            _mf_publish_cleanup
            exit 11
        ) || rc=$?
        case "$rc" in
            129) kill -HUP "$BASHPID" ;;
            130) kill -INT "$BASHPID" ;;
            143) kill -TERM "$BASHPID" ;;
        esac
        case "$rc" in
            0) MF_OUTCOME=published; return 0 ;;
            10) MF_OUTCOME=unchanged; return 1 ;;
            5 | 11) MF_OUTCOME=changed; return 1 ;;
            4 | 12) MF_OUTCOME=unknown; return 1 ;;
        esac
    fi
    if ! now=$(cat "$dest" 2>/dev/null && printf x); then
        MF_OUTCOME=unknown
        return 1
    fi
    now="${now%x}"
    if [ "$now" = "$new" ] && [ "$rc" = 0 ]; then
        MF_OUTCOME=published
        return 0
    fi
    if [ "$now" = "$expected" ]; then MF_OUTCOME=unchanged; else MF_OUTCOME=changed; fi
    return 1
}
