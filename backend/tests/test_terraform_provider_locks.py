"""Every Terraform module ships a dependency lock file at the reviewed provider baseline (plan 05.5).

The executor copies each module into a fresh work directory for every run, so without a committed
``.terraform.lock.hcl`` each ``terraform init`` resolves whatever provider release is newest inside the
constraint at that moment. A lock keeps the provider binaries a run uses to the reviewed versions, and
CI's ``init -lockfile=readonly`` fails if a lock is missing an entry. Provider majors are unchanged; a
provider version change is a separate, reviewed change.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.services.terraform_executor import TerraformExecutor

TERRAFORM = Path(__file__).resolve().parents[1] / "terraform"
MODULE_ROOTS = [TERRAFORM / "modules", TERRAFORM / "aws" / "modules"]
MODULES = sorted(p for root in MODULE_ROOTS for p in root.iterdir() if (p / "main.tf").exists())
# The reviewed baseline: the newest release inside each existing major constraint (2026-11-29).
BASELINE = {"hashicorp/google": "5.45.2", "hashicorp/aws": "5.100.0", "hashicorp/tls": "4.4.2"}


def _required(module: Path) -> dict[str, str]:
    text = "\n".join(p.read_text() for p in module.glob("*.tf"))
    block = re.search(r"required_providers\s*\{(.*?)\n  \}", text, re.S)
    assert block, f"{module.name}: no required_providers"
    found = re.findall(r'source\s*=\s*"([^"]+)"\s*\n\s*version\s*=\s*"([^"]+)"', block.group(1))
    return dict(found)


def _locked(module: Path) -> dict[str, dict]:
    text = (module / ".terraform.lock.hcl").read_text()
    locked = {}
    for source, body in re.findall(r'provider "registry\.terraform\.io/([^"]+)" \{(.*?)\n\}', text, re.S):
        locked[source] = {
            "version": re.search(r'version\s*=\s*"([^"]+)"', body).group(1),
            "constraints": re.search(r'constraints\s*=\s*"([^"]+)"', body).group(1),
            "h1": re.findall(r'"h1:[^"]+"', body),
            "zh": re.findall(r'"zh:[0-9a-f]{64}"', body),
        }
    return locked


def test_every_module_is_found():
    names = {f"{m.parent.parent.name}/{m.name}" for m in MODULES}
    assert {"terraform/foundation", "terraform/storage", "terraform/compute", "terraform/billing_export"} <= names
    assert {"aws/foundation", "aws/storage", "aws/compute", "aws/image_build"} <= names


@pytest.mark.parametrize("module", MODULES, ids=lambda m: f"{m.parent.parent.name}/{m.name}")
def test_each_module_locks_exactly_its_providers_at_the_baseline(module):
    assert (module / ".terraform.lock.hcl").exists(), f"{module} has no dependency lock file"
    required = _required(module)
    locked = _locked(module)
    assert set(locked) == set(required)
    for source, constraint in required.items():
        entry = locked[source]
        assert entry["constraints"] == constraint
        assert entry["version"] == BASELINE[source]
        major = re.fullmatch(r"~> (\d+)\.0", constraint).group(1)
        assert entry["version"].split(".")[0] == major, "a provider major change is a separate reviewed change"
        assert len(entry["h1"]) >= 2, "checksums for linux_amd64 (the serving image) and a development platform"
        assert entry["zh"], "the registry's archive checksums"


def test_a_work_directory_carries_the_module_lock(tmp_path):
    for module in MODULES:
        work_dir = TerraformExecutor._prepare_work_dir(module.name, module.parent)
        try:
            assert (work_dir / ".terraform.lock.hcl").read_bytes() == (module / ".terraform.lock.hcl").read_bytes()
        finally:
            import shutil

            shutil.rmtree(work_dir)
