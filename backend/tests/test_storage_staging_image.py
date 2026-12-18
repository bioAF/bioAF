"""Unit tests for the CopyStager staging_image() seam (Stage 4d.1).

DB-free: the container image a backend's stage-in/stage-out init containers run
(the CLI lives in that image). GCS uses google/cloud-sdk:slim (gsutil/gcloud);
S3 (Stage 6e) uses amazon/aws-cli.
"""

from app.adapters.storage.gcs import GcsStorageProvider


def test_gcs_staging_image_is_cloud_sdk():
    assert (
        GcsStorageProvider().staging_image()
        == "google/cloud-sdk:594.0.1-slim@sha256:d4ae364d5c6c3167de01f9de269c7d1e105b67fcfe104c7ecf8d2acd81e14e7d"
    )


def test_gcs_input_mount_spec_is_readonly_gcsfuse_csi():
    volume, volume_mount, pod_annotations = GcsStorageProvider().input_mount_spec(
        name="data-0", bucket="work-bucket", mount_path="/data/pipeline-outputs/1"
    )
    assert volume_mount == {"name": "data-0", "mountPath": "/data/pipeline-outputs/1", "readOnly": True}
    assert volume["name"] == "data-0"
    assert volume["csi"]["driver"] == "gcsfuse.csi.storage.gke.io"
    assert volume["csi"]["readOnly"] is True
    assert volume["csi"]["volumeAttributes"]["bucketName"] == "work-bucket"
    # The pod annotation that triggers GKE gcsfuse CSI sidecar injection.
    assert pod_annotations == {"gke-gcsfuse/volumes": "true"}


def test_gcs_nextflow_scratch_directives_enable_wave_and_fusion():
    directives = GcsStorageProvider().nextflow_scratch_directives("gs://work-bucket/nextflow-work")
    assert "workDir = 'gs://work-bucket/nextflow-work'" in directives
    assert "wave.enabled = true" in directives
    assert "fusion.enabled = true" in directives
    assert "fusion.exportStorageCredentials = true" in directives


def test_gcs_sync_commands_are_gsutil_rsync():
    gcs = GcsStorageProvider()
    sync_in = gcs.sync_in_command("gs://work/notebooks/42/", "/home/jovyan")
    assert sync_in == ["/bin/sh", "-c", "gsutil -m rsync -r gs://work/notebooks/42/ /home/jovyan || true"]
    sync_out = gcs.sync_out_command("/home/jovyan", "gs://work/notebooks/42/")
    # -e: symlinks are never followed out of the saved directory (dec-aws step 10 review).
    assert sync_out == ["/bin/sh", "-c", "gsutil -m rsync -r -e /home/jovyan gs://work/notebooks/42/"]
