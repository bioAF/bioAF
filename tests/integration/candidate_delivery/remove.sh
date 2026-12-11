#!/usr/bin/env bash
# Remove the test-only candidate delivery state from an install (dec-sec step 05).
#
#   remove.sh --checkout <dir> --staged <dir> --version <YYYY.M.N> [--dropin <file>]
#
# Deletes the local candidate tag, the staged artifact directory and, when given, the update agent's systemd drop-in.
# Reports each item removed and fails if any remains. The hook commit and an installed candidate stay: the checkout
# moves on with its next real update, and the run manifest records them.
set -euo pipefail

checkout="" staged="" version="" dropin=""
while [ $# -gt 0 ]; do
    case "$1" in
        --checkout) checkout="$2"; shift 2 ;;
        --staged) staged="$2"; shift 2 ;;
        --version) version="$2"; shift 2 ;;
        --dropin) dropin="$2"; shift 2 ;;
        *) echo "remove: unknown argument $1" >&2; exit 2 ;;
    esac
done
[ -n "$checkout" ] && [ -n "$staged" ] && [ -n "$version" ] || { echo "remove: --checkout, --staged and --version are required" >&2; exit 2; }

left=0
if git -C "$checkout" rev-parse -q --verify "refs/tags/v$version" >/dev/null; then
    git -C "$checkout" tag -d "v$version" >/dev/null && echo "removed tag v$version"
fi
git -C "$checkout" rev-parse -q --verify "refs/tags/v$version" >/dev/null && { echo "tag v$version remains" >&2; left=1; }
if [ -e "$staged" ]; then
    [ -f "$staged/manifest.json" ] || { echo "remove: $staged is not a staged candidate directory" >&2; exit 2; }
    rm -rf "$staged" && echo "removed $staged"
fi
[ -e "$staged" ] && { echo "$staged remains" >&2; left=1; }
if [ -n "$dropin" ] && [ -e "$dropin" ]; then
    rm -f "$dropin" && echo "removed $dropin"
    [ -e "$dropin" ] && { echo "$dropin remains" >&2; left=1; }
fi
exit "$left"
