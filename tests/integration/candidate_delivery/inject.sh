#!/usr/bin/env bash
# Commit the test-only candidate delivery hook into a baseline bioAF checkout (dec-sec step 05).
#
#   tests/integration/candidate_delivery/inject.sh <checkout>
#
# Inserts one guarded block before the release's command dispatch (the `if [ "${BASH_SOURCE[0]}" != "${0}" ]` line,
# which must occur exactly once) and commits it locally, so the release's own update can still check out the candidate
# tag. The block does nothing unless BIOAF_TEST_ARTIFACT_SOURCE is set. Prints the commit and the SHA-256 of the diff
# for the run manifest. Refuses a checkout that is dirty, already patched or has no single anchor. Never pushes.
set -euo pipefail

checkout="${1:?usage: inject.sh <checkout>}"
script="$checkout/bioaf"
# shellcheck disable=SC2016 # the literal line, not an expansion
anchor='if [ "${BASH_SOURCE[0]}" != "${0}" ]; then'
marker='bioaf-test-artifact-source'

fail() { echo "inject: $*" >&2; exit 1; }
[ -f "$script" ] || fail "no ./bioaf in $checkout"
[ -z "$(git -C "$checkout" status --porcelain)" ] || fail "the checkout has uncommitted changes"
grep -q "$marker" "$script" && fail "the checkout is already patched"
[ "$(grep -cxF "$anchor" "$script")" = 1 ] || fail "the dispatch anchor does not occur exactly once"

python3 -I - "$script" "$anchor" <<'PY'
import os, sys
path, anchor = sys.argv[1], sys.argv[2]
hook = """# bioaf-test-artifact-source: test-only candidate delivery (tests/integration/candidate_delivery, dec-sec step 05).
# Inert unless BIOAF_TEST_ARTIFACT_SOURCE is set; never part of a shipped release.
if [ -n "${BIOAF_TEST_ARTIFACT_SOURCE:-}" ]; then
    # shellcheck source=/dev/null
    source "$BIOAF_TEST_ARTIFACT_SOURCE/adapter.bash" || { echo "The test artifact source could not be loaded." >&2; exit 1; }
fi

"""
mode = os.stat(path).st_mode
lines = open(path).read().split("\n")
i = lines.index(anchor)
text = "\n".join(lines[:i]) + "\n" + hook + "\n".join(lines[i:])
open(path, "w").write(text)
os.chmod(path, mode)
PY
git -C "$checkout" add bioaf
git -C "$checkout" -c user.name="bioAF test adapter" -c user.email="test-adapter@bioaf.invalid" -c commit.gpgsign=false \
    commit -q -m "test-only: candidate delivery hook (never push)"
echo "commit $(git -C "$checkout" rev-parse HEAD)"
echo "diff sha256 $(git -C "$checkout" diff HEAD~1 HEAD | python3 -I -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())')"
