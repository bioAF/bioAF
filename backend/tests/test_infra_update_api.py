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

    monkeypatch.setattr(infra_update_service, "_persist_module_outputs", persist)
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
    assert persisted.count("compute") >= 2  # recorded before the plan (as today) and again after the apply
    assert op.message == "Infrastructure updated."


@pytest.mark.asyncio
async def test_an_output_only_module_whose_replan_changes_a_resource_is_not_applied(session, admin_user, monkeypatch):
    """The untargeted apply runs only on a re-plan that still changes no resource: anything else waits for the
    next check (a resource change is applied only through the additive, targeted path)."""
    later = _plan([_resource("module.compute.aws_subnet.public[1]", "aws_subnet", "update")])
    op, applied, _ = await _run_check(
        session, admin_user, monkeypatch, [_outputs_only("work_node_subnets"), {**later, "output_changes": []}]
    )
    assert op.status == "succeeded"
    assert applied == []
    assert op.message == "Your infrastructure is up to date."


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
