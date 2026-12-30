"""The launch journal reader and merge rules (step 11, stage 1 contract)."""

from datetime import datetime, timezone

import pytest

from app.platform.work_node_journal import (
    JournalError,
    LaunchRequest,
    new_journal,
    read_journal,
)


def test_a_row_without_a_journal_has_none():
    assert read_journal({}) is None
    assert read_journal(None) is None


def test_a_version_one_gce_journal_reads_as_zone_requests_with_failed_as_refused():
    journal = read_journal(
        {
            "launch_journal": {
                "runner": {"process": "p1"},
                "requests": [
                    {"key": "us-central1-b", "state": "failed", "zone": "us-central1-b", "project": "proj"},
                    {"key": "us-central1-c", "state": "requested", "zone": "us-central1-c", "project": "proj"},
                ],
            }
        }
    )
    assert journal.version == 1
    assert [(r.key, r.state, r.zone, r.location) for r in journal.requests] == [
        ("us-central1-b", "refused", "us-central1-b", "proj"),
        ("us-central1-c", "requested", "us-central1-c", "proj"),
    ]
    assert [r.key for r in journal.outstanding] == ["us-central1-c"]
    assert journal.runner == {"process": "p1"}


def test_a_version_one_ec2_journal_reads_its_client_token():
    journal = read_journal(
        {"launch_journal": {"requests": [{"key": "tok", "state": "created", "client_token": "tok", "region": "r"}]}}
    )
    (request,) = journal.requests
    # Review round 5: a version 1 EC2 entry's "region" is the Region (never the account field).
    assert (request.idempotency, request.region, request.location, request.state) == ("tok", "r", None, "created")


@pytest.mark.parametrize(
    "doc",
    [
        "not a document",
        {"version": 9, "requests": []},
        {"requests": [{"state": "requested"}]},
        {"requests": [{"key": "k", "state": "exploded"}]},
        {"version": 2, "requests": [{"key": "k"}]},
    ],
)
def test_an_unreadable_journal_raises_instead_of_reading_as_empty(doc):
    with pytest.raises(JournalError):
        read_journal({"launch_journal": doc})


def test_a_version_two_journal_round_trips():
    reserved = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    journal = new_journal(runner={"process": "p"}, reserved_at=reserved, target={"backend": "ec2"})
    journal = journal.with_request(LaunchRequest(key="a", state="requested", zone="z1", subnet="s1", idempotency="t"))
    again = read_journal({"launch_journal": journal.to_dict()})
    assert again == journal
    assert again.reserved_at == reserved.isoformat()


def test_merging_keeps_order_and_never_undoes_a_known_answer():
    journal = new_journal(runner={}, reserved_at=datetime.now(timezone.utc))
    journal = journal.with_request(LaunchRequest(key="a", state="requested", zone="z1"))
    journal = journal.with_request(LaunchRequest(key="b", state="requested", zone="z2"))
    journal = journal.with_request(LaunchRequest(key="a", state="refused", reason="capacity"))
    journal = journal.with_request(LaunchRequest(key="a", state="requested"))
    assert [(r.key, r.state, r.zone, r.reason) for r in journal.requests] == [
        ("a", "refused", "z1", "capacity"),
        ("b", "requested", "z2", None),
    ]


def test_adapters_read_typed_requests_or_raw_entries_of_either_version():
    from app.platform.work_node_journal import coerce_requests

    typed = LaunchRequest(key="a", state="requested", zone="z")
    v1_gce = {"key": "z", "state": "failed", "zone": "z", "project": "p"}
    v1_ec2 = {"key": "t", "state": "requested", "client_token": "t", "region": "r"}
    v2 = {"key": "b", "state": "created", "zone": "z2", "idempotency": "t2", "location": "r"}
    out = coerce_requests([typed, v1_gce, v1_ec2, v2])
    assert [(r.key, r.state, r.zone, r.idempotency, r.location, r.region) for r in out] == [
        ("a", "requested", "z", None, None, None),
        ("z", "refused", "z", None, "p", None),
        ("t", "requested", None, "t", None, "r"),
        ("b", "created", "z2", "t2", "r", None),
    ]
