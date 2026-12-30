"""ImageBuild provider seam (Stage 4e).

The backend-aware seam for the container-image build lifecycle: submit a build
from an uploaded build context, poll its status, and cancel it. The build status
is reported through a neutral enum so the service layer never branches on a
cloud-specific status string.

GCP (Cloud Build) submits a REST build with a ``storageSource`` context and a
docker build step, and reports Cloud Build's native QUEUED/WORKING/SUCCESS/...
status (which already is the neutral contract). AWS (CodeBuild, Stage 6e) calls
StartBuild / BatchGetBuilds and maps CodeBuild's IN_PROGRESS/SUCCEEDED/FAILED/...
onto the same enum, behind this interface.
"""

from __future__ import annotations

import base64
import binascii
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from app.platform.vm_image_policy import VmImageFacts


class ImageBuildRefused(Exception):
    """The builder answered that it started nothing (a client error it will not retry). Any other failure
    of a submission (a timeout, a lost reply, a server error) leaves its outcome unknown."""


# Neutral build-status contract. Cloud Build returns these verbatim; other
# backends map their native statuses onto this set. UNKNOWN is the off-contract
# fallback a provider returns when it cannot read the status.
QUEUED = "QUEUED"
WORKING = "WORKING"
SUCCESS = "SUCCESS"
FAILURE = "FAILURE"
CANCELLED = "CANCELLED"
TIMEOUT = "TIMEOUT"
UNKNOWN = "UNKNOWN"

BUILD_STATUSES = frozenset({QUEUED, WORKING, SUCCESS, FAILURE, CANCELLED, TIMEOUT})


# Where the notebook runtime check records its result inside the image (notebook_runtime.CAPABILITY_FILE).
CAPABILITY_FILE = "/etc/bioaf/notebook-capability.json"
# The most evidence a build may return (Cloud Build keeps the first 4 KB of a step's output).
MAX_EVIDENCE_BYTES = 4096

# The Work Node template's conda environment, built the same way on every cloud. Conda packages may run their own
# install scripts, so the template's packages install as a dedicated account with no sudo (never root, never the
# sudo-capable build user) into the shared install; the result is then root-owned and readable, but not writable,
# by every node user, and the account and its package cache are removed.
CONDA_BUILD_USER = "bioaf-conda-build"
_CONDA_BUILD_HOME = f"/var/tmp/{CONDA_BUILD_USER}"
CONDA_ENV_COMMANDS = (
    f"sudo useradd --system --create-home --home-dir {_CONDA_BUILD_HOME} --shell /usr/sbin/nologin {CONDA_BUILD_USER}",
    f"sudo install -d -o {CONDA_BUILD_USER} -g {CONDA_BUILD_USER} -m 0755 /opt/conda/envs",
    f"sudo install -o {CONDA_BUILD_USER} -g {CONDA_BUILD_USER} -m 0644 /tmp/environment.yml {_CONDA_BUILD_HOME}/environment.yml",
    # From /: sudo keeps the caller's working directory (the Packer user's home, 0750), which conda's worker
    # processes, running as the build account, could not enter.
    f"cd / && sudo -u {CONDA_BUILD_USER} -H env CONDA_ENVS_PATH=/opt/conda/envs CONDA_PKGS_DIRS={_CONDA_BUILD_HOME}/pkgs"
    f" /opt/conda/bin/conda env create -f {_CONDA_BUILD_HOME}/environment.yml",
    "sudo chown -R root:root /opt/conda/envs",
    "sudo chmod -R a+rX,go-w /opt/conda/envs",
    f"sudo userdel --remove {CONDA_BUILD_USER}",
    "rm /tmp/environment.yml",
)
CONDA_ENV_PROVISIONER = (
    '  provisioner "shell" {\n    inline = [\n'
    + "".join(f'      "{command}",\n' for command in CONDA_ENV_COMMANDS)
    + "    ]\n  }\n"
)


@dataclass(frozen=True)
class BuildResult:
    """A build's neutral status, the pushed image's digest, and the check result read out of that image.

    ``image_digest`` and ``evidence`` are None when the build did not produce them (a non-notebook
    image, a build submitted before bioAF collected evidence, or an unreadable result).
    """

    status: str
    image_digest: str | None
    evidence: dict | None


def decode_evidence(raw: str | None) -> dict | None:
    """The check result a build returned (base64 of the capability JSON), or None."""
    if not raw or len(raw) > 2 * MAX_EVIDENCE_BYTES:
        return None
    try:
        value = json.loads(base64.b64decode(raw, validate=True).decode())
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class PlatformSpec:
    """This build provider's platform facts, as data the provider-blind image services read: which
    platform_config keys hold its configuration, what its registry target requires, what its build service
    needs provisioned, which key names the identity a build runs as, and how it authenticates."""

    # platform_config key -> config key the provider reads.
    keys: tuple[tuple[str, str], ...]
    # The registry target: (config key, the message when it is missing), in order.
    target: tuple[tuple[str, str], ...]
    # The config key a provisioned build service needs (None: serverless, nothing to provision).
    build_service_key: str | None
    # The platform_config key naming the identity a build runs as (None: the build service's own role).
    build_sa_key: str | None
    # True: the provider authenticates ambiently (no credentials object is loaded).
    ambient_credentials: bool


class ImageBuildProvider(ABC):
    """Cloud-specific container-image build lifecycle (submit / status / cancel)."""

    @abstractmethod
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
        """Submit a build of ``image_uri`` from the build context at
        ``context_object_uri`` (a storage URI). ``build_sa`` is the identity the
        build runs as (or ``None``); ``timeout`` is the cloud's timeout string.
        ``idempotency_key`` identifies one submission attempt: a provider whose
        client retries a call (CodeBuild through the AWS SDK) passes it so a retry
        after a lost reply returns the build already started instead of starting
        another. Returns the backend build id.
        """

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
        """Submit a Packer build that produces a VM image (a GCE image / EC2 AMI).

        The build context (a Packer template + ``environment.yml``) is the tar.gz
        at ``context_object_uri`` (a storage URI). ``image_name`` is the
        deterministic output-image name Packer creates (the work-node launch
        provider resolves it). ``build_vars`` are the Packer input variables
        (passed as ``PKR_VAR_*`` or ``-var``); ``timeout`` is the cloud's timeout string; ``build_sa``
        is the identity the build runs as, where the backend has one. Where the builder VM runs is the
        backend's own choice. Returns the backend build id (polled via :meth:`check_build_status`).

        VM-image builds are distinct from container builds (:meth:`submit_build`):
        the artifact is a machine image, not a registry image. A backend that
        cannot build VM images raises. ``idempotency_key`` identifies the submission
        attempt where the builder deduplicates retried calls.
        """
        raise NotImplementedError("This image-build backend cannot build VM images")

    def inspect_vm_image(self, credentials: Any, config: dict, image_name: str) -> list[VmImageFacts] | None:
        """Every machine image under ``image_name`` in the installation's location, as neutral facts.

        An empty list: the provider confirms there is none. None: it could not answer (never "none").
        """
        raise NotImplementedError("This image-build backend cannot inspect VM images")

    def inspect_vm_image_id(self, credentials: Any, config: dict, image_id: str) -> VmImageFacts | None:
        """The image with this immutable ID, or None when it cannot be confirmed (absent or unreadable)."""
        raise NotImplementedError("This image-build backend cannot inspect VM images")

    @abstractmethod
    def vm_build_inputs(self, config: dict, *, image_name: str, conda_env_name: str) -> tuple[str, dict, str]:
        """This provider's Work Node image build: (Packer template, build variables, the image's recorded URI)."""

    @abstractmethod
    def build_identity(self, build_sa: str | None, credentials: Any) -> str | None:
        """The identity a build runs as (``build_sa`` is the configured one, possibly None)."""

    @abstractmethod
    def build_console_url(self, config: dict, build_id: str) -> str:
        """Where an operator follows build ``build_id`` in the provider's console."""

    @abstractmethod
    def check_build_status(self, credentials: Any, config: dict, build_id: str) -> str:
        """Return the neutral status for ``build_id`` (``UNKNOWN`` if unreadable)."""

    @abstractmethod
    def build_result(self, credentials: Any, config: dict, build_id: str) -> BuildResult:
        """The build's status with its image digest and check evidence (``UNKNOWN`` if unreadable)."""

    @abstractmethod
    def cancel_build(self, credentials: Any, config: dict, build_id: str) -> None:
        """Best-effort cancel of ``build_id``; swallow "already finished" errors."""
