"""Record a release's published-image transport fixture result (dec-sec step 05).

The release body carries one managed block (between ``<!-- bioaf-transport-verification:start ... -->`` and
``<!-- bioaf-transport-verification:end -->``) whose status is ``pending``, ``passed`` or ``unverified``:

- ``pending`` (subcommand ``pending``): written into the release notes before the release is created, so the marker
  stays truthful if publication, verification or reporting never finishes.
- ``passed``: publication, the verification job and every verification shard succeeded for the exact, complete
  digest manifest, each shard's result file bound to this run, attempt and backend digest.
- ``unverified``: anything else, with the reasons (publication failed/cancelled/skipped, the verification job did not
  succeed, a shard failed, was cancelled, skipped, missing, unreadable or stale, a digest is missing).

``record`` reads the release, refuses to let an older run or attempt overwrite a newer result, and invalidates an
earlier pass for other digests by writing ``pending`` first. An unverified result opens or updates one issue per tag
(found by a stable marker), then the block is written. A pass updates that issue with the verified digests, keeps its
history and closes it, and only then writes ``passed`` (last). Any GitHub API failure exits non-zero naming what was
not written; the block is never claimed written when it was not. This is transport-fixture verification of the
published images: not live acceptance and not complete post-quantum coverage. Standard library only:

    python3 scripts/ci/transport_release_status.py pending --notes /tmp/release_body.md --tag "$TAG" --commit "$SHA"
    python3 scripts/ci/transport_release_status.py record --repo "$GITHUB_REPOSITORY" --tag "$TAG" --commit "$SHA" \\
        --publish-result success --verify-result success --shard-results '{"verify-1": "success"}' --digests '{"bioaf-backend": "sha256:..."}' \\
        --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT" --run-url "$RUN_URL" --summary "$GITHUB_STEP_SUMMARY"

Needs GITHUB_TOKEN (contents: write, issues: write) and GITHUB_API_URL (set by Actions).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request

START = "<!-- bioaf-transport-verification:start"
END = "<!-- bioaf-transport-verification:end -->"
ISSUE_MARKER = "<!-- bioaf-transport-verification-issue:{tag} -->"
HISTORY = "## History"
IMAGES = ("bioaf-backend", "bioaf-backend-init", "bioaf-frontend", "bioaf-cellxgene")
SHARDS = ("verify-1", "verify-2")
OWNER = "Brent Mills"
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
RUN_URL = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9._/-]+$")
_META = re.compile(r"<!-- bioaf-transport-verification:start (\{.*?\}) -->")
SCOPE = (
    "Transport-fixture verification of the published images: not live acceptance on an Installation and not complete "
    "post-quantum coverage. See docs/operations/crypto-acceptance.md."
)


class ApiError(Exception):
    pass


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def render_block(
    status: str, tag: str, commit: str, meta: dict, digests: dict, reasons: list[str], run_url: str
) -> str:
    lines = [
        f"{START} {json.dumps(meta, sort_keys=True)} -->",
        "### Transport fixture verification",
        "",
        f"Status: **{status}**",
        "",
        f"- Release: `{tag}` at `{commit}`",
        f"- Recorded: {meta.get('recorded_at', _now())}",
    ]
    if run_url:
        lines.append(f"- Workflow run: {run_url}")
    for reason in reasons:
        lines.append(f"- Reason: {reason}")
    for name in IMAGES:
        if digests.get(name):
            lines.append(f"- `ghcr.io/bioaf/{name}@{digests[name]}`")
    lines += ["", SCOPE, END]
    return "\n".join(lines)


def replace_block(body: str, block: str) -> str:
    body = body or ""
    if START in body and END in body:
        head, rest = body.split(START, 1)
        _, tail = rest.split(END, 1)
        return head + block + tail
    sep = "" if body.endswith("\n") or not body else "\n"
    return f"{body}{sep}\n{block}\n"


def existing_meta(body: str) -> dict:
    match = _META.search(body or "")
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except ValueError:
        return {}


def evaluate(publish: str, verify: str, shards: dict, digests: dict) -> tuple[str, list[str]]:
    reasons = []
    if publish != "success":
        reasons.append(f"publication {publish or 'missing'}")
    if verify != "success":
        reasons.append(f"verification job {verify or 'missing'}")
    for shard in SHARDS:
        result = shards.get(shard) or "missing"
        if result != "success":
            reasons.append(f"{shard} {result}")
    for name in IMAGES:
        if not DIGEST.match(str(digests.get(name) or "")):
            reasons.append(f"{name} digest missing")
    return ("passed" if not reasons else "unverified"), reasons


class GitHub:
    def __init__(self, api: str, token: str, repo: str):
        self.api, self.token, self.repo = api.rstrip("/"), token, repo

    def call(self, method: str, path: str, payload: dict | None = None, what: str = "") -> object:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"{self.api}/repos/{self.repo}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                text = response.read().decode() or "null"
        except (urllib.error.URLError, OSError) as exc:
            raise ApiError(f"could not {what or method + ' ' + path}: {exc}") from exc
        return json.loads(text)

    def find_issue(self, marker: str) -> dict | None:
        for page in range(1, 6):
            issues = self.call("GET", f"/issues?state=all&per_page=100&page={page}", what="list issues")
            for issue in issues or []:
                if marker in (issue.get("body") or "") and "pull_request" not in issue:
                    return issue
            if not issues or len(issues) < 100:
                return None
        return None


def issue_body(marker: str, tag: str, status: str, entry: str, previous: str) -> str:
    history = previous.split(HISTORY, 1)[1].strip() if previous and HISTORY in previous else ""
    key = entry.splitlines()[0].split(" ", 2)[2]  # "**status** (run url)", without the time
    if key not in history:
        history = (history + "\n" + entry).strip()
    header = (
        f"{marker}\nTransport fixture verification for release `{tag}` is **{status}**.\n\n"
        f"Accountable release owner: {OWNER}. Next action: "
        + (
            "none; the published images passed."
            if status == "passed"
            else "inspect the failed stage in the run below, fix or rerun the verification for the same digests, "
            "and record a new result."
        )
        + f"\n\n{SCOPE}\n\n{HISTORY}\n\n"
    )
    return header + history + "\n"


def history_entry(status: str, run_url: str, reasons: list[str], digests: dict, when: str) -> str:
    parts = [f"- {when} **{status}** ({run_url})"]
    parts += [f"  - Reason: {r}" for r in reasons]
    parts += [f"  - `{n}@{digests[n]}`" for n in IMAGES if DIGEST.match(str(digests.get(n) or ""))]
    return "\n".join(parts)


def record(args: argparse.Namespace, out: list[str]) -> int:
    if not args.tag:
        out.append("No release was created by this run; nothing to record.")
        return 0
    if not RUN_URL.match(args.run_url or ""):
        out.append("FAILED: the run URL is not a plain https URL; nothing was written.")
        return 2
    try:
        shards = json.loads(args.shard_results or "{}")
        digests = json.loads(args.digests or "{}")
        run = (int(args.run_id), int(args.run_attempt))
    except ValueError:
        out.append("FAILED: shard results, digests or run identity could not be read; nothing was written.")
        return 2
    status, reasons = evaluate(args.publish_result, args.verify_result, shards, digests)
    gh = GitHub(
        os.environ.get("GITHUB_API_URL", "https://api.github.com"), os.environ.get("GITHUB_TOKEN", ""), args.repo
    )
    when = _now()
    meta = {"run_id": run[0], "attempt": run[1], "status": status, "recorded_at": when}
    try:
        release = gh.call("GET", f"/releases/tags/{args.tag}", what="read the release")
    except ApiError as exc:
        out.append(f"FAILED: {exc}. Nothing was written.")
        return 1
    body = release.get("body") or ""
    prior = existing_meta(body)
    if prior.get("run_id") is not None and (int(prior["run_id"]), int(prior.get("attempt", 0))) > run:
        out.append(
            f"Skipped: the release already records a newer run ({prior['run_id']} attempt {prior.get('attempt')}); "
            "this older result was not written."
        )
        return 0

    def write_release(block_status: str, why: list[str]) -> None:
        nonlocal body
        new = replace_block(
            body,
            render_block(
                block_status, args.tag, args.commit, {**meta, "status": block_status}, digests, why, args.run_url
            ),
        )
        if new == body:
            return
        try:
            gh.call("PATCH", f"/releases/{release['id']}", {"body": new}, what="write the release body")
        except ApiError as exc:
            raise ApiError(f"{exc} (release body still shows its previous marker)") from exc
        body = new

    marker = ISSUE_MARKER.format(tag=args.tag)
    entry = history_entry(status, args.run_url, reasons, digests, when)
    try:
        # A pass for other digests no longer holds: show pending for this run before anything else.
        same_run = (prior.get("run_id"), prior.get("attempt")) == run
        if same_run and prior.get("status") == status:
            out.append(f"Already recorded {status} for {args.tag} by this run; nothing changed.")
            return 0
        if prior.get("status") == "passed" and not same_run:
            write_release("pending", ["a new result for this release is being recorded"])
        issue = gh.find_issue(marker)
        if status == "unverified":
            text = issue_body(marker, args.tag, status, entry, issue.get("body", "") if issue else "")
            if issue:
                gh.call("PATCH", f"/issues/{issue['number']}", {"body": text, "state": "open"}, what="update the issue")
            else:
                gh.call(
                    "POST",
                    "/issues",
                    {"title": f"Transport fixture verification unverified for {args.tag}", "body": text},
                    what="open the issue",
                )
        elif issue:
            text = issue_body(marker, args.tag, status, entry, issue.get("body", ""))
            gh.call("PATCH", f"/issues/{issue['number']}", {"body": text, "state": "closed"}, what="close the issue")
        write_release(status, reasons)
    except ApiError as exc:
        out.append(f"FAILED: {exc}.")
        return 1
    out.append(f"Recorded {status} for {args.tag}" + (": " + "; ".join(reasons) if reasons else "."))
    return 0


RESULTS = frozenset({"success", "failure", "cancelled", "skipped"})


def shard_results(directory: str, aggregate: str, run_id: str, run_attempt: str, backend_digest: str) -> dict:
    """Each shard's result from its own result file, bound to this run, attempt and the backend digest it tested.

    A file from another run, attempt or digest is ``stale``; an unparseable one is ``unreadable``. A shard without a
    file takes the job's result, never success. When the verification job itself did not succeed, no shard is success
    whatever its file says: a failed evidence upload or a stale artifact cannot turn a failed job into a pass.
    """
    expected = {"run_id": str(run_id), "run_attempt": str(run_attempt), "backend_digest": backend_digest}
    fallback = aggregate if aggregate in RESULTS - {"success"} else "missing"
    results = {}
    for shard in SHARDS:
        path = os.path.join(directory, f"transport-verification-result-{shard}", "result.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except OSError:
            results[shard] = fallback
            continue
        except ValueError:
            data = None
        if not isinstance(data, dict) or data.get("result") not in RESULTS:
            value = "unreadable"
        elif {k: str(data.get(k)) for k in expected} != expected:
            value = "stale"
        else:
            value = data["result"]
        if value == "success" and aggregate != "success":
            value = fallback
        results[shard] = value
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    pending = sub.add_parser("pending")
    pending.add_argument("--notes", required=True)
    pending.add_argument("--tag", required=True)
    pending.add_argument("--commit", required=True)
    shards = sub.add_parser("shard-results")
    shards.add_argument("--dir", required=True)
    shards.add_argument("--aggregate", default="")
    shards.add_argument("--run-id", required=True)
    shards.add_argument("--run-attempt", required=True)
    shards.add_argument("--backend-digest", required=True)
    rec = sub.add_parser("record")
    for name in (
        "repo",
        "tag",
        "commit",
        "publish-result",
        "verify-result",
        "shard-results",
        "digests",
        "run-id",
        "run-attempt",
        "run-url",
    ):
        rec.add_argument(f"--{name}", required=True)
    rec.add_argument("--summary")
    args = parser.parse_args(argv)

    if args.command == "shard-results":
        found = shard_results(args.dir, args.aggregate, args.run_id, args.run_attempt, args.backend_digest)
        print(json.dumps(found, sort_keys=True))
        return 0

    if args.command == "pending":
        with open(args.notes, encoding="utf-8") as f:
            notes = f.read()
        meta = {"status": "pending", "recorded_at": _now()}
        block = render_block(
            "pending", args.tag, args.commit, meta, {}, ["publication and verification not finished"], ""
        )
        with open(args.notes, "w", encoding="utf-8") as f:
            f.write(replace_block(notes, block))
        return 0

    out: list[str] = []
    code = record(args, out)
    text = "### Transport fixture verification status\n\n" + "\n".join(f"- {line}" for line in out) + "\n"
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
