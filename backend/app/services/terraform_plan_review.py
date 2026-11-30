"""What a reviewed Terraform plan commits an apply to, for every module on every cloud.

A plan records a digest of each real change it shows (address, actions, values before and after,
and which values are unknown until apply). Before an apply, the executor plans again from the
current state into a plan file and refuses that file unless every change in it is exactly one the
review showed. A fresh plan may do less than the review (a targeted apply does), never more or
something else.
"""

from __future__ import annotations

import hashlib
import json

from app.exceptions import ValidationError

REVIEWED_CHANGES_KEY = "reviewed_changes"


def change_digests(raw_plan: dict) -> dict[str, str]:
    """A digest of every real change in a ``terraform show -json`` plan: its actions and its values
    before and after (including which values are unknown until apply), by address."""
    digests: dict[str, str] = {}
    for rc in raw_plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        if not actions or actions in (["no-op"], ["read"]):
            continue
        payload = json.dumps(
            {
                "actions": actions,
                "before": change.get("before"),
                "after": change.get("after"),
                "after_unknown": change.get("after_unknown"),
            },
            sort_keys=True,
            default=str,
        )
        digests[rc.get("address", "")] = hashlib.sha256(payload.encode()).hexdigest()
    return digests


def require_within_review(reviewed_plan: dict | None, fresh_raw_plan: dict, module_name: str) -> None:
    """Every change the apply would make must be exactly one the review showed: same address,
    same actions, same values."""
    reviewed = (reviewed_plan or {}).get(REVIEWED_CHANGES_KEY)
    if not isinstance(reviewed, dict):
        raise ValidationError(f"This {module_name} plan has no recorded changes to compare; plan again and review.")
    outside = sorted(
        address for address, digest in change_digests(fresh_raw_plan).items() if reviewed.get(address) != digest
    )
    if outside:
        raise ValidationError(
            f"The {module_name} apply would make changes that differ from the review "
            f"({', '.join(outside)}). Nothing was applied; plan again and review."
        )
