"""Tests for the cloud-selected connection setup guide (Leak 2 drain, Stage 3d.2).

The kubectl-access guide (gcloud on GKE) moved off the ssh_connect endpoint and
behind the compute/notebook adapters, so the service layer names no cloud CLI.
Pure, no DB.
"""

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.kubernetes.connection import KUBECTL_SETUP_GUIDE
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider


def test_kubernetes_compute_returns_gke_setup_guide():
    guide = KubernetesComputeProvider().connection_setup_guide()
    assert guide == KUBECTL_SETUP_GUIDE
    assert "kubectl" in guide


def test_kubernetes_notebook_returns_gke_setup_guide():
    assert KubernetesNotebookProvider().connection_setup_guide() == KUBECTL_SETUP_GUIDE


def test_a_backend_without_a_guide_does_not_invent_one():
    import pytest

    from app.adapters.base import ComputeProvider
    from tests.support.bare_providers import bare

    with pytest.raises(NotImplementedError):
        bare(ComputeProvider).connection_setup_guide()
