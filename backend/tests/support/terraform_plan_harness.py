"""Real Terraform plans of the AWS compute module, made with the locked provider and no AWS access.

Why this exists: whether a node-group or launch-template change is an in-place update, a node
recycle or a replacement is decided by the provider's own schema and plan logic, so it cannot be
proved by mocked plan JSON or by reading the module text. This harness runs the real `terraform`
binary with the provider versions pinned in the module's `.terraform.lock.hcl` and records what
those plans say, as committed fixtures (`tests/data/aws_compute_plans/`).

How a plan is made without AWS:

- a copy of the module gets one override file: a local backend, a provider configured with dummy
  keys and every account/credential lookup skipped, the two data sources that need the network
  (availability zones and the OIDC issuer's TLS certificate) removed, and fixed values in their
  place;
- plans run with ``-refresh=false``, so the provider never reads live resources;
- an "existing installation" is a state built from a previous plan's planned values, with each
  value known only after apply filled with a deterministic placeholder of the schema's type.

Planning the same inputs against such a state yields no changes (checked by the tests), so a
difference between two scenarios is the provider's verdict on the inputs alone.

Regenerate the fixtures after changing the AWS compute module or its lock file:

    cd backend && uv run python -m tests.support.terraform_plan_harness

with Terraform on PATH (or ``TERRAFORM=/path/to/terraform``) at the version CI and the backend
image use. Provider downloads honour ``TF_PLUGIN_CACHE_DIR``. The fixtures record the module digest
they were made from; ``test_aws_compute_plan_fixtures.py`` fails when the module has moved on.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
MODULE = BACKEND / "terraform" / "aws" / "modules" / "compute"
FIXTURES = BACKEND / "tests" / "data" / "aws_compute_plans"

# The release whose AWS compute module every installation before this change runs: the pipelines
# node group with a hardcoded 100 GiB disk and no launch template. Legacy states are built from it.
LEGACY_REF = "951415e6"

ACCOUNT = "123456789012"
REGION = "us-east-1"

# What the backend passes for every compute plan, apart from the cluster settings under test.
BASE_TFVARS = {
    "region": REGION,
    "org_slug": "acme",
    "stack_uid": "c0ffee",
    "account_id": ACCOUNT,
    "app_role_arn": f"arn:aws:iam::{ACCOUNT}:role/bioaf-app",
    "new_role_path": "/bioaf/",
}

OVERRIDE = """\
# Plan harness only (tests/support/terraform_plan_harness.py): never part of a deployed module.
terraform {
  backend "local" {}
}

provider "aws" {
  region                      = var.region
  access_key                  = "harness"
  secret_key                  = "harness"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
  skip_region_validation      = true

  default_tags {
    tags = local.ownership_tags
  }
}

data "aws_availability_zones" "available" {
  count = 0
}

data "tls_certificate" "oidc" {
  count = 0
}

resource "aws_iam_openid_connect_provider" "oidc" {
  thumbprint_list = ["0000000000000000000000000000000000000000"]
}

locals {
  azs = ["us-east-1a", "us-east-1b"]
}
"""

_LOCKED_FILES = (".terraform.lock.hcl",)


def module_digest(module_dir: Path = MODULE) -> str:
    """sha256 over the module's Terraform files and lock file: what a fixture was planned from."""
    digest = hashlib.sha256()
    for path in sorted(module_dir.iterdir()):
        if path.suffix == ".tf" or path.name in _LOCKED_FILES:
            digest.update(path.name.encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()


def _terraform() -> str:
    found = os.environ.get("TERRAFORM") or shutil.which("terraform")
    if not found:
        raise RuntimeError("terraform is not on PATH; set TERRAFORM to the binary CI uses")
    return found


class Workspace:
    """One initialised copy of a module that plans against harness states."""

    def __init__(self, source: Path, root: Path):
        self.dir = root / "module"
        shutil.copytree(source, self.dir, ignore=shutil.ignore_patterns(".terraform", "*.tfstate*"))
        (self.dir / "zz_plan_harness_override.tf").write_text(OVERRIDE)
        self._run("init", "-lockfile=readonly", "-input=false", "-no-color")
        self.schema = self._aws_schema()

    def _run(self, *args: str) -> str:
        result = subprocess.run(
            [_terraform(), *args],
            cwd=self.dir,
            capture_output=True,
            text=True,
            env={**os.environ, "TF_IN_AUTOMATION": "1", "CHECKPOINT_DISABLE": "1"},
        )
        if result.returncode != 0:
            raise RuntimeError(f"terraform {args[0]} failed:\n{result.stderr or result.stdout}")
        return result.stdout

    def _aws_schema(self) -> dict:
        schemas = json.loads(self._run("providers", "schema", "-json"))["provider_schemas"]
        return {name.rsplit("/", 1)[-1]: value for name, value in schemas.items()}

    def plan(self, tfvars: dict, state: dict | None = None) -> dict:
        state_path = self.dir / "terraform.tfstate"
        if state is None:
            state_path.unlink(missing_ok=True)
        else:
            state_path.write_text(json.dumps(state))
        (self.dir / "harness.tfvars.json").write_text(json.dumps(tfvars))
        self._run(
            "plan",
            "-refresh=false",
            "-input=false",
            "-no-color",
            "-lock=false",
            "-var-file=harness.tfvars.json",
            "-out=harness.tfplan",
        )
        return json.loads(self._run("show", "-json", "harness.tfplan"))


# --- states from plans --------------------------------------------------------------------------


# Resource ids the provider validates by shape when another resource references them.
_SHAPED_IDS = {"aws_launch_template": "lt-0a1b2c3d4e5f60718"}


def _string_for(path: list[str]) -> str:
    name = path[-1] if path else "value"
    slug = "-".join(p for p in path if not p.isdigit())[:80]
    if name == "id" and len(path) == 3 and path[0] in _SHAPED_IDS:
        return _SHAPED_IDS[path[0]]
    if name == "issuer":
        return "https://oidc.eks.us-east-1.amazonaws.com/id/HARNESS"
    if name == "arn" or name.endswith("_arn"):
        return f"arn:aws:iam::{ACCOUNT}:harness/{slug}"
    if name == "endpoint":
        return "https://HARNESS.gr7.us-east-1.eks.amazonaws.com"
    if name == "data":
        return "aGFybmVzcw=="
    return f"harness-{slug}"


def _generate(schema: tuple, path: list[str]):
    kind, spec = schema
    if kind == "type":
        if spec == "string":
            return _string_for(path)
        if spec == "number":
            return 1
        if spec == "bool":
            return False
        if spec == "dynamic":
            return None
        collection, inner = spec
        if collection in ("list", "set"):
            return [_generate(("type", inner), [*path, "0"])]
        if collection == "map":
            return {}
        if collection == "object":
            return {key: _generate(("type", value), [*path, key]) for key, value in inner.items()}
        raise ValueError(f"unknown type {spec!r}")
    if kind == "blocklist":
        return [_generate(("block", spec), [*path, "0"])]
    # A whole nested block unknown: its computed attributes get placeholders.
    out = {}
    for key, attribute in (spec.get("attributes") or {}).items():
        out[key] = _generate(("type", attribute["type"]), [*path, key]) if attribute.get("computed") else None
    for key, block_type in (spec.get("block_types") or {}).items():
        out[key] = [] if block_type["nesting_mode"] in ("list", "set") else None
    return out


def _child(schema: tuple, key) -> tuple:
    kind, spec = schema
    if kind == "block":
        if key in (spec.get("attributes") or {}):
            return ("type", spec["attributes"][key]["type"])
        block_type = spec["block_types"][key]
        if block_type["nesting_mode"] in ("list", "set"):
            return ("blocklist", block_type["block"])
        return ("block", block_type["block"])
    if kind == "blocklist":
        return ("block", spec)
    collection, inner = spec
    if collection in ("list", "set", "map"):
        return ("type", inner)
    return ("type", inner[key])


def _fill(value, unknown, schema: tuple, path: list[str]):
    if unknown is True:
        return _generate(schema, path)
    if isinstance(unknown, dict) and isinstance(value, dict):
        out = dict(value)
        for key, nested in unknown.items():
            if nested is False:
                continue
            out[key] = _fill(value.get(key), nested, _child(schema, key), [*path, key])
        return out
    if isinstance(unknown, list) and isinstance(value, list):
        return [
            _fill(item, unknown[i] if i < len(unknown) else False, _child(schema, i), [*path, str(i)])
            for i, item in enumerate(value)
        ]
    return value


def _resources(module: dict) -> Iterable[dict]:
    yield from module.get("resources") or []
    for child in module.get("child_modules") or []:
        yield from _resources(child)


def state_from_plan(plan: dict, schema: dict) -> dict:
    """A state as if ``plan`` had been applied: its planned values, with each value known only after
    apply replaced by a deterministic placeholder of the provider schema's type."""
    unknowns = {change["address"]: (change["change"].get("after_unknown") or {}) for change in plan["resource_changes"]}
    grouped: dict[tuple, dict] = {}
    for resource in _resources(plan["planned_values"]["root_module"]):
        if resource["mode"] != "managed":
            continue
        provider = resource["provider_name"]
        resource_schema = schema[provider.rsplit("/", 1)[-1]]["resource_schemas"][resource["type"]]
        attributes = _fill(
            copy.deepcopy(resource["values"]),
            unknowns.get(resource["address"], {}),
            ("block", resource_schema["block"]),
            [resource["type"], resource["name"]],
        )
        entry = grouped.setdefault(
            (resource["type"], resource["name"]),
            {
                "mode": "managed",
                "type": resource["type"],
                "name": resource["name"],
                "provider": f'provider["{provider}"]',
                "instances": [],
            },
        )
        instance = {
            "schema_version": resource_schema.get("version", 0),
            "attributes": attributes,
            "sensitive_attributes": [],
        }
        if "index" in resource:
            instance["index_key"] = resource["index"]
        entry["instances"].append(instance)
    return {
        "version": 4,
        "terraform_version": plan.get("terraform_version", "1.17.2"),
        "serial": 1,
        "lineage": "plan-harness",
        "outputs": {},
        "resources": list(grouped.values()),
    }


# Resources whose values a fixture keeps even when unchanged: the pools and what places nodes.
DETAILED_TYPES = frozenset({"aws_eks_node_group", "aws_launch_template", "aws_autoscaling_group_tag"})


def _settle(value, unknown, previous, schema: tuple, path: list[str]):
    """A changed resource's next state: the plan's known values, its prior value where the plan only
    knows the value after apply, a fresh placeholder where there is no prior value either."""
    if unknown is True:
        return previous if previous is not None else _generate(schema, path)
    if isinstance(unknown, dict) and isinstance(value, dict):
        out = dict(value)
        prior = previous if isinstance(previous, dict) else {}
        for key, nested in unknown.items():
            if nested is False:
                continue
            out[key] = _settle(value.get(key), nested, prior.get(key), _child(schema, key), [*path, key])
        return out
    if isinstance(unknown, list) and isinstance(value, list):
        prior = previous if isinstance(previous, list) else []
        return [
            _settle(
                item,
                unknown[i] if i < len(unknown) else False,
                prior[i] if i < len(prior) else None,
                _child(schema, i),
                [*path, str(i)],
            )
            for i, item in enumerate(value)
        ]
    return value


def converge(workspace: Workspace, tfvars: dict, state: dict, rounds: int = 6) -> dict:
    """Replan until the inputs ``state`` was built from plan no changes, folding each changed
    resource's planned values back in. Placeholders for values that other resources derive (an ARN
    in a trust policy, an Auto Scaling group name in a tag) become consistent this way."""
    state = copy.deepcopy(state)
    for _ in range(rounds):
        plan = workspace.plan(tfvars, state)
        changed = {
            c["address"]: c
            for c in plan["resource_changes"]
            if c.get("mode") == "managed" and c["change"]["actions"] != ["no-op"]
        }
        if not changed:
            return state
        for resource in state["resources"]:
            for instance in resource["instances"]:
                address = f"{resource['type']}.{resource['name']}"
                if "index_key" in instance:
                    address += f"[{json.dumps(instance['index_key'])}]"
                change = changed.get(address)
                if change is None or change["change"].get("after") is None:
                    continue
                schema = workspace.schema[resource["provider"].split('"')[1].rsplit("/", 1)[-1]]
                block = schema["resource_schemas"][resource["type"]]["block"]
                instance["attributes"] = _settle(
                    change["change"]["after"],
                    change["change"].get("after_unknown") or {},
                    instance["attributes"],
                    ("block", block),
                    [resource["type"], resource["name"]],
                )
    remaining = sorted(changed)
    raise RuntimeError(f"the harness state did not converge; still changing: {remaining}")


def existing_state(workspace: Workspace, tfvars: dict) -> dict:
    """The state of an installation that applied ``tfvars`` with ``workspace``'s module."""
    return converge(workspace, tfvars, state_from_plan(workspace.plan(tfvars), workspace.schema))


def managed_changes(plan: dict) -> list[dict]:
    """Every managed resource change with its actions and replace-forcing paths; values (before,
    after, unknown after apply) for the pool resources and for anything that changes."""
    out = []
    for change in plan["resource_changes"]:
        if change.get("mode") != "managed":
            continue
        body = change["change"]
        entry = {
            "address": change["address"],
            "type": change["type"],
            "actions": body["actions"],
            "replace_paths": body.get("replace_paths") or [],
        }
        if change["type"] in DETAILED_TYPES or body["actions"] != ["no-op"]:
            entry["before"] = body.get("before")
            entry["after"] = body.get("after")
            entry["after_unknown"] = body.get("after_unknown")
        out.append(entry)
    return out


# --- scenarios ----------------------------------------------------------------------------------

# Each scenario: an existing state (None: a fresh install; "legacy": the pre-change module's
# pipelines group; "custom": this module's own launch-template group at 100 GiB gp3) and the
# cluster-setting tfvars the backend would send.
LEGACY_SETTINGS = {
    "pipeline_launch_template": False,
    "pipeline_disk_size_gb": 100,
    "pipeline_instance_type": "r5.4xlarge",
    "pipeline_max_nodes": 20,
    "pipeline_use_spot": True,
    "interactive_instance_type": "m5.2xlarge",
    "interactive_max_nodes": 5,
}
CUSTOM_SETTINGS = {
    **LEGACY_SETTINGS,
    "pipeline_launch_template": True,
    "pipeline_disk_type": "gp3",
}

EXTERNAL_SETTINGS = {
    **LEGACY_SETTINGS,
    "pipeline_launch_template_override": {"id": "lt-0e0e0e0e0e0e0e0e0", "version": "3"},
}

SCENARIOS: dict[str, tuple[str | None, dict]] = {
    # A new installation: the backend selects the template; every other value is the module default.
    "fresh_defaults": (None, {"pipeline_launch_template": True}),
    # Upgrade: the legacy group planned with the settings the backend resolves from its state.
    "legacy_unchanged": ("legacy", LEGACY_SETTINGS),
    # An application upgrade that sends nothing at all (destroy and output reads do this).
    "legacy_no_settings": ("legacy", {}),
    "legacy_pipeline_max_nodes": ("legacy", {**LEGACY_SETTINGS, "pipeline_max_nodes": 7}),
    "legacy_interactive_max_nodes": ("legacy", {**LEGACY_SETTINGS, "interactive_max_nodes": 3}),
    "legacy_pipeline_machine": ("legacy", {**LEGACY_SETTINGS, "pipeline_instance_type": "r5.2xlarge"}),
    "legacy_interactive_machine": ("legacy", {**LEGACY_SETTINGS, "interactive_instance_type": "m5.xlarge"}),
    "legacy_pipeline_spot_off": ("legacy", {**LEGACY_SETTINGS, "pipeline_use_spot": False}),
    # Explicit disk edits on a legacy group: adoption of the launch template, type preserved.
    "legacy_adopt_size_keeps_gp2": (
        "legacy",
        {
            **LEGACY_SETTINGS,
            "pipeline_launch_template": True,
            "pipeline_disk_size_gb": 200,
            "pipeline_disk_type": "gp2",
        },
    ),
    "legacy_adopt_type_gp3": (
        "legacy",
        {**LEGACY_SETTINGS, "pipeline_launch_template": True, "pipeline_disk_type": "gp3"},
    ),
    # This module's own template: unchanged, a disk edit (new template version), a machine edit.
    "custom_unchanged": ("custom", CUSTOM_SETTINGS),
    "custom_disk_size": ("custom", {**CUSTOM_SETTINGS, "pipeline_disk_size_gb": 250}),
    "custom_disk_type_gp2": ("custom", {**CUSTOM_SETTINGS, "pipeline_disk_type": "gp2"}),
    "custom_pipeline_max_nodes": ("custom", {**CUSTOM_SETTINGS, "pipeline_max_nodes": 9}),
    "custom_pipeline_machine": ("custom", {**CUSTOM_SETTINGS, "pipeline_instance_type": "r5.8xlarge"}),
    "custom_pipeline_spot_off": ("custom", {**CUSTOM_SETTINGS, "pipeline_use_spot": False}),
    # A group on a launch template attached outside bioAF: kept through unrelated edits.
    "external_unchanged": ("external", EXTERNAL_SETTINGS),
    "external_pipeline_max_nodes": ("external", {**EXTERNAL_SETTINGS, "pipeline_max_nodes": 4}),
}


def _legacy_module(root: Path) -> Path:
    target = root / "legacy-src"
    target.mkdir()
    archive = subprocess.run(
        ["git", "archive", LEGACY_REF, "backend/terraform/aws/modules/compute"],
        cwd=BACKEND.parent,
        capture_output=True,
        check=True,
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True)
    return target / "backend" / "terraform" / "aws" / "modules" / "compute"


def generate(out_dir: Path = FIXTURES) -> list[Path]:
    """Plan every scenario and write one fixture per scenario."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    with tempfile.TemporaryDirectory(prefix="aws-compute-plans-") as tmp:
        root = Path(tmp)
        (root / "legacy").mkdir()
        (root / "current").mkdir()
        legacy = Workspace(_legacy_module(root), root / "legacy")
        current = Workspace(MODULE, root / "current")
        states = {
            "legacy": existing_state(legacy, BASE_TFVARS),
            "custom": existing_state(current, {**BASE_TFVARS, **CUSTOM_SETTINGS}),
            "external": existing_state(current, {**BASE_TFVARS, **EXTERNAL_SETTINGS}),
        }
        # The harness check: each existing state planned with the inputs it was made from is a no-op.
        roundtrips = {
            "legacy_roundtrip_on_legacy_module": legacy.plan(BASE_TFVARS, states["legacy"]),
            "custom_roundtrip": current.plan({**BASE_TFVARS, **CUSTOM_SETTINGS}, states["custom"]),
        }
        # Run in the initialised module so the provider selections are the locked ones it planned with.
        version = json.loads(current._run("version", "-json"))
        for name, plan in roundtrips.items():
            written.append(_write(out_dir, name, None, {}, plan, version, roundtrip=True))
        for name, (state_name, settings) in SCENARIOS.items():
            state = states.get(state_name) if state_name else None
            plan = current.plan({**BASE_TFVARS, **settings}, state)
            written.append(_write(out_dir, name, state_name, settings, plan, version))
    return written


def _write(out_dir, name, state_name, settings, plan, version, roundtrip=False) -> Path:
    fixture = {
        "scenario": name,
        "module_digest": module_digest(),
        "legacy_ref": LEGACY_REF,
        "terraform_version": version.get("terraform_version"),
        "provider_selections": version.get("provider_selections"),
        "existing_state": state_name,
        "roundtrip": roundtrip,
        "settings": settings,
        "changes": managed_changes(plan),
        # Names the module derives that other boundaries must derive the same way (plan step 12's log group).
        "named_outputs": {
            key: value.get("value")
            for key, value in (plan.get("planned_values", {}).get("outputs") or {}).items()
            if key in ("workload_log_group_name",)
        },
    }
    path = out_dir / f"{name}.json"
    path.write_text(json.dumps(fixture, indent=1, sort_keys=True) + "\n")
    return path


if __name__ == "__main__":
    for written_path in generate():
        print(written_path.relative_to(BACKEND), file=sys.stderr)
