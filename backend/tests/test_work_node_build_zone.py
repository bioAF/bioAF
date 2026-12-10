"""The Packer build VM for a Work Node image runs in a zone that exists in the configured region."""

import pytest

from app.gcp_zones import GCP_ZONES
from app.services.environment_build_service import _work_node_build_zone


@pytest.mark.parametrize("region", sorted(GCP_ZONES))
def test_the_build_zone_always_exists_in_the_region(region):
    for _ in range(50):
        assert _work_node_build_zone(region) in GCP_ZONES[region]


def test_us_east1_never_uses_a_zone_it_does_not_have():
    assert {_work_node_build_zone("us-east1") for _ in range(200)} <= {"us-east1-b", "us-east1-c", "us-east1-d"}


def test_the_often_constrained_a_zone_is_avoided_when_others_exist():
    assert all(not _work_node_build_zone("us-central1").endswith("-a") for _ in range(200))
