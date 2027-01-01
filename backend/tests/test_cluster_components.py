"""One reconciliation of in-cluster components after compute changes, and one rule for what it means.

Deploy and a confirmed infrastructure update call the compute adapter's ``reconcile_cluster_components`` once,
after the compute outputs are recorded; ``app.services.cluster_components.decide`` alone turns its typed results
into completion, warnings or a retryable incomplete operation. A launch repairs only the autoscaler, through the
same configuration interpretation.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.models import ClusterComponentFailure, ClusterComponentResult, ClusterComponentState
from app.services import cluster_components
from app.settings_contract import ComputeMode
from tests.support.bound_cluster import bind, with_identity

ROLE_ARN = "arn:aws:iam::043671579834:role/bioaf-x-cluster-autoscaler"


def _component(results, name):
    [found] = [r for r in results if r.component == name]
    return found


def _result(component="cluster_autoscaler", state=ClusterComponentState.CURRENT, **kwargs):
    return ClusterComponentResult(component=component, state=state, **kwargs)


# --- the shared rule --------------------------------------------------------------------------


def test_a_current_autoscaler_completes_with_a_progress_message():
    decision = cluster_components.decide([_result(changed=True)])
    assert decision.complete
    assert decision.messages == ["Cluster autoscaler installed."]


def test_a_failed_autoscaler_is_a_warning_and_the_operation_still_completes():
    decision = cluster_components.decide(
        [_result(state=ClusterComponentState.FAILED, failure=ClusterComponentFailure.VERSION)]
    )
    assert decision.complete
    [warning] = decision.messages
    assert warning.startswith("Warning: cluster autoscaler install failed")
    assert "Kubernetes version" in warning


def test_a_failed_required_collector_leaves_the_operation_incomplete():
    decision = cluster_components.decide(
        [
            _result(changed=True),
            _result("workload_log_collector", ClusterComponentState.FAILED, failure=ClusterComponentFailure.NOT_READY),
        ]
    )
    assert not decision.complete
    assert decision.incomplete == ["workload_log_collector"]
    assert any("Check for Infrastructure Updates" in m for m in decision.messages)


def test_both_failures_stay_visible():
    decision = cluster_components.decide(
        [
            _result(state=ClusterComponentState.FAILED, failure=ClusterComponentFailure.UNAVAILABLE),
            _result("workload_log_collector", ClusterComponentState.FAILED, failure=ClusterComponentFailure.DENIED),
        ]
    )
    assert not decision.complete
    assert len([m for m in decision.messages if m.startswith("Warning:")]) == 2


def test_a_collector_with_no_eligible_node_is_complete_with_delivery_unobserved():
    decision = cluster_components.decide(
        [_result("workload_log_collector", ClusterComponentState.AWAITING_NODES, eligible_nodes=0)]
    )
    assert decision.complete
    assert decision.messages == ["Workload log collector configured; it starts on the first eligible node."]


# Owner-approved change (review round 1, finding 9): a required collector that is not configured is not complete.
@pytest.mark.parametrize(
    "component,state",
    [
        ("cluster_autoscaler", ClusterComponentState.NATIVE),
        ("cluster_autoscaler", ClusterComponentState.NOT_CONFIGURED),
        ("workload_log_collector", ClusterComponentState.NATIVE),
    ],
)
def test_native_components_and_an_unconfigured_autoscaler_say_nothing(component, state):
    decision = cluster_components.decide([_result(component, state)])
    assert decision.complete and decision.notes == [] and decision.incomplete == []


def test_a_required_collector_that_is_not_configured_leaves_the_operation_incomplete():
    """Review round 1, finding 9: NOT_CONFIGURED (prerequisite outputs missing) counted as complete."""
    decision = cluster_components.decide([_result("workload_log_collector", ClusterComponentState.NOT_CONFIGURED)])
    assert not decision.complete
    assert decision.incomplete == ["workload_log_collector"]
    [note] = decision.notes
    assert note.severity is cluster_components.Severity.WARNING and "not configured" in note.text


def test_the_decision_types_its_warnings_and_its_summary():
    decision = cluster_components.decide(
        [
            _result(state=ClusterComponentState.FAILED, failure=ClusterComponentFailure.VERSION),
            _result("workload_log_collector", ClusterComponentState.AWAITING_NODES, eligible_nodes=0),
        ]
    )
    assert [n.severity for n in decision.notes] == [
        cluster_components.Severity.WARNING,
        cluster_components.Severity.INFO,
    ]
    assert decision.warnings == [decision.notes[0].text]
    assert decision.messages == [n.text for n in decision.notes]
    assert decision.summary == decision.notes[0].text


def test_failure_text_never_carries_provider_detail():
    decision = cluster_components.decide(
        [_result(state=ClusterComponentState.FAILED, failure=failure) for failure in ClusterComponentFailure]
    )
    assert all("Exception" not in m and "Traceback" not in m for m in decision.messages)


# --- the adapter: one interpretation of the recorded configuration ----------------------------


@pytest.fixture
def adapter(mode_adapter_factory):
    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    provider._gke.load_cluster_config = AsyncMock(return_value={})
    # Owner-approved change (review round 1, finding 10): a pass binds one cluster handle before any component
    # writes; this one carries no configuration of its own, so the pass's snapshot is not contradicted.
    provider._acquire = AsyncMock(return_value=SimpleNamespace(config={}, instance=None))
    return provider


@pytest.mark.asyncio
async def test_on_gke_the_autoscaler_is_native_and_nothing_is_installed(adapter):
    adapter.ensure_cluster_autoscaler = AsyncMock()
    with patch("app.adapters.compute.kubernetes._on_eks", return_value=False):
        results = await adapter.reconcile_cluster_components()
    assert [(r.component, r.state) for r in results] == [
        ("cluster_autoscaler", ClusterComponentState.NATIVE),
        ("workload_log_collector", ClusterComponentState.NATIVE),
    ]
    adapter.ensure_cluster_autoscaler.assert_not_called()


@pytest.mark.asyncio
async def test_on_eks_the_autoscaler_is_reconciled_from_freshly_read_configuration(adapter):
    adapter.ensure_cluster_autoscaler = AsyncMock()

    async def fresh(force=False):
        assert force, "the reconcile reads the configuration the deploy just recorded"
        # Owner-approved change (review round 6, finding 5): the recorded cluster is named by its endpoint and CA,
        # and the pass's handle is acquired on it (missing evidence never authorizes a write).
        adapter._cluster_config = with_identity(
            {
                "cluster_autoscaler_role_arn": ROLE_ARN,
                "gke_cluster_name": "bioaf-x",
                "aws_region": "us-west-1",
                "cluster_autoscaler_image": "null",
            }
        )
        bind(adapter, handle, adapter._cluster_config)
        return adapter._cluster_config

    handle = SimpleNamespace()
    adapter._acquire = AsyncMock(return_value=handle)
    adapter._gke.load_cluster_config = fresh
    with patch("app.adapters.compute.kubernetes._on_eks", return_value=True):
        result = _component(await adapter.reconcile_cluster_components(), "cluster_autoscaler")
    assert result.state is ClusterComponentState.CURRENT
    assert adapter.ensure_cluster_autoscaler.await_args.kwargs == {
        "role_arn": ROLE_ARN,
        "cluster_name": "bioaf-x",
        "region": "us-west-1",
        "image": None,
        "handle": adapter._acquire.return_value,  # the pass's bound handle (review round 1, finding 10)
    }


@pytest.mark.asyncio
async def test_on_eks_without_a_recorded_role_nothing_is_installed(adapter):
    adapter.ensure_cluster_autoscaler = AsyncMock()
    with patch("app.adapters.compute.kubernetes._on_eks", return_value=True):
        result = _component(await adapter.reconcile_cluster_components(), "cluster_autoscaler")
    assert result.state is ClusterComponentState.NOT_CONFIGURED
    adapter.ensure_cluster_autoscaler.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (ApiException(status=403), ClusterComponentFailure.DENIED),
        (ApiException(status=500), ClusterComponentFailure.UNAVAILABLE),
        (ConnectionError("detail-marker"), ClusterComponentFailure.UNAVAILABLE),
    ],
)
async def test_an_autoscaler_failure_is_a_typed_fact(adapter, error, failure):
    # Owner-approved change (review round 6, finding 5): a verifiable cluster and a handle acquired on it, so the
    # failure reported is the autoscaler's own, not missing target evidence.
    adapter._cluster_config = with_identity({"cluster_autoscaler_role_arn": ROLE_ARN})
    adapter._acquire = AsyncMock(return_value=bind(adapter, SimpleNamespace(), adapter._cluster_config))
    adapter._gke.load_cluster_config = AsyncMock(return_value=adapter._cluster_config)
    adapter.ensure_cluster_autoscaler = AsyncMock(side_effect=error)
    with patch("app.adapters.compute.kubernetes._on_eks", return_value=True):
        result = _component(await adapter.reconcile_cluster_components(), "cluster_autoscaler")
    assert (result.state, result.failure) == (ClusterComponentState.FAILED, failure)


# --- the two callers --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "collector",
    [
        [_result("workload_log_collector", ClusterComponentState.FAILED, failure=ClusterComponentFailure.NOT_READY)],
        [_result("workload_log_collector", ClusterComponentState.NOT_CONFIGURED)],
    ],
    ids=["failed", "not_configured"],
)
async def test_deploy_reconciles_once_and_an_incomplete_component_leaves_the_compute_baseline_pending(
    session, collector
):
    from tests.test_stack_deployment import _make_progress_event, _seed_org_and_user, _set_config

    from app.models.infrastructure_definition import InfrastructureDefinitionBaseline
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    for key, value in {
        "cloud_provider": "aws",
        "aws_account_id": "043671579834",
        "aws_region": "us-west-1",
        "terraform_initialized": "true",
        "compute_deployed": "false",
        "storage_deployed": "true",
    }.items():
        await _set_config(session, key, value)
    await session.commit()

    async def run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={"outputs": {"cluster_name": {"value": "bioaf-x"}}} if module_name == "compute" else {},
        )

    adapter = MagicMock()
    adapter.reconcile_cluster_components = AsyncMock(return_value=collector)
    with (
        patch("app.services.stack_deployment._run_module", side_effect=run_module),
        patch("app.adapters.registry.get_compute_adapter", return_value=adapter),
    ):
        events = [e async for e in deploy_stack(session, "kubernetes", user_id=user_id)]

    adapter.reconcile_cluster_components.assert_awaited_once()
    # Owner-approved change (review round 1, finding 9): this test asserted stack_complete, which the operation
    # records as success. A required component that is not ready ends the deploy as the update check does:
    # failed, components_incomplete, the decision's own summary, the cluster kept and the baseline pending.
    last = events[-1]
    assert last.event_type == "stack_error"
    assert last.extra["category"] == "components_incomplete"
    assert last.message == cluster_components.decide(collector).summary
    assert "Check for Infrastructure Updates" in last.message
    from sqlalchemy import select

    baselines = (await session.execute(select(InfrastructureDefinitionBaseline.module))).scalars().all()
    assert "compute" not in baselines


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["current", "collector_failed", "collector_not_configured", "autoscaler_failed"])
async def test_a_confirmed_update_reconciles_after_the_outputs_are_recorded(session, admin_user, monkeypatch, outcome):
    """Also with no Terraform change: the check converges the components once, after the outputs are recorded.
    A required component that is not ready fails the check and leaves the compute baseline pending."""
    from sqlalchemy import select

    from app.models.infrastructure_definition import InfrastructureDefinitionBaseline
    from app.services import infra_update_service
    from tests.test_infra_update_api import _outputs_only, _run_check

    order: list[str] = []
    real_record = infra_update_service._record_module_outputs

    async def record(s, module):
        order.append(f"record:{module}")
        return await real_record(s, module)

    results = {
        "current": [_result(changed=False)],
        "collector_failed": [
            _result(),
            _result(
                "workload_log_collector", ClusterComponentState.FAILED, failure=ClusterComponentFailure.UNAVAILABLE
            ),
        ],
        "collector_not_configured": [
            _result(),
            _result("workload_log_collector", ClusterComponentState.NOT_CONFIGURED),
        ],
        "autoscaler_failed": [_result(state=ClusterComponentState.FAILED, failure=ClusterComponentFailure.VERSION)],
    }[outcome]
    adapter = MagicMock()

    async def reconcile():
        order.append("reconcile")
        return results

    adapter.reconcile_cluster_components = reconcile
    monkeypatch.setattr(infra_update_service, "_record_module_outputs", record)
    with patch("app.adapters.registry.get_compute_adapter", return_value=adapter):
        op, applied, _ = await _run_check(session, admin_user, monkeypatch, [_outputs_only()])

    assert applied == []
    assert order == ["record:compute", "reconcile"]
    session.expire_all()
    await session.refresh(op)
    baselines = (await session.execute(select(InfrastructureDefinitionBaseline.module))).scalars().all()
    if outcome in ("collector_failed", "collector_not_configured"):
        assert op.status == "failed" and op.error_category == "components_incomplete"
        # The same decision text the deploy shows (review round 1, finding 9): no prefix parsing.
        assert op.message == cluster_components.decide(results).summary
        assert "Check for Infrastructure Updates" in op.message
        assert "compute" not in baselines
    else:
        assert op.status == "succeeded"
        assert "compute" in baselines
        if outcome == "autoscaler_failed":
            assert "cluster autoscaler install failed" in op.message


def test_a_component_definition_change_marks_compute_pending(monkeypatch, tmp_path):
    """A release that changes only the in-cluster components (no Terraform) must still show as an update."""
    from app.services import infrastructure_definitions as definitions

    before = definitions.manifest("aws", ["compute"])["compute"]
    fake = tmp_path / "log_collector.py"
    fake.write_text((definitions.COMPONENT_DEFINITIONS[0]).read_text() + "\n# changed\n")
    monkeypatch.setattr(definitions, "COMPONENT_DEFINITIONS", (fake, *definitions.COMPONENT_DEFINITIONS[1:]))
    after = definitions.manifest("aws", ["compute"])["compute"]
    assert before != after
    assert definitions.manifest("aws", ["storage"]) == definitions.manifest("aws", ["storage"])


def test_a_compute_teardown_clears_the_collector_binding():
    from app.services.deployment_outputs import COMPUTE_TEARDOWN_CLEARED_KEYS

    assert "workload_log_collector_role_arn" in COMPUTE_TEARDOWN_CLEARED_KEYS


@pytest.mark.asyncio
async def test_the_adapter_reads_the_outputs_the_deploy_recorded_from_its_own_session(session):
    """The deploy commits the compute outputs before the reconciliation, which reads them in a separate session."""
    from tests.test_stack_deployment import _make_progress_event, _seed_org_and_user, _set_config

    from app.database import async_session_factory
    from app.platform.platform_config_service import PlatformConfigService
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    for key, value in {
        "cloud_provider": "aws",
        "aws_account_id": "043671579834",
        "aws_region": "us-west-1",
        "terraform_initialized": "true",
        "compute_deployed": "false",
        "storage_deployed": "true",
    }.items():
        await _set_config(session, key, value)
    await session.commit()
    role = "arn:aws:iam::043671579834:role/bioaf/bioaf-x-workload-log-collector"

    async def run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {"cluster_name": {"value": "bioaf-x"}, "workload_log_collector_role_arn": {"value": role}}
            }
            if module_name == "compute"
            else {},
        )

    seen: list = []
    adapter = MagicMock()

    async def reconcile():
        async with async_session_factory() as separate:
            seen.append(await PlatformConfigService.get(separate, "workload_log_collector_role_arn"))
        return []

    adapter.reconcile_cluster_components = reconcile
    with (
        patch("app.services.stack_deployment._run_module", side_effect=run_module),
        patch("app.adapters.registry.get_compute_adapter", return_value=adapter),
    ):
        [e async for e in deploy_stack(session, "kubernetes", user_id=user_id)]
    assert seen == [role]
