"""New Work Node images build on Ubuntu 26.04 on both clouds (dec-sec step 03, owner decision 2026-12-09).

Ubuntu 26.04's OpenSSH 10.x offers ``mlkem768x25519-sha256`` by default, so the backend's AsyncSSH negotiates a
hybrid key exchange with new Work Nodes (proved in tests/shell/test_ssh_backend_transport.bats). The provider image
lookups are the ones the installer already resolves for application hosts (installer/host_os_policy.sh), so one
supported Ubuntu release and one lookup per cloud serve both. Existing images and running nodes are not changed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from types import SimpleNamespace

from app.adapters.image_build.aws import PACKER_VM_TEMPLATE_AWS
from app.adapters.image_build.gcp import PACKER_VM_TEMPLATE

# Each provider's own template, owned by its Image Build adapter.
ebs = SimpleNamespace(PACKER_VM_TEMPLATE=PACKER_VM_TEMPLATE, PACKER_VM_TEMPLATE_AWS=PACKER_VM_TEMPLATE_AWS)

REPO = Path(__file__).resolve().parents[2]
HOST_POLICY = (REPO / "installer" / "host_os_policy.sh").read_text()


def _policy(name: str) -> str:
    match = re.search(rf'^{name}="([^"]+)"$', HOST_POLICY, re.M)
    assert match, name
    return match.group(1)


def test_gce_work_node_images_start_from_the_supported_ubuntu_family():
    template = ebs.PACKER_VM_TEMPLATE
    assert f'source_image_family = "{_policy("BIOAF_GCP_IMAGE_FAMILY")}"' in template
    assert f'source_image_project_id = ["{_policy("BIOAF_GCP_IMAGE_PROJECT")}"]' in template
    assert _policy("BIOAF_GCP_IMAGE_FAMILY") == "ubuntu-2604-lts-amd64"


def test_ec2_work_node_images_start_from_canonicals_ubuntu_26_04_amis():
    template = ebs.PACKER_VM_TEMPLATE_AWS
    name = re.search(r'name\s*=\s*"(ubuntu/images/[^"]+)"', template).group(1)
    assert name == "ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-amd64-server-*"
    assert f'owners      = ["{_policy("BIOAF_AWS_CANONICAL_OWNER")}"]' in template
    assert "most_recent = true" in template
    assert _policy("BIOAF_HOST_OS_TARGET") == "26.04"


@pytest.mark.parametrize("template", ["PACKER_VM_TEMPLATE", "PACKER_VM_TEMPLATE_AWS"])
def test_no_template_selects_an_older_ubuntu(template):
    text = getattr(ebs, template)
    for old in ("2204", "22.04", "jammy", "2404", "24.04", "noble"):
        assert old not in text, old


@pytest.mark.parametrize("template", ["PACKER_VM_TEMPLATE", "PACKER_VM_TEMPLATE_AWS"])
def test_templates_install_the_distribution_openssh_and_use_no_apt_key(template):
    text = getattr(ebs, template)
    assert "openssh-server" in text
    # The apt-key command is gone from Ubuntu 26.04; third-party repositories are pinned to their own keyring.
    assert not re.search(r"apt-key\s+(add|adv|update)\b", text)


def test_gcsfuse_repository_is_trusted_only_through_its_own_keyring():
    text = ebs.PACKER_VM_TEMPLATE
    keyring = "/usr/share/keyrings/cloud.google.asc"
    assert f"https://packages.cloud.google.com/apt/doc/apt-key.gpg -o {keyring}" in text
    assert f"deb [signed-by={keyring}] https://packages.cloud.google.com/apt $GCSFUSE_REPO main" in text
    assert "/etc/apt/trusted.gpg" not in text


def test_each_new_image_records_its_base_os():
    """The base release travels on the image itself, so an operator can tell a 26.04 Work Node image from an
    older one that existing Environment Versions keep using."""
    gce = re.search(r"image_labels = \{(.*?)\}", ebs.PACKER_VM_TEMPLATE, re.S).group(1)
    assert 'bioaf-base-os  = "ubuntu-2604"' in gce
    # GCE label values: lowercase letters, digits, hyphens and underscores only.
    assert re.fullmatch(r"[a-z0-9_-]{1,63}", "ubuntu-2604")
    aws = re.search(r"\n  tags\s*=\s*\{(.*?)\}", ebs.PACKER_VM_TEMPLATE_AWS, re.S).group(1)
    assert '"bioaf:base-os" = "ubuntu-26.04"' in aws
