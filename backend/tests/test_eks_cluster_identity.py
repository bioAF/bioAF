"""Whether a live EKS cluster is this installation's cluster, before its resources are attributed to it.

Quota credit and observed pool settings are only associated with the deployment they came from. A
cluster deleted and recreated under the same name keeps its ARN, so a name or ARN alone can survive a
replacement: the recorded snapshot's ARN plus creation time decides. Without a snapshot (fresh or legacy
installations), the configured name, account and region plus the endpoint and CA recorded from the
deployment outputs must all match. A malformed snapshot never falls back to that weaker match.
"""

from __future__ import annotations

import json

import pytest

from app.platform.eks_identity import verify_cluster

ARN = "arn:aws:eks:us-west-1:043671579834:cluster/bioaf-acme-c0ffee"
CREATED = "2026-12-01T10:00:00+00:00"
ENDPOINT = "https://ABCDEF.gr7.us-west-1.eks.amazonaws.com"
CA = "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0t"


def _live(**overrides):
    live = {
        "name": "bioaf-acme-c0ffee",
        "arn": ARN,
        "createdAt": "2026-12-01T10:00:00.120000+00:00",
        "endpoint": ENDPOINT,
        "certificateAuthority": {"data": CA},
    }
    live.update(overrides)
    return live


def _config(**overrides):
    config = {
        "gke_cluster_name": "bioaf-acme-c0ffee",
        "aws_account_id": "043671579834",
        "aws_region": "us-west-1",
        "gke_cluster_endpoint": ENDPOINT,
        "gke_cluster_ca_cert": CA,
    }
    config.update(overrides)
    return config


def _snapshot(**overrides):
    snapshot = {
        "cluster_arn": ARN,
        "cluster_name": "bioaf-acme-c0ffee",
        "created_at": CREATED,
        "endpoint_public_access": False,
        "endpoint_private_access": True,
        "public_access_cidrs": [],
    }
    snapshot.update(overrides)
    return json.dumps(snapshot)


def test_the_recorded_snapshot_identifies_the_live_cluster():
    assert verify_cluster(_config(aws_eks_endpoint_snapshot=_snapshot()), _live()) is None


def test_a_same_name_replacement_keeps_the_arn_but_not_the_creation_time():
    result = verify_cluster(_config(aws_eks_endpoint_snapshot=_snapshot()), _live(createdAt="2026-12-09T08:00:00Z"))
    assert result == "cluster_replaced"


@pytest.mark.parametrize("snapshot", ["{not json", json.dumps({"cluster_arn": ARN}), json.dumps(["x"])])
def test_a_malformed_snapshot_is_never_replaced_by_a_weaker_match(snapshot):
    # Everything else matches: the weaker comparison would succeed, and must not be used.
    assert verify_cluster(_config(aws_eks_endpoint_snapshot=snapshot), _live()) == "snapshot_invalid"


def test_a_snapshot_cluster_in_another_account_or_region_is_not_this_installation():
    other_account = ARN.replace("043671579834", "111111111111")
    config = _config(aws_eks_endpoint_snapshot=_snapshot(cluster_arn=other_account))
    assert verify_cluster(config, _live(arn=other_account)) == "account_mismatch"
    other_region = ARN.replace("us-west-1", "us-east-1")
    config = _config(aws_eks_endpoint_snapshot=_snapshot(cluster_arn=other_region))
    assert verify_cluster(config, _live(arn=other_region)) == "region_mismatch"


def test_without_a_snapshot_name_account_region_endpoint_and_ca_must_all_match():
    assert verify_cluster(_config(), _live()) is None


@pytest.mark.parametrize(
    ("live", "config", "expected"),
    [
        ({"name": "bioaf-other"}, {}, "name_mismatch"),
        ({"endpoint": "https://ZZZ.gr7.us-west-1.eks.amazonaws.com"}, {}, "endpoint_mismatch"),
        ({"certificateAuthority": {"data": "b3RoZXI="}}, {}, "endpoint_mismatch"),
        ({"arn": ARN.replace("043671579834", "111111111111")}, {}, "account_mismatch"),
        ({"arn": ARN.replace("us-west-1", "us-east-1")}, {}, "region_mismatch"),
        ({}, {"gke_cluster_endpoint": "null"}, "identity_unrecorded"),
        ({}, {"gke_cluster_ca_cert": ""}, "identity_unrecorded"),
        ({}, {"gke_cluster_name": "null"}, "identity_unrecorded"),
    ],
)
def test_without_a_snapshot_any_difference_withholds_identity(live, config, expected):
    assert verify_cluster(_config(**config), _live(**live)) == expected


def test_the_caller_account_stands_in_only_when_no_account_is_configured():
    config = _config(aws_account_id="")
    assert verify_cluster(config, _live(), caller_account="043671579834") is None
    assert verify_cluster(config, _live(), caller_account="111111111111") == "account_mismatch"
    assert verify_cluster(config, _live()) == "identity_unrecorded"


def test_the_endpoint_policy_uses_the_same_identity_rule():
    from app.exceptions import ValidationError
    from app.services.eks_endpoint_policy import require_same_cluster

    require_same_cluster({"cluster_arn": ARN, "created_at": CREATED}, _live())
    with pytest.raises(ValidationError):
        require_same_cluster({"cluster_arn": ARN, "created_at": CREATED}, _live(createdAt="2026-12-09T08:00:00Z"))
