"""Stack options: the valid (compute_stack, storage) combos for a cloud (stage 8).

The single source of truth the ``/stack-options`` endpoint and the frontend share.
It combines the compute_stack (Kubernetes) with the cloud-resolved object-store backend
(from ``cloud_provider.POLICY``) and cloud-specific display labels: "Kubernetes + GCS" (GKE)
on GCP, "Kubernetes + S3" (EKS) on AWS.
"""

from __future__ import annotations

from app.platform.cloud_provider import POLICY, InvalidBackendError
from app.schemas.infrastructure import StackOption

# Cloud-specific display names for the managed-Kubernetes and object-store backends.
# The POLICY owns backend *selection*; this is the thin presentation layer on top.
_CLOUD_LABELS: dict[str, dict[str, str]] = {
    "gcp": {"managed_k8s": "GKE", "object_store": "GCS"},
    "aws": {"managed_k8s": "EKS", "object_store": "S3"},
}


def stack_options_for(cloud_provider: str) -> list[StackOption]:
    """Return the selectable stack options for ``cloud_provider`` (fails closed)."""
    if cloud_provider not in POLICY or cloud_provider not in _CLOUD_LABELS:
        raise InvalidBackendError(f"Unknown cloud_provider '{cloud_provider}'. Supported: {sorted(_CLOUD_LABELS)}.")

    object_store = POLICY[cloud_provider]["storage"]  # gcs | s3
    labels = _CLOUD_LABELS[cloud_provider]

    return [
        StackOption(
            compute_stack="kubernetes",
            storage_backend=object_store,
            label=f"Kubernetes + {labels['object_store']}",
            compute_label=f"Kubernetes ({labels['managed_k8s']})",
            storage_label=labels["object_store"],
            available=True,
            recommended=True,
        ),
    ]
