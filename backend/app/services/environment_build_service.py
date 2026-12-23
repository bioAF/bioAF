"""Environment build service.

Generalizes NotebookImageService to build container images from
environment version definitions (Dockerfile or conda YAML).
Uses Cloud Build REST APIs with google-auth credentials.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import io
import logging
import tarfile
import time
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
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
from app.services.image_build_platform import resolve_image_credentials, resolve_image_platform
from app.services.notebook_image_service import (
    _get_credentials,  # noqa: F401  (re-exported; test_image_build_credentials pins the one implementation)
    _read_config,
)
from app.services.work_node_images import vm_image_submission

logger = logging.getLogger("bioaf.environment_build")

# The GCE work-node template requires the googlecompute plugin release recorded in docker/image-inputs.json; the
# GCP image-build adapter (app/adapters/image_build/gcp.py) runs the pinned Packer image and checks the plugin.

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

variable "conda_env_name" {
  type    = string
  default = "bioaf"
}

source "googlecompute" "work_node" {
  project_id   = var.project_id
  zone         = var.zone
  machine_type = "e2-standard-4"
  # The builder VM names its role, so Work Node inventory excludes exactly it (nothing else).
  labels = {
    bioaf-managed = "true"
    bioaf-role    = "image-builder"
  }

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

  # Ship environment.yml from this attempt's own build archive (step 11): the builder reads no
  # object another submission could replace, then create the conda env.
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


# GCE image names: lowercase letter first, then up to 62 of [-a-z0-9], not ending in a hyphen. AMI names
# allow more, so the GCE rule is the one shared name rule.
_VM_IMAGE_NAME_MAX = 63
_VM_ATTEMPT_SUFFIX = 12


def vm_image_name(env_name: str, version_number: int, build_number: int, attempt_id: str) -> str:
    """The image one Work Node build submission produces: readable, then the submission's own suffix.

    ``bioaf-worknode-<env>-v<version>-<build>-<attempt>``. The attempt suffix makes every submission's
    image distinct, retries of one build included, so no build can replace or be mistaken for another's.
    The readable part is shortened to fit; it never decides uniqueness.
    """
    import re

    if not (len(attempt_id) == 32 and all(c in "0123456789abcdef" for c in attempt_id)):
        raise ValueError("A build attempt ID is a 32-character lowercase hex string")
    tail = f"-v{version_number}-{build_number}-{attempt_id[:_VM_ATTEMPT_SUFFIX]}"
    readable = re.sub(r"[^a-z0-9-]+", "-", _safe_image_name(env_name)).strip("-") or "env"
    head = "bioaf-worknode-"
    room = _VM_IMAGE_NAME_MAX - len(head) - len(tail)
    readable = readable[:room].rstrip("-") or "env"
    return f"{head}{readable}{tail}"


def _gce_image_uri(project_id: str, image_name: str) -> str:
    """The GCE image's project-relative URI (the representation ``image_uri`` readers expect)."""
    return f"projects/{project_id}/global/images/{image_name}"


# Template for wrapping a conda environment.yml in a Dockerfile (pipeline Environments).
#
# ``{storage_runtime_layer}`` is the storage adapter's ``pipeline_runtime_layer()``: the backend's CLI,
# installed at the OS layer outside the user's conda environment, so the Job's EXIT trap can save
# /outputs/ to the results bucket whatever the user's environment contains. Without that CLI the
# trap's copy command fails: the wrapper prints its copy diagnostic and the run fails (exit 1 when the
# command itself succeeded), with nothing saved.
CONDA_DOCKERFILE_TEMPLATE = """\
FROM continuumio/miniconda3:26.7.1-1@sha256:eca594d684f495c1a02beff33a9fab53aec8c5830eaf431bb149912dc6c9e4c1

{storage_runtime_layer}
COPY environment.yml /tmp/environment.yml
RUN conda env create -f /tmp/environment.yml && \\
    conda clean -afy

# Activate the conda environment by default
SHELL ["conda", "run", "-n", "{env_name}", "/bin/bash", "-c"]
ENV PATH /opt/conda/envs/{env_name}/bin:$PATH

WORKDIR /home
"""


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


def _safe_image_name(env_name: str) -> str:
    """Sanitize an environment name for use as an image / repository name.

    Lowercase, spaces and underscores to hyphens. Valid as both an Artifact
    Registry image name (GCP) and an ECR repository name (AWS).
    """
    return env_name.lower().replace(" ", "-").replace("_", "-")


# Docker refuses a repository path (the image reference without its registry host and tag) over this.
_REPOSITORY_PATH_MAX = 255


def _environment_image_name(organization_id: int, environment_id: int, env_name: str) -> str:
    """An Environment's image name before the registry's own namespace: owner IDs, then the readable name."""
    for value in (organization_id, environment_id):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"Image name owner IDs must be non-negative integers, got {value!r}")
    return f"org{organization_id}-env{environment_id}-{_safe_image_name(env_name)}"


def _repository_path(image_uri: str) -> str:
    """``host/path:tag`` -> ``path``."""
    return image_uri.rsplit(":", 1)[0].split("/", 1)[1]


def _environment_image(registry, config: dict, organization_id: int, environment_id: int, env_name: str, tag: str):
    """The registry image name and URI for an Environment build, within Docker's path limit.

    The owner IDs make the name unique, so when the readable part would push the repository path
    past the limit it is shortened; it never decides uniqueness. Returns ``(image_name, image_uri)``.
    """
    readable = _environment_image_name(organization_id, environment_id, env_name)
    owner = f"org{organization_id}-env{environment_id}"
    while True:
        name = registry.environment_image_name(readable)
        uri = registry.image_uri(config, name, tag)
        overflow = len(_repository_path(uri)) - _REPOSITORY_PATH_MAX
        if overflow <= 0:
            return name, uri
        if len(readable) <= len(owner):
            raise ValidationError("The image registry path is too long for any Environment image name.")
        readable = readable[: max(len(readable) - overflow, len(owner))].rstrip("-._") or owner


async def _defer_completion(session: AsyncSession, version: EnvironmentVersion) -> None:
    """The build's completion event, deferred in the same transaction as its ready state: the per-build
    commit publishes both together, so an interrupted poll never leaves a ready build without its event."""
    env = (
        await session.execute(select(Environment).where(Environment.id == version.environment_id))
    ).scalar_one_or_none()
    if env is None:
        return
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


async def _is_work_node_environment(session: AsyncSession, environment_id: int) -> bool:
    env_type = await session.scalar(select(Environment.environment_type).where(Environment.id == environment_id))
    return env_type == "work_node"


async def _record_legacy_submission(
    session: AsyncSession, version: EnvironmentVersion, build_id: str, record: dict
) -> bool:
    import json

    from sqlalchemy import text

    result = await session.execute(
        text(
            "UPDATE environment_versions SET vm_image = CAST(:record AS jsonb) "
            "WHERE id = :id AND status = 'building' AND build_id = :build "
            "AND (vm_image IS NULL OR vm_image = 'null'::jsonb)"
        ),
        {"record": json.dumps(record), "id": version.id, "build": build_id},
    )
    return bool(result.rowcount)


async def _legacy_vm_image_record(session: AsyncSession, version: EnvironmentVersion, build_id: str) -> dict:
    """The submission record a pre-upgrade Work Node build would have had: its image name (from the version's
    image reference) in the current deployment, under this build ID."""
    from app.services import work_node_images as images

    platform = await resolve_image_platform(session)
    scope = images.deployment_scope(platform)
    name = (version.image_uri or "").rstrip("/").rsplit("/", 1)[-1]
    return images.vm_image_submission(
        platform.cloud_provider,
        attempt_id=f"legacy-{build_id}",
        image_name=name,
        build_id=build_id,
        location=scope["location"],
        region=scope["region"],
    )


async def _is_notebook_environment(session: AsyncSession, environment_id: int) -> bool:
    env_type = await session.scalar(select(Environment.environment_type).where(Environment.id == environment_id))
    return env_type == "notebook"


def _image_tag(version_number: int, build_number: int = 1, attempt_id: str | None = None) -> str:
    """The tag of an environment image: ``v<version>.<build>``, then the build attempt's ID.

    Every submission pushes its own tag, so no build, concurrent, retried or from before an upgrade,
    can replace another build's image.
    """
    tag = f"v{version_number}.{build_number}"
    return f"{tag}-{attempt_id}" if attempt_id else tag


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
    definition_content: str,
    env_name: str,
    environment_type: str = "pipeline",
    storage_runtime_layer: str | None = None,
) -> tuple[str, str]:
    """Generate a Dockerfile from a conda environment.yml.

    Notebook environments use the notebook runtime contract; pipelines keep the generic builder, with
    ``storage_runtime_layer`` (default: the selected storage adapter's ``pipeline_runtime_layer()``).
    Returns (dockerfile_content, environment_yml_content).
    """
    import yaml

    from app.services import notebook_runtime

    # Parse to extract the conda env name
    data = yaml.safe_load(definition_content)
    conda_env_name = data.get("name", "base") if data else "base"

    if environment_type != "notebook":
        if storage_runtime_layer is None:
            from app.adapters.registry import get_storage_adapter

            storage_runtime_layer = get_storage_adapter().pipeline_runtime_layer()
        dockerfile = CONDA_DOCKERFILE_TEMPLATE.format(
            env_name=conda_env_name, storage_runtime_layer=storage_runtime_layer
        )
        return dockerfile, definition_content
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


@dataclass(frozen=True)
class BuildContextAttempt:
    """One submission of an Environment Version's container build, and the archive it alone reads.

    Every attempt gets its own object, keyed by the verified Organization, Environment and Environment
    Version, the ``v<version>.<build>`` tag and a server-generated attempt ID. Names are not part of the
    key: two Environments can normalize to the same name, and a retried failed version keeps its build
    number. The builder fetches the archive after submission, so a later upload must never replace it.
    """

    organization_id: int
    environment_id: int
    version_id: int
    version_number: int
    build_number: int
    attempt_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def object_path(self) -> str:
        for value in (
            self.organization_id,
            self.environment_id,
            self.version_id,
            self.version_number,
            self.build_number,
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"Build context key parts must be non-negative integers, got {value!r}")
        if not (len(self.attempt_id) == 32 and all(c in "0123456789abcdef" for c in self.attempt_id)):
            raise ValueError("A build attempt ID is a 32-character lowercase hex string")
        return (
            f"builds/environments/{self.organization_id}/{self.environment_id}/{self.version_id}/"
            f"v{self.version_number}.{self.build_number}/{self.attempt_id}/source.tar.gz"
        )


async def _upload_version_build_context(
    session: AsyncSession,
    working_bucket: str,
    version: EnvironmentVersion,
    env_name: str,
    environment_type: str = "pipeline",
    *,
    attempt: BuildContextAttempt,
) -> str:
    """Create a tar.gz with the build context and upload it to the attempt's own object.

    Returns the bucket-relative object path. Raises if the upload is refused or unconfirmed; the
    caller then submits nothing. An object a lost reply may have written is left in place.
    """
    from app.adapters.registry import get_storage_adapter

    from app.services.notebook_runtime import add_check_script

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        # The notebook capability check (plan 03.5B), used by notebook images and harmless elsewhere.
        add_check_script(tar)
        if version.definition_format == "conda":
            dockerfile_content, env_yml = _build_conda_dockerfile(
                version.definition_content,
                env_name,
                environment_type,
                storage_runtime_layer=get_storage_adapter().pipeline_runtime_layer(),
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
    object_path = attempt.object_path()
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


def vm_build_context_path(attempt: BuildContextAttempt) -> str:
    """The bucket-relative object of one Work Node build submission's archive."""
    return attempt.object_path().replace("/source.tar.gz", "/work_node_image.tar.gz")


async def _upload_vm_build_context(
    working_bucket: str,
    version: EnvironmentVersion,
    *,
    attempt: BuildContextAttempt,
    template: str,
) -> str:
    """Publish this submission's archive (``work_node.pkr.hcl`` + ``environment.yml``) create-only.

    The key is the attempt's own (``BuildContextAttempt``), so no other submission, retry or rebuild
    can replace the bytes this build reads, and an occupied key is refused rather than overwritten.
    Admitted like any background write. Returns the bucket-relative object path.
    """
    from app.adapters.registry import get_storage_adapter
    from app.services.storage_write_admission import background_write

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in (
            ("work_node.pkr.hcl", template),
            ("environment.yml", version.definition_content),
        ):
            data = content.encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))

    object_path = vm_build_context_path(attempt)
    adapter = get_storage_adapter()
    context_uri = adapter.build_uri(working_bucket, object_path)
    async with background_write("environment build context"):
        await adapter.write_bytes_create_only(context_uri, buf.getvalue(), content_type="application/gzip")
    logger.info("Uploaded Work Node image build context to %s", context_uri)
    return object_path


async def _still_current(
    session: AsyncSession, version: EnvironmentVersion, build_id: str | None, *, attempt_id: str | None = None
) -> bool:
    """Whether ``build_id`` (and, for a Work Node image, ``attempt_id``) is still the version's build, re-read
    from the database under a row lock, never from the loaded row.

    A provider result describes one build. It is applied only while the version is still building
    that build: a result for a build the version no longer records is stale and changes nothing
    (no status, no audit entry, no completion event and so no cascade). Two unresolved submissions both
    have no build ID, so a Work Node image result also names its attempt.
    """
    current = (
        await session.execute(
            select(EnvironmentVersion.status, EnvironmentVersion.build_id, EnvironmentVersion.vm_image)
            .where(EnvironmentVersion.id == version.id)
            # A locked row is a build being started: leave it to the next poll instead of waiting.
            .with_for_update(skip_locked=True)
        )
    ).one_or_none()
    if current is None:
        return False
    recorded_attempt = (current.vm_image or {}).get("attempt_id") if isinstance(current.vm_image, dict) else None
    if attempt_id is not None and recorded_attempt != attempt_id:
        logger.warning(
            "Ignoring the result of attempt %s for environment version %d: the version now records attempt %s",
            attempt_id,
            version.id,
            recorded_attempt,
        )
        return False
    if current.status != "building" or current.build_id != build_id:
        logger.warning(
            "Ignoring the result of build %s for environment version %d: the version now records %s (%s)",
            build_id,
            version.id,
            current.build_id if current else None,
            current.status if current else "deleted",
        )
        return False
    return True


# PostgreSQL lock_not_available, raised by SELECT ... FOR UPDATE NOWAIT on a locked row.
_LOCK_NOT_AVAILABLE = "55P03"


def _require_build_id(build_id: str | None, version: EnvironmentVersion) -> None:
    """Refuse to record a build that has no ID: with nothing to poll, "building" would be permanent.

    The provider may still have started something; the attempt is logged before submission for
    reconciliation, and the version stays as it was so it can be built again.
    """
    if not build_id:
        raise RuntimeError(f"The image builder returned no build ID for environment version {version.id}")


async def _release_unpollable(session: AsyncSession, version: EnvironmentVersion) -> bool:
    """Mark a version that is building with no build ID failed, re-checked under a row lock."""
    current = (
        await session.execute(
            select(EnvironmentVersion.status, EnvironmentVersion.build_id)
            .where(EnvironmentVersion.id == version.id)
            .with_for_update(skip_locked=True)
        )
    ).one_or_none()
    if current is None or current.status != "building" or current.build_id:
        return False
    version.status = "failed"
    logger.error("Environment version %d was building with no build ID; marked failed so it can be retried", version.id)
    await log_action(
        session,
        user_id=None,
        entity_type="environment_version",
        entity_id=version.id,
        action="build_failed",
        details={"build_id": None, "version_number": version.version_number, "reason": "build_id_missing"},
    )
    return True


async def _refuse_out_of_scope(session: AsyncSession, version: EnvironmentVersion, submission: dict, build_id) -> bool:
    """A submission reserved in another deployment than the current one is never made ready here: whatever
    an image of its name is in this deployment, it is not that build's. Failed, so it can be built again."""
    from app.services import work_node_images as images

    if not await _still_current(session, version, build_id, attempt_id=submission.get("attempt_id")):
        return False
    version.vm_image = images.rejected_record(submission, "deployment_changed")
    version.status = "failed"
    logger.error("Work Node image build for version %d belongs to another deployment; failed", version.id)
    await log_action(
        session,
        user_id=None,
        entity_type="environment_version",
        entity_id=version.id,
        action="build_failed",
        details={"build_id": build_id, "version_number": version.version_number, "reason": "deployment_changed"},
    )
    return True


async def _reconcile_submission(session: AsyncSession, version: EnvironmentVersion) -> bool:
    """Settle a submission whose reply was lost (``vm_image`` ``submitting``, no build ID). True when changed.

    Its image name belongs to this attempt alone, so a verified, owned image under it is this build's:
    the version is ready. No image yet: still waiting while a build of the attempt could still finish
    (``SUBMISSION_WINDOW``), failed after. An unusable image fails it as a finished build's would.
    """
    from app.platform.work_node_journal import parse_time
    from app.services import work_node_images as images

    submission = dict(version.vm_image or {})
    platform = await resolve_image_platform(session)
    if images.scope_mismatch(submission, images.deployment_scope(platform)):
        return await _refuse_out_of_scope(session, version, submission, None)
    credentials = await resolve_image_credentials(session, platform)
    found = await asyncio.to_thread(
        get_image_build_provider().inspect_vm_image, credentials, platform.config, submission["image_name"]
    )
    verdict = images.judge(found)
    if not await _still_current(session, version, None, attempt_id=submission.get("attempt_id")):
        return False
    submitted = parse_time(submission.get("submitted_at"))
    expired = submitted is None or datetime.now(timezone.utc) >= submitted + images.SUBMISSION_WINDOW
    if verdict.outcome == "verified" and verdict.facts is not None:
        version.vm_image = images.verified_record(submission, verdict.facts)
        version.status = "ready"
        await log_action(
            session,
            user_id=None,
            entity_type="environment_version",
            entity_id=version.id,
            action="build_succeeded",
            details={
                "build_id": None,
                "version_number": version.version_number,
                "image_id": verdict.facts.image_id,
                "image_name": submission["image_name"],
            },
        )
        return True
    if verdict.outcome == "rejected" and verdict.reason != "image_missing":
        reason = verdict.reason or "image_unverifiable"
    elif expired:
        reason = "submission_unconfirmed"
    else:
        return False
    version.vm_image = images.rejected_record(submission, reason)
    version.status = "failed"
    logger.error("Work Node image build for version %d failed (%s)", version.id, reason)
    await log_action(
        session,
        user_id=None,
        entity_type="environment_version",
        entity_id=version.id,
        action="build_failed",
        details={"build_id": None, "version_number": version.version_number, "reason": reason},
    )
    return True


async def _settle_vm_image(session: AsyncSession, version: EnvironmentVersion, build_id: str) -> bool:
    """Apply a successful Work Node build's image verification. True when the row changed.

    Verified: ready, with the image's immutable ID recorded. Rejected (missing, ambiguous, foreign,
    public): failed, the evidence kept. Unreadable: read again, failed after ``MAX_INSPECTIONS``.
    Every write rechecks, under the row lock, that the version still records this build.
    """
    from app.services import work_node_images as images

    submission = dict(version.vm_image or {})
    if submission.get("build_id") != build_id or submission.get("state") != images.SUBMITTED:
        return False
    platform = await resolve_image_platform(session)
    if images.scope_mismatch(submission, images.deployment_scope(platform)):
        return await _refuse_out_of_scope(session, version, submission, build_id)
    credentials = await resolve_image_credentials(session, platform)
    found = await asyncio.to_thread(
        get_image_build_provider().inspect_vm_image, credentials, platform.config, submission["image_name"]
    )
    verdict = images.judge(found)
    if not await _still_current(session, version, build_id, attempt_id=submission.get("attempt_id")):
        return False
    if verdict.outcome == "unknown":
        submission["inspections"] = int(submission.get("inspections") or 0) + 1
        if submission["inspections"] < images.MAX_INSPECTIONS:
            version.vm_image = submission
            return True
        verdict = images.Verdict("rejected", reason="image_unverifiable")
    if verdict.outcome == "verified" and verdict.facts is not None:
        version.vm_image = images.verified_record(submission, verdict.facts)
        version.status = "ready"
        logger.info("Build %s produced verified image %s for version %d", build_id, verdict.facts.image_id, version.id)
        await log_action(
            session,
            user_id=None,
            entity_type="environment_version",
            entity_id=version.id,
            action="build_succeeded",
            details={
                "build_id": build_id,
                "version_number": version.version_number,
                "image_id": verdict.facts.image_id,
                "image_name": submission["image_name"],
            },
        )
        return True
    reason = verdict.reason or "image_unverifiable"
    version.vm_image = images.rejected_record(submission, reason)
    version.status = "failed"
    logger.error(
        "Build %s succeeded but its image cannot be used (%s); version %d failed", build_id, reason, version.id
    )
    await log_action(
        session,
        user_id=None,
        entity_type="environment_version",
        entity_id=version.id,
        action="build_failed",
        details={"build_id": build_id, "version_number": version.version_number, "reason": reason},
    )
    return True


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

        # Locked until the caller commits, so two requests to build the same version are admitted one
        # at a time. NOWAIT: a second request while the first is starting its build is refused at once
        # rather than held behind the first one's provider calls.
        try:
            ver_result = await session.execute(
                select(EnvironmentVersion)
                .where(
                    EnvironmentVersion.id == version_id,
                    EnvironmentVersion.environment_id == environment_id,
                )
                .with_for_update(nowait=True)
                .execution_options(populate_existing=True)
            )
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
                raise
            await session.rollback()
            raise StateError("A build of this version is already being started") from exc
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
        # The registry adds its own namespace (ECR: bioaf-env-, inside the CodeBuild role's bioaf-*
        # push scope; Artifact Registry: none). The name carries the Organization and Environment IDs
        # and the tag the build attempt's ID (owner decision and review, step 08), so no build can
        # replace another version's or another attempt's image. Published versions keep the image
        # URI recorded when they were built.

        # The attempt (and its ID) is fixed before anything is uploaded or submitted.
        attempt = BuildContextAttempt(
            organization_id=org_id,
            environment_id=env.id,
            version_id=version.id,
            version_number=version.version_number,
            build_number=version.build_number,
        )
        tag = _image_tag(version.version_number, version.build_number, attempt.attempt_id)
        image_name, image_uri = _environment_image(
            get_image_registry_provider(), platform.config, org_id, env.id, env.name, tag
        )

        # Ensure the destination repository exists (idempotent). GCP ignores the
        # name (shared AR repo); ECR creates the per-image repo.
        credentials = await resolve_image_credentials(session, platform)
        # The registry and builder clients are blocking SDK calls; they run off the event loop.
        await asyncio.to_thread(
            get_image_registry_provider().ensure_repository, credentials, platform.config, image_name
        )

        # Upload build context (cloud-neutral: build_uri + upload_file) to this attempt's own object,
        # keyed by the rows verified above.
        object_path = await _upload_version_build_context(
            session, working_bucket, version, env.name, env.environment_type, attempt=attempt
        )
        context_uri = get_storage_adapter().build_uri(working_bucket, object_path)

        # On GCP, fall back to the credentials' own SA when no explicit build SA is
        # configured (matches the pre-seam behavior). AWS has no build SA (the
        # CodeBuild project runs as its own Terraform-provisioned role).
        build_sa = platform.build_sa
        if platform.cloud_provider != "aws" and not build_sa:
            build_sa = getattr(credentials, "service_account_email", None)

        # Logged before submitting: if the provider's reply is lost, or this request's commit fails,
        # the build may still run, and this line is how an operator finds it in the provider's history.
        logger.info(
            "Submitting image build for environment version %d from %s to %s", version.id, context_uri, image_uri
        )
        build_id = await asyncio.to_thread(
            get_image_build_provider().submit_build,
            credentials,
            platform.config,
            context_object_uri=context_uri,
            image_uri=image_uri,
            build_sa=build_sa,
            timeout="7200s",
            idempotency_key=attempt.attempt_id,
        )

        # Update version record
        _require_build_id(build_id, version)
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
                "build_context": context_uri,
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
        """Build a Work Node VM image via Packer (ADR-043) through the ImageBuild seam, one flow on both clouds.

        GCP builds a GCE image (Cloud Build), AWS an EC2 AMI (CodeBuild); the BAL owns the builder and its
        identity. Every submission gets its own attempt: its own create-only archive (template and
        definition), its own image name and, where the builder deduplicates, its own idempotency key. The
        submission is recorded in ``vm_image``; only the poller's verification of the owned image it
        produced makes the version ready.
        """
        if version.definition_format != "conda":
            raise ValidationError("Work node environments only support conda definition format")

        platform = await resolve_image_platform(session)
        if platform.cloud_provider == "aws":
            platform.require_target()
            platform.require_build_service()
        else:
            if not platform.config.get("project_id"):
                raise ValidationError("GCP project not configured")
            if not platform.config.get("region"):
                raise ValidationError("GCP region not configured")

        working_bucket = await _read_config(session, "working_bucket_name")
        if not working_bucket or working_bucket == "null":
            raise ValidationError("Working bucket not configured")

        conda_env_name = _parse_work_node_conda_name(version.definition_content)

        attempt = BuildContextAttempt(
            organization_id=org_id,
            environment_id=env.id,
            version_id=version.id,
            version_number=version.version_number,
            build_number=version.build_number,
        )
        image_name = vm_image_name(env.name, version.version_number, version.build_number, attempt.attempt_id)

        from app.adapters.registry import get_storage_adapter

        template = PACKER_VM_TEMPLATE_AWS if platform.cloud_provider == "aws" else PACKER_VM_TEMPLATE
        build_vars = {"conda_env_name": conda_env_name}
        if platform.cloud_provider == "aws":
            build_vars.update(
                region=platform.config["region"],
                image_name=image_name,
                installation_id=installation_id(platform.config.get("account_id"), platform.config["region"]) or "",
            )
            image_uri = image_name  # the AMI name, as readers have always seen it
        else:
            image_uri = _gce_image_uri(platform.config["project_id"], image_name)

        # The attempt is recorded and committed before the build is sent: if the reply is lost the build may
        # still run, and the poller reconciles it from the image its attempt alone can produce (its name).
        from app.adapters.image_build.base import ImageBuildRefused
        from app.services import work_node_images as images

        location = platform.config.get("project_id") or platform.config.get("account_id") or ""
        reserved = vm_image_submission(
            platform.cloud_provider,
            attempt_id=attempt.attempt_id,
            image_name=image_name,
            build_id=None,
            location=location,
            region=platform.config.get("region") or "",
        )
        version.status = "building"
        # A new build proves (or not) again; nothing is claimed while it runs (plan 03.5B).
        version.notebook_capability = None
        version.build_id = None
        version.image_uri = image_uri
        version.vm_image = reserved
        await session.commit()  # the row lock is released here: no upload or provider call runs under it
        try:
            object_path = await _upload_vm_build_context(working_bucket, version, attempt=attempt, template=template)
        except Exception:
            # Nothing was sent: the attempt fails at once (only while it is still the version's).
            if await _still_current(session, version, None, attempt_id=attempt.attempt_id):
                version.status = "failed"
                version.vm_image = images.rejected_record(reserved, "context_upload_failed")
            await session.commit()
            raise
        version_id = version.id  # never read from the row after a rollback expired it
        context_uri = get_storage_adapter().build_uri(working_bucket, object_path)
        try:
            credentials = await resolve_image_credentials(session, platform)
        except Exception:
            # Nothing was sent: settled as failed at once (only while this attempt is still the version's).
            if await _still_current(session, version, None, attempt_id=attempt.attempt_id):
                version.status = "failed"
                version.vm_image = images.rejected_record(reserved, "credentials_unavailable")
            await session.commit()
            raise
        build_sa = (
            None
            if platform.cloud_provider == "aws"
            else platform.build_sa or getattr(credentials, "service_account_email", None)
        )
        # Re-proved immediately before dispatch: a newer attempt that replaced this one while it uploaded is
        # never joined by a second build.
        if not await _still_current(session, version, None, attempt_id=attempt.attempt_id):
            await session.rollback()
            logger.warning("Work Node image build for version %d was superseded before it was sent", version_id)
            from app.exceptions import ConflictError

            raise ConflictError("A newer build of this environment version started meanwhile; nothing was sent.")
        await session.commit()  # the check's lock is not held across the provider call
        logger.info(
            "Submitting Work Node image build for environment version %d attempt %s from %s as %s",
            version.id,
            attempt.attempt_id,
            context_uri,
            image_name,
        )
        try:
            build_id = await asyncio.to_thread(
                get_image_build_provider().submit_vm_image_build,
                credentials,
                platform.config,
                context_object_uri=context_uri,
                image_name=image_name,
                build_vars=build_vars,
                timeout="3600s",
                build_sa=build_sa,
                idempotency_key=attempt.attempt_id,
            )
            _require_build_id(build_id, version)
        except ImageBuildRefused:
            # Nothing started: the version can be built again at once (only while this attempt is current).
            if await _still_current(session, version, None, attempt_id=attempt.attempt_id):
                version.status = "failed"
                version.vm_image = images.rejected_record(reserved, "submission_refused")
            await session.commit()
            raise
        except Exception:
            # The outcome is unknown: the reserved attempt stays for the poller to reconcile.
            logger.warning("Work Node image build for version %d: submission outcome unknown", version.id)
            await session.commit()
            raise

        # The reply is recorded only while this attempt is still the version's (a newer submission may have
        # replaced it while this one was in flight); otherwise it changes nothing.
        if not await _still_current(session, version, None, attempt_id=attempt.attempt_id):
            await session.rollback()
            logger.warning("Work Node image build %s for version %d was superseded; not recorded", build_id, version_id)
            return build_id
        version.build_id = build_id
        version.vm_image = {**reserved, "state": images.SUBMITTED, "build_id": build_id}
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
                "attempt_id": attempt.attempt_id,
            },
        )
        logger.info("Submitted Work Node image build %s for %s v%d", build_id, env.name, version.version_number)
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
        for index, version in enumerate(building_versions):
            if index:
                # Each build's recorded change is committed before the next build's provider read: no version
                # row stays locked across another build's remote wait.
                await session.commit()
            build_id = version.build_id
            if not build_id:
                if (version.vm_image or {}).get("state") == "submitting":
                    # A submission whose reply was lost: settled from the image only its attempt can produce.
                    if await _reconcile_submission(session, version):
                        changed += 1
                        if version.status == "ready":
                            await _defer_completion(session, version)
                    continue
                # Building with no build to poll (recorded before submissions required an ID): it can
                # never finish, and while it is building it cannot be retried. Release it as failed.
                if await _release_unpollable(session, version):
                    changed += 1
                continue

            status = await check_build_status(session, build_id)

            if (
                status == "SUCCESS"
                and not version.vm_image
                and await _is_work_node_environment(session, version.environment_id)
            ):
                # A Work Node build submitted before builds were recorded (an upgrade mid-build): it gets the
                # same artifact decision as every build, from the image its reference names in this deployment.
                # The record is written only onto this exact build with no record yet (one guarded statement),
                # never over a newer attempt; then the version is read again before anything else.
                legacy = await _legacy_vm_image_record(session, version, build_id)
                if not await _record_legacy_submission(session, version, build_id, legacy):
                    continue
                # Committed before the provider is inspected: no row lock is held across that wait, and the
                # settlement below revalidates the build against the row as it then stands.
                await session.commit()
                await session.refresh(version)
            if status == "SUCCESS" and version.vm_image:
                # A Work Node build: ready only with its verified, owned image (step 11).
                if await _settle_vm_image(session, version, build_id):
                    changed += 1
                    if version.status == "ready":
                        await _defer_completion(session, version)
                continue
            if status == "SUCCESS":
                if await _is_notebook_environment(session, version.environment_id):
                    from app.services.notebook_image_service import MAX_EVIDENCE_ATTEMPTS, check_build_result
                    from app.services.notebook_runtime import capability_from_build

                    result = await check_build_result(session, build_id)
                    if not await _still_current(session, version, build_id):
                        continue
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
                if not await _still_current(session, version, build_id):
                    continue
                version.status = "ready"
                changed += 1
                await _defer_completion(session, version)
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
                if not await _still_current(session, version, build_id):
                    continue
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
