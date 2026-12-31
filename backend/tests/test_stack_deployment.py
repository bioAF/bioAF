"""Tests for the stack deployment service (Phase 19, tests 3-11).

3. test_deploy_stack_requires_gcp_configured
4. test_deploy_stack_requires_terraform_initialized
5. test_deploy_stack_requires_not_already_deployed
6. test_deploy_stack_deploys_storage_then_compute
7. test_deploy_stack_skips_storage_if_already_deployed
8. test_deploy_stack_stores_cluster_config_on_success
9. test_deploy_stack_preserves_storage_on_compute_failure
10. test_teardown_stack_requires_deployed
11. test_teardown_stack_clears_config
12. test_deploy_stack_creates_activity_feed_events
"""

from unittest.mock import patch

import pytest
from sqlalchemy import text
from app.exceptions import ConflictError, StateError, ValidationError
from app.services.bootstrap_roles import seed_builtin_roles


async def _seed_org_and_user(session):
    """Create an org and user for tests that need audit logging, return (org_id, user_id)."""
    from app.models.organization import Organization
    from app.models.user import User
    from app.services.auth_service import AuthService

    org = Organization(name="StackTestOrg", setup_complete=True)
    session.add(org)
    await session.flush()

    role_map = await seed_builtin_roles(session, org.id)

    user = User(
        email="stack_test@test.com",
        password_hash=AuthService.hash_password("pw"),
        role_id=role_map["admin"],
        organization_id=org.id,
        status="active",
    )
    session.add(user)
    await session.flush()
    await session.commit()
    return org.id, user.id


async def _set_config(session, key: str, value: str):
    """Helper to set a platform_config key."""
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ).bindparams(k=key, v=value)
    )
    await session.flush()


async def _get_config(session, key: str) -> str | None:
    """Helper to read a platform_config key."""
    row = (await session.execute(text("SELECT value FROM platform_config WHERE key = :k").bindparams(k=key))).fetchone()
    return row[0] if row else None


def _make_progress_event(event_type="apply_complete", message="done", **kwargs):
    """Create a mock TerraformProgressEvent."""
    from app.services.terraform_executor import TerraformProgressEvent

    return TerraformProgressEvent(event_type=event_type, message=message, **kwargs)


@pytest.fixture(autouse=True)
def _verified_buckets(monkeypatch):
    """Report every bucket as this installation's: storage destroy now checks identity before
    emptying anything (storage lifecycle 11G)."""
    from app.services import storage_identity

    async def inspect(session, store, bucket_name):
        return storage_identity.StoreReport(store, bucket_name, storage_identity.StoreHealth.AVAILABLE, "discovered")

    monkeypatch.setattr(storage_identity, "inspect_bucket", inspect)


@pytest.fixture(autouse=True)
def _stub_capacity_probe(monkeypatch):
    """Default the pre-flight capacity probe to a no-op for unit tests.

    The real probe hits the Compute Engine API, which has no ADC in CI.
    Tests that want to exercise probe behaviour (capture call, force
    AllZonesExhaustedError) explicitly patch _select_default_pool_zone
    inside their own with-block, which overrides this stub.
    """
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "app.services.stack_deployment._select_default_pool_zone",
        AsyncMock(return_value="us-central1-a"),
    )


# -----------------------------------------------------------------------
# deploy_stack tests
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deploy_stack_requires_gcp_configured(session):
    """deploy_stack raises when gcp_credentials_configured is not true."""
    from app.services.stack_deployment import deploy_stack

    await _set_config(session, "gcp_credentials_configured", "false")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await session.commit()

    with pytest.raises(ValidationError, match="GCP credentials"):
        async for _ in deploy_stack(session, "kubernetes", user_id=1):
            pass


@pytest.mark.asyncio
async def test_deploy_stack_requires_terraform_initialized(session):
    """deploy_stack raises when terraform_initialized is not true."""
    from app.services.stack_deployment import deploy_stack

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "false")
    await _set_config(session, "compute_deployed", "false")
    await session.commit()

    with pytest.raises(ValidationError, match="[Tt]erraform.*initialized"):
        async for _ in deploy_stack(session, "kubernetes", user_id=1):
            pass


@pytest.mark.asyncio
async def test_deploy_stack_requires_not_already_deployed(session):
    """deploy_stack raises when compute_deployed is already true."""
    from app.services.stack_deployment import deploy_stack

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "true")
    await session.commit()

    with pytest.raises(ConflictError, match="already deployed"):
        async for _ in deploy_stack(session, "kubernetes", user_id=1):
            pass


@pytest.mark.asyncio
async def test_deploy_stack_deploys_storage_then_compute(session):
    """deploy_stack runs storage module first, then compute module."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    modules_run = []

    async def mock_run_module(sess, uid, module_name, retryable=None):
        modules_run.append(module_name)
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-test"},
                    "cluster_endpoint": {"value": "https://1.2.3.4"},
                    "cluster_ca_cert": {"value": "Y2VydA=="},
                }
            }
            if module_name == "compute"
            else {},
        )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        events = []
        async for event in deploy_stack(session, "kubernetes", user_id=user_id):
            events.append(event)

    assert modules_run == ["storage", "compute"]
    assert any(e.event_type == "stack_complete" for e in events)
    # GCP must NOT pin compute_stack_uid: it intentionally regenerates the suffix
    # each deploy (soft-delete name-collision avoidance). Only AWS pins it.
    assert await _get_config(session, "compute_stack_uid") is None


@pytest.mark.asyncio
async def test_deploy_stack_pins_compute_stack_uid_on_aws(session):
    """On AWS, deploy_stack pins compute_stack_uid so a retry resumes, not churns."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    await _set_config(session, "cloud_provider", "aws")
    await _set_config(session, "aws_account_id", "043671579834")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")  # skip storage
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-bioaf-x"},
                    "cluster_endpoint": {"value": "https://eks"},
                    "cluster_ca_cert": {"value": "Y2E="},
                }
            }
            if module_name == "compute"
            else {},
        )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    pinned = await _get_config(session, "compute_stack_uid")
    assert pinned and pinned != "null"

    # A second deploy (e.g. a retry) REUSES the pinned uid instead of churning.
    await _set_config(session, "compute_deployed", "false")
    await session.commit()
    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass
    assert await _get_config(session, "compute_stack_uid") == pinned


def _image_build_mock_run_module(called: list):
    async def mock_run_module(sess, uid, module_name, retryable=None):
        called.append(module_name)
        if module_name == "image_build":
            extra = {"outputs": {"codebuild_project_name": {"value": "bioaf-image-build"}}}
        elif module_name == "compute":
            extra = {
                "outputs": {
                    "cluster_name": {"value": "bioaf-bioaf-x"},
                    "cluster_endpoint": {"value": "https://eks"},
                    "cluster_ca_cert": {"value": "Y2E="},
                }
            }
        else:
            extra = {}
        yield _make_progress_event("apply_complete", f"{module_name} done", extra=extra)

    return mock_run_module


@pytest.mark.asyncio
async def test_deploy_stack_deploys_image_build_before_compute_on_aws(session):
    """On AWS, deploy_stack deploys the image_build module before compute and
    records the CodeBuild project name the image services submit builds to."""
    from unittest.mock import AsyncMock

    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    await _set_config(session, "cloud_provider", "aws")
    await _set_config(session, "aws_account_id", "043671579834")
    await _set_config(session, "aws_region", "us-west-1")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")  # skip storage
    await session.commit()

    called: list[str] = []
    with (
        patch("app.services.stack_deployment._run_module", side_effect=_image_build_mock_run_module(called)),
        patch("app.adapters.registry.get_compute_adapter", return_value=AsyncMock()),
    ):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    assert "image_build" in called
    assert called.index("image_build") < called.index("compute")
    assert await _get_config(session, "aws_codebuild_project") == "bioaf-image-build"
    assert await _get_config(session, "aws_image_build_deployed") == "true"


_PASS_ROLE_DENIED = (
    "creating CodeBuild Project (bioaf-image-build): operation error CodeBuild: CreateProject, https response "
    "error StatusCode: 400, api error AccessDeniedException: User: arn:aws:sts::043671579834:assumed-role/"
    "bioaf-app/i-0 is not authorized to perform: iam:PassRole on resource: arn:aws:iam::043671579834:role/"
    "bioaf/bioaf-codebuild-image-build"
)


async def _aws_ready_for_image_build(session) -> int:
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
    return user_id


def _image_build_failing_first(called: list, failures: list[str], predicates: list | None = None):
    """image_build answers apply_error with each message in ``failures`` in turn, then succeeds.

    It keeps the executor's contract: an ``apply_error`` carries ``will_retry`` exactly when the
    caller's ``retryable`` matched it (and then the executor sent no failure alert). Each call's
    ``retryable`` is recorded in ``predicates``."""
    succeed = _image_build_mock_run_module([])
    remaining = list(failures)

    async def mock_run_module(sess, uid, module_name, retryable=None):
        called.append(module_name)
        if module_name == "image_build":
            if predicates is not None:
                predicates.append(retryable)
            if remaining:
                message = remaining.pop(0)
                will_retry = bool(retryable and retryable(message))
                yield _make_progress_event("apply_error", message, extra={"will_retry": True} if will_retry else {})
                return
        async for event in succeed(sess, uid, module_name):
            yield event

    return mock_run_module


@pytest.mark.asyncio
async def test_a_fresh_codebuild_role_not_yet_passable_is_retried_and_the_deploy_completes(session):
    """Live on a fresh AWS install (2026-12-05, twice): Terraform creates the CodeBuild role, then
    CreateProject is refused iam:PassRole on it because IAM has not yet propagated the new role's
    installation tag. Applying again a little later passes, so the deploy retries instead of failing."""
    from unittest.mock import AsyncMock

    from app.services import stack_deployment
    from app.services.stack_deployment import deploy_stack

    user_id = await _aws_ready_for_image_build(session)
    called: list[str] = []
    waits: list[float] = []

    async def no_wait(seconds):
        waits.append(seconds)

    with (
        patch(
            "app.services.stack_deployment._run_module",
            side_effect=_image_build_failing_first(called, [_PASS_ROLE_DENIED]),
        ),
        patch("app.adapters.registry.get_compute_adapter", return_value=AsyncMock()),
        patch.object(stack_deployment, "_sleep", no_wait),
    ):
        events = [e async for e in deploy_stack(session, "kubernetes", user_id=user_id)]

    assert called.count("image_build") == 2
    assert "compute" in called
    assert waits and all(w > 0 for w in waits)
    assert not [e for e in events if e.event_type in ("stack_error", "apply_error")]
    assert await _get_config(session, "aws_codebuild_project") == "bioaf-image-build"


@pytest.mark.asyncio
async def test_a_role_that_stays_unpassable_fails_after_a_bounded_number_of_tries(session):
    from unittest.mock import AsyncMock

    from app.services import stack_deployment
    from app.services.stack_deployment import IMAGE_BUILD_APPLY_ATTEMPTS, deploy_stack

    user_id = await _aws_ready_for_image_build(session)
    called: list[str] = []
    predicates: list = []

    async def no_wait(_seconds):
        return None

    with (
        patch(
            "app.services.stack_deployment._run_module",
            side_effect=_image_build_failing_first(called, [_PASS_ROLE_DENIED] * 10, predicates),
        ),
        patch("app.adapters.registry.get_compute_adapter", return_value=AsyncMock()),
        patch.object(stack_deployment, "_sleep", no_wait),
    ):
        events = [e async for e in deploy_stack(session, "kubernetes", user_id=user_id)]

    assert called.count("image_build") == IMAGE_BUILD_APPLY_ATTEMPTS
    # Every attempt but the last names the refusal retryable; the last names nothing, so the executor
    # alerts admins to the final failure.
    assert all(p is not None for p in predicates[:-1]) and predicates[-1] is None
    assert "compute" not in called
    assert events[-1].event_type == "stack_error"


@pytest.mark.asyncio
async def test_other_image_build_failures_are_not_retried(session):
    from unittest.mock import AsyncMock

    from app.services import stack_deployment
    from app.services.stack_deployment import deploy_stack

    user_id = await _aws_ready_for_image_build(session)
    called: list[str] = []

    async def no_wait(_seconds):
        return None

    with (
        patch(
            "app.services.stack_deployment._run_module",
            side_effect=_image_build_failing_first(called, ["creating CodeBuild Project: InvalidInputException"]),
        ),
        patch("app.adapters.registry.get_compute_adapter", return_value=AsyncMock()),
        patch.object(stack_deployment, "_sleep", no_wait),
    ):
        events = [e async for e in deploy_stack(session, "kubernetes", user_id=user_id)]

    assert called.count("image_build") == 1
    assert events[-1].event_type == "stack_error"


@pytest.mark.asyncio
async def test_deploy_stack_skips_image_build_when_already_deployed(session):
    """A compute redeploy does not re-run image_build once it is recorded."""
    from unittest.mock import AsyncMock

    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    await _set_config(session, "cloud_provider", "aws")
    await _set_config(session, "aws_account_id", "043671579834")
    await _set_config(session, "aws_region", "us-west-1")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")
    await _set_config(session, "aws_codebuild_project", "bioaf-image-build")  # already deployed
    await session.commit()

    called: list[str] = []
    with (
        patch("app.services.stack_deployment._run_module", side_effect=_image_build_mock_run_module(called)),
        patch("app.adapters.registry.get_compute_adapter", return_value=AsyncMock()),
    ):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    assert "image_build" not in called  # skipped; only compute runs


@pytest.mark.asyncio
async def test_deploy_stack_never_deploys_image_build_on_gcp(session):
    """GCP has no image_build module (Cloud Build is serverless); byte-identical."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    called: list[str] = []
    with patch("app.services.stack_deployment._run_module", side_effect=_image_build_mock_run_module(called)):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    assert "image_build" not in called
    assert called == ["storage", "compute"]


@pytest.mark.asyncio
async def test_deploy_stack_installs_cluster_autoscaler_on_aws(session):
    """On AWS, deploy_stack captures the CA role ARN and installs the autoscaler."""
    from unittest.mock import AsyncMock

    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    await _set_config(session, "cloud_provider", "aws")
    await _set_config(session, "aws_account_id", "043671579834")
    await _set_config(session, "aws_region", "us-west-1")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")  # skip storage
    await session.commit()

    ca_arn = "arn:aws:iam::043671579834:role/bioaf-bioaf-x-cluster-autoscaler"

    async def mock_run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-bioaf-x"},
                    "cluster_endpoint": {"value": "https://eks"},
                    "cluster_ca_cert": {"value": "Y2E="},
                    "cluster_autoscaler_role_arn": {"value": ca_arn},
                }
            }
            if module_name == "compute"
            else {},
        )

    from app.adapters.models import ClusterComponentResult, ClusterComponentState

    # Owner-approved change (plan step 12): the deploy calls the adapter's one component reconciliation, which
    # reads the recorded role, cluster and region itself (tests/test_cluster_components.py).
    mock_adapter = AsyncMock()
    mock_adapter.reconcile_cluster_components.return_value = [
        ClusterComponentResult(component="cluster_autoscaler", state=ClusterComponentState.CURRENT, changed=True)
    ]
    with (
        patch("app.services.stack_deployment._run_module", side_effect=mock_run_module),
        patch("app.adapters.registry.get_compute_adapter", return_value=mock_adapter),
    ):
        events = [e async for e in deploy_stack(session, "kubernetes", user_id=user_id)]

    assert await _get_config(session, "cluster_autoscaler_role_arn") == ca_arn
    mock_adapter.reconcile_cluster_components.assert_awaited_once()
    mock_adapter.ensure_cluster_autoscaler.assert_not_called()
    assert any("autoscaler installed" in (e.message or "") for e in events)


@pytest.mark.asyncio
async def test_deploy_stack_skips_cluster_autoscaler_on_gcp(session):
    """GCP autoscales node pools natively -> the CA install step is skipped."""
    from unittest.mock import AsyncMock

    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)
    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")  # skip storage
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-test"},
                    "cluster_endpoint": {"value": "https://1.2.3.4"},
                    "cluster_ca_cert": {"value": "Y2VydA=="},
                }
            }
            if module_name == "compute"
            else {},
        )

    mock_adapter = AsyncMock()
    with (
        patch("app.services.stack_deployment._run_module", side_effect=mock_run_module),
        patch("app.adapters.registry.get_compute_adapter", return_value=mock_adapter),
    ):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    mock_adapter.ensure_cluster_autoscaler.assert_not_called()
    assert await _get_config(session, "cluster_autoscaler_role_arn") is None


@pytest.mark.asyncio
async def test_deploy_stack_skips_storage_if_already_deployed(session):
    """deploy_stack only runs compute module when storage is already deployed."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")
    await session.commit()

    modules_run = []

    async def mock_run_module(sess, uid, module_name, retryable=None):
        modules_run.append(module_name)
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-test"},
                    "cluster_endpoint": {"value": "https://1.2.3.4"},
                    "cluster_ca_cert": {"value": "Y2VydA=="},
                }
            },
        )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        events = []
        async for event in deploy_stack(session, "kubernetes", user_id=user_id):
            events.append(event)

    assert modules_run == ["compute"]


@pytest.mark.asyncio
async def test_deploy_stack_stores_cluster_config_on_success(session):
    """deploy_stack stores GKE config in platform_config after success."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            "done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-myorg"},
                    "cluster_endpoint": {"value": "https://10.0.0.1"},
                    "cluster_ca_cert": {"value": "dGVzdC1jZXJ0"},
                }
            },
        )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    await session.commit()

    assert await _get_config(session, "compute_stack") == "kubernetes"
    assert await _get_config(session, "compute_deployed") == "true"
    assert await _get_config(session, "gke_cluster_name") == "bioaf-myorg"
    assert await _get_config(session, "gke_cluster_endpoint") == "https://10.0.0.1"
    assert await _get_config(session, "gke_cluster_ca_cert") == "dGVzdC1jZXJ0"


@pytest.mark.asyncio
async def test_deploy_stack_runs_capacity_probe_before_compute(session):
    """The pre-flight zone capacity probe runs before the compute module
    and writes the selected zone to platform_config under
    gke_default_pool_zone.

    This is the contract that protects the throwaway default node pool
    from per-zone GCE_STOCKOUT: by the time terraform apply runs against
    the compute module, _write_tfvars has a fresh, probed-healthy zone
    to pin the cluster's node_locations to.
    """
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")
    await _set_config(session, "gcp_project_id", "test-proj")
    await _set_config(session, "gcp_region", "us-central1")
    await session.commit()

    probe_zone_at_compute_time: list[str | None] = []

    async def mock_run_module(sess, uid, module_name, retryable=None):
        # Capture what the probe wrote at the moment the compute module
        # is invoked. That is the value _write_tfvars will pick up.
        probe_zone_at_compute_time.append(await _get_config(sess, "gke_default_pool_zone"))
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-test"},
                    "cluster_endpoint": {"value": "https://1.2.3.4"},
                    "cluster_ca_cert": {"value": "Y2VydA=="},
                }
            },
        )

    from unittest.mock import AsyncMock

    select_zone_mock = AsyncMock(return_value="us-central1-b")

    with (
        patch("app.services.stack_deployment._run_module", side_effect=mock_run_module),
        patch("app.services.stack_deployment._select_default_pool_zone", select_zone_mock),
    ):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    # Probe was called exactly once.
    assert select_zone_mock.call_count == 1
    # And the compute module saw the probed zone in platform_config.
    assert probe_zone_at_compute_time == ["us-central1-b"]


@pytest.mark.asyncio
async def test_deploy_stack_skips_compute_when_all_zones_exhausted(session):
    """If every candidate zone is stocked out, deploy_stack yields a
    stack_error and does NOT call the compute module. Running terraform
    apply when we already know capacity is gone just burns 40 minutes.
    """
    from app.services.stack_deployment import deploy_stack
    from app.adapters.work_nodes.gce_capacity import AllZonesExhaustedError

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")
    await _set_config(session, "gcp_project_id", "test-proj")
    await _set_config(session, "gcp_region", "us-central1")
    await session.commit()

    compute_invocations: list[str] = []

    async def mock_run_module(sess, uid, module_name, retryable=None):
        compute_invocations.append(module_name)
        yield _make_progress_event("apply_complete", "should not be called")

    from unittest.mock import AsyncMock

    select_zone_mock = AsyncMock(side_effect=AllZonesExhaustedError("no capacity"))

    with (
        patch("app.services.stack_deployment._run_module", side_effect=mock_run_module),
        patch("app.services.stack_deployment._select_default_pool_zone", select_zone_mock),
    ):
        events = []
        async for event in deploy_stack(session, "kubernetes", user_id=user_id):
            events.append(event)

    assert compute_invocations == [], "compute module must not run when all zones are exhausted"
    assert any(e.event_type == "stack_error" for e in events), "deploy must surface stack_error"
    assert await _get_config(session, "compute_deployed") != "true"


@pytest.mark.asyncio
async def test_deploy_stack_preserves_storage_on_compute_failure(session):
    """Storage remains deployed even if compute module fails."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        if module_name == "storage":
            yield _make_progress_event("apply_complete", "storage done")
        else:
            yield _make_progress_event("apply_error", "compute failed")

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        events = []
        async for event in deploy_stack(session, "kubernetes", user_id=user_id):
            events.append(event)

    await session.commit()

    # Storage should still be marked as deployed (the hook ran for storage)
    assert await _get_config(session, "storage_deployed") == "true"
    assert await _get_config(session, "compute_deployed") == "false"
    assert any(e.event_type == "stack_error" for e in events)


# -----------------------------------------------------------------------
# teardown_stack tests
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teardown_stack_requires_deployed(session):
    """teardown_stack raises when compute_deployed is false."""
    from app.services.stack_deployment import teardown_stack

    await _set_config(session, "compute_deployed", "false")
    await session.commit()

    with pytest.raises(StateError, match="not deployed"):
        async for _ in teardown_stack(session, user_id=1):
            pass


@pytest.mark.asyncio
async def test_teardown_stack_clears_config(session):
    """teardown_stack clears GKE config and sets compute_deployed to false."""
    from app.services.stack_deployment import teardown_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "compute_stack", "kubernetes")
    await _set_config(session, "gke_cluster_name", "bioaf-myorg")
    await _set_config(session, "gke_cluster_endpoint", "https://10.0.0.1")
    await _set_config(session, "gke_cluster_ca_cert", "dGVzdC1jZXJ0")
    # Insert kubernetes_cluster component_state
    await session.execute(
        text("""
        INSERT INTO component_states (component_key, enabled, status, config_json)
        VALUES ('kubernetes_cluster', true, 'running', '{}')
        ON CONFLICT (component_key) DO UPDATE SET enabled = true, status = 'running'
        """)
    )
    await session.commit()

    async def mock_run_destroy(sess, uid, module_name):
        yield _make_progress_event("apply_complete", "destroy done")

    with patch("app.services.stack_deployment._run_destroy", side_effect=mock_run_destroy):
        events = []
        async for event in teardown_stack(session, user_id=user_id):
            events.append(event)

    await session.commit()

    assert await _get_config(session, "compute_deployed") == "false"
    assert await _get_config(session, "gke_cluster_name") == "null"
    assert await _get_config(session, "gke_cluster_endpoint") == "null"
    assert await _get_config(session, "gke_cluster_ca_cert") == "null"

    # kubernetes_cluster component_state should be disabled
    row = (
        await session.execute(
            text("SELECT enabled, status FROM component_states WHERE component_key = 'kubernetes_cluster'")
        )
    ).fetchone()
    assert row is not None
    assert row[0] is False
    assert row[1] == "disabled"


# -----------------------------------------------------------------------
# Activity feed tests
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deploy_stack_creates_activity_feed_events(session):
    """deploy_stack writes activity feed events for storage and compute deploy."""
    from app.services.stack_deployment import deploy_stack

    org_id, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-test"},
                    "cluster_endpoint": {"value": "https://1.2.3.4"},
                    "cluster_ca_cert": {"value": "Y2VydA=="},
                }
            }
            if module_name == "compute"
            else {},
        )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id, org_id=org_id):
            pass

    await session.commit()

    # Check activity feed has storage and compute events
    rows = (
        await session.execute(
            text(
                "SELECT event_type, summary FROM activity_feed WHERE organization_id = :org_id ORDER BY created_at"
            ).bindparams(org_id=org_id)
        )
    ).fetchall()

    event_types = [r[0] for r in rows]
    assert "infrastructure.storage_deployed" in event_types
    assert "infrastructure.compute_deployed" in event_types

    # Check audit log has entries
    audit_rows = (
        await session.execute(
            text("SELECT action FROM audit_log WHERE user_id = :uid AND entity_type = 'infrastructure'").bindparams(
                uid=user_id
            )
        )
    ).fetchall()
    actions = [r[0] for r in audit_rows]
    assert "deploy_storage" in actions
    assert "deploy_compute" in actions


# -----------------------------------------------------------------------
# Event remapping: apply_complete -> phase_complete
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deploy_stack_remaps_apply_complete_to_phase_complete(session):
    """Module-level apply_complete events are remapped to phase_complete so
    the frontend does not prematurely show 'Complete'."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-test"},
                    "cluster_endpoint": {"value": "https://1.2.3.4"},
                    "cluster_ca_cert": {"value": "Y2VydA=="},
                }
            }
            if module_name == "compute"
            else {},
        )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        events = []
        async for event in deploy_stack(session, "kubernetes", user_id=user_id):
            events.append(event)

    event_types = [e.event_type for e in events]
    # Raw apply_complete must NOT appear -- it should be remapped
    assert "apply_complete" not in event_types
    # phase_complete events for each module
    assert event_types.count("phase_complete") == 2
    # Final stack_complete marks the real end
    assert event_types[-1] == "stack_complete"


# -----------------------------------------------------------------------
# Teardown activity feed
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teardown_stack_creates_activity_feed_event(session):
    """teardown_stack writes an activity feed event for the teardown."""
    from app.services.stack_deployment import teardown_stack

    org_id, user_id = await _seed_org_and_user(session)

    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "compute_stack", "kubernetes")
    await session.execute(
        text("""
        INSERT INTO component_states (component_key, enabled, status, config_json)
        VALUES ('kubernetes_cluster', true, 'running', '{}')
        ON CONFLICT (component_key) DO UPDATE SET enabled = true, status = 'running'
        """)
    )
    await session.commit()

    async def mock_run_destroy(sess, uid, module_name):
        yield _make_progress_event("apply_complete", "destroy done")

    with patch("app.services.stack_deployment._run_destroy", side_effect=mock_run_destroy):
        async for _ in teardown_stack(session, user_id=user_id, org_id=org_id):
            pass

    await session.commit()

    rows = (
        await session.execute(
            text("SELECT event_type, summary FROM activity_feed WHERE organization_id = :org_id").bindparams(
                org_id=org_id
            )
        )
    ).fetchall()

    event_types = [r[0] for r in rows]
    assert "infrastructure.compute_teardown" in event_types

    # Check audit log
    audit_rows = (
        await session.execute(
            text("SELECT action FROM audit_log WHERE user_id = :uid AND entity_type = 'infrastructure'").bindparams(
                uid=user_id
            )
        )
    ).fetchall()
    assert "teardown_compute" in [r[0] for r in audit_rows]


# -----------------------------------------------------------------------
# Deploy suffix generation
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deploy_stack_sets_deploy_suffix_for_each_module(session):
    """deploy_stack generates a fresh deploy_suffix before each module."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    suffixes_seen: list[str] = []

    async def mock_run_module(sess, uid, module_name, retryable=None):
        # Capture the deploy_suffix that was set before this module ran
        suffix = await _get_config(sess, "deploy_suffix")
        suffixes_seen.append(suffix)
        yield _make_progress_event(
            "apply_complete",
            f"{module_name} done",
            extra={
                "outputs": {
                    "cluster_name": {"value": "bioaf-test"},
                    "cluster_endpoint": {"value": "https://1.2.3.4"},
                    "cluster_ca_cert": {"value": "Y2VydA=="},
                }
            }
            if module_name == "compute"
            else {},
        )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    # Each module got its own suffix
    assert len(suffixes_seen) == 2
    assert all(len(s) == 6 for s in suffixes_seen)
    # Storage and compute got different suffixes
    assert suffixes_seen[0] != suffixes_seen[1]


# -----------------------------------------------------------------------
# Progress counter accumulation
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deploy_stack_accumulates_resource_counts(session):
    """stack_complete event carries accumulated resource counts from both phases."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        if module_name == "storage":
            yield _make_progress_event(
                "resource_complete",
                "Applied: bucket",
                resources_completed=1,
                resources_total=2,
            )
            yield _make_progress_event(
                "apply_complete",
                "storage done",
                resources_completed=2,
                resources_total=2,
            )
        else:
            yield _make_progress_event(
                "resource_complete",
                "Applied: cluster",
                resources_completed=1,
                resources_total=3,
            )
            yield _make_progress_event(
                "apply_complete",
                "compute done",
                resources_completed=3,
                resources_total=3,
                extra={
                    "outputs": {
                        "cluster_name": {"value": "bioaf-test"},
                        "cluster_endpoint": {"value": "https://1.2.3.4"},
                        "cluster_ca_cert": {"value": "Y2VydA=="},
                    }
                },
            )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        events = []
        async for event in deploy_stack(session, "kubernetes", user_id=user_id):
            events.append(event)

    stack_complete = [e for e in events if e.event_type == "stack_complete"]
    assert len(stack_complete) == 1
    # 2 from storage + 3 from compute = 5 total
    assert stack_complete[0].resources_completed == 5
    assert stack_complete[0].resources_total == 5


# -----------------------------------------------------------------------
# Bucket names written to platform_config after storage deploy
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deploy_stack_stores_bucket_names_after_storage(session):
    """Storage apply_complete event writes all 5 bucket names to platform_config."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    storage_outputs = {
        "ingest_bucket_name": {"value": "bioaf-abc123-ingest"},
        "raw_bucket_name": {"value": "bioaf-abc123-raw"},
        "working_bucket_name": {"value": "bioaf-abc123-working"},
        "results_bucket_name": {"value": "bioaf-abc123-results"},
        "config_backups_bucket_name": {"value": "bioaf-abc123-config-backups"},
    }

    async def mock_run_module(sess, uid, module_name, retryable=None):
        if module_name == "storage":
            yield _make_progress_event(
                "apply_complete",
                "storage done",
                extra={"outputs": storage_outputs},
            )
        else:
            yield _make_progress_event(
                "apply_complete",
                "compute done",
                extra={
                    "outputs": {
                        "cluster_name": {"value": "bioaf-test"},
                        "cluster_endpoint": {"value": "https://1.2.3.4"},
                        "cluster_ca_cert": {"value": "Y2VydA=="},
                    }
                },
            )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    await session.commit()

    assert await _get_config(session, "ingest_bucket_name") == "bioaf-abc123-ingest"
    assert await _get_config(session, "raw_bucket_name") == "bioaf-abc123-raw"
    assert await _get_config(session, "working_bucket_name") == "bioaf-abc123-working"
    assert await _get_config(session, "results_bucket_name") == "bioaf-abc123-results"
    assert await _get_config(session, "config_backups_bucket_name") == "bioaf-abc123-config-backups"


@pytest.mark.asyncio
async def test_deploy_stack_stores_pubsub_names_after_storage(session):
    """Storage apply_complete event writes Pub/Sub topic and subscription to platform_config."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await _set_config(session, "pubsub_topic_name", "null")
    await _set_config(session, "pubsub_subscription_name", "null")
    await session.commit()

    storage_outputs = {
        "ingest_bucket_name": {"value": "bioaf-abc123-ingest"},
        "raw_bucket_name": {"value": "bioaf-abc123-raw"},
        "working_bucket_name": {"value": "bioaf-abc123-working"},
        "results_bucket_name": {"value": "bioaf-abc123-results"},
        "config_backups_bucket_name": {"value": "bioaf-abc123-config-backups"},
        "pubsub_topic_name": {"value": "bioaf-ingest-events-abc123"},
        "pubsub_subscription_name": {"value": "bioaf-ingest-worker-abc123"},
    }

    async def mock_run_module(sess, uid, module_name, retryable=None):
        if module_name == "storage":
            yield _make_progress_event(
                "apply_complete",
                "storage done",
                extra={"outputs": storage_outputs},
            )
        else:
            yield _make_progress_event(
                "apply_complete",
                "compute done",
                extra={
                    "outputs": {
                        "cluster_name": {"value": "bioaf-test"},
                        "cluster_endpoint": {"value": "https://1.2.3.4"},
                        "cluster_ca_cert": {"value": "Y2VydA=="},
                    }
                },
            )

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        async for _ in deploy_stack(session, "kubernetes", user_id=user_id):
            pass

    await session.commit()

    assert await _get_config(session, "pubsub_topic_name") == "bioaf-ingest-events-abc123"
    assert await _get_config(session, "pubsub_subscription_name") == "bioaf-ingest-worker-abc123"


# -----------------------------------------------------------------------
# destroy_storage tests
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_destroy_storage_requires_compute_down(session):
    """destroy_storage raises when compute is still deployed."""
    from app.services.stack_deployment import destroy_storage

    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "storage_deployed", "true")
    await session.commit()

    with pytest.raises(StateError, match="compute"):
        async for _ in destroy_storage(session, user_id=1):
            pass


@pytest.mark.asyncio
async def test_destroy_storage_requires_storage_deployed(session):
    """destroy_storage raises when storage is not deployed."""
    from app.services.stack_deployment import destroy_storage

    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "false")
    await session.commit()

    with pytest.raises(StateError, match="not deployed"):
        async for _ in destroy_storage(session, user_id=1):
            pass


@pytest.mark.asyncio
async def test_destroy_storage_clears_resource_names(session):
    """destroy_storage clears all storage resource names from platform_config."""
    from app.services.stack_deployment import destroy_storage

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")
    await _set_config(session, "ingest_bucket_name", "bioaf-ingest-abc123")
    await _set_config(session, "raw_bucket_name", "bioaf-raw-abc123")
    await _set_config(session, "working_bucket_name", "bioaf-working-abc123")
    await _set_config(session, "results_bucket_name", "bioaf-results-abc123")
    await _set_config(session, "config_backups_bucket_name", "bioaf-config-backups-abc123")
    await _set_config(session, "pubsub_topic_name", "bioaf-ingest-events-abc123")
    await _set_config(session, "pubsub_subscription_name", "bioaf-ingest-worker-abc123")
    await session.commit()

    async def mock_run_destroy(sess, uid, module_name):
        yield _make_progress_event("apply_complete", "destroy done")

    async def mock_empty(sess, bucket_name):
        return 0

    with (
        patch("app.services.stack_deployment._empty_storage_bucket", side_effect=mock_empty),
        patch("app.services.stack_deployment._run_destroy", side_effect=mock_run_destroy),
    ):
        events = []
        async for event in destroy_storage(session, user_id=user_id):
            events.append(event)

    await session.commit()

    assert await _get_config(session, "storage_deployed") == "null"
    assert await _get_config(session, "ingest_bucket_name") == "null"
    assert await _get_config(session, "raw_bucket_name") == "null"
    assert await _get_config(session, "working_bucket_name") == "null"
    assert await _get_config(session, "results_bucket_name") == "null"
    assert await _get_config(session, "config_backups_bucket_name") == "null"
    assert await _get_config(session, "pubsub_topic_name") == "null"
    assert await _get_config(session, "pubsub_subscription_name") == "null"

    event_types = [e.event_type for e in events]
    assert "stack_complete" in event_types


@pytest.mark.asyncio
async def test_destroy_storage_yields_stack_error_on_tf_failure(session):
    """destroy_storage yields stack_error if terraform destroy fails."""
    from app.services.stack_deployment import destroy_storage

    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")

    await session.commit()

    async def mock_run_destroy(sess, uid, module_name):
        yield _make_progress_event("apply_error", "destroy failed")

    async def mock_empty(sess, bucket_name):
        return 0

    with (
        patch("app.services.stack_deployment._empty_storage_bucket", side_effect=mock_empty),
        patch("app.services.stack_deployment._run_destroy", side_effect=mock_run_destroy),
    ):
        events = []
        async for event in destroy_storage(session, user_id=1):
            events.append(event)

    event_types = [e.event_type for e in events]
    assert "stack_error" in event_types
    # Config must NOT be cleared when destroy fails
    assert await _get_config(session, "storage_deployed") == "true"


@pytest.mark.asyncio
async def test_destroy_storage_empties_buckets_before_terraform_destroy(session):
    """destroy_storage must empty all GCS buckets before running terraform destroy."""
    from app.services.stack_deployment import destroy_storage

    _, user_id = await _seed_org_and_user(session)

    bucket_names = {
        "ingest_bucket_name": "bioaf-ingest-test-abc123",
        "raw_bucket_name": "bioaf-raw-test-abc123",
        "working_bucket_name": "bioaf-working-test-abc123",
        "results_bucket_name": "bioaf-results-test-abc123",
        "config_backups_bucket_name": "bioaf-config-test-abc123",
    }

    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")

    for key, val in bucket_names.items():
        await _set_config(session, key, val)
    await session.commit()

    emptied_buckets: list[str] = []
    destroy_called = False

    async def mock_empty_bucket(sess, bucket_name):
        emptied_buckets.append(bucket_name)
        return 0

    async def mock_run_destroy(sess, uid, module_name):
        nonlocal destroy_called
        destroy_called = True
        # All buckets must have been emptied before terraform destroy runs
        assert len(emptied_buckets) == 5, f"Expected 5 buckets emptied before destroy, got {len(emptied_buckets)}"
        yield _make_progress_event("apply_complete", "destroy done")

    with (
        patch("app.services.stack_deployment._empty_storage_bucket", side_effect=mock_empty_bucket),
        patch("app.services.stack_deployment._run_destroy", side_effect=mock_run_destroy),
    ):
        events = []
        async for event in destroy_storage(session, user_id=user_id):
            events.append(event)

    assert destroy_called, "terraform destroy should have been called"
    assert set(emptied_buckets) == set(bucket_names.values())

    # Should yield progress events about emptying
    messages = [e.message for e in events]
    assert any("Emptying" in m or "emptying" in m for m in messages)


@pytest.mark.asyncio
async def test_destroy_storage_skips_empty_for_null_buckets(session):
    """destroy_storage skips bucket-emptying for buckets with null or missing names."""
    from app.services.stack_deployment import destroy_storage

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")

    # Only set two real bucket names, rest are null
    await _set_config(session, "ingest_bucket_name", "bioaf-ingest-test-abc123")
    await _set_config(session, "raw_bucket_name", "bioaf-raw-test-abc123")
    await _set_config(session, "working_bucket_name", "null")
    await _set_config(session, "results_bucket_name", "null")
    await _set_config(session, "config_backups_bucket_name", "null")
    await session.commit()

    emptied_buckets: list[str] = []

    async def mock_empty_bucket(sess, bucket_name):
        emptied_buckets.append(bucket_name)
        return 0

    async def mock_run_destroy(sess, uid, module_name):
        yield _make_progress_event("apply_complete", "destroy done")

    with (
        patch("app.services.stack_deployment._empty_storage_bucket", side_effect=mock_empty_bucket),
        patch("app.services.stack_deployment._run_destroy", side_effect=mock_run_destroy),
    ):
        async for _ in destroy_storage(session, user_id=user_id):
            pass

    # Only the two real buckets should have been emptied
    assert len(emptied_buckets) == 2
    assert "bioaf-ingest-test-abc123" in emptied_buckets
    assert "bioaf-raw-test-abc123" in emptied_buckets


# -----------------------------------------------------------------------
# sync_compute_config tests
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_compute_config_writes_cluster_values(session):
    """sync_compute_config reads terraform outputs and writes to platform_config."""
    from unittest.mock import AsyncMock

    from app.services.stack_deployment import sync_compute_config

    mock_outputs = {
        "cluster_name": {"value": "bioaf-test-abc"},
        "cluster_endpoint": {"value": "10.0.0.1"},
        "cluster_ca_cert": {"value": "dGVzdC1jZXJ0"},
    }

    with patch(
        "app.services.stack_deployment.TerraformExecutor.read_module_outputs",
        new=AsyncMock(return_value=mock_outputs),
    ):
        populated = await sync_compute_config(session)

    await session.commit()

    assert populated["gke_cluster_name"] == "bioaf-test-abc"
    assert populated["gke_cluster_endpoint"] == "10.0.0.1"
    assert populated["gke_cluster_ca_cert"] == "dGVzdC1jZXJ0"
    assert await _get_config(session, "gke_cluster_endpoint") == "10.0.0.1"
    assert await _get_config(session, "gke_cluster_ca_cert") == "dGVzdC1jZXJ0"


@pytest.mark.asyncio
async def test_sync_compute_config_writes_runner_sa_emails(session):
    """sync_compute_config persists the runner SA emails so the infra-update
    path records a newly added runner (e.g. cellxgene) in platform_config.
    Without this the cellxgene adapter can't annotate its KSA for Workload
    Identity and the dataset download 403s."""
    from unittest.mock import AsyncMock

    from app.services.stack_deployment import sync_compute_config

    mock_outputs = {
        "cluster_name": {"value": "bioaf-test"},
        "cluster_endpoint": {"value": "10.0.0.1"},
        "cluster_ca_cert": {"value": "Y2VydA=="},
        "notebook_runner_sa_email": {"value": "bioaf-notebook-runner@p.iam.gserviceaccount.com"},
        "cellxgene_runner_sa_email": {"value": "bioaf-cellxgene-runner@p.iam.gserviceaccount.com"},
    }

    with patch(
        "app.services.stack_deployment.TerraformExecutor.read_module_outputs",
        new=AsyncMock(return_value=mock_outputs),
    ):
        populated = await sync_compute_config(session)

    await session.commit()

    assert populated["cellxgene_runner_sa_email"] == "bioaf-cellxgene-runner@p.iam.gserviceaccount.com"
    assert await _get_config(session, "cellxgene_runner_sa_email") == "bioaf-cellxgene-runner@p.iam.gserviceaccount.com"
    assert await _get_config(session, "notebook_runner_sa_email") == "bioaf-notebook-runner@p.iam.gserviceaccount.com"


@pytest.mark.asyncio
async def test_sync_compute_config_skips_empty_outputs(session):
    """sync_compute_config does not overwrite config with empty values."""
    from unittest.mock import AsyncMock

    from app.services.stack_deployment import sync_compute_config

    await _set_config(session, "gke_cluster_endpoint", "existing-value")
    await session.commit()

    # Outputs with empty cluster_endpoint
    mock_outputs = {
        "cluster_name": {"value": "bioaf-test"},
        "cluster_endpoint": {"value": ""},
        "cluster_ca_cert": {"value": "Y2VydA=="},
    }

    with patch(
        "app.services.stack_deployment.TerraformExecutor.read_module_outputs",
        new=AsyncMock(return_value=mock_outputs),
    ):
        populated = await sync_compute_config(session)

    await session.commit()

    assert "gke_cluster_endpoint" not in populated
    # Original value preserved
    assert await _get_config(session, "gke_cluster_endpoint") == "existing-value"


# -----------------------------------------------------------------------
# get_cluster_status uses SA credentials
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_cluster_status_delegates_to_compute_adapter(session):
    """get_cluster_status reads the cluster control plane via the compute
    adapter's get_cluster_detail (which owns GKE identity/credentials now) and
    surfaces it as StackStatus. Credential handling moved into the adapter with
    the Stage 3b.4 SDK drain."""
    from unittest.mock import AsyncMock

    from app.adapters.models import ClusterDetail, NodePoolStatus
    from app.services.stack_deployment import get_cluster_status

    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "compute_stack", "kubernetes")
    await _set_config(session, "storage_deployed", "true")
    await session.commit()

    detail = ClusterDetail(
        name="bioaf-test",
        status="RUNNING",
        node_count=0,
        node_pools=[
            NodePoolStatus(
                name="bioaf-pipelines",
                machine_type="n2-highmem-16",
                min_nodes=0,
                max_nodes=10,
                current_nodes=0,
                spot=True,
                status="RUNNING",
            ),
            NodePoolStatus(
                name="bioaf-interactive",
                machine_type="n2-standard-4",
                min_nodes=0,
                max_nodes=3,
                current_nodes=0,
                spot=False,
                status="RUNNING",
            ),
        ],
    )

    detail_mock = AsyncMock(return_value=detail)
    with patch(
        "app.adapters.compute.kubernetes.KubernetesComputeProvider.get_cluster_detail",
        detail_mock,
    ):
        result = await get_cluster_status(session)

    detail_mock.assert_awaited_once()
    assert result.compute_deployed is True
    assert result.cluster is not None
    assert result.cluster.cluster_name == "bioaf-test"
    assert result.cluster.pipeline_pool.machine_type == "n2-highmem-16"


# -----------------------------------------------------------------------
# Orphaned resource logging tests
# -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deploy_stack_logs_orphan_on_compute_failure(session):
    """When compute fails, the expected cluster is logged as an orphaned resource."""
    from app.services.stack_deployment import deploy_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "gcp_credentials_configured", "true")
    await _set_config(session, "terraform_initialized", "true")
    await _set_config(session, "compute_deployed", "false")
    await _set_config(session, "storage_deployed", "true")
    await _set_config(session, "org_slug", "demo")
    await _set_config(session, "gcp_project_id", "test-project")
    await _set_config(session, "gcp_zone", "us-central1-a")
    await session.commit()

    async def mock_run_module(sess, uid, module_name, retryable=None):
        yield _make_progress_event("apply_error", "compute failed")

    with patch("app.services.stack_deployment._run_module", side_effect=mock_run_module):
        events = []
        async for event in deploy_stack(session, "kubernetes", user_id=user_id):
            events.append(event)

    assert any(e.event_type == "stack_error" for e in events)

    # Verify orphaned resource was logged with the deploy_suffix
    row = (
        await session.execute(text("SELECT resource_type, resource_name FROM orphaned_resources LIMIT 1"))
    ).fetchone()
    assert row is not None
    assert row[0] == "gke_cluster"
    assert row[1].startswith("bioaf-demo-")
    assert len(row[1].rsplit("-", 1)[-1]) == 6  # suffix is 6 hex chars


@pytest.mark.asyncio
async def test_teardown_stack_logs_orphan_on_failure(session):
    """When teardown fails, the cluster is logged as orphaned."""
    from app.services.stack_deployment import teardown_stack

    _, user_id = await _seed_org_and_user(session)

    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "compute_stack", "kubernetes")
    await _set_config(session, "gke_cluster_name", "bioaf-demo-abc123")
    await _set_config(session, "org_slug", "demo")
    await _set_config(session, "gcp_project_id", "test-project")
    await _set_config(session, "gcp_zone", "us-central1-a")
    await session.commit()

    async def mock_destroy(sess, uid, module_name):
        yield _make_progress_event("apply_error", "destroy failed")

    with patch("app.services.stack_deployment._run_destroy", side_effect=mock_destroy):
        events = []
        async for event in teardown_stack(session, user_id=user_id):
            events.append(event)

    assert any(e.event_type == "stack_error" for e in events)

    row = (
        await session.execute(text("SELECT resource_type, resource_name FROM orphaned_resources LIMIT 1"))
    ).fetchone()
    assert row is not None
    assert row[0] == "gke_cluster"
    assert row[1] == "bioaf-demo-abc123"
