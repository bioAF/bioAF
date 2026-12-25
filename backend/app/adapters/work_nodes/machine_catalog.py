"""How each Work Node provider resolves a curated catalog choice to its own machine (provider mechanics).

Shared policy (``app.services.machine_types``) decides availability, units and display from these
normalized facts and never asks which provider it is: which catalog column names the native machine,
whether the native machine's own shape is read and must cover the advertised one, the unit its memory is
counted in, whether equivalent choices are shown once, and whether accelerators are requested separately.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

# GiB of memory per vCPU in the EC2 families whose size names follow the standard ladder.
_EC2_MEMORY_PER_VCPU = {"m": 4, "r": 8, "c": 2}
# <family><generation><attributes>.<size>: attribute "g" is Graviton (ARM), so it is excluded.
_EC2_NAME = re.compile(r"^(?P<family>[mrc])(?P<gen>\d+)(?P<attrs>[abdeinz]*)\.(?P<size>large|xlarge|\d+xlarge)$")
# Native EC2 shapes outside the standard m/r ladder (GiB, GPU model, count).
_EC2_ACCELERATED: dict[str, tuple[int, int, str, int]] = {
    "g4dn.2xlarge": (8, 32, "NVIDIA Tesla T4", 1),
    "p3.2xlarge": (8, 61, "NVIDIA Tesla V100", 1),
}


def ec2_ladder_shape(name: str) -> tuple[int, int] | None:
    """(vCPU, GiB) of an EC2 machine on the standard m/r/c size ladder; None for any other name."""
    match = _EC2_NAME.match(name)
    if not match:
        return None
    size = match["size"]
    vcpu = 2 if size == "large" else 4 * (int(size[: -len("xlarge")]) if size != "xlarge" else 1)
    return vcpu, vcpu * _EC2_MEMORY_PER_VCPU[match["family"]]


def _ec2_native_shape(native: str) -> tuple[int, int, str | None, int] | None:
    if native in _EC2_ACCELERATED:
        return _EC2_ACCELERATED[native]
    shape = ec2_ladder_shape(native)
    return (shape[0], shape[1], None, 0) if shape else None


@dataclass(frozen=True)
class NativeCatalog:
    """One provider's way of resolving a catalog choice (normalized evidence for shared policy)."""

    provider: str
    # The catalog column naming this provider's machine; with ``name_is_native``, the choice's own name otherwise.
    native_field: str
    name_is_native: bool
    memory_unit: str
    # Read the native machine's own shape (None: the catalog's advertised shape is the machine's).
    native_shape: Callable[[str], tuple[int, int, str | None, int] | None] | None
    # Show catalog choices that resolve to the same machine once (the others are still accepted).
    collapses_equivalent: bool
    # The accelerator is requested separately from the machine (its type is part of the request).
    accelerators_attach: bool


_CATALOGS = {
    "gcp": NativeCatalog("gcp", "gce_machine_type", True, "GB", None, False, True),
    "aws": NativeCatalog("aws", "ec2_instance_type", False, "GiB", _ec2_native_shape, True, False),
}
# The Work Node backend each catalog provider runs on.
_PROVIDER_OF_BACKEND = {"gce": "gcp", "ec2": "aws"}


def native_catalog(provider: str | None) -> NativeCatalog:
    """The catalog resolution for ``provider`` (the GCE one for any other name, as before)."""
    return _CATALOGS.get(str(provider or ""), _CATALOGS["gcp"])


def catalog_provider_of(backend: str | None) -> str:
    """The catalog provider of a Work Node backend."""
    return _PROVIDER_OF_BACKEND.get(str(backend or ""), "gcp")
