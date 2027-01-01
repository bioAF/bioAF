"""A cluster handle as ``GkeConnection.acquire`` returns it, for tests that fake the clients (review round 6, finding 5).

Managed writes, launches and diagnostics accept a handle only on positive evidence: the connection's own identity
of a cluster instance (``GkeConnection.instance_of`` over the endpoint and CA) and the configuration the handle was
acquired with. ``bind`` gives a fake handle that evidence from the same rules the connection uses, and points the
connection's cached client at the same instance, so tests exercise the real checks rather than bypass them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.adapters.kubernetes.connection import GkeConnection, frozen_config

ENDPOINT = "https://cluster.invalid"
CA_CERT = "cluster-ca"


def with_identity(cfg: Mapping[str, Any]) -> dict:
    """``cfg`` naming a verifiable cluster instance (its own endpoint and CA win)."""
    return {"gke_cluster_endpoint": ENDPOINT, "gke_cluster_ca_cert": CA_CERT, **cfg}


def bind(provider, handle, cfg: Mapping[str, Any]):
    """``handle`` acquired on the cluster ``cfg`` names, with ``cfg`` as its configuration; the connection's cached
    client reaches the same instance. Returns the handle."""
    gke = provider._gke
    handle.instance = GkeConnection.instance_of(*gke._cluster_fingerprint(dict(cfg)))
    handle.config = frozen_config(dict(cfg))
    gke.client_instance = lambda: handle.instance
    return handle
