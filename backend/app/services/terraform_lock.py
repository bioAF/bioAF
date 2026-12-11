"""bioAF's hold on a module's Terraform remote-state lock.

Terraform 1.17.2 never reports the ID of a lock it takes, so a lock Terraform itself left behind
cannot be proved to belong to a bioAF child. bioAF therefore takes the lock itself: it records the
lock ID it is about to use, writes the backend's own lock object (the same key and JSON format
Terraform writes) with a create-only condition, runs its Terraform children with ``-lock=false``,
and releases the lock only with a provider-enforced condition on the exact object it observed.
External Terraform runs and a manual ``terraform force-unlock`` see an ordinary Terraform lock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.exceptions import StateError

# Terraform's only workspace bioAF uses; the executor's environment never selects another.
DEFAULT_WORKSPACE = "default"

# A module is one directory name under the cloud's modules root.
_MODULE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,99}$")


class LockTargetUnavailable(StateError):
    """The installation's state backend cannot be identified exactly, so no lock is touched."""

    code = "terraform_lock_target_unavailable"


@dataclass(frozen=True)
class LockTarget:
    """One module's remote state and its lock object, as ``terraform init`` configures them."""

    provider: str
    # The cloud account (AWS) or project (GCP) the installation runs in.
    scope: str
    bucket: str
    module: str
    workspace: str
    state_key: str
    lock_key: str
    # The ``Path`` Terraform records in this backend's lock payload.
    payload_path: str

    @property
    def reference(self) -> str:
        """A sanitized reference to the lock object, for operators and logs."""
        return f"{self.provider}:{self.bucket}/{self.lock_key}"


def require_module_name(module_name: str | None) -> str:
    if not isinstance(module_name, str) or not _MODULE_NAME.match(module_name):
        raise LockTargetUnavailable("The Terraform module name is not valid, so its state lock is not touched.")
    return module_name
