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


def verified_connection(provider, cfg: Mapping[str, Any] | None = None):
    """The adapter's connection as a deployed installation has it (review round 7, finding 1): the stored settings
    name the cluster by its endpoint and CA, and the cached client was built for exactly that cluster, so the real
    ``GkeConnection.acquire`` reports a verified instance. Clients still come from the adapter's getters (which tests
    patch). A settings reload keeps naming the same cluster and keeps the client. Returns the instance."""
    from kubernetes import client

    gke = provider._gke
    settings = with_identity({**(provider._cluster_config or {}), **(cfg or {})})
    provider._cluster_config = dict(settings)
    fingerprint = gke._cluster_fingerprint(settings)
    gke._entry = (client.ApiClient(client.Configuration(host=ENDPOINT)), fingerprint)

    async def load_cluster_config(force: bool = False) -> dict:
        # The stored settings: what the test put there, still naming the same cluster.
        gke._cluster_config = with_identity(gke._cluster_config or {})
        return gke._cluster_config

    gke.load_cluster_config = load_cluster_config
    acquire = gke.acquire

    async def acquire_on_the_recorded_cluster(*args, **kwargs):
        # A test that assigns settings later still has them name the recorded cluster.
        gke._cluster_config = with_identity(gke._cluster_config or {})
        return await acquire(*args, **kwargs)

    gke.acquire = acquire_on_the_recorded_cluster
    return GkeConnection.instance_of(*fingerprint)
