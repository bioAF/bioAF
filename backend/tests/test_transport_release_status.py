"""Published-image transport verification status (scripts/ci/transport_release_status.py; dec-sec step 05).

Every release that publishes images runs the complete transport fixture matrix against the published digests. The
release body carries one managed block whose status is pending until a result is recorded, then passed (publication
and every shard succeeded for the exact digest manifest) or unverified with a reason. An unverified release opens or
updates one issue per tag; a later pass for that tag updates the same issue with the verified digests, keeps the
failure history and closes it. Writes are idempotent, an older run never overwrites a newer one, a passed result is
written last, and any GitHub API failure fails the job naming what was not written.

A local HTTP server stands in for the GitHub REST API. Standard library only.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "transport_release_status.py"
TAG = "v2026.12.27"
DIGESTS = {
    "bioaf-backend": "sha256:" + "a" * 64,
    "bioaf-backend-init": "sha256:" + "b" * 64,
    "bioaf-frontend": "sha256:" + "c" * 64,
    "bioaf-cellxgene": "sha256:" + "d" * 64,
}
NOTES = "- Fixed a thing\n- Added another\n"
START = "<!-- bioaf-transport-verification:start"
END = "<!-- bioaf-transport-verification:end -->"


class FakeGitHub:
    def __init__(self):
        self.release = {"id": 7, "tag_name": TAG, "body": NOTES}
        self.issues: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.fail: set[tuple[str, str]] = set()

    def handler(self):
        gh = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, data=None):
                body = json.dumps(data).encode() if data is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _route(self, method):
                path = self.path.split("?")[0]
                gh.calls.append((method, path))
                for m, prefix in gh.fail:
                    if m == method and path.startswith(prefix):
                        return self._send(502, {"message": "Bad gateway"})
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}") if length else {}
                if self.headers.get("Authorization") != "Bearer test-token":
                    return self._send(401, {"message": "Bad credentials"})
                if method == "GET" and path == f"/repos/o/r/releases/tags/{TAG}":
                    return self._send(200, gh.release)
                if method == "PATCH" and path == "/repos/o/r/releases/7":
                    gh.release["body"] = payload["body"]
                    return self._send(200, gh.release)
                if method == "GET" and path == "/repos/o/r/issues":
                    return self._send(200, [i for i in gh.issues])
                if method == "POST" and path == "/repos/o/r/issues":
                    issue = {"number": len(gh.issues) + 1, "state": "open", **payload}
                    gh.issues.append(issue)
                    return self._send(201, issue)
                if method == "PATCH" and path.startswith("/repos/o/r/issues/"):
                    issue = gh.issues[int(path.rsplit("/", 1)[1]) - 1]
                    issue.update(payload)
                    return self._send(200, issue)
                return self._send(404, {"message": "Not Found"})

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

            def do_PATCH(self):
                self._route("PATCH")

        return H


@pytest.fixture
def gh():
    fake = FakeGitHub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield fake
    server.shutdown()


def record(
    gh, tmp_path, *, publish="success", verify="success", shards=None, digests=None, run_id="100", attempt="1", extra=()
):
    shards = shards if shards is not None else {"verify-1": "success", "verify-2": "success"}
    digests = DIGESTS if digests is None else digests
    summary = tmp_path / "summary.md"
    done = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "record",
            "--repo",
            "o/r",
            "--tag",
            TAG,
            "--commit",
            "f" * 40,
            "--publish-result",
            publish,
            "--verify-result",
            verify,
            "--shard-results",
            json.dumps(shards),
            "--digests",
            json.dumps(digests),
            "--run-id",
            run_id,
            "--run-attempt",
            attempt,
            "--run-url",
            f"https://github.com/o/r/actions/runs/{run_id}/attempts/{attempt}",
            "--summary",
            str(summary),
            *extra,
        ],
        env={"PATH": "/usr/bin:/bin", "GITHUB_API_URL": gh.url, "GITHUB_TOKEN": "test-token"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done, summary.read_text() if summary.exists() else ""


def block(body: str) -> str:
    assert body.count(START) == 1 and body.count(END) == 1, body
    return body[body.index(START) : body.index(END) + len(END)]


# ── the pending block written before the release exists ──


def test_the_pending_block_is_appended_to_the_release_notes(tmp_path):
    notes = tmp_path / "notes.md"
    notes.write_text(NOTES)
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "pending", "--notes", str(notes), "--tag", TAG, "--commit", "f" * 40],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    text = notes.read_text()
    assert text.startswith(NOTES)
    assert "pending" in block(text)
    assert "not live acceptance" in block(text)
    # Idempotent: a second run keeps exactly one block.
    subprocess.run([sys.executable, str(SCRIPT), "pending", "--notes", str(notes), "--tag", TAG, "--commit", "f" * 40])
    assert notes.read_text().count(START) == 1


# ── passed ──


def test_a_complete_success_records_passed_with_the_exact_digests(gh, tmp_path):
    gh.release["body"] = NOTES + "\n" + START + " -->\npending\n" + END + "\n"
    done, summary = record(gh, tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    b = block(gh.release["body"])
    assert "Status: **passed**" in b
    for name, digest in DIGESTS.items():
        assert name in b and digest in b
    assert "https://github.com/o/r/actions/runs/100/attempts/1" in b
    assert "not live acceptance" in b and "complete post-quantum" in b
    assert gh.release["body"].startswith(NOTES)
    assert gh.issues == []
    assert "passed" in summary


def test_recording_twice_is_idempotent(gh, tmp_path):
    record(gh, tmp_path)
    first = gh.release["body"]
    record(gh, tmp_path)
    assert gh.release["body"] == first
    assert gh.issues == []


def test_a_block_is_added_when_the_release_body_has_none(gh, tmp_path):
    done, _ = record(gh, tmp_path)
    assert done.returncode == 0, done.stderr
    assert gh.release["body"].startswith(NOTES) and "passed" in block(gh.release["body"])


# ── unverified ──


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"publish": "failure"}, "publication failure"),
        ({"publish": "cancelled"}, "publication cancelled"),
        ({"shards": {"verify-1": "success", "verify-2": "failure"}}, "verify-2 failure"),
        ({"shards": {"verify-1": "cancelled", "verify-2": "success"}}, "verify-1 cancelled"),
        ({"shards": {"verify-1": "skipped", "verify-2": "success"}}, "verify-1 skipped"),
        ({"shards": {"verify-1": "success"}}, "verify-2 missing"),
        ({"digests": {k: v for k, v in DIGESTS.items() if k != "bioaf-frontend"}}, "bioaf-frontend digest missing"),
        ({"digests": {**DIGESTS, "bioaf-backend": "latest"}}, "bioaf-backend digest missing"),
    ],
)
def test_anything_short_of_complete_success_is_unverified_with_a_reason(gh, tmp_path, kwargs, reason):
    done, summary = record(gh, tmp_path, **kwargs)
    assert done.returncode == 0, done.stdout + done.stderr
    b = block(gh.release["body"])
    assert "Status: **unverified**" in b
    assert reason in b
    [issue] = gh.issues
    assert issue["state"] == "open" and TAG in issue["title"]
    assert reason in issue["body"] and "Brent Mills" in issue["body"]
    assert "unverified" in summary


def test_an_unverified_rerun_updates_the_same_issue(gh, tmp_path):
    record(gh, tmp_path, shards={"verify-1": "failure", "verify-2": "success"})
    record(gh, tmp_path, shards={"verify-1": "failure", "verify-2": "success"}, attempt="2")
    assert len(gh.issues) == 1
    assert gh.issues[0]["body"].count("attempts/1") == 1 and gh.issues[0]["body"].count("attempts/2") == 1


def test_a_later_pass_closes_the_issue_and_keeps_its_history(gh, tmp_path):
    record(gh, tmp_path, shards={"verify-1": "failure", "verify-2": "success"})
    done, _ = record(gh, tmp_path, attempt="2")
    assert done.returncode == 0, done.stderr
    [issue] = gh.issues
    assert issue["state"] == "closed"
    assert "verify-1 failure" in issue["body"] and "attempts/1" in issue["body"]
    assert "passed" in issue["body"] and DIGESTS["bioaf-backend"] in issue["body"]
    assert "passed" in block(gh.release["body"])


def test_the_pass_is_written_after_the_issue_is_closed(gh, tmp_path):
    record(gh, tmp_path, shards={"verify-1": "failure", "verify-2": "success"})
    gh.calls.clear()
    record(gh, tmp_path, attempt="2")
    writes = [c for c in gh.calls if c[0] in ("PATCH", "POST")]
    assert writes[-1] == ("PATCH", "/repos/o/r/releases/7")
    assert ("PATCH", "/repos/o/r/issues/1") in writes[:-1]


# ── ordering, staleness and failures ──


def test_an_older_attempt_never_overwrites_a_newer_result(gh, tmp_path):
    record(gh, tmp_path, attempt="2")
    newer = gh.release["body"]
    done, summary = record(gh, tmp_path, shards={"verify-1": "failure", "verify-2": "success"}, attempt="1")
    assert done.returncode == 0
    assert gh.release["body"] == newer
    assert gh.issues == []
    assert "older" in summary.lower()


def test_new_digests_invalidate_an_earlier_pass_before_anything_else(gh, tmp_path):
    record(gh, tmp_path)
    rebuilt = {**DIGESTS, "bioaf-backend": "sha256:" + "e" * 64}
    gh.fail.add(("POST", "/repos/o/r/issues"))
    done, _ = record(gh, tmp_path, digests=rebuilt, shards={"verify-1": "failure", "verify-2": "success"}, run_id="101")
    assert done.returncode != 0
    b = block(gh.release["body"])
    assert "Status: **pending**" in b
    assert "e" * 64 in b


def test_a_failed_issue_write_leaves_the_marker_pending_and_fails(gh, tmp_path):
    gh.fail.add(("POST", "/repos/o/r/issues"))
    done, summary = record(gh, tmp_path, shards={"verify-1": "failure", "verify-2": "success"})
    assert done.returncode != 0
    assert "issue" in (done.stdout + summary).lower()
    assert "unverified" not in gh.release["body"]


def test_a_failed_release_write_fails_and_says_so(gh, tmp_path):
    gh.fail.add(("PATCH", "/repos/o/r/releases/7"))
    done, summary = record(gh, tmp_path)
    assert done.returncode != 0
    assert "release body" in (done.stdout + summary).lower()


def test_an_unreadable_release_fails_without_writing(gh, tmp_path):
    gh.fail.add(("GET", f"/repos/o/r/releases/tags/{TAG}"))
    done, _ = record(gh, tmp_path)
    assert done.returncode != 0
    assert not [c for c in gh.calls if c[0] != "GET"]


def test_no_release_changes_nothing(gh, tmp_path):
    done = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "record",
            "--repo",
            "o/r",
            "--tag",
            "",
            "--commit",
            "",
            "--publish-result",
            "skipped",
            "--verify-result",
            "skipped",
            "--shard-results",
            "{}",
            "--digests",
            "{}",
            "--run-id",
            "1",
            "--run-attempt",
            "1",
            "--run-url",
            "https://github.com/o/r/actions/runs/1",
        ],
        env={"PATH": "/usr/bin:/bin", "GITHUB_API_URL": gh.url, "GITHUB_TOKEN": "test-token"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0
    assert gh.calls == []


def test_a_run_url_with_a_query_is_refused(gh, tmp_path):
    done, _ = record(gh, tmp_path, extra=("--run-url", "https://github.com/o/r/actions/runs/1?token=secret"))
    assert done.returncode != 0
    assert "secret" not in gh.release["body"] and gh.calls == []


# ── per-shard results from the shards' own result files ──


RUN = {"run_id": "100", "run_attempt": "2", "backend_digest": "sha256:" + "b" * 64}


def bound(result: str, **change) -> str:
    """A shard result file as the verify job writes it: bound to its run, attempt and the backend digest it tested."""
    return json.dumps({"result": result, **RUN, **change})


def shard_results(tmp_path, files: dict[str, str], aggregate: str) -> dict:
    d = tmp_path / "results"
    for shard, text in files.items():
        (d / f"transport-verification-result-{shard}").mkdir(parents=True)
        (d / f"transport-verification-result-{shard}" / "result.json").write_text(text + "\n")
    d.mkdir(exist_ok=True)
    done = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "shard-results",
            "--dir",
            str(d),
            "--aggregate",
            aggregate,
            "--run-id",
            RUN["run_id"],
            "--run-attempt",
            RUN["run_attempt"],
            "--backend-digest",
            RUN["backend_digest"],
        ],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_each_shard_reports_its_own_result(tmp_path):
    got = shard_results(tmp_path, {"verify-1": bound("success"), "verify-2": bound("failure")}, "failure")
    assert got["verify-2"] == "failure" and got["verify-1"] != "success"


def test_a_failed_verification_job_is_never_success_whatever_its_files_say(tmp_path):
    for aggregate in ("failure", "cancelled", "skipped", ""):
        d = tmp_path / (aggregate or "empty")
        got = shard_results(d, {"verify-1": bound("success"), "verify-2": bound("success")}, aggregate)
        assert "success" not in got.values(), (aggregate, got)


@pytest.mark.parametrize(
    ("aggregate", "expected"),
    [
        ("success", "missing"),
        ("failure", "failure"),
        ("cancelled", "cancelled"),
        ("skipped", "skipped"),
        ("", "missing"),
    ],
)
def test_a_shard_without_a_result_file_takes_the_job_result_never_success(tmp_path, aggregate, expected):
    got = shard_results(tmp_path, {"verify-1": bound("success")}, aggregate)
    assert got["verify-2"] == expected
    assert got["verify-1"] == ("success" if aggregate == "success" else expected)


@pytest.mark.parametrize(
    "change",
    [{"run_id": "99"}, {"run_attempt": "1"}, {"backend_digest": "sha256:" + "c" * 64}],
    ids=["other-run", "earlier-attempt", "other-digest"],
)
def test_a_result_file_from_another_run_attempt_or_digest_is_stale(tmp_path, change):
    got = shard_results(tmp_path, {"verify-1": bound("success", **change), "verify-2": bound("success")}, "success")
    assert got == {"verify-1": "stale", "verify-2": "success"}


@pytest.mark.parametrize("text", ["success", "{}", json.dumps({"result": "succes", **RUN}), "[1]"])
def test_an_unrecognized_result_file_is_not_success(tmp_path, text):
    got = shard_results(tmp_path, {"verify-1": text, "verify-2": bound("success")}, "success")
    assert got["verify-1"] == "unreadable"


def test_record_refuses_a_pass_when_the_verification_job_did_not_succeed(gh, tmp_path):
    done, summary = record(gh, tmp_path, verify="failure")
    assert done.returncode == 0, done.stdout + done.stderr
    meta = block(gh.release["body"])
    assert "unverified" in meta and "verification job failure" in gh.release["body"]
