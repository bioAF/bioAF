"""The release mapping the upgrade tests start from covers every release tag, read from Git."""

import time

from tests.support import releases


def test_every_release_tag_appears_once_in_tag_order_with_its_migration_head():
    current = releases.current()
    assert [r["tag"] for r in current] == releases.release_tags()
    recorded = {r["tag"] for r in releases.load()}
    for entry in current:
        if entry["tag"] not in recorded:
            assert entry["migration_tree"] == releases._git("rev-parse", f"{entry['tag']}:{releases.VERSIONS}").strip()
            assert entry["head"] == releases.head_revision(entry["tag"])


def test_tags_that_share_a_migration_tree_share_a_head():
    by_tree: dict[str, set[str]] = {}
    for entry in releases.current():
        by_tree.setdefault(entry["migration_tree"], set()).add(entry["head"])
    assert all(len(heads) == 1 for heads in by_tree.values())


def test_a_caller_cannot_change_what_the_next_caller_reads():
    releases.current()[0]["head"] = "tampered"
    assert releases.current()[0]["head"] != "tampered"


def test_the_mapping_is_read_from_git_once_per_process():
    releases.current()
    started = time.monotonic()
    releases.current()
    assert time.monotonic() - started < 1.0
