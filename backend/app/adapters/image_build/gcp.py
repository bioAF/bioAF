"""Cloud Build realization of the ImageBuild seam (Stage 4e).

Holds the Cloud Build REST shaping relocated from notebook_image_service /
cellxgene_image_service so the service layer names no cloud. The module-level
``authorized_request`` (a GCP-authenticated REST call) is the shared primitive
the Artifact Registry provider and the still-GCP-coupled work-node image builds
re-use.
"""

from __future__ import annotations

import json
import logging
import shlex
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

_CLOUD_BUILD_API = "https://cloudbuild.googleapis.com/v1"
_COMPUTE_API = "https://compute.googleapis.com/compute/v1"
# The Cloud Build docker builder, pinned and recorded in docker/image-inputs.json.
DOCKER_BUILDER = "gcr.io/cloud-builders/docker@sha256:9204cf318cf3f461092572b5d92b0f9876cfcf681046352f8c086652836e3482"
_EVIDENCE_STEP = 1
# The Work Node (Packer) build: the pinned Packer image and the googlecompute plugin release it must install, both
# recorded in docker/image-inputs.json.
PACKER_IMAGE = "hashicorp/packer:1.16.3@sha256:c121d98042d4a720a8028cf077aeb66f22cffaa2db26bcfaf17050ae39d859c0"
GOOGLECOMPUTE_PLUGIN_BINARY = "packer-plugin-googlecompute_v1.2.9_x5.0_linux_amd64"
GOOGLECOMPUTE_PLUGIN_SHA256 = "7b4fe9c8ec6ba311f838b1fe22a81cba467bfe0fa7305daee584a54ccc5f4c82"
PACKER_PLUGIN_DIR = "/workspace/.packer-plugins"
PACKER_PLUGIN_ENV = [f"PACKER_PLUGIN_PATH={PACKER_PLUGIN_DIR}"]
_WORK_NODE_TEMPLATE = "/workspace/work_node.pkr.hcl"


def work_node_build_zone(region: str) -> str:
    """A zone of ``region`` for the Packer builder VM; the image itself is regional.

    Chosen from the region's real zones (not every region has the same suffixes: us-east1 has b, c, d), avoiding
    -a, which is often capacity-constrained, when the region has other zones.
    """
    import random

    from app.gcp_zones import zones_for_region

    zones = zones_for_region(region)
    preferred = [zone for zone in zones if not zone.endswith("-a")] or zones
    return random.choice(preferred)


# One Google REST call (Cloud Build, Artifact Registry): bounded so no caller, or lock a caller holds,
# waits on an unresponsive endpoint.
GCP_REQUEST_TIMEOUT_SECONDS = 30


def authorized_request(credentials: Any, method: str, url: str, body: dict | None = None) -> dict:
    """Make an authenticated HTTP request to a GCP REST API.

    Mints a fresh bearer token via the credentials seam and issues a urllib
    request. Relocated from the image services (where it was duplicated) so it is
    owned by the adapter layer; the services re-export it for the work-node /
    conda image builds that still call Cloud Build directly.
    """
    import urllib.request

    from app.adapters.credentials import get_google_credentials_provider

    # Cloud Build is a Google API: always a Google bearer token, whatever cloud the installation is.
    token = get_google_credentials_provider().bearer_token(credentials)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=GCP_REQUEST_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        error_body = e.read().decode() if e.fp else ""
        logger.error("GCP API %s %s -> %d: %s", method, url, e.code, error_body)
        raise


def _parse_gs_uri(uri: str) -> tuple[str, str]:
    """Split a ``gs://bucket/object`` URI into ``(bucket, object)``."""
    path = uri[len("gs://") :] if uri.startswith("gs://") else uri
    bucket, _, obj = path.partition("/")
    return bucket, obj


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
      # As root into the shared install (an unprivileged create falls back to the build user's own home, which no
      # node user can read), then readable by every user.
      "sudo env CONDA_ENVS_PATH=/opt/conda/envs /opt/conda/bin/conda env create -f /tmp/environment.yml",
      "sudo /opt/conda/bin/conda clean -afy",
      "sudo chmod -R a+rX /opt/conda/envs",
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


class GcpCloudBuildProvider(ImageBuildProvider):
    """Cloud Build: submit a docker build, poll status, cancel."""

    platform = PlatformSpec(
        keys=(("gcp_project_id", "project_id"), ("gcp_region", "region")),
        target=(("project_id", "GCP project not configured"), ("region", "GCP region not configured")),
        build_service_key=None,  # Cloud Build is serverless
        build_sa_key="gcp_service_account_email",
        ambient_credentials=False,
    )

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
        # Cloud Build's create call is one HTTP request with no client retry (authorized_request), so
        # there is no retried duplicate to deduplicate; ``idempotency_key`` is accepted and unused.
        project_id = config["project_id"]
        bucket, obj = _parse_gs_uri(context_object_uri)
        build_url = f"{_CLOUD_BUILD_API}/projects/{project_id}/builds"
        build_body: dict = {
            "source": {
                "storageSource": {
                    "bucket": bucket,
                    "object": obj,
                }
            },
            "steps": [
                {
                    "name": DOCKER_BUILDER,
                    "args": ["build", "-t", image_uri, "-f", "Dockerfile", "."],
                    # linux/amd64 is the only acceptance architecture (docker/image-inputs.json).
                    "env": ["DOCKER_DEFAULT_PLATFORM=linux/amd64"],
                },
                {
                    # Evidence: the notebook runtime check's result, read out of the image just built
                    # (empty for an image without it). Returned in results.buildStepOutputs[1].
                    "name": DOCKER_BUILDER,
                    "entrypoint": "bash",
                    "args": [
                        "-c",
                        f"docker run --rm --entrypoint cat {shlex.quote(image_uri)} {CAPABILITY_FILE} "
                        f"2>/dev/null | head -c {MAX_EVIDENCE_BYTES} > $$BUILDER_OUTPUT/output || true",
                    ],
                },
            ],
            "images": [image_uri],
            "options": {
                "machineType": "E2_HIGHCPU_8",
            },
            "timeout": timeout,
        }
        if build_sa and build_sa != "null":
            build_body["serviceAccount"] = f"projects/{project_id}/serviceAccounts/{build_sa}"
            build_body["options"]["defaultLogsBucketBehavior"] = "REGIONAL_USER_OWNED_BUCKET"
            logger.info("Cloud Build will run as SA: %s", build_sa)

        result = authorized_request(credentials, "POST", build_url, build_body)
        build_id = result.get("metadata", {}).get("build", {}).get("id", "")
        logger.info("Submitted Cloud Build %s for image %s", build_id, image_uri)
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
        """Cloud Build runs Packer (googlecompute) on the template in the context; the builder VM's zone is ours."""
        project_id = config["project_id"]
        bucket, obj = _parse_gs_uri(context_object_uri)
        packer_vars = {
            "project_id": project_id,
            "zone": work_node_build_zone(config["region"]),
            "image_name": image_name,
            **build_vars,
        }
        build_body: dict = {
            "source": {"storageSource": {"bucket": bucket, "object": obj}},
            "steps": [
                {"name": PACKER_IMAGE, "args": ["init", _WORK_NODE_TEMPLATE], "env": PACKER_PLUGIN_ENV},
                # The plugin packer init installed is exactly the reviewed release binary.
                {
                    "name": PACKER_IMAGE,
                    "entrypoint": "sh",
                    "args": [
                        "-c",
                        f"echo '{GOOGLECOMPUTE_PLUGIN_SHA256}  {PACKER_PLUGIN_DIR}/github.com/hashicorp/googlecompute/"
                        f"{GOOGLECOMPUTE_PLUGIN_BINARY}' | sha256sum -c -",
                    ],
                    "env": PACKER_PLUGIN_ENV,
                },
                {
                    "name": PACKER_IMAGE,
                    "env": PACKER_PLUGIN_ENV,
                    "args": ["build", *(f"-var={k}={v}" for k, v in packer_vars.items()), _WORK_NODE_TEMPLATE],
                },
            ],
            "options": {"machineType": "E2_HIGHCPU_8"},
            "timeout": timeout,
        }
        if build_sa and build_sa != "null":
            build_body["serviceAccount"] = f"projects/{project_id}/serviceAccounts/{build_sa}"
            build_body["options"]["defaultLogsBucketBehavior"] = "REGIONAL_USER_OWNED_BUCKET"

        import urllib.error

        from app.adapters.image_build.base import ImageBuildRefused

        try:
            result = authorized_request(
                credentials, "POST", f"{_CLOUD_BUILD_API}/projects/{project_id}/builds", build_body
            )
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                raise ImageBuildRefused(f"Cloud Build refused the build ({exc.code})") from exc
            raise
        build_id = result.get("metadata", {}).get("build", {}).get("id", "")
        logger.info(
            "Submitted Cloud Build Packer build %s for image %s (zone %s)", build_id, image_name, packer_vars["zone"]
        )
        return build_id

    @staticmethod
    def _image_facts(image: dict, project_id: str, *, private: bool) -> VmImageFacts:
        link = image.get("selfLink") or ""
        return VmImageFacts(
            image_id=str(image.get("id") or ""),
            name=image.get("name") or "",
            owned=f"/projects/{project_id}/global/images/" in link,
            # Read from the image's own IAM policy: private unless it is shared with allUsers or
            # allAuthenticatedUsers.
            private=private,
            available=image.get("status") == "READY",
        )

    def inspect_vm_image(self, credentials: Any, config: dict, image_name: str) -> list[VmImageFacts] | None:
        import urllib.error

        project_id = config["project_id"]
        url = f"{_COMPUTE_API}/projects/{project_id}/global/images/{image_name}"
        try:
            image = authorized_request(credentials, "GET", url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            return None
        except Exception as e:
            logger.warning("Could not read image %s: %s", image_name, type(e).__name__)
            return None
        try:
            policy = authorized_request(credentials, "GET", f"{url}/getIamPolicy")
        except Exception as e:
            # Whether it is shared cannot be read: unverifiable, never assumed private.
            logger.warning("Could not read the IAM policy of image %s: %s", image_name, type(e).__name__)
            return None
        from app.platform.vm_image_policy import shared_publicly

        return [self._image_facts(image, project_id, private=not shared_publicly(policy.get("bindings")))]

    def inspect_vm_image_id(self, credentials: Any, config: dict, image_id: str) -> VmImageFacts | None:
        return None  # GCE launches by name; the recorded ID is compared with the image read by name

    def check_build_status(self, credentials: Any, config: dict, build_id: str) -> str:
        project_id = config["project_id"]
        url = f"{_CLOUD_BUILD_API}/projects/{project_id}/builds/{build_id}"
        try:
            result = authorized_request(credentials, "GET", url)
            return result.get("status", "UNKNOWN")
        except Exception as e:
            logger.error("Failed to check build %s: %s", build_id, e)
            return "UNKNOWN"

    def build_result(self, credentials: Any, config: dict, build_id: str) -> BuildResult:
        project_id = config["project_id"]
        url = f"{_CLOUD_BUILD_API}/projects/{project_id}/builds/{build_id}"
        try:
            result = authorized_request(credentials, "GET", url)
        except Exception as e:
            logger.error("Failed to read build %s: %s", build_id, e)
            return BuildResult("UNKNOWN", None, None)
        results = result.get("results") or {}
        wanted = set(result.get("images") or [])
        images = results.get("images") or []
        digest = next((i.get("digest") for i in images if not wanted or i.get("name") in wanted), None)
        outputs = results.get("buildStepOutputs") or []
        evidence = decode_evidence(outputs[_EVIDENCE_STEP]) if len(outputs) > _EVIDENCE_STEP else None
        return BuildResult(result.get("status", "UNKNOWN"), digest or None, evidence)

    def cancel_build(self, credentials: Any, config: dict, build_id: str) -> None:
        project_id = config["project_id"]
        url = f"{_CLOUD_BUILD_API}/projects/{project_id}/builds/{build_id}:cancel"
        try:
            authorized_request(credentials, "POST", url, {})
        except Exception as e:
            logger.warning("Cloud Build cancel API returned error (may already be done): %s", e)

    # -- Work Node VM image builds: this provider's own mechanics (the build service stays provider-blind) ----

    def vm_build_inputs(self, config: dict, *, image_name: str, conda_env_name: str) -> tuple[str, dict, str]:
        """(Packer template, build variables, the image's recorded URI) for one Work Node image build."""
        return PACKER_VM_TEMPLATE, {"conda_env_name": conda_env_name}, gce_image_uri(config["project_id"], image_name)

    def build_identity(self, build_sa: str | None, credentials: Any) -> str | None:
        """The identity a build runs as: the configured build service account, else the credentials' own."""
        return build_sa or getattr(credentials, "service_account_email", None)

    def build_console_url(self, config: dict, build_id: str) -> str:
        return f"https://console.cloud.google.com/cloud-build/builds/{build_id}?project={config.get('project_id', '')}"


def gce_image_uri(project_id: str, image_name: str) -> str:
    """The GCE image's project-relative URI (the representation ``image_uri`` readers expect)."""
    return f"projects/{project_id}/global/images/{image_name}"
