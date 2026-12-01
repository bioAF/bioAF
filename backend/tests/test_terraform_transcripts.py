"""The executor reads real Terraform 1.10.5 and 1.17.2 output the same way (plan 05.5 stage B).

The fixtures are sanitized transcripts of bioAF's storage module, run on 2026-11-29 against disposable Cloud
Storage state with google provider 5.45.2 and fixed inputs: a create, a no-op plan, an in-place label change,
``output -json``, and (1.17.2) a partially failed apply where one bucket's update succeeded and another's was
refused by the API. Project, organization, billing and account identifiers are replaced.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.models.component import TerraformRun
from app.services.plan_parser import TerraformPlanParser
from app.services.terraform_executor import TerraformExecutor
from app.services.terraform_stream import diagnostics_message
from tests.support.terraform_cli import terraform_cli
from tests.support.terraform_state import reviewed
from tests.test_terraform_executor import (
    _mock_async_process,
    _mock_subprocess_run,
    _patch_work_dir,
    _seed_gcp_config,
    _seed_user,
)

FIXTURES = Path(__file__).parent / "fixtures" / "terraform_transcripts"
VERSIONS = ["1.10.5", "1.17.2"]


def _show(version: str, name: str) -> dict:
    return json.loads((FIXTURES / version / f"{name}.show.json").read_text())


def _lines(version: str, name: str) -> str:
    return (FIXTURES / version / f"{name}.apply.jsonl").read_text()


@pytest.mark.parametrize("version", VERSIONS)
def test_a_no_op_plan_parses_to_no_changes(version):
    plan = _show(version, "noop")
    assert plan["terraform_version"] == version
    parsed = TerraformPlanParser.parse(plan)
    assert parsed["total"] == 0 and parsed["resources"] == []


@pytest.mark.parametrize("version", VERSIONS)
def test_an_in_place_label_change_parses_to_one_update(version):
    parsed = TerraformPlanParser.parse(_show(version, "update"))
    assert parsed["change_count"] == 1 and parsed["add_count"] == 0 and parsed["destroy_count"] == 0
    assert [r["address"] for r in parsed["resources"]] == ["google_storage_bucket.ingest"]
    assert parsed["resources"][0]["action"] == "update"


def test_the_create_plan_parses_every_managed_resource():
    parsed = TerraformPlanParser.parse(_show("1.10.5", "create"))
    assert parsed["add_count"] == parsed["total"] == 20  # the live destroy also reported 20
    assert {r["action"] for r in parsed["resources"]} == {"create"}


def test_output_json_is_the_same_across_versions():
    old = json.loads((FIXTURES / "1.10.5" / "output.json").read_text())
    new = json.loads((FIXTURES / "1.17.2" / "output.json").read_text())
    assert old == new and old


def test_a_partial_apply_failure_surfaces_the_provider_error():
    lines = _lines("1.17.2", "partial").splitlines()
    assert "Invalid user label" in diagnostics_message(lines)


async def _apply(session, version: str, name: str, plan: dict):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    parsed = TerraformPlanParser.parse(plan)
    run = TerraformRun(
        triggered_by_user_id=user_id,
        action="plan",
        module_name="storage",
        status="awaiting_confirmation",
        resources_planned=parsed["total"],
        plan_json=reviewed(parsed, raw_plan=plan),
    )
    session.add(run)
    await session.flush()
    stdout = _lines(version, name)
    returncode = 1 if name == "partial" else 0

    def cli(cmd, **kwargs):
        # The apply plans again into its plan file; Terraform shows the same plan the review recorded.
        if cmd[1] == "show":
            return _mock_subprocess_run(json.dumps(plan))
        return _mock_subprocess_run("{}" if cmd[1] == "output" else "")

    with terraform_cli(side_effect=cli), _patch_work_dir():
        with patch("asyncio.create_subprocess_exec", return_value=_mock_async_process(stdout, returncode=returncode)):
            events = [e async for e in TerraformExecutor.run_apply(session=session, run_id=run.id, user_id=user_id)]
    return run, events


@pytest.mark.asyncio
@pytest.mark.parametrize("version", VERSIONS)
async def test_an_apply_transcript_drives_the_same_progress(session, version):
    run, events = await _apply(session, version, "update", _show(version, "update"))

    assert run.status == "completed", run.error_message
    assert run.resources_completed == 1
    assert run.completed_resources == ["google_storage_bucket.ingest"]
    assert [e.event_type for e in events][-1] == "apply_complete"
    assert any(e.event_type == "resource_complete" for e in events)


@pytest.mark.asyncio
async def test_the_create_transcript_counts_every_created_resource(session):
    run, events = await _apply(session, "1.10.5", "create", _show("1.10.5", "create"))
    assert run.status == "completed", run.error_message
    assert run.resources_completed == 20
    assert not any(addr.startswith("data.") for addr in run.completed_resources or [])


@pytest.mark.asyncio
async def test_a_partial_failure_transcript_records_what_applied_and_why_it_failed(session):
    run, events = await _apply(session, "1.17.2", "partial", _show("1.17.2", "update"))
    assert run.status == "failed"
    assert run.completed_resources == ["google_storage_bucket.raw"]
    assert "Invalid user label" in (run.error_message or "")
    assert events[-1].event_type == "apply_error"
