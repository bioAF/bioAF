"""The one rule for which machine image a Work Node may boot (step 11, stage 2).

Providers report neutral facts about the images they find (``VmImageFacts``, from the Image Build
and Work Node BALs). ``judge`` decides from those facts, the same way for a build's result and for a
launch: exactly one image, in the installation's own project or account, private and available.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VmImageFacts:
    """What the provider reports for one machine image.

    ``owned``: in the installation's own project or account. ``private``: not shared publicly.
    ``available``: ready to boot. The service decides from these facts; the provider only reports them.
    """

    image_id: str
    name: str
    owned: bool
    private: bool
    available: bool


@dataclass(frozen=True)
class Verdict:
    """``verified`` (with the image), ``rejected`` (with a reason) or ``unknown`` (read again later)."""

    outcome: str
    facts: VmImageFacts | None = None
    reason: str | None = None


def judge(found: list[VmImageFacts] | None, *, expected_id: str | None = None) -> Verdict:
    """Exactly one image, owned, private and available (and, when one was recorded, that same ID)."""
    if found is None:
        return Verdict("unknown")
    if not found:
        return Verdict("rejected", reason="image_missing")
    if len(found) != 1:
        return Verdict("rejected", reason="image_ambiguous")
    (facts,) = found
    if not facts.owned:
        return Verdict("rejected", reason="image_not_owned")
    if not facts.private:
        return Verdict("rejected", reason="image_public")
    if not facts.image_id:
        return Verdict("rejected", reason="image_without_id")
    if expected_id is not None and facts.image_id != expected_id:
        return Verdict("rejected", reason="image_replaced")
    if not facts.available:
        return Verdict("unknown")
    return Verdict("verified", facts=facts)


PUBLIC_MEMBERS = ("allUsers", "allAuthenticatedUsers")


def shared_publicly(bindings) -> bool:
    """Whether an image's IAM policy bindings (dicts or objects with ``members``) share it publicly."""
    for binding in bindings or []:
        members = binding.get("members") if isinstance(binding, dict) else getattr(binding, "members", None)
        if any(m in PUBLIC_MEMBERS for m in members or []):
            return True
    return False
