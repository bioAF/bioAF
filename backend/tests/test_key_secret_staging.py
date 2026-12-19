"""The Google key Secret staged for notebook and viewer Pods (review of 6c12d335, finding 4).

One staging rule for both adapters: only in key mode (``gcp_credential_source: service_account_key``) and
only on GKE; only into a Secret bioAF owns (never another application's); and never backwards (a launch whose
configuration predates a rotation never replaces the newer key). Simulated Kubernetes, dummy credentials.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.kubernetes.key_secret import KeySecretConflict, stage_gcp_key

KEY_V1 = '{"type": "service_account", "private_key": "DUMMY-1"}'
KEY_V2 = '{"type": "service_account", "private_key": "DUMMY-2"}'


def _cfg(key=KEY_V1, *, source="service_account_key", version="2026-12-19T10:00:00+00:00"):
    cfg = {"gcp_credential_source": source, "gcp_service_account_key": key}
    if version:
        cfg["gcp_service_account_key_version"] = version
    return cfg


class _Core:
    def __init__(self, existing=None):
        self.existing = existing
        self.calls: list = []

    def read_namespaced_secret(self, name, namespace):
        if self.existing is None:
            raise ApiException(status=404)
        return self.existing

    def create_namespaced_secret(self, namespace, body):
        self.calls.append(("create", body))

    def replace_namespaced_secret(self, name, namespace, body):
        self.calls.append(("replace", body))


def _secret(key, *, labels=None, version=None, resource_version="5"):
    annotations = {"bioaf.io/key-version": version} if version else None
    return SimpleNamespace(
        data={"key.json": base64.b64encode(key.encode()).decode()},
        metadata=SimpleNamespace(
            labels={"bioaf.io/managed": "true"} if labels is None else labels,
            annotations=annotations,
            resource_version=resource_version,
        ),
    )


def test_vm_default_never_stages_or_mounts_a_stored_key():
    core = _Core()
    assert stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(source="vm_default"), uses_key=True) is False
    assert core.calls == []


def test_a_cluster_that_never_uses_the_key_stages_nothing():
    core = _Core()
    assert stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(), uses_key=False) is False
    assert core.calls == []


def test_key_mode_creates_the_secret_labelled_and_versioned():
    core = _Core()
    assert stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(), uses_key=True) is True
    [(kind, body)] = core.calls
    assert kind == "create"
    assert body["metadata"]["labels"]["bioaf.io/managed"] == "true"
    assert body["metadata"]["annotations"]["bioaf.io/key-version"] == "2026-12-19T10:00:00+00:00"
    assert base64.b64decode(body["data"]["key.json"]).decode() == KEY_V1


def test_another_applications_secret_is_never_overwritten_or_mounted():
    core = _Core(_secret(KEY_V1, labels={"app": "someone-else"}))
    with pytest.raises(KeySecretConflict):
        stage_gcp_key(core, namespace="n", name="s", cfg=_cfg(KEY_V2), uses_key=True)
    assert core.calls == []


def test_a_delayed_launch_never_replaces_a_newer_rotated_key():
    newer = _secret(KEY_V2, version="2026-12-19T12:00:00+00:00")
    core = _Core(newer)
    assert stage_gcp_key(
        core, namespace="n", name="s", cfg=_cfg(KEY_V1, version="2026-12-19T10:00:00+00:00"), uses_key=True
    )
    assert core.calls == []  # the newer key stands (and is mounted)


def test_a_rotated_key_replaces_an_older_one_over_the_version_read():
    core = _Core(_secret(KEY_V1, version="2026-12-19T10:00:00+00:00", resource_version="9"))
    assert stage_gcp_key(
        core, namespace="n", name="s", cfg=_cfg(KEY_V2, version="2026-12-19T12:00:00+00:00"), uses_key=True
    )
    [(kind, body)] = core.calls
    assert kind == "replace" and body["metadata"]["resourceVersion"] == "9"
    assert base64.b64decode(body["data"]["key.json"]).decode() == KEY_V2


@pytest.mark.asyncio
async def test_both_adapters_stage_through_the_one_rule(mode_adapter_factory):
    from app.adapters.cellxgene.kubernetes import KubernetesCellxgeneProvider
    from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
    from app.settings_contract import ComputeMode

    notebook = mode_adapter_factory(KubernetesNotebookProvider, None, mode=ComputeMode.KUBERNETES)
    viewer = KubernetesCellxgeneProvider(session_factory=MagicMock())
    with patch("app.adapters.kubernetes.key_secret.stage_gcp_key", return_value=False) as rule:
        assert notebook._ensure_gcs_secret("n", _Core(), _cfg(source="vm_default")) is False
        assert await viewer._ensure_gcp_secret("n", _Core(), _cfg(source="vm_default")) is False
    assert rule.call_count == 2


@pytest.mark.asyncio
async def test_saving_a_new_key_records_its_version(session, admin_user):
    from app.api.gcp_config import update_gcp_config
    from app.platform.platform_config_service import PlatformConfigService
    from app.schemas.gcp_config import GCPConfigUpdate

    body = GCPConfigUpdate(service_account_key=KEY_V2)
    await update_gcp_config(body, current_user={"sub": str(admin_user.id)}, session=session)
    version = await PlatformConfigService.get(session, "gcp_service_account_key_version")
    assert version
