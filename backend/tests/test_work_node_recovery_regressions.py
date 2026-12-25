"""Work Node recovery regressions from an independent review (round 23), kept verbatim as the review wrote them.

The GCE cases drive the installed SDK's own operation wrapper (only its transport replaced), so error codes,
missing fields and refresh behavior are the SDK's. PostgreSQL, real adapters, simulated cloud responses. The Stop
cases stub output saving, so the assertions concern authorization and release only.
"""

import contextlib
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from app import database
from app.platform.work_node_journal import read_journal
from app.services import work_node_lifecycle as lifecycle, work_node_records as records
from tests import test_work_node_lifecycle as lifecycle_tests, test_work_node_login_key as login_tests

seed_environment = lifecycle_tests.seed_environment
seed_platform_config = lifecycle_tests.seed_platform_config
seed_project = lifecycle_tests.seed_project
seed_session_credentials = lifecycle_tests.seed_session_credentials
keyed_user = login_tests.keyed_user


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["quota", "capacity", "text_capacity", "ambiguous_quota", "timeout", "unchanged", "changed", "contradictory"],
)
async def test_gce_insert_operation(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Use the installed SDK's operation wrapper, replacing only the transport for the first insert."""
    from google.cloud import compute_v1 as c
    from google.auth.credentials import AnonymousCredentials
    from google.api_core.exceptions import DeadlineExceeded
    import threading

    main = threading.get_ident()
    sdk = c.InstancesClient(credentials=AnonymousCredentials())
    has_error = case in ("capacity", "text_capacity", "quota", "ambiguous_quota", "contradictory")
    quota = "quota" in case
    fake = lifecycle_tests.FakeGce(
        zone_behaviors={"us-central1-b": "quota" if quota else "stockout"}
        if has_error and case != "contradictory"
        else {}
    )
    get_threads = []
    responses = []

    def poll(request, *a, **kw):
        get_threads.append("main" if main == threading.get_ident() else "worker")
        if case == "timeout":
            raise DeadlineExceeded("not settled")
        return c.Operation(name=request.operation, status=c.Operation.Status.DONE, target_id=4242)

    sdk._transport = NS(
        _zone_operations_client=NS(get=poll),
        insert="insert",
        _wrapped_methods={"insert": lambda *a, **k: responses[0]},
        _credentials=AnonymousCredentials(),
    )
    orig = fake.insert
    ids = []

    def insert(**kw):
        op = orig(**kw)
        if kw["zone"] != "us-central1-b":
            return op
        if has_error:
            msg = (
                "does not have enough resources"
                if case in ("text_capacity", "ambiguous_quota", "contradictory")
                else "resource unavailable"
            )
            code = "QUOTA_EXCEEDED" if quota else "ZONE_RESOURCE_POOL_EXHAUSTED"
            reply = c.Operation(
                name=op.name,
                status=c.Operation.Status.DONE,
                http_error_status_code=403 if quota else 503,
                http_error_message=msg,
                error={"errors": [{"code": code, "message": msg}]},
                target_id=op.target_id,
            )
        else:
            reply = c.Operation(
                name=op.name, status=c.Operation.Status.RUNNING, target_id=9999 if case == "changed" else op.target_id
            )
        responses.append(reply)
        so = sdk.insert(**kw)
        ids.append((so.target_id, so.error_code))
        return so

    async with lifecycle_tests._cloud(session, "gcp", fake):
        with patch.object(lifecycle, "start_readiness") as ready, patch.object(fake, "insert", side_effect=insert):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            for z, n in fake.instances:
                fake.boot(z, n)
            if ready.call_count:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            bound = await lifecycle_tests._fresh(nid)
            await lifecycle_tests._seed(session, working_bucket_name="bioaf-working")
            with contextlib.ExitStack() as st:
                for p in lifecycle_tests._saved_then():
                    st.enter_context(p)
                status = await lifecycle_tests._stop(comp_bio_user, nid)
            row = await lifecycle_tests._fresh(nid)
            if case in ("changed", "contradictory"):
                assert (
                    len(fake.inserts()) == 1
                    and not bound.access_url
                    and not lifecycle_tests._vm_deletes("gcp", fake)
                    and row.sync_private_key
                )
            elif case == "timeout":
                assert get_threads and "main" not in get_threads
            elif quota:
                assert len(fake.inserts()) == 1 and bound.failure_reason == "quota_exceeded"
            elif has_error:
                assert len(fake.inserts()) == 2 and bound.status == "running" and status == "stopped"
            else:
                assert bound.access_url and status == "stopped" and len(lifecycle_tests._vm_deletes("gcp", fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp"])
@pytest.mark.parametrize("case", ["negative", "invisible", "complete_loss", "missing_op"])
async def test_gce_partial_reply(
    client,
    session,
    comp_bio_user,
    comp_bio_token,
    seed_environment,
    seed_project,
    keyed_user,
    seed_platform_config,
    cloud,
    case,
):
    """Compare a lost operation name with a completely lost reply and conflicting or absent inventory."""
    fake = lifecycle_tests.FakeGce(get_failures=0 if case in ("missing_op", "complete_loss") else 1)
    reply = []
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        oldcloud = fake.insert

        def partial(*args, **kwargs):
            res = oldcloud(*args, **kwargs)
            if case == "complete_loss":
                from google.api_core.exceptions import DeadlineExceeded

                raise DeadlineExceeded("lost")
            reply.append(str(res.target_id))
            return NS(
                name=None if case == "missing_op" else res.name,
                target_id=res.target_id,
                result=res.result,
                done=res.done,
            )

        with patch.object(fake, "insert", side_effect=partial), patch.object(lifecycle, "start_readiness") as ready:
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            lifecycle_tests._boot(cloud, fake)
            if case in ("negative", "invisible"):
                original_get = fake.get

                def miss(*args, **kwargs):
                    from google.api_core.exceptions import NotFound

                    if kwargs.get("instance"):
                        raise NotFound("not visible")
                    return original_get(*args, **kwargs)

                fake.get = miss
                if case == "negative":
                    fake.operations[-1]["error"] = "QUOTA_EXCEEDED"
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.call_count:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            after = await lifecycle_tests._fresh(nid)
            beforekey = keyed_user.ssh_public_key
            with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
                response = await client.post(
                    "/api/auth/me/ssh-key/generate", headers=login_tests._bearer(comp_bio_token)
                )
            await session.refresh(keyed_user)
            await lifecycle_tests._seed(session, working_bucket_name="bioaf-working")
            with contextlib.ExitStack() as st:
                for p in lifecycle_tests._saved_then():
                    st.enter_context(p)
                result = await lifecycle_tests._stop(comp_bio_user, nid)
            row = await lifecycle_tests._fresh(nid)
            assert response.status_code == 409 and beforekey == keyed_user.ssh_public_key
            if case in ("complete_loss", "missing_op"):
                assert after.access_url and result == "stopped" and len(lifecycle_tests._vm_deletes(cloud, fake)) == 1
            else:
                assert not after.access_url and row.sync_private_key and result == "stop_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["on_time", "late", "direct", "during_read"])
async def test_original_readiness_window(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Discover the VM after 270 seconds, then check both sides of the original 300-second deadline."""
    from botocore.exceptions import ReadTimeoutError
    from google.api_core.exceptions import DeadlineExceeded

    fake = (
        lifecycle_tests.FakeEc2(
            run_behaviors=[] if case == "direct" else [("lost", ReadTimeoutError(endpoint_url="https://ec2"))]
        )
        if cloud == "aws"
        else lifecycle_tests.FakeGce(
            zone_behaviors={} if case == "direct" else {"us-central1-b": ("made", DeadlineExceeded("no answer"))}
        )
    )
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        t0 = datetime.now(timezone.utc)
        now, clock = lifecycle_tests._clock(t0)
        with (
            clock,
            patch.object(lifecycle, "start_readiness") as ready,
            patch.object(lifecycle, "runner_may_still_run", return_value=False),
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            initial = await lifecycle_tests._fresh(nid)
            j0 = read_journal(initial.provider_metadata)
            deadline0 = lifecycle.launch_readiness_deadline(j0, initial.created_at)
            orig = adapter.settle_launch

            async def delayed(*args, **kwargs):
                r = await orig(*args, **kwargs)
                if case == "during_read":
                    now[0] = t0 + timedelta(seconds=312)
                return r

            now[0] = t0 + timedelta(seconds=270)
            if case != "direct":
                with patch.object(adapter, "settle_launch", side_effect=delayed):
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
            bound = await lifecycle_tests._fresh(nid)
            journal = read_journal(bound.provider_metadata)
            now[0] = t0 + timedelta(seconds=285 if case == "on_time" else 315)
            lifecycle_tests._boot(cloud, fake)
            if ready.call_count:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            row = await lifecycle_tests._fresh(nid)
            if case == "on_time":
                assert row.status == "running" and row.access_url
            else:
                assert row.status == "failed" and not row.access_url
            assert lifecycle.launch_readiness_deadline(journal, bound.created_at) == deadline0


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["before", "after", "none"])
async def test_stop_excludes_readiness(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Finish Stop before the claim or before the first poll. A late observer must do no work."""
    fake = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        original = records.bind_instance
        await lifecycle_tests._seed(session, working_bucket_name="bioaf-working")

        async def execute_stop(nid):
            with contextlib.ExitStack() as st:
                for p in lifecycle_tests._saved_then():
                    st.enter_context(p)
                status = await lifecycle_tests._stop(comp_bio_user, nid)
                assert status == "stopped"

        async def bind(*a, **kw):
            bound = await original(*a, **kw)
            assert bound
            nid = kw["node_id"]
            lifecycle_tests._boot(cloud, fake)
            if case == "before":
                await execute_stop(nid)
            return bound

        with (
            patch.object(lifecycle, "start_readiness") as ready,
            patch.object(records, "bind_instance", side_effect=bind),
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            if case == "after":
                await execute_stop(nid)
            before = await lifecycle_tests._fresh(nid)
            prev = read_journal(before.provider_metadata).readiness_runner
            with (
                patch.object(adapter, "observe_instance", wraps=adapter.observe_instance) as obs,
                patch.object(
                    lifecycle,
                    "_now",
                    return_value=datetime.now(timezone.utc) + timedelta(seconds=305 if case != "none" else 1),
                ),
            ):
                if ready.call_count:
                    await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            row = await lifecycle_tests._fresh(nid)
            j = read_journal(row.provider_metadata)
            if case == "none":
                assert row.status == "running" and row.access_url and obs.call_count == 1
            else:
                assert row.status == "stopped" and obs.call_count == 0 and prev == j.readiness_runner
                if case == "before":
                    assert not ready.call_count
