"""Environment build service.

Generalizes NotebookImageService to build container images from
environment version definitions (Dockerfile or conda YAML).
Uses Cloud Build REST APIs with google-auth credentials.
"""

from __future__ import annotations

import io
import json
import logging
import tarfile
import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.image_build import get_image_build_provider
from app.adapters.image_registry import get_image_registry_provider
from app.exceptions import NotFoundError, StateError, ValidationError
from app.platform.aws_installation import installation_id
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.services.audit_service import log_action
from app.services.post_commit_events import defer_event
from app.services.event_types import ENVIRONMENT_BUILD_COMPLETED
from app.adapters.image_build.gcp import authorized_request as _authorized_request
from app.platform.cloud_provider import get_cloud_provider
from app.services.image_build_platform import resolve_image_credentials, resolve_image_platform
from app.services.notebook_image_service import (
    _get_credentials,
    _read_config,
)

logger = logging.getLogger("bioaf.environment_build")

# The Packer Cloud Build step and the googlecompute plugin, pinned and recorded in docker/image-inputs.json
# (plan 05.5). The image's /bin/packer is the signed release binary; packer init installs the plugin into the
# workspace and its recorded binary hash is checked before packer build.
PACKER_IMAGE = "hashicorp/packer:1.16.3@sha256:c121d98042d4a720a8028cf077aeb66f22cffaa2db26bcfaf17050ae39d859c0"
GOOGLECOMPUTE_PLUGIN_BINARY = "packer-plugin-googlecompute_v1.2.9_x5.0_linux_amd64"
GOOGLECOMPUTE_PLUGIN_SHA256 = "7b4fe9c8ec6ba311f838b1fe22a81cba467bfe0fa7305daee584a54ccc5f4c82"
_PACKER_PLUGIN_DIR = "/workspace/.packer-plugins"
_PACKER_PLUGIN_ENV = [f"PACKER_PLUGIN_PATH={_PACKER_PLUGIN_DIR}"]

# Packer template for building GCE VM images with conda environments (ADR-043).
# Stored as a string constant; written to the build context at build time.
PACKER_VM_TEMPLATE = """\
packer {
  required_plugins {
    googlecompute = {
      version = "= 1.2.9"
      source  = "github.com/hashicorp/googlecompute"
    }
  }
}

variable "project_id" {
  type = string
}

variable "zone" {
  type = string
}

variable "image_name" {
  type = string
}

variable "environment_yml_gcs" {
  type = string
}

variable "conda_env_name" {
  type    = string
  default = "bioaf"
}

source "googlecompute" "work_node" {
  project_id   = var.project_id
  zone         = var.zone
  machine_type = "e2-standard-4"

  # Ubuntu 26.04 (OpenSSH 10.x, hybrid ML-KEM key exchange by default), the same family the installer resolves
  # for application hosts (installer/host_os_policy.sh). Older images and running nodes are unchanged.
  source_image_family = "ubuntu-2604-lts-amd64"
  source_image_project_id = ["ubuntu-os-cloud"]

  image_name        = var.image_name
  image_description = "bioAF work node environment"
  image_family      = "bioaf-worknode"
  image_labels = {
    bioaf-managed  = "true"
    bioaf-base-os  = "ubuntu-2604"
  }

  # The build VM is transient (Packer creates it, runs the provisioner,
  # destroys it). Use pd-standard so the 50 GB does not consume the
  # regional SSD_TOTAL_GB quota -- which is already under pressure from
  # the GKE pool nodes' pd-balanced boot disks (those count toward
  # SSD_TOTAL_GB too). The image artifact uploaded to GCE Image Service
  # is unaffected and still works for pd-ssd work-node boot disks at
  # launch time. See documentation/to-resolve.md for the quota story.
  disk_size = 50
  disk_type = "pd-standard"

  ssh_username = "packer"
}

build {
  sources = ["source.googlecompute.work_node"]

  # System packages
  provisioner "shell" {
    inline = [
      "sudo add-apt-repository -y universe",
      "sudo apt-get update",
      "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y openssh-server git tmux htop curl fail2ban",
      "sudo systemctl enable ssh",
      # Password login is not set here: each launch installs an account-scoped policy (plan 03B).
    ]
  }

  # Install gcsfuse
  provisioner "shell" {
    inline = [
      # apt-key is gone from Ubuntu 26.04: the repository is trusted only through its own keyring.
      "export GCSFUSE_REPO=gcsfuse-$(lsb_release -c -s)",
      "sudo curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg -o /usr/share/keyrings/cloud.google.asc",
      "echo \\"deb [signed-by=/usr/share/keyrings/cloud.google.asc] https://packages.cloud.google.com/apt $GCSFUSE_REPO main\\" | sudo tee /etc/apt/sources.list.d/gcsfuse.list",
      "sudo apt-get update && sudo apt-get install -y gcsfuse",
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

  # Download environment.yml from the bucket and create conda env. The download
  # command is filled in by the storage adapter (cloud-selected CLI) at build time.
  provisioner "shell" {
    inline = [
      "export PATH=/opt/conda/bin:$PATH",
      "__DOWNLOAD_ENV_YML__",
      "conda env create -f /tmp/environment.yml",
      "conda clean -afy",
      "rm /tmp/environment.yml",
    ]
  }

  # Install bioaf heartbeat agent
  provisioner "shell" {
    inline = [
      "sudo mkdir -p /etc/bioaf",
      "sudo mkdir -p /outputs /scratch",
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


# Packer template for building EC2 AMIs with conda environments (AWS analog of
# PACKER_VM_TEMPLATE; the work-node VM image on AWS, cleanup item 8b). Differences
# from the GCE template that are faithful per-cloud mechanics, not regressions:
#   - amazon-ebs source (vs googlecompute); region var (vs project/zone).
#   - The builder launches in the account's default VPC (no compute dependency).
#   - environment.yml is shipped to the builder via a Packer ``file`` provisioner
#     (from the CodeBuild workspace), so the builder needs NO S3/IAM access.
#   - awscli + S3 output sync replace the GCS staging tooling (the runtime sync
#     runs from the work-node startup script in the EC2 launch provider, 8b-launch).
#   - force_deregister/force_delete_snapshot so a rebuild can reuse the AMI name. The build role
#     may remove only images and snapshots tagged as this installation's at CreateImage (plan 04B).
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

  # A rebuild reuses the deterministic AMI name, so deregister the prior one. Only an image this
  # installation tagged at creation (run_tags reach CreateImage) can be removed.
  force_deregister      = true
  force_delete_snapshot = true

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
      "export PATH=/opt/conda/bin:$PATH",
      "conda env create -f /tmp/environment.yml",
      "conda clean -afy",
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


def _get_vm_image_name(env_name: str, version_number: int, build_number: int) -> str:
    """Construct GCE image name for a work node environment."""
    safe_name = env_name.lower().replace(" ", "-").replace("_", "-")
    return f"bioaf-worknode-{safe_name}-v{version_number}-{build_number}"


def _get_vm_image_uri(project_id: str, env_name: str, version_number: int, build_number: int) -> str:
    """Construct GCE image self-link URI."""
    name = _get_vm_image_name(env_name, version_number, build_number)
    return f"projects/{project_id}/global/images/{name}"


# Template for wrapping a conda environment.yml in a Dockerfile.
#
# The cloud SDK / CLI is installed at the OS layer (parallel to how GCE work-node
# base images already carry it) so the pipeline entrypoint trap can sync
# /outputs/ to the results bucket without depending on whatever the user puts in
# their conda env. Without the CLI in the container, the output-sync trap (which
# shells out to the storage adapter's copy command) silently no-ops.
CONDA_DOCKERFILE_TEMPLATE = """\
FROM continuumio/miniconda3:26.7.1-1@sha256:eca594d684f495c1a02beff33a9fab53aec8c5830eaf431bb149912dc6c9e4c1

RUN apt-get update && \\
    apt-get install -y --no-install-recommends curl gnupg ca-certificates apt-transport-https && \\
    curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg \\
      | gpg --dearmor -o /usr/share/keyrings/cloud.google.gpg && \\
    echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" \\
      > /etc/apt/sources.list.d/google-cloud-sdk.list && \\
    apt-get update && \\
    apt-get install -y --no-install-recommends google-cloud-cli && \\
    apt-get clean && rm -rf /var/lib/apt/lists/*

COPY environment.yml /tmp/environment.yml
RUN conda env create -f /tmp/environment.yml && \\
    conda clean -afy

# Activate the conda environment by default
SHELL ["conda", "run", "-n", "{env_name}", "/bin/bash", "-c"]
ENV PATH /opt/conda/envs/{env_name}/bin:$PATH

WORKDIR /home
"""


def _work_node_build_zone(region: str) -> str:
    """A zone of ``region`` for the Packer build VM; the image itself is regional.

    Chosen from the region's real zones (not every region has the same suffixes: us-east1 has b, c, d), avoiding
    -a, which is often capacity-constrained, when the region has other zones.
    """
    import random

    from app.gcp_zones import zones_for_region

    zones = zones_for_region(region)
    preferred = [zone for zone in zones if not zone.endswith("-a")] or zones
    return random.choice(preferred)


def _parse_work_node_conda_name(content: str) -> str:
    """Parse a work-node conda definition and return its env name.

    Raises a clear ValidationError when the content is not valid conda YAML (e.g.
    a Dockerfile pasted into a work-node environment), instead of letting the raw
    YAML parser error surface as "Build failed to start: expected '<document
    start>' ...". Work-node images are built from this via Packer ``conda env
    create``, so a Dockerfile cannot be used here.
    """
    import yaml

    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        first_line = str(exc).splitlines()[0] if str(exc) else "invalid YAML"
        raise ValidationError(
            "Work node environment definition must be a valid conda environment.yml "
            f"(not a Dockerfile). Edit the environment definition and rebuild. "
            f"YAML parse error: {first_line}"
        ) from exc
    # A Dockerfile can also fold into a YAML scalar/string (no parse error); reject
    # anything that is not a conda environment mapping.
    if not isinstance(data, dict) or not ({"dependencies", "name", "channels"} & set(data)):
        raise ValidationError(
            "Work node environment definition must be a valid conda environment.yml "
            "(not a Dockerfile). Edit the environment definition and rebuild."
        )
    return data.get("name", "bioaf")


def _render_packer_vm_template(adapter, env_yml_uri: str) -> str:
    """The GCE work-node Packer template with its environment.yml download filled in.

    The download is the storage adapter's copy command with the URI as one quoted literal, built
    here rather than from ``${var.environment_yml_gcs}``: Packer substitutes a variable into the
    shell line as raw text, so an environment name reached the shell unquoted. The command is then
    escaped as an HCL string (quotes, backslashes, and the ``${``/``%{`` template sequences).
    """
    command = adapter.cli_copy_in(env_yml_uri, "/tmp/environment.yml")
    hcl = json.dumps(command)[1:-1].replace("${", "$${").replace("%{", "%%{")
    return PACKER_VM_TEMPLATE.replace("__DOWNLOAD_ENV_YML__", hcl)


def _safe_image_name(env_name: str) -> str:
    """Sanitize an environment name for use as an image / repository name.

    Lowercase, spaces and underscores to hyphens. Valid as both an Artifact
    Registry image name (GCP) and an ECR repository name (AWS).
    """
    return env_name.lower().replace(" ", "-").replace("_", "-")


async def _is_notebook_environment(session: AsyncSession, environment_id: int) -> bool:
    env_type = await session.scalar(select(Environment.environment_type).where(Environment.id == environment_id))
    return env_type == "notebook"


def _image_tag(version_number: int, build_number: int = 1) -> str:
    """The ``v<version>.<build>`` tag used for an environment image."""
    return f"v{version_number}.{build_number}"


# Notebook environments (plan 03.5B): the shared notebook base and runtime contract, so a notebook
# EnvironmentVersion and the built-in scientific image are held to the same proof.
NOTEBOOK_CONDA_DOCKERFILE_TEMPLATE = """\
FROM {base_image}

USER root
COPY environment.yml /tmp/environment.yml
RUN mamba env create -f /tmp/environment.yml && \\
    mamba clean -afy && \\
    fix-permissions /opt/conda/envs/{env_name}

ENV PATH=/opt/conda/envs/{env_name}/bin:$PATH
"""


def _build_conda_dockerfile(
    definition_content: str, env_name: str, environment_type: str = "pipeline"
) -> tuple[str, str]:
    """Generate a Dockerfile from a conda environment.yml.

    Notebook environments use the notebook runtime contract; pipelines keep the generic builder.
    Returns (dockerfile_content, environment_yml_content).
    """
    import yaml

    from app.services import notebook_runtime

    # Parse to extract the conda env name
    data = yaml.safe_load(definition_content)
    conda_env_name = data.get("name", "base") if data else "base"

    if environment_type != "notebook":
        return CONDA_DOCKERFILE_TEMPLATE.format(env_name=conda_env_name), definition_content
    has_r = notebook_runtime.conda_has_r(definition_content)
    prefix = f"/opt/conda/envs/{conda_env_name}"
    dockerfile = (
        NOTEBOOK_CONDA_DOCKERFILE_TEMPLATE.format(
            base_image=notebook_runtime.NOTEBOOK_BASE_IMAGE, env_name=conda_env_name
        )
        + notebook_runtime.runtime_layer(r_home=prefix if has_r else None)
        + notebook_runtime.check_step(require_rstudio=has_r)
    )
    return dockerfile, definition_content


async def _upload_version_build_context(
    session: AsyncSession,
    working_bucket: str,
    version: EnvironmentVersion,
    env_name: str,
    environment_type: str = "pipeline",
) -> str:
    """Create a tar.gz with the build context and upload to storage."""
    from app.adapters.registry import get_storage_adapter

    from app.services.notebook_runtime import add_check_script

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        # The notebook capability check (plan 03.5B), used by notebook images and harmless elsewhere.
        add_check_script(tar)
        if version.definition_format == "conda":
            dockerfile_content, env_yml = _build_conda_dockerfile(
                version.definition_content, env_name, environment_type
            )
            # Add Dockerfile
            df_bytes = dockerfile_content.encode()
            info = tarfile.TarInfo(name="Dockerfile")
            info.size = len(df_bytes)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(df_bytes))

            # Add environment.yml
            yml_bytes = env_yml.encode()
            info2 = tarfile.TarInfo(name="environment.yml")
            info2.size = len(yml_bytes)
            info2.mtime = int(time.time())
            tar.addfile(info2, io.BytesIO(yml_bytes))
        else:
            # Dockerfile format -- definition_content IS the Dockerfile. Substitute
            # the storage-pip-packages placeholder if present: a custom Dockerfile
            # based on the system notebook template carries __STORAGE_PIP_PACKAGES__,
            # which only the system image build (notebook_image_service._render_
            # dockerfile) fills in. Left verbatim it reaches `docker build` and fails
            # ("ERROR: Invalid requirement: '__STORAGE_PIP_PACKAGES__'"). Fill it with
            # the cloud-selected storage client libs, exactly as the system build does.
            dockerfile = version.definition_content
            if "__STORAGE_PIP_PACKAGES__" in dockerfile:
                dockerfile = dockerfile.replace(
                    "__STORAGE_PIP_PACKAGES__", get_storage_adapter().image_storage_pip_packages()
                )
            df_bytes = dockerfile.encode()
            info = tarfile.TarInfo(name="Dockerfile")
            info.size = len(df_bytes)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(df_bytes))

    buf.seek(0)
    safe_name = _safe_image_name(env_name)
    object_path = f"builds/{safe_name}/v{version.version_number}/source.tar.gz"
    adapter = get_storage_adapter()
    context_uri = adapter.build_uri(working_bucket, object_path)
    await upload_build_context(context_uri, buf)
    logger.info("Uploaded build context to %s", context_uri)

    return object_path


async def upload_build_context(context_uri: str, data) -> None:
    """Upload a build context, admitted like any background write: refused with
    StorageWritesPaused before anything is written while storage is being changed (11G)."""
    from app.adapters.registry import get_storage_adapter
    from app.services.storage_write_admission import background_write

    body = io.BytesIO(data) if isinstance(data, (bytes, bytearray)) else data
    async with background_write("environment build context"):
        await get_storage_adapter().upload_file(context_uri, body, content_type="application/gzip")


async def _upload_vm_build_context(
    working_bucket: str,
    version: EnvironmentVersion,
    env_name: str,
) -> str:
    """Create a tar.gz with the AWS Packer template + environment.yml and upload it.

    The CodeBuild Packer build pulls and extracts this context, then ``packer
    build`` ships ``environment.yml`` to the builder via a ``file`` provisioner.
    Returns the storage object path (bucket-relative).
    """
    from app.adapters.registry import get_storage_adapter

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in (
            ("work_node.pkr.hcl", PACKER_VM_TEMPLATE_AWS),
            ("environment.yml", version.definition_content),
        ):
            data = content.encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))

    buf.seek(0)
    safe_name = _safe_image_name(env_name)
    object_path = f"builds/{safe_name}/v{version.version_number}/work_node_ami.tar.gz"
    adapter = get_storage_adapter()
    context_uri = adapter.build_uri(working_bucket, object_path)
    await upload_build_context(context_uri, buf)
    logger.info("Uploaded AMI build context to %s", context_uri)

    return object_path


class EnvironmentBuildService:
    @staticmethod
    async def build_version(
        session: AsyncSession, org_id: int, user_id: int, environment_id: int, version_id: int
    ) -> str:
        """Submit a Cloud Build job for an environment version.

        Returns the Cloud Build ID.
        """
        # Load environment and version
        env_result = await session.execute(
            select(Environment).where(
                Environment.id == environment_id,
                Environment.organization_id == org_id,
            )
        )
        env = env_result.scalar_one_or_none()
        if not env:
            raise NotFoundError("Environment not found")

        ver_result = await session.execute(
            select(EnvironmentVersion).where(
                EnvironmentVersion.id == version_id,
                EnvironmentVersion.environment_id == environment_id,
            )
        )
        version = ver_result.scalar_one_or_none()
        if not version:
            raise NotFoundError("Version not found")

        if version.status not in ("draft", "failed"):
            raise StateError(f"Cannot build version in '{version.status}' status")

        # Route to the correct build pipeline based on environment type (ADR-043, ADR-045)
        # Notebooks and pipelines build Docker images via Cloud Build.
        # Work nodes build GCE VM images via Packer.
        if env.environment_type == "work_node":
            return await EnvironmentBuildService._build_vm_image(session, env, version, org_id, user_id, environment_id)

        return await EnvironmentBuildService._build_docker_image(session, env, version, org_id, user_id, environment_id)

    @staticmethod
    async def _build_docker_image(
        session: AsyncSession,
        env: Environment,
        version: EnvironmentVersion,
        org_id: int,
        user_id: int,
        environment_id: int,
    ) -> str:
        """Build a Docker container image (notebook / pipeline environments).

        Cloud-neutral: routes through the ImageRegistry + ImageBuild seams via
        ``resolve_image_platform`` (Cloud Build -> Artifact Registry on GCP;
        CodeBuild -> ECR on AWS), exactly like ``notebook_image_service``. GCP is
        byte-identical to the pre-seam path (same AR image URI, same Cloud Build
        body, same bootstrap-impersonation credentials).
        """
        from app.adapters.registry import get_storage_adapter

        platform = await resolve_image_platform(session)
        platform.require_target()
        platform.require_build_service()

        working_bucket = await _read_config(session, "working_bucket_name")
        if not working_bucket or working_bucket == "null":
            raise ValidationError("Working bucket not configured")

        # The per-environment image name + version.build tag. On AWS this is the
        # ECR repository (one repo per image); on GCP it is the image within the
        # shared Artifact Registry repo.
        #
        # AWS namespacing: the CodeBuild role's ECR push is scoped to bioaf-*
        # repositories (the system bioaf-scrna / bioaf-cellxgene images match; a
        # bare custom-env name like "default-notebook" does NOT, so the push 403s in
        # POST_BUILD). So env images live under the bioaf-env- namespace on AWS. GCP
        # uses a single shared Artifact Registry repo with no per-repo IAM scoping,
        # so it keeps the bare name (byte-identical to the pre-seam path).
        safe_name = _safe_image_name(env.name)
        image_name = f"bioaf-env-{safe_name}" if platform.cloud_provider == "aws" else safe_name
        tag = _image_tag(version.version_number, version.build_number)

        # Ensure the destination repository exists (idempotent). GCP ignores the
        # name (shared AR repo); ECR creates the per-image repo.
        credentials = await resolve_image_credentials(session, platform)
        get_image_registry_provider().ensure_repository(credentials, platform.config, image_name)

        # Upload build context (cloud-neutral: build_uri + upload_file)
        object_path = await _upload_version_build_context(
            session, working_bucket, version, env.name, env.environment_type
        )
        context_uri = get_storage_adapter().build_uri(working_bucket, object_path)

        image_uri = get_image_registry_provider().image_uri(platform.config, image_name, tag)

        # On GCP, fall back to the credentials' own SA when no explicit build SA is
        # configured (matches the pre-seam behavior). AWS has no build SA (the
        # CodeBuild project runs as its own Terraform-provisioned role).
        build_sa = platform.build_sa
        if platform.cloud_provider != "aws" and not build_sa:
            build_sa = getattr(credentials, "service_account_email", None)

        build_id = get_image_build_provider().submit_build(
            credentials,
            platform.config,
            context_object_uri=context_uri,
            image_uri=image_uri,
            build_sa=build_sa,
            timeout="7200s",
        )

        # Update version record
        version.status = "building"
        # A new build proves (or not) again; nothing is claimed while it runs (plan 03.5B).
        version.notebook_capability = None
        version.build_id = build_id
        version.image_uri = image_uri
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="environment_version",
            entity_id=version.id,
            action="build",
            details={
                "environment_id": environment_id,
                "version_number": version.version_number,
                "build_id": build_id,
            },
        )

        logger.info(
            "Submitted Cloud Build %s for %s v%d",
            build_id,
            env.name,
            version.version_number,
        )
        return build_id

    @staticmethod
    async def _build_vm_image(
        session: AsyncSession,
        env: Environment,
        version: EnvironmentVersion,
        org_id: int,
        user_id: int,
        environment_id: int,
    ) -> str:
        """Build a work-node VM image via Packer (ADR-043).

        GCP builds a GCE image via Cloud Build (unchanged, byte-identical below).
        AWS builds an EC2 AMI via CodeBuild (cleanup item 8b); the single
        ``cloud_provider`` branch delegates to ``_build_vm_image_aws`` so the GCP
        path stays exactly as it was.
        """
        if await get_cloud_provider(session) == "aws":
            return await EnvironmentBuildService._build_vm_image_aws(
                session, env, version, org_id, user_id, environment_id
            )

        if version.definition_format != "conda":
            raise ValidationError("Work node environments only support conda definition format")

        project_id = await _read_config(session, "gcp_project_id")
        region = await _read_config(session, "gcp_region")
        working_bucket = await _read_config(session, "working_bucket_name")

        if not project_id or project_id == "null":
            raise ValidationError("GCP project not configured")
        if not region or region == "null":
            raise ValidationError("GCP region not configured")
        if not working_bucket or working_bucket == "null":
            raise ValidationError("Working bucket not configured")

        build_zone = _work_node_build_zone(region)

        # Extract conda env name from the YAML
        conda_env_name = _parse_work_node_conda_name(version.definition_content)

        # Upload environment.yml + Packer template to storage
        from app.adapters.registry import get_storage_adapter

        credentials = await _get_credentials(session)
        adapter = get_storage_adapter()

        safe_name = env.name.lower().replace(" ", "-").replace("_", "-")
        env_yml_path = f"builds/{safe_name}/v{version.version_number}/environment.yml"
        env_yml_gcs = adapter.build_uri(working_bucket, env_yml_path)
        # Packer template, filling the cloud-selected download command from the storage adapter
        # (the build VM has the cloud CLI installed). Both are admitted like any background write.
        packer_path = f"builds/{safe_name}/v{version.version_number}/work_node.pkr.hcl"
        packer_gcs = adapter.build_uri(working_bucket, packer_path)
        packer_template = _render_packer_vm_template(adapter, env_yml_gcs)
        from app.services.storage_write_admission import background_write

        async with background_write("environment definition"):
            await adapter.write_text(env_yml_gcs, version.definition_content, content_type="text/yaml")
            await adapter.write_text(packer_gcs, packer_template, content_type="text/plain")

        # Build image name and URI
        image_name = _get_vm_image_name(env.name, version.version_number, version.build_number)
        image_uri = _get_vm_image_uri(project_id, env.name, version.version_number, version.build_number)

        # Submit Cloud Build with Packer
        sa_email = await _read_config(session, "gcp_service_account_email")
        if not sa_email or sa_email == "null":
            sa_email = getattr(credentials, "service_account_email", None)

        build_url = f"https://cloudbuild.googleapis.com/v1/projects/{project_id}/builds"
        build_body: dict = {
            "steps": [
                # Stage the Packer template into the build workspace via the
                # cloud-selected object-copy step (the CLI builder lives in the adapter).
                adapter.cloud_build_copy_step(packer_gcs, "/workspace/work_node.pkr.hcl"),
                {
                    "name": PACKER_IMAGE,
                    "args": ["init", "/workspace/work_node.pkr.hcl"],
                    "env": _PACKER_PLUGIN_ENV,
                },
                # The plugin packer init installed is exactly the reviewed release binary.
                {
                    "name": PACKER_IMAGE,
                    "entrypoint": "sh",
                    "args": [
                        "-c",
                        f"echo '{GOOGLECOMPUTE_PLUGIN_SHA256}  {_PACKER_PLUGIN_DIR}/github.com/hashicorp/googlecompute/"
                        f"{GOOGLECOMPUTE_PLUGIN_BINARY}' | sha256sum -c -",
                    ],
                    "env": _PACKER_PLUGIN_ENV,
                },
                {
                    "name": PACKER_IMAGE,
                    "env": _PACKER_PLUGIN_ENV,
                    "args": [
                        "build",
                        f"-var=project_id={project_id}",
                        f"-var=zone={build_zone}",
                        f"-var=image_name={image_name}",
                        f"-var=environment_yml_gcs={env_yml_gcs}",
                        f"-var=conda_env_name={conda_env_name}",
                        "/workspace/work_node.pkr.hcl",
                    ],
                },
            ],
            "options": {"machineType": "E2_HIGHCPU_8"},
            "timeout": "3600s",
        }
        if sa_email and sa_email != "null":
            build_body["serviceAccount"] = f"projects/{project_id}/serviceAccounts/{sa_email}"
            build_body["options"]["defaultLogsBucketBehavior"] = "REGIONAL_USER_OWNED_BUCKET"

        result = _authorized_request(credentials, "POST", build_url, build_body)
        build_id = result.get("metadata", {}).get("build", {}).get("id", "")

        # Update version record
        version.status = "building"
        # A new build proves (or not) again; nothing is claimed while it runs (plan 03.5B).
        version.notebook_capability = None
        version.build_id = build_id
        version.image_uri = image_uri
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="environment_version",
            entity_id=version.id,
            action="build_vm_image",
            details={
                "environment_id": environment_id,
                "version_number": version.version_number,
                "build_id": build_id,
                "image_name": image_name,
            },
        )

        logger.info(
            "Submitted Packer VM build %s for %s v%d",
            build_id,
            env.name,
            version.version_number,
        )
        return build_id

    @staticmethod
    async def _build_vm_image_aws(
        session: AsyncSession,
        env: Environment,
        version: EnvironmentVersion,
        org_id: int,
        user_id: int,
        environment_id: int,
    ) -> str:
        """Build an EC2 AMI via CodeBuild + Packer (work node environments on AWS).

        The AWS analog of the GCE-image build: routes the Packer build through the
        ImageBuild seam's ``submit_vm_image_build`` (CodeBuild StartBuild of a
        ``amazon-ebs`` template). The work-node ``image_uri`` is the deterministic
        AMI *name* (the EC2 launch provider resolves name -> AMI id at launch),
        mirroring how the GCP path stores a deterministic image self-link.
        """
        if version.definition_format != "conda":
            raise ValidationError("Work node environments only support conda definition format")

        platform = await resolve_image_platform(session)
        platform.require_target()
        platform.require_build_service()

        working_bucket = await _read_config(session, "working_bucket_name")
        if not working_bucket or working_bucket == "null":
            raise ValidationError("Working bucket not configured")

        conda_env_name = _parse_work_node_conda_name(version.definition_content)

        # Deterministic AMI name (same naming as the GCE image); the launch
        # provider resolves it to an AMI id via a name filter at launch time.
        image_name = _get_vm_image_name(env.name, version.version_number, version.build_number)

        # Upload the build context (Packer template + environment.yml) as a tar.gz.
        from app.adapters.registry import get_storage_adapter

        adapter = get_storage_adapter()
        object_path = await _upload_vm_build_context(working_bucket, version, env.name)
        context_uri = adapter.build_uri(working_bucket, object_path)

        credentials = await resolve_image_credentials(session, platform)  # None on AWS (ambient creds)
        build_id = get_image_build_provider().submit_vm_image_build(
            credentials,
            platform.config,
            context_object_uri=context_uri,
            image_name=image_name,
            build_vars={
                "region": platform.config["region"],
                "image_name": image_name,
                "conda_env_name": conda_env_name,
                "installation_id": installation_id(platform.config.get("account_id"), platform.config["region"]) or "",
            },
            timeout="3600s",
        )

        version.status = "building"
        # A new build proves (or not) again; nothing is claimed while it runs (plan 03.5B).
        version.notebook_capability = None
        version.build_id = build_id
        version.image_uri = image_name
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="environment_version",
            entity_id=version.id,
            action="build_vm_image",
            details={
                "environment_id": environment_id,
                "version_number": version.version_number,
                "build_id": build_id,
                "image_name": image_name,
            },
        )

        logger.info(
            "Submitted CodeBuild AMI build %s for %s v%d",
            build_id,
            env.name,
            version.version_number,
        )
        return build_id

    @staticmethod
    async def poll_in_progress_builds(session: AsyncSession) -> int:
        """Poll all in-progress environment builds and update statuses.

        Returns the number of builds changed: a new status, or a recorded attempt to read a successful
        build's unreadable result (the polling job commits only when this is nonzero).
        """
        from app.services.notebook_image_service import check_build_status

        result = await session.execute(select(EnvironmentVersion).where(EnvironmentVersion.status == "building"))
        building_versions = list(result.scalars().all())

        if not building_versions:
            return 0

        # No-op until the cloud's image target is configured (GCP project+region;
        # AWS account+region). Cloud-neutral gate, matching the notebook/cellxgene
        # image pollers; on GCP this is satisfied exactly when an install is
        # deployed, so behavior is preserved.
        platform = await resolve_image_platform(session)
        if not platform.has_target:
            return 0

        changed = 0
        completed_versions: list[EnvironmentVersion] = []
        for version in building_versions:
            if not version.build_id:
                continue

            status = await check_build_status(session, version.build_id)

            if status == "SUCCESS":
                if await _is_notebook_environment(session, version.environment_id):
                    from app.services.notebook_image_service import MAX_EVIDENCE_ATTEMPTS, check_build_result
                    from app.services.notebook_runtime import capability_from_build

                    result = await check_build_result(session, version.build_id)
                    if result.status == "UNKNOWN":
                        # Unreadable (transient), not "no evidence": stay building and read it again,
                        # going ahead unverified only after the last attempt.
                        attempts = int((version.notebook_capability or {}).get("evidence_attempts", 0)) + 1
                        if attempts < MAX_EVIDENCE_ATTEMPTS:
                            version.notebook_capability = {"evidence_attempts": attempts}
                            # A change to persist: the polling job commits only when one is reported.
                            changed += 1
                            continue
                    # Record what the build's own evidence proved, bound to its digest (plan 03.5B).
                    version.notebook_capability = capability_from_build(
                        version.definition_format,
                        version.definition_content,
                        result,
                        image_uri=version.image_uri or "",
                        build_id=version.build_id,
                    )
                version.status = "ready"
                changed += 1
                completed_versions.append(version)
                logger.info(
                    "Build %s succeeded for environment version %d",
                    version.build_id,
                    version.id,
                )
                await log_action(
                    session,
                    user_id=None,
                    entity_type="environment_version",
                    entity_id=version.id,
                    action="build_succeeded",
                    details={
                        "build_id": version.build_id,
                        "version_number": version.version_number,
                    },
                )
            elif status in ("FAILURE", "CANCELLED", "TIMEOUT"):
                version.status = "failed"
                changed += 1
                logger.error(
                    "Build %s failed (%s) for environment version %d",
                    version.build_id,
                    status,
                    version.id,
                )
                await log_action(
                    session,
                    user_id=None,
                    entity_type="environment_version",
                    entity_id=version.id,
                    action="build_failed",
                    details={
                        "build_id": version.build_id,
                        "version_number": version.version_number,
                        "cloud_build_status": status,
                    },
                )

        if changed:
            await session.flush()

        for version in completed_versions:
            env_result = await session.execute(select(Environment).where(Environment.id == version.environment_id))
            env = env_result.scalar_one_or_none()
            if env is None:
                continue
            defer_event(
                session,
                ENVIRONMENT_BUILD_COMPLETED,
                {
                    "environment_id": env.id,
                    "environment_version_id": version.id,
                    "environment_type": env.environment_type,
                    "organization_id": env.organization_id,
                },
            )

        return changed

    @staticmethod
    async def get_build_logs_url(session: AsyncSession, build_id: str) -> str | None:
        """Get the cloud build-logs console URL for a build (cloud-aware).

        GCP returns the Cloud Build console link (byte-identical to before); AWS
        returns the CodeBuild console deep-link for the build. Resolves the cloud
        from ``resolve_image_platform`` so the API layer no longer reads
        ``gcp_project_id`` directly.
        """
        if not build_id:
            return None
        platform = await resolve_image_platform(session)
        if platform.cloud_provider == "aws":
            region = platform.config.get("region", "")
            return f"https://{region}.console.aws.amazon.com/codesuite/codebuild/builds/{build_id}?region={region}"
        project_id = platform.config.get("project_id", "")
        return f"https://console.cloud.google.com/cloud-build/builds/{build_id}?project={project_id}"
