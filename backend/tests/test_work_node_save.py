"""Saving a Work Node's outputs is proved file by file, never assumed (step 11, stage 6.2-6.3).

The node side runs for real: the commands ``save_and_verify`` sends run in a local shell against a
temporary ``/outputs`` (the bioaf-sync SSH hop is the only part replaced), and the stored copies live in
the real local-mode object store. A save counts only when every regular file is stored with the same
size and MD5 for that exact object version.
"""

import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.local_fs import LocalObjectFilesystem
from app.services import work_node_records, work_node_stop
from app.settings_contract import ComputeMode

PREFIX = "gs://bioaf-working/sessions/7/outputs/"


@pytest.fixture
def node(tmp_path):
    root = tmp_path / "outputs"
    root.mkdir()
    store = GcsStorageProvider(mode=ComputeMode.LOCAL)
    fs = LocalObjectFilesystem(str(tmp_path / "objects"), store._parse_uri, store.build_uri)
    calls: list[str] = []

    from tests.support.work_node_clouds import local_node_command

    run_node_command = local_node_command(
        calls=calls, expect_keys={"sync_private_key": "sync-private", "host_public_key": "ssh-ed25519 AAAAhost"}
    )

    with (
        patch.object(store, "_local_fs", lambda: fs),
        patch.object(work_node_stop, "run_node_command", side_effect=run_node_command),
    ):
        yield type("Node", (), {"root": root, "store": store, "fs": fs, "calls": calls})


def _sync_command(node, *, skip: str | None = None, corrupt: str | None = None) -> str:
    """The test's provider sync: copy changed regular files (never links) into the store under PREFIX,
    leaving unchanged copies alone as gsutil rsync and aws s3 sync do."""
    from app.platform.shell_args import shell_join

    dest = node.fs.path(PREFIX + "x").rsplit("/", 1)[0]
    program = (
        "import os, shutil, stat, sys\n"
        "root, dest, skip, corrupt = sys.argv[1:5]\n"
        "for d, dirs, files in os.walk(root):\n"
        "    for name in files:\n"
        "        src = os.path.join(d, name); rel = os.path.relpath(src, root)\n"
        "        if not stat.S_ISREG(os.lstat(src).st_mode) or rel == skip: continue\n"
        "        out = os.path.join(dest, rel); os.makedirs(os.path.dirname(out), exist_ok=True)\n"
        "        if os.path.exists(out) and open(out, 'rb').read() == open(src, 'rb').read(): continue\n"
        "        shutil.copyfile(src, out)\n"
        "        if rel == corrupt:\n"
        "            data = bytearray(open(out, 'rb').read()); data[0] ^= 1; open(out, 'wb').write(bytes(data))\n"
    )
    return shell_join([sys.executable, "-c", program, str(node.root), dest, skip or "", corrupt or ""])


async def _save(node, **sync):
    return await work_node_stop.save_and_verify(
        sync_command=_sync_command(node, **sync),
        address="10.0.0.5",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        storage=node.store,
        prefix_uri=PREFIX,
        root=str(node.root),
        python=sys.executable,
    )


def _write(root: Path, rel: str, data: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.mark.asyncio
async def test_every_regular_file_is_matched_to_its_stored_copy(node):
    _write(node.root, "a/results.csv", b"x,y\n1,2\n")
    _write(node.root, "b/results.csv", b"different bytes")  # identical basename, other folder
    _write(node.root, "empty.txt", b"")
    _write(node.root, "deep/er/plot.png", os.urandom(300_000))
    result = await _save(node)
    assert result.ok, result.detail
    assert sorted(f.path for f in result.files) == ["a/results.csv", "b/results.csv", "deep/er/plot.png", "empty.txt"]
    for saved in result.files:
        assert saved.uri == PREFIX + saved.path and saved.version and saved.md5 and saved.method
    assert result.total_bytes == 8 + 15 + 0 + 300_000


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["skip", "corrupt"])
async def test_a_skipped_or_same_size_corrupted_copy_is_not_a_save(node, damage):
    _write(node.root, "a.txt", b"hello world")
    _write(node.root, "b.txt", b"second file")
    result = await _save(node, **{damage: "b.txt"})
    assert (result.ok, result.reason) == (False, "save_failed")


@pytest.mark.asyncio
async def test_a_missing_or_empty_outputs_is_a_checked_empty_save(node):
    assert (await _save(node)).ok and not (await _save(node)).files
    node.root.rmdir()
    missing = await _save(node)
    assert missing.ok and missing.present is False and not missing.files


@pytest.mark.asyncio
async def test_links_are_never_followed_and_a_linked_outputs_is_refused(node, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"outside the tree")
    _write(node.root, "kept.txt", b"mine")
    (node.root / "escape.txt").symlink_to(secret)
    result = await _save(node)
    assert result.ok and [f.path for f in result.files] == ["kept.txt"]

    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "x.txt").write_bytes(b"x")
    node.root.rename(tmp_path / "moved")
    node.root.symlink_to(other)
    refused = await _save(node)
    assert (refused.ok, refused.reason) == (False, "save_failed")


@pytest.mark.asyncio
async def test_an_unreadable_directory_or_a_failed_listing_keeps_the_save_owed(node):
    _write(node.root, "a.txt", b"a")
    with patch.object(node.store, "list_objects", side_effect=RuntimeError("AccessDenied on page 2")):
        assert (await _save(node)).reason == "save_failed"
    locked = node.root / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        if os.geteuid() != 0:
            assert (await _save(node)).reason == "save_failed"
    finally:
        locked.chmod(0o755)


@pytest.mark.asyncio
async def test_a_later_attempt_reuses_unchanged_checks_and_rehashes_changed_files(node):
    _write(node.root, "same.bin", os.urandom(4096))
    _write(node.root, "edited.bin", b"A" * 1000)
    first = await _save(node)
    assert first.ok
    previous = work_node_stop.verified_checks(first)
    # A same-size edit (mtime and ctime change; size does not).
    _write(node.root, "edited.bin", b"B" * 1000)
    node.calls.clear()
    with patch.object(node.store, "stream_md5", wraps=node.store.stream_md5) as streamed:
        second = await work_node_stop.save_and_verify(
            sync_command=_sync_command(node),
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=node.store,
            prefix_uri=PREFIX,
            previous=previous,
            root=str(node.root),
            python=sys.executable,
        )
    assert second.ok
    hashed = {f.path: f for f in second.files}
    assert hashed["edited.bin"].md5 != previous["edited.bin"]["md5"]
    assert hashed["same.bin"].md5 == previous["same.bin"]["md5"]
    rehashed = [c.args[0].uri for c in streamed.call_args_list]
    assert rehashed == [PREFIX + "edited.bin"] or all("same.bin" not in u for u in rehashed)


# -- Large files make progress in verified ranges (stage 6, "Reusing save progress") ----------------


@pytest.mark.asyncio
async def test_a_large_streamed_file_is_proved_in_gap_free_sha256_ranges(node):
    import hashlib

    data = os.urandom(5 * 1024 + 7)
    _write(node.root, "big.bin", data)
    with patch.object(work_node_stop, "RANGE_BYTES", 1024):
        result = await _save(node)
    assert result.ok, result.detail
    (saved,) = result.files
    assert saved.method == "sha256_ranges"
    ranges = work_node_stop.verified_checks(result)["big.bin"]["ranges"]
    assert [(r[0], r[1]) for r in ranges] == [(i * 1024, min(1024, len(data) - i * 1024)) for i in range(6)]
    assert all(r[2] == hashlib.sha256(data[r[0] : r[0] + r[1]]).hexdigest() for r in ranges)


@pytest.mark.asyncio
async def test_an_interrupted_range_proof_keeps_its_ranges_and_the_next_attempt_finishes_from_there(node):
    from datetime import datetime, timedelta, timezone

    data = os.urandom(6 * 1024)
    _write(node.root, "big.bin", data)
    stored: list[dict] = []

    class Deadline(work_node_stop.Progress):
        ticks = 0

        async def tick(self):
            self.ticks += 1
            if self.ticks > 4:
                self.save_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            await super().tick()

    progress = Deadline(checkpoint=lambda checks: stored.append(checks))
    with patch.object(work_node_stop, "RANGE_BYTES", 1024):
        first = await work_node_stop.save_and_verify(
            sync_command=_sync_command(node),
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=node.store,
            prefix_uri=PREFIX,
            progress=progress,
            root=str(node.root),
            python=sys.executable,
        )
        assert (first.ok, first.reason) == (False, "save_failed")
        partial = first.checks["big.bin"]["ranges"]
        assert 1 <= len(partial) < 6
        with patch.object(node.store, "range_sha256", wraps=node.store.range_sha256) as reads:
            second = await work_node_stop.save_and_verify(
                sync_command=_sync_command(node),
                address="10.0.0.5",
                sync_private_key="sync-private",
                host_public_key="ssh-ed25519 AAAAhost",
                storage=node.store,
                prefix_uri=PREFIX,
                previous=first.checks,
                root=str(node.root),
                python=sys.executable,
            )
    assert second.ok
    assert {c.args[1] for c in reads.call_args_list} == {r * 1024 for r in range(len(partial), 6)}


@pytest.mark.asyncio
async def test_a_same_size_edit_invalidates_every_earlier_range(node):
    data = os.urandom(3 * 1024)
    _write(node.root, "big.bin", data)
    with patch.object(work_node_stop, "RANGE_BYTES", 1024):
        first = await _save(node)
        _write(node.root, "big.bin", os.urandom(3 * 1024))
        with patch.object(node.store, "range_sha256", wraps=node.store.range_sha256) as reads:
            second = await work_node_stop.save_and_verify(
                sync_command=_sync_command(node),
                address="10.0.0.5",
                sync_private_key="sync-private",
                host_public_key="ssh-ed25519 AAAAhost",
                storage=node.store,
                prefix_uri=PREFIX,
                previous=work_node_stop.verified_checks(first),
                root=str(node.root),
                python=sys.executable,
            )
    assert second.ok and len(reads.call_args_list) == 3


# -- A copy that outlives its connection (stage 6 "Recovering a disconnected copy") -----------------


def _copy_file_program(node):
    """The test store's single-file upload (stands in for the storage CLI's `cp -`): stdin to the object."""
    import sys

    from app.platform.shell_args import shell_join

    def cli_upload_stdin(uri, size_bytes):
        dest = node.fs.path(uri)
        program = (
            "import os, shutil, sys\n"
            "dest = sys.argv[1]\n"
            "os.makedirs(os.path.dirname(dest), exist_ok=True)\n"
            "with open(dest, 'wb') as f: shutil.copyfileobj(sys.stdin.buffer, f)\n"
        )
        return shell_join([sys.executable, "-c", program, dest])

    return cli_upload_stdin


class _Adapter:
    def __init__(self, node, *, hang_sync=False, hang_file: str | None = None):
        self.node, self.hang_sync, self.hang_file = node, hang_sync, hang_file

    def output_sync_command(self, prefix):
        if self.hang_sync:
            return "sleep 30"
        dest = self.node.fs.path(prefix + "x").rsplit("/", 1)[0]
        return _sync_command(self.node).replace(self.node.fs.path(PREFIX + "x").rsplit("/", 1)[0], dest)


@pytest.fixture
def recovering(node, tmp_path):
    from app.services import work_node_copy

    store_cp = _copy_file_program(node)
    with (
        patch.object(work_node_copy, "COPY_TIMEOUT", 1),
        patch.object(work_node_copy, "TERMINATE_GRACE", 0.2),
        patch.object(work_node_copy, "RECORD_DIR", str(tmp_path / "ops")),
        patch.object(node.store, "cli_upload_stdin", side_effect=store_cp, create=True),
    ):
        yield node


def _operations(node, *, usual_allowed=True):
    log_store: list = []

    async def store(log):
        log_store.append(json_copy(log))

    ops = work_node_stop.Operations(
        store=store,
        storage=node.store,
        working_bucket="bioaf-working",
        session_id=7,
        usual_prefix=PREFIX,
        usual_allowed=usual_allowed,
    )
    return ops, log_store


def json_copy(value):
    import json

    return json.loads(json.dumps(value))


async def _recover(node, adapter, ops, previous=None):
    return await work_node_stop.save_with_recovery(
        adapter=adapter,
        address="10.0.0.5",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        storage=node.store,
        operations=ops,
        previous=previous,
        root=str(node.root),
        python=sys.executable,
    )


@pytest.mark.asyncio
async def test_a_first_save_uses_the_usual_prefix_and_a_later_one_a_fresh_prefix(recovering):
    _write(recovering.root, "a.txt", b"alpha")
    ops, _ = _operations(recovering)
    first = await _recover(recovering, _Adapter(recovering), ops)
    assert first.ok and first.files[0].uri == PREFIX + "a.txt"
    later_ops, _ = _operations(recovering, usual_allowed=False)
    later = await _recover(recovering, _Adapter(recovering), later_ops)
    assert later.ok and "/work-node-saves/7/" in later.files[0].uri


@pytest.mark.asyncio
async def test_a_directory_sync_that_reaches_its_timeout_continues_one_file_per_copy_on_fresh_prefixes(recovering):
    _write(recovering.root, "a.txt", b"alpha")
    _write(recovering.root, "d/b.txt", b"beta")
    ops, log = _operations(recovering)
    result = await _recover(recovering, _Adapter(recovering, hang_sync=True), ops)
    assert result.ok, result.detail
    states = [(o["kind"], o["state"]) for o in log[-1]]
    assert states[0] == ("dir", "retired") and log[-1][0]["cause"] == "timeout"
    copies = [o for o in log[-1] if o["kind"] == "file"]
    assert sorted(o["path"] for o in copies) == ["a.txt", "d/b.txt"]
    # Each copy on its own fresh prefix (the retired sync's objects are isolated into another one first).
    prefixes = {o["prefix"] for o in copies}
    assert len(prefixes) == 2 and all("/work-node-saves/7/" in p for p in prefixes)
    for saved in result.files:
        assert "/work-node-saves/7/" in saved.uri and saved.uri.endswith(saved.path)


@pytest.mark.asyncio
async def test_a_file_whose_own_copy_times_out_is_relayed_through_the_backend_and_verified(recovering):
    _write(recovering.root, "a.txt", b"alpha")
    huge = os.urandom(3000)
    _write(recovering.root, "huge.bin", huge)
    ops, log = _operations(recovering)
    real = recovering.store.cli_upload_stdin.side_effect

    def slow(uri, size):
        return "sleep 30" if uri.endswith("huge.bin") else real(uri, size)

    recovering.store.cli_upload_stdin.side_effect = slow
    with patch("app.adapters.storage.relay.RELAY_CHUNK_BYTES", 1024):
        result = await _recover(recovering, _Adapter(recovering, hang_sync=True), ops)
    assert result.ok, result.detail
    relayed = [o for o in log[-1] if o["kind"] == "relay"]
    assert [(o["path"], o["state"]) for o in relayed] == [("huge.bin", "relayed")]
    saved = {f.path: f for f in result.files}
    assert saved["huge.bin"].uri == relayed[0]["prefix"] + "huge.bin"
    assert await recovering.store.read_bytes(saved["huge.bin"].uri) == huge
    # The relay state (a session handle on GCS) is stored only encrypted, and cleared once published.
    assert all("relay_state" not in o or o["relay_state"] is None for o in log[-1])


@pytest.mark.asyncio
async def test_an_interrupted_relay_resumes_from_its_confirmed_offset(recovering):
    from datetime import datetime, timedelta, timezone

    data = os.urandom(4096)
    _write(recovering.root, "huge.bin", data)
    ops, log = _operations(recovering)
    recovering.store.cli_upload_stdin.side_effect = lambda uri, size: "sleep 30"
    reads: list[str] = []
    real = work_node_stop.run_node_command.side_effect

    async def counting(address, *, command, stdin=None, timeout=300, max_output=None, **keys):
        if "os.lseek" in command and "out.write(chunk)" in command:  # a relay range read (it seeks)
            reads.append(command.split()[-2])  # the offset argument
        return await real(address, command=command, stdin=stdin, timeout=timeout, **keys)

    class StopsAfterTwoChunks(work_node_stop.Progress):
        ticks = 0

        async def tick(self):
            self.ticks += 1
            if len(reads) >= 2:
                self.save_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            await super().tick()

    with (
        patch("app.adapters.storage.relay.RELAY_CHUNK_BYTES", 1024),
        patch.object(work_node_stop, "run_node_command", side_effect=counting),
        patch.object(work_node_stop, "RELAY_RESERVE", timedelta(seconds=0)),
    ):
        first = await work_node_stop.save_with_recovery(
            adapter=_Adapter(recovering, hang_sync=True),
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=recovering.store,
            operations=ops,
            progress=StopsAfterTwoChunks(),
            root=str(recovering.root),
            python=sys.executable,
        )
        assert not first.ok
        assert [o["state"] for o in log[-1] if o["kind"] == "relay"] == ["relaying"]
        reads.clear()
        again_ops = work_node_stop.Operations(
            store=ops.store,
            storage=recovering.store,
            working_bucket="bioaf-working",
            session_id=7,
            usual_prefix=PREFIX,
            log=json_copy(log[-1]),
            usual_allowed=False,
        )
        second = await work_node_stop.save_with_recovery(
            adapter=_Adapter(recovering, hang_sync=True),
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=recovering.store,
            operations=again_ops,
            root=str(recovering.root),
            python=sys.executable,
        )
    assert second.ok, second.detail
    assert reads and int(reads[0].strip("'")) >= 2048  # resumed, not restarted from byte zero
    (saved,) = second.files
    assert await recovering.store.read_bytes(saved.uri) == data


@pytest.mark.asyncio
async def test_a_lost_reply_is_settled_from_the_operation_record(recovering):
    from app.adapters.work_nodes.node_ssh import NodeSyncError

    _write(recovering.root, "a.txt", b"alpha")
    ops, _ = _operations(recovering)
    real = work_node_stop.run_node_command.side_effect

    async def lose_first_reply(address, *, command, stdin=None, timeout=300, max_output=None, **keys):
        keys.pop("on_started", None)
        result = await real(address, command=command, stdin=stdin, timeout=timeout, **keys)
        # The first wrapped command runs to completion on the node, but its reply never arrives.
        if "os.fork()" in command and not lose_first_reply.__dict__.get("lost"):
            lose_first_reply.lost = True
            raise NodeSyncError("ConnectionLost")
        return result

    with patch.object(work_node_stop, "run_node_command", side_effect=lose_first_reply):
        result = await _recover(recovering, _Adapter(recovering), ops)
    assert result.ok and result.files[0].uri == PREFIX + "a.txt"


@pytest.mark.asyncio
async def test_a_later_attempt_keeps_earlier_verified_copies_and_never_retries_a_timed_out_directory_sync(
    recovering,
):
    _write(recovering.root, "a.txt", b"alpha")
    _write(recovering.root, "b.txt", b"beta")
    ops, log = _operations(recovering)
    real = recovering.store.cli_upload_stdin.side_effect
    failing = {"b.txt"}

    def copy(uri, size):
        return "exit 3" if any(uri.endswith(p) for p in failing) else real(uri, size)

    recovering.store.cli_upload_stdin.side_effect = copy
    first = await _recover(recovering, _Adapter(recovering, hang_sync=True), ops)
    assert not first.ok
    a_copy = first.checks["a.txt"]["uri"]
    copies = len([o for o in log[-1] if o.get("path") == "a.txt"])

    # The next attempt: the same operation log and checks; b.txt copies now.
    failing.clear()
    later_ops, later_log = _operations(recovering, usual_allowed=False)
    later_ops.log = json_copy(log[-1])
    adapter = _Adapter(recovering, hang_sync=False)
    adapter.output_sync_command = lambda prefix: pytest.fail("a timed-out directory sync is never retried")
    later = await _recover(recovering, adapter, later_ops, previous=first.checks)
    assert later.ok, later.detail
    by_path = {f.path: f.uri for f in later.files}
    assert by_path["a.txt"] == a_copy  # the earlier verified copy, not a new transfer
    assert len([o for o in later_log[-1] if o.get("path") == "a.txt"]) == copies


@pytest.mark.asyncio
async def test_an_earlier_check_never_vouches_for_another_object_with_the_same_version(recovering):
    _write(recovering.root, "a.txt", b"alpha")
    ops, _ = _operations(recovering)
    first = await _recover(recovering, _Adapter(recovering), ops)
    assert first.ok
    check = dict(first.checks["a.txt"])
    check["uri"] = "gs://bioaf-working/elsewhere/a.txt"
    later_ops, _ = _operations(recovering, usual_allowed=False)
    later = await _recover(recovering, _Adapter(recovering), later_ops, previous={"a.txt": check})
    assert later.ok and later.files[0].uri != check["uri"]
    assert later.checks["a.txt"]["uri"] == later.files[0].uri


@pytest.mark.asyncio
async def test_a_carried_copy_that_is_no_longer_the_file_is_copied_again_and_the_rest_kept(recovering):
    _write(recovering.root, "a.txt", b"alpha")
    _write(recovering.root, "b.txt", b"beta")
    ops, log = _operations(recovering)
    first = await _recover(recovering, _Adapter(recovering, hang_sync=True), ops)
    assert first.ok
    _write(recovering.root, "a.txt", b"ALPHA")  # changed on the node since: same size, other bytes
    later_ops, _ = _operations(recovering, usual_allowed=False)
    later_ops.log = json_copy(log[-1])
    later = await _recover(recovering, _Adapter(recovering), later_ops, previous=first.checks)
    assert later.ok, later.detail
    by_path = {f.path: f.uri for f in later.files}
    assert by_path["b.txt"] == first.checks["b.txt"]["uri"]
    assert by_path["a.txt"] != first.checks["a.txt"]["uri"]
    assert await recovering.store.read_bytes(by_path["a.txt"]) == b"ALPHA"


@pytest.mark.asyncio
async def test_a_wrapped_copys_start_is_recorded_before_the_command_ends(recovering):
    _write(recovering.root, "a.txt", b"alpha")
    ops, log = _operations(recovering)
    result = await _recover(recovering, _Adapter(recovering), ops)
    assert result.ok
    states = [snapshot[0]["state"] for snapshot in log]
    assert states.index("started") < states.index("ok")
    assert "started_at" in log[-1][0]


@pytest.mark.asyncio
async def test_a_full_timeout_observed_after_the_start_is_kept_when_the_record_cannot_be_read(recovering):
    from app.adapters.work_nodes.node_ssh import NodeSyncError
    from app.services import work_node_copy

    _write(recovering.root, "a.txt", b"alpha")
    ops, log = _operations(recovering)
    real = work_node_stop.run_node_command.side_effect

    async def lose_reply_after_timeout(address, *, command, stdin=None, timeout=300, max_output=None, **keys):
        if "os.fork()" in command and not lose_reply_after_timeout.__dict__.get("lost"):
            lose_reply_after_timeout.lost = True
            # The wrapper acknowledges its start, then the connection drops only after the full timeout.
            await keys["on_started"]()
            await asyncio.sleep(work_node_copy.COPY_TIMEOUT + 0.1)
            raise NodeSyncError("ConnectionLost")
        return await real(address, command=command, stdin=stdin, timeout=timeout, **keys)

    with (
        patch.object(work_node_stop, "run_node_command", side_effect=lose_reply_after_timeout),
        patch.object(work_node_stop, "_probe", AsyncMock(return_value="unresolved")),
    ):
        result = await _recover(recovering, _Adapter(recovering), ops)
    first = log[-1][0]
    assert first["kind"] == "dir" and first["timeout_observed"] is True
    assert (first["state"], first["cause"]) == ("retired", "timeout")
    # The observed timeout settles the method: the save continued one file per copy.
    assert result.ok, result.detail
    assert any(o["kind"] == "file" for o in log[-1])


@pytest.mark.asyncio
async def test_a_verification_cut_off_by_its_deadline_resumes_on_the_finished_copy_without_another_transfer(
    recovering,
):
    """Review round 2: a transfer that finished is resumed, not repeated, so each attempt's ranges carry on."""
    from datetime import datetime, timedelta, timezone

    data = os.urandom(12 * 1024)
    _write(recovering.root, "big.bin", data)

    class Deadline(work_node_stop.Progress):
        ticks = 0

        async def tick(self):
            self.ticks += 1
            if self.ticks > 4:
                self.save_deadline = datetime.now(timezone.utc) - timedelta(seconds=1)
            await super().tick()

    ops, log = _operations(recovering)
    previous: dict = {}
    offsets: list[list[int]] = []
    with patch.object(work_node_stop, "RANGE_BYTES", 1024):
        for _ in range(6):
            with patch.object(recovering.store, "range_sha256", wraps=recovering.store.range_sha256) as reads:
                result = await work_node_stop.save_with_recovery(
                    adapter=_Adapter(recovering),
                    address="10.0.0.5",
                    sync_private_key="sync-private",
                    host_public_key="ssh-ed25519 AAAAhost",
                    storage=recovering.store,
                    operations=ops,
                    previous=previous,
                    progress=Deadline(),
                    root=str(recovering.root),
                    python=sys.executable,
                )
            offsets.append(sorted(c.args[1] for c in reads.call_args_list))
            previous = result.checks or previous
            ops.usual_allowed = False
            if result.ok:
                break
    assert result.ok, result.detail
    assert len([o for o in log[-1] if o.get("kind") == "dir"]) == 1  # one transfer, one destination
    proved = [o for attempt in offsets for o in attempt]
    assert len(proved) == len(set(proved)) == 12  # every range proved once, never restarted from zero


@pytest.mark.asyncio
async def test_an_unresumable_relay_ends_its_earlier_writer_and_starts_on_a_fresh_destination():
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.storage.relay import RelayStateInvalid, RelayUpload

    class Upload(RelayUpload):
        async def write(self, data):
            self.offset += len(data)

        async def finish(self):
            return None

    storage = MagicMock()
    storage.build_uri.side_effect = lambda bucket, key: f"gs://{bucket}/{key}"
    opened: list = []

    async def open_relay(uri, size, resume):
        opened.append((uri, resume))
        if resume is not None:
            raise RelayStateInvalid("another relay")
        return Upload(uri, size)

    storage.open_relay = AsyncMock(side_effect=open_relay)
    storage.abandon_relay = AsyncMock()
    stored: list = []

    async def store(log):
        stored.append(json_copy(log))

    ops = work_node_stop.Operations(
        store=store, storage=storage, working_bucket="w", session_id=7, usual_prefix="gs://w/sessions/7/outputs/"
    )
    op = await ops.reserve("relay", "big.bin")
    earlier = {"uri": op["prefix"] + "big.bin", "size": 3, "session": "https://old"}
    op["relay_state"] = work_node_stop._sealed(earlier)
    source = work_node_stop.SourceFile("big.bin", 3, "1:2")
    with patch.object(work_node_stop, "run_node_command", AsyncMock(return_value=(0, b"abc"))):
        uri = await work_node_stop.relay_file(
            storage=storage,
            address="10.0.0.5",
            keys={},
            source=source,
            op=op,
            operations=ops,
            progress=work_node_stop.Progress(),
            root="/outputs",
            python="python3",
        )
    storage.abandon_relay.assert_awaited_once_with(earlier["uri"], earlier)
    assert uri is not None and uri != earlier["uri"]  # never a second writer at the earlier destination
    assert op["state"] == "retired" and op["cause"] == "relay_invalid"


@pytest.mark.asyncio
async def test_no_remote_wait_outlives_the_attempts_remaining_time(node):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    _write(node.root, "a.txt", b"alpha")
    token = work_node_records.SETTLEMENT_DEADLINE.set(datetime.now(timezone.utc) + timedelta(seconds=7))
    try:
        seen: list[float] = []
        real = work_node_stop.run_node_command

        async def recording(address, *, command, timeout, **kw):
            seen.append(timeout)
            return await real(address, command=command, timeout=timeout, **kw)

        with patch.object(work_node_stop, "run_node_command", side_effect=recording):
            await _save(node)
        assert seen and all(t <= 7 for t in seen)

        work_node_records.SETTLEMENT_DEADLINE.set(datetime.now(timezone.utc) - timedelta(seconds=1))
        with patch.object(work_node_stop, "run_node_command", AsyncMock()) as never:
            result = await _save(node)
        assert not result.ok and "deadline" in (result.detail or "")
        never.assert_not_awaited()
    finally:
        work_node_records.SETTLEMENT_DEADLINE.reset(token)


@pytest.mark.asyncio
async def test_a_copy_whose_timeout_cannot_fit_in_the_attempt_is_never_started(recovering):
    from datetime import datetime, timedelta, timezone

    from app.services import work_node_copy

    _write(recovering.root, "a.txt", b"alpha")
    ops, log = _operations(recovering)
    room = work_node_copy.COPY_TIMEOUT + work_node_copy.TERMINATE_GRACE + 30 - 5
    token = work_node_records.SETTLEMENT_DEADLINE.set(datetime.now(timezone.utc) + timedelta(seconds=room))
    try:
        result = await _recover(recovering, _Adapter(recovering), ops)
    finally:
        work_node_records.SETTLEMENT_DEADLINE.reset(token)
    assert not result.ok and "not enough time" in (result.detail or "")
    assert not ops.log  # nothing reserved, nothing sent


@pytest.mark.asyncio
async def test_a_whole_file_digest_that_does_not_finish_moves_the_files_to_ranges_and_the_retry_resumes(recovering):
    """Review round 3: the fallback is recorded before the attempt ends; the retry never re-copies."""
    _write(recovering.root, "a.bin", os.urandom(3000))
    ops, log = _operations(recovering)

    async def recover(previous):
        return await work_node_stop.save_with_recovery(
            adapter=_Adapter(recovering),
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=recovering.store,
            operations=ops,
            previous=previous,
            root=str(recovering.root),
            python=sys.executable,
        )

    with patch.object(work_node_stop, "digest_command", return_value="exit 7"):
        first = await recover({})
    assert not first.ok and "ranges" in first.checks["a.bin"]
    ops.usual_allowed = False
    with patch.object(work_node_stop, "RANGE_BYTES", 1024):
        second = await recover(first.checks)
    assert second.ok, second.detail
    assert second.files[0].method == "sha256_ranges"
    assert len([o for o in log[-1] if o.get("kind") == "dir"]) == 1


@pytest.mark.asyncio
async def test_a_range_that_does_not_finish_is_subdivided_for_the_next_attempt(node):
    from app.adapters.work_nodes.node_ssh import NodeSyncError

    _write(node.root, "big.bin", os.urandom(4096))
    real = work_node_stop.run_node_command
    calls = {"n": 0}

    async def slow_first_range(address, *, command, **kw):
        if "sha256" in command and " 0 2048" in command:  # the first range command
            calls["n"] += 1
            raise NodeSyncError("timed out")
        return await real(address, command=command, **kw)

    with (
        patch.object(work_node_stop, "RANGE_BYTES", 2048),
        patch.object(work_node_stop, "MIN_RANGE_BYTES", 512),
        patch.object(work_node_stop, "run_node_command", side_effect=slow_first_range),
    ):
        first = await _save(node)
        assert not first.ok and first.checks["big.bin"]["range_bytes"] == 1024
        second = await work_node_stop.save_and_verify(
            sync_command=None,
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=node.store,
            prefix_uri=PREFIX,
            previous=first.checks,
            root=str(node.root),
            python=sys.executable,
        )
    assert second.ok, second.detail
    assert [r[1] for r in second.checks["big.bin"]["ranges"]] == [1024] * 4
    assert calls["n"] == 1


def test_a_retired_relay_is_never_resumed():
    ops = work_node_stop.Operations(store=None, storage=None, working_bucket="w", session_id=7, usual_prefix="p/")
    source = work_node_stop.SourceFile("big.bin", 3, "1:2")
    ops.log = [{"kind": "relay", "path": "big.bin", "ident": "1:2", "state": "retired", "cause": "relay_invalid"}]
    assert work_node_stop._relay_operation(ops, source) is None
    ops.log.append({"kind": "relay", "path": "big.bin", "ident": "1:2", "state": "relaying"})
    assert work_node_stop._relay_operation(ops, source) is ops.log[-1]


@pytest.mark.asyncio
async def test_a_directory_timeout_recorded_before_its_retirement_still_settles_the_method(recovering):
    """Review round 3: interrupted between the outcome and the retirement, the timeout is not lost."""
    _write(recovering.root, "a.txt", b"alpha")
    ops, log = _operations(recovering, usual_allowed=False)
    ops.log = [{"id": "op-1", "kind": "dir", "prefix": PREFIX, "state": "timeout"}]
    adapter = _Adapter(recovering)
    adapter.output_sync_command = lambda prefix: pytest.fail("a timed-out directory sync is never retried")
    result = await _recover(recovering, adapter, ops)
    assert result.ok, result.detail
    assert ops.log[0]["state"] == "retired" and ops.log[0]["cause"] == "timeout"


@pytest.mark.asyncio
async def test_a_single_file_copy_that_timed_out_after_delivering_is_proved_not_relayed(recovering):
    from unittest.mock import AsyncMock

    _write(recovering.root, "a.txt", b"alpha")
    ops, log = _operations(recovering, usual_allowed=False)
    ops.log = [{"id": "op-1", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"}]
    real_run = work_node_stop._run_wrapped

    async def deliver_then_time_out(address, keys, op, copy, **kw):
        await real_run(address, keys, op, copy, **kw)  # the copy completes...
        return "timeout"  # ...but its reply reports the full timeout

    with (
        patch.object(work_node_stop, "_run_wrapped", side_effect=deliver_then_time_out),
        patch.object(work_node_stop, "relay_file", AsyncMock(side_effect=AssertionError("relayed"))),
    ):
        result = await _recover(recovering, _Adapter(recovering), ops)
    assert result.ok, result.detail


@pytest.mark.asyncio
async def test_a_save_is_refused_before_anything_is_reserved_while_storage_writes_are_paused(recovering):
    from unittest.mock import AsyncMock

    _write(recovering.root, "a.txt", b"alpha")
    ops, _ = _operations(recovering)
    with patch("app.services.storage_write_admission._paused_now", AsyncMock(return_value=True)):
        result = await _recover(recovering, _Adapter(recovering), ops)
    assert not result.ok and result.detail == "storage writes are paused"
    assert not ops.log


def test_a_directory_swapped_for_a_link_after_the_inventory_is_never_read_through(tmp_path):
    """Review round 3: every component is opened beneath the outputs root without following a link."""
    import subprocess

    root, outside = tmp_path / "outputs", tmp_path / "outside"
    (root / "sub").mkdir(parents=True)
    outside.mkdir()
    (root / "sub" / "a.txt").write_bytes(b"inside")
    (outside / "a.txt").write_bytes(b"secret")
    (root / "sub" / "a.txt").unlink()
    (root / "sub").rmdir()
    (root / "sub").symlink_to(outside)
    proc = subprocess.run(
        ["/bin/sh", "-c", work_node_stop.digest_command(str(root), sys.executable)],
        input=b"sub/a.txt\0",
        capture_output=True,
    )
    assert proc.returncode != 0 and not proc.stdout  # nothing read through the link


def test_a_reboot_changes_every_files_identity():
    out = b"present\0" + b"5\tboot-a\t1:2\t3\t4\ta.txt\0"
    _, (first,) = work_node_stop.parse_inventory(out)
    _, (second,) = work_node_stop.parse_inventory(out.replace(b"boot-a", b"boot-b"))
    assert first.ident != second.ident


@pytest.mark.asyncio
async def test_a_restart_after_a_dedicated_timeout_relays_and_after_a_relay_copies_nothing(recovering):
    """Review round 4: eligibility and a completed delivery are durable decisions across a restart."""
    from unittest.mock import AsyncMock

    _write(recovering.root, "a.txt", b"alpha")
    inventory = await work_node_stop.run_node_command(
        "10.0.0.5",
        command=work_node_stop.inventory_command(str(recovering.root), sys.executable),
        timeout=30,
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
    )
    (_, (source,)) = work_node_stop.parse_inventory(inventory[1])
    ops, log = _operations(recovering, usual_allowed=False)
    ops.log = [
        {"id": "op-0", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"},
        # Interrupted right after its timeout was recorded: settled to a retired timeout on restart.
        {
            "id": "op-1",
            "kind": "file",
            "path": "a.txt",
            "ident": source.ident,
            "prefix": recovering.store.build_uri("bioaf-working", "work-node-saves/7/op-1/"),
            "state": "timeout",
        },
    ]
    relayed = AsyncMock(return_value=None)
    with (
        patch.object(work_node_stop, "relay_file", relayed),
        patch.object(work_node_stop, "_run_wrapped", AsyncMock(side_effect=AssertionError("copied directly again"))),
    ):
        await _recover(recovering, _Adapter(recovering), ops)
    relayed.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_restart_after_a_completed_relay_proves_its_object_and_copies_nothing(recovering):
    from unittest.mock import AsyncMock

    _write(recovering.root, "a.txt", b"alpha")
    status, out = await work_node_stop.run_node_command(
        "10.0.0.5",
        command=work_node_stop.inventory_command(str(recovering.root), sys.executable),
        timeout=30,
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
    )
    (_, (source,)) = work_node_stop.parse_inventory(out)
    relay_prefix = recovering.store.build_uri("bioaf-working", "work-node-saves/7/op-2/")
    await recovering.store.write_bytes(relay_prefix + "a.txt", b"alpha")
    ops, _ = _operations(recovering, usual_allowed=False)
    ops.log = [
        {"id": "op-0", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"},
        {
            "id": "op-2",
            "kind": "relay",
            "path": "a.txt",
            "ident": source.ident,
            "prefix": relay_prefix,
            "state": "relayed",
        },
    ]
    with (
        patch.object(work_node_stop, "relay_file", AsyncMock(side_effect=AssertionError("relayed again"))),
        patch.object(work_node_stop, "_run_wrapped", AsyncMock(side_effect=AssertionError("copied directly"))),
    ):
        result = await _recover(recovering, _Adapter(recovering), ops)
    assert result.ok, result.detail
    assert result.files[0].uri == relay_prefix + "a.txt"


@pytest.mark.asyncio
async def test_a_revalidation_ending_past_the_attempts_time_never_authorizes_deletion(node):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock, MagicMock

    _write(node.root, "a.txt", b"alpha")
    result = await _save(node)
    storage = MagicMock()

    async def slow_identity(uri):
        work_node_records.SETTLEMENT_DEADLINE.set(datetime.now(timezone.utc) - timedelta(seconds=1))
        return await node.store.object_identity(uri)

    storage.object_identity = AsyncMock(side_effect=slow_identity)
    token = work_node_records.SETTLEMENT_DEADLINE.set(datetime.now(timezone.utc) + timedelta(minutes=5))
    try:
        with (
            patch.object(work_node_stop, "OUTPUTS", str(node.root)),
            patch.object(work_node_stop, "NODE_PYTHON", sys.executable),
        ):
            changed = await work_node_stop.revalidate_save(
                address="10.0.0.5",
                keys={"sync_private_key": "sync-private", "host_public_key": "ssh-ed25519 AAAAhost"},
                storage=storage,
                files=result.files,
                present=result.present,
            )
    finally:
        work_node_records.SETTLEMENT_DEADLINE.reset(token)
    assert changed == "the attempt ran out of time before deletion"


def test_a_direct_copy_never_reads_through_a_directory_swapped_for_a_link(tmp_path):
    """Review round 4: the single-file copy reads through the node program, never a path the CLI resolves."""
    import subprocess

    from app.platform.shell_args import shell_join

    root, outside = tmp_path / "outputs", tmp_path / "outside"
    (root / "sub").mkdir(parents=True)
    outside.mkdir()
    (root / "sub" / "a.txt").write_bytes(b"inside")
    inventory = subprocess.run(
        ["/bin/sh", "-c", work_node_stop.inventory_command(str(root), sys.executable)], capture_output=True
    ).stdout
    (_, (source,)) = work_node_stop.parse_inventory(inventory)
    (outside / "a.txt").write_bytes(b"secret")
    (root / "sub" / "a.txt").unlink()
    (root / "sub").rmdir()
    (root / "sub").symlink_to(outside)
    send = shell_join([sys.executable, "-I", "-c", work_node_stop._SEND_FILE, str(root), source.path, source.ident])
    proc = subprocess.run(["bash", "-c", f"set -o pipefail; {send} | cat"], capture_output=True)
    assert proc.returncode != 0 and b"secret" not in proc.stdout


def test_each_store_uploads_a_stream_as_one_object():
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider

    assert GcsStorageProvider().cli_upload_stdin("gs://b/k", 5).startswith("gcloud storage cp - ")
    assert S3StorageProvider().cli_upload_stdin("s3://b/k", 5).endswith("--expected-size 5")


@pytest.mark.asyncio
async def test_each_checkpoint_persists_the_ranges_added_since_the_last(monkeypatch):
    """Review round 5: a growing check is a new snapshot each time, written in bounded pages."""
    written: list[dict] = []
    pages: list[list] = []

    class Claim:
        async def store_part(self, key, value, *, merge=False):
            written.append(json_copy(value))

        async def append_ranges(self, file_path, ranges, *, replace=False, identity=None):
            pages.append(json_copy(ranges))

    monkeypatch.setattr(work_node_stop, "CHECKPOINT_PAGE", 2)
    checkpoint = work_node_stop.checkpoint_writer(Claim(), {})
    check = {"ranges": []}
    checks = {"big.bin": check}
    for i in range(4):
        check["ranges"].append([i, 1, "x"])
        await checkpoint(checks)
    # Review round 6: each checkpoint sends only the ranges added since the last, never the whole history.
    assert [len(p) for p in pages] == [1, 1, 1, 1]
    written.clear()
    await checkpoint({f"f{i}": {"md5": str(i)} for i in range(5)})
    assert [len(w) for w in written] == [2, 2, 1]


async def _source(recovering, rel):
    status, out = await work_node_stop.run_node_command(
        "10.0.0.5",
        command=work_node_stop.inventory_command(str(recovering.root), sys.executable),
        timeout=30,
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
    )
    return next(s for s in work_node_stop.parse_inventory(out)[1] if s.path == rel)


@pytest.mark.asyncio
async def test_a_completed_relay_whose_bytes_changed_is_set_aside_and_the_file_sent_again(recovering):
    """Review round 5: a reused delivery the final check cannot prove is never reused again."""
    _write(recovering.root, "a.txt", b"alpha")
    source = await _source(recovering, "a.txt")
    relay_prefix = recovering.store.build_uri("bioaf-working", "work-node-saves/7/op-2/")
    await recovering.store.write_bytes(relay_prefix + "a.txt", b"ALPHA")  # same size, other bytes
    ops, _ = _operations(recovering, usual_allowed=False)
    ops.log = [
        {"id": "op-0", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"},
        {
            "id": "op-2",
            "kind": "relay",
            "path": "a.txt",
            "ident": source.ident,
            "prefix": relay_prefix,
            "state": "relayed",
        },
    ]
    first = await _recover(recovering, _Adapter(recovering), ops)
    assert not first.ok and ops.log[1].get("disproved")
    second = await _recover(recovering, _Adapter(recovering), ops)
    assert second.ok, second.detail
    assert second.files[0].uri != relay_prefix + "a.txt"


@pytest.mark.asyncio
async def test_a_restart_after_a_delivered_timed_out_copy_proves_it_and_never_relays(recovering):
    from unittest.mock import AsyncMock

    _write(recovering.root, "a.txt", b"alpha")
    source = await _source(recovering, "a.txt")
    prefix = recovering.store.build_uri("bioaf-working", "work-node-saves/7/op-1/")
    await recovering.store.write_bytes(prefix + "a.txt", b"alpha")
    ops, _ = _operations(recovering, usual_allowed=False)
    ops.log = [
        {"id": "op-0", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"},
        {
            "id": "op-1",
            "kind": "file",
            "path": "a.txt",
            "ident": source.ident,
            "prefix": prefix,
            "state": "retired",
            "cause": "timeout",
        },
    ]
    with patch.object(work_node_stop, "relay_file", AsyncMock(side_effect=AssertionError("relayed"))):
        result = await _recover(recovering, _Adapter(recovering), ops)
    # Review round 6: proved as a protected copy of the delivered version, never in place.
    isolate = next(o for o in ops.log if o["kind"] == "isolate")
    assert result.ok and result.files[0].uri == isolate["prefix"] + "a.txt"


@pytest.mark.asyncio
async def test_objects_of_a_retired_writer_are_proved_only_as_protected_copies(recovering):
    """Review round 5: a retired transfer's writer may still run; its objects are copied before any use."""
    _write(recovering.root, "a.txt", b"alpha")
    ops, _ = _operations(recovering)
    result = await _recover(recovering, _Adapter(recovering, hang_sync=True), ops)
    assert result.ok, result.detail
    assert not any(f.uri.startswith(PREFIX) for f in result.files)  # never the retired destination itself


def test_a_gcs_session_answering_403_is_never_taken_as_ended():
    import urllib.error
    from unittest.mock import patch as p

    from app.adapters.storage.relay import GcsRelayUpload

    relay = GcsRelayUpload("gs://b/k", 3, session_url="https://s")
    with p("urllib.request.urlopen", side_effect=urllib.error.HTTPError("https://s", 403, "forbidden", {}, None)):
        with pytest.raises(urllib.error.HTTPError):
            relay._delete()


@pytest.mark.asyncio
async def test_an_unreadable_relay_handle_never_opens_a_second_writer_at_its_destination():
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.storage.relay import RelayUpload

    class Upload(RelayUpload):
        async def write(self, data):
            self.offset += len(data)

        async def finish(self):
            return None

    storage = MagicMock()
    storage.build_uri.side_effect = lambda bucket, key: f"gs://{bucket}/{key}"
    opened: list = []

    async def open_relay(uri, size, resume):
        opened.append(uri)
        return Upload(uri, size)

    storage.open_relay = AsyncMock(side_effect=open_relay)

    async def store(log):
        return None

    ops = work_node_stop.Operations(
        store=store, storage=storage, working_bucket="w", session_id=7, usual_prefix="gs://w/u/"
    )
    op = await ops.reserve("relay", "big.bin")
    op["relay_state"] = "not-a-sealed-handle"
    earlier = op["prefix"] + "big.bin"
    source = work_node_stop.SourceFile("big.bin", 3, "1:2")
    with patch.object(work_node_stop, "run_node_command", AsyncMock(return_value=(0, b"abc"))):
        await work_node_stop.relay_file(
            storage=storage,
            address="10.0.0.5",
            keys={},
            source=source,
            op=op,
            operations=ops,
            progress=work_node_stop.Progress(),
            root="/outputs",
            python="python3",
        )
    assert opened and earlier not in opened
    assert op["state"] == "retired" and op["cause"] == "relay_state_unreadable"
    # Review round 6: the earlier writer stays an obligation (its handle kept), never silently dropped.
    assert op["relay_state"] and op["handle_unreadable"]
    assert work_node_stop.unsettled_relays(ops.log) == [op["prefix"]]


@pytest.mark.asyncio
async def test_an_ordinary_exit_124_is_a_failed_copy_never_a_timeout(recovering, tmp_path):
    """Review round 6: only the watchdog's explicit report is a timeout."""
    ops, _ = _operations(recovering)
    op = await ops.reserve("file", "a.txt")
    outcome = await work_node_stop._run_wrapped(
        "10.0.0.5",
        {"sync_private_key": "sync-private", "host_public_key": "ssh-ed25519 AAAAhost"},
        op,
        "exit 124",
        python=sys.executable,
    )
    assert outcome == "failed"


def test_the_wrapper_never_waits_forever_for_a_missing_watchdog_record(tmp_path):
    """The client's wait is bounded by the timeout and grace: a vanished watchdog is unresolved."""
    import subprocess

    from app.services import work_node_copy

    record_dir = tmp_path / "ops"
    command = work_node_copy.wrapped_command(
        "sleep 30", operation_id="op-1", timeout=0.2, grace=0.1, record_dir=str(record_dir), python=sys.executable
    )
    # The watchdog's record is removed as soon as the copy starts, as if it had disappeared.
    proc = subprocess.Popen(["/bin/sh", "-c", command], stdout=subprocess.PIPE)
    proc.stdout.readline()
    for f in record_dir.glob("*.json"):
        f.unlink()
    assert proc.wait(timeout=60) in (work_node_copy.EXIT_UNRESOLVED, work_node_copy.EXIT_TIMEOUT)


@pytest.mark.asyncio
async def test_a_successor_reuses_finished_single_file_copies_and_each_copy_renews_the_claim(recovering):
    """Review round 6: long file-by-file saves renew on each copy; a successor never repeats finished ones."""
    from datetime import timedelta
    from unittest.mock import AsyncMock

    for name in ("a.txt", "b.txt", "c.txt"):
        _write(recovering.root, name, name.encode())
    ops, _ = _operations(recovering)
    renewals = AsyncMock(return_value=True)
    with patch.object(work_node_stop, "RENEW_INTERVAL", timedelta(0)):  # as if each copy took minutes
        first = await work_node_stop.save_with_recovery(
            adapter=_Adapter(recovering, hang_sync=True),
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=recovering.store,
            operations=ops,
            progress=work_node_stop.Progress(renew=renewals),
            root=str(recovering.root),
            python=sys.executable,
        )
    assert first.ok and renewals.await_count >= 3
    copies = len([o for o in ops.log if o["kind"] == "file"])
    with patch.object(work_node_stop, "_run_wrapped", AsyncMock(side_effect=AssertionError("copied again"))):
        second = await _recover(recovering, _Adapter(recovering), ops)  # a successor with the same log
    assert second.ok and len([o for o in ops.log if o["kind"] == "file"]) == copies


@pytest.mark.asyncio
async def test_an_unversioned_object_from_a_timed_out_copy_is_never_trusted():
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.models import ObjectIdentity

    storage = MagicMock()
    storage.object_identity = AsyncMock(return_value=ObjectIdentity(uri="s3://w/k", size_bytes=3, version="etag:abc"))
    storage.copy_create_only = AsyncMock(side_effect=AssertionError("copied a mutable object"))
    ops = work_node_stop.Operations(
        store=AsyncMock(), storage=storage, working_bucket="w", session_id=7, usual_prefix="s3://w/u/"
    )
    assert await work_node_stop._protected_copy(storage, ops, "s3://w/k") is None


@pytest.mark.asyncio
async def test_a_storage_stream_never_outlives_the_phases_remaining_time(node):
    """Review round 6: a slow stored-side digest is cut off at the phase's remaining time."""
    import asyncio
    import time
    from datetime import datetime, timedelta, timezone

    _write(node.root, "a.txt", b"alpha")

    async def slow_stream(identity, on_progress=None):
        await asyncio.sleep(5)

    token = work_node_records.SETTLEMENT_DEADLINE.set(datetime.now(timezone.utc) + timedelta(seconds=1.5))
    try:
        with patch.object(node.store, "stream_md5", side_effect=slow_stream):
            started = time.monotonic()
            result = await _save(node)
            elapsed = time.monotonic() - started
    finally:
        work_node_records.SETTLEMENT_DEADLINE.reset(token)
    assert not result.ok and "deadline" in (result.detail or "")
    assert elapsed < 2.5  # the 5 s stream was cut off near the 1.5 s deadline


@pytest.mark.asyncio
async def test_a_copy_timing_out_in_this_attempt_is_proved_only_as_a_protected_copy(recovering):
    """Review round 7: the original attempt makes the same decision a successor does. Its timed-out
    writer may still run, so the object in place is never proved or registered."""
    from unittest.mock import AsyncMock

    _write(recovering.root, "a.txt", b"alpha")
    ops, _ = _operations(recovering, usual_allowed=False)
    ops.log = [{"id": "op-1", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"}]
    real_run = work_node_stop._run_wrapped

    async def deliver_then_time_out(address, keys, op, copy, **kw):
        await real_run(address, keys, op, copy, **kw)
        return "timeout"

    with (
        patch.object(work_node_stop, "_run_wrapped", side_effect=deliver_then_time_out),
        patch.object(work_node_stop, "relay_file", AsyncMock(side_effect=AssertionError("relayed"))),
    ):
        result = await _recover(recovering, _Adapter(recovering), ops)
    timed_out = next(o for o in ops.log if o["kind"] == "file")
    isolate = next(o for o in ops.log if o["kind"] == "isolate")
    assert result.ok, result.detail
    assert result.files[0].uri == isolate["prefix"] + "a.txt"
    assert not result.files[0].uri.startswith(timed_out["prefix"])


@pytest.mark.asyncio
async def test_a_finished_copy_the_final_check_disproves_is_never_reused(recovering):
    """Review round 7: an "ok" copy whose object is not the file is set aside like any other delivery."""
    _write(recovering.root, "a.txt", b"alpha")
    source = await _source(recovering, "a.txt")
    prefix = recovering.store.build_uri("bioaf-working", "work-node-saves/7/op-1/")
    await recovering.store.write_bytes(prefix + "a.txt", b"ALPHA")  # finished, but damaged
    ops, _ = _operations(recovering, usual_allowed=False)
    ops.log = [
        {"id": "op-0", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"},
        {"id": "op-1", "kind": "file", "path": "a.txt", "ident": source.ident, "prefix": prefix, "state": "ok"},
    ]
    first = await _recover(recovering, _Adapter(recovering), ops)
    assert not first.ok and ops.log[1].get("disproved")
    second = await _recover(recovering, _Adapter(recovering), ops)
    assert second.ok, second.detail
    assert second.files[0].uri != prefix + "a.txt"


@pytest.mark.asyncio
async def test_a_timed_out_copy_whose_protected_copy_is_disproved_is_never_isolated_again(recovering):
    """Review round 7: disproving an isolated delivery invalidates the timed-out copy it came from, so no
    later attempt isolates the same damaged object again."""
    _write(recovering.root, "sub/a.txt", b"alpha")
    source = await _source(recovering, "sub/a.txt")
    prefix = recovering.store.build_uri("bioaf-working", "work-node-saves/7/op-1/")
    await recovering.store.write_bytes(prefix + "sub/a.txt", b"ALPHA")
    ops, _ = _operations(recovering, usual_allowed=False)
    ops.log = [
        {"id": "op-0", "kind": "dir", "prefix": PREFIX, "state": "retired", "cause": "timeout"},
        {
            "id": "op-1",
            "kind": "file",
            "path": "sub/a.txt",
            "ident": source.ident,
            "prefix": prefix,
            "state": "retired",
            "cause": "timeout",
        },
    ]
    first = await _recover(recovering, _Adapter(recovering), ops)
    assert not first.ok and ops.log[1].get("disproved")
    isolates = len([o for o in ops.log if o["kind"] == "isolate"])
    second = await _recover(recovering, _Adapter(recovering), ops)
    assert second.ok, second.detail
    assert len([o for o in ops.log if o["kind"] == "isolate"]) == isolates  # never isolated again


@pytest.mark.asyncio
async def test_a_finished_transfers_object_that_is_not_the_file_is_never_proved_again(recovering):
    """Review round 7: an object of an earlier finished directory transfer that the check disproves is
    recorded on that transfer, and no later attempt reads or proves it again."""
    _write(recovering.root, "a.txt", b"alpha")
    _write(recovering.root, "b.txt", b"bravo")
    b = await _source(recovering, "b.txt")
    await recovering.store.write_bytes(PREFIX + "a.txt", b"ALPHA")  # finished, but not the file
    await recovering.store.write_bytes(PREFIX + "b.txt", b"bravo")
    ident = await recovering.store.object_identity(PREFIX + "b.txt")
    # The transfer finished and b.txt's check was cut off part way: its verification carries on there.
    previous = {"b.txt": {"ident": b.ident, "size": 5, "uri": PREFIX + "b.txt", "version": ident.version}}
    ops, _ = _operations(recovering, usual_allowed=False)
    ops.log = [{"id": "op-0", "kind": "dir", "prefix": PREFIX, "state": "ok"}]
    with patch.object(work_node_stop, "_copy_fits", return_value=False):  # no time left to copy a.txt again
        first = await _recover(recovering, _Adapter(recovering), ops, previous=previous)
    assert not first.ok and ops.log[0].get("disproved_paths") == ["a.txt"]
    read = []
    real = recovering.store.object_identity

    async def reading(uri):
        read.append(uri)
        return await real(uri)

    with patch.object(recovering.store, "object_identity", side_effect=reading):
        second = await _recover(recovering, _Adapter(recovering), ops, previous=first.checks)
    assert second.ok, second.detail
    assert PREFIX + "a.txt" not in read and all(f.uri != PREFIX + "a.txt" for f in second.files)


# -- Round 8, save verification (D7): one rule for persisted proof -------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ranges",
    [
        "too_long",  # one 5-byte range for a 4-byte file
        "no_digest",
        "not_hex",
        "gap",
        "zero_length",
    ],
)
async def test_malformed_persisted_ranges_never_certify_a_stored_copy(node, ranges):
    """Round 8 item 4: a 4-byte file whose stored copy differs is never proven by persisted proof that is
    out of bounds, missing its digest, not a SHA-256, gapped or empty; the stored side is read."""
    import hashlib

    _write(node.root, "a.bin", b"good")
    first = await _save(node)
    assert first.ok
    check = dict(work_node_stop.verified_checks(first)["a.bin"])
    await node.store.write_bytes(check["uri"], b"evil")  # same size, other bytes
    stored = await node.store.object_identity(check["uri"])
    digest = hashlib.sha256(b"good").hexdigest()
    bad = {
        "too_long": [[0, 5, digest]],
        "no_digest": [[0, 4]],
        "not_hex": [[0, 4, "zz"]],
        "gap": [[1, 3, digest]],
        "zero_length": [[0, 0, digest], [0, 4, digest]],
    }[ranges]
    previous = {
        "a.bin": {
            "ident": check["ident"],
            "size": 4,
            "uri": check["uri"],
            "version": stored.version,
            "ranges": bad,
            "method": "sha256_ranges",
        }
    }
    with patch.object(node.store, "range_sha256", wraps=node.store.range_sha256) as reads:
        result = await work_node_stop.save_and_verify(
            sync_command=None,
            address="10.0.0.5",
            sync_private_key="sync-private",
            host_public_key="ssh-ed25519 AAAAhost",
            storage=node.store,
            prefix_uri=PREFIX,
            previous=previous,
            root=str(node.root),
            python=sys.executable,
            locations={"a.bin": check["uri"]},
        )
    assert not result.ok
    assert reads.await_count >= 1 or not result.files


@pytest.mark.asyncio
async def test_a_malformed_persisted_digest_is_never_reused(node):
    _write(node.root, "a.bin", b"good")
    first = await _save(node)
    check = dict(work_node_stop.verified_checks(first)["a.bin"])
    await node.store.write_bytes(check["uri"], b"evil")
    stored = await node.store.object_identity(check["uri"])
    previous = {"a.bin": {**check, "version": stored.version, "md5": "not-an-md5"}}
    result = await work_node_stop.save_and_verify(
        sync_command=None,
        address="10.0.0.5",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        storage=node.store,
        prefix_uri=PREFIX,
        previous=previous,
        root=str(node.root),
        python=sys.executable,
        locations={"a.bin": check["uri"]},
    )
    assert not result.ok


def test_range_proof_is_reconstructed_by_one_rule_across_inline_ranges_and_pages():
    """Round 8 item 10: a failed attempt's inline range plus a successor's page (then a crash) reassemble to
    both; conflicting digests for one range keep only the proof before it."""
    a, b, c = "a" * 64, "b" * 64, "c" * 64
    check = {"ident": "i", "size": 20, "uri": "u", "version": "v", "ranges": [[0, 10, a]], "method": "sha256_ranges"}
    page = {"attempt": "s2", "ident": "i", "size": 20, "uri": "u", "version": "v", "ranges": [[10, 10, b]]}
    state = {"checks": {"f": check}, "ranges": {"f": [page]}}
    assert work_node_stop.assembled_checks(state)["f"]["ranges"] == [[0, 10, a], [10, 10, b]]
    clash = {**page, "ranges": [[0, 10, c], [10, 10, b]]}
    state = {"checks": {"f": check}, "ranges": {"f": [clash]}}
    assert work_node_stop.assembled_checks(state)["f"]["ranges"] == []


@pytest.mark.asyncio
async def test_revalidation_renews_the_claim_as_its_reads_complete(node):
    """Round 8 item 9: sixteen identity reads of a minute each never outlast the claim: each completed read
    is progress, and the claim is renewed; a lost claim stops revalidation (nothing is deleted)."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import MagicMock

    for i in range(16):
        _write(node.root, f"f{i}.txt", b"x")
    result = await _save(node)
    assert result.ok
    clock = [datetime.now(timezone.utc)]
    real = node.store.object_identity

    async def slow_identity(uri):
        clock[0] += timedelta(seconds=61)
        return await real(uri)

    storage = MagicMock(object_identity=AsyncMock(side_effect=slow_identity))
    renewals = AsyncMock(return_value=True)
    with (
        patch.object(work_node_stop, "_now", side_effect=lambda: clock[0]),
        patch.object(work_node_stop, "OUTPUTS", str(node.root)),
        patch.object(work_node_stop, "NODE_PYTHON", sys.executable),
    ):
        progress = work_node_stop.Progress(renew=renewals, save_deadline=datetime.max.replace(tzinfo=timezone.utc))
        changed = await work_node_stop.revalidate_save(
            address="10.0.0.5",
            keys={"sync_private_key": "sync-private", "host_public_key": "ssh-ed25519 AAAAhost"},
            storage=storage,
            files=result.files,
            present=result.present,
            progress=progress,
        )
        assert changed is None and renewals.await_count >= 15
        lost = work_node_stop.Progress(
            renew=AsyncMock(return_value=False), save_deadline=datetime.max.replace(tzinfo=timezone.utc)
        )
        with pytest.raises(work_node_stop.ClaimLost):
            await work_node_stop.revalidate_save(
                address="10.0.0.5",
                keys={"sync_private_key": "sync-private", "host_public_key": "ssh-ed25519 AAAAhost"},
                storage=storage,
                files=result.files,
                present=result.present,
                progress=lost,
            )


@pytest.mark.asyncio
async def test_a_relay_waiting_for_its_slot_never_outlasts_the_claim(node):
    """Round 8 item 9: the wait for the one relay slot is bounded by the claim's last renewal, not by the
    save deadline (which can be far longer than the claim)."""
    import asyncio
    import time
    from datetime import datetime, timedelta, timezone

    _write(node.root, "big.bin", b"x" * 10)
    slot = work_node_stop._relay_slot()
    await slot.acquire()  # another relay holds it
    try:
        ops, _ = _operations(node)
        op = await ops.reserve("relay", "big.bin")
        source = work_node_stop.SourceFile("big.bin", 10, "1:1:1:1")
        progress = work_node_stop.Progress(
            renew=AsyncMock(return_value=True), save_deadline=datetime.now(timezone.utc) + timedelta(hours=1)
        )
        with patch.object(work_node_stop, "RELAY_SLOT_WAIT", timedelta(seconds=0.5)):
            started = time.monotonic()
            uri = await asyncio.wait_for(
                work_node_stop.relay_file(
                    storage=node.store,
                    address="10.0.0.5",
                    keys={},
                    source=source,
                    op=op,
                    operations=ops,
                    progress=progress,
                    root=str(node.root),
                    python=sys.executable,
                ),
                timeout=10,
            )
        assert uri is None and time.monotonic() - started < 5
    finally:
        slot.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", [None, "", "stream_md5", "sha1_ranges"])
async def test_persisted_ranges_without_the_range_method_never_certify_a_stored_copy(node, method):
    """Round 9 item 9: well-formed, complete ranges whose check lacks the sha256_ranges method are not range
    proof: the stored side is read, and a differing copy is never certified."""
    import hashlib

    _write(node.root, "a.bin", b"good")
    first = await _save(node)
    check = dict(work_node_stop.verified_checks(first)["a.bin"])
    await node.store.write_bytes(check["uri"], b"evil")
    stored = await node.store.object_identity(check["uri"])
    previous = {
        "a.bin": {
            "ident": check["ident"],
            "size": 4,
            "uri": check["uri"],
            "version": stored.version,
            "ranges": [[0, 4, hashlib.sha256(b"good").hexdigest()]],
            **({"method": method} if method is not None else {}),
        }
    }
    result = await work_node_stop.save_and_verify(
        sync_command=None,
        address="10.0.0.5",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        storage=node.store,
        prefix_uri=PREFIX,
        previous=previous,
        root=str(node.root),
        python=sys.executable,
        locations={"a.bin": check["uri"]},
    )
    assert not result.ok
