"""Unit tests for the per-cloud Terraform deploy seam (terraform_cloud).

DB-free: the seam only assembles tfvars + CLI flags from a config dict, so it is
unit-testable exactly like the existing TerraformExecutor._write_tfvars tests.
Covers the AWS column (new) and that the GCP column stays backend-config/prefix
shaped (behavior-preserving) and routes write_tfvars through the executor.
"""

from __future__ import annotations

import json

import pytest

from app.services.terraform_cloud import (
    AwsTerraformCloud,
    GcpTerraformCloud,
    get_terraform_cloud,
)
from app.services.terraform_lock import LockTargetUnavailable


# --- resolver ----------------------------------------------------------------


def test_resolver_picks_cloud():
    assert isinstance(get_terraform_cloud("aws"), AwsTerraformCloud)
    assert isinstance(get_terraform_cloud("gcp"), GcpTerraformCloud)
    assert isinstance(get_terraform_cloud(None), GcpTerraformCloud)  # legacy GCP installs


# --- AWS column --------------------------------------------------------------


class TestAwsTerraformCloud:
    def setup_method(self):
        self.cloud = AwsTerraformCloud()

    def test_modules_dir_is_aws_path(self):
        assert self.cloud.modules_dir().as_posix().endswith("/terraform/aws/modules")

    def test_config_keys_are_aws_keys(self):
        keys = self.cloud.config_keys()
        assert "aws_region" in keys
        assert "terraform_state_bucket" in keys
        assert "cloud_provider" in keys
        assert "gcp_project_id" not in keys

    def test_write_tfvars_foundation(self, tmp_path):
        tf = self.cloud.write_tfvars(
            tmp_path, "foundation", {"aws_region": "us-west-1", "aws_account_id": "123456789012"}
        )
        assert tf["region"] == "us-west-1"
        # state bucket is computed when not explicitly configured
        assert tf["state_bucket_name"] == "bioaf-tfstate-123456789012-us-west-1"
        assert tf["account_id"] == "123456789012"
        written = json.loads((tmp_path / "terraform.tfvars.json").read_text())
        assert written == tf

    def test_write_tfvars_foundation_honors_explicit_state_bucket(self, tmp_path):
        tf = self.cloud.write_tfvars(
            tmp_path,
            "foundation",
            {"aws_region": "us-west-1", "terraform_state_bucket": "my-state"},
        )
        assert tf["state_bucket_name"] == "my-state"

    def test_write_tfvars_storage(self, tmp_path):
        tf = self.cloud.write_tfvars(
            tmp_path, "storage", {"aws_region": "us-west-1", "org_slug": "acme", "storage_stack_uid": "abc123"}
        )
        assert tf == {"region": "us-west-1", "org_slug": "acme", "stack_uid": "abc123"}

    def test_write_tfvars_storage_passes_the_generations_identity_markers(self, tmp_path):
        markers = json.dumps({"generation": "abc123", "origin": "deploy", "markers": {"raw": "9f1c"}})
        tf = self.cloud.write_tfvars(
            tmp_path,
            "storage",
            {
                "aws_region": "us-west-1",
                "org_slug": "acme",
                "storage_stack_uid": "abc123",
                "storage_bucket_markers": markers,
            },
        )
        assert tf["bucket_markers"] == {"raw": "9f1c"}
        assert "storage_bucket_markers" in self.cloud.config_keys()

    def test_write_tfvars_storage_ignores_markers_of_another_generation(self, tmp_path):
        markers = json.dumps({"generation": "old000", "origin": "deploy", "markers": {"raw": "9f1c"}})
        tf = self.cloud.write_tfvars(
            tmp_path,
            "storage",
            {
                "aws_region": "us-west-1",
                "org_slug": "acme",
                "storage_stack_uid": "abc123",
                "storage_bucket_markers": markers,
            },
        )
        assert "bucket_markers" not in tf

    def test_write_tfvars_storage_omits_stack_uid_on_destroy(self, tmp_path):
        tf = self.cloud.write_tfvars(tmp_path, "storage", {"aws_region": "us-west-1", "org_slug": "acme"})
        assert "stack_uid" not in tf  # omitted so destroy uses the state value

    def test_write_tfvars_image_build(self, tmp_path):
        # The CodeBuild project + IAM role module: region + account_id (ECR ARN
        # scope) + org_slug; install-level/stable names, so no stack_uid.
        tf = self.cloud.write_tfvars(
            tmp_path,
            "image_build",
            {"aws_region": "us-west-1", "org_slug": "acme", "aws_account_id": "123456789012"},
        )
        assert tf == {"region": "us-west-1", "account_id": "123456789012", "org_slug": "acme"}
        assert "stack_uid" not in tf

    def test_write_tfvars_compute(self, tmp_path):
        tf = self.cloud.write_tfvars(
            tmp_path,
            "compute",
            {
                "aws_region": "us-west-1",
                "org_slug": "acme",
                "compute_stack_uid": "c0ffee",
                "aws_account_id": "123456789012",
                "aws_app_role_arn": "arn:aws:iam::123456789012:role/bioaf-app",
            },
        )
        assert tf == {
            "region": "us-west-1",
            "org_slug": "acme",
            "stack_uid": "c0ffee",
            "account_id": "123456789012",
            "app_role_arn": "arn:aws:iam::123456789012:role/bioaf-app",
        }

    def test_write_tfvars_compute_omits_optional_when_absent(self, tmp_path):
        # No app role / account / suffix -> the module's own defaults apply, and
        # stack_uid is omitted so a destroy uses the value already in state.
        tf = self.cloud.write_tfvars(tmp_path, "compute", {"aws_region": "us-west-1", "org_slug": "acme"})
        assert tf == {"region": "us-west-1", "org_slug": "acme", "account_id": ""}
        assert "app_role_arn" not in tf
        assert "stack_uid" not in tf

    def test_backend_args_local(self):
        assert self.cloud.backend_init_args({}, "storage", local_backend=True) == ["-backend=false"]

    def test_backend_args_remote_s3(self):
        args = self.cloud.backend_init_args(
            {"terraform_state_bucket": "bioaf-state", "aws_region": "us-west-1"},
            "storage",
            local_backend=False,
        )
        assert "-backend-config=bucket=bioaf-state" in args
        assert "-backend-config=key=storage/terraform.tfstate" in args
        assert "-backend-config=region=us-west-1" in args
        assert "-backend-config=use_lockfile=true" in args

    @pytest.mark.asyncio
    async def test_build_provider_env_is_ambient(self):
        env, cleanup = await self.cloud.build_provider_env({"aws_region": "us-west-1"})
        assert env["AWS_REGION"] == "us-west-1"
        assert env["AWS_DEFAULT_REGION"] == "us-west-1"
        # no credential temp files to clean up (instance profile / IMDS); cleanup
        # is a no-op that returns None and must not raise.
        await cleanup()

    def test_is_configured_requires_account_id(self):
        # AWS is "configured" when the account identity is set (the bootstrap
        # gate's AWS analog of GCP's gcp_credentials_configured flag).
        assert self.cloud.is_configured({"aws_account_id": "123456789012"}) is True
        assert self.cloud.is_configured({}) is False
        assert self.cloud.is_configured({"aws_account_id": ""}) is False

    def test_not_configured_message_mentions_aws(self):
        assert "AWS" in self.cloud.not_configured_message()

    def test_lock_target_is_the_s3_native_lock_beside_the_state_init_uses(self):
        config = {"aws_account_id": "123456789012", "aws_region": "us-west-2"}
        target = self.cloud.lock_target(config, "storage")
        # The same bucket and key backend_init_args gives terraform init.
        assert f"-backend-config=bucket={target.bucket}" in self.cloud.backend_init_args(config, "storage", False)
        assert target.bucket == "bioaf-tfstate-123456789012-us-west-2"
        assert target.state_key == "storage/terraform.tfstate"
        assert target.lock_key == "storage/terraform.tfstate.tflock"
        # Terraform's S3 lock records <bucket>/<state key> as its path.
        assert target.payload_path == "bioaf-tfstate-123456789012-us-west-2/storage/terraform.tfstate"
        assert (target.provider, target.scope, target.module, target.workspace) == (
            "aws",
            "123456789012",
            "storage",
            "default",
        )

    def test_lock_target_honours_the_recorded_state_bucket(self):
        config = {"aws_account_id": "123456789012", "terraform_state_bucket": "recorded-state"}
        assert self.cloud.lock_target(config, "compute").bucket == "recorded-state"

    def test_lock_target_refuses_the_unknown_account_fallback(self):
        # Without an account the bucket would be "bioaf-tfstate-unknown-...": never a lock to touch.
        with pytest.raises(LockTargetUnavailable):
            self.cloud.lock_target({"aws_region": "us-east-1"}, "storage")


# --- GCP column (behavior-preserving) ---------------------------------------


class TestGcpTerraformCloud:
    def setup_method(self):
        self.cloud = GcpTerraformCloud()

    def test_modules_dir_is_gcp_path(self):
        d = self.cloud.modules_dir().as_posix()
        assert d.endswith("/terraform/modules")
        assert "/aws/" not in d

    def test_backend_args_use_gcs_prefix(self):
        args = self.cloud.backend_init_args({"terraform_state_bucket": "bioaf-state"}, "storage", local_backend=False)
        assert "-backend-config=bucket=bioaf-state" in args
        assert "-backend-config=prefix=storage" in args  # GCS prefix, not S3 key

    def test_write_tfvars_storage_passes_the_generations_identity_markers(self, tmp_path):
        markers = json.dumps({"generation": "abc123", "origin": "update", "markers": {"raw": "9f1c"}})
        tf = self.cloud.write_tfvars(
            tmp_path,
            "storage",
            {
                "gcp_project_id": "proj-x",
                "gcp_region": "us-central1",
                "storage_stack_uid": "abc123",
                "storage_bucket_markers": markers,
            },
        )
        assert tf["bucket_markers"] == {"raw": "9f1c"}
        assert "storage_bucket_markers" in self.cloud.config_keys()

    def test_write_tfvars_delegates_to_executor(self, tmp_path):
        # The GCP column routes through the existing executor logic, so a foundation
        # deploy still produces the project_id + state_bucket_name tfvars it always did.
        tf = self.cloud.write_tfvars(tmp_path, "foundation", {"gcp_project_id": "proj-x", "gcp_region": "us-central1"})
        assert tf["project_id"] == "proj-x"
        assert tf["state_bucket_name"] == "bioaf-tfstate-proj-x"

    def test_postprocess_config_fills_bootstrap_target(self):
        cfg = self.cloud.postprocess_config(
            {"gcp_credential_source": "vm_default", "gcp_service_account_email": "sa@x.iam"}
        )
        assert cfg["gcp_bootstrap_sa_email"] == "sa@x.iam"

    def test_is_configured_reads_gcp_flag(self):
        # Behavior-preserving: the same predicate the executor used inline.
        assert self.cloud.is_configured({"gcp_credentials_configured": "true"}) is True
        assert self.cloud.is_configured({"gcp_credentials_configured": "false"}) is False
        assert self.cloud.is_configured({}) is False

    def test_not_configured_message_mentions_gcp(self):
        assert "GCP" in self.cloud.not_configured_message()

    def test_lock_target_is_the_gcs_default_workspace_lock(self):
        config = {"gcp_project_id": "proj-1", "terraform_state_bucket": "proj-1-tfstate"}
        target = self.cloud.lock_target(config, "compute")
        assert "-backend-config=prefix=compute" in self.cloud.backend_init_args(config, "compute", False)
        assert target.bucket == "proj-1-tfstate"
        assert target.state_key == "compute/default.tfstate"
        assert target.lock_key == "compute/default.tflock"
        # Terraform's GCS lock records the lock object's own URL as its path.
        assert target.payload_path == "gs://proj-1-tfstate/compute/default.tflock"
        assert (target.provider, target.scope, target.workspace) == ("gcp", "proj-1", "default")

    def test_lock_target_needs_a_recorded_state_bucket_and_project(self):
        with pytest.raises(LockTargetUnavailable):
            self.cloud.lock_target({"gcp_project_id": "proj-1"}, "compute")
        with pytest.raises(LockTargetUnavailable):
            self.cloud.lock_target({"terraform_state_bucket": "b"}, "compute")


@pytest.mark.parametrize("cloud", [AwsTerraformCloud(), GcpTerraformCloud()], ids=["aws", "gcp"])
@pytest.mark.parametrize("module", ["", None, "../storage", "storage/x", "Storage", "a b", "x" * 101])
def test_a_lock_target_refuses_a_module_name_that_is_not_one_module(cloud, module):
    config = {
        "aws_account_id": "123456789012",
        "gcp_project_id": "proj-1",
        "terraform_state_bucket": "state-bucket",
    }
    with pytest.raises(LockTargetUnavailable):
        cloud.lock_target(config, module)


def test_the_disk_settings_are_read_back_with_the_other_pool_settings():
    """`config_keys` is what the Components page reads. A key missing here is a control the page
    cannot render even once the API and terraform both support it."""
    from app.services.terraform_cloud import GcpTerraformCloud

    keys = GcpTerraformCloud().config_keys()
    assert "k8s_pipeline_disk_size_gb" in keys
    assert "k8s_pipeline_disk_type" in keys
