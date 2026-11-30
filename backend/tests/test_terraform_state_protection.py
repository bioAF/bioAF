"""Every Terraform operation against remote state is protected before ``terraform init`` (plan 05.5).

Plan, apply, destroy and output reads all go through the state guard first; a blocked guard starts no
Terraform process at all. Foundation bootstrap uses temporary local state and is not guarded. A plan
records the remote state identity it was made against, and the apply refuses to run if another writer
changed that state (or the Terraform binary changed) since the plan.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app.models.component import TerraformRun
from app.services.terraform_executor import TerraformExecutor
from tests.support.terraform_cli import terraform_cli
from tests.test_terraform_executor import (
    _make_apply_output,
    _make_show_json_output,
    _mock_async_process,
    _mock_subprocess_run,
    _patch_work_dir,
    _seed_gcp_config,
    _seed_user,
)

BUCKET = "bioaf-tfstate-test"


def _state(serial=1, terraform_version="1.10.5"):
    return json.dumps(
        {"version": 4, "terraform_version": terraform_version, "serial": serial, "lineage": "l-1", "resources": []}
    ).encode()


async def _seed_state(terraform_state, module, data):
    await terraform_state.store.write_bytes(terraform_state.store.build_uri(BUCKET, f"{module}/default.tfstate"), data)


async def _manifests(terraform_state):
    objects = await terraform_state.store.list_objects(terraform_state.store.build_uri(BUCKET, "terraform-upgrades/"))
    return [o.storage_uri for o in objects if o.storage_uri.endswith("/manifest.json")]


class Recorder:
    """A fake Terraform CLI that records each subcommand it was asked to run."""

    def __init__(self, terraform_state, show=None):
        self.terraform_state, self.commands = terraform_state, []
        self.show = show or _make_show_json_output(1)

    def __call__(self, cmd, **kwargs):
        self.commands.append(cmd[1])
        if cmd[1] == "show":
            return _mock_subprocess_run(self.show)
        if cmd[1] == "output":
            return _mock_subprocess_run("{}")
        return _mock_subprocess_run("")


async def _blocked_reads(terraform_state, monkeypatch):
    async def forbidden(uri):
        raise PermissionError("403 Forbidden")

    monkeypatch.setattr(terraform_state.store, "inspect_object", forbidden)


@pytest.mark.asyncio
async def test_a_plan_backs_up_existing_state_before_terraform_init(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())
    cli = Recorder(terraform_state)
    manifests_before_init = []
    real_init = TerraformExecutor._run_init

    async def init(*args, **kwargs):
        manifests_before_init.append(len(await _manifests(terraform_state)))
        return await real_init(*args, **kwargs)

    with terraform_cli(side_effect=cli), _patch_work_dir(), patch.object(TerraformExecutor, "_run_init", init):
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")

    assert run.status == "awaiting_confirmation", run.error_message
    assert manifests_before_init == [1]
    recorded = (run.plan_json or {})["remote_state"]
    assert recorded["version"]
    assert recorded["binary"] == terraform_state.binary.token


@pytest.mark.asyncio
async def test_a_blocked_plan_runs_no_terraform(session, terraform_state, monkeypatch):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _blocked_reads(terraform_state, monkeypatch)
    cli = Recorder(terraform_state)

    with terraform_cli(side_effect=cli), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")

    assert run.status == "failed"
    assert "could not be read" in (run.error_message or "") and "storage" in (run.error_message or "")
    assert cli.commands == []


async def _approved_run(session, user_id, module="storage", plan_json=None):
    run = TerraformRun(
        triggered_by_user_id=user_id,
        action="plan",
        module_name=module,
        status="awaiting_confirmation",
        resources_planned=1,
        plan_json=plan_json if plan_json is not None else {"total": 1, "resources": []},
    )
    session.add(run)
    await session.flush()
    return run


async def _drain(gen):
    return [event async for event in gen]


@pytest.mark.asyncio
async def test_a_blocked_apply_starts_no_terraform_process(session, terraform_state, monkeypatch):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run = await _approved_run(session, user_id)
    await _blocked_reads(terraform_state, monkeypatch)
    cli = Recorder(terraform_state)

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec") as spawn:
            events = await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert not spawn.called and cli.commands == []
    assert run.status == "failed" and "could not be read" in (run.error_message or "")
    assert events[-1].event_type == "apply_error"


@pytest.mark.asyncio
async def test_an_apply_refuses_state_changed_since_its_plan(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state(serial=1))
    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")
    assert run.status == "awaiting_confirmation", run.error_message
    # External Terraform writes the state between the reviewed plan and its apply.
    await _seed_state(terraform_state, "storage", _state(serial=2))
    cli = Recorder(terraform_state)

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec") as spawn:
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert not spawn.called and "init" not in cli.commands
    assert run.status == "failed" and "changed since" in (run.error_message or "")


@pytest.mark.asyncio
async def test_an_apply_refuses_a_plan_made_by_another_terraform_binary(session, terraform_state):
    from app.services.terraform_state_guard import TerraformBinary

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())
    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")
    terraform_state.binary = TerraformBinary(version="1.17.3", sha256="d" * 64, path="/usr/local/bin/terraform")

    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec") as spawn:
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert not spawn.called
    assert run.status == "failed" and "plan again" in (run.error_message or "")


@pytest.mark.asyncio
async def test_an_apply_of_an_unchanged_plan_proceeds(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())
    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")

    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))):
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert run.status == "completed", run.error_message


@pytest.mark.asyncio
async def test_a_blocked_destroy_runs_no_terraform(session, terraform_state, monkeypatch):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _blocked_reads(terraform_state, monkeypatch)
    cli = Recorder(terraform_state)

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec") as spawn:
            events = await _drain(
                TerraformExecutor.run_destroy(session=session, user_id=user_id, module_name="compute")
            )

    assert not spawn.called and cli.commands == []
    assert events[-1].event_type == "apply_error" and "could not be read" in events[-1].message


@pytest.mark.asyncio
async def test_a_blocked_output_read_runs_no_terraform(session, terraform_state, monkeypatch):
    from app.exceptions import StateError

    await _seed_gcp_config(session, configured=True, initialized=True)
    await _blocked_reads(terraform_state, monkeypatch)
    cli = Recorder(terraform_state)

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with pytest.raises(StateError, match="could not be read"):
            await TerraformExecutor.read_module_outputs(session, "compute")
    assert cli.commands == []


@pytest.mark.asyncio
async def test_an_output_read_backs_up_state_first(session, terraform_state):
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "compute", _state())
    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        await TerraformExecutor.read_module_outputs(session, "compute")
    assert len(await _manifests(terraform_state)) == 1


@pytest.mark.asyncio
async def test_foundation_bootstrap_uses_local_state_and_is_not_guarded(session, terraform_state, monkeypatch):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=False)
    await _blocked_reads(terraform_state, monkeypatch)  # any guard call would block

    outputs = json.dumps({"state_bucket_name": {"value": BUCKET}, "backups_bucket_name": {"value": "b"}})

    def cli(cmd, **kwargs):
        if cmd[1] == "show":
            return _mock_subprocess_run(_make_show_json_output(1))
        if cmd[1] == "output":
            return _mock_subprocess_run(outputs)
        return _mock_subprocess_run("")

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))):
            events = await _drain(TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id))

    assert events[-1].event_type == "apply_complete", events[-1].message


# ---------------------------------------------------------------------------
# The reviewed state is bound to the plan file Terraform applies
# ---------------------------------------------------------------------------


async def _reviewed_plan(session, terraform_state, user_id):
    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")
    assert run.status == "awaiting_confirmation", run.error_message
    return run


@pytest.mark.asyncio
async def test_an_apply_refuses_state_written_after_its_check_but_before_its_plan_file(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state(serial=1))
    run = await _reviewed_plan(session, terraform_state, user_id)
    real_init = TerraformExecutor._run_init

    async def external_writer_during_init(*args, **kwargs):
        await _seed_state(terraform_state, "storage", _state(serial=2))
        return await real_init(*args, **kwargs)

    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        with patch.object(TerraformExecutor, "_run_init", external_writer_during_init):
            with patch(
                "asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))
            ) as spawn:
                await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert not spawn.called
    assert run.status == "failed" and "changed" in (run.error_message or "")


@pytest.mark.asyncio
async def test_an_apply_runs_the_saved_plan_file_made_against_the_reviewed_state(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())
    run = await _reviewed_plan(session, terraform_state, user_id)
    cli = Recorder(terraform_state)

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))) as spawn:
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert run.status == "completed", run.error_message
    # Terraform refuses a saved plan whose state changed after it was written (stale plan), so the check
    # below the plan file plus Terraform's own lock leave no window for another writer.
    assert cli.commands[:3] == ["init", "plan", "show"]
    args = spawn.call_args.args
    assert args[-1] == "tfplan" and "-auto-approve" not in args


@pytest.mark.asyncio
async def test_a_plan_whose_state_changed_while_it_was_planned_fails(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state(serial=1))
    real_init = TerraformExecutor._run_init

    async def external_writer_during_init(*args, **kwargs):
        await _seed_state(terraform_state, "storage", _state(serial=2))
        return await real_init(*args, **kwargs)

    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        with patch.object(TerraformExecutor, "_run_init", external_writer_during_init):
            run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")

    assert run.status == "failed" and "changed" in (run.error_message or "")


@pytest.mark.asyncio
async def test_a_plan_reviewed_before_the_state_check_existed_must_be_made_again(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())
    run = await _approved_run(session, user_id)  # no remote_state record: reviewed before this release
    cli = Recorder(terraform_state)

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec") as spawn:
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert not spawn.called and "init" not in cli.commands
    assert run.status == "failed" and "plan again" in (run.error_message or "")


def _empty_state_from_init():
    # What `terraform init` writes on Cloud Storage for a module with no state (seen live with 1.17.2).
    return json.dumps(
        {"version": 4, "terraform_version": "1.17.2", "serial": 1, "lineage": "l-new", "outputs": {}, "resources": []}
    ).encode()


@pytest.mark.asyncio
async def test_a_never_deployed_module_plans_and_applies_although_init_creates_an_empty_state(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    real_init = TerraformExecutor._run_init

    async def init_like_cloud_storage(*args, **kwargs):
        uri = terraform_state.store.build_uri(BUCKET, "storage/default.tfstate")
        try:
            await terraform_state.store.inspect_object(uri)
        except Exception:
            await _seed_state(terraform_state, "storage", _empty_state_from_init())
        return await real_init(*args, **kwargs)

    with patch.object(TerraformExecutor, "_run_init", init_like_cloud_storage):
        run = await _reviewed_plan(session, terraform_state, user_id)
        with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
            with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))):
                await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert run.status == "completed", run.error_message


@pytest.mark.asyncio
async def test_state_with_resources_appearing_during_a_first_plan_fails_it(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    real_init = TerraformExecutor._run_init

    async def external_writer_during_init(*args, **kwargs):
        body = json.loads(_state(serial=3))
        body["resources"] = [{"mode": "managed", "type": "google_storage_bucket", "name": "b", "instances": [{}]}]
        await _seed_state(terraform_state, "storage", json.dumps(body).encode())
        return await real_init(*args, **kwargs)

    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        with patch.object(TerraformExecutor, "_run_init", external_writer_during_init):
            run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")

    assert run.status == "failed" and "changed" in (run.error_message or "")


# ---------------------------------------------------------------------------
# The applied plan file carries only reviewed changes; destroy is bound like apply
# ---------------------------------------------------------------------------


def _show_with(action, before, after):
    plan = json.loads(_make_show_json_output(1))
    plan["resource_changes"][0]["change"] = {"actions": action, "before": before, "after": after}
    return json.dumps(plan)


def _state_with_bucket(serial=1):
    body = json.loads(_state(serial=serial))
    body["resources"] = [
        {"mode": "managed", "type": "google_storage_bucket", "name": "bucket_0", "instances": [{"attributes": {}}]}
    ]
    return json.dumps(body).encode()


async def _reviewed_update(session, terraform_state, user_id):
    await _seed_state(terraform_state, "storage", _state_with_bucket())
    reviewed = _show_with(["update"], {"labels": {"team": "old"}}, {"labels": {"team": "new"}})
    with terraform_cli(side_effect=Recorder(terraform_state, show=reviewed)), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")
    assert run.status == "awaiting_confirmation", run.error_message
    return run, reviewed


@pytest.mark.asyncio
async def test_an_apply_whose_fresh_plan_differs_from_the_review_is_refused(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run, _ = await _reviewed_update(session, terraform_state, user_id)
    # Same state object, but the plan Terraform would now apply deletes the bucket.
    delete = _show_with(["delete"], {"labels": {"team": "old"}}, None)

    with terraform_cli(side_effect=Recorder(terraform_state, show=delete)), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))) as spawn:
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert not spawn.called
    assert run.status == "failed" and "google_storage_bucket.bucket_0" in (run.error_message or "")
    assert "plan again" in run.error_message


@pytest.mark.asyncio
async def test_an_apply_whose_fresh_plan_matches_the_review_proceeds(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run, reviewed = await _reviewed_update(session, terraform_state, user_id)

    with terraform_cli(side_effect=Recorder(terraform_state, show=reviewed)), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))):
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert run.status == "completed", run.error_message


@pytest.mark.asyncio
async def test_a_destroy_refuses_state_written_while_it_was_planned(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state_with_bucket(serial=1))
    real_init = TerraformExecutor._run_init

    async def external_writer_during_init(*args, **kwargs):
        await _seed_state(terraform_state, "storage", _state_with_bucket(serial=2))
        return await real_init(*args, **kwargs)

    with terraform_cli(side_effect=Recorder(terraform_state)), _patch_work_dir():
        with patch.object(TerraformExecutor, "_run_init", external_writer_during_init):
            with patch(
                "asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))
            ) as spawn:
                events = await _drain(
                    TerraformExecutor.run_destroy(session=session, user_id=user_id, module_name="storage")
                )

    assert not spawn.called
    assert events[-1].event_type == "apply_error" and "changed" in events[-1].message


@pytest.mark.asyncio
async def test_a_destroy_applies_the_destroy_plan_file_it_checked(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state_with_bucket())
    cli = Recorder(terraform_state, show=_show_with(["delete"], {}, None))
    plans = []

    def record(cmd, **kwargs):
        if cmd[1] == "plan":
            plans.append(list(cmd))
        return cli(cmd, **kwargs)

    with terraform_cli(side_effect=record), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))) as spawn:
            events = await _drain(
                TerraformExecutor.run_destroy(session=session, user_id=user_id, module_name="storage")
            )

    assert events[-1].event_type == "apply_complete", events[-1].message
    assert cli.commands[:3] == ["init", "plan", "show"]
    args = spawn.call_args.args
    assert args[:2] == ("terraform", "apply") and args[-1] == "tfplan" and "-auto-approve" not in args
    assert ["terraform", "plan", "-destroy", "-out=tfplan"] == plans[0][:4]


# ---------------------------------------------------------------------------
# A plan bioAF cannot read is never treated as an empty plan
# ---------------------------------------------------------------------------

UNREADABLE_SHOW = ["not plan json", "  ", "[]", "null"]  # "  ": Recorder reads "" as its default plan


@pytest.mark.asyncio
@pytest.mark.parametrize("show", UNREADABLE_SHOW)
async def test_an_apply_whose_fresh_plan_cannot_be_read_is_refused(session, terraform_state, show):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())
    run = await _reviewed_plan(session, terraform_state, user_id)

    with terraform_cli(side_effect=Recorder(terraform_state, show=show)), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(1))) as spawn:
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert not spawn.called
    assert run.status == "failed" and "could not be read" in (run.error_message or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("show", UNREADABLE_SHOW)
async def test_a_plan_that_cannot_be_read_is_not_offered_for_review(session, terraform_state, show):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())

    with terraform_cli(side_effect=Recorder(terraform_state, show=show)), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")

    assert run.status == "failed" and "could not be read" in (run.error_message or "")


@pytest.mark.asyncio
async def test_a_real_no_op_plan_is_reviewed_and_applied(session, terraform_state):
    from pathlib import Path

    noop = (Path(__file__).parent / "fixtures" / "terraform_transcripts" / "1.17.2" / "noop.show.json").read_text()
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    await _seed_state(terraform_state, "storage", _state())
    with terraform_cli(side_effect=Recorder(terraform_state, show=noop)), _patch_work_dir():
        run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="storage")
    assert run.status == "awaiting_confirmation", run.error_message

    with terraform_cli(side_effect=Recorder(terraform_state, show=noop)), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(_make_apply_output(0))):
            await _drain(TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id))

    assert run.status == "completed", run.error_message
