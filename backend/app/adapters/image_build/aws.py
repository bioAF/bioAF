"""CodeBuild realization of the ImageBuild seam (Stage 6e).

The AWS sibling of ``GcpCloudBuildProvider``. The two clouds differ in one
structural way the seam hides: Cloud Build is serverless (you POST a build with
an inline source + steps), whereas CodeBuild needs a pre-provisioned *project*
(created by the ``image_build`` Terraform module, along with its IAM service
role). ``submit_build`` therefore ``StartBuild``s that project rather than
creating infrastructure.

Build-context handling: the project is created with source type ``NO_SOURCE``,
so CodeBuild does not try to fetch/unzip the context (its S3 source only accepts
ZIP/JAR, but the service layer produces a ``tar.gz`` for both clouds). Instead
the inline ``buildspecOverride`` pulls the ``tar.gz`` from S3 itself, extracts
it, ``docker build``s, and pushes to ECR. That keeps the cloud-blind service's
build-context format identical on GCP and AWS.

Status mapping: CodeBuild's native IN_PROGRESS/SUCCEEDED/FAILED/FAULT/STOPPED/
TIMED_OUT is mapped onto the neutral QUEUED/WORKING/SUCCESS/FAILURE/CANCELLED/
TIMEOUT contract so the service layer never branches on a cloud status string.

boto3 lives behind this adapter boundary; the VM authenticates ambiently through
its instance profile (no GCP-style credentials object is threaded), and the build
itself runs as the CodeBuild project's own service role (so ``build_sa`` is
unused on AWS).
"""

from __future__ import annotations

import logging
from typing import Any

from app.adapters.image_build.base import (
    PlatformSpec,
    VmImageFacts,
    CAPABILITY_FILE,
    MAX_EVIDENCE_BYTES,
    BuildResult,
    ImageBuildProvider,
    decode_evidence,
)

logger = logging.getLogger("bioaf.image_build")

# CodeBuild native build status -> neutral BUILD_STATUSES contract.
_STATUS_MAP = {
    "IN_PROGRESS": "WORKING",
    "SUCCEEDED": "SUCCESS",
    "FAILED": "FAILURE",
    "FAULT": "FAILURE",
    "STOPPED": "CANCELLED",
    "TIMED_OUT": "TIMEOUT",
}

# Heavier compute for long builds (the R/Bioconductor notebook image; ~2h).
# CodeBuild timeouts are minute-granular, so the service's "<n>s" maps to minutes.
_HEAVY_BUILD_MINUTES = 90

# The inline buildspec the NO_SOURCE project runs. It fetches the build context
# (a tar.gz the service uploaded to S3), extracts it, logs in to ECR, builds the
# Dockerfile, and pushes the image. $CONTEXT_URI / $IMAGE_URI come from the
# per-build environment overrides; $AWS_DEFAULT_REGION drives the ECR login host.
_BUILDSPEC = f"""\
version: 0.2
env:
  exported-variables:
    - IMAGE_DIGEST
    - NOTEBOOK_CAPABILITY
phases:
  pre_build:
    commands:
      - aws s3 cp "$CONTEXT_URI" /tmp/context.tar.gz
      - mkdir -p /tmp/context && tar xzf /tmp/context.tar.gz -C /tmp/context
      - REGISTRY="$(echo "$IMAGE_URI" | cut -d/ -f1)"
      - aws ecr get-login-password --region "$AWS_DEFAULT_REGION" | docker login --username AWS --password-stdin "$REGISTRY"
  build:
    commands:
      # linux/amd64 is the only acceptance architecture (docker/image-inputs.json).
      - docker build --platform linux/amd64 -t "$IMAGE_URI" -f /tmp/context/Dockerfile /tmp/context
  post_build:
    commands:
      - docker push "$IMAGE_URI"
      # Evidence: the pushed digest and the notebook runtime check's result read out of the image
      # just built (empty for an image without it), returned as exported variables.
      - IMAGE_DIGEST="$(docker inspect --format='{{{{index .RepoDigests 0}}}}' "$IMAGE_URI" | sed 's/.*@//')"
      - NOTEBOOK_CAPABILITY="$(docker run --rm --entrypoint cat "$IMAGE_URI" {CAPABILITY_FILE} 2>/dev/null | head -c {MAX_EVIDENCE_BYTES} | base64 | tr -d '\\n' || true)"
"""


# The inline buildspec for a Packer AMI build (work-node environments). Unlike the
# container buildspec it does not docker-build / push to ECR; it pulls the build
# context (a tar.gz with the Packer template + environment.yml the service uploaded
# to S3), installs Packer, and runs ``packer build``. The amazon-ebs source creates
# the AMI; Packer reads its input variables from the ``PKR_VAR_*`` env overrides the
# provider sets per-build. The Packer builder instance launches in the account's
# default VPC (no compute dependency) and needs no IAM (the environment.yml is
# shipped to it via a Packer ``file`` provisioner, not pulled from S3 on the box).
_PACKER_VERSION = "1.16.3"
# Recorded in docker/image-inputs.json; checked before the archive is extracted.
_PACKER_SHA256 = "9d625866a239583652e6ea210234abfd6416a27459cd482e5a03a845b9726d6c"
# The amazon plugin the template requires at exactly this version; packer init installs it into
# PACKER_PLUGIN_PATH and its recorded binary hash is checked before packer build runs.
_AMAZON_PLUGIN_BINARY = "packer-plugin-amazon_v1.8.4_x5.0_linux_amd64"
_AMAZON_PLUGIN_SHA256 = "f1661baff8d1d1d4ad0f775bb493599a010cf307dbd1aad816d61165662b207b"
_PACKER_BUILDSPEC = f"""\
version: 0.2
env:
  variables:
    PACKER_PLUGIN_PATH: /tmp/packer-plugins
phases:
  pre_build:
    commands:
      - aws s3 cp "$CONTEXT_URI" /tmp/context.tar.gz
      - mkdir -p /tmp/ctx && tar xzf /tmp/context.tar.gz -C /tmp/ctx
      - curl -fsSL -o /tmp/packer.zip "https://releases.hashicorp.com/packer/{_PACKER_VERSION}/packer_{_PACKER_VERSION}_linux_amd64.zip"
      - echo "{_PACKER_SHA256}  /tmp/packer.zip" | sha256sum -c -
      - unzip -o /tmp/packer.zip -d /usr/local/bin
      - packer version
  build:
    commands:
      - cd /tmp/ctx
      - packer init work_node.pkr.hcl
      - echo "{_AMAZON_PLUGIN_SHA256}  $PACKER_PLUGIN_PATH/github.com/hashicorp/amazon/{_AMAZON_PLUGIN_BINARY}" | sha256sum -c -
      - packer build work_node.pkr.hcl
"""


def _timeout_minutes(timeout: str) -> int:
    """Parse the service's ``"<seconds>s"`` timeout into CodeBuild minutes."""
    try:
        seconds = int(timeout.rstrip("s"))
    except (ValueError, AttributeError):
        return 60
    return max(1, (seconds + 59) // 60)


# Packer template for building EC2 AMIs with conda environments (AWS analog of
# PACKER_VM_TEMPLATE; the work-node VM image on AWS, cleanup item 8b). Differences
# from the GCE template that are faithful per-cloud mechanics, not regressions:
#   - amazon-ebs source (vs googlecompute); region var (vs project/zone).
#   - The builder launches in the account's default VPC (no compute dependency).
#   - environment.yml is shipped to the builder via a Packer ``file`` provisioner
#     (from the CodeBuild workspace), so the builder needs NO S3/IAM access.
#   - awscli + S3 output sync replace the GCS staging tooling (the runtime sync
#     runs from the work-node startup script in the EC2 launch provider, 8b-launch).
#   - Each submission names its own AMI, so the template never deregisters or deletes an image.
# Packer reads its inputs from PKR_VAR_* env vars the CodeBuild build sets.
PACKER_VM_TEMPLATE_AWS = """\
packer {
  required_plugins {
    amazon = {
      version = "= 1.8.4"
      source  = "github.com/hashicorp/amazon"
    }
  }
}

variable "region" {
  type = string
}

variable "image_name" {
  type = string
}

variable "conda_env_name" {
  type    = string
  default = "bioaf"
}

# This installation's ownership tag value (plan 04B): the build role may change and clean up only
# the builder instances and volumes that carry it (applied at launch).
variable "installation_id" {
  type = string
}

source "amazon-ebs" "work_node" {
  region        = var.region
  instance_type = "t3.large"

  source_ami_filter {
    filters = {
      # Canonical's Ubuntu 26.04 AMIs (OpenSSH 10.x, hybrid ML-KEM key exchange by default); the installer
      # resolves the same release for application hosts (installer/host_os_policy.sh).
      name                = "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-amd64-server-*"
      root-device-type    = "ebs"
      virtualization-type = "hvm"
    }
    owners      = ["099720109477"]
    most_recent = true
  }

  ssh_username    = "ubuntu"
  ami_name        = var.image_name

  # Every submission names its own AMI (step 11), so no build deregisters or deletes an existing
  # image or snapshot: earlier ready builds and running nodes keep theirs.

  # The pre-created builder group (image_build module), so Packer creates no security group.
  security_group_filter {
    filters = {
      "tag:bioaf:installation" = var.installation_id
      "group-name"             = "bioaf-packer-builder"
    }
  }

  run_tags = {
    "bioaf:installation" = var.installation_id
    bioaf-managed        = "true"
    # The builder instance names its role, so Work Node inventory excludes exactly it (nothing else).
    bioaf-role = "image-builder"
  }
  run_volume_tags = {
    "bioaf:installation" = var.installation_id
    bioaf-managed        = "true"
  }
  # The AMI and its snapshots are tagged after creation, so they never carry the ownership tag:
  # the build role may not add it to an existing image (plan 04B review).
  snapshot_tags = {
    bioaf-managed = "true"
  }
  # No ami_description: amazon-ebs writes it with ModifyImageAttribute, which the build role is
  # denied because the same call shares images. The description is a tag instead.

  # The build instance is transient (Packer creates it, provisions, destroys it).
  launch_block_device_mappings {
    device_name           = "/dev/sda1"
    volume_size           = 50
    volume_type           = "gp3"
    delete_on_termination = true
  }

  tags = {
    bioaf-managed = "true"
    Description   = "bioAF work node environment"
    "bioaf:base-os" = "ubuntu-26.04"
  }
}

build {
  sources = ["source.amazon-ebs.work_node"]

  # System packages
  provisioner "shell" {
    inline = [
      "sudo add-apt-repository -y universe",
      "sudo apt-get update",
      "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y openssh-server git tmux htop curl unzip fail2ban awscli",
      "sudo systemctl enable ssh",
      # Password login is not set here: each launch installs an account-scoped policy (plan 03B).
    ]
  }

  # Install miniforge (conda-forge only, no Anaconda TOS)
  provisioner "shell" {
    inline = [
      "wget -q https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-Linux-x86_64.sh -O /tmp/miniforge.sh",
      "sudo bash /tmp/miniforge.sh -b -p /opt/conda",
      "sudo chmod -R a+rx /opt/conda",
      "rm /tmp/miniforge.sh",
      "echo 'export PATH=/opt/conda/bin:$PATH' | sudo tee /etc/profile.d/conda.sh",
    ]
  }

  # Ship environment.yml from the build workspace (no S3 access on the builder),
  # then create the conda env.
  provisioner "file" {
    source      = "environment.yml"
    destination = "/tmp/environment.yml"
  }

  provisioner "shell" {
    inline = [
      # As root into the shared install (an unprivileged create falls back to the build user's own home, which no
      # node user can read), then readable by every user.
      "sudo env CONDA_ENVS_PATH=/opt/conda/envs /opt/conda/bin/conda env create -f /tmp/environment.yml",
      "sudo /opt/conda/bin/conda clean -afy",
      "sudo chmod -R a+rX /opt/conda/envs",
      "rm /tmp/environment.yml",
    ]
  }

  # bioaf directories
  provisioner "shell" {
    inline = [
      "sudo mkdir -p /etc/bioaf /outputs /scratch",
    ]
  }

  # Cleanup
  provisioner "shell" {
    inline = [
      "sudo apt-get clean",
      "sudo rm -rf /var/lib/apt/lists/*",
    ]
  }
}
"""


class CodeBuildImageBuildProvider(ImageBuildProvider):
    """AWS CodeBuild: StartBuild a NO_SOURCE project, poll, stop."""

    platform = PlatformSpec(
        keys=(
            ("aws_account_id", "account_id"),
            ("aws_region", "region"),
            ("aws_codebuild_project", "codebuild_project"),
        ),
        target=(("account_id", "AWS account not configured"), ("region", "AWS region not configured")),
        build_service_key="codebuild_project",  # CodeBuild needs its project from the image_build Terraform module
        build_sa_key=None,  # the build runs as the CodeBuild project's own service role
        ambient_credentials=True,  # boto3 authenticates through the instance profile
    )

    def _client(self, region: str):
        """Construct the boto3 CodeBuild client (lazy import; ambient creds)."""
        import boto3

        from botocore.config import Config

        # Bounded so no caller, or lock a caller holds, waits on an unresponsive endpoint.
        bounded = Config(connect_timeout=10, read_timeout=30, retries={"mode": "standard", "total_max_attempts": 3})
        return boto3.client("codebuild", region_name=region or None, config=bounded)

    def submit_build(
        self,
        credentials: Any,
        config: dict,
        *,
        context_object_uri: str,
        image_uri: str,
        build_sa: str | None,
        timeout: str,
        idempotency_key: str | None = None,
    ) -> str:
        region = config["region"]
        project = config["codebuild_project"]
        minutes = _timeout_minutes(timeout)
        # Heavy builds (the notebook image, 2h) need more than the default
        # SMALL compute to docker-build R/Bioconductor in time.
        compute = "BUILD_GENERAL1_LARGE" if minutes >= _HEAVY_BUILD_MINUTES else "BUILD_GENERAL1_MEDIUM"

        cb = self._client(region)
        # The SDK retries a StartBuild whose reply was lost; CodeBuild deduplicates calls carrying the
        # same idempotencyToken (5 minutes), so a retry returns this attempt's build, not a second one.
        token = {"idempotencyToken": idempotency_key} if idempotency_key else {}
        result = cb.start_build(
            **token,
            projectName=project,
            buildspecOverride=_BUILDSPEC,
            computeTypeOverride=compute,
            timeoutInMinutesOverride=minutes,
            environmentVariablesOverride=[
                {"name": "CONTEXT_URI", "value": context_object_uri, "type": "PLAINTEXT"},
                {"name": "IMAGE_URI", "value": image_uri, "type": "PLAINTEXT"},
                {"name": "AWS_DEFAULT_REGION", "value": region, "type": "PLAINTEXT"},
            ],
        )
        build_id = result.get("build", {}).get("id", "")
        logger.info("Started CodeBuild %s for image %s (compute %s)", build_id, image_uri, compute)
        return build_id

    def submit_vm_image_build(
        self,
        credentials: Any,
        config: dict,
        *,
        context_object_uri: str,
        image_name: str,
        build_vars: dict[str, str],
        timeout: str,
        build_sa: str | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        region = config["region"]
        project = config["codebuild_project"]
        minutes = _timeout_minutes(timeout)

        # Packer reads PKR_VAR_<name> from the environment, so each build var is
        # passed as a CodeBuild env override rather than a -var flag.
        env_overrides = [
            {"name": "CONTEXT_URI", "value": context_object_uri, "type": "PLAINTEXT"},
            {"name": "AWS_DEFAULT_REGION", "value": region, "type": "PLAINTEXT"},
        ]
        env_overrides += [{"name": f"PKR_VAR_{k}", "value": v, "type": "PLAINTEXT"} for k, v in build_vars.items()]

        cb = self._client(region)
        # A retried StartBuild after a lost reply returns this submission's build, not a second one.
        token = {"idempotencyToken": idempotency_key} if idempotency_key else {}
        from botocore.exceptions import ClientError

        from app.adapters.image_build.base import ImageBuildRefused

        try:
            result = cb.start_build(
                **token,
                projectName=project,
                buildspecOverride=_PACKER_BUILDSPEC,
                # Packer drives a separate builder EC2 instance, so the CodeBuild
                # container itself stays MEDIUM (it only runs the packer CLI).
                computeTypeOverride="BUILD_GENERAL1_MEDIUM",
                timeoutInMinutesOverride=minutes,
                environmentVariablesOverride=env_overrides,
            )
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
            code = exc.response.get("Error", {}).get("Code", "")
            if (
                400 <= status < 500
                and "Throttl" not in code
                and code not in ("RequestLimitExceeded", "TooManyRequests")
            ):
                raise ImageBuildRefused(f"CodeBuild refused the build ({code})") from exc
            raise
        build_id = result.get("build", {}).get("id", "")
        logger.info("Started CodeBuild Packer AMI build %s for image %s", build_id, image_name)
        return build_id

    def _ec2_client(self, region: str):
        """The bounded EC2 client used to read the AMIs a build produced (ambient creds)."""
        import boto3

        from botocore.config import Config

        bounded = Config(connect_timeout=10, read_timeout=30, retries={"mode": "standard", "total_max_attempts": 3})
        return boto3.client("ec2", region_name=region or None, config=bounded)

    @staticmethod
    def _facts(image: dict, account_id: str) -> VmImageFacts:
        return VmImageFacts(
            image_id=image.get("ImageId", ""),
            name=image.get("Name", ""),
            owned=bool(account_id) and image.get("OwnerId") == account_id,
            private=image.get("Public") is False,
            available=image.get("State") == "available",
        )

    def inspect_vm_image(self, credentials: Any, config: dict, image_name: str) -> list[VmImageFacts] | None:
        try:
            images = (
                self._ec2_client(config["region"])
                .describe_images(Owners=["self"], Filters=[{"Name": "name", "Values": [image_name]}])
                .get("Images", [])
            )
        except Exception as e:
            logger.warning("Could not read AMIs named %s: %s", image_name, type(e).__name__)
            return None
        return [self._facts(i, config.get("account_id") or "") for i in images]

    def inspect_vm_image_id(self, credentials: Any, config: dict, image_id: str) -> VmImageFacts | None:
        try:
            images = (
                self._ec2_client(config["region"])
                .describe_images(ImageIds=[image_id], Owners=["self"])
                .get("Images", [])
            )
        except Exception as e:
            logger.warning("Could not read AMI %s: %s", image_id, type(e).__name__)
            return None
        if len(images) != 1:
            return None
        return self._facts(images[0], config.get("account_id") or "")

    def check_build_status(self, credentials: Any, config: dict, build_id: str) -> str:
        try:
            cb = self._client(config["region"])
            builds = cb.batch_get_builds(ids=[build_id]).get("builds", [])
            if not builds:
                return "UNKNOWN"
            native = builds[0].get("buildStatus", "")
            return _STATUS_MAP.get(native, "UNKNOWN")
        except Exception as e:
            logger.error("Failed to check CodeBuild %s: %s", build_id, e)
            return "UNKNOWN"

    def build_result(self, credentials: Any, config: dict, build_id: str) -> BuildResult:
        try:
            builds = self._client(config["region"]).batch_get_builds(ids=[build_id]).get("builds", [])
        except Exception as e:
            logger.error("Failed to read CodeBuild %s: %s", build_id, e)
            return BuildResult("UNKNOWN", None, None)
        if not builds:
            return BuildResult("UNKNOWN", None, None)
        build = builds[0]
        exported = {v.get("name"): v.get("value") for v in build.get("exportedEnvironmentVariables") or []}
        status = _STATUS_MAP.get(build.get("buildStatus", ""), "UNKNOWN")
        return BuildResult(
            status, exported.get("IMAGE_DIGEST") or None, decode_evidence(exported.get("NOTEBOOK_CAPABILITY"))
        )

    def cancel_build(self, credentials: Any, config: dict, build_id: str) -> None:
        try:
            self._client(config["region"]).stop_build(id=build_id)
        except Exception as e:
            logger.warning("CodeBuild stop returned error (may already be done): %s", e)

    # -- Work Node VM image builds: this provider's own mechanics (the build service stays provider-blind) ----

    def vm_build_inputs(self, config: dict, *, image_name: str, conda_env_name: str) -> tuple[str, dict, str]:
        """(Packer template, build variables, the image's recorded URI: the AMI name) for one Work Node build."""
        from app.platform.aws_installation import installation_id

        variables = {
            "conda_env_name": conda_env_name,
            "region": config["region"],
            "image_name": image_name,
            "installation_id": installation_id(config.get("account_id"), config["region"]) or "",
        }
        return PACKER_VM_TEMPLATE_AWS, variables, image_name

    def build_identity(self, build_sa: str | None, credentials: Any) -> str | None:
        """CodeBuild runs as its project's own Terraform-provisioned role: no identity is passed."""
        return None

    def build_console_url(self, config: dict, build_id: str) -> str:
        region = config.get("region", "")
        return f"https://{region}.console.aws.amazon.com/codesuite/codebuild/builds/{build_id}?region={region}"
