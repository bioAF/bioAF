"""API tests for the infrastructure-update check / apply endpoints.

TerraformExecutor.run_plan is monkeypatched to return controlled plans and
the background apply launcher is replaced with a recorder, so no real
Terraform runs. raw_bucket_name is seeded so re-align parses it without
touching live state.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.models.component import TerraformRun
from app.services import infra_update_service
from app.services.terraform_executor import TerraformExecutor


def _resource(address: str, rtype: str, action: str) -> dict:
    return {
        "address": address,
        "type": rtype,
        "name": address.split(".")[-1],
        "action": action,
        "description": f"{rtype}: {address}",
    }


def _plan(resources: list[dict]) -> dict:
    add = sum(1 for r in resources if r["action"] in ("create", "replace"))
    chg = sum(1 for r in resources if r["action"] == "update")
    dst = sum(1 for r in resources if r["action"] in ("delete", "replace"))
    return {
        "add_count": add,
        "change_count": chg,
        "destroy_count": dst,
        "total": add + chg + dst,
        "resources": resources,
    }


async def _seed(session, **kv):
    for k, v in kv.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ).bindparams(k=k, v=v)
        )
    await session.commit()


def _fake_run_plan(plans: dict[str, dict]):
    async def run_plan(session, user_id, module_name, targets=None, **_kwargs):
        plan = plans.get(module_name, _plan([]))
        if targets:
            # A targeted plan covers only the targets (these fakes model no dependencies).
            plan = _plan([r for r in plan["resources"] if r["address"] in targets])
        run = TerraformRun(
            triggered_by_user_id=user_id,
            action="plan",
            module_name=module_name,
            status="awaiting_confirmation",
            plan_json=plan,
            resources_planned=plan["total"],
        )
        session.add(run)
        await session.flush()
        return run

    return run_plan


async def _noop_persist(*_args, **_kwargs):
    return None


CHECK = "/api/v1/infrastructure/stack/check-updates"
APPLY = "/api/v1/infrastructure/stack/apply-updates"
LIT = _resource("module.storage.google_storage_bucket.literature", "google_storage_bucket", "create")
RAW_DELETE = _resource("module.storage.google_storage_bucket.raw", "google_storage_bucket", "delete")


@pytest.mark.asyncio
async def test_check_updates_requires_permission(client, viewer_token):
    r = await client.post(CHECK, headers={"Authorization": f"Bearer {viewer_token}"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_check_updates_additive_auto_applies(client, admin_token, session, monkeypatch):
    """The confirmed check is accepted as one operation that plans and applies in the
    background (mockup M1); the response returns the operation, not a plan to review."""
    await _seed(
        session,
        terraform_initialized="true",
        storage_deployed="true",
        compute_deployed="true",
        raw_bucket_name="bioaf-raw-bioaf-co-41aae5",
    )
    launched: dict = {}
    monkeypatch.setattr(
        infra_update_service,
        "launch_update_check",
        lambda user_id, **kw: launched.update(user_id=user_id, **kw),
    )

    r = await client.post(CHECK, headers={"Authorization": f"Bearer {admin_token}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["message"] == "Infrastructure update started"
    assert launched["operation_id"] == body["operation_id"]


@pytest.mark.asyncio
async def test_check_updates_destructive_not_auto_applied(session, admin_user, monkeypatch):
    """Additive changes apply even when a delete/replace is pending; the delete/replace is
    listed in the outcome and never applied (mockup M1)."""
    from app.services import infrastructure_operations as ops

    await _seed(
        session,
        terraform_initialized="true",
        storage_deployed="true",
        org_slug="bioaf-co",
        deploy_suffix="41aae5",
        raw_bucket_name="bioaf-raw-bioaf-co-41aae5",
    )
    monkeypatch.setattr(infra_update_service, "_persist_module_outputs", _noop_persist)
    monkeypatch.setattr(infra_update_service, "_record_module_outputs", _noop_persist)
    monkeypatch.setattr(TerraformExecutor, "run_plan", _fake_run_plan({"storage": _plan([LIT, RAW_DELETE])}))
    applied: list = []

    async def run_apply(s, run_id, user_id, targets=None):
        applied.append(targets)
        run = await s.get(TerraformRun, run_id)
        run.status = "completed"
        await s.flush()
        if False:  # pragma: no cover - makes this an async generator
            yield

    monkeypatch.setattr(TerraformExecutor, "run_apply", run_apply)
    op_id, _ = await ops.accept(action="infrastructure_update", principal=ops.Principal(admin_user.id))
    await ops.run_operation(op_id, lambda h: infra_update_service.run_update_check(h, admin_user.id))

    op = await ops.get_operation(session, op_id)
    await session.refresh(op)
    assert applied == [[LIT["address"]]]
    assert op.status == "succeeded"
    assert op.message == (
        "Infrastructure updated. 1 change was not applied because it would delete or replace an existing resource."
    )
    assert op.partial_effects is not None
    destructive = {r["address"]: r for r in op.partial_effects["destructive"]}
    assert destructive["module.storage.google_storage_bucket.raw"]["stateful"] is True


@pytest.mark.asyncio
async def test_check_updates_nothing_deployed_returns_400(client, admin_token, session):
    await _seed(session, terraform_initialized="true")
    r = await client.post(CHECK, headers={"Authorization": f"Bearer {admin_token}"})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_apply_updates_launches_valid_modules(client, admin_token, session, monkeypatch):
    # Only deployed modules are in scope: the client's list cannot widen it.
    await _seed(session, terraform_initialized="true", storage_deployed="true")
    launched: dict = {}
    monkeypatch.setattr(
        infra_update_service,
        "launch_background_apply",
        lambda modules, user_id, **_kw: launched.update(modules=modules),
    )
    r = await client.post(
        APPLY, json={"modules": ["storage", "bogus"]}, headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["modules"] == ["storage"]
    assert launched["modules"] == ["storage"]


@pytest.mark.asyncio
async def test_apply_updates_rejects_no_valid_modules(client, admin_token):
    r = await client.post(APPLY, json={"modules": ["bogus"]}, headers={"Authorization": f"Bearer {admin_token}"})
    assert r.status_code == 400


# -- Output-only changes (a release that adds a Terraform output, e.g. AWS work_node_subnets) ---------------


def test_the_plan_parser_records_output_changes():
    from app.services.plan_parser import TerraformPlanParser

    parsed = TerraformPlanParser.parse(
        {
            "resource_changes": [],
            "output_changes": {
                "work_node_subnets": {"actions": ["create"]},
                "cluster_name": {"actions": ["no-op"]},
                "old_output": {"actions": ["delete"]},
            },
        }
    )
    assert parsed["total"] == 0
    assert parsed["output_changes"] == ["old_output", "work_node_subnets"]


COLLECTOR_ROLE = "arn:aws:iam::123456789012:role/bioaf/bioaf-x-workload-log-collector"


def _outputs_only(*names: str) -> dict:
    return {**_plan([]), "output_changes": list(names)}


async def _run_check(session, admin_user, monkeypatch, plans: list[dict], apply_status: str = "completed"):
    """Run the confirmed update with the compute module planned as ``plans`` in turn (the check's plan, then each
    re-plan); returns (operation, applied target lists, modules whose outputs were persisted after an apply)."""
    from app.services import infrastructure_operations as ops

    await _seed(session, terraform_initialized="true", compute_deployed="true")
    persisted: list = []

    async def persist(_s, module):
        persisted.append(module)

    async def read(_s, module):
        # After an apply, state holds every output the plan named.
        return {name: {"value": "x"} for plan in plans for name in plan.get("output_changes") or []}

    monkeypatch.setattr(infra_update_service, "_persist_module_outputs", persist)
    monkeypatch.setattr(TerraformExecutor, "read_module_outputs", read)
    queue = list(plans)

    async def run_plan(s, user_id, module_name, targets=None, **_kw):
        plan = queue.pop(0) if len(queue) > 1 else queue[0]
        run = TerraformRun(
            triggered_by_user_id=user_id,
            action="plan",
            module_name=module_name,
            status="awaiting_confirmation",
            plan_json=plan,
            resources_planned=plan["total"],
        )
        s.add(run)
        await s.flush()
        return run

    monkeypatch.setattr(TerraformExecutor, "run_plan", run_plan)
    applied: list = []

    async def run_apply(s, run_id, user_id, targets=None):
        applied.append(targets)
        run = await s.get(TerraformRun, run_id)
        run.status = apply_status
        await s.flush()
        if False:  # pragma: no cover - makes this an async generator
            yield

    monkeypatch.setattr(TerraformExecutor, "run_apply", run_apply)
    persisted.clear()
    op_id, _ = await ops.accept(action="infrastructure_update", principal=ops.Principal(admin_user.id))
    await ops.run_operation(op_id, lambda h: infra_update_service.run_update_check(h, admin_user.id))
    op = await ops.get_operation(session, op_id)
    await session.refresh(op)
    return op, applied, persisted


@pytest.mark.asyncio
async def test_an_update_whose_only_change_is_a_new_output_applies_it_and_records_it(session, admin_user, monkeypatch):
    """Live (AWS throwaway): a release that only adds an output was reported up to date and the output never
    reached state, so the app never learned it. The module is applied untargeted (its plan changes no resource)
    and its outputs are recorded."""
    op, applied, persisted = await _run_check(session, admin_user, monkeypatch, [_outputs_only("work_node_subnets")])
    assert op.status == "succeeded"
    assert applied == [None]
    assert op.message == "Infrastructure updated."


@pytest.mark.asyncio
async def test_an_update_with_no_output_changes_applies_nothing(session, admin_user, monkeypatch):
    op, applied, _ = await _run_check(session, admin_user, monkeypatch, [_outputs_only()])
    assert applied == []
    assert op.message == "Your infrastructure is up to date."


@pytest.mark.asyncio
async def test_a_failed_output_apply_fails_the_update_instead_of_reporting_up_to_date(session, admin_user, monkeypatch):
    op, applied, _ = await _run_check(
        session, admin_user, monkeypatch, [_outputs_only("work_node_subnets")], apply_status="failed"
    )
    assert applied == [None]
    assert op.status == "failed"
    assert op.message == "Recording compute outputs failed. Nothing else was applied."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "recover_on_retry",
        "read_fails",
        "missing_value",
        "drift_update",
        "drift_replace",
        "drift_delete",
        "applied_then_read_fails_and_retry",
        "blank",
        "null",
        "absent_value",
        "absent_key_retry",
        "missing_once",
        "unchanged_on_replan",
        "collector_role_missing",
    ],
)
async def test_an_update_advances_the_baseline_only_once_the_new_outputs_are_recorded(
    session, admin_user, monkeypatch, case
):
    """An output-only release is reconciled only when its outputs are read back and recorded. A failed or empty
    read, or a re-plan that now changes a resource, keeps the module pending (and says so) instead of reporting
    success; the next check then records the outputs. Terraform is simulated; the operation and baseline are real."""
    import json

    from app.platform.platform_config_service import PlatformConfigService
    from app.services import infrastructure_definitions as definitions
    from app.services import infrastructure_operations as ops

    await _seed(
        session,
        cloud_provider="aws",
        terraform_initialized="true",
        compute_deployed="true",
        storage_deployed="false",
        aws_work_node_subnet_id="subnet-a",
        aws_work_node_subnets="null",
    )
    await definitions.reconcile_notice(session, "2026.12.35")
    await session.commit()
    assert "compute" in (await definitions._pending(session))[0]
    published = json.dumps(
        {
            "version": 1,
            "vpc_id": "vpc-1",
            "subnets": [
                {"id": "subnet-a", "availability_zone": "us-west-1a"},
                {"id": "subnet-c", "availability_zone": "us-west-1c"},
            ],
        }
    )
    applied: list = []
    planned: list = []
    reads: list = []

    async def read(_s, module):
        reads.append(module)
        if case == "recover_on_retry" and len(reads) == 2:
            raise RuntimeError("output read failed once")
        if not applied:
            return {}
        if case in ("read_fails", "applied_then_read_fails_and_retry"):
            raise RuntimeError("could not read outputs")
        if case in ("missing_value", "absent_key_retry", "missing_once"):
            return {}
        if case == "blank":
            return {"work_node_subnets": {"value": ""}}
        if case == "null":
            return {"work_node_subnets": {"value": None}}
        if case == "absent_value":
            return {"work_node_subnets": {}}
        if case == "collector_role_missing":
            return {"work_node_subnets": {"value": published}}
        # This release's module always gives the workload log collector's role too (plan step 12).
        return {"work_node_subnets": {"value": published}, "workload_log_collector_role_arn": {"value": COLLECTOR_ROLE}}

    async def run_plan(s, uid, module_name, targets=None, **_kw):
        assert module_name == "compute"
        doc = _outputs_only("work_node_subnets") if not applied else _outputs_only()
        if planned and case == "unchanged_on_replan":
            doc = _outputs_only()  # the re-plan no longer shows the output change, but state still lacks it
        if planned and case.startswith("drift_"):
            doc = {
                **_plan([_resource("aws_subnet.public[1]", "aws_subnet", case.removeprefix("drift_"))]),
                "output_changes": ["work_node_subnets"],
            }
        planned.append(doc)
        run = TerraformRun(
            triggered_by_user_id=uid,
            action="plan",
            module_name=module_name,
            status="awaiting_confirmation",
            plan_json=doc,
            resources_planned=doc["total"],
        )
        s.add(run)
        await s.flush()
        return run

    async def run_apply(s, run_id, uid, targets=None):
        applied.append(targets)
        run = await s.get(TerraformRun, run_id)
        run.status = "completed"
        await s.flush()
        if False:  # pragma: no cover - makes this an async generator
            yield

    monkeypatch.setattr(TerraformExecutor, "run_plan", run_plan)
    monkeypatch.setattr(TerraformExecutor, "run_apply", run_apply)
    monkeypatch.setattr(TerraformExecutor, "read_module_outputs", read)
    uid = admin_user.id
    for _ in range(2 if case.endswith("retry") else 1):
        op_id, _ = await ops.accept(action="infrastructure_update", principal=ops.Principal(uid))
        await ops.run_operation(op_id, lambda h: infra_update_service.run_update_check(h, uid))
        session.expire_all()
        op = await ops.get_operation(session, op_id)
        await session.refresh(op)
    subnets = await PlatformConfigService.get(session, "aws_work_node_subnets")
    pending, _, destructive, _ = await definitions._pending(session)
    if case in ("normal", "recover_on_retry"):
        assert op.status == "succeeded"
        assert subnets == published
        assert not pending
        assert applied == [None]
    else:
        assert op.status != "succeeded"
        assert "compute" in pending + destructive
        if case == "collector_role_missing":
            # The subnets are recorded, but a required output (the collector's role) is not: still unfinished.
            assert op.error_category == "outputs_unrecorded"
        else:
            assert subnets != published
        assert "up to date" not in (op.message or "")
