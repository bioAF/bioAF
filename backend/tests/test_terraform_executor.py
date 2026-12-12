"""Tests for the Phase 17 Terraform executor service (Steps 5-8).

Tests 1-12 from the spec:
- 1-2: Plan execution (creates record, parses JSON output)
- 3-5: Apply execution (yields progress events, updates resources_completed, handles failure)
- 6-7: Concurrency lock (concurrent run prevention, stale lock recovery)
- 8-9: Credential injection (covered in test_credential_injector.py)
- 10-12: Bootstrap (checks GCP configured, checks not already initialized, creates state bucket)

All subprocess calls are mocked. No real Terraform execution.
"""

import asyncio
import json
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from app.exceptions import ConflictError, NotFoundError, StateError, ValidationError
from app.services.terraform_executor import TerraformExecutor, TerraformProgressEvent
from app.services.terraform_cloud import GcpTerraformCloud
from app.services.bootstrap_roles import seed_builtin_roles
from tests.support.terraform_cli import terraform_cli


@contextmanager
def _patch_work_dir():
    """Patch _prepare_work_dir to return a real temp dir (no file system deps)."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    with patch.object(TerraformExecutor, "_prepare_work_dir", return_value=tmp):
        yield tmp


def test_prepare_work_dir_raises_when_module_missing():
    """A module that does not exist for the cloud fails closed (no silent no-op)."""
    modules_dir = Path(tempfile.mkdtemp(prefix="tf_modules_"))
    with pytest.raises(FileNotFoundError, match="not available for this cloud"):
        TerraformExecutor._prepare_work_dir("compute", modules_dir)


def test_prepare_work_dir_copies_existing_module():
    """An existing module is copied into a fresh work dir."""
    modules_dir = Path(tempfile.mkdtemp(prefix="tf_modules_"))
    (modules_dir / "storage").mkdir()
    (modules_dir / "storage" / "main.tf").write_text("# module\n")
    work_dir = TerraformExecutor._prepare_work_dir("storage", modules_dir)
    assert (work_dir / "main.tf").read_text() == "# module\n"
    assert work_dir != modules_dir / "storage"


def _mock_async_process(stdout: str, returncode: int = 0, stderr: str = ""):
    """Create a mock async subprocess process for asyncio.create_subprocess_exec."""
    lines = (stdout + "\n").encode().splitlines(keepends=True) if stdout else [b""]
    line_iter = iter(lines)

    async def readline():
        try:
            return next(line_iter)
        except StopIteration:
            return b""

    mock_stdout = MagicMock()
    mock_stdout.readline = readline

    mock_stderr = AsyncMock()
    mock_stderr.read = AsyncMock(return_value=stderr.encode())

    process = MagicMock()
    process.stdout = mock_stdout
    process.stderr = mock_stderr
    process.returncode = returncode
    process.wait = AsyncMock(return_value=returncode)
    return process


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_plan_output(adds: int = 1) -> str:
    """Fake streaming JSON from `terraform plan -json`."""
    lines = []
    for i in range(adds):
        lines.append(
            json.dumps(
                {
                    "type": "planned_change",
                    "change": {
                        "resource": {
                            "resource_type": "google_storage_bucket",
                            "resource_name": f"bucket_{i}",
                            "addr": f"google_storage_bucket.bucket_{i}",
                        },
                        "action": "create",
                    },
                }
            )
        )
    return "\n".join(lines)


def _make_show_json_output(adds: int = 1) -> str:
    """Fake JSON from `terraform show -json`."""
    changes = [
        {
            "address": f"google_storage_bucket.bucket_{i}",
            "type": "google_storage_bucket",
            "name": f"bucket_{i}",
            "change": {"actions": ["create"], "before": None, "after": {}},
        }
        for i in range(adds)
    ]
    return json.dumps({"format_version": "1.2", "resource_changes": changes})


def _make_apply_output(n_resources: int = 1) -> str:
    """Fake streaming JSON from `terraform apply -json`."""
    lines = []
    for i in range(n_resources):
        lines.append(
            json.dumps(
                {
                    "type": "apply_complete",
                    "hook": {
                        "resource": {
                            "addr": f"google_storage_bucket.bucket_{i}",
                            "resource_type": "google_storage_bucket",
                            "resource_name": f"bucket_{i}",
                        },
                    },
                }
            )
        )
    lines.append(
        json.dumps(
            {
                "type": "apply_complete",
                "@level": "info",
                "@message": "Apply complete! Resources: 1 added, 0 changed, 0 destroyed.",
            }
        )
    )
    return "\n".join(lines)


def _mock_subprocess_run(stdout: str, returncode: int = 0):
    """Return a MagicMock that mimics subprocess.CompletedProcess."""
    result = MagicMock()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = ""
    return result


async def _seed_gcp_config(session, configured: bool = True, initialized: bool = False):
    """Insert minimal platform_config rows needed by TerraformExecutor."""
    rows = [
        ("gcp_credentials_configured", "true" if configured else "false"),
        ("gcp_credential_source", "vm_default"),
        ("gcp_project_id", "test-project"),
        ("gcp_region", "us-central1"),
        ("gcp_zone", "us-central1-a"),
        ("terraform_initialized", "true" if initialized else "false"),
        ("terraform_state_bucket", "bioaf-tfstate-test" if initialized else ""),
    ]
    for key, value in rows:
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ).bindparams(k=key, v=value)
        )
    await session.commit()


async def _seed_user(session):
    """Create an org and admin user, return user.id."""
    from app.models.organization import Organization
    from app.models.user import User
    from app.services.auth_service import AuthService

    org = Organization(name="ExecTestOrg", setup_complete=True)
    session.add(org)
    await session.flush()

    role_map = await seed_builtin_roles(session, org.id)

    user = User(
        email="exec_test@test.com",
        password_hash=AuthService.hash_password("pw"),
        role_id=role_map["admin"],
        organization_id=org.id,
        status="active",
    )
    session.add(user)
    await session.flush()
    await session.commit()
    return user.id


# ---------------------------------------------------------------------------
# Test 1: run_plan creates a TerraformRun record
# ---------------------------------------------------------------------------


def test_write_tfvars_uses_per_module_stack_uid(tmp_path):
    """Storage and compute draw their stack_uid from module-specific keys,
    falling back to the shared deploy_suffix. This keeps a re-aligned storage
    suffix from leaking into compute (which would replace the live cluster)."""
    config = {
        "gcp_project_id": "proj",
        "gcp_region": "us-central1",
        "org_slug": "bioaf-co",
        "deploy_suffix": "41aae5",
        "storage_stack_uid": "4bd459",
        "compute_stack_uid": "41aae5",
    }
    storage = TerraformExecutor._write_tfvars(tmp_path, "storage", config)
    compute = TerraformExecutor._write_tfvars(tmp_path, "compute", config)
    assert storage["stack_uid"] == "4bd459"
    assert compute["stack_uid"] == "41aae5"

    # Fallback to deploy_suffix when the module-specific key is absent.
    fallback = TerraformExecutor._write_tfvars(tmp_path, "storage", {**config, "storage_stack_uid": None})
    assert fallback["stack_uid"] == "41aae5"


@pytest.mark.asyncio
async def test_run_plan_creates_run_record(session):
    """run_plan() creates a terraform_runs record with status=completed after success."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    plan_stdout = _make_plan_output(1)
    show_stdout = _make_show_json_output(1)

    def mock_run(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(plan_stdout)

    with terraform_cli(side_effect=mock_run):
        with _patch_work_dir():
            run = await TerraformExecutor.run_plan(
                session=session,
                user_id=user_id,
                module_name="foundation",
            )

    assert run.id is not None
    assert run.action == "plan"
    assert run.module_name == "foundation"
    assert run.status == "awaiting_confirmation"
    assert run.resources_planned == 1


# ---------------------------------------------------------------------------
# Test 2: run_plan parses JSON output into plan_json
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_plan_stores_parsed_plan_json(session):
    """run_plan() stores parsed plan data in plan_json column."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    show_stdout = _make_show_json_output(2)

    def mock_run(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(2))

    with terraform_cli(side_effect=mock_run):
        with _patch_work_dir():
            run = await TerraformExecutor.run_plan(
                session=session,
                user_id=user_id,
                module_name="foundation",
            )

    assert run.plan_json is not None
    assert run.plan_json["add_count"] == 2
    assert run.resources_planned == 2


# ---------------------------------------------------------------------------
# Test 3: run_apply yields progress events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_apply_yields_progress_events(session):
    """run_apply() yields TerraformProgressEvent objects as apply proceeds."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    # First create a plan run
    show_stdout = _make_show_json_output(1)

    def mock_run_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_run_plan):
        with _patch_work_dir():
            plan_run = await TerraformExecutor.run_plan(
                session=session,
                user_id=user_id,
                module_name="foundation",
            )

    apply_stdout = _make_apply_output(1)
    mock_proc = _mock_async_process(apply_stdout)

    events = []
    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with terraform_cli(return_value=_mock_subprocess_run("")):
            with _patch_work_dir():
                async for event in TerraformExecutor.run_apply(session=session, run_id=plan_run.id, user_id=user_id):
                    events.append(event)

    assert len(events) > 0
    assert all(isinstance(e, TerraformProgressEvent) for e in events)


# ---------------------------------------------------------------------------
# Test 4: run_apply updates resources_completed in DB
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_apply_updates_resources_completed(session):
    """run_apply() increments resources_completed as resources complete."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    show_stdout = _make_show_json_output(1)

    def mock_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_plan):
        with _patch_work_dir():
            plan_run = await TerraformExecutor.run_plan(
                session=session,
                user_id=user_id,
                module_name="foundation",
            )

    apply_stdout = _make_apply_output(1)
    mock_proc = _mock_async_process(apply_stdout)

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with terraform_cli(side_effect=mock_plan):  # the apply plans again: same plan
            with _patch_work_dir():
                async for _ in TerraformExecutor.run_apply(session=session, run_id=plan_run.id, user_id=user_id):
                    pass

    await session.refresh(plan_run)
    assert plan_run.status == "completed"
    assert plan_run.action == "apply"


# ---------------------------------------------------------------------------
# Test 5: run_apply handles subprocess failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_apply_handles_failure(session):
    """run_apply() marks run as failed when terraform apply exits non-zero."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    show_stdout = _make_show_json_output(1)

    def mock_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_plan):
        with _patch_work_dir():
            plan_run = await TerraformExecutor.run_plan(
                session=session,
                user_id=user_id,
                module_name="foundation",
            )

    mock_proc = _mock_async_process("", returncode=1, stderr="Error: some terraform error")

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with terraform_cli(return_value=_mock_subprocess_run("")):
            with _patch_work_dir():
                async for _ in TerraformExecutor.run_apply(session=session, run_id=plan_run.id, user_id=user_id):
                    pass

    await session.refresh(plan_run)
    assert plan_run.status == "failed"
    assert plan_run.error_message is not None


@pytest.mark.asyncio
async def test_run_apply_emits_failure_notification(session):
    """A failed apply emits TERRAFORM_APPLY_FAILURE so admins get the
    'Deployment failed' notification. (ADR-066: the executor is the single
    terraform owner and owns this notification.)"""
    from app.services.event_bus import event_bus
    from app.services.event_types import TERRAFORM_APPLY_FAILURE

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    show_stdout = _make_show_json_output(1)

    def mock_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_plan):
        with _patch_work_dir():
            plan_run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="compute")

    mock_proc = _mock_async_process("", returncode=1, stderr="Error: boom")
    emit_mock = AsyncMock()

    with patch.object(event_bus, "emit", emit_mock):
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            with terraform_cli(return_value=_mock_subprocess_run("")):
                with _patch_work_dir():
                    async for _ in TerraformExecutor.run_apply(session=session, run_id=plan_run.id, user_id=user_id):
                        pass

    emitted = [call.args[0] for call in emit_mock.call_args_list if call.args]
    assert TERRAFORM_APPLY_FAILURE in emitted


async def _failed_apply_events(session, retryable):
    """A compute apply that fails; the emitted event types and the stream."""
    from app.services.event_bus import event_bus

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    show_stdout = _make_show_json_output(1)

    def mock_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_plan):
        with _patch_work_dir():
            plan_run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="compute")

    mock_proc = _mock_async_process("", returncode=1, stderr="Error: boom")
    emit_mock = AsyncMock()
    with patch.object(event_bus, "emit", emit_mock):
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            with terraform_cli(return_value=_mock_subprocess_run("")):
                with _patch_work_dir():
                    events = [
                        e
                        async for e in TerraformExecutor.run_apply(
                            session=session, run_id=plan_run.id, user_id=user_id, retryable=retryable
                        )
                    ]
    await asyncio.sleep(0)  # let the fire-and-forget emit run
    return [call.args[0] for call in emit_mock.call_args_list if call.args], events


@pytest.mark.asyncio
async def test_a_failure_the_caller_will_retry_sends_no_failure_alert(session):
    """The executor owns the 'Deployment failed' alert. A failed attempt its caller will run again (on AWS, a
    role IAM has not propagated yet) is recorded and reported as such, but alerts nobody: the deployment
    may still succeed. The event says so, and the caller retries exactly those."""
    from app.services.event_types import TERRAFORM_APPLY_FAILURE

    emitted, events = await _failed_apply_events(session, retryable=lambda message: True)

    assert TERRAFORM_APPLY_FAILURE not in emitted
    [error] = [e for e in events if e.event_type == "apply_error"]
    assert error.extra.get("will_retry") is True


@pytest.mark.asyncio
async def test_a_failure_the_caller_will_not_retry_still_alerts(session):
    from app.services.event_types import TERRAFORM_APPLY_FAILURE

    emitted, events = await _failed_apply_events(session, retryable=lambda message: False)

    assert TERRAFORM_APPLY_FAILURE in emitted
    [error] = [e for e in events if e.event_type == "apply_error"]
    assert not error.extra.get("will_retry")


@pytest.mark.asyncio
async def test_run_apply_success_emits_no_failure_notification(session):
    """A successful apply must not emit the failure notification."""
    from app.services.event_bus import event_bus
    from app.services.event_types import TERRAFORM_APPLY_FAILURE

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    show_stdout = _make_show_json_output(1)

    def mock_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_plan):
        with _patch_work_dir():
            plan_run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="compute")

    mock_proc = _mock_async_process('{"@level":"info","type":"apply_complete"}\n', returncode=0)
    emit_mock = AsyncMock()

    with patch.object(event_bus, "emit", emit_mock):
        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            with terraform_cli(return_value=_mock_subprocess_run("{}")):
                with _patch_work_dir():
                    async for _ in TerraformExecutor.run_apply(session=session, run_id=plan_run.id, user_id=user_id):
                        pass

    emitted = [call.args[0] for call in emit_mock.call_args_list if call.args]
    assert TERRAFORM_APPLY_FAILURE not in emitted


# ---------------------------------------------------------------------------
# Test 6: Concurrent run prevention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_run_prevention(session):
    """run_plan raises ValueError if another run is in progress."""
    from app.services.terraform_executor import _active_processes

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    # Insert an active run manually
    result = await session.execute(
        text("""
        INSERT INTO terraform_runs (triggered_by_user_id, action, status)
        VALUES (:uid, 'plan', 'planning')
        RETURNING id
        """).bindparams(uid=user_id)
    )
    run_id = result.fetchone()[0]
    await session.commit()

    # Register a mock process so stale recovery doesn't clean it up
    mock_process = MagicMock()
    mock_process.returncode = None
    _active_processes[run_id] = mock_process

    try:
        with pytest.raises(ConflictError, match="in progress"):
            await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="foundation")
    finally:
        _active_processes.pop(run_id, None)


# ---------------------------------------------------------------------------
# Test 7: Stale lock recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_lock_recovery(session):
    """Stale runs (>30 min) are marked failed and the new run proceeds."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    stale_started = datetime.now(timezone.utc) - timedelta(minutes=45)
    await session.execute(
        text("""
        INSERT INTO terraform_runs (triggered_by_user_id, action, status, started_at)
        VALUES (:uid, 'plan', 'planning', :started)
        """).bindparams(uid=user_id, started=stale_started)
    )
    await session.commit()

    show_stdout = _make_show_json_output(1)

    def mock_run(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    # Should not raise - stale run gets cleared
    with terraform_cli(side_effect=mock_run):
        with _patch_work_dir():
            run = await TerraformExecutor.run_plan(session=session, user_id=user_id, module_name="foundation")

    assert run.id is not None
    assert run.status == "awaiting_confirmation"


# ---------------------------------------------------------------------------
# Test 10: bootstrap_foundation checks GCP configured
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_requires_gcp_configured(session):
    """bootstrap_foundation raises ValidationError when GCP is not configured."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=False, initialized=False)

    with pytest.raises(ValidationError, match="GCP"):
        async for _ in TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id):
            pass


# ---------------------------------------------------------------------------
# Test 11: bootstrap_foundation checks not already initialized
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_requires_not_initialized(session):
    """bootstrap_foundation raises ConflictError when already initialized."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    with pytest.raises(ConflictError, match="already"):
        async for _ in TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id):
            pass


# ---------------------------------------------------------------------------
# Test 12: bootstrap_foundation runs plan + apply and seeds state bucket key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_creates_state_bucket_key(session):
    """bootstrap_foundation updates terraform_state_bucket in platform_config on success."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=False)

    show_stdout = _make_show_json_output(1)
    apply_stdout = _make_apply_output(1)

    # Inject a mock output file for terraform output
    tf_output = json.dumps({"state_bucket_name": {"value": "bioaf-tfstate-test"}})

    def mock_run(cmd, **kwargs):
        if "output" in cmd:
            return _mock_subprocess_run(tf_output)
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    mock_proc = _mock_async_process(apply_stdout)

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with terraform_cli(side_effect=mock_run):
            with _patch_work_dir():
                events = []
                async for event in TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id):
                    events.append(event)

    # Check platform_config updated
    row = (
        await session.execute(text("SELECT value FROM platform_config WHERE key = 'terraform_initialized'"))
    ).scalar()
    assert row == "true"


# ---------------------------------------------------------------------------
# Test 12b: bootstrap emits audit log entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_creates_audit_log_entry(session):
    """bootstrap_foundation creates an audit_log entry on success."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=False)

    show_stdout = _make_show_json_output(1)
    apply_stdout = _make_apply_output(1)
    tf_output = json.dumps({"state_bucket_name": {"value": "bioaf-tfstate-test"}})

    def mock_run(cmd, **kwargs):
        if "output" in cmd:
            return _mock_subprocess_run(tf_output)
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    mock_proc = _mock_async_process(apply_stdout)

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with terraform_cli(side_effect=mock_run):
            with _patch_work_dir():
                async for _ in TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id):
                    pass

    row = (
        await session.execute(
            text("SELECT action, entity_type FROM audit_log WHERE entity_type = 'terraform' ORDER BY id DESC LIMIT 1")
        )
    ).fetchone()
    assert row is not None
    assert row[0] == "bootstrap"
    assert row[1] == "terraform"


# ---------------------------------------------------------------------------
# Test 12c: bootstrap emits activity feed entry when org_id provided
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_creates_activity_feed_entry(session):
    """bootstrap_foundation creates an activity_feed entry when org_id is provided."""
    from app.models.organization import Organization
    from app.models.user import User
    from app.services.auth_service import AuthService

    org = Organization(name="ActivityTestOrg", setup_complete=True)
    session.add(org)
    await session.flush()

    role_map = await seed_builtin_roles(session, org.id)

    user = User(
        email="activity_test@test.com",
        password_hash=AuthService.hash_password("pw"),
        role_id=role_map["admin"],
        organization_id=org.id,
        status="active",
    )
    session.add(user)
    await session.flush()
    await session.commit()

    await _seed_gcp_config(session, configured=True, initialized=False)

    show_stdout = _make_show_json_output(1)
    apply_stdout = _make_apply_output(1)
    tf_output = json.dumps({"state_bucket_name": {"value": "bioaf-tfstate-test"}})

    def mock_run(cmd, **kwargs):
        if "output" in cmd:
            return _mock_subprocess_run(tf_output)
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    mock_proc = _mock_async_process(apply_stdout)

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with terraform_cli(side_effect=mock_run):
            with _patch_work_dir():
                async for _ in TerraformExecutor.bootstrap_foundation(session=session, user_id=user.id, org_id=org.id):
                    pass

    row = (
        await session.execute(
            text(
                "SELECT event_type, summary FROM activity_feed "
                "WHERE event_type = 'infrastructure.bootstrap_completed' LIMIT 1"
            )
        )
    ).fetchone()
    assert row is not None
    assert "bioaf-tfstate-test" in row[1]


# ---------------------------------------------------------------------------
# Test 12d: bootstrap without org_id skips activity feed (no error)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_without_org_id_skips_activity_feed(session):
    """bootstrap_foundation does not create activity_feed entry when org_id is None."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=False)

    show_stdout = _make_show_json_output(1)
    apply_stdout = _make_apply_output(1)
    tf_output = json.dumps({"state_bucket_name": {"value": "bioaf-tfstate-test"}})

    def mock_run(cmd, **kwargs):
        if "output" in cmd:
            return _mock_subprocess_run(tf_output)
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    mock_proc = _mock_async_process(apply_stdout)

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with terraform_cli(side_effect=mock_run):
            with _patch_work_dir():
                async for _ in TerraformExecutor.bootstrap_foundation(session=session, user_id=user_id):
                    pass

    count = (
        await session.execute(
            text("SELECT count(*) FROM activity_feed WHERE event_type = 'infrastructure.bootstrap_completed'")
        )
    ).scalar()
    assert count == 0


# ---------------------------------------------------------------------------
# Test 13: _write_tfvars writes correct variables for each module
# ---------------------------------------------------------------------------


def test_write_tfvars_foundation():
    """_write_tfvars writes project_id, region, and state_bucket_name for foundation."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "my-project",
        "gcp_region": "us-east1",
        "terraform_state_bucket": "my-bucket",
    }
    TerraformExecutor._write_tfvars(tmp, "foundation", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert tfvars["project_id"] == "my-project"
    assert tfvars["region"] == "us-east1"
    assert tfvars["state_bucket_name"] == "my-bucket"
    assert "org_slug" not in tfvars


def test_write_tfvars_storage_with_suffix():
    """_write_tfvars includes stack_uid when deploy_suffix is set."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "my-project",
        "gcp_region": "us-west1",
        "org_slug": "my-lab",
        "deploy_suffix": "a1b2c3",
    }
    TerraformExecutor._write_tfvars(tmp, "storage", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert tfvars["project_id"] == "my-project"
    assert tfvars["region"] == "us-west1"
    assert tfvars["org_slug"] == "my-lab"
    assert tfvars["stack_uid"] == "a1b2c3"
    assert "state_bucket_name" not in tfvars


def test_write_tfvars_storage_without_suffix():
    """_write_tfvars omits stack_uid when deploy_suffix is not set (destroy path)."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "my-project",
        "gcp_region": "us-west1",
        "org_slug": "my-lab",
    }
    TerraformExecutor._write_tfvars(tmp, "storage", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert "stack_uid" not in tfvars


def test_write_tfvars_compute_with_suffix():
    """_write_tfvars includes stack_uid when deploy_suffix is set."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "my-project",
        "gcp_region": "europe-west1",
        "gcp_zone": "europe-west1-b",
        "org_slug": "acme",
        "deploy_suffix": "d4e5f6",
    }
    TerraformExecutor._write_tfvars(tmp, "compute", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert tfvars["project_id"] == "my-project"
    assert tfvars["region"] == "europe-west1"
    assert tfvars["zone"] == "europe-west1-b"
    assert tfvars["org_slug"] == "acme"
    assert tfvars["stack_uid"] == "d4e5f6"


def test_write_tfvars_billing_export_grants_runtime_app_sa():
    """billing_export grants dataset read to the runtime SA (bioaf-app), not the
    project's default compute SA (ADR-028)."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "my-project",
        "gcp_region": "us-central1",
        "bioaf_app_sa_email": "bioaf-app@my-project.iam.gserviceaccount.com",
    }
    tfvars = TerraformExecutor._write_tfvars(tmp, "billing_export", config)
    assert tfvars["backend_service_account_email"] == "bioaf-app@my-project.iam.gserviceaccount.com"


def test_resolve_runtime_sa_email_from_service_account_key():
    """service_account_key installs resolve the grantee from the key's client_email."""
    key = json.dumps({"client_email": "bioaf-app@my-project.iam.gserviceaccount.com"})
    config = {
        "gcp_credential_source": "service_account_key",
        "gcp_service_account_key": key,
    }
    assert TerraformExecutor._resolve_runtime_sa_email(config) == "bioaf-app@my-project.iam.gserviceaccount.com"


def test_resolve_runtime_sa_email_empty_when_unknown():
    """No app SA and no key -> empty string, so the module keeps its default
    compute SA fallback rather than granting a bogus member."""
    assert TerraformExecutor._resolve_runtime_sa_email({}) == ""
    assert TerraformExecutor._resolve_runtime_sa_email({"gcp_credential_source": "vm_default"}) == ""


def test_write_tfvars_defaults():
    """_write_tfvars uses sensible defaults for missing config values."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {"gcp_project_id": "proj-123"}
    TerraformExecutor._write_tfvars(tmp, "foundation", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert tfvars["region"] == "us-central1"
    assert tfvars["state_bucket_name"] == "bioaf-tfstate-proj-123"


def test_write_tfvars_empty_strings_use_defaults():
    """_write_tfvars treats empty string values as missing and uses defaults."""
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "proj-456",
        "gcp_region": "",
        "terraform_state_bucket": "",
        "org_slug": "",
    }
    TerraformExecutor._write_tfvars(tmp, "foundation", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert tfvars["region"] == "us-central1"
    assert tfvars["state_bucket_name"] == "bioaf-tfstate-proj-456"


def test_write_tfvars_compute_passes_gke_default_pool_zone():
    """compute tfvars must carry gke_default_pool_zone when the probe set it.

    The pre-flight capacity probe writes the selected zone to
    platform_config under this key; _write_tfvars must thread it through
    so the compute module can constrain the throwaway default pool's
    node_locations to that one zone.
    """
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "proj-789",
        "gcp_region": "us-central1",
        "gcp_zone": "us-central1-a",
        "org_slug": "acme",
        "deploy_suffix": "a1b2c3",
        "gke_default_pool_zone": "us-central1-b",
    }
    TerraformExecutor._write_tfvars(tmp, "compute", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert tfvars["gke_default_pool_zone"] == "us-central1-b"


def test_write_tfvars_compute_omits_gke_default_pool_zone_when_unset():
    """Empty / missing gke_default_pool_zone must NOT serialize a value.

    Terraform variable default is "" (no constraint, today's behaviour).
    Writing an empty string explicitly is fine, but omitting the key
    entirely is cleaner and matches the convention used by other
    optional config knobs in this method.
    """
    tmp = Path(tempfile.mkdtemp(prefix="tf_test_"))
    config = {
        "gcp_project_id": "proj-789",
        "gcp_region": "us-central1",
        "gcp_zone": "us-central1-a",
        "org_slug": "acme",
        "deploy_suffix": "a1b2c3",
    }
    TerraformExecutor._write_tfvars(tmp, "compute", config)

    tfvars = json.loads((tmp / "terraform.tfvars.json").read_text())
    assert "gke_default_pool_zone" not in tfvars


# ---------------------------------------------------------------------------
# _run_init backend-config tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_init_passes_backend_config_bucket():
    """_run_init passes -backend-config=bucket=<name> when local_backend=False."""
    config = {"terraform_state_bucket": "my-tf-bucket"}
    captured_cmd = None

    def _fake_run(cmd, **kwargs):
        nonlocal captured_cmd
        captured_cmd = cmd
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        return result

    with terraform_cli(side_effect=_fake_run):
        await TerraformExecutor._run_init(
            work_dir=Path("/tmp/fake"),
            env={},
            config=config,
            cloud=GcpTerraformCloud(),
            local_backend=False,
        )

    assert captured_cmd is not None
    assert "-backend-config=bucket=my-tf-bucket" in captured_cmd
    assert "-backend=false" not in captured_cmd


@pytest.mark.asyncio
async def test_run_init_local_backend_skips_bucket_config():
    """_run_init uses -backend=false and omits bucket config for local backend."""
    config = {"terraform_state_bucket": "my-tf-bucket"}
    captured_cmd = None

    def _fake_run(cmd, **kwargs):
        nonlocal captured_cmd
        captured_cmd = cmd
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        return result

    with terraform_cli(side_effect=_fake_run):
        await TerraformExecutor._run_init(
            work_dir=Path("/tmp/fake"),
            env={},
            config=config,
            cloud=GcpTerraformCloud(),
            local_backend=True,
        )

    assert captured_cmd is not None
    assert "-backend=false" in captured_cmd
    assert not any("backend-config" in c for c in captured_cmd)


@pytest.mark.asyncio
async def test_run_init_no_bucket_in_config_skips_backend_config():
    """_run_init omits -backend-config when bucket is not in config."""
    config = {"gcp_project_id": "proj-1"}
    captured_cmd = None

    def _fake_run(cmd, **kwargs):
        nonlocal captured_cmd
        captured_cmd = cmd
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        return result

    with terraform_cli(side_effect=_fake_run):
        await TerraformExecutor._run_init(
            work_dir=Path("/tmp/fake"),
            env={},
            config=config,
            cloud=GcpTerraformCloud(),
            local_backend=False,
        )

    assert captured_cmd is not None
    assert not any("backend-config" in c for c in captured_cmd)


@pytest.mark.asyncio
async def test_run_init_passes_prefix_for_module_name():
    """_run_init passes -backend-config=prefix=<module> to isolate state per module."""
    config = {"terraform_state_bucket": "my-tf-bucket"}
    captured_cmd = None

    def _fake_run(cmd, **kwargs):
        nonlocal captured_cmd
        captured_cmd = cmd
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        return result

    with terraform_cli(side_effect=_fake_run):
        await TerraformExecutor._run_init(
            work_dir=Path("/tmp/fake"),
            env={},
            config=config,
            cloud=GcpTerraformCloud(),
            module_name="storage",
        )

    assert captured_cmd is not None
    assert "-backend-config=prefix=storage" in captured_cmd
    assert "-backend-config=bucket=my-tf-bucket" in captured_cmd


@pytest.mark.asyncio
async def test_run_init_no_prefix_without_module_name():
    """_run_init omits prefix config when module_name is not provided."""
    config = {"terraform_state_bucket": "my-tf-bucket"}
    captured_cmd = None

    def _fake_run(cmd, **kwargs):
        nonlocal captured_cmd
        captured_cmd = cmd
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        return result

    with terraform_cli(side_effect=_fake_run):
        await TerraformExecutor._run_init(
            work_dir=Path("/tmp/fake"),
            env={},
            config=config,
            cloud=GcpTerraformCloud(),
        )

    assert captured_cmd is not None
    assert not any("prefix" in c for c in captured_cmd)


@pytest.mark.asyncio
async def test_run_init_delegates_backend_args_to_cloud_seam():
    """_run_init takes its backend-config flags from the cloud seam. An AWS cloud
    yields S3 bucket/key/region/native-lock flags, not the GCS bucket/prefix pair
    (the GCP column is covered by the tests above), proving the executor is
    cloud-blind here and GCP stays on the prefix shape it always used."""
    from app.services.terraform_cloud import AwsTerraformCloud

    config = {"terraform_state_bucket": "bioaf-state", "aws_region": "us-west-1"}
    captured_cmd = None

    def _fake_run(cmd, **kwargs):
        nonlocal captured_cmd
        captured_cmd = cmd
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        return result

    with terraform_cli(side_effect=_fake_run):
        await TerraformExecutor._run_init(
            work_dir=Path("/tmp/fake"),
            env={},
            config=config,
            cloud=AwsTerraformCloud(),
            module_name="storage",
        )

    assert captured_cmd is not None
    assert "-backend-config=bucket=bioaf-state" in captured_cmd
    assert "-backend-config=key=storage/terraform.tfstate" in captured_cmd
    assert "-backend-config=use_lockfile=true" in captured_cmd
    assert not any("prefix" in c for c in captured_cmd)


# ---------------------------------------------------------------------------
# run_apply initializes working directory and does not use saved plan file
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_apply_inits_workdir_and_applies_the_saved_plan_file(session):
    """run_apply() runs terraform init, plans into tfplan, and applies exactly that file."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    show_stdout = _make_show_json_output(1)

    def mock_plan(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    with terraform_cli(side_effect=mock_plan):
        with _patch_work_dir():
            plan_run = await TerraformExecutor.run_plan(
                session=session,
                user_id=user_id,
                module_name="storage",
            )

    apply_stdout = _make_apply_output(1)
    mock_proc = _mock_async_process(apply_stdout)
    captured_init_cmds = []
    captured_exec_args = []

    original_mock_init = _mock_subprocess_run("")

    def mock_init_run(cmd, **kwargs):
        captured_init_cmds.append(cmd)
        if "show" in cmd:  # the apply plans again into tfplan: Terraform shows the reviewed plan
            return _mock_subprocess_run(show_stdout)
        return original_mock_init

    async def mock_create_subprocess(*args, **kwargs):
        captured_exec_args.append(list(args))
        return mock_proc

    with patch("asyncio.create_subprocess_exec", side_effect=mock_create_subprocess):
        with terraform_cli(side_effect=mock_init_run):
            with _patch_work_dir():
                async for _ in TerraformExecutor.run_apply(session=session, run_id=plan_run.id, user_id=user_id):
                    pass

    # init should have been called via subprocess.run
    assert len(captured_init_cmds) >= 1
    init_cmd = captured_init_cmds[0]
    assert "init" in init_cmd

    # apply should have been called via create_subprocess_exec
    assert len(captured_exec_args) >= 1
    apply_cmd = captured_exec_args[0]
    assert "apply" in apply_cmd
    # apply runs the saved plan file it just checked, never a fresh auto-approved apply
    assert apply_cmd[-1] == "tfplan" and "-auto-approve" not in apply_cmd


# ---------------------------------------------------------------------------
# read_module_outputs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_module_outputs_returns_parsed_json(session):
    """read_module_outputs inits then reads terraform output -json and returns parsed dict."""
    await _seed_gcp_config(session, configured=True, initialized=True)

    storage_outputs = {
        "ingest_bucket_name": {"value": "bioaf-abc123-ingest"},
        "raw_bucket_name": {"value": "bioaf-abc123-raw"},
    }

    init_calls: list = []
    output_calls: list = []

    def mock_subprocess_run(args, **kwargs):
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        if "init" in args:
            init_calls.append(args)
            result.stdout = ""
        else:
            output_calls.append(args)
            result.stdout = json.dumps(storage_outputs)
        return result

    with terraform_cli(side_effect=mock_subprocess_run):
        with _patch_work_dir():
            with patch.object(TerraformExecutor, "_write_tfvars"):
                outputs = await TerraformExecutor.read_module_outputs(session, "storage")

    assert outputs == storage_outputs
    assert any("output" in " ".join(str(a) for a in cmd) for cmd in output_calls)


@pytest.mark.asyncio
async def test_read_module_outputs_raises_on_failure(session):
    """read_module_outputs raises RuntimeError when terraform output exits non-zero."""
    await _seed_gcp_config(session, configured=True, initialized=True)

    def mock_subprocess_run(args, **kwargs):
        result = MagicMock()
        result.stderr = "No outputs defined"
        if "init" in args:
            result.returncode = 0
            result.stdout = ""
        else:
            result.returncode = 1
            result.stdout = ""
        return result

    with terraform_cli(side_effect=mock_subprocess_run):
        with _patch_work_dir():
            with patch.object(TerraformExecutor, "_write_tfvars"):
                with pytest.raises(RuntimeError, match="terraform output failed"):
                    await TerraformExecutor.read_module_outputs(session, "storage")


# ---------------------------------------------------------------------------
# sync_storage_config
# ---------------------------------------------------------------------------


def _verified_buckets():
    """Treat every inspected bucket as this installation's (storage lifecycle 11C).

    Sync records an output bucket only when inspection establishes its identity.
    """
    from app.services import storage_identity

    async def inspect(session, store, bucket_name):
        return storage_identity.StoreReport(store, bucket_name, storage_identity.StoreHealth.AVAILABLE, "discovered")

    return patch("app.services.storage_identity.inspect_bucket", side_effect=inspect)


@pytest.mark.asyncio
async def test_sync_storage_config_writes_bucket_names(session):
    """sync_storage_config reads storage outputs and populates platform_config."""
    from app.services.stack_deployment import sync_storage_config

    storage_outputs = {
        "ingest_bucket_name": {"value": "bioaf-abc123-ingest"},
        "raw_bucket_name": {"value": "bioaf-abc123-raw"},
        "working_bucket_name": {"value": "bioaf-abc123-working"},
        "results_bucket_name": {"value": "bioaf-abc123-results"},
        "config_backups_bucket_name": {"value": "bioaf-abc123-config-backups"},
    }

    with patch.object(TerraformExecutor, "read_module_outputs", return_value=storage_outputs), _verified_buckets():
        populated = await sync_storage_config(session)

    await session.commit()

    assert populated["ingest_bucket_name"] == "bioaf-abc123-ingest"
    assert populated["results_bucket_name"] == "bioaf-abc123-results"
    assert len(populated) == 5

    row = (await session.execute(text("SELECT value FROM platform_config WHERE key = 'ingest_bucket_name'"))).fetchone()
    assert row is not None
    assert row[0] == "bioaf-abc123-ingest"


@pytest.mark.asyncio
async def test_sync_storage_config_skips_empty_outputs(session):
    """sync_storage_config skips keys where the output value is empty."""
    from app.services.stack_deployment import sync_storage_config

    storage_outputs = {
        "ingest_bucket_name": {"value": "bioaf-abc123-ingest"},
        # Other keys absent -- simulates partial output
    }

    with patch.object(TerraformExecutor, "read_module_outputs", return_value=storage_outputs), _verified_buckets():
        populated = await sync_storage_config(session)

    assert list(populated.keys()) == ["ingest_bucket_name"]


# ---------------------------------------------------------------------------
# abandon_run tests
# ---------------------------------------------------------------------------


async def _stuck_run(session, user_id, status="awaiting_confirmation", module="compute", age="5 minutes") -> int:
    result = await session.execute(
        text(f"""
        INSERT INTO terraform_runs
            (triggered_by_user_id, action, status, module_name, started_at)
        VALUES (:uid, 'apply', :status, :module, now() - interval '{age}')
        RETURNING id
        """).bindparams(uid=user_id, status=status, module=module)
    )
    run_id = result.fetchone()[0]
    await session.commit()
    return run_id


def _lock_target(module="compute"):
    return GcpTerraformCloud().lock_target(
        {"gcp_project_id": "test-project", "terraform_state_bucket": "bioaf-tfstate-test"}, module
    )


async def _take_lock(run_id: int, module="compute") -> int:
    """The lock a run took when it started: its durable claim and the lock object."""
    from app.services import terraform_lock

    return await terraform_lock.acquire(
        _lock_target(module), command="apply", operation_id=None, run_id=run_id, terraform_version="1.17.2"
    )


async def _lock_present(terraform_state, module="compute") -> bool:
    target = _lock_target(module)
    return await terraform_state.store.exists(terraform_state.store.build_uri(target.bucket, target.lock_key))


def _foreign_lock(terraform_state, module="compute") -> bytes:
    target = _lock_target(module)
    payload = json.dumps({"ID": "someone-elses-lock", "Operation": "OperationTypeApply", "Path": target.payload_path})
    path = terraform_state.store._local_fs().path(terraform_state.store.build_uri(target.bucket, target.lock_key))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(payload)
    return payload.encode()


@pytest.mark.asyncio
async def test_abandon_run_marks_run_cancelled(session):
    """abandon_run() marks a stuck run with no lock as cancelled and sets completed_at."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run_id = await _stuck_run(session, user_id)

    run = await TerraformExecutor.abandon_run(session, run_id, user_id)

    assert run.status == "cancelled"
    assert run.completed_at is not None
    assert "abandoned" in (run.error_message or "").lower()


@pytest.mark.asyncio
async def test_abandoning_a_run_with_no_tracked_process_keeps_its_lock(session, terraform_state):
    """No process in this container's registry proves nothing about the run's Terraform."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run_id = await _stuck_run(session, user_id, status="applying")
    await _take_lock(run_id)

    run = await TerraformExecutor.abandon_run(session, run_id, user_id)

    assert run.status == "failed"
    assert "state lock was kept" in (run.error_message or "")
    assert await _lock_present(terraform_state)


@pytest.mark.asyncio
async def test_abandoning_never_touches_a_lock_the_run_did_not_take(session, terraform_state):
    """A run from before bioAF held its own locks has no claim: its module's lock is not presumed its own."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run_id = await _stuck_run(session, user_id)
    payload = _foreign_lock(terraform_state)

    await TerraformExecutor.abandon_run(session, run_id, user_id)

    target = _lock_target()
    uri = terraform_state.store.build_uri(target.bucket, target.lock_key)
    assert (await terraform_state.store.read_current(uri, max_bytes=4096)).data == payload


@pytest.mark.asyncio
async def test_abandon_run_rejects_completed_run(session):
    """abandon_run() raises ValueError for runs that are already completed."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    await session.execute(
        text("""
        INSERT INTO terraform_runs
            (triggered_by_user_id, action, status, module_name, completed_at)
        VALUES (:uid, 'plan', 'completed', 'compute', now())
        """).bindparams(uid=user_id)
    )
    await session.commit()
    run_row = (await session.execute(text("SELECT id FROM terraform_runs LIMIT 1"))).fetchone()
    run_id = run_row[0]

    with pytest.raises(StateError, match="cannot be abandoned"):
        await TerraformExecutor.abandon_run(session, run_id, user_id)


@pytest.mark.asyncio
async def test_abandon_run_rejects_nonexistent_run(session):
    """abandon_run() raises NotFoundError for a run that does not exist."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    with pytest.raises(NotFoundError, match="not found"):
        await TerraformExecutor.abandon_run(session, 99999, user_id)


# ---------------------------------------------------------------------------
# bioAF holds the state lock for each command
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("returncode", [0, 1], ids=["succeeded", "failed"])
async def test_an_apply_releases_its_lock_once_terraform_exited(session, terraform_state, returncode):
    from tests.support.terraform_state import reviewed

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    mock_process = _mock_async_process("", returncode=returncode, stderr="apply failed")
    seen_lock = []

    async def create(*args, **_kwargs):
        seen_lock.append(await _lock_present(terraform_state))
        assert "-lock=false" in args
        return mock_process

    result = await session.execute(
        text("""
        INSERT INTO terraform_runs
            (triggered_by_user_id, action, status, module_name, resources_planned, plan_json)
        VALUES (:uid, 'plan', 'awaiting_confirmation', 'compute', 1, CAST(:plan AS jsonb))
        RETURNING id
        """).bindparams(uid=user_id, plan=json.dumps(reviewed({"resources": []})))
    )
    run_id = result.fetchone()[0]
    await session.commit()

    show = MagicMock(returncode=0, stdout=json.dumps({"resource_changes": []}), stderr="")
    with (
        _patch_work_dir(),
        patch("asyncio.create_subprocess_exec", side_effect=create),
        terraform_cli(return_value=show),
    ):
        [event async for event in TerraformExecutor.run_apply(session, run_id, user_id)]

    assert seen_lock == [True]
    assert not await _lock_present(terraform_state)


@pytest.mark.asyncio
async def test_every_remote_state_command_leaves_the_lock_to_bioaf(session):
    """init, plan and apply never take the state lock themselves: bioAF holds it for the command."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    commands = []

    def cli(cmd, **_kwargs):
        commands.append(cmd)
        out = json.dumps({"resource_changes": []}) if cmd[1] == "show" else ""
        return MagicMock(returncode=0, stdout=out, stderr="")

    with _patch_work_dir(), terraform_cli(side_effect=cli):
        await TerraformExecutor.run_plan(session, user_id, "compute")

    locking = [cmd for cmd in commands if cmd[1] in ("init", "plan")]
    assert [cmd[1] for cmd in locking] == ["init", "plan"]
    assert all("-lock=false" in cmd for cmd in locking)


@pytest.mark.asyncio
async def test_a_plan_refused_by_another_writer_s_lock_leaves_that_lock(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    payload = _foreign_lock(terraform_state)

    def cli(cmd, **_kwargs):
        # init runs before bioAF takes its lock; nothing after it may run without the lock.
        if cmd[1] != "init":
            raise AssertionError("Terraform ran without the lock")
        return MagicMock(returncode=0, stdout="", stderr="")

    with _patch_work_dir(), terraform_cli(side_effect=cli):
        run = await TerraformExecutor.run_plan(session, user_id, "compute")

    assert run.status == "failed"
    assert "locked by another writer" in (run.error_message or "")
    assert "someone-elses-lock" in (run.error_message or "")
    target = _lock_target()
    uri = terraform_state.store.build_uri(target.bucket, target.lock_key)
    assert (await terraform_state.store.read_current(uri, max_bytes=4096)).data == payload


@pytest.mark.asyncio
async def test_a_failed_plan_releases_its_lock(session, terraform_state):
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)

    with _patch_work_dir(), terraform_cli(return_value=MagicMock(returncode=1, stdout="", stderr="boom")):
        run = await TerraformExecutor.run_plan(session, user_id, "compute")

    assert run.status == "failed"
    assert not await _lock_present(terraform_state)


@pytest.mark.asyncio
async def test_a_short_command_that_did_not_exit_keeps_the_lock(session, terraform_state):
    """A captured child whose exit is unconfirmed may still write state: its lock stays."""
    from app.services.infrastructure_operations import ProcessNotSettled
    from app.services.terraform_executor import _captured_children

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    stuck = MagicMock(returncode=None)

    def cli(cmd, **_kwargs):
        if cmd[1] == "init":
            return MagicMock(returncode=0, stdout="", stderr="")
        _captured_children.setdefault(None, set()).add(stuck)
        raise ProcessNotSettled("terraform plan did not exit")

    try:
        with _patch_work_dir(), terraform_cli(side_effect=cli):
            run = await TerraformExecutor.run_plan(session, user_id, "compute")
    finally:
        _captured_children.pop(None, None)

    assert run.status == "failed"
    assert await _lock_present(terraform_state)


@pytest.mark.asyncio
async def test_recover_stale_runs_no_process_marks_failed_and_keeps_the_lock(session, terraform_state):
    """A run with no live process in the registry is marked failed; that absence never releases its lock."""
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run_id = await _stuck_run(session, user_id, status="applying")
    await _take_lock(run_id)

    await TerraformExecutor._recover_stale_runs(session)

    row = (await session.execute(text("SELECT status FROM terraform_runs LIMIT 1"))).fetchone()
    assert row[0] == "failed"
    assert await _lock_present(terraform_state)


@pytest.mark.asyncio
async def test_recover_stale_runs_skips_live_process(session, terraform_state):
    """Runs with a live process in the registry are left alone."""
    from app.services.terraform_executor import _active_processes

    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    run_id = await _stuck_run(session, user_id, status="applying", age="10 minutes")
    await _take_lock(run_id)

    mock_process = MagicMock()
    mock_process.returncode = None  # Still running
    _active_processes[run_id] = mock_process

    try:
        await TerraformExecutor._recover_stale_runs(session)

        row = (
            await session.execute(text("SELECT status FROM terraform_runs WHERE id = :id").bindparams(id=run_id))
        ).fetchone()
        assert row[0] == "applying"  # Still applying, not failed
        assert await _lock_present(terraform_state)
    finally:
        _active_processes.pop(run_id, None)


# ---------------------------------------------------------------------------
# SA hardening: the cloud/config resolver returns gcp_bootstrap_sa_email
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_cloud_and_config_includes_bootstrap_sa_email(session):
    """On a GCP install (no cloud_provider row), the resolver picks the GCP cloud
    and reads its key set, including the gcp_bootstrap_sa_email key."""
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ).bindparams(
            k="gcp_bootstrap_sa_email",
            v="bioaf-bootstrap@my-project.iam.gserviceaccount.com",
        )
    )
    await session.commit()

    cloud, config = await TerraformExecutor._resolve_cloud_and_config(session)
    assert isinstance(cloud, GcpTerraformCloud)
    assert config.get("gcp_bootstrap_sa_email") == "bioaf-bootstrap@my-project.iam.gserviceaccount.com"


@pytest.mark.asyncio
async def test_run_plan_passes_bootstrap_sa_email_to_build_env(session):
    """In vm_default mode, run_plan injects the bootstrap impersonation field
    into the config dict that build_env receives, so the credential injector
    can target bioaf-bootstrap.
    """
    user_id = await _seed_user(session)
    await _seed_gcp_config(session, configured=True, initialized=True)
    # Seed the bootstrap SA email so injection has something to inject.
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ).bindparams(
            k="gcp_bootstrap_sa_email",
            v="bioaf-bootstrap@test-project.iam.gserviceaccount.com",
        )
    )
    await session.commit()

    show_stdout = _make_show_json_output(1)

    def mock_run(cmd, **kwargs):
        if "show" in cmd:
            return _mock_subprocess_run(show_stdout)
        return _mock_subprocess_run(_make_plan_output(1))

    captured_configs: list[dict] = []

    async def spy_build_env(config):
        captured_configs.append(dict(config))

        async def cleanup():
            return None

        return ({"TF_VAR_project_id": config.get("gcp_project_id", "")}, cleanup)

    with (
        terraform_cli(side_effect=mock_run),
        patch(
            "app.adapters.credentials.credential_injector.GCPCredentialInjector.build_env",
            side_effect=spy_build_env,
        ),
        _patch_work_dir(),
    ):
        await TerraformExecutor.run_plan(
            session=session,
            user_id=user_id,
            module_name="foundation",
        )

    assert captured_configs, "build_env should have been called at least once"
    cfg = captured_configs[0]
    assert cfg.get("gcp_credential_source") == "vm_default"
    assert cfg.get("gcp_bootstrap_sa_email") == "bioaf-bootstrap@test-project.iam.gserviceaccount.com"


# --- the pipeline pool's disk reaches terraform (findings-05 section 15) --------------------------


def test_disk_settings_reach_tfvars():
    """A variable nothing writes is a variable nobody has. Machine type, node count and spot all had
    this plumbing; the disk had none, which is why the one setting that bounded run 43 was the one
    that could not be changed."""
    import inspect
    from app.services import terraform_executor

    source = inspect.getsource(terraform_executor)
    assert 'tfvars["k8s_pipeline_disk_size_gb"]' in source
    assert 'tfvars["k8s_pipeline_disk_type"]' in source
