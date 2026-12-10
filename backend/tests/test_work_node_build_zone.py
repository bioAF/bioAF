"""The GCP image-build adapter owns the Work Node (Packer) build, including where its builder VM runs.

Live (blackbird, us-east1, 2026-12-09): the build zone was chosen in the application service from the fixed suffixes
b/c/f; us-east1 has no -f zone, so every build there failed. Placement is infrastructure policy, so it lives in the
GCP adapter behind ``submit_vm_image_build``; the service requests the same build on every cloud.
"""

import pytest

from app.adapters.image_build import gcp
from app.gcp_zones import GCP_ZONES


@pytest.mark.parametrize("region", sorted(GCP_ZONES))
def test_the_build_zone_always_exists_in_the_region(region):
    for _ in range(50):
        assert gcp.work_node_build_zone(region) in GCP_ZONES[region]


def test_us_east1_never_uses_a_zone_it_does_not_have():
    assert {gcp.work_node_build_zone("us-east1") for _ in range(200)} <= {"us-east1-b", "us-east1-c", "us-east1-d"}


def test_the_often_constrained_a_zone_is_avoided_when_others_exist():
    assert all(not gcp.work_node_build_zone("us-central1").endswith("-a") for _ in range(200))


def _submit(monkeypatch, region="us-east1", build_sa="sa@p.iam.gserviceaccount.com"):
    sent = {}

    def fake_request(credentials, method, url, body=None):
        sent.update(method=method, url=url, body=body)
        return {"metadata": {"build": {"id": "b-1"}}}

    monkeypatch.setattr(gcp, "authorized_request", fake_request)
    build_id = gcp.GcpCloudBuildProvider().submit_vm_image_build(
        object(),
        {"project_id": "p", "region": region},
        context_object_uri="gs://work/builds/env/v1/work_node_image.tar.gz",
        image_name="bioaf-worknode-env-v1-1",
        build_vars={"environment_yml_gcs": "gs://work/builds/env/v1/environment.yml", "conda_env_name": "env"},
        timeout="3600s",
        build_sa=build_sa,
    )
    return build_id, sent


def test_the_gcp_adapter_submits_the_packer_build_from_the_context_in_a_real_zone(monkeypatch):
    build_id, sent = _submit(monkeypatch)
    assert build_id == "b-1"
    assert sent["method"] == "POST" and sent["url"].endswith("/projects/p/builds")
    body = sent["body"]
    assert body["source"]["storageSource"] == {"bucket": "work", "object": "builds/env/v1/work_node_image.tar.gz"}
    build = next(s for s in body["steps"] if s.get("args", [None])[0] == "build")
    zone = next(a for a in build["args"] if a.startswith("-var=zone=")).split("=", 2)[2]
    assert zone in GCP_ZONES["us-east1"]
    assert "-var=project_id=p" in build["args"]
    assert "-var=image_name=bioaf-worknode-env-v1-1" in build["args"]
    assert "-var=environment_yml_gcs=gs://work/builds/env/v1/environment.yml" in build["args"]
    assert "-var=conda_env_name=env" in build["args"]
    assert build["args"][-1] == "/workspace/work_node.pkr.hcl"
    assert body["timeout"] == "3600s"
    assert body["serviceAccount"] == "projects/p/serviceAccounts/sa@p.iam.gserviceaccount.com"


def test_without_a_build_identity_the_build_runs_as_cloud_builds_default(monkeypatch):
    _, sent = _submit(monkeypatch, build_sa=None)
    assert "serviceAccount" not in sent["body"]
