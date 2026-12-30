"""Work Node recovery regressions from an independent review (round 23), kept verbatim as the review wrote them.

The GCE cases drive the installed SDK's own operation wrapper (only its transport replaced), so error codes,
missing fields and refresh behavior are the SDK's. PostgreSQL, real adapters, simulated cloud responses. The Stop
cases stub output saving, so the assertions concern authorization and release only.
"""

import asyncio
import contextlib
import copy
import json
import threading
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from types import SimpleNamespace
from unittest.mock import patch

from typing import Any

import pytest


from app import database
from app.platform.work_node_inventory import released_record
from app.platform.work_node_journal import read_journal, read_marker
from app.services import runner_identity, work_node_lifecycle as lifecycle, work_node_records as records
from app.services import work_node_service as service
from tests import test_work_node_lifecycle as lifecycle_tests, test_work_node_login_key as login_tests

seed_environment = lifecycle_tests.seed_environment
seed_platform_config = lifecycle_tests.seed_platform_config
seed_project = lifecycle_tests.seed_project
seed_session_credentials = lifecycle_tests.seed_session_credentials
keyed_user = login_tests.keyed_user


def evidence_write(kw, *, guarded: bool) -> bool:
    """Whether a journal write is a read's evidence write (``_evidence_change``): ``guarded`` by the evidence its read
    read (``expected``), or the independent fallback (session, organization and attempt only). A sender's writes have
    no binding to guard on, so both of its evidence writes count as independent."""
    return "_evidence_change" in kw["change"].__qualname__ and (kw.get("expected") is not None) == guarded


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
            orig = adapter.launch_facts  # the provider's read (its facts), delayed

            async def delayed(*args, **kwargs):
                r = await orig(*args, **kwargs)
                if case == "during_read":
                    now[0] = t0 + timedelta(seconds=312)
                return r

            now[0] = t0 + timedelta(seconds=270)
            if case != "direct":
                with patch.object(adapter, "launch_facts", side_effect=delayed):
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


# -- Round 24: the reviewer's follow-up cases (insert history across polls and cancellation, a transient name miss,
# structured-only operation errors, discovery and heartbeat sharing a binding, retry after operator reconciliation).


async def stop_node(session, user, node_id):
    await lifecycle_tests._seed(session, working_bucket_name="bioaf-working")
    with contextlib.ExitStack() as stack:
        for p in lifecycle_tests._saved_then():
            stack.enter_context(p)
        return await lifecycle_tests._stop(user, node_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "clean",
        "stockout",
        "visible",
        "not_found_once",
        "structured_only",
        "intermediate_match",
        "intermediate_change",
        "cancel_match",
        "cancel_change",
    ],
)
async def test_insert_history(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Drive the SDK through multiple polls, a transient 404 and real cancellation at a worker barrier."""
    from google.cloud import compute_v1 as compute
    from google.auth.credentials import AnonymousCredentials
    from google.api_core.exceptions import NotFound

    sdk = compute.InstancesClient(credentials=AnonymousCredentials())
    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "stockout"} if case == "stockout" else {})
    first_zone = "us-central1-b"
    real_insert, real_get = fake.insert, fake.get
    responses = []
    history = []
    hidden = []
    polling = threading.Event()
    resume = threading.Event()
    finished = threading.Event()

    def poll(request, *args, **kw):
        try:
            if case.startswith("cancel"):
                polling.set()
                assert resume.wait(20)
            if case.startswith("intermediate") and len(history) == 1:
                target = 9999 if case == "intermediate_change" else 4242
                history.append(target)
                return compute.Operation(
                    name=request.operation, status=compute.Operation.Status.RUNNING, target_id=target
                )
            history.append(4242)
            return compute.Operation(name=request.operation, status=compute.Operation.Status.DONE, target_id=4242)
        finally:
            finished.set()

    sdk._transport = SimpleNamespace(
        _zone_operations_client=SimpleNamespace(get=poll),
        insert="insert",
        _wrapped_methods={"insert": lambda *a, **k: responses[0]},
        _credentials=AnonymousCredentials(),
    )

    def insert(**kw):
        op = real_insert(**kw)
        if kw["zone"] != first_zone:
            return op
        if case in ("stockout", "visible", "not_found_once", "structured_only"):
            code = "ZONE_RESOURCE_POOL_EXHAUSTED"
            fake.operations[-1]["error"] = code
            http = (
                {}
                if case == "structured_only"
                else {"http_error_status_code": 503, "http_error_message": "resource unavailable"}
            )
            response = compute.Operation(
                name=op.name,
                status=compute.Operation.Status.DONE,
                error={"errors": [{"code": code, "message": "resource unavailable"}]},
                target_id=op.target_id,
                **http,
            )
        else:
            target = 0 if case.startswith("intermediate") else 9999 if case == "cancel_change" else op.target_id
            response = compute.Operation(name=op.name, status=compute.Operation.Status.RUNNING, target_id=target)
        responses.append(response)
        history.append(response.target_id)
        return sdk.insert(**kw)

    def get(*args, **kw):
        if case == "not_found_once" and kw.get("instance") and kw.get("zone") == first_zone and not hidden:
            hidden.append(kw["instance"])
            raise NotFound("VM temporarily absent from the name lookup")
        return real_get(*args, **kw)

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with (
            patch.object(fake, "insert", side_effect=insert),
            patch.object(fake, "get", side_effect=get),
            patch.object(lifecycle, "start_readiness") as ready,
        ):
            launch = asyncio.create_task(
                lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            )
            if case.startswith("cancel"):
                try:
                    assert await asyncio.to_thread(polling.wait, 12)
                    launch.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await launch
                    nid = int(fake.inserts()[0]["instance"].labels["bioaf-session"])
                finally:
                    resume.set()
                assert await asyncio.to_thread(finished.wait, 10)
            else:
                nid = await launch
            for zone, name in fake.instances:
                fake.boot(zone, name)
            with patch.object(lifecycle, "runner_may_still_run", return_value=False):
                if not ready.called:
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
                if ready.called:
                    await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
                bound = await lifecycle_tests._fresh(nid)
                stopped = await stop_node(session, comp_bio_user, nid)
            after = await lifecycle_tests._fresh(nid)
            deletes = len(lifecycle_tests._vm_deletes("gcp", fake))
            if case in ("clean", "stockout", "intermediate_match", "cancel_match"):
                assert len(fake.inserts()) == (2 if case == "stockout" else 1)
                assert bound.status == "running" and bound.access_url and stopped == "stopped" and deletes == 1
            else:
                if case == "not_found_once":
                    assert hidden
                assert len(fake.inserts()) == 1
                assert not bound.access_url and not bound.provider_instance_id
                assert not deletes and stopped == "stop_failed" and after.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("handoff", [False, True], ids=["discovery_alone", "heartbeat_claims_first"])
async def test_discovery_and_heartbeat_share_binding(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    handoff,
):
    """Let another heartbeat claim after discovery binds, before discovery claims readiness."""
    from botocore.exceptions import ReadTimeoutError
    from google.api_core.exceptions import DeadlineExceeded
    from app.services import work_node_service as service

    fake = (
        lifecycle_tests.FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
        if cloud == "aws"
        else lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("lost"))})
    )
    start = datetime.now(timezone.utc)
    clock, controlled = lifecycle_tests._clock(start)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        with (
            controlled,
            patch.object(lifecycle, "start_readiness") as ready,
            patch.object(lifecycle, "runner_may_still_run", return_value=False),
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            lifecycle_tests._boot(cloud, fake)
            assert not ready.called
            clock[0] = start + timedelta(seconds=270)
            original = lifecycle.claim_readiness

            async def interleave(*args, **kwargs):
                if handoff and kwargs.get("ended"):
                    with patch.object(service, "_PROCESS_TOKEN", "second-worker"):
                        await lifecycle.advance_launches(adapter, database.async_session_factory)
                    assert ready.call_count == 1
                return await original(*args, **kwargs)

            with patch.object(lifecycle, "claim_readiness", side_effect=interleave):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            assert ready.call_count == 1
            worker = "second-worker" if handoff else service._PROCESS_TOKEN
            with patch.object(service, "_PROCESS_TOKEN", worker):
                result = await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            assert result == "running", result
            first = await lifecycle_tests._fresh(nid)
            clock[0] = start + timedelta(seconds=330)
            ready.reset_mock()
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            final = await lifecycle_tests._fresh(nid)
            assert first.status == "running" and final.status == "running" and final.access_url


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bound_removed", "conflict_live", "conflict_removed"])
async def test_retry_after_operator_reconciliation(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """An operator has verified the only named ID and removed it. Retry must examine the new proof."""
    from tests.support.work_node_clouds import FakeGceOperation

    fake = lifecycle_tests.FakeGce()
    real_insert = fake.insert

    def insert(project, zone, instance_resource):
        operation = real_insert(project=project, zone=zone, instance_resource=instance_resource)
        if case == "bound_removed":
            return operation
        fake.operations[-1]["error"] = "QUOTA_EXCEEDED"
        return FakeGceOperation(fake, zone, instance_resource.name, "quota")

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with patch.object(fake, "insert", side_effect=insert), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        initial = await lifecycle_tests._fresh(nid)
        (request,) = read_journal(initial.provider_metadata).requests
        ((zone, name),) = fake.instances
        assert request.instance_id == str(fake.instances[(zone, name)].id)
        if case != "bound_removed":
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        if case.endswith("_removed"):
            # The cloud now reports one successful insert and a successful external delete for that exact VM.
            fake.operations[0]["error"] = None
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
            assert not fake.instances
            assert str(fake.operations[-1]["target_id"]) == request.instance_id
        count = len(fake.calls)
        with patch.object(adapter, "launch_facts", wraps=adapter.launch_facts) as settled:
            result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        calls = [name for name, _ in fake.calls[count:]]
        assert "delete" not in calls
        if case == "conflict_live":
            assert result == "stop_failed" and final.sync_private_key
        else:
            if case == "conflict_removed":
                assert settled.call_count, "the retry examined the provider's new evidence"
            assert result == "stopped" and not final.sync_private_key


# -- Round 25: evidence cases (first evidence and cancellation, removal proof per named ID, recovery-only operation
# evidence, operator removal before Stop on both clouds).


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["cancel_match", "cancel_change", "success", "message_only", "coded_error"])
async def test_first_evidence(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Cancel after the first evidence commit or feed an error entry with an absent code through the real SDK."""
    from google.cloud import compute_v1 as compute
    from google.auth.credentials import AnonymousCredentials
    from app.services import work_node_records as records

    sdk = compute.InstancesClient(credentials=AnonymousCredentials())
    fake = lifecycle_tests.FakeGce()
    real_insert = fake.insert
    responses = []

    def poll(request, *args, **kw):
        return compute.Operation(name=request.operation, status=compute.Operation.Status.DONE, target_id=4242)

    sdk._transport = SimpleNamespace(
        _zone_operations_client=SimpleNamespace(get=poll),
        insert="insert",
        _wrapped_methods={"insert": lambda *a, **k: responses[0]},
        _credentials=AnonymousCredentials(),
    )

    def insert(**kw):
        op = real_insert(**kw)
        fields = {}
        if case in ("message_only", "coded_error"):
            entry = {"message": "Operation failed"}
            if case == "coded_error":
                entry["code"] = "QUOTA_EXCEEDED"
            fields["error"] = {"errors": [entry]}
            fake.operations[-1]["error"] = "QUOTA_EXCEEDED"
        responses.append(
            compute.Operation(
                name=op.name,
                status=compute.Operation.Status.RUNNING if case.startswith("cancel") else compute.Operation.Status.DONE,
                target_id=9999 if case == "cancel_change" else op.target_id,
                **fields,
            )
        )
        return sdk.insert(**kw)

    saved = asyncio.Event()
    real_commit = records.update_journal

    async def commit(*a, **k):
        j = await real_commit(*a, **k)
        if case.startswith("cancel") and j and j.requests and j.requests[0].operation and not saved.is_set():
            saved.set()
            await asyncio.Event().wait()
        return j

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with (
            patch.object(fake, "insert", side_effect=insert),
            patch.object(records, "update_journal", side_effect=commit),
            patch.object(lifecycle, "start_readiness") as ready,
        ):
            task = asyncio.create_task(
                lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            )
            if case.startswith("cancel"):
                try:
                    await asyncio.wait_for(saved.wait(), timeout=20)
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                nid = int(fake.inserts()[0]["instance"].labels["bioaf-session"])
            else:
                nid = await task
            for zone, name in fake.instances:
                fake.boot(zone, name)
            with patch.object(lifecycle, "runner_may_still_run", return_value=False):
                if not ready.called:
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
                if ready.called:
                    await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
                bound = await lifecycle_tests._fresh(nid)
                stopped = await stop_node(session, comp_bio_user, nid)
            after = await lifecycle_tests._fresh(nid)
            deletes = len(lifecycle_tests._vm_deletes("gcp", fake))
            assert len(fake.inserts()) == 1
            if case in ("cancel_match", "success"):
                assert bound.status == "running" and bound.access_url and stopped == "stopped" and deletes == 1
            else:
                assert not bound.access_url and not bound.provider_instance_id
                assert not deletes and stopped == "stop_failed" and after.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "bound_removed",
        "one_removed",
        "both_removed",
        "second_live",
        "first_live",
        "missing_date",
        "bad_date",
        "old_date",
        "http_failure",
        "discovered_removed",
    ],
)
async def test_removal_evidence(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Exercise independent proof for each named ID, and durable accounting after a proven external delete."""
    from app.services.session_credential_service import SessionCredentialService
    from app.exceptions import ConflictError
    from tests.support.work_node_clouds import FakeGceOperation
    from google.cloud import compute_v1 as compute

    fake = lifecycle_tests.FakeGce()
    original = fake.insert
    original_list = fake.list

    def insert(project, zone, instance_resource):
        op = original(project=project, zone=zone, instance_resource=instance_resource)
        if case == "bound_removed":
            return op
        if case in ("second_live", "both_removed"):

            class Multi:
                name = op.name
                target_id = 9999

                def done(self):
                    self.target_id = op.target_id
                    return True

            return Multi()
        fake.operations[-1]["error"] = "QUOTA_EXCEEDED"
        return FakeGceOperation(fake, zone, instance_resource.name, "quota")

    def list_rows(*args, **kwargs):
        for row in original_list(*args, **kwargs):
            if case == "http_failure" and getattr(row, "operation_type", "") == "delete":
                yield compute.Operation(
                    name=row.name,
                    operation_type="delete",
                    target_link=row.target_link,
                    target_id=row.target_id,
                    insert_time=row.insert_time,
                    status=compute.Operation.Status.DONE,
                    http_error_status_code=403,
                    http_error_message="Refused",
                )
            else:
                yield row

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:

        async def can_change():
            try:
                with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
                    async with database.async_session_factory() as db:
                        await SessionCredentialService.assert_key_replaceable(
                            db, comp_bio_user.id, comp_bio_user.organization_id
                        )
            except ConflictError:
                return False
            return True

        with patch.object(fake, "insert", side_effect=insert), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = fake.instances
        if case not in ("bound_removed", "discovered_removed"):
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        fake.operations[0]["error"] = None
        fake.caller = "operator@example.invalid"
        if case in ("second_live", "both_removed"):
            fake.operations.append(
                {
                    "zone": zone,
                    "name": name,
                    "type": "delete",
                    "status": "DONE",
                    "error": None,
                    "target_id": 9999,
                    "user": fake.caller,
                    "insert_time": datetime.now(timezone.utc).isoformat(),
                    "op_name": "delete-9999",
                }
            )
            if case == "second_live":
                inst = fake.instances.pop((zone, name))
                inst.name = name + "-renamed"
                fake.instances[(zone, inst.name)] = inst
        if case not in ("second_live", "first_live"):
            fake.delete(project=fake.project, zone=zone, instance=name)
        if case in ("missing_date", "bad_date", "old_date"):
            fake.operations[-1]["insert_time"] = {
                "missing_date": "",
                "bad_date": "broken",
                "old_date": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
            }[case]
        count = len(fake.calls)
        with patch.object(fake, "list", side_effect=list_rows):
            if case == "discovered_removed":
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            discovered = await lifecycle_tests._fresh(nid)
            result = await stop_node(session, comp_bio_user, nid)
            final = await lifecycle_tests._fresh(nid)
            meta = final.provider_metadata
            gap = meta.get("file_work", {}).get("evidence_gap")
            gone = bool(meta.get("stop", {}).get("gone"))
            eligible = await can_change()
            fake.operations.clear()
            after = await can_change()
            assert "delete" not in [op for op, _ in fake.calls[count:]]
            if case == "discovered_removed":
                assert discovered.failure_message != lifecycle.NOTHING_CREATED_MESSAGE
            if case in ("first_live", "second_live", "missing_date", "bad_date", "old_date", "http_failure"):
                assert result == "stop_failed" and final.sync_private_key and not eligible
            else:
                assert result == "stopped" and not final.sync_private_key
                assert gap == "vm_removed_before_save" and gone and eligible and after


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "failed_no_id", "failed_late_id", "http_only", "structured_error"])
async def test_recovery_evidence(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Only recovery sees the terminal operation. An error carrying a target is never proof either way."""
    from google.cloud import compute_v1 as compute
    from google.api_core.exceptions import DeadlineExceeded, NotFound

    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"} if case == "failed_no_id" else {})
    orig_insert, orig_get = fake.insert, fake.get
    observations = []

    def insert(**kw):
        op = orig_insert(**kw)

        def done():
            raise DeadlineExceeded("initial wait cut short")

        return SimpleNamespace(name=op.name, target_id=0, done=done)

    def get(*a, **kw):
        if kw.get("instance") and case == "failed_late_id":
            raise NotFound("Name not visible yet")
        row = orig_get(*a, **kw)
        if not kw.get("operation"):
            return row
        fields: dict[str, object] = {}
        if case in ("failed_no_id", "failed_late_id", "structured_error"):
            fields["error"] = {"errors": [{"code": "QUOTA_EXCEEDED", "message": "Rejected"}]}
        if case == "http_only":
            fields["http_error_status_code"] = 403
            fields["http_error_message"] = "Refused"
        observations.append(row.target_id)
        return compute.Operation(
            name=row.name,
            operation_type="insert",
            target_link=row.target_link,
            target_id=row.target_id,
            insert_time=datetime.now(timezone.utc).isoformat(),
            status=compute.Operation.Status.DONE,
            **fields,
        )

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with (
            patch.object(fake, "insert", side_effect=insert),
            patch.object(fake, "get", side_effect=get),
            patch.object(lifecycle, "start_readiness") as ready,
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            req = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).requests[0]
            assert req.operation and not req.instance_id
            for zone, name in fake.instances:
                fake.boot(zone, name)
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            bound = await lifecycle_tests._fresh(nid)
            stopped = await stop_node(session, comp_bio_user, nid)
            after = await lifecycle_tests._fresh(nid)
            deletes = len(lifecycle_tests._vm_deletes("gcp", fake))
            assert observations and len(fake.inserts()) == 1
            if case == "success":
                assert bound.status == "running" and bound.access_url and stopped == "stopped" and deletes == 1
            elif case == "failed_no_id":
                assert not bound.access_url and stopped == "stopped" and not deletes and not after.sync_private_key
            else:
                assert not bound.access_url and not bound.provider_instance_id
                assert not deletes and stopped == "stop_failed" and after.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("partial", [False, True], ids=["bound", "unbound"])
async def test_operator_removed_before_stop(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    partial,
):
    """Each launch reports an ID. Only the partial reply lacks enough evidence to bind immediately."""
    from google.api_core.exceptions import NotFound

    fake = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(lifecycle, "start_readiness"))
            if partial and cloud == "aws":
                orig = fake.run_instances

                def run(**kw):
                    response = orig(**kw)
                    response["Instances"][0].pop("ClientToken")
                    return response

                stack.enter_context(patch.object(fake, "run_instances", side_effect=run))
            if partial and cloud == "gcp":
                orig_get = fake.get

                def get(*args, **kw):
                    if kw.get("instance"):
                        raise NotFound("VM not readable immediately after insert")
                    return orig_get(*args, **kw)

                stack.enter_context(patch.object(fake, "get", side_effect=get))
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        initial = await lifecycle_tests._fresh(nid)
        req = read_journal(initial.provider_metadata).requests[0]
        assert req.instance_id and bool(initial.provider_instance_id) != partial
        if cloud == "aws":
            fake.terminate_instances(InstanceIds=[req.instance_id])
        else:
            ((zone, name),) = list(fake.instances)
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
        before = len(lifecycle_tests._vm_deletes(cloud, fake))
        assert before == 1
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
        gone = bool(final.provider_metadata.get("stop", {}).get("gone"))
        assert len(lifecycle_tests._vm_deletes(cloud, fake)) == before
        assert result == "stopped" and not final.sync_private_key
        assert gap == "vm_removed_before_save" and gone


# -- The one GCE operation classifier (initial insert, recovery and deletion read operations only through it).


@pytest.mark.parametrize(
    "fields, state",
    [
        ({"status": "RUNNING"}, "pending"),
        ({"status": "PENDING"}, "pending"),
        ({"status": "DONE"}, "succeeded"),
        ({"status": "DONE", "error": {"errors": [{"code": "QUOTA_EXCEEDED", "message": "x"}]}}, "failed"),
        ({"status": "DONE", "error": {"errors": [{"message": "Operation failed"}]}}, "failed"),
        ({"status": "DONE", "http_error_status_code": 403}, "failed"),
        ({"status": "DONE", "http_error_message": "Refused"}, "failed"),
        ({}, "inconclusive"),
    ],
)
def test_the_gce_operation_classifier_reads_every_shape_one_way(fields, state):
    from google.cloud import compute_v1 as compute

    from app.adapters.work_nodes.gce import operation_evidence

    op = compute.Operation(
        **{**fields, **({"status": getattr(compute.Operation.Status, fields["status"])} if "status" in fields else {})}
    )
    assert operation_evidence(op).state == state


@pytest.mark.parametrize(
    "stamp, dated",
    [("", False), ("broken", False), ("2026-12-25T10:00:00Z", True), ("2026-12-25T10:00:00+00:00", True)],
)
def test_the_gce_operation_classifier_never_invents_a_time(stamp, dated):
    from google.cloud import compute_v1 as compute

    from app.adapters.work_nodes.gce import _dated_since, operation_evidence

    op = compute.Operation(status=compute.Operation.Status.DONE, insert_time=stamp)
    assert (operation_evidence(op).at is not None) == dated
    assert _dated_since(op, "2026-12-25T09:00:00+00:00") == dated
    assert not _dated_since(op, None) and not _dated_since(op, "broken")


# -- Round 26: settlement evidence combinations (ID history across discovery rounds and VM visibility, deletion
# beside an outstanding insert, removal as a distinct outcome, lost operation references and dates, paired
# operator recovery on both clouds).


def initial_timeout(fake, first=0):
    """The response supplied only an operation name (and optionally a first ID)."""
    from google.api_core.exceptions import DeadlineExceeded

    orig = fake.insert

    def insert(**kw):
        op = orig(**kw)

        def done():
            raise DeadlineExceeded("initial wait cut short")

        return SimpleNamespace(name=op.name, target_id=first, done=done)

    return patch.object(fake, "insert", side_effect=insert)


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [False, True], ids=["miss", "visible"])
@pytest.mark.parametrize("evidence", ["same", "pending", "failure", "different"])
async def test_discovery_id_history(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    visible,
    evidence,
):
    """Two discovery rounds. The operation names an ID in the first round. Only visibility varies."""
    from google.api_core.exceptions import NotFound

    fake = lifecycle_tests.FakeGce()
    real_get = fake.get

    def lookup(*a, **kw):
        if not visible and kw.get("instance"):
            raise NotFound("one transient name miss")
        return real_get(*a, **kw)

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        with initial_timeout(fake):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        req = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).requests[0]
        assert req.operation and not req.named_ids
        lifecycle_tests._boot("gcp", fake)
        op = fake.operations[0]
        original = op.copy()
        seen = 4242 if evidence == "same" else 9999
        op.update(
            status="DONE" if evidence in ("failure", "different") else "RUNNING",
            target_id=seen,
            error="QUOTA_EXCEEDED" if evidence == "failure" else None,
        )
        with patch.object(fake, "get", side_effect=lookup):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        assert not ready.called
        ids = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).requests[0].named_ids
        op.update(original)
        with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        deletes = len(lifecycle_tests._vm_deletes("gcp", fake))
        assert len(fake.inserts()) == 1
        if evidence == "same":
            assert bound.status == "running" and bound.access_url and result == "stopped" and deletes == 1
        else:
            assert not bound.access_url and not bound.provider_instance_id
            assert not deletes and result == "stop_failed" and final.sync_private_key
        assert str(seen) in ids


async def key_eligible(adapter, user):
    from app.services.session_credential_service import SessionCredentialService
    from app.exceptions import ConflictError

    try:
        with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
            async with database.async_session_factory() as db:
                await SessionCredentialService.assert_key_replaceable(db, user.id, user.organization_id)
    except ConflictError:
        return False
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["removed", "second_live", "pending", "gate_only", "gate_unknown"])
async def test_deleted_and_outstanding(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """After expiry, the original recorded operation may have progressed. Compare it with the operator's proof."""
    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        first = 0 if case.startswith("gate_") else 4242
        with initial_timeout(fake, first), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = fake.instances
        op = fake.operations[0]
        op.update(status="RUNNING", target_id=first)
        with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(minutes=6)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        failed = await lifecycle_tests._fresh(nid)
        assert failed.status == "failed" and not failed.gce_instance_name
        before = read_journal(failed.provider_metadata)
        assert before.requests[0].operation
        inst = fake.instances[(zone, name)]
        if first:
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
        else:
            fake.instances.clear()
        if case == "second_live":
            inst.id = 9999
            inst.name = name + "-renamed"
            fake.instances[(zone, inst.name)] = inst
            op.update(status="DONE", target_id=9999)
        elif case == "removed":
            op.update(status="DONE", target_id=4242)
        elif case == "gate_only":
            op.update(status="RUNNING", target_id=4242)
        count = len(fake.calls)
        allowed = await key_eligible(adapter, comp_bio_user)
        after = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata)
        if case.startswith("gate_"):
            assert not allowed and after == before
            return
        stopped = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        calls = [n for n, _ in fake.calls[count:]]
        assert "delete" not in calls
        if case == "removed":
            assert allowed and stopped == "stopped" and not final.sync_private_key
        else:
            assert not allowed and stopped == "stop_failed" and final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["absent", "returns", "restart", "clean"])
async def test_removal_binding(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """An observation after proof of removal must not convert a conflicted identity into authority to use the VM."""
    import asyncio
    from tests.support.work_node_clouds import FakeGceOperation

    fake = lifecycle_tests.FakeGce()
    orig = fake.insert

    def insert(**kw):
        op = orig(**kw)
        if case == "clean":
            return op
        fake.operations[-1]["error"] = "QUOTA_EXCEEDED"
        return FakeGceOperation(fake, kw["zone"], kw["instance_resource"].name, "quota")

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with patch.object(fake, "insert", side_effect=insert), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        row = await lifecycle_tests._fresh(nid)
        inst = fake.instances[(zone, name)]
        if case != "clean":
            assert read_journal(row.provider_metadata).requests[0].conflicting
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
            if case == "restart":
                real_bind = lifecycle.bind_found

                async def interrupted(*a, **kw):
                    result = await real_bind(*a, **kw)
                    assert result
                    raise asyncio.CancelledError()

                with (
                    patch.object(lifecycle, "bind_found", side_effect=interrupted),
                    pytest.raises(asyncio.CancelledError),
                ):
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
            else:
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            if case in ("returns", "restart"):
                # Now a provider read contradicts the removal. The prior conflict still forbids any mutation.
                fake.instances[(zone, name)] = inst
        ready_called = False
        if case == "restart":
            with patch.object(lifecycle, "start_readiness") as ready:
                await lifecycle.advance_launches(adapter, database.async_session_factory)
                if ready.called:
                    ready_called = True
                    await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        n = len(lifecycle_tests._vm_deletes("gcp", fake))
        result = await stop_node(session, comp_bio_user, nid)
        delta = len(lifecycle_tests._vm_deletes("gcp", fake)) - n
        assert not ready_called, "a restart after the removal never starts readiness"
        if case == "clean":
            assert result == "stopped" and delta == 1
        else:
            assert not bound.access_url and not delta
            if case == "absent":
                assert result == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "dated",
        "old",
        "missing",
        "malformed",
        "unreadable_first",
        "partial",
        "removed_known",
        "removed_partial",
        "removed_lost",
    ],
)
async def test_lost_reference(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Look up a launch after losing the operation name. Use the same dated proof for both removals."""
    from google.api_core.exceptions import DeadlineExceeded, NotFound

    fake = lifecycle_tests.FakeGce()
    original = fake.insert

    def insert(**kw):
        op = original(**kw)
        if case == "removed_known":

            def done():
                raise DeadlineExceeded("wait timed out")

            return SimpleNamespace(name=op.name, target_id=op.target_id, done=done)
        if case in ("partial", "removed_partial"):
            return SimpleNamespace(name=None, target_id=op.target_id, done=op.done, status=op.status)
        raise DeadlineExceeded("reply lost")

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with patch.object(fake, "insert", side_effect=insert), patch.object(lifecycle, "start_readiness") as ready:
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            row = await lifecycle_tests._fresh(nid)
            req = read_journal(row.provider_metadata).requests[0]
            assert not row.provider_instance_id
            assert bool(req.instance_id) == (case in ("partial", "removed_partial", "removed_known"))
            lifecycle_tests._boot("gcp", fake)
            ((zone, name),) = fake.instances
            stamp = datetime.now(timezone.utc)
            fake.operations[0]["insert_time"] = {
                "old": (stamp - timedelta(days=1)).isoformat(),
                "missing": "",
                "malformed": "not-a-time",
                "unreadable_first": "",
            }.get(case, stamp.isoformat())
            if case.startswith("removed"):
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
            n = len(lifecycle_tests._vm_deletes("gcp", fake))
            original_get = fake.get
            hide_once = []

            def lookup(*a, **k):
                if case == "unreadable_first" and k.get("instance") and not hide_once:
                    hide_once.append(True)
                    raise NotFound("transient 404")
                return original_get(*a, **k)

            with patch.object(fake, "get", side_effect=lookup):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            bound = await lifecycle_tests._fresh(nid)
            result = await stop_node(session, comp_bio_user, nid)
            final = await lifecycle_tests._fresh(nid)
            delta = len(lifecycle_tests._vm_deletes("gcp", fake)) - n
            gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
            if case.startswith("removed"):
                assert not delta and not bound.access_url and result == "stopped" and gap == "vm_removed_before_save"
            elif case in ("dated", "partial"):
                assert delta == 1 and bound.access_url and result == "stopped"
            else:
                assert not bound.access_url and result == "stop_failed" and not delta and final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("partial", [False, True], ids=["lost", "partial"])
async def test_paired_operator_recovery(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    partial,
):
    """The reply was lost or reported an ID alone. There is independent proof of creation and removal."""
    from google.api_core.exceptions import DeadlineExceeded

    fake = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(lifecycle, "start_readiness"))
            if cloud == "aws":
                orig = fake.run_instances

                def run(**kw):
                    response = orig(**kw)
                    if not partial:
                        raise TimeoutError("RunInstances reply lost")
                    response["Instances"][0].pop("ClientToken")
                    return response

                stack.enter_context(patch.object(fake, "run_instances", side_effect=run))
            else:
                orig_insert = fake.insert

                def insert(**kw):
                    op = orig_insert(**kw)
                    if not partial:
                        raise DeadlineExceeded("insert reply lost")
                    return SimpleNamespace(name=None, target_id=op.target_id, done=op.done, status=op.status)

                stack.enter_context(patch.object(fake, "insert", side_effect=insert))
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        initial = await lifecycle_tests._fresh(nid)
        req = read_journal(initial.provider_metadata).requests[0]
        assert not initial.provider_instance_id and bool(req.instance_id) == partial
        if cloud == "aws":
            fake.terminate_instances(InstanceIds=list(fake.instances))
        else:
            ((zone, name),) = list(fake.instances)
            fake.operations[0]["insert_time"] = datetime.now(timezone.utc).isoformat()
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
        with patch.object(lifecycle, "start_readiness"):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        result = await stop_node(session, comp_bio_user, nid)
        after_retry = result if result == "stopped" else await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
        assert len(lifecycle_tests._vm_deletes(cloud, fake)) == 1
        assert after_retry == "stopped" and not final.sync_private_key and gap == "vm_removed_before_save"


# -- Round 27: settlement and release (removal as a fact, recovery before binding on both clouds, restart after the
# release proof, upgraded journals, removal validity at the key check, referenced operations).


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "live",
        "removed",
        "simultaneous",
        "concurrent_delete",
        "deletes_unreadable",
        "later",
        "later_history_missing",
        "end_interrupted",
        "record_interrupted",
    ],
)
async def test_removal_as_a_fact(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """A clean insert, not a previously conflicted one. Present contradictory facts together and across reads."""
    import asyncio
    from google.api_core.exceptions import ServiceUnavailable

    fake: Any = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with initial_timeout(fake, 4242), patch.object(lifecycle, "start_readiness") as ready:
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            row = await lifecycle_tests._fresh(nid)
            assert not row.provider_instance_id and not read_journal(row.provider_metadata).requests[0].conflicting
            lifecycle_tests._boot("gcp", fake)
            ((zone, name),) = fake.instances
            inst = fake.instances[(zone, name)]
            if case != "live":
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
            if case in ("simultaneous", "concurrent_delete", "deletes_unreadable"):
                fake.instances[(zone, name)] = inst
                if case == "concurrent_delete":
                    fake.operations[-1]["status"] = "RUNNING"
            orig_list = fake.list

            def listed(*a, **kw):
                if case == "deletes_unreadable" and 'operationType = "delete"' in getattr(
                    kw.get("request"), "filter", ""
                ):
                    raise ServiceUnavailable("the delete operation page is unavailable")
                return orig_list(*a, **kw)

            n = len(lifecycle_tests._vm_deletes("gcp", fake))
            with patch.object(fake, "list", side_effect=listed):
                if case in ("end_interrupted", "record_interrupted"):
                    hook = "_end_discovery" if case == "end_interrupted" else "bind_found"
                    real = getattr(lifecycle, hook)

                    async def interrupt(*a, **kw):
                        await real(*a, **kw)
                        raise asyncio.CancelledError

                    with patch.object(lifecycle, hook, side_effect=interrupt), pytest.raises(asyncio.CancelledError):
                        await lifecycle.advance_launches(adapter, database.async_session_factory)
                    with patch.object(
                        lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)
                    ):
                        await lifecycle.advance_launches(adapter, database.async_session_factory)
                else:
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
                if ready.called:
                    await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
                bound = await lifecycle_tests._fresh(nid)
                removal = read_journal(bound.provider_metadata).removal
                if case.startswith("later"):
                    assert removal and not bound.provider_instance_id
                    fake.instances[(zone, name)] = inst
                    if case == "later_history_missing":
                        fake.operations.pop()
                eligible = await key_eligible(adapter, comp_bio_user)
                result = await stop_node(session, comp_bio_user, nid)
                final = await lifecycle_tests._fresh(nid)
                delta = len(lifecycle_tests._vm_deletes("gcp", fake)) - n
                gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
                # The login key may change only once every VM is proven gone (never while one is live or contradicted).
                assert eligible == (case == "removed" or case.endswith("_interrupted"))
                if case == "live":
                    assert bound.access_url and delta == 1 and result == "stopped"
                elif case == "removed" or case.endswith("_interrupted"):
                    assert not delta and gap == "vm_removed_before_save" and result == "stopped"
                    assert bound.status == "failed" and bound.failure_message == lifecycle.REMOVED_MESSAGE
                else:
                    assert not bound.access_url and not delta and not final.provider_instance_id
                    assert result == "stop_failed" and final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["same", "changed", "two_then_one", "second_page_fails", "cancelled"])
async def test_recovery_before_binding(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Recovery sees IDs before verification or before the last page. The next pass sees one verified VM."""
    import asyncio
    import copy
    from google.api_core.exceptions import ServiceUnavailable

    fake: Any = (
        lifecycle_tests.FakeEc2(run_behaviors=[("lost", TimeoutError("reply lost"))])
        if cloud == "aws"
        else lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": ("made", TimeoutError("reply lost"))})
    )
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        with patch.object(lifecycle, "start_readiness") as ready:
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            first = await lifecycle_tests._fresh(nid)
            assert not first.provider_instance_id and not read_journal(first.provider_metadata).requests[0].named_ids
            lifecycle_tests._boot(cloud, fake)
            ((key, vm),) = fake.instances.items()
            one = str(key) if cloud == "aws" else str(vm.id)
            other = "i-00000000000000999" if cloud == "aws" else "9999"
            observed = []
            if cloud == "gcp":
                orig_get = fake.get
                orig_list = fake.list

                def get(*a, **kw):
                    if kw.get("instance"):
                        observed.append(str(vm.id))
                        if len(observed) == 2:
                            raise ServiceUnavailable("verification read unavailable")
                    return orig_get(*a, **kw)

                def listed(*a, **kw):
                    for row in orig_list(*a, **kw):
                        yield row
                        if case == "second_page_fails" and getattr(row, "operation_type", None) == "insert":
                            raise ServiceUnavailable("second page lost after returning one insert")

                if case == "two_then_one":
                    fake.operations.append({**fake.operations[0], "op_name": "second-insert", "target_id": int(other)})
            else:
                orig_describe = fake.describe_instances
                orig_pager = fake.get_paginator

                def describe(**kw):
                    if kw.get("InstanceIds"):
                        observed.extend(kw["InstanceIds"])
                        raise TimeoutError("verification read unavailable")
                    return orig_describe(**kw)

                def pager(*a, **kw):
                    base = orig_pager(*a, **kw)

                    def pages(**request):
                        for page in base.paginate(**request):
                            yield page
                            if case == "second_page_fails":
                                raise TimeoutError("second page lost after returning one VM")

                    return SimpleNamespace(paginate=pages)

                if case == "two_then_one":
                    fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
            with contextlib.ExitStack() as stack:
                if cloud == "gcp":
                    stack.enter_context(patch.object(fake, "list", side_effect=listed))
                    if case in ("same", "changed"):
                        stack.enter_context(patch.object(fake, "get", side_effect=get))
                else:
                    stack.enter_context(patch.object(fake, "get_paginator", side_effect=pager))
                    if case in ("same", "changed"):
                        stack.enter_context(patch.object(fake, "describe_instances", side_effect=describe))
                if case == "cancelled":

                    async def stop_at_verification(binding, **_kw):
                        observed.append(binding["provider_instance_id"])
                        raise asyncio.CancelledError

                    stack.enter_context(patch.object(adapter, "observe_instance", side_effect=stop_at_verification))
                    with pytest.raises(asyncio.CancelledError):
                        await lifecycle.advance_launches(adapter, database.async_session_factory)
                else:
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
            before = await lifecycle_tests._fresh(nid)
            ids = read_journal(before.provider_metadata).requests[0].named_ids
            assert not ready.called and not before.provider_instance_id
            if case in ("same", "changed", "cancelled"):
                assert one in observed
            if case == "two_then_one":
                if cloud == "gcp":
                    fake.operations.pop()
                else:
                    fake.hidden.add(other)
            elif case != "same":
                if cloud == "aws":
                    fake.hidden.add(one)
                    fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
                else:
                    vm.id = int(other)
                    fake.operations[0].update(target_id=int(other))
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            bound = await lifecycle_tests._fresh(nid)
            stopped = await stop_node(session, comp_bio_user, nid)
            final = await lifecycle_tests._fresh(nid)
            deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
            if case == "same":
                assert bound.status == "running" and bound.access_url and stopped == "stopped" and deletes == 1
            else:
                assert not bound.access_url and not bound.provider_instance_id
                assert not deletes and stopped == "stop_failed" and final.sync_private_key
                assert one in ids
                if case == "two_then_one":
                    assert other in ids


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("binding", ["bound", "unbound"])
async def test_restart_after_gone(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    binding,
):
    """Cancel exactly after the release proof commits. Take over the expired claim without cloud history."""
    import asyncio
    from sqlalchemy import text
    from app.services.work_node_stop import StopClaim
    from app.platform.work_node_inventory import released_record

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(lifecycle, "start_readiness"))
            if binding == "unbound":
                if cloud == "gcp":
                    stack.enter_context(initial_timeout(fake, 4242))
                else:
                    fake.run_behaviors = [("lost", TimeoutError("no receipt"))]
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        initial = await lifecycle_tests._fresh(nid)
        assert bool(initial.provider_instance_id) == (binding == "bound")
        if cloud == "aws":
            fake.terminate_instances(InstanceIds=list(fake.instances))
        else:
            ((zone, name),) = fake.instances
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
        write = StopClaim.store_part

        async def die_after_write(self, key, value, **kw):
            await write(self, key, value, **kw)
            if key == "gone":
                raise asyncio.CancelledError()

        with patch.object(StopClaim, "store_part", die_after_write), pytest.raises(asyncio.CancelledError):
            await stop_node(session, comp_bio_user, nid)
        snapshot = await lifecycle_tests._fresh(nid)
        assert (
            snapshot.status == "stopping"
            and (snapshot.provider_metadata or {})["stop"]["gone"]["evidence_gap"] == "vm_removed_before_save"
        )
        valid = bool(released_record(snapshot))
        async with database.async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET stop_claimed_at=now()-interval '17 minutes' WHERE id=:id"),
                {"id": nid},
            )
            await db.commit()
        if cloud == "gcp":
            fake.operations.clear()
        else:
            fake.instances.clear()
        n = len(fake.calls)
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
        calls = [op for op, _ in fake.calls[n:]]
        assert result == "stopped" and gap == "vm_removed_before_save" and not final.sync_private_key
        assert valid and not calls and not final.stop_attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_upgraded_journal(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, version
):
    """A v1 GCE unbound launch and the v2 control both have dated proof of removal."""
    import json
    from sqlalchemy import text

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with initial_timeout(fake, 4242), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = fake.instances
        if version == 1:
            legacy = {
                "runner": {"process": "gone"},
                "requests": [{"key": zone, "zone": zone, "project": fake.project, "state": "created"}],
            }
            async with database.async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata=jsonb_set(provider_metadata #- '{allocation}', '{launch_journal}', CAST(:j AS jsonb)) WHERE id=:id"
                    ),
                    {"id": nid, "j": json.dumps(legacy)},
                )
                await db.commit()
        fake.caller = "operator@example.invalid"
        fake.delete(project=fake.project, zone=zone, instance=name)
        with patch.object(lifecycle, "runner_may_still_run", return_value=False):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            prior = await lifecycle_tests._fresh(nid)
            stored = read_journal(prior.provider_metadata)
            status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
        assert (
            status == "stopped"
            and gap == "vm_removed_before_save"
            and (final.provider_metadata or {})["stop"].get("gone")
        )
        assert stored.version == version and stored.removal


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["live", "complete", "wrong_id", "missing_identity", "wrong_zone", "other_request"])
async def test_removal_validity_at_key_check(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """A failed row with a damaged removal must still protect the key. Inject invalid documents only in the test DB."""
    import json
    from sqlalchemy import text

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with initial_timeout(fake, 4242), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = fake.instances
        if case == "complete":
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        else:
            fake.operations[0].update(status="RUNNING")
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(minutes=6)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        failed = await lifecycle_tests._fresh(nid)
        assert failed.status == "failed" and not failed.gce_instance_name
        req = read_journal(failed.provider_metadata).requests[0]
        assert req.instance_id == "4242" and req.operation
        if case not in ("complete", "live"):
            record = {
                "ids": ["4242"],
                "zone": zone,
                "instance_name": name,
                "operation": req.operation,
                "proven_at": datetime.now(timezone.utc).isoformat(),
            }
            if case == "wrong_id":
                record["ids"] = ["9999"]
            elif case == "missing_identity":
                record = {"ids": ["4242"]}
            elif case == "wrong_zone":
                record["zone"] = "us-central1-f"
            elif case == "other_request":
                record["operation"] = "other-insert"
            async with database.async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata=jsonb_set(provider_metadata, '{launch_journal,removal}', CAST(:j AS jsonb)) WHERE id=:id"
                    ),
                    {"id": nid, "j": json.dumps(record)},
                )
                await db.commit()
        allowed = await key_eligible(adapter, comp_bio_user)
        assert allowed == (case == "complete")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["clean", "old", "undated", "refused", "old_refusal", "another_refusal", "original_deleted", "renamed_deleted"],
)
async def test_referenced_operation(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """When an operation reference was saved, prove its ownership and time before acting on it."""
    failing = case in ("refused", "old_refusal", "another_refusal")
    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"} if failing else {})
    orig = fake.get

    def lookup(*a, **kw):
        row = orig(*a, **kw)
        if case == "another_refusal" and kw.get("operation"):
            row.name = "earlier-insert"
        return row

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with (
            initial_timeout(fake, 4242 if case.endswith("_deleted") else 0),
            patch.object(lifecycle, "start_readiness") as ready,
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            req = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).requests[0]
            assert req.operation and req.sent_at
            op = fake.operations[0]
            if case in ("old", "old_refusal"):
                op["insert_time"] = (datetime.fromisoformat(req.sent_at) - timedelta(days=1)).isoformat()
            if case == "undated":
                op["insert_time"] = ""
            if not failing:
                lifecycle_tests._boot("gcp", fake)
            if case.endswith("_deleted"):
                ((zone, name),) = fake.instances
                if case == "renamed_deleted":
                    vm = fake.instances.pop((zone, name))
                    name = "renamed-work-node"
                    vm.name = name
                    fake.instances[(zone, name)] = vm
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
                assert str(fake.operations[-1]["target_id"]) == req.instance_id
            count = len(lifecycle_tests._vm_deletes("gcp", fake))
            with patch.object(fake, "get", side_effect=lookup):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
                if ready.called:
                    await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
                bound = await lifecycle_tests._fresh(nid)
                status = await stop_node(session, comp_bio_user, nid)
                if status == "stop_failed" and case.endswith("_deleted"):
                    status = await stop_node(session, comp_bio_user, nid)
            final = await lifecycle_tests._fresh(nid)
            gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
            delta = len(lifecycle_tests._vm_deletes("gcp", fake)) - count
            if case == "clean":
                assert bound.access_url and status == "stopped" and delta == 1
            elif case == "refused":
                assert not bound.access_url and status == "stopped" and not delta
            elif case.endswith("_deleted"):
                assert not delta and status == "stopped" and gap == "vm_removed_before_save"
            else:
                assert not bound.access_url and not delta and status == "stop_failed" and final.sync_private_key


# -- Round 28: handoffs (page interruption and failed evidence writes, bound VMs against deletion evidence, legacy
# creation, expanded removal, late evidence after a release proof, operator resolution on both clouds, delayed polls).


def lost_cloud(cloud):
    if cloud == "aws":
        return lifecycle_tests.FakeEc2(run_behaviors=[("lost", TimeoutError("reply lost"))])
    return lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": ("made", TimeoutError("reply lost"))})


def replace_candidate(fake, cloud, key, vm):
    import copy

    if cloud == "aws":
        fake.hidden.add(key)
        other = "i-00000000000000999"
        fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
    else:
        vm.id = 9999
        fake.operations[0].update(target_id=9999)
    return "9999" if cloud == "gcp" else other


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["same", "page_error", "cancel", "timeout", "save_error"])
async def test_page_interruption(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """A page names VM A. Only the fate of the following page or persistence changes. Then the cloud shows B."""
    import asyncio
    import threading
    from app.services import work_node_records as records

    fake = lost_cloud(cloud)
    received = threading.Event()
    unblock = threading.Event()
    returned = threading.Event()

    def wait():
        received.set()
        try:
            if case in ("cancel", "timeout"):
                assert unblock.wait(25)
            if case == "page_error":
                raise TimeoutError("next page failed")
        finally:
            returned.set()

    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert not read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).requests[0].named_ids
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        if cloud == "aws":
            orig = fake.get_paginator

            def pager(*a, **kw):
                base = orig(*a, **kw)

                def pages(**k):
                    for page in base.paginate(**k):
                        assert page["Reservations"][0]["Instances"][0]["InstanceId"] == first
                        yield page
                        wait()

                return SimpleNamespace(paginate=pages)

            boundary = patch.object(fake, "get_paginator", side_effect=pager)
        else:
            orig_list = fake.list

            def listed(*a, **kw):
                for row in orig_list(*a, **kw):
                    yield row
                    if getattr(row, "operation_type", "") == "insert":
                        assert str(row.target_id) == first
                        wait()

            boundary = patch.object(fake, "list", side_effect=listed)
        commit = records.update_journal
        rejects = []

        async def persist(*a, **kw):
            if case == "save_error" and evidence_write(kw, guarded=True):
                rejects.append(True)
                raise RuntimeError("journal write unavailable")
            return await commit(*a, **kw)

        with (
            boundary,
            patch.object(records, "update_journal", side_effect=persist),
            patch.object(adapter, "observe_instance", wraps=adapter.observe_instance) as verified,
        ):
            with patch.object(lifecycle, "SETTLE_READ_TIMEOUT", 1.5 if case == "timeout" else 120):
                task = asyncio.create_task(lifecycle.advance_launches(adapter, database.async_session_factory))
                try:
                    assert await asyncio.to_thread(received.wait, 15)
                    if case == "cancel":
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                    else:
                        await asyncio.wait_for(task, 15)
                finally:
                    unblock.set()
                assert await asyncio.to_thread(returned.wait, 10)
            verification_calls = verified.call_count
        before = await lifecycle_tests._fresh(nid)
        ids = read_journal(before.provider_metadata).requests[0].named_ids
        assert not rejects or case == "save_error"
        if case == "save_error":
            assert rejects and not verification_calls and not ready.called and not before.provider_instance_id
            return
        if case != "same":
            assert not ready.called
            replace_candidate(fake, cloud, key, vm)
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        stopped = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
        if case == "same":
            assert bound.status == "running" and bound.access_url and stopped == "stopped" and deletes == 1
        else:
            assert not bound.access_url and not bound.provider_instance_id
            assert not deletes and stopped == "stop_failed" and final.sync_private_key
        assert first in ids


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["reply", "discovery"])
@pytest.mark.parametrize("case", ["live", "removed", "deleted_but_visible", "deleting"])
async def test_bound_before_contradiction(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, path, case
):
    """The VM is bound before operator deletion. Repeat with binding from a reply and from discovery."""
    fake = lifecycle_tests.FakeGce() if path == "reply" else lost_cloud("gcp")
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with patch.object(lifecycle, "start_readiness") as ready:
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            lifecycle_tests._boot("gcp", fake)
            if path == "discovery":
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            row = await lifecycle_tests._fresh(nid)
            assert ready.called and row.provider_instance_id == "4242" and not row.access_url
            ((zone, name),) = fake.instances
            vm = fake.instances[(zone, name)]
            if case != "live":
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
                if case != "removed":
                    fake.instances[(zone, name)] = vm
                if case == "deleting":
                    fake.operations[-1]["status"] = "RUNNING"
            calls = len(fake.calls)
            if case != "removed":
                import asyncio

                try:
                    await asyncio.wait_for(
                        lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs), timeout=5
                    )
                except TimeoutError:
                    pass
            before = await lifecycle_tests._fresh(nid)
            status = await stop_node(session, comp_bio_user, nid)
            final = await lifecycle_tests._fresh(nid)
            mutations = [op for op, _ in fake.calls[calls:] if op == "delete"]
            gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
            if case == "live":
                assert before.access_url and status == "stopped" and len(mutations) == 1
            elif case == "removed":
                assert status == "stopped" and not mutations and gap == "vm_removed_before_save"
            else:
                assert not before.access_url and not mutations
                assert status == "stop_failed" and final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["partial", "unbound"])
@pytest.mark.parametrize("case", ["same", "changed", "operator_removed"])
async def test_legacy_creation(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, path, case
):
    """A v1 created row has no immutable ID. Only the first observation of its insert mentions A."""
    import json
    from sqlalchemy import text

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with (
            patch.object(lifecycle, "start_readiness") as ready,
            patch.object(lifecycle, "runner_may_still_run", return_value=False),
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            ready.reset_mock()
            lifecycle_tests._boot("gcp", fake)
            ((zone, name),) = fake.instances
            legacy = {
                "runner": {"process": "gone"},
                "requests": [{"key": zone, "zone": zone, "project": fake.project, "state": "created"}],
            }
            async with database.async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_instance_id=NULL, gce_instance_name=:name,provider_metadata=jsonb_set(provider_metadata #- '{allocation}', '{launch_journal}', CAST(:j AS jsonb)) WHERE id=:id"
                    ),
                    {"id": nid, "name": name if path == "partial" else None, "j": json.dumps(legacy)},
                )
                await db.commit()
            op = fake.operations[0]
            if case == "operator_removed":
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
                before = await lifecycle_tests._fresh(nid)
                proof = await lifecycle.settled_outcome(adapter, before)
                calls = len(fake.calls)
                result = await stop_node(session, comp_bio_user, nid)
                retry = await stop_node(session, comp_bio_user, nid) if result == "stop_failed" else result
                final = await lifecycle_tests._fresh(nid)
                gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
                assert proof.state == "removed" and not any(k == "delete" for k, _ in fake.calls[calls:])
                assert result == retry == "stopped" and gap == "vm_removed_before_save" and not final.sync_private_key
                return
            op.update(status="RUNNING", target_id=4242)
            count = len(fake.calls)
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            assert any(kind == "list_operations" for kind, _ in fake.calls[count:]) and not ready.called
            first = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).requests[0]
            if case == "changed":
                fake.instances[(zone, name)].id = 9999
                op.update(target_id=9999)
            op["status"] = "DONE"
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
            bound = await lifecycle_tests._fresh(nid)
            status = await stop_node(session, comp_bio_user, nid)
            final = await lifecycle_tests._fresh(nid)
            deletes = len(lifecycle_tests._vm_deletes("gcp", fake))
            if case == "same":
                assert bound.access_url and status == "stopped" and deletes == 1
            else:
                assert not bound.access_url and not bound.provider_instance_id and not deletes
                assert status == "stop_failed" and final.sync_private_key and "4242" in first.named_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["only", "both_before", "later_incomplete", "later_removed", "later_retry"])
async def test_expanded_removal(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Complete deletion history arrives either before or after a removal is recorded, possibly after Retry stop."""
    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with initial_timeout(fake, 4242), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = fake.instances
        fake.caller = "operator@example.invalid"
        fake.delete(project=fake.project, zone=zone, instance=name)

        def second():
            fake.operations[0]["target_id"] = 9999

        def delete_b():
            fake.operations.append(
                {
                    **fake.operations[1],
                    "target_id": 9999,
                    "op_name": "op-delete-b",
                    "insert_time": datetime.now(timezone.utc).isoformat(),
                }
            )

        if case == "both_before":
            second()
            delete_b()
        await lifecycle.advance_launches(adapter, database.async_session_factory)
        prior = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata)
        assert prior.removal
        if case.startswith("later"):
            second()
        if case == "later_removed":
            delete_b()
        calls = len(fake.calls)
        status = await stop_node(session, comp_bio_user, nid)
        if case == "later_retry":
            delete_b()
        retry = await stop_node(session, comp_bio_user, nid) if status == "stop_failed" else status
        final = await lifecycle_tests._fresh(nid)
        current = read_journal(final.provider_metadata)
        assert not any(op == "delete" for op, _ in fake.calls[calls:])
        if case == "later_incomplete":
            assert retry == "stop_failed" and final.sync_private_key
        else:
            assert retry == "stopped" and not final.sync_private_key
            if case != "only":
                assert current.removal is not None and set(current.removal["ids"]) == {"4242", "9999"}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "different", "inventory_lag"])
async def test_after_proof(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Add a late answer using the production writer after the removal proof commit and before claim takeover."""
    import asyncio
    from sqlalchemy import text
    from app.services.work_node_stop import StopClaim
    from app.platform.work_node_inventory import released_record, RequestOutcome

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with initial_timeout(fake, 4242), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((zone, name),) = fake.instances
        vm = fake.instances[(zone, name)]
        fake.caller = "operator@example.invalid"
        fake.delete(project=fake.project, zone=zone, instance=name)
        initial = await lifecycle_tests._fresh(nid)
        write = StopClaim.store_part

        async def die(self, key, value, **kw):
            await write(self, key, value, **kw)
            if key == "gone":
                raise asyncio.CancelledError()

        with patch.object(StopClaim, "store_part", die), pytest.raises(asyncio.CancelledError):
            await stop_node(session, comp_bio_user, nid)
        snapshot = await lifecycle_tests._fresh(nid)
        assert released_record(snapshot)
        opened = read_journal(initial.provider_metadata).requests[0]
        assert opened == read_journal(snapshot.provider_metadata).requests[0]
        if case != "same":
            vm.id = 9999
            fake.instances[(zone, name)] = vm
        await lifecycle._record_answer(
            database.async_session_factory,
            nid,
            snapshot.organization_id,
            snapshot.launch_attempt_id,
            opened,
            RequestOutcome("uncertain", operation=opened.operation, reported=(str(vm.id),)),
        )
        check = await lifecycle_tests._fresh(nid)
        updated = read_journal(check.provider_metadata)
        valid = bool(released_record(check))
        async with database.async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET stop_claimed_at=now()-interval '17 minutes' WHERE id=:id"),
                {"id": nid},
            )
            await db.commit()
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        if case == "inventory_lag":
            with patch.object(fake, "aggregated_list", return_value=iter([])):
                eligible = await key_eligible(adapter, comp_bio_user)
        else:
            eligible = await key_eligible(adapter, comp_bio_user)
        assert str(vm.id) in updated.requests[0].named_ids
        if case == "same":
            assert valid and result == "stopped" and not final.sync_private_key
        else:
            assert not valid and result == "stop_failed" and final.sync_private_key and not eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["one", "partial", "both"])
async def test_operator_resolution(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """The launch first names one or two VMs. The operator terminates one or both and retries Stop."""
    import copy

    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        other = "i-00000000000000999" if cloud == "aws" else "9999"
        if case != "one":
            if cloud == "aws":
                fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
            else:
                fake.operations.append({**fake.operations[0], "op_name": "second-insert", "target_id": int(other)})
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            before = await lifecycle_tests._fresh(nid)
            named = read_journal(before.provider_metadata).requests[0].named_ids
            assert len(named) == 2 and not ready.called and not before.provider_instance_id
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
            assert not lifecycle_tests._vm_deletes(cloud, fake)
        if cloud == "aws":
            fake.terminate_instances(InstanceIds=list(fake.instances) if case == "both" else [key])
            for _ in range(3):
                fake.describe_instances()
            assert all(
                i["State"]["Name"] == "terminated" for k, i in fake.instances.items() if k == key or case == "both"
            )
        else:
            zone, name = key
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
            if case == "both":
                fake.operations.append({**fake.operations[-1], "op_name": "second-delete", "target_id": int(other)})
        prior = len(lifecycle_tests._vm_deletes(cloud, fake))
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        gap = final.provider_metadata.get("file_work", {}).get("evidence_gap")
        eligible = await key_eligible(adapter, comp_bio_user)
        assert len(lifecycle_tests._vm_deletes(cloud, fake)) == prior and not final.access_url
        if case == "partial":
            assert result == "stop_failed" and final.sync_private_key and not eligible
        else:
            assert result == "stopped" and gap == "vm_removed_before_save" and not final.sync_private_key and eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "different", "inventory_lag"])
async def test_delayed_poll(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Delay the actual GCE sender's poll beyond its bound. A different worker takes Stop and loses it after gone."""
    import asyncio
    import threading
    from sqlalchemy import text
    from app.services import work_node_service
    from app.services.work_node_stop import StopClaim
    from app.platform.work_node_inventory import released_record
    from google.api_core.exceptions import DeadlineExceeded

    fake = lifecycle_tests.FakeGce()
    original = fake.insert
    begun = threading.Event()
    resume = threading.Event()

    def slow_insert(**kw):
        made = original(**kw)
        operation = SimpleNamespace(name=made.name, target_id=4242)

        def wait():
            begun.set()
            assert resume.wait(40)
            if case == "same":
                raise DeadlineExceeded("same immutable ID")
            operation.target_id = 9999
            return True

        operation.done = wait
        return operation

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with patch.object(fake, "insert", side_effect=slow_insert), patch.object(lifecycle, "start_readiness"):
            sending = asyncio.create_task(
                lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            )
            try:
                assert await asyncio.to_thread(begun.wait, 15)
                (nid,) = work_node_service._LAUNCHING
                ((zone, name),) = fake.instances
                vm = fake.instances[(zone, name)]
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
                first = await lifecycle_tests._fresh(nid)
                elapsed = lifecycle.sender_bound(first, read_journal(first.provider_metadata)) + timedelta(seconds=1)
                write = StopClaim.store_part

                async def die(self, key, value, **kw):
                    await write(self, key, value, **kw)
                    if key == "gone":
                        raise asyncio.CancelledError()

                with (
                    patch.object(work_node_service, "_LAUNCHING", set()),
                    # The sender is gone (round 33: ownership is never handed off by elapsed time alone).
                    patch.object(lifecycle, "_HELD_READS", set()),
                    patch.object(lifecycle, "_now", return_value=elapsed),
                    patch.object(StopClaim, "store_part", die),
                    pytest.raises(asyncio.CancelledError),
                ):
                    await stop_node(session, comp_bio_user, nid)
                snapshot = await lifecycle_tests._fresh(nid)
                assert released_record(snapshot)
                if case != "same":
                    vm.id = 9999
                    fake.instances[(zone, name)] = vm
            finally:
                resume.set()
                await sending
        check = await lifecycle_tests._fresh(nid)
        updated = read_journal(check.provider_metadata)
        valid = bool(released_record(check))
        async with database.async_session_factory() as db:
            await db.execute(
                text("UPDATE compute_sessions SET stop_claimed_at=now()-interval '17 minutes' WHERE id=:id"),
                {"id": nid},
            )
            await db.commit()
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        if case == "inventory_lag":
            with patch.object(fake, "aggregated_list", return_value=iter([])):
                eligible = await key_eligible(adapter, comp_bio_user)
        else:
            eligible = await key_eligible(adapter, comp_bio_user)
        assert str(vm.id) in updated.requests[0].named_ids
        if case == "same":
            assert valid and result == "stopped" and not final.sync_private_key
        else:
            assert not valid and result == "stop_failed" and final.sync_private_key and not eligible


# -- Round 29: the verdict's completeness and its governance of later writes (release-proof commit race, AWS removal
# ownership, incomplete facts, verification evidence, a second pass after a failed write, legacy removal).


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "different"])
async def test_commit_race(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """Delay the actual GCE sender's poll beyond its bound. Deliver the poll between removal and gone."""
    import asyncio
    import threading
    from app.services import work_node_service
    from app.platform.work_node_inventory import released_record
    from google.api_core.exceptions import DeadlineExceeded

    fake = lifecycle_tests.FakeGce()
    original = fake.insert
    begun = threading.Event()
    resume = threading.Event()

    def slow_insert(**kw):
        made = original(**kw)
        operation = SimpleNamespace(name=made.name, target_id=4242)

        def wait():
            begun.set()
            assert resume.wait(40)
            if case == "same":
                raise DeadlineExceeded("same immutable ID")
            operation.target_id = 9999
            return True

        operation.done = wait
        return operation

    async with lifecycle_tests._cloud(session, "gcp", fake):
        with patch.object(fake, "insert", side_effect=slow_insert), patch.object(lifecycle, "start_readiness"):
            sending = asyncio.create_task(
                lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            )
            try:
                assert await asyncio.to_thread(begun.wait, 15)
                (nid,) = work_node_service._LAUNCHING
                ((zone, name),) = fake.instances
                vm = fake.instances[(zone, name)]
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
                first = await lifecycle_tests._fresh(nid)
                elapsed = lifecycle.sender_bound(first, read_journal(first.provider_metadata)) + timedelta(seconds=1)
                original_write = lifecycle._record_removal
                hits = []

                async def complete_poll(*a, **kw):
                    written = await original_write(*a, **kw)
                    assert written is not None
                    if case != "same":
                        vm.id = 9999
                        fake.instances[(zone, name)] = vm
                    resume.set()
                    await sending
                    check = await lifecycle_tests._fresh(nid)
                    ids = read_journal(check.provider_metadata).requests[0].named_ids
                    assert str(vm.id) in ids
                    hits.append(ids)
                    return written

                with (
                    patch.object(work_node_service, "_LAUNCHING", set()),
                    # The sender is gone (round 33: ownership is never handed off by elapsed time alone).
                    patch.object(lifecycle, "_HELD_READS", set()),
                    patch.object(lifecycle, "_now", return_value=elapsed),
                    patch.object(lifecycle, "_record_removal", side_effect=complete_poll),
                ):
                    result = await stop_node(session, comp_bio_user, nid)
            finally:
                resume.set()
                await sending
        final = await lifecycle_tests._fresh(nid)
        valid = bool(released_record(final))
        proof = final.provider_metadata.get("stop", {}).get("gone", {})
        assert len(hits) == 1
        if case == "same":
            assert valid and result == "stopped" and not final.sync_private_key
        else:
            assert not valid and result == "stop_failed" and final.sync_private_key and not proof


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["normal", "wrong_account", "wrong_owner", "wrong_zone", "no_zone", "old_journal", "legacy_subnet"]
)
async def test_aws_removal(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """A lost RunInstances response. A terminated instance carrying the request token is returned on discovery."""
    from sqlalchemy import text
    import json
    from app.platform.work_node_journal import JournalError
    from app.platform.work_node_inventory import released_record

    fake = lost_cloud("aws")
    async with lifecycle_tests._cloud(session, "aws", fake) as adapter, contextlib.AsyncExitStack() as stack:
        if case == "legacy_subnet":
            await lifecycle_tests._seed(session, aws_work_node_subnets="null")
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ((iid, vm),) = fake.instances.items()
        first = await lifecycle_tests._fresh(nid)
        req = read_journal(first.provider_metadata).requests[0]
        if case == "old_journal":
            legacy = {
                "runner": {"process": "gone"},
                "requests": [
                    {
                        "key": req.idempotency,
                        "client_token": req.idempotency,
                        "region": req.region,
                        "state": "requested",
                    }
                ],
            }
            stack.enter_context(patch.object(lifecycle, "runner_may_still_run", return_value=False))
            async with database.async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata=jsonb_set(provider_metadata #- '{allocation}', '{launch_journal}', CAST(:j AS jsonb)) WHERE id=:id"
                    ),
                    {"id": nid, "j": json.dumps(legacy)},
                )
                await db.commit()
        if case == "wrong_account":
            fake.account = "999988887777"
        if case == "wrong_owner":
            for tag in vm["Tags"]:
                if tag["Key"] == "bioaf-user":
                    tag["Value"] = "555000"
        if case == "wrong_zone":
            vm["Placement"]["AvailabilityZone"] = "us-west-1c"
        if case == "no_zone":
            vm.pop("Placement")
        fake.terminate_instances(InstanceIds=[iid])
        prior = len(lifecycle_tests._vm_deletes("aws", fake))
        status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        valid = bool(released_record(final))
        try:
            journal = read_journal(final.provider_metadata)
            read = "readable" if journal else "missing"
        except JournalError as exc:
            read = str(exc)
        eligible = await key_eligible(adapter, comp_bio_user)
        if status == "stop_failed":
            vm["Placement"] = {"AvailabilityZone": "us-west-1a"}
            retry = await stop_node(session, comp_bio_user, nid)
        else:
            retry = status
        if case in ("wrong_zone", "no_zone"):
            assert retry == "stopped"
        assert not ready.called and len(lifecycle_tests._vm_deletes("aws", fake)) == prior
        if case in ("normal", "old_journal", "legacy_subnet"):
            assert status == "stopped" and valid and read == "readable" and not final.sync_private_key and eligible
        else:
            assert (
                status == "stop_failed" and not valid and read == "readable" and final.sync_private_key and not eligible
            )


@pytest.mark.parametrize(
    "case",
    [
        "made",
        "refused",
        "unknown",
        "empty",
        "other_key",
        "refused_visible",
        "missing_id",
        "missing_request",
        "omitted_second_request",
    ],
)
def test_incomplete_facts(case):
    """A launch with a durable, outstanding request must require positive evidence for every request."""
    from app.platform.work_node_journal import LaunchRequest, LaunchJournal
    from app.platform.work_node_evidence import launch_verdict, LaunchFacts, InstanceFact

    reqs = (LaunchRequest("a", "requested"),)
    if case == "omitted_second_request":
        reqs += (LaunchRequest("b", "requested"),)
    journal = LaunchJournal(version=2, requests=reqs)
    statuses = {"a": "made"}
    if case == "empty":
        statuses = {}
    if case == "refused" or case == "refused_visible":
        statuses = {"a": "refused"}
    if case == "other_key":
        statuses = {"b": "refused"}
    if case == "unknown":
        statuses = {"a": "unknown"}
    if case == "missing_request":
        statuses = {}
    instances = (
        ()
        if case in ("empty", "unknown", "refused", "other_key")
        else (
            InstanceFact(
                id="A" if case != "missing_id" else "", request_key="a", tied=True, visible=True, deletion="none"
            ),
        )
    )
    result = launch_verdict(journal, LaunchFacts(instances=instances, requests=statuses))
    expected = {"made": "authorized", "refused": "nothing_made"}.get(case, "unresolved")
    assert result.state == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["incomplete", "empty"])
async def test_absent_reply_at_bal(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Inject a default BAL response for a live unbound launch. An explicitly incomplete response is the control."""
    from app.platform.work_node_evidence import LaunchFacts

    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert fake.instances
        with patch.object(
            adapter, "launch_facts", return_value=LaunchFacts() if case == "empty" else LaunchFacts(complete=False)
        ):
            status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        assert status == "stop_failed" and final.sync_private_key and not lifecycle_tests._vm_deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["normal", "delete_pending", "deleted", "different_vm", "delete_before_facts"])
async def test_verification_boundary(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """GCE settlement reads a live VM, then verification sees a contradiction. Next poll loses that evidence."""
    import copy

    fake = lost_cloud("gcp")
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        vm = fake.instances[(zone, name)]
        fake.caller = "operator@example.invalid"

        def delete():
            fake.delete(project=fake.project, zone=zone, instance=name)
            fake.instances[(zone, name)] = vm
            if case == "delete_pending":
                fake.operations[-1]["status"] = "RUNNING"

        if case == "delete_before_facts":
            delete()
        orig = fake.get
        gets = []

        def read(*a, **kw):
            item = orig(*a, **kw)
            if kw.get("instance"):
                gets.append(True)
                if len(gets) == 2:
                    if case in ("delete_pending", "deleted"):
                        delete()
                    if case == "different_vm":
                        item = copy.deepcopy(item)
                        item.id = 9999
            return item

        observed = []
        original_observe = adapter.observe_instance

        async def watch(*a, **kw):
            value = await original_observe(*a, **kw)
            observed.append((value.instance_id, value.deletion, value.identity_matches))
            return value

        with patch.object(fake, "get", side_effect=read), patch.object(adapter, "observe_instance", side_effect=watch):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        first = await lifecycle_tests._fresh(nid)
        known = read_journal(first.provider_metadata).requests[0].named_ids
        calls = len(lifecycle_tests._vm_deletes("gcp", fake))
        if case in ("delete_pending", "deleted"):
            fake.operations.pop()
        if case == "different_vm" and not ready.called:
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        sent = len(lifecycle_tests._vm_deletes("gcp", fake)) - calls
        if case == "normal":
            assert bound.access_url and sent == 1 and result == "stopped"
        else:
            assert not first.provider_instance_id and not bound.access_url and not sent
            assert result == "stop_failed" and final.sync_private_key
            if case == "different_vm":
                assert "9999" in known


def swap_candidate(fake, cloud, key, vm):
    import copy

    if cloud == "aws":
        fake.hidden.add(key)
        other = "i-00000000000000999"
        fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
    else:
        vm.id = 9999
        fake.operations[0].update(target_id=9999)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["same", "changed", "interrupted"])
async def test_second_pass_after_failed_write(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Continue the permanent save_error regression one round past the write that failed."""
    from app.services import work_node_records as records
    import asyncio

    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        commit = records.update_journal
        hits = []

        async def fail_once(*a, **kw):
            if evidence_write(kw, guarded=True) and not hits:
                hits.append(True)
                if case == "interrupted":
                    raise asyncio.CancelledError()
                raise RuntimeError("one failed evidence update")
            return await commit(*a, **kw)

        with patch.object(records, "update_journal", side_effect=fail_once):
            with contextlib.suppress(asyncio.CancelledError):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        before = await lifecycle_tests._fresh(nid)
        assert hits and not ready.called and not before.provider_instance_id
        if case != "same":
            swap_candidate(fake, cloud, key, vm)
        with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        deletes = lifecycle_tests._vm_deletes(cloud, fake)
        if case == "same":
            assert (
                bound.provider_instance_id == first and bound.access_url and result == "stopped" and len(deletes) == 1
            )
        else:
            assert not bound.access_url and not bound.provider_instance_id and not deletes
            assert result == "stop_failed" and final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_heartbeat_after_legacy_removal(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, partial
):
    """Legacy name-only vs unbound recovery with identical, conclusive deletion evidence."""
    import json
    from sqlalchemy import text

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        stack.enter_context(patch.object(lifecycle, "runner_may_still_run", return_value=False))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        ready.reset_mock()
        ((zone, name),) = fake.instances
        legacy = {
            "runner": {"process": "gone"},
            "requests": [{"key": zone, "zone": zone, "project": fake.project, "state": "created"}],
        }
        async with database.async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_instance_id=NULL, gce_instance_name=:name,provider_metadata=jsonb_set(provider_metadata #- '{allocation}', '{launch_journal}', CAST(:j AS jsonb)) WHERE id=:id"
                ),
                {"id": nid, "name": name if partial else None, "j": json.dumps(legacy)},
            )
            await db.commit()
        fake.caller = "operator@example.invalid"
        fake.delete(project=fake.project, zone=zone, instance=name)
        before = await lifecycle_tests._fresh(nid)
        start = datetime.now(timezone.utc)
        deadline = lifecycle.launch_readiness_deadline(read_journal(before.provider_metadata), before.created_at)
        stages = []
        for now in (start, deadline + timedelta(seconds=65), deadline + timedelta(minutes=3)):
            with patch.object(lifecycle, "_now", return_value=now):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            updated = await lifecycle_tests._fresh(nid)
            journal = read_journal(updated.provider_metadata)
            stages.append((updated.status, bool(journal.removal), journal.discovery.rounds))
        result = await stop_node(session, comp_bio_user, nid)
        assert not ready.called and result == "stopped"
        assert all(state == "failed" and removal for state, removal, _ in stages)


# -- Round 30: fresh-worker recovery from persisted state only, deletion evidence through every observation path,
# a replacement VM seen during Stop, verification on both clouds.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["same", "changed", "interrupted", "same_worker"])
async def test_next_worker(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Recreate the permanent failed write case with a fresh worker's memory but the same PostgreSQL and cloud."""
    from app.services import work_node_records as records
    import asyncio

    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        commit = records.update_journal
        hits = []

        async def fail_once(*a, **kw):
            if evidence_write(kw, guarded=True) and not hits:
                hits.append(True)
                if case == "interrupted":
                    raise asyncio.CancelledError()
                raise RuntimeError("one failed evidence update")
            return await commit(*a, **kw)

        with patch.object(records, "update_journal", side_effect=fail_once):
            with contextlib.suppress(asyncio.CancelledError):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        before = await lifecycle_tests._fresh(nid)
        assert hits and not ready.called and not before.provider_instance_id
        # A fresh worker has no memory of the first one: the lifecycle keeps no process-local evidence at all, so the
        # next pass decides from PostgreSQL alone (the earlier ``_UNPERSISTED`` memory no longer exists to clear).
        assert not hasattr(lifecycle, "_UNPERSISTED")
        if case != "same":
            swap_candidate(fake, cloud, key, vm)
        with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        deletes = lifecycle_tests._vm_deletes(cloud, fake)
        if case == "same":
            assert (
                bound.provider_instance_id == first and bound.access_url and result == "stopped" and len(deletes) == 1
            )
        else:
            assert not bound.access_url and not bound.provider_instance_id and not deletes
            assert result == "stop_failed" and final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["unbound", "readiness", "stop", "last_check"])
@pytest.mark.parametrize("kind", ["normal", "deleting", "deleted"])
async def test_deletion_then_history_loss(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, via, kind
):
    """Observe a stale running GCE response alongside a real deletion record, then lose operation history."""
    from app.platform.work_node_inventory import binding_of
    from app.services.work_node_contact import contact

    fake = lost_cloud("gcp") if via == "unbound" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        vm = fake.instances[(zone, name)]
        prior = []

        def start_delete():
            if kind != "normal":
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=zone, instance=name)
                fake.instances[(zone, name)] = vm
                if kind == "deleting":
                    fake.operations[-1]["status"] = "RUNNING"
            prior.append(len(lifecycle_tests._vm_deletes("gcp", fake)))

        if via != "last_check":
            start_delete()
        first = None
        if via == "unbound":
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        elif via == "readiness":
            first = await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        elif via == "stop":
            first = await stop_node(session, comp_bio_user, nid)
        else:
            await lifecycle_tests._seed(session, working_bucket_name="bioaf-working")

            async def change():
                start_delete()

            with contextlib.ExitStack() as saved:
                for item in lifecycle_tests._saved_then(change):
                    saved.enter_context(item)
                first = await lifecycle_tests._stop(comp_bio_user, nid)
        before = await lifecycle_tests._fresh(nid)
        journal = read_journal(before.provider_metadata)
        assert prior
        if kind != "normal":
            fake.operations[:] = [op for op in fake.operations if op.get("type") != "delete"]
        allowed = bool((await contact(adapter, binding_of(before))).address) if before.gce_instance_name else False
        status = await stop_node(session, comp_bio_user, nid) if before.status != "stopped" else first
        final = await lifecycle_tests._fresh(nid)
        sent = len(lifecycle_tests._vm_deletes("gcp", fake)) - prior[0]
        if kind == "normal":
            assert status == "stopped" and sent == 1 and not final.sync_private_key
        else:
            assert not allowed and not sent and status == "stop_failed" and final.sync_private_key
            assert "4242" in journal.deletions


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["readiness", "stop", "last_check", "confirmation"])
@pytest.mark.parametrize("other", ["absent", "live", "removed"])
async def test_replacement_during_stop(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, via, other
):
    """The same labelled second VM is observed on one of four paths. Preserve any conflict and reconcile both deletes."""
    import copy

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        original = fake.instances[(zone, name)]
        newname = name + "-renamed"
        other_vm = copy.deepcopy(original)
        other_vm.id = 9999
        remove = fake.delete
        read = fake.get
        new_seen = []

        def replace_vm():
            fake.instances[(zone, name)] = other_vm
            fake.operations.append(
                {
                    **fake.operations[0],
                    "op_name": "second-insert",
                    "target_id": 9999,
                    "insert_time": datetime.now(timezone.utc).isoformat(),
                }
            )

        def after_delete(**kw):
            answer = remove(**kw)
            if via == "confirmation" and other != "absent":
                replace_vm()
            return answer

        def get(*a, **kw):
            item = read(*a, **kw)
            if kw.get("instance") == name and item.id == 9999:
                new_seen.append(item.id)
                # Change the name after this response. It is still a live VM from this launch.
                fake.instances.pop((zone, name))
                changed = copy.deepcopy(item)
                changed.name = newname
                fake.instances[(zone, newname)] = changed
            return item

        stack.enter_context(patch.object(fake, "get", side_effect=get))
        stack.enter_context(patch.object(fake, "delete", side_effect=after_delete))

        def external_change():
            if other != "absent":
                fake.caller = "operator@example.invalid"
                remove(project=fake.project, zone=zone, instance=name)
                replace_vm()

        if via in ("readiness", "stop"):
            external_change()
        if via == "readiness":
            first = await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        elif via == "last_check":
            await lifecycle_tests._seed(session, working_bucket_name="bioaf-working")

            async def change():
                external_change()

            with contextlib.ExitStack() as saved:
                for item in lifecycle_tests._saved_then(change):
                    saved.enter_context(item)
                first = await lifecycle_tests._stop(comp_bio_user, nid)
        else:
            first = await stop_node(session, comp_bio_user, nid)
        before = await lifecycle_tests._fresh(nid)
        journal = read_journal(before.provider_metadata)
        if other != "absent":
            assert new_seen == [9999]
        if other == "removed":
            remove(project=fake.project, zone=zone, instance=newname)
        status = await stop_node(session, comp_bio_user, nid) if before.status != "stopped" else first
        final = await lifecycle_tests._fresh(nid)
        eligible = await key_eligible(adapter, comp_bio_user)
        if other == "absent":
            assert status == "stopped" and not final.sync_private_key and eligible
        else:
            assert before.sync_private_key and not before.access_url and first != "stopped"
            assert "9999" in journal.requests[0].named_ids
            if other == "live":
                assert status == "stop_failed" and final.sync_private_key and not eligible
            else:
                assert status == "stopped" and not final.sync_private_key and eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("kind", ["live", "deleting", "deleted"])
async def test_verification_across_clouds(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, kind
):
    """Only the verification read sees this deletion. Recovery must not publish access on a later stale running read."""
    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        if cloud == "gcp":
            zone, name = key
            orig = fake.get
            seen = []

            def read(*a, **kw):
                item = orig(*a, **kw)
                if kw.get("instance"):
                    seen.append(True)
                    if len(seen) == 2 and kind != "live":
                        fake.caller = "operator@example.invalid"
                        fake.delete(project=fake.project, zone=zone, instance=name)
                        fake.instances[(zone, name)] = vm
                        if kind == "deleting":
                            fake.operations[-1]["status"] = "RUNNING"
                return item

            boundary = patch.object(fake, "get", side_effect=read)
        else:
            orig = fake.describe_instances

            def describe(**kw):
                response = orig(**kw)
                if kw.get("InstanceIds") and kind != "live":
                    response["Reservations"][0]["Instances"][0]["State"] = {
                        "Name": "shutting-down" if kind == "deleting" else "terminated"
                    }
                return response

            boundary = patch.object(fake, "describe_instances", side_effect=describe)
        observed = []
        original_observe = adapter.observe_instance

        async def watch(*a, **kw):
            value = await original_observe(*a, **kw)
            observed.append((value.state, value.deletion, value.identity_matches))
            return value

        with boundary, patch.object(adapter, "observe_instance", side_effect=watch):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        before = await lifecycle_tests._fresh(nid)
        if cloud == "gcp" and kind != "live":
            fake.operations.pop()
        previous = len(lifecycle_tests._vm_deletes(cloud, fake))
        if not ready.called:
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        sent = len(lifecycle_tests._vm_deletes(cloud, fake)) - previous
        assert len(observed) == 1
        if kind == "live":
            assert bound.access_url and sent == 1 and result == "stopped"
        else:
            assert not before.provider_instance_id and not bound.access_url and not sent
            assert result == "stop_failed" and final.sync_private_key


# -- Round 31: evidence after a fallback write, a lost read before removal, verification and bound observations
# under the durable read, key replacement agreeing with Stop on every identity, a late identity during Stop.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["clean", "all_recorded", "fallback", "both_fail_live", "both_fail_removed"])
async def test_recovery_after_evidence_error(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Lost initial reply, then a read naming A and B. Check both ordinary and failed commits, then lose one result."""
    from app.services import work_node_records as records
    import copy

    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        other = "i-00000000000000999" if cloud == "aws" else "9999"
        seen = []
        if cloud == "aws":
            if case != "clean":
                fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
            orig_pager = fake.get_paginator

            def pager(*a, **kw):
                base = orig_pager(*a, **kw)

                def pages(**k):
                    for page in base.paginate(**k):
                        for res in page["Reservations"]:
                            seen.append(res["Instances"][0]["InstanceId"])
                            yield {"Reservations": [res]}

                return SimpleNamespace(paginate=pages)

            boundary = patch.object(fake, "get_paginator", side_effect=pager)
        else:
            if case != "clean":
                fake.operations.append({**fake.operations[0], "op_name": "second-insert", "target_id": 9999})
            orig_list = fake.list

            def listed(*a, **kw):
                for row in orig_list(*a, **kw):
                    if getattr(row, "operation_type", "") == "insert":
                        seen.append(str(row.target_id))
                    yield row

            boundary = patch.object(fake, "list", side_effect=listed)
        commit = records.update_journal
        hits = []

        async def fail(*a, **kw):
            op = kw["change"].__qualname__
            if (
                evidence_write(kw, guarded=True)
                and case == "fallback"
                and not hits
                or case.startswith("both_fail")
                and "_evidence_change" in op
            ):
                hits.append(op)
                raise RuntimeError("write unavailable")
            return await commit(*a, **kw)

        with boundary, patch.object(records, "update_journal", side_effect=fail):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        before = await lifecycle_tests._fresh(nid)
        stored = read_journal(before.provider_metadata)
        assert first in seen and (case == "clean" or other in seen)
        if case != "clean":
            assert not ready.called and not before.provider_instance_id
            if cloud == "aws":
                fake.hidden.add(other)
            else:
                zone, name = key
                renamed = copy.deepcopy(vm)
                renamed.name = name + "-renamed"
                renamed.id = 9999
                fake.instances[(zone, renamed.name)] = renamed
                fake.operations.pop()
            if case == "both_fail_removed":
                if cloud == "aws":
                    fake.terminate_instances(InstanceIds=[first])
                else:
                    fake.caller = "operator@example.invalid"
                    fake.delete(project=fake.project, zone=zone, instance=name)
            else:
                with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                    await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        previous = len(lifecycle_tests._vm_deletes(cloud, fake))
        status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        key_kept = bool(final.sync_private_key)
        eligible = await key_eligible(adapter, comp_bio_user)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake)) - previous
        if case == "clean":
            assert bound.access_url and status == "stopped" and deletes == 1
        else:
            assert not bound.access_url and not deletes and status == "stop_failed" and key_kept and not eligible
            assert stored.open_read or set(stored.requests[0].named_ids) == set(seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["readiness", "stop", "last_check", "confirmation"])
@pytest.mark.parametrize("other", ["control", "loss"])
async def test_bound_loss(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, via, other
):
    """The same labelled second VM is observed on one of four paths. Preserve any conflict and reconcile both deletes."""
    import copy

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        original = fake.instances[(zone, name)]
        newname = name + "-renamed"
        other_vm = copy.deepcopy(original)
        other_vm.id = 9999
        remove = fake.delete
        read = fake.get
        new_seen = []

        def replace_vm():
            fake.instances[(zone, name)] = other_vm
            fake.operations.append(
                {
                    **fake.operations[0],
                    "op_name": "second-insert",
                    "target_id": 9999,
                    "insert_time": datetime.now(timezone.utc).isoformat(),
                }
            )

        def after_delete(**kw):
            answer = remove(**kw)
            if via == "confirmation" and other != "absent":
                replace_vm()
            return answer

        def get(*a, **kw):
            item = read(*a, **kw)
            if kw.get("instance") == name and item.id == 9999:
                new_seen.append(item.id)
                # Change the name after this response. It is still a live VM from this launch.
                fake.instances.pop((zone, name))
                changed = copy.deepcopy(item)
                changed.name = newname
                fake.instances[(zone, newname)] = changed
            return item

        stack.enter_context(patch.object(fake, "get", side_effect=get))
        stack.enter_context(patch.object(fake, "delete", side_effect=after_delete))

        def external_change():
            if other != "absent":
                fake.caller = "operator@example.invalid"
                remove(project=fake.project, zone=zone, instance=name)
                replace_vm()

        from app.services import work_node_records as records

        commit = records.update_journal
        failures = []

        async def fail(*a, **kw):
            if other == "loss" and evidence_write(kw, guarded=True) and not failures:
                failures.append(True)
                raise RuntimeError("observation write unavailable")
            return await commit(*a, **kw)

        stack.enter_context(patch.object(records, "update_journal", side_effect=fail))
        if via in ("readiness", "stop"):
            external_change()
        if via == "readiness":
            first = await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        elif via == "last_check":
            await lifecycle_tests._seed(session, working_bucket_name="bioaf-working")

            async def change():
                external_change()

            with contextlib.ExitStack() as saved:
                for item in lifecycle_tests._saved_then(change):
                    saved.enter_context(item)
                first = await lifecycle_tests._stop(comp_bio_user, nid)
        else:
            first = await stop_node(session, comp_bio_user, nid)
        before = await lifecycle_tests._fresh(nid)
        journal = read_journal(before.provider_metadata)
        if other != "absent":
            assert new_seen == [9999]

        len(fake.calls)
        status = await stop_node(session, comp_bio_user, nid) if before.status != "stopped" else first
        final = await lifecycle_tests._fresh(nid)
        key_kept = bool(final.sync_private_key)
        await key_eligible(adapter, comp_bio_user)
        before_kept = bool(before.sync_private_key)
        assert bool(failures) == (other == "loss")
        assert first != "stopped" and before_kept and ("9999" in journal.requests[0].named_ids or journal.open_read)
        assert status == "stop_failed" and key_kept


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("kind", ["live", "deleting", "deleted"])
async def test_verification_writes(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, kind
):
    """Only the verification read sees this deletion. Recovery must not publish access on a later stale running read."""
    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        if cloud == "gcp":
            zone, name = key
            orig = fake.get
            seen = []

            def read(*a, **kw):
                item = orig(*a, **kw)
                if kw.get("instance"):
                    seen.append(True)
                    if len(seen) == 2 and kind != "live":
                        fake.caller = "operator@example.invalid"
                        fake.delete(project=fake.project, zone=zone, instance=name)
                        fake.instances[(zone, name)] = vm
                        if kind == "deleting":
                            fake.operations[-1]["status"] = "RUNNING"
                return item

            boundary = patch.object(fake, "get", side_effect=read)
        else:
            orig = fake.describe_instances

            def describe(**kw):
                response = orig(**kw)
                if kw.get("InstanceIds") and kind != "live":
                    response["Reservations"][0]["Instances"][0]["State"] = {
                        "Name": "shutting-down" if kind == "deleting" else "terminated"
                    }
                return response

            boundary = patch.object(fake, "describe_instances", side_effect=describe)
        observed = []
        from app.services import work_node_records as records

        commit = records.update_journal
        failures = []

        async def fail(*a, **kw):
            if observed and "_evidence_change" in kw["change"].__qualname__:
                failures.append(True)
                raise RuntimeError("verification write failed")
            return await commit(*a, **kw)

        original_observe = adapter.observe_instance

        async def watch(*a, **kw):
            value = await original_observe(*a, **kw)
            observed.append((value.state, value.deletion, value.identity_matches))
            return value

        with (
            boundary,
            patch.object(records, "update_journal", side_effect=fail),
            patch.object(adapter, "observe_instance", side_effect=watch),
        ):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        before = await lifecycle_tests._fresh(nid)
        read_journal(before.provider_metadata)
        if cloud == "gcp" and kind != "live":
            fake.operations.pop()
        previous = len(lifecycle_tests._vm_deletes(cloud, fake))
        if not ready.called:
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        key_kept = bool(final.sync_private_key)
        sent = len(lifecycle_tests._vm_deletes(cloud, fake)) - previous
        assert len(observed) == 1
        if kind != "live":
            assert observed[0][1] == kind
        if kind == "live":
            assert bound.access_url and sent == 1 and result == "stopped"
        else:
            assert not before.provider_instance_id and not bound.access_url and not sent
            assert result == "stop_failed" and key_kept


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["absent", "live", "lag"])
async def test_key_bound(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, other
):
    """Verify key eligibility after failed readiness for a journal with multiple IDs."""
    via = "readiness"
    import copy

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        original = fake.instances[(zone, name)]
        newname = name + "-renamed"
        other_vm = copy.deepcopy(original)
        other_vm.id = 9999
        remove = fake.delete
        read = fake.get
        new_seen = []

        def replace_vm():
            fake.instances[(zone, name)] = other_vm
            fake.operations.append(
                {
                    **fake.operations[0],
                    "op_name": "second-insert",
                    "target_id": 9999,
                    "insert_time": datetime.now(timezone.utc).isoformat(),
                }
            )

        def after_delete(**kw):
            answer = remove(**kw)
            if via == "confirmation" and other != "absent":
                replace_vm()
            return answer

        def get(*a, **kw):
            item = read(*a, **kw)
            if kw.get("instance") == name and item.id == 9999:
                new_seen.append(item.id)
                # Change the name after this response. It is still a live VM from this launch.
                fake.instances.pop((zone, name))
                changed = copy.deepcopy(item)
                changed.name = newname
                fake.instances[(zone, newname)] = changed
            return item

        stack.enter_context(patch.object(fake, "get", side_effect=get))
        stack.enter_context(patch.object(fake, "delete", side_effect=after_delete))

        def external_change():
            if other != "absent":
                fake.caller = "operator@example.invalid"
                remove(project=fake.project, zone=zone, instance=name)
                replace_vm()

        if other == "absent":
            remove(project=fake.project, zone=zone, instance=name)
        else:
            external_change()
            assert await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "superseded"
        with patch.object(lifecycle, "_now", return_value=ready.call_args.kwargs["deadline"] + timedelta(seconds=1)):
            if other != "absent":
                ready.reset_mock()
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        row = await lifecycle_tests._fresh(nid)
        ids = read_journal(row.provider_metadata).requests[0].named_ids
        if other == "lag":
            with patch.object(fake, "aggregated_list", return_value=iter([])):
                eligible = await key_eligible(adapter, comp_bio_user)
        else:
            eligible = await key_eligible(adapter, comp_bio_user)
        status = await stop_node(session, comp_bio_user, nid)
        assert row.status == "failed"
        if other == "absent":
            assert eligible and status == "stopped"
        else:
            assert new_seen == [9999] and "9999" in ids and status == "stop_failed"
            assert not eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [True, False])
async def test_delayed_gce_poll_with_stop(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, late
):
    """Hold a sender's poll past its bound. Supply a target between the no-VM verdict and Stop's refresh."""
    import asyncio
    import threading
    from app.services import work_node_service
    from google.api_core.exceptions import DeadlineExceeded

    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    original = fake.insert
    begun = threading.Event()
    resume = threading.Event()

    def slow_insert(**kw):
        made = original(**kw)
        operation = SimpleNamespace(
            name=made.name, target_id=0, error=made.error, status="DONE", error_code=made.error_code
        )

        def wait():
            begun.set()
            assert resume.wait(40)
            if not late:
                raise DeadlineExceeded("no new evidence in control")
            operation.target_id = 9999
            return True

        operation.done = wait
        return operation

    async with lifecycle_tests._cloud(session, "gcp", fake):
        with patch.object(fake, "insert", side_effect=slow_insert), patch.object(lifecycle, "start_readiness"):
            sending = asyncio.create_task(
                lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            )
            try:
                assert await asyncio.to_thread(begun.wait, 15)
                (nid,) = work_node_service._LAUNCHING
                first = await lifecycle_tests._fresh(nid)
                elapsed = lifecycle.sender_bound(first, read_journal(first.provider_metadata)) + timedelta(seconds=1)
                settle = lifecycle.settle_unbound
                settled = []

                async def answer(*a, **kw):
                    res = await settle(*a, **kw)
                    settled.append(res)
                    resume.set()
                    await sending
                    snapshot = await lifecycle_tests._fresh(nid)
                    assert snapshot.status == "stopping"
                    assert bool(read_journal(snapshot.provider_metadata).requests[0].named_ids) == late
                    return res

                with (
                    patch.object(work_node_service, "_LAUNCHING", set()),
                    # The sender is gone (round 33: ownership is never handed off by elapsed time alone).
                    patch.object(lifecycle, "_HELD_READS", set()),
                    patch.object(lifecycle, "_now", return_value=elapsed),
                    patch.object(lifecycle, "settle_unbound", side_effect=answer),
                ):
                    result = await stop_node(session, comp_bio_user, nid)
            finally:
                resume.set()
                await sending
        final = await lifecycle_tests._fresh(nid)
        key_kept = bool(final.sync_private_key)
        ids = read_journal(final.provider_metadata).requests[0].named_ids
        assert settled == ["none"]
        if late:
            assert "9999" in ids
            assert result != "stopped" and key_kept
        else:
            assert result == "stopped" and not key_kept


# -- Round 32: read completion before every decision (marker close failures, concurrent evidence before close,
# cancellation before any cloud read), EC2 per-page deletion evidence, GCE observations inside provider operations,
# and the sender's own answer write.


def fail_close(kind):
    """Let the marker open. Lose only its first clearing write."""
    from app.services import work_node_records as records

    orig = records.set_open_read
    seen = []

    async def write(*a, **kw):
        if kw["token"] is None and not seen:
            seen.append(True)
            if kind == "raise":
                raise RuntimeError("close write unavailable")
            if kind == "miss":
                return None
        return await orig(*a, **kw)

    return patch.object(records, "set_open_read", side_effect=write), seen


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("kind", ["normal", "raise", "miss"])
@pytest.mark.parametrize("action", ["report", "discover"])
async def test_read_close(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    kind,
    action,
):
    from app.services import work_node_contact
    from app.platform.work_node_inventory import binding_of

    fake = (
        lost_cloud(cloud)
        if action == "discover"
        else (lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce())
    )
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        if action == "report":
            assert await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        original = await lifecycle_tests._fresh(nid)
        fault, hits = fail_close(kind)
        with (
            fault,
            patch.object(
                work_node_contact,
                "read_node_report",
                return_value=SimpleNamespace(ssh_policy_status="applied", transport=None),
            ) as ssh,
        ):
            if action == "report":
                await work_node_contact.read_report(
                    adapter,
                    binding_of(original),
                    sync_private_key=original.sync_private_key,
                    host_public_key=original.host_public_key,
                )
            else:
                assert not original.provider_instance_id
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        row = await lifecycle_tests._fresh(nid)
        opened = bool(read_journal(row.provider_metadata).open_read)
        status = await stop_node(session, comp_bio_user, nid)
        assert hits
        if opened:
            assert not ssh.await_count and (action != "discover" or not row.provider_instance_id)
            assert status == "stop_failed"
        else:
            assert row.provider_instance_id and ssh.await_count == int(action == "report") and status == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["normal", "raise", "miss"])
async def test_failed_create_close(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, kind
):
    """No ID and operation refused. Fail only the completion write."""
    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with initial_timeout(fake), patch.object(lifecycle, "start_readiness"):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        fault, hits = fail_close(kind)
        with fault:
            status = await stop_node(session, comp_bio_user, nid)
        row = await lifecycle_tests._fresh(nid)
        before = bool(read_journal(row.provider_metadata).open_read)
        kept = bool(row.sync_private_key)
        eligible = await key_eligible(adapter, comp_bio_user)
        assert hits
        if before:
            assert status == "stop_failed" and kept and not eligible
        else:
            assert status == "stopped" and not kept and eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["running", "shutting-down", "terminated"])
@pytest.mark.parametrize("next_page", ["end", "stale", "interrupted"])
async def test_ec2_page_evidence(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    state,
    next_page,
):
    """The first EC2 page sees a termination. A stale second page, cancellation, or stale next read must not erase it."""
    import copy
    import asyncio

    cloud = "aws"
    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        (iid,) = fake.instances
        pager = fake.get_paginator
        states = []

        def split(*a, **kw):
            base = pager(*a, **kw)

            def pages(**req):
                for row in base.paginate(**req):
                    page = copy.deepcopy(row)
                    page["Reservations"][0]["Instances"][0]["State"]["Name"] = state
                    states.append(state)
                    yield page
                    if next_page == "stale":
                        states.append("running")
                        yield row
                    if next_page == "interrupted":
                        raise asyncio.CancelledError()

            return SimpleNamespace(paginate=pages)

        with patch.object(fake, "get_paginator", side_effect=split), contextlib.suppress(asyncio.CancelledError):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        after = await lifecycle_tests._fresh(nid)
        journal = read_journal(after.provider_metadata)
        if not ready.called:
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        before = await lifecycle_tests._fresh(nid)
        status = await stop_node(session, comp_bio_user, nid)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
        assert states and states[0] == state
        if state == "running":
            assert before.access_url and status == "stopped" and deletes == 1
        else:
            assert not before.access_url and status == "stop_failed" and not deletes
            assert journal.open_read or iid in journal.deletions


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["delete", "cancel", "full"])
@pytest.mark.parametrize("other", ["absent", "live"])
async def test_gce_replacement(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, via, other
):
    """An ID returned by GCE is evidence even when seen only by the final provider check or just before cancellation."""
    import copy

    fake = lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        original = fake.instances[(zone, name)]
        newname = name + "-renamed"
        other_vm = copy.deepcopy(original)
        other_vm.id = 9999
        remove = fake.delete
        read = fake.get
        new_seen = []

        def replace_vm():
            fake.instances[(zone, name)] = other_vm
            fake.operations.append(
                {
                    **fake.operations[0],
                    "op_name": "second-insert",
                    "target_id": 9999,
                    "insert_time": datetime.now(timezone.utc).isoformat(),
                }
            )

        def after_delete(**kw):
            answer = remove(**kw)
            if via == "confirmation" and other != "absent":
                replace_vm()
            return answer

        def get(*a, **kw):
            item = read(*a, **kw)
            if kw.get("instance") == name and item.id == 9999:
                new_seen.append(item.id)
                # Change the name after this response. It is still a live VM from this launch.
                fake.instances.pop((zone, name))
                changed = copy.deepcopy(item)
                changed.name = newname
                fake.instances[(zone, newname)] = changed
            return item

        stack.enter_context(patch.object(fake, "get", side_effect=get))
        stack.enter_context(patch.object(fake, "delete", side_effect=after_delete))

        def external_change():
            if other != "absent":
                fake.caller = "operator@example.invalid"
                remove(project=fake.project, zone=zone, instance=name)
                replace_vm()

        import asyncio

        if via == "delete":
            delete = adapter.delete_instance

            async def change(*args, **kw):
                external_change()
                return await delete(*args, **kw)

            with patch.object(adapter, "delete_instance", side_effect=change):
                first = await stop_node(session, comp_bio_user, nid)
        else:
            external_change()
            listing = fake.list

            def cancel_next(*a, **kw):
                if via == "cancel" and new_seen:
                    raise asyncio.CancelledError()
                return listing(*a, **kw)

            first = "cancelled"
            with patch.object(fake, "list", side_effect=cancel_next), contextlib.suppress(asyncio.CancelledError):
                first = await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        before = await lifecycle_tests._fresh(nid)
        journal = read_journal(before.provider_metadata)
        if other != "absent":
            assert new_seen == [9999]
        status = await stop_node(session, comp_bio_user, nid) if before.status != "stopped" else first
        final = await lifecycle_tests._fresh(nid)
        kept = bool(final.sync_private_key)
        if other == "absent":
            assert status == "stopped" and not kept
        else:
            assert status == "stop_failed" and kept
            assert "9999" in journal.requests[0].named_ids or journal.open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("failure", ["ok", "failed", "cancelled"])
async def test_sender_evidence(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    failure,
):
    """A successful create response identifies A. If the next discovery only finds B, Stop cannot release the launch."""
    import asyncio
    import copy
    from app.services import work_node_records as records
    from app.services import work_node_service as service

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake):
        initial = []
        orig = records.update_journal

        async def answer(*a, **kw):
            if "_record_answer" in kw["change"].__qualname__:
                initial.append(next(iter(service._LAUNCHING)))
                if failure == "failed":
                    raise RuntimeError("answer write unavailable")
                if failure == "cancelled":
                    raise asyncio.CancelledError()
            return await orig(*a, **kw)

        with (
            patch.object(lifecycle, "start_readiness"),
            patch.object(records, "update_journal", side_effect=answer),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert initial
        nid = initial[0]
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        if cloud == "aws":
            fake.hidden.add(first)
            other = "i-00000000000000999"
            fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
        else:
            zone, name = key
            old = copy.deepcopy(vm)
            old.name = name + "-renamed"
            fake.instances[(zone, old.name)] = old
            other = "9999"
            vm.id = int(other)
            fake.operations[:] = [{**fake.operations[0], "op_name": "second-insert", "target_id": int(other)}]
        row = await lifecycle_tests._fresh(nid)
        journal = read_journal(row.provider_metadata)
        status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        ids = read_journal(final.provider_metadata).requests[0].named_ids
        kept = bool(final.sync_private_key)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
        assert kept and not deletes and status == "stop_failed"
        assert first in ids or journal.open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("change", ["clean", "add_id", "start_cancel"])
async def test_report_inflight(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    change,
):
    """Change evidence after observing a VM but before the read completes, or cancel before the first cloud call."""
    import asyncio
    from app.services import work_node_contact, work_node_records as records
    from app.platform.work_node_inventory import binding_of

    fake = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        with patch.object(lifecycle, "start_readiness") as ready:
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        assert await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        original = await lifecycle_tests._fresh(nid)
        journal = read_journal(original.provider_metadata)
        req = journal.requests[0]
        other = "9999" if cloud == "gcp" else "i-00000000000000999"
        written = []
        marker = records.set_open_read

        async def write(*a, **kw):
            if change == "add_id" and kw["token"] is None and not written:

                def merge(journal):
                    return lifecycle._with_evidence(journal, {(req.key, other)})

                assert await records.update_journal(
                    database.async_session_factory,
                    node_id=nid,
                    org_id=original.organization_id,
                    attempt_id=original.launch_attempt_id,
                    change=merge,
                )
                written.append(True)
            result = await marker(*a, **kw)
            if change == "start_cancel" and kw["token"]:
                written.append(True)
                raise asyncio.CancelledError()
            return result

        calls = len(fake.calls)
        with (
            patch.object(records, "set_open_read", side_effect=write),
            patch.object(
                work_node_contact,
                "read_node_report",
                return_value=SimpleNamespace(ssh_policy_status="applied", transport=None),
            ) as ssh,
            contextlib.suppress(asyncio.CancelledError),
        ):
            await work_node_contact.read_report(
                adapter,
                binding_of(original),
                sync_private_key=original.sync_private_key,
                host_public_key=original.host_public_key,
            )
        cloud_reads = len(fake.calls) - calls
        row = await lifecycle_tests._fresh(nid)
        latest = read_journal(row.provider_metadata)
        status = await stop_node(session, comp_bio_user, nid)
        if status == "stop_failed" and change == "start_cancel":
            # The operator reconciles the only VM after the stalled read.
            if cloud == "aws":
                fake.terminate_instances(InstanceIds=[original.provider_instance_id])
            else:
                fake.caller = "operator@example.invalid"
                fake.delete(project=fake.project, zone=original.gce_zone, instance=original.gce_instance_name)
            restored = await adapter.observe_instance(binding_of(row))
            from app.platform.work_node_inventory import proves_released

            assert proves_released(restored)
        retry = await stop_node(session, comp_bio_user, nid) if status == "stop_failed" else status
        if change == "clean":
            assert ssh.await_count == 1 and status == "stopped"
        elif change == "add_id":
            assert written and other in latest.requests[0].named_ids
            assert not ssh.await_count and retry == "stop_failed"
        else:
            assert written and cloud_reads == 0 and not ssh.await_count
            assert not latest.open_read and retry == "stopped"


# -- Round 33: interrupted-read takeover must finish the covering read, live sender ownership, replaced
# containers, readiness after recovery, GCE second identities and rejected writes, dual-failure handoff, refusals with
# a failed close.


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["verification", "removal"])
@pytest.mark.parametrize("case", ["clean", "observed", "cancel"])
async def test_gce_verifier(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, phase, case
):
    """Only the verification or removal lookup sees B. Cancelling the next SDK call must retain B."""
    import asyncio
    import copy

    fake = lost_cloud("gcp")
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((zone, name),) = fake.instances
        vm = fake.instances[(zone, name)]
        b = copy.deepcopy(vm)
        b.id = 9999
        if phase == "removal":
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
        orig = fake.get
        listing = fake.list
        lookups = []
        seen = []

        def read(*a, **kw):
            if kw.get("instance") == name:
                lookups.append(1)
                if len(lookups) == (2 if phase == "verification" else 3) and case != "clean":
                    seen.append(b.id)
                    renamed = copy.deepcopy(b)
                    renamed.name = name + "-moved"
                    fake.instances[(zone, renamed.name)] = renamed
                    return b
            return orig(*a, **kw)

        def during(*a, **kw):
            if seen and case == "cancel":
                raise asyncio.CancelledError()
            return listing(*a, **kw)

        cancelled = False
        with patch.object(fake, "get", side_effect=read), patch.object(fake, "list", side_effect=during):
            try:
                await lifecycle.advance_launches(adapter, database.async_session_factory)
            except asyncio.CancelledError:
                cancelled = True
        row = await lifecycle_tests._fresh(nid)
        journal = read_journal(row.provider_metadata)
        if not ready.called:
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        before = await lifecycle_tests._fresh(nid)
        calls = len(lifecycle_tests._vm_deletes("gcp", fake))
        status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        kept = bool(final.sync_private_key)
        deletes = len(lifecycle_tests._vm_deletes("gcp", fake)) - calls
        assert cancelled == (case == "cancel")
        if case == "clean":
            assert status == "stopped" and not kept and deletes == int(phase == "verification")
        else:
            assert seen == [9999]
            assert status == "stop_failed" and kept and not deletes and not before.access_url
            assert "9999" in journal.requests[0].named_ids or journal.open_read


def dead_token(scope):
    import json

    return json.dumps(
        {
            "s": scope,
            "p": "departed",
            "t": "original",
            "r": {"container_id": "first", "container_start": "past", "pid": 674},
        }
    )


def fresh_runner():
    from app.services import runner_identity

    return patch.object(
        runner_identity, "current_runner", return_value=dict(container_id="first", container_start="next", pid=675)
    )


async def mark(nid, scope):
    from app.services import work_node_records as records

    row = await lifecycle_tests._fresh(nid)
    assert await records.set_open_read(
        database.async_session_factory,
        node_id=nid,
        org_id=row.organization_id,
        attempt_id=row.launch_attempt_id,
        held=None,
        token=dead_token(scope),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["clean", "cancel_open", "cancel_call", "failed_call"])
async def test_takeover_interrupted(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Take over a dead worker's settlement marker. The successor has to finish the covering read."""
    from app.services import work_node_records as records
    import asyncio

    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        orig = records.set_open_read
        claimed = []

        async def put(*a, **kw):
            value = await orig(*a, **kw)
            if kw["token"] and value:
                claimed.append(True)
                if case == "cancel_open":
                    raise asyncio.CancelledError()
            return value

        calls = []
        get = fake.get_paginator if cloud == "aws" else fake.get

        def provider(*a, **kw):
            calls.append(1)
            if case == "cancel_call":
                raise asyncio.CancelledError()
            if case == "failed_call":
                raise TimeoutError("provider unavailable")
            return get(*a, **kw)

        with (
            patch.object(records, "set_open_read", side_effect=put),
            patch.object(fake, "get_paginator" if cloud == "aws" else "get", side_effect=provider),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        latest = await lifecycle_tests._fresh(nid)
        journal = read_journal(latest.provider_metadata)
        assert claimed
        if case == "clean":
            assert calls and not journal.open_read and latest.provider_instance_id
        else:
            assert not latest.provider_instance_id and journal.open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_seconds", [60, 130, 1300])
async def test_active_sender(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, wait_seconds
):
    """While the sender is still polling, a different container sees a refused insert with no ID."""
    import asyncio
    import threading
    from app.services import work_node_service
    from app.services import runner_identity

    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    original = fake.insert
    begun = threading.Event()
    resume = threading.Event()

    def slow_insert(**kw):
        made = original(**kw)
        operation = SimpleNamespace(
            name=made.name, target_id=0, error=made.error, status="DONE", error_code=made.error_code
        )

        def wait():
            begun.set()
            assert resume.wait(40)
            operation.target_id = 9999
            return True

        operation.done = wait
        return operation

    async with lifecycle_tests._cloud(session, "gcp", fake):
        with patch.object(fake, "insert", side_effect=slow_insert), patch.object(lifecycle, "start_readiness"):
            sending = asyncio.create_task(
                lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            )
            try:
                assert await asyncio.to_thread(begun.wait, 15)
                (nid,) = work_node_service._LAUNCHING
                first = await lifecycle_tests._fresh(nid)
                j = read_journal(first.provider_metadata)
                assert read_marker(j.open_read).scope == "send"
                elapsed = datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
                with (
                    patch.object(work_node_service, "_LAUNCHING", set()),
                    patch.object(work_node_service, "_PROCESS_TOKEN", "second-worker"),
                    patch.object(
                        runner_identity,
                        "current_runner",
                        return_value={"container_id": "elsewhere", "container_start": "different", "pid": 77},
                    ),
                    patch.object(lifecycle, "_now", return_value=elapsed),
                    patch.object(lifecycle, "_HELD_READS", set()),
                ):
                    owned = lifecycle.marker_owner_running(j.open_read, node=first, journal=j)
                    result = await stop_node(session, comp_bio_user, nid)
                    await lifecycle_tests._fresh(nid)
                    assert not sending.done()
            finally:
                resume.set()
                await sending
        final = await lifecycle_tests._fresh(nid)
        ids = read_journal(final.provider_metadata).requests[0].named_ids
        kept = bool(final.sync_private_key)
        assert "9999" in ids
        assert result == "stop_failed" and kept and owned


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("mode", ["clean", "restarted", "new_container", "still_running"])
async def test_marker_ownership(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, mode
):
    """Real ownership checks, including a restarted container and a replacement with a new ID."""
    from app.services import runner_identity

    fake = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake):
        nid = await lifecycle_tests._running_node_with_marker(
            session, comp_bio_user, seed_environment, seed_project, cloud, fake, dead_token("bound")
        )
        now = {"container_id": "first", "container_start": "past", "pid": 675}
        if mode == "restarted":
            now.update(container_start="new-start")
        if mode == "new_container":
            now.update(container_id="replacement", container_start="different")
        # Round 34 (F8): a replacement container's handoff is its committed startup registration, never the other
        # container's PID; the replaced container's marker carries the registration it held.
        registered = {"generation": "replacement-backend"} if mode == "new_container" else {}
        if mode == "new_container":
            import json

            row = await lifecycle_tests._fresh(nid)
            held = read_journal(row.provider_metadata).open_read
            from app.services import work_node_records as records

            assert await records.set_open_read(
                database.async_session_factory,
                node_id=nid,
                org_id=row.organization_id,
                attempt_id=row.launch_attempt_id,
                held=held,
                token=json.dumps({**json.loads(held), "g": "first-backend"}),
            )
        with (
            patch.object(runner_identity, "current_runner", return_value=now),
            patch.object(runner_identity, "pid_alive", return_value=mode == "still_running"),
            patch.object(lifecycle, "_REGISTERED_BACKEND", registered),
        ):
            status = await stop_node(session, comp_bio_user, nid)
            row = await lifecycle_tests._fresh(nid)
            retry = await stop_node(session, comp_bio_user, nid) if status == "stop_failed" else status
        held = bool(read_journal(row.provider_metadata).open_read)
        if mode == "still_running":
            assert status == "stop_failed" and held
        else:
            assert retry == "stopped" and not held


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("marker", [False, True])
async def test_readiness_refresh(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    marker,
):
    """Resume a stopped observer close to the original deadline. The first successful observation still counts."""
    fake = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        deadline = ready.call_args.kwargs["deadline"]
        if marker:
            await mark(nid, "bound")
        stack.enter_context(fresh_runner())
        ready.reset_mock()
        with patch.object(lifecycle, "_now", return_value=deadline - timedelta(seconds=15)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            assert ready.called
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        await lifecycle_tests._fresh(nid)
        ready.reset_mock()
        with patch.object(lifecycle, "_now", return_value=deadline + timedelta(seconds=45)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        final = await lifecycle_tests._fresh(nid)
        assert final.status == "running" and final.access_url


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["poll", "lookup"])
@pytest.mark.parametrize("case", ["clean", "observed", "fallback"])
async def test_gce_sender_second_id(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, via, case
):
    """When the sender sees two IDs, every answer path retains both even after a single transient write failure."""
    from app.services import work_node_records as records
    import copy

    fake = lifecycle_tests.FakeGce()
    original = fake.insert
    lookup = fake.get
    original_write = records.update_journal
    seen = []
    writes = []

    def second():
        ((zone, name),) = fake.instances
        item = copy.deepcopy(fake.instances[(zone, name)])
        item.id = 9999
        b = copy.deepcopy(item)
        b.name = name + "-renamed"
        fake.instances[(zone, b.name)] = b
        seen.append("9999")
        return item

    def insert(**kw):
        op = original(**kw)
        seen.append(str(op.target_id))
        if via != "poll" or case == "clean":
            return op
        result = SimpleNamespace(name=op.name, target_id=op.target_id)

        def done():
            result.target_id = second().id
            return True

        result.done = done
        return result

    def get(*a, **kw):
        if via == "lookup" and case != "clean" and kw.get("instance") and len(seen) == 1:
            return second()
        return lookup(*a, **kw)

    async def commit(*a, **kw):
        if "_record_answer" not in kw["change"].__qualname__:
            return await original_write(*a, **kw)
        if case == "fallback" and not writes:
            writes.append("failed")
            raise RuntimeError("only the first answer write fails")
        value = await original_write(*a, **kw)
        writes.append("applied" if value is not None else "miss")
        return value

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        with (
            patch.object(fake, "insert", side_effect=insert),
            patch.object(fake, "get", side_effect=get),
            patch.object(records, "update_journal", side_effect=commit),
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        fake.boot(*next(iter(fake.instances)), "34.0.0.7")
        initial = await lifecycle_tests._fresh(nid)
        journal = read_journal(initial.provider_metadata)
        if not ready.called:
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        bound = await lifecycle_tests._fresh(nid)
        status = await stop_node(session, comp_bio_user, nid)
        kept = bool((await lifecycle_tests._fresh(nid)).sync_private_key)
        if case == "clean":
            assert status == "stopped" and not kept and bound.access_url
        else:
            assert seen == ["4242", "9999"]
            assert not bound.access_url and status == "stop_failed" and kept
            assert set(seen) <= set(journal.requests[0].named_ids) or journal.open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("failure", ["ok", "same_worker", "restarted"])
async def test_dual_failure_handoff(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    failure,
):
    """A successful create response identifies A. If the next discovery only finds B, Stop cannot release the launch."""
    import asyncio
    import copy
    from app.services import work_node_records as records
    from app.services import work_node_service as service

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        from app.services import runner_identity

        stack.enter_context(
            patch.object(
                runner_identity,
                "current_runner",
                return_value={"container_id": "first", "container_start": "past", "pid": 674},
            )
        )
        initial = []
        orig = records.update_journal

        async def answer(*a, **kw):
            if "_record_answer" in kw["change"].__qualname__:
                initial.append(next(iter(service._LAUNCHING)))
                if failure != "ok":
                    raise RuntimeError("answer write unavailable")
            if failure != "ok" and evidence_write(kw, guarded=False):
                raise RuntimeError("fallback unavailable")
            return await orig(*a, **kw)

        with (
            patch.object(lifecycle, "start_readiness"),
            patch.object(records, "bind_instance", return_value=None),
            patch.object(records, "update_journal", side_effect=answer),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert initial
        nid = initial[0]
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        if cloud == "aws":
            fake.hidden.add(first)
            other = "i-00000000000000999"
            fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
        else:
            zone, name = key
            old = copy.deepcopy(vm)
            old.name = name + "-renamed"
            fake.instances[(zone, old.name)] = old
            other = "9999"
            vm.id = int(other)
            fake.operations[:] = [{**fake.operations[0], "op_name": "second-insert", "target_id": int(other)}]
        row = await lifecycle_tests._fresh(nid)
        journal = read_journal(row.provider_metadata)
        if failure != "ok":
            assert journal.open_read and journal.open_read in lifecycle._HELD_READS
        if failure == "restarted":
            stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "restarted"))
            stack.enter_context(patch.object(lifecycle, "_HELD_READS", set()))
            stack.enter_context(fresh_runner())
        # A is temporarily missing from discovery only. Inventory shows it again before verification and Stop.
        observe = adapter.observe_instance

        async def unhide(*a, **kw):
            if cloud == "aws":
                fake.hidden.discard(first)
            return await observe(*a, **kw)

        with patch.object(adapter, "observe_instance", side_effect=unhide):
            status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        read_journal(final.provider_metadata).requests[0].named_ids
        kept = bool(final.sync_private_key)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
        if cloud == "aws":
            fake.hidden.discard(first)
        listed = [str(i.provider_instance_id) for i in await adapter.inventory_instances()]
        assert first in listed
        assert kept and not deletes and status == "stop_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("fail_close", [False, True])
async def test_refusal_close(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    fail_close,
):
    """After a refusal followed by a failed close, Stop and key rotation must both respect incomplete evidence."""
    from app.services import work_node_records as records
    from tests.support.work_node_clouds import client_error

    fake = (
        lifecycle_tests.FakeEc2(run_behaviors=[client_error("InstanceLimitExceeded", 400, "RunInstances")])
        if cloud == "aws"
        else lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    )
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        orig = records.set_open_read

        async def marker(*a, **kw):
            if kw["token"] is None and fail_close:
                raise RuntimeError("close unavailable")
            return await orig(*a, **kw)

        with patch.object(lifecycle, "start_readiness"), patch.object(records, "set_open_read", side_effect=marker):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        initial = await lifecycle_tests._fresh(nid)
        before = read_journal(initial.provider_metadata)
        status = await stop_node(session, comp_bio_user, nid)
        row = await lifecycle_tests._fresh(nid)
        after = read_journal(row.provider_metadata)
        eligible = await key_eligible(adapter, comp_bio_user)
        assert before.requests[0].state == "refused" and bool(before.open_read) == fail_close
        if after.open_read:
            assert status == "stop_failed" and row.sync_private_key and not eligible
        else:
            assert status == "stopped" and eligible


# -- Round 34: total write failure, failed-insert identities, paginated GCE deletion evidence, concurrent recovery,
# verification inside the inherited obligation, malformed carried evidence, readiness after an unknown observation,
# backend registration effective only after commit.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("failure", ["marker_written", "marker_unavailable", "same_worker"])
async def test_lost_marker_write(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    failure,
):
    """A successful create response identifies A. If the next discovery only finds B, Stop cannot release the launch."""
    import asyncio
    import copy
    from app.services import work_node_records as records
    from app.services import work_node_service as service

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        from app.services import runner_identity

        stack.enter_context(
            patch.object(
                runner_identity,
                "current_runner",
                return_value={"container_id": "first", "container_start": "past", "pid": 674},
            )
        )
        initial = []
        orig = records.update_journal

        async def answer(*a, **kw):
            if "_record_answer" in kw["change"].__qualname__:
                initial.append(next(iter(service._LAUNCHING)))
                if failure != "ok":
                    raise RuntimeError("answer write unavailable")
            if failure != "ok" and evidence_write(kw, guarded=False):
                raise RuntimeError("fallback unavailable")
            return await orig(*a, **kw)

        save = records.set_open_read
        attempts = []

        async def write_marker(*a, **kw):
            if kw["held"] and kw["token"]:
                attempts.append(kw["token"])
                if failure != "marker_written":
                    raise RuntimeError("database unavailable through all three writes")
            return await save(*a, **kw)

        stack.enter_context(patch.object(lifecycle, "_HELD_READS", set()))
        with (
            patch.object(records, "set_open_read", side_effect=write_marker),
            patch.object(lifecycle, "start_readiness"),
            patch.object(records, "bind_instance", return_value=None),
            patch.object(records, "update_journal", side_effect=answer),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert initial
        nid = initial[0]
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        if cloud == "aws":
            fake.hidden.add(first)
            other = "i-00000000000000999"
            fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
        else:
            zone, name = key
            old = copy.deepcopy(vm)
            old.name = name + "-renamed"
            fake.instances[(zone, old.name)] = old
            other = "9999"
            vm.id = int(other)
            fake.operations[:] = [{**fake.operations[0], "op_name": "second-insert", "target_id": int(other)}]
        row = await lifecycle_tests._fresh(nid)
        journal = read_journal(row.provider_metadata)
        if failure != "ok":
            assert journal.open_read and journal.open_read in lifecycle._HELD_READS
        assert attempts
        if failure != "same_worker":
            stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "restarted"))
            stack.enter_context(patch.object(lifecycle, "_HELD_READS", set()))
            stack.enter_context(fresh_runner())
        # A is temporarily missing from discovery only. Inventory shows it again before verification and Stop.
        observe = adapter.observe_instance

        async def unhide(*a, **kw):
            if cloud == "aws":
                fake.hidden.discard(first)
            return await observe(*a, **kw)

        with patch.object(adapter, "observe_instance", side_effect=unhide):
            status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        read_journal(final.provider_metadata).requests[0].named_ids
        kept = bool(final.sync_private_key)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
        if cloud == "aws":
            fake.hidden.discard(first)
        listed = [str(i.provider_instance_id) for i in await adapter.inventory_instances()]
        assert first in listed
        assert kept and not deletes and status == "stop_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["same_pid", "other_pid", "rollback", "committed"])
async def test_running_sender_across_registration(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, mode
):
    """While the sender is still polling, a different container sees a refused insert with no ID."""
    import asyncio
    import threading
    from app.services import work_node_service
    from app.services import runner_identity

    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    original = fake.insert
    begun = threading.Event()
    resume = threading.Event()

    def slow_insert(**kw):
        made = original(**kw)
        operation = SimpleNamespace(
            name=made.name, target_id=0, error=made.error, status="DONE", error_code=made.error_code
        )

        def wait():
            begun.set()
            assert resume.wait(40)
            operation.target_id = 9999
            return True

        operation.done = wait
        return operation

    async with lifecycle_tests._cloud(session, "gcp", fake):
        with (
            patch.object(
                runner_identity,
                "current_runner",
                return_value=dict(container_id="first", container_start="prior", pid=500),
            ),
            patch.object(fake, "insert", side_effect=slow_insert),
            patch.object(lifecycle, "start_readiness"),
        ):
            sending = asyncio.create_task(
                lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            )
            try:
                assert await asyncio.to_thread(begun.wait, 15)
                (nid,) = work_node_service._LAUNCHING
                first = await lifecycle_tests._fresh(nid)
                j = read_journal(first.provider_metadata)
                assert read_marker(j.open_read).scope == "send"
                elapsed = datetime.now(timezone.utc) + timedelta(seconds=130)
                with (
                    patch.object(work_node_service, "_LAUNCHING", set()),
                    patch.object(work_node_service, "_PROCESS_TOKEN", "second-worker"),
                    patch.object(
                        runner_identity,
                        "current_runner",
                        return_value={"container_id": "elsewhere", "container_start": "different", "pid": 77},
                    ),
                    patch.object(lifecycle, "_now", return_value=elapsed),
                    patch.object(lifecycle, "_HELD_READS", set()),
                    patch.object(lifecycle, "_REGISTERED_BACKEND", {}),
                    patch.object(runner_identity, "pid_alive", return_value=mode != "other_pid"),
                ):
                    if mode in ("rollback", "committed"):
                        async with database.async_session_factory() as db:
                            await lifecycle.register_backend(db)
                            if mode == "rollback":
                                await db.rollback()
                            else:
                                await db.commit()
                    owned = lifecycle.marker_owner_running(j.open_read, node=first, journal=j)
                    result = await stop_node(session, comp_bio_user, nid)
                    await lifecycle_tests._fresh(nid)
                    assert not sending.done()
            finally:
                resume.set()
                await sending
        final = await lifecycle_tests._fresh(nid)
        ids = read_journal(final.provider_metadata).requests[0].named_ids
        kept = bool(final.sync_private_key)
        assert "9999" in ids
        assert result == "stop_failed" and kept and owned


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "success_second", "failed_second"])
async def test_failed_insert_second_id(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, case
):
    """A failed operation names A. Its own followup lookup sees B. A is proven removed while B is alive."""
    import copy

    fake = lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"} if case != "success_second" else {})
    insert = fake.insert
    lookup = fake.get
    seen = []

    def create(**kw):
        op = insert(**kw)
        if case != "success_second":
            fake._make(kw["zone"], kw["instance_resource"])
            fake.operations[0]["target_id"] = 4242
        return op

    def get(*a, **kw):
        found = lookup(*a, **kw)
        if kw.get("instance"):
            if case != "same":
                other = copy.deepcopy(found)
                other.id = 9999
                survivor = copy.deepcopy(other)
                survivor.name = found.name + "-moved"
                fake.instances[(kw["zone"], survivor.name)] = survivor
                found = other
            seen.append(str(found.id))
        return found

    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter:
        with (
            patch.object(lifecycle, "start_readiness"),
            patch.object(fake, "insert", side_effect=create),
            patch.object(fake, "get", side_effect=get),
        ):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        j = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata)
        zone, name = next(iter(fake.instances))
        fake.caller = "operator@example.invalid"
        fake.delete(project=fake.project, zone=zone, instance=name)
        status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        inventory = [str(i.provider_instance_id) for i in await adapter.inventory_instances()]
        if case == "same":
            assert seen == ["4242"] and status == "stopped" and not inventory
        else:
            assert seen == ["9999"] and inventory == ["9999"]
            assert status == "stop_failed" and final.sync_private_key
            assert "9999" in j.requests[0].named_ids or j.open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("carried", [False, True])
async def test_concurrent_recovery(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    carried,
):
    """Two callers select the same interrupted read before one wins. A stale reader cannot replace the new active reader."""
    import json
    import asyncio
    from app.platform.work_node_inventory import binding_of
    from app.services import work_node_records as records

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        old = dead_token("bound")
        nid = await lifecycle_tests._running_node_with_marker(
            session, comp_bio_user, seed_environment, seed_project, cloud, fake, old
        )
        row = await lifecycle_tests._fresh(nid)
        j = read_journal(row.provider_metadata)
        if carried:
            other = "9999" if cloud == "gcp" else "i-00000000000000999"
            token = json.dumps({**json.loads(old), "l": {"pairs": [[j.requests[0].key, other]], "deletions": []}})
            assert await records.set_open_read(
                database.async_session_factory,
                node_id=nid,
                org_id=row.organization_id,
                attempt_id=row.launch_attempt_id,
                held=old,
                token=token,
            )
        first = binding_of(await lifecycle_tests._fresh(nid))
        second = binding_of(await lifecycle_tests._fresh(nid))
        stack.enter_context(fresh_runner())
        calls = []
        begun = asyncio.Event()
        proceed = asyncio.Event()
        # Round 38: a bound takeover's first provider call is the shared decision's fact read (``launch_facts``), and
        # with a carried second ID that decision stops before any observation, so the hold is placed there.
        orig = adapter.launch_facts

        async def slow(*a, **kw):
            calls.append(True)
            if len(calls) == 1:
                begun.set()
                await asyncio.wait_for(proceed.wait(), 10)
            return await orig(*a, **kw)

        with patch.object(adapter, "launch_facts", side_effect=slow):
            first_call = asyncio.create_task(lifecycle.observe_bound(adapter, first))
            try:
                await asyncio.wait_for(begun.wait(), 5)
                held = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).open_read
                assert held in lifecycle._HELD_READS
                later = await lifecycle.observe_bound(adapter, second)
                remains = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata).open_read
            finally:
                proceed.set()
                await first_call
        assert len(calls) == 1 and held == remains and later.state == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["discovery", "verification"])
@pytest.mark.parametrize("mode", ["no_delete", "pending", "page_failed", "page_cancelled"])
async def test_deleting_first_page(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, where, mode
):
    """The first delete operations page proves a pending deletion. The second fails and later reads show running."""
    import asyncio

    fake = lost_cloud("gcp")
    async with lifecycle_tests._cloud(session, "gcp", fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot("gcp", fake)
        ((key, vm),) = fake.instances.items()
        zone, name = key
        listing = fake.list
        pages = []
        delivered = []

        def page(*a, **kw):
            query = getattr(kw.get("request"), "filter", "") or ""
            if 'operationType = "delete"' not in query:
                return listing(*a, **kw)
            pages.append(True)
            if mode == "no_delete" or len(pages) != (1 if where == "discovery" else 2):
                return listing(*a, **kw)
            fake.caller = "operator@example.invalid"
            fake.delete(project=fake.project, zone=zone, instance=name)
            fake.instances[key] = vm
            fake.operations[-1]["status"] = "RUNNING"
            (first,) = listing(*a, **kw)
            fake.operations.pop()

            def stream():
                delivered.append(str(first.target_id))
                yield first
                if mode == "page_failed":
                    raise TimeoutError("second page")
                if mode == "page_cancelled":
                    raise asyncio.CancelledError()

            return stream()

        with patch.object(fake, "list", side_effect=page), contextlib.suppress(asyncio.CancelledError):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        j = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata)
        if not ready.called:
            with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(seconds=65)):
                await lifecycle.advance_launches(adapter, database.async_session_factory)
        if ready.called:
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        row = await lifecycle_tests._fresh(nid)
        prev = len(lifecycle_tests._vm_deletes("gcp", fake))
        result = await stop_node(session, comp_bio_user, nid)
        deletes = len(lifecycle_tests._vm_deletes("gcp", fake)) - prev
        if mode == "no_delete":
            assert row.access_url and result == "stopped" and deletes
        else:
            assert delivered == ["4242"]
            assert not row.access_url and not deletes and result == "stop_failed"
            assert "4242" in j.deletions or j.open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("bad", ["valid", "missing_key", "malformed_pair", "missing_request"])
async def test_carried_identity_validation(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, bad
):
    """A journal with an unparseable or unmatched carried ID must never be silently treated as having no carried evidence."""
    import json
    from app.services import work_node_records as records

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake):
        old = dead_token("bound")
        nid = await lifecycle_tests._running_node_with_marker(
            session, comp_bio_user, seed_environment, seed_project, cloud, fake, old
        )
        row = await lifecycle_tests._fresh(nid)
        j = read_journal(row.provider_metadata)
        other = "9999" if cloud == "gcp" else "i-00000000000000999"
        pair = {
            "valid": [j.requests[0].key, other],
            "missing_key": [None, other],
            "malformed_pair": [other],
            "missing_request": ["different-key", other],
        }[bad]
        token = json.dumps({**json.loads(old), "l": {"pairs": [pair], "deletions": []}})
        ok = await records.set_open_read(
            database.async_session_factory,
            node_id=nid,
            org_id=row.organization_id,
            attempt_id=row.launch_attempt_id,
            held=old,
            token=token,
        )
        if not ok:
            assert bad != "valid"
            return
        with fresh_runner():
            result = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        kept = bool(final.sync_private_key)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
        assert result == "stop_failed" and kept and not deletes


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("marker", [False, True])
async def test_readiness_refresh_after_unknown(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    marker,
):
    """Resume a stopped observer close to the original deadline. The first successful observation still counts."""
    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        deadline = ready.call_args.kwargs["deadline"]
        if marker:
            await mark(nid, "bound")
        stack.enter_context(fresh_runner())
        ready.reset_mock()
        if cloud == "gcp":
            fake.get_failures = 1
        else:
            fake.describe_failures = 1
        with (
            patch.object(lifecycle, "READINESS_INTERVAL", 0.01),
            patch.object(lifecycle, "_now", return_value=deadline - timedelta(seconds=15)),
        ):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            assert ready.called
            await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        await lifecycle_tests._fresh(nid)
        ready.reset_mock()
        with patch.object(lifecycle, "_now", return_value=deadline + timedelta(seconds=45)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        final = await lifecycle_tests._fresh(nid)
        assert final.status == "running" and final.access_url


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("interruption", ["clean", "unavailable", "cancel"])
async def test_takeover_verification(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    interruption,
):
    """The inherited launch marker still has to cover the verification observation, not only discovery."""
    import asyncio

    fake = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        calls = []
        op = "get" if cloud == "gcp" else "describe_instances"
        original = getattr(fake, op)

        def observe(*a, **kw):
            if kw.get("instance") or kw.get("InstanceIds"):
                calls.append(True)
                if len(calls) == (2 if cloud == "gcp" else 1):
                    if interruption == "cancel":
                        raise asyncio.CancelledError()
                    if interruption == "unavailable":
                        raise TimeoutError("verification did not complete")
            return original(*a, **kw)

        with patch.object(fake, op, side_effect=observe), contextlib.suppress(asyncio.CancelledError):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        row = await lifecycle_tests._fresh(nid)
        journal = read_journal(row.provider_metadata)
        # Round 37: the takeover's facts (with the listing) are one read, decided once, so the count is the original.
        assert len(calls) == (2 if cloud == "gcp" else 1)
        if interruption == "clean":
            assert not journal.open_read and row.provider_instance_id
        else:
            assert journal.open_read and not row.provider_instance_id


# -- Round 36: the reviewer's reconciliation cases (registration through replacement with the production
# reservation writer, inventory after total write loss on the recorded deployment, refusal with a contradicting
# inventory, one deadline across reconciliation, deletion consuming the guarded result).


async def register():
    async with database.async_session_factory() as db:
        await lifecycle.register_backend(db)
        await db.commit()
    return lifecycle._REGISTERED_BACKEND["generation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("case", ["same_container", "new_container", "new_container_refused", "new_container_bound"])
async def test_registration_to_replacement(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Both backend registrations commit. Check the actual launch journal without injecting runner fields."""
    from app.services import runner_identity, work_node_service
    from tests.support.work_node_clouds import client_error

    fake: Any = lost_cloud(cloud)
    if case.endswith("refused"):
        fake = (
            lifecycle_tests.FakeEc2(run_behaviors=[client_error("InstanceLimitExceeded", 400, "RunInstances")])
            if cloud == "aws"
            else lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"})
        )
    if case.endswith("bound"):
        fake = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(lifecycle, "start_readiness"))
        stack.enter_context(patch.object(lifecycle, "_REGISTERED_BACKEND", {}))
        with patch.object(
            runner_identity, "current_runner", return_value=dict(container_id="first", container_start="old", pid=1)
        ):
            gen = await register()
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if fake.instances:
            lifecycle_tests._boot(cloud, fake)
        initial = await lifecycle_tests._fresh(nid)
        j = read_journal(initial.provider_metadata)
        ready.reset_mock()
        stack.enter_context(patch.object(work_node_service, "_PROCESS_TOKEN", "second"))
        stack.enter_context(
            patch.object(
                runner_identity,
                "current_runner",
                return_value=dict(
                    container_id="first" if case == "same_container" else "second", container_start="new", pid=1
                ),
            )
        )
        stack.enter_context(patch.object(lifecycle, "_REGISTERED_BACKEND", {}))
        assert await register() != gen
        with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(minutes=3)):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
            if ready.called:
                await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs)
        row = await lifecycle_tests._fresh(nid)
        with patch.object(lifecycle, "_now", return_value=datetime.now(timezone.utc) + timedelta(hours=2)):
            status = await stop_node(session, comp_bio_user, nid)
        print(
            "REVIEW registered",
            cloud,
            case,
            j.runner.get("generation") == gen,
            row.status,
            row.provider_instance_id,
            status,
        )
        if not case.endswith("refused"):
            assert row.provider_instance_id and row.status == "running"
        assert status == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize(
    "failure", ["complete", "changed_target", "lag", "only_candidate", "missing_identity", "later_page"]
)
async def test_inventory_after_write_loss(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    failure,
):
    """After all writes fail, A is visible on the recorded deployment. Discovery sees only B. Exercise isolated inventory failures and retries."""
    import asyncio
    import copy
    from app.services import work_node_records as records
    from app.services import work_node_service as service

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        from app.services import runner_identity

        stack.enter_context(
            patch.object(
                runner_identity,
                "current_runner",
                return_value={"container_id": "first", "container_start": "past", "pid": 674},
            )
        )
        initial = []
        orig = records.update_journal

        async def answer(*a, **kw):
            if "_record_answer" in kw["change"].__qualname__:
                initial.append(next(iter(service._LAUNCHING)))
                if failure != "ok":
                    raise RuntimeError("answer write unavailable")
            if failure != "ok" and evidence_write(kw, guarded=False):
                raise RuntimeError("fallback unavailable")
            return await orig(*a, **kw)

        save = records.set_open_read
        attempts = []

        async def write_marker(*a, **kw):
            if kw["held"] and kw["token"]:
                attempts.append(kw["token"])
                if failure != "marker_written":
                    raise RuntimeError("database unavailable through all three writes")
            return await save(*a, **kw)

        stack.enter_context(patch.object(lifecycle, "_HELD_READS", set()))
        with (
            patch.object(records, "set_open_read", side_effect=write_marker),
            patch.object(lifecycle, "start_readiness"),
            patch.object(records, "bind_instance", return_value=None),
            patch.object(records, "update_journal", side_effect=answer),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert initial
        nid = initial[0]
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        first = str(key) if cloud == "aws" else str(vm.id)
        if cloud == "aws":
            fake.hidden.add(first)
            other = "i-00000000000000999"
            fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other}
        else:
            zone, name = key
            old = copy.deepcopy(vm)
            old.name = name + "-renamed"
            fake.instances[(zone, old.name)] = old
            other = "9999"
            vm.id = int(other)
            fake.operations[:] = [{**fake.operations[0], "op_name": "second-insert", "target_id": int(other)}]
        row = await lifecycle_tests._fresh(nid)
        journal = read_journal(row.provider_metadata)
        if failure != "ok":
            assert journal.open_read and journal.open_read in lifecycle._HELD_READS
        assert attempts
        if failure != "same_worker":
            stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "restarted"))
            stack.enter_context(patch.object(lifecycle, "_HELD_READS", set()))
            stack.enter_context(fresh_runner())
        # A is live on the original deployment. The discovery-by-token or name query only sees B.
        observe = adapter.observe_instance

        async def unhide(*a, **kw):
            if cloud == "aws":
                fake.hidden.discard(first)
            return await observe(*a, **kw)

        locations = []
        retry = False
        if cloud == "aws":
            describe = fake.describe_instances
            alternate = lifecycle_tests.FakeEc2()
            if failure == "changed_target":
                adapter._aws_config["aws_region"] = "us-east-2"

            def client(service, region=None):
                loc = region or adapter._aws_config["aws_region"]
                locations.append(loc)
                return fake if loc == "us-west-1" else alternate

            stack.enter_context(patch.object(adapter, "_client", side_effect=client))
            paginator = fake.get_paginator

            def pages(name):
                def paginate(**kw):
                    if any(f["Name"] == "tag:bioaf-managed" for f in kw.get("Filters", [])):
                        locations.append("inventory")
                        if failure == "lag":
                            return iter([])
                        if failure == "only_candidate" or retry:
                            return iter([describe(InstanceIds=[other])])
                        if failure == "missing_identity":
                            return iter(
                                [{"Reservations": [{"Instances": [{**fake.instances[first], "InstanceId": ""}]}]}]
                            )
                        if failure == "later_page":

                            def broken():
                                yield describe(**kw)
                                raise TimeoutError("next page")

                            return broken()
                    return paginator(name).paginate(**kw)

                return SimpleNamespace(paginate=paginate)

            stack.enter_context(patch.object(fake, "get_paginator", side_effect=pages))
        else:
            if failure == "changed_target":
                adapter._gcp_config["gcp_project_id"] = "other-project"
            aggregate = fake.aggregated_list

            def pages(request):
                locations.append(request.project)
                if request.project != fake.project or failure == "lag":
                    return iter([])
                if failure == "only_candidate" or retry:
                    return iter([("zone", SimpleNamespace(instances=[vm]))])
                if failure == "missing_identity":
                    return iter(
                        [
                            (
                                "zone",
                                SimpleNamespace(
                                    instances=[SimpleNamespace(labels=old.labels, id=0, name=old.name, zone=old.zone)]
                                ),
                            )
                        ]
                    )
                if failure == "later_page":

                    def broken():
                        yield from aggregate(request=request)
                        raise TimeoutError("next page")

                    return broken()
                return aggregate(request=request)

            stack.enter_context(patch.object(fake, "aggregated_list", side_effect=pages))
        with patch.object(adapter, "observe_instance", side_effect=unhide):
            status = await stop_node(session, comp_bio_user, nid)
            if failure == "later_page":
                assert status == "stop_failed" and (await lifecycle_tests._fresh(nid)).sync_private_key
                retry = True
                if cloud == "aws":
                    fake.hidden.add(first)
                status = await stop_node(session, comp_bio_user, nid)
        final = await lifecycle_tests._fresh(nid)
        ids = read_journal(final.provider_metadata).requests[0].named_ids
        kept = bool(final.sync_private_key)
        deletes = len(lifecycle_tests._vm_deletes(cloud, fake))
        if cloud == "aws":
            fake.hidden.discard(first)
        listed = [str(r["InstanceId"]) if cloud == "aws" else str(r.id) for r in fake.instances.values()]
        print(
            "REVIEW loss",
            cloud,
            failure,
            first,
            journal.requests[0].named_ids,
            bool(journal.open_read),
            ids,
            status,
            kept,
            deletes,
            listed,
            locations,
        )
        assert first in listed
        if cloud == "aws":
            assert fake.instances[first]["State"]["Name"] == "running"
        assert kept and not deletes and status == "stop_failed"
        if failure == "later_page":
            assert first in ids or read_journal(final.provider_metadata).open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("contradiction", [False, True])
async def test_refusal_with_inventory(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    contradiction,
):
    """After a refusal, a recovered read sees a linked VM. Stop and Retry stop must remember it."""
    from app.services import work_node_records as records
    from tests.support.work_node_clouds import client_error

    fake: Any = (
        lifecycle_tests.FakeEc2(run_behaviors=[client_error("InstanceLimitExceeded", 400, "RunInstances")])
        if cloud == "aws"
        else lifecycle_tests.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    )
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter:
        orig = records.set_open_read

        async def marker(*a, **kw):
            if kw["token"] is None:
                raise RuntimeError("close unavailable")
            return await orig(*a, **kw)

        with patch.object(lifecycle, "start_readiness"), patch.object(records, "set_open_read", side_effect=marker):
            nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        initial = await lifecycle_tests._fresh(nid)
        before = read_journal(initial.provider_metadata)
        if contradiction:
            if cloud == "aws":
                kw = fake.requests()[0]
                fake._make(kw, kw["ClientToken"], kw["NetworkInterfaces"][0]["SubnetId"])
            else:
                kw = fake.inserts()[0]
                fake._make(kw["zone"], kw["instance"])
        seen = await adapter.inventory_instances()
        assert bool(seen) == contradiction
        if seen:
            assert seen[0].launch_attempt_id == initial.launch_attempt_id and str(seen[0].session_id) == str(nid)
        first = await stop_node(session, comp_bio_user, nid)
        halfway = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata)
        status = await stop_node(session, comp_bio_user, nid) if first == "stop_failed" else first
        row = await lifecycle_tests._fresh(nid)
        eligible = await key_eligible(adapter, comp_bio_user)
        print(
            "REVIEW refused",
            cloud,
            contradiction,
            first,
            bool(halfway.open_read),
            status,
            bool(row.sync_private_key),
            eligible,
        )
        assert before.open_read and before.requests[0].state == "refused"
        if contradiction:
            assert first == status == "stop_failed" and row.sync_private_key and not eligible
        else:
            assert status == "stopped" and eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("delay", [False, True])
async def test_takeover_read_budget(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, delay
):
    """Discovery's settlement timeout must include reconciliation even when the inventory responds late."""
    import asyncio

    fake: Any = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        stack.enter_context(patch.object(lifecycle, "SETTLE_READ_TIMEOUT", 1.5))
        inv = adapter.inventory_instances
        calls = []

        async def slow(*a, **kw):
            # The listing is now read inside the launch's fact collection, in its recorded deployment (arguments).
            calls.append(True)
            if delay:
                await asyncio.sleep(2.3)
            return await inv(*a, **kw)

        with patch.object(adapter, "inventory_instances", side_effect=slow):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        row = await lifecycle_tests._fresh(nid)
        j = read_journal(row.provider_metadata)
        print("REVIEW budget", cloud, delay, len(calls), row.provider_instance_id, bool(j.open_read))
        assert calls
        if delay:
            assert not row.provider_instance_id and j.open_read
        else:
            assert row.provider_instance_id and not j.open_read


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["normal", "fail_guarded", "fail_all"])
async def test_delete_reply_uses_read_result(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """If only unguarded cleanup succeeds, deletion must be reconciled before committing a result based on its reply."""
    from app.services import work_node_records as records

    fake: Any = lifecycle_tests.FakeEc2() if cloud == "aws" else lifecycle_tests.FakeGce()
    async with lifecycle_tests._cloud(session, cloud, fake):
        nid = await lifecycle_tests._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        orig = records.set_open_read
        raw = lifecycle.delete_bound
        guarded = lifecycle._DurableRead.run
        reply = []
        results = []
        during = False
        faults = []

        async def on_delete(*a, **kw):
            nonlocal during
            during = True
            try:
                result = await raw(*a, **kw)
                reply.append(result)
                return result
            finally:
                during = False

        async def watch(*a, **kw):
            result = await guarded(*a, **kw)
            if during:
                results.append((result.value, result.superseded))
            return result

        async def marker(*a, **kw):
            if (
                during
                and kw["token"] is None
                and (case == "fail_all" or (case == "fail_guarded" and kw.get("expected") is not None))
            ):
                faults.append(1)
                raise RuntimeError("delete close failed")
            return await orig(*a, **kw)

        with (
            patch.object(lifecycle, "delete_bound", side_effect=on_delete),
            patch.object(lifecycle._DurableRead, "run", new=watch),
            patch.object(records, "set_open_read", side_effect=marker),
        ):
            status = await stop_node(session, comp_bio_user, nid)
        row = await lifecycle_tests._fresh(nid)
        print(
            "REVIEW delete",
            cloud,
            case,
            results,
            reply,
            len(faults),
            status,
            bool(row.sync_private_key),
            bool(read_journal(row.provider_metadata).open_read),
        )
        assert len(lifecycle_tests._vm_deletes(cloud, fake)) == 1
        if case == "normal":
            assert results == [(True, False)] and reply == [True] and status == "stopped"
        else:
            assert faults and results[0][0] is None
            assert reply == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
@pytest.mark.parametrize("fault", ["clean", "listed_only", "changed_target", "lag", "missing_identity", "later_page"])
async def test_takeover_listing(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):
    """A settlement takes over an interrupted launch read and reconciles through the listing of the recorded
    deployment. X carries the launch's own labels but no request lookup finds it: only the listing can name it.
    Every listing fault keeps the node (nothing deleted, key kept); an X listed once stays recorded, attributed to no
    request, even when a later listing omits it; the clean control releases."""
    import copy

    fake: Any = lost_cloud(cloud)
    async with lifecycle_tests._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(lifecycle, "start_readiness"))
        nid = await lifecycle_tests._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        lifecycle_tests._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        other = "i-00000000000000777" if cloud == "aws" else "7777"
        if fault != "clean":
            if cloud == "aws":
                fake.instances[other] = {**copy.deepcopy(vm), "InstanceId": other, "ClientToken": "unrelated"}
            else:
                extra = copy.deepcopy(vm)
                extra.name, extra.id = key[1] + "-x", int(other)
                fake.instances[(key[0], extra.name)] = extra
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        dropped = []
        if cloud == "aws":
            paginator = fake.get_paginator
            if fault == "changed_target":
                adapter._aws_config["aws_region"] = "us-east-2"
                client = adapter._client

                def located(service, region=None):
                    assert region == "us-west-1", region  # the recorded Region, never the configured one
                    return client(service, region=region)

                stack.enter_context(patch.object(adapter, "_client", side_effect=located))

            def pages(name):
                def paginate(**kw):
                    if not any(f["Name"] == "tag:bioaf-managed" for f in kw.get("Filters", [])):
                        return paginator(name).paginate(**kw)
                    if fault == "lag":
                        return iter([])
                    if fault == "missing_identity":
                        return iter([{"Reservations": [{"Instances": [{**fake.instances[other], "InstanceId": ""}]}]}])
                    if fault == "later_page" and not dropped:

                        def broken():
                            yield fake.describe_instances(InstanceIds=[other])
                            raise TimeoutError("next page")

                        return broken()
                    if fault == "later_page":
                        return iter([fake.describe_instances(InstanceIds=[str(key)])])  # X omitted from now on
                    return paginator(name).paginate(**kw)

                return SimpleNamespace(paginate=paginate)

            stack.enter_context(patch.object(fake, "get_paginator", side_effect=pages))
        else:
            aggregate = fake.aggregated_list
            if fault == "changed_target":
                adapter._gcp_config["gcp_project_id"] = "other-project"

            def listing(request):
                assert request.project == fake.project, request.project  # the recorded project
                if fault == "lag":
                    return iter([])
                if fault == "missing_identity":
                    anonymous = SimpleNamespace(labels=vm.labels, id=0, name="unnamed", zone=vm.zone)
                    return iter([("zone", SimpleNamespace(instances=[vm, anonymous]))])
                if fault == "later_page" and not dropped:

                    def broken():
                        yield ("zone", SimpleNamespace(instances=[fake.instances[(key[0], key[1] + "-x")]]))
                        raise TimeoutError("next page")

                    return broken()
                if fault == "later_page":
                    return iter([("zone", SimpleNamespace(instances=[vm]))])  # X omitted from now on
                return aggregate(request=request)

            stack.enter_context(patch.object(fake, "aggregated_list", side_effect=listing))
        status = await stop_node(session, comp_bio_user, nid)
        if fault == "later_page":
            dropped.append(True)
            between = read_journal((await lifecycle_tests._fresh(nid)).provider_metadata)
            assert other in between.listed  # kept as its page arrived, though the next page failed
            status = await stop_node(session, comp_bio_user, nid)
        row = await lifecycle_tests._fresh(nid)
        journal = read_journal(row.provider_metadata)
        deletes = lifecycle_tests._vm_deletes(cloud, fake)
        if fault == "clean":
            assert status == "stopped" and not row.sync_private_key and len(deletes) == 1
            assert not journal.listed and not journal.open_read
            return
        assert status == "stop_failed" and row.sync_private_key and not deletes
        if fault in ("listed_only", "changed_target", "later_page"):
            assert other in journal.listed and not any(other in r.named_ids for r in journal.requests)
        else:
            assert journal.open_read  # an incomplete listing leaves the obligation for the next read


# -- Round 37: the reviewer's takeover cases (one decision on all evidence, recorded-ID recovery, unattributed IDs
# through operator removal, the GCP listing's first page off the event loop, malformed carried request keys), kept as
# the review wrote them.


life = lifecycle
nodes = lifecycle_tests


def init_unbound(stack, fake, cloud):
    if cloud == "gcp":
        stack.enter_context(initial_timeout(fake, 4242))
    else:
        orig = fake.run_instances

        def run(**kw):
            x = orig(**kw)
            x["Instances"][0].pop("ClientToken")
            return x

        stack.enter_context(patch.object(fake, "run_instances", side_effect=run))


def make_cloud(cloud):
    return nodes.FakeEc2() if cloud == "aws" else nodes.FakeGce()


def operator_remove(cloud, fake):
    if cloud == "aws":
        fake.terminate_instances(InstanceIds=list(fake.instances))
    else:
        ((zone, name),) = fake.instances
        fake.caller = "operator@example.invalid"
        fake.delete(project=fake.project, zone=zone, instance=name)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fault", ["clean", "send_close"])
async def test_recover_known_id(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):
    """The request recorded its immutable ID and the cloud now verifies it. Interrupt only the closing marker write."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        with contextlib.ExitStack() as s:
            init_unbound(s, fake, cloud)
            s.enter_context(
                patch.object(
                    runner_identity,
                    "current_runner",
                    return_value={"container_id": "first", "container_start": "past", "pid": 674},
                )
            )
            orig = records.set_open_read

            async def close(*a, **kw):
                if fault == "send_close" and kw["token"] is None:
                    raise RuntimeError("marker close failed after reply recorded")
                return await orig(*a, **kw)

            s.enter_context(patch.object(records, "set_open_read", side_effect=close))
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        assert j.requests[0].instance_id and not before.provider_instance_id and j.requests[0].state == "requested"
        assert bool(j.open_read) == (fault == "send_close")
        stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "other"))
        stack.enter_context(fresh_runner())
        stack.enter_context(patch.object(life, "_HELD_READS", set()))
        seen = stack.enter_context(patch.object(adapter, "launch_facts", wraps=adapter.launch_facts))
        await life.advance_launches(adapter, database.async_session_factory)
        row = await nodes._fresh(nid)
        status = await stop_node(session, comp_bio_user, nid)
        with patch.object(life, "_now", return_value=datetime.now(timezone.utc) + timedelta(hours=2)):
            retry = await stop_node(session, comp_bio_user, nid) if status != "stopped" else None
        final = await nodes._fresh(nid)
        print(
            "REVIEW known",
            cloud,
            fault,
            j.requests[0].instance_id,
            j.requests[0].operation,
            row.provider_instance_id,
            seen.await_count,
            status,
            retry,
            bool(final.sync_private_key),
        )
        assert row.provider_instance_id == j.requests[0].instance_id and status == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fault", ["clean", "listed_live", "reread_live"])
async def test_contradictory_removal(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):
    """The first read proves removal but the reconciliation sees that same ID visible again."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        with contextlib.ExitStack() as s:
            init_unbound(s, fake, cloud)
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        assert j.requests[0].instance_id and not before.provider_instance_id
        snapshot = copy.deepcopy(fake.instances)
        operator_remove(cloud, fake)
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        actual = adapter.launch_facts
        listed = adapter.inventory_instances
        seen = []
        pages = []

        async def inv(*a, **kw):
            if fault == "listed_live":
                fake.instances.update(snapshot)
            rows = await listed(*a, **kw)
            pages.extend(i.provider_instance_id for i in rows)
            return rows

        async def fact(*a, **kw):
            if kw.get("inventory") and fault == "reread_live":
                fake.instances.update(snapshot)
            facts = await actual(*a, **kw)
            seen.append([(i.id, i.visible, i.deletion) for i in facts.instances])
            return facts

        stack.enter_context(patch.object(adapter, "launch_facts", side_effect=fact))
        stack.enter_context(patch.object(adapter, "inventory_instances", side_effect=inv))
        status = await stop_node(session, comp_bio_user, nid)
        after = await nodes._fresh(nid)
        print(
            "REVIEW removal",
            cloud,
            fault,
            seen,
            pages,
            status,
            bool(after.sync_private_key),
            bool(released_record(after)),
        )
        # Round 37: a takeover makes one read (the request facts and the listing together), decided once.
        assert len(seen) == 1
        if fault == "clean":
            assert status == "stopped" and not after.sync_private_key
        elif fault == "reread_live" and cloud == "aws":
            # The only read shows the VM running with nothing recording its deletion: it is authorized, and Stop
            # deletes it itself and confirms that before release.
            assert status == "stopped" and len(nodes._vm_deletes(cloud, fake)) == 2  # the operator's, then Stop's
        else:
            assert j.requests[0].instance_id in pages
            assert status == "stop_failed" and after.sync_private_key and not released_record(after)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_inventory_first_page_off_loop(session, seed_platform_config, cloud):
    """The SDK invocation fetching the first page, and not just the next iterator call, must run off the event loop."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter:
        evt = threading.get_ident()
        calls = []
        if cloud == "aws":
            fn = "describe_instances"
            target = {"region": "us-west-1"}
        else:
            fn = "aggregated_list"
            target = {"location": fake.project}
        original = getattr(fake, fn)

        def rpc(*a, **kw):
            calls.append(threading.get_ident() == evt)
            return original(*a, **kw)

        if cloud == "aws":
            # Use botocore's real lazy paginator. The test suite default eagerly evaluates describe_instances.
            from botocore.paginate import Paginator

            paginator = Paginator(
                rpc,
                {"input_token": "NextToken", "output_token": "NextToken", "result_key": "Reservations"},
                SimpleNamespace(),
            )
            fake.get_paginator = lambda _: paginator
        with patch.object(fake, fn, side_effect=rpc):
            await adapter.inventory_instances(target, session_id=1)
        print("REVIEW event loop", cloud, calls)
        assert calls and not any(calls)


@pytest.mark.parametrize("key", ["request", None, [], {}])
def test_carried_request_key(key):
    """Only a null key or a live request key is valid. Malformed entries must return an unreadable marker."""
    import json

    j = SimpleNamespace(requests=[SimpleNamespace(key="request", state="requested")])
    marker = read_marker(json.dumps({"s": "launch", "l": {"pairs": [[key, "abc"]]}}), j)
    assert (marker.carried is not None) == (key is None or key == "request")


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fault", ["clean", "incomplete", "delete_pending"])
async def test_latest_facts_before_binding(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):
    """A launch takeover reads the exact same request twice. Verify the result uses the new evidence."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(life, "start_readiness"))
        with contextlib.ExitStack() as s:
            init_unbound(s, fake, cloud)
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        assert j.requests[0].instance_id and not before.provider_instance_id
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        actual = adapter.launch_facts
        seen = []

        async def fact(*a, **kw):
            if kw.get("inventory"):
                if fault == "incomplete":
                    if cloud == "gcp":
                        fake.get_failures = 2
                    else:
                        fake.hidden.add(j.requests[0].instance_id)
                if fault == "delete_pending":
                    if cloud == "aws":
                        fake.terminate_after_reads = 50
                        fake.terminate_instances(InstanceIds=list(fake.instances))
                    else:
                        ((zone, name),) = fake.instances
                        fake.operations.append(
                            dict(
                                zone=zone,
                                name=name,
                                type="delete",
                                status="RUNNING",
                                error=None,
                                target_id=4242,
                                user=fake.caller,
                                insert_time=datetime.now(timezone.utc).isoformat(),
                                op_name="removing",
                            )
                        )
            facts = await actual(*a, **kw)
            seen.append(
                (
                    facts.complete,
                    list(facts.requests.values()),
                    [(i.id, i.visible, i.deletion) for i in facts.instances],
                )
            )
            return facts

        stack.enter_context(patch.object(adapter, "launch_facts", side_effect=fact))
        ready.reset_mock()
        await life.advance_launches(adapter, database.async_session_factory)
        after = await nodes._fresh(nid)
        aj = read_journal(after.provider_metadata)
        print("REVIEW bind", cloud, fault, seen, after.provider_instance_id, ready.called, aj.deletions)
        assert len(seen) == 1  # round 37: one takeover read, decided once
        if fault == "clean":
            assert after.provider_instance_id == j.requests[0].instance_id
        else:
            if fault == "incomplete":
                assert "unknown" in seen[-1][1]
            else:
                assert j.requests[0].instance_id in aj.deletions
            assert not after.provider_instance_id and not ready.called


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("removed", [False, True])
async def test_listed_id_operator_removal(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    removed,
):
    """Extend test_refusal_with_inventory through external removal and verification by observed ID."""
    from tests.support.work_node_clouds import client_error
    from app.platform.work_node_inventory import proves_released

    fake: Any = (
        nodes.FakeEc2(run_behaviors=[client_error("InstanceLimitExceeded", 400, "RunInstances")])
        if cloud == "aws"
        else nodes.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    )
    async with nodes._cloud(session, cloud, fake) as adapter:
        orig = records.set_open_read

        async def marker(*a, **kw):
            if kw["token"] is None:
                raise RuntimeError("close unavailable")
            return await orig(*a, **kw)

        with patch.object(life, "start_readiness"), patch.object(records, "set_open_read", side_effect=marker):
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if cloud == "aws":
            kw = fake.requests()[0]
            fake._make(kw, kw["ClientToken"], kw["NetworkInterfaces"][0]["SubnetId"])
        else:
            kw = fake.inserts()[0]
            fake._make(kw["zone"], kw["instance"])
        (listed,) = await adapter.inventory_instances()
        assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        row = await nodes._fresh(nid)
        journal = read_journal(row.provider_metadata)
        assert listed.provider_instance_id in journal.listed and not journal.outstanding
        if removed:
            operator_remove(cloud, fake)
        # Independent control through the same real adapter and the same ownership / release check as _removal_proven.
        proof = await adapter.observe_instance(life._removal_binding(row, listed))
        before = len(fake.calls)
        retry = await stop_node(session, comp_bio_user, nid)
        calls = [c[0] for c in fake.calls[before:]]
        final = await nodes._fresh(nid)
        print("REVIEW listed", cloud, removed, proves_released(proof), calls, retry, bool(final.sync_private_key))
        assert proves_released(proof) == removed
        if removed:
            assert retry == "stopped" and not final.sync_private_key and released_record(final)
        else:
            assert retry == "stop_failed" and final.sync_private_key


# -- Round 38: the reviewer's recovery path cases (bound and unbound recovery on the same evidence, the exact ID kept
# only by the fallback marker, a bound takeover with an unknown request or a terminating listing, a listed VM's
# location through a write outage, EC2 inventory deletion before binding), kept as the review wrote them.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("stale", [True, False])
async def test_same_removal_evidence(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    bound,
    stale,
):
    """A takeover sees the same ID reported deleted in direct reads and still visible in inventory."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        if bound:
            nid = await nodes._launched_vm(
                session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
            )
        else:
            with contextlib.ExitStack() as s:
                s.enter_context(patch.object(life, "start_readiness"))
                init_unbound(s, fake, cloud)
                nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            nodes._boot(cloud, fake)
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        assert j.requests[0].instance_id and bool(before.provider_instance_id) == bound
        snapshot = copy.deepcopy(fake.instances)
        operator_remove(cloud, fake)
        await mark(nid, "bound" if bound else "launch")
        stack.enter_context(fresh_runner())
        listed = adapter.inventory_instances
        facts = adapter.launch_facts
        seen = []

        async def inv(*a, **kw):
            # Only the listing returns the pre-termination snapshot. Other API calls confirm removal.
            with patch.object(fake, "instances", snapshot if stale else fake.instances):
                return await listed(*a, **kw)

        async def fact(*a, **kw):
            result = await facts(*a, **kw)
            seen.extend((i.id, i.visible, i.deletion) for i in result.instances)
            return result

        stack.enter_context(patch.object(adapter, "launch_facts", side_effect=fact))
        stack.enter_context(patch.object(adapter, "inventory_instances", side_effect=inv))
        status = await stop_node(session, comp_bio_user, nid)
        after = await nodes._fresh(nid)
        print(
            "REVIEW removal",
            cloud,
            bound,
            stale,
            seen,
            status,
            bool(after.sync_private_key),
            bool(released_record(after)),
        )
        assert (j.requests[0].instance_id, stale, "deleted") in seen
        if stale:
            assert status == "stop_failed" and after.sync_private_key and not released_record(after)
        else:
            assert status == "stopped" and not after.sync_private_key and released_record(after)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fail", ["primary", "both"])
async def test_send_with_fallback_identity(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fail
):
    """The exact VM ID survived in the journal or the carried evidence. Recover it on a fresh process."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        stack.enter_context(patch.object(life, "_HELD_READS", set()))
        with contextlib.ExitStack() as s:
            s.enter_context(
                patch.object(
                    runner_identity,
                    "current_runner",
                    return_value={"container_id": "first", "container_start": "past", "pid": 674},
                )
            )
            orig = records.update_journal
            hits = []

            async def fail_answer(*a, **kw):
                op = kw["change"].__qualname__
                if "_record_answer" in op or (fail == "both" and "_evidence_change" in op):
                    hits.append(op)
                    raise RuntimeError("answer unavailable")
                return await orig(*a, **kw)

            s.enter_context(patch.object(records, "update_journal", side_effect=fail_answer))
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        assert hits and not before.provider_instance_id and j.requests[0].state == "requested"
        expected = str(next(iter(fake.instances)) if cloud == "aws" else next(iter(fake.instances.values())).id)
        if fail == "both":
            marker = read_marker(j.open_read, j)
            assert marker is not None and marker.carried is not None
            assert (
                marker.scope == "send"
                and (j.requests[0].key, expected) in marker.carried[0]
                and not j.requests[0].named_ids
            )
        else:
            assert expected in j.requests[0].named_ids
        stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "other"))
        stack.enter_context(fresh_runner())
        stack.enter_context(patch.object(life, "_HELD_READS", set()))
        seen = stack.enter_context(patch.object(adapter, "launch_facts", wraps=adapter.launch_facts))
        await life.advance_launches(adapter, database.async_session_factory)
        row = await nodes._fresh(nid)
        status = await stop_node(session, comp_bio_user, nid)
        final = await nodes._fresh(nid)
        print(
            "REVIEW send",
            cloud,
            fail,
            j.requests[0].named_ids,
            expected,
            row.provider_instance_id,
            seen.await_count,
            status,
            bool(final.sync_private_key),
        )
        assert row.provider_instance_id == expected and status == "stopped" and not final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cloud,fault",
    [(cloud, fault) for cloud in ("aws", "gcp") for fault in ("clean", "unknown_request")]
    + [("aws", "listing_terminating")],
)
async def test_bound_takeover(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        iid = (await nodes._fresh(nid)).provider_instance_id
        await mark(nid, "bound")
        stack.enter_context(fresh_runner())
        actual = adapter.launch_facts
        items = adapter.inventory_instances
        seen = []
        listing = []

        async def inv(*a, **kw):
            data = copy.deepcopy(fake.instances)
            if fault == "listing_terminating":
                data[iid]["State"]["Name"] = "shutting-down"
            with patch.object(fake, "instances", data):
                vals = await items(*a, **kw)
                listing.extend((r.provider_instance_id, r.state) for r in vals)
                return vals

        async def fact(*a, **kw):
            if fault == "unknown_request":
                if cloud == "gcp":
                    fake.get_failures = 2
                else:
                    fake.hidden.add(iid)
            try:
                facts = await actual(*a, **kw)
                seen.extend(facts.requests.values())
                return facts
            finally:
                if cloud == "gcp":
                    fake.get_failures = 0
                else:
                    fake.hidden.discard(iid)

        stack.enter_context(patch.object(adapter, "launch_facts", side_effect=fact))
        stack.enter_context(patch.object(adapter, "inventory_instances", side_effect=inv))
        status = await stop_node(session, comp_bio_user, nid)
        after = await nodes._fresh(nid)
        journal = read_journal(after.provider_metadata)
        deletes = nodes._vm_deletes(cloud, fake)
        print(
            "REVIEW bound",
            cloud,
            fault,
            seen,
            listing,
            len(deletes),
            status,
            bool(after.sync_private_key),
            bool(journal.open_read),
        )
        if fault == "clean":
            assert status == "stopped" and len(deletes) == 1
        else:
            if fault == "unknown_request":
                assert "unknown" in seen
            else:
                assert (iid, "shutting-down") in listing
            assert status == "stop_failed" and after.sync_private_key and not deletes


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fail", ["none", "primary", "both"])
async def test_location_after_write_outage(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fail
):
    """Extend test_refusal_with_inventory through external removal and verification by observed ID."""
    from tests.support.work_node_clouds import client_error
    from app.platform.work_node_inventory import proves_released

    fake: Any = (
        nodes.FakeEc2(run_behaviors=[client_error("InstanceLimitExceeded", 400, "RunInstances")])
        if cloud == "aws"
        else nodes.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    )
    async with nodes._cloud(session, cloud, fake) as adapter:
        orig = records.set_open_read
        removed = True

        async def marker(*a, **kw):
            if kw["token"] is None:
                raise RuntimeError("close unavailable")
            return await orig(*a, **kw)

        with (
            patch.object(life, "start_readiness"),
            patch.object(records, "set_open_read", side_effect=marker),
            patch.object(
                runner_identity,
                "current_runner",
                return_value={"container_id": "first", "container_start": "past", "pid": 674},
            ),
        ):
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if cloud == "aws":
            kw = fake.requests()[0]
            fake._make(kw, kw["ClientToken"], kw["NetworkInterfaces"][0]["SubnetId"])
        else:
            kw = fake.inserts()[0]
            fake._make(kw["zone"], kw["instance"])
        (listed,) = await adapter.inventory_instances()
        saved = records.update_journal
        failures = []

        async def fail_listing(*a, **kw):
            if "_evidence_change" in kw["change"].__qualname__ and (
                fail == "both" or fail == "primary" and kw.get("expected")
            ):
                failures.append(1)
                raise RuntimeError("evidence store unavailable")
            return await saved(*a, **kw)

        with (
            patch.object(records, "update_journal", side_effect=fail_listing),
            patch.object(life, "_HELD_READS", set()),
            patch.object(
                runner_identity,
                "current_runner",
                return_value={"container_id": "first", "container_start": "past", "pid": 674},
            ),
        ):
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        assert bool(failures) == (fail != "none")
        row = await nodes._fresh(nid)
        journal = read_journal(row.provider_metadata)
        if fail == "both":
            m = read_marker(journal.open_read, journal)
            assert m is not None and m.carried is not None
            assert (None, listed.provider_instance_id) in m.carried[0]
        else:
            assert listed.provider_instance_id in journal.listed
        assert not journal.outstanding
        if removed:
            operator_remove(cloud, fake)
        # Independent control through the same real adapter and the same ownership / release check as _removal_proven.
        proof = await adapter.observe_instance(life._removal_binding(row, listed))
        before = len(fake.calls)
        with (
            fresh_runner(),
            patch.object(service, "_PROCESS_TOKEN", "restarted"),
            patch.object(life, "_HELD_READS", set()),
        ):
            retry = await stop_node(session, comp_bio_user, nid)
        calls = [c[0] for c in fake.calls[before:]]
        final = await nodes._fresh(nid)
        end = read_journal(final.provider_metadata)
        print(
            "REVIEW location",
            cloud,
            fail,
            proves_released(proof),
            calls,
            retry,
            bool(final.sync_private_key),
            end.listed,
            end.located,
            bool(end.open_read),
        )
        assert proves_released(proof) == removed
        if removed:
            assert retry == "stopped" and not final.sync_private_key and released_record(final)
        else:
            assert retry == "stop_failed" and final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("deleting", [False, True])
async def test_inventory_pending_before_binding(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, deleting
):
    """The only evidence of a pending termination is the EC2 inventory page. The other lookups still show running."""
    cloud = "aws"
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(life, "start_readiness"))
        with contextlib.ExitStack() as s:
            init_unbound(s, fake, cloud)
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        iid = next(iter(fake.instances))
        listing = []
        orig = fake.describe_instances

        def describe(*a, **kw):
            results = orig(*a, **kw)
            if any(f["Name"] == "tag:bioaf-managed" for f in kw.get("Filters", [])):
                for res in results["Reservations"]:
                    for vm in res["Instances"]:
                        if deleting:
                            vm["State"] = {"Name": "shutting-down"}
                        listing.append(vm["State"]["Name"])
            return results

        ready.reset_mock()
        with patch.object(fake, "describe_instances", side_effect=describe):
            await life.advance_launches(adapter, database.async_session_factory)
        after = await nodes._fresh(nid)
        j = read_journal(after.provider_metadata)
        print("REVIEW binding", deleting, listing, after.provider_instance_id, ready.called, j.deletions)
        if deleting:
            assert listing == ["shutting-down"]
            assert not after.provider_instance_id and not ready.called and iid in j.deletions
        else:
            assert listing == ["running"] and after.provider_instance_id == iid and ready.called


# -- Round 39: retry evidence (independent review of 5c89d206) ----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("stays_visible", [True, False])
async def test_same_removal_evidence_on_retry(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    bound,
    stays_visible,
):
    """A takeover sees the same ID reported deleted in direct reads and still visible in inventory."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        if bound:
            nid = await nodes._launched_vm(
                session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
            )
        else:
            with contextlib.ExitStack() as s:
                s.enter_context(patch.object(life, "start_readiness"))
                init_unbound(s, fake, cloud)
                nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            nodes._boot(cloud, fake)
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        assert j.requests[0].instance_id and bool(before.provider_instance_id) == bound
        snapshot = copy.deepcopy(fake.instances)
        operator_remove(cloud, fake)
        await mark(nid, "bound" if bound else "launch")
        stack.enter_context(fresh_runner())
        listed = adapter.inventory_instances
        facts = adapter.launch_facts
        stale = True
        seen = []
        listings = []

        async def inv(*a, **kw):
            listings.append(True)
            # Only the listing returns the pre-termination snapshot. Other API calls confirm removal.
            with patch.object(fake, "instances", snapshot if stale else fake.instances):
                return await listed(*a, **kw)

        async def fact(*a, **kw):
            result = await facts(*a, **kw)
            seen.extend((i.id, i.visible, i.deletion) for i in result.instances)
            return result

        stack.enter_context(patch.object(adapter, "launch_facts", side_effect=fact))
        stack.enter_context(patch.object(adapter, "inventory_instances", side_effect=inv))
        status = await stop_node(session, comp_bio_user, nid)
        after = await nodes._fresh(nid)
        assert (j.requests[0].instance_id, True, "deleted") in seen
        assert status == "stop_failed" and after.sync_private_key and not released_record(after)
        stale = stays_visible
        retry = await stop_node(session, comp_bio_user, nid)
        final = await nodes._fresh(nid)
        print(
            "REVIEW retry",
            cloud,
            bound,
            stays_visible,
            seen,
            len(listings),
            bool(read_journal(after.provider_metadata).open_read),
            retry,
            bool(final.sync_private_key),
            bool(released_record(final)),
        )
        if stays_visible:
            assert retry == "stop_failed" and final.sync_private_key and not released_record(final)
        else:
            assert retry == "stopped" and not final.sync_private_key and released_record(final)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["modern", "legacy", "legacy_interrupted"])
async def test_bound_legacy_recovery(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """A healthy VM with a complete binding and a version 1 journal. Interrupt only the bound observation."""
    import json
    from sqlalchemy import text

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        r = j.requests[0]
        if case != "modern":
            req = {"key": r.key, "state": "created"}
            if cloud == "gcp":
                req.update(zone=r.zone, project=fake.project)
            else:
                req.update(region=r.region, client_token=r.idempotency)
            legacy = {"runner": {"process": "gone"}, "requests": [req]}
            async with database.async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata #- '{allocation}', '{launch_journal}', CAST(:j AS jsonb)) WHERE id=:id"
                    ),
                    {"j": json.dumps(legacy), "id": nid},
                )
                await db.commit()
            assert read_journal((await nodes._fresh(nid)).provider_metadata).version == 1
        if case != "legacy":
            await mark(nid, "bound")
            stack.enter_context(fresh_runner())
        actual = adapter.launch_facts
        seen = []

        async def fact(*a, **kw):
            facts = await actual(*a, **kw)
            seen.append((a[0][0].sent_at, list(facts.requests.values()), [(i.id, i.tied) for i in facts.instances]))
            return facts

        stack.enter_context(patch.object(adapter, "launch_facts", side_effect=fact))
        status = await stop_node(session, comp_bio_user, nid)
        retry = await stop_node(session, comp_bio_user, nid) if status == "stop_failed" else None
        row = await nodes._fresh(nid)
        print("REVIEW legacy", cloud, case, before.created_at, seen, status, retry, bool(row.sync_private_key))
        assert status == "stopped" and not row.sync_private_key and len(nodes._vm_deletes(cloud, fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("shape", ["located", "strings", "missing_zone"])
async def test_old_listed_recovery(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, shape
):
    """Extend test_refusal_with_inventory through external removal and verification by observed ID."""
    from tests.support.work_node_clouds import client_error
    from app.platform.work_node_inventory import proves_released

    fake: Any = (
        nodes.FakeEc2(run_behaviors=[client_error("InstanceLimitExceeded", 400, "RunInstances")])
        if cloud == "aws"
        else nodes.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    )
    async with nodes._cloud(session, cloud, fake) as adapter:
        orig = records.set_open_read

        async def marker(*a, **kw):
            if kw["token"] is None:
                raise RuntimeError("close unavailable")
            return await orig(*a, **kw)

        with (
            patch.object(life, "start_readiness"),
            patch.object(records, "set_open_read", side_effect=marker),
            patch.object(
                runner_identity,
                "current_runner",
                return_value={"container_id": "first", "container_start": "past", "pid": 674},
            ),
        ):
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if cloud == "aws":
            kw = fake.requests()[0]
            fake._make(kw, kw["ClientToken"], kw["NetworkInterfaces"][0]["SubnetId"])
        else:
            kw = fake.inserts()[0]
            fake._make(kw["zone"], kw["instance"])
        (listed,) = await adapter.inventory_instances()
        from sqlalchemy import text
        import json

        # The first inventory is missing its zone. Restore the full record before the next Stop.
        partial = copy.deepcopy(fake.instances)
        if shape == "missing_zone":
            if cloud == "aws":
                next(iter(partial.values()))["Placement"].pop("AvailabilityZone")
            else:
                next(iter(partial.values())).zone = ""
        with patch.object(fake, "instances", partial):
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        row = await nodes._fresh(nid)
        journal = read_journal(row.provider_metadata)
        assert listed.provider_instance_id in journal.listed
        assert (listed.provider_instance_id in journal.located) == (shape != "missing_zone")
        if shape == "strings":
            prior = [listed.provider_instance_id]
            async with database.async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata,'{launch_journal,listed}',CAST(:j AS jsonb)) WHERE id=:id"
                    ),
                    {"j": json.dumps(prior), "id": nid},
                )
                await db.commit()
        first = len(fake.calls)
        assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        row = await nodes._fresh(nid)
        after = read_journal(row.provider_metadata)
        checks = [c[0] for c in fake.calls[first:]]
        operator_remove(cloud, fake)
        proof = await adapter.observe_instance(life._removal_binding(row, listed))
        assert proves_released(proof)
        retry = await stop_node(session, comp_bio_user, nid)
        final = await nodes._fresh(nid)
        print("REVIEW old", cloud, shape, checks, after.listed, after.located, retry, bool(final.sync_private_key))
        assert retry == "stopped" and released_record(final) and not final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws"])
@pytest.mark.parametrize("fail", ["primary", "both"])
async def test_first_read_includes_recovered_ids(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fail
):
    """When token discovery lags but DescribeInstances by ID succeeds, a takeover must read the saved ID."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        stack.enter_context(patch.object(life, "_HELD_READS", set()))
        with contextlib.ExitStack() as s:
            s.enter_context(
                patch.object(
                    runner_identity,
                    "current_runner",
                    return_value={"container_id": "first", "container_start": "past", "pid": 674},
                )
            )
            orig = records.update_journal
            hits = []

            async def fail_answer(*a, **kw):
                op = kw["change"].__qualname__
                if "_record_answer" in op or (fail == "both" and "_evidence_change" in op):
                    hits.append(op)
                    raise RuntimeError("answer unavailable")
                return await orig(*a, **kw)

            s.enter_context(patch.object(records, "update_journal", side_effect=fail_answer))
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        before = await nodes._fresh(nid)
        j = read_journal(before.provider_metadata)
        assert hits and not before.provider_instance_id and j.requests[0].state == "requested"
        expected = str(next(iter(fake.instances)) if cloud == "aws" else next(iter(fake.instances.values())).id)
        if fail == "both":
            marker = read_marker(j.open_read, j)
            assert marker is not None and marker.carried is not None
            assert (
                marker.scope == "send"
                and (j.requests[0].key, expected) in marker.carried[0]
                and not j.requests[0].named_ids
            )
        else:
            assert expected in j.requests[0].named_ids
        stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "other"))
        stack.enter_context(fresh_runner())
        stack.enter_context(patch.object(life, "_HELD_READS", set()))

        # No instance returned from EC2's client-token search. The ID-specific query is authoritative.
        operator_remove(cloud, fake)
        describe = fake.describe_instances
        queries = []

        def byid(*a, **kw):
            if any(f["Name"] == "client-token" for f in kw.get("Filters", [])):
                return {"Reservations": []}
            queries.extend(kw.get("InstanceIds", []))
            return describe(*a, **kw)

        stack.enter_context(patch.object(fake, "describe_instances", side_effect=byid))
        first = await stop_node(session, comp_bio_user, nid)
        calls = queries[:]
        retry = await stop_node(session, comp_bio_user, nid) if first != "stopped" else None
        final = await nodes._fresh(nid)
        print("REVIEW recovered", fail, calls, queries, first, retry, bool(final.sync_private_key))
        assert expected in calls and first == "stopped" and not final.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_unlocated_listed_without_open_read(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """An earlier release kept a refused launch's listed VM as a plain ID and no read is open: nothing is outstanding
    and nothing was inherited, so only the missing location makes the next Stop list the deployment. After an operator
    removes the VM, a Stop proves it gone exactly where the listing placed it."""
    import json

    from sqlalchemy import text

    from tests.support.work_node_clouds import client_error

    fake: Any = (
        nodes.FakeEc2(run_behaviors=[client_error("InstanceLimitExceeded", 400, "RunInstances")])
        if cloud == "aws"
        else nodes.FakeGce(zone_behaviors={"us-central1-b": "quota"})
    )
    async with nodes._cloud(session, cloud, fake) as adapter:
        with patch.object(life, "start_readiness"):
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        if cloud == "aws":
            kw = fake.requests()[0]
            fake._make(kw, kw["ClientToken"], kw["NetworkInterfaces"][0]["SubnetId"])
        else:
            kw = fake.inserts()[0]
            fake._make(kw["zone"], kw["instance"])
        (listed,) = await adapter.inventory_instances()
        iid = str(listed.provider_instance_id)
        async with database.async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata #- "
                    "'{launch_journal,open_read}', '{launch_journal,listed}', CAST(:j AS jsonb)) WHERE id = :id"
                ),
                {"j": json.dumps([iid]), "id": nid},
            )
            await db.commit()
        journal = read_journal((await nodes._fresh(nid)).provider_metadata)
        assert journal.listed == (iid,) and not journal.located and not journal.open_read and not journal.outstanding
        first = len(fake.calls)
        assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        listing = "describe_instances" if cloud == "aws" else "aggregated_list"
        assert listing in [c[0] for c in fake.calls[first:]]
        row = await nodes._fresh(nid)
        assert iid in read_journal(row.provider_metadata).located and row.sync_private_key
        operator_remove(cloud, fake)
        assert await stop_node(session, comp_bio_user, nid) == "stopped"
        final = await nodes._fresh(nid)
        assert released_record(final) and not final.sync_private_key


# -- Round 40: Stop next to ordinary observations (independent review of eed0d7a6) ----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("when", ["control", "before_claim", "after_claim"])
async def test_stop_next_to_normal_read(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """One Stop caller only. Let an in-flight read of the SAME target finish just after selection or claim."""
    from app.exceptions import ConflictError
    from app.platform.work_node_inventory import binding_of

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        before = await nodes._fresh(nid)
        observed = asyncio.Event()
        resume = asyncio.Event()
        original = adapter.observe_instance

        async def held(*a, **kw):
            answer = await original(*a, **kw)
            observed.set()
            await asyncio.wait_for(resume.wait(), 10)
            return answer

        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=held))
        reader = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
        await asyncio.wait_for(observed.wait(), 10)

        async def finish():
            resume.set()
            result = await asyncio.wait_for(reader, 10)
            assert result.identity_matches and result.state == "running" and not result.evidence_added
            now = await nodes._fresh(nid)
            assert not read_journal(now.provider_metadata).open_read
            assert records.binding_doc(binding_of(now)) == records.binding_doc(binding_of(before))

        claim = service.WorkNodeService._claim_stop

        async def overlap(db, node):
            if when != "control":
                assert read_journal(node.provider_metadata).open_read
            if when == "before_claim":
                await finish()
            prior = await claim(db, node)
            if when == "after_claim":
                await finish()
            return prior

        stack.enter_context(patch.object(service.WorkNodeService, "_claim_stop", side_effect=overlap))
        if when == "control":
            await finish()
        try:
            outcome = await stop_node(session, comp_bio_user, nid)
        except ConflictError as e:
            outcome = "409 " + str(e)
        finally:
            resume.set()
        row = await nodes._fresh(nid)
        print(
            "REVIEW read-stop",
            cloud,
            when,
            outcome,
            row.status,
            row.stop_failure,
            row.stop_attempts,
            bool(row.stop_claimed_at),
            len(nodes._vm_deletes(cloud, fake)),
        )
        assert outcome == "stopped" and not row.sync_private_key and len(nodes._vm_deletes(cloud, fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("interrupted", [True, False])
async def test_recover_completed_deletion(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    interrupted,
):
    """Stop issued its deletion, its confirmation missed the result. A subsequent confirmation started and the worker died."""
    from app.services import work_node_stop as stop

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        with patch.object(stop, "_confirm_gone", return_value=None):
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        before = await nodes._fresh(nid)
        assert (before.provider_metadata or {})["stop"]["delete"] == "accepted" and before.stop_attempts == 1
        if interrupted:
            await mark(nid, "bound")
        stack.enter_context(fresh_runner())
        original = adapter.observe_instance
        seen = []

        async def observe(*a, **kw):
            from app.platform.work_node_inventory import proves_released

            result = await original(*a, **kw)
            seen.append((result.state, proves_released(result)))
            return result

        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=observe))
        outcome = await stop_node(session, comp_bio_user, nid)
        row = await nodes._fresh(nid)
        again = await stop_node(session, comp_bio_user, nid) if outcome != "stopped" else None
        print(
            "REVIEW accepted",
            cloud,
            interrupted,
            outcome,
            row.status,
            row.stop_failure,
            row.stop_attempts,
            bool(read_journal(row.provider_metadata).open_read),
            seen,
            again,
        )
        assert (
            seen
            and seen[0][1]
            and outcome == "stopped"
            and released_record(row)
            and not row.sync_private_key
            and len(nodes._vm_deletes(cloud, fake)) == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("interrupt", ["before_confirm", "inside_confirm", "inside_confirm_third"])
async def test_crash_after_delete(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    interrupt,
):
    """Crash before the confirming read vs while that read holds its actual persisted marker. Resume within the original budget."""
    from app.services import work_node_stop as stop
    from sqlalchemy import text
    from app.platform.work_node_inventory import proves_released

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        prior = 2 if interrupt == "inside_confirm_third" else 0
        if prior:
            async with database.async_session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE compute_sessions SET status='stop_failed',stop_attempts=2,stop_failure='save_failed' WHERE id=:i"
                    ),
                    dict(i=nid),
                )
                await db.commit()
        original = adapter.observe_instance
        close = life._DurableRead._close

        async def crash_in_confirm(*a, **kw):
            if nodes._vm_deletes(cloud, fake):
                raise asyncio.CancelledError()
            return await original(*a, **kw)

        async def close_except_crash(self, **kw):
            if nodes._vm_deletes(cloud, fake) and not kw["finished"]:
                return life.ReadResult()  # process death, could not close
            return await close(self, **kw)

        with contextlib.ExitStack() as first:
            first.enter_context(
                patch.object(
                    runner_identity,
                    "current_runner",
                    return_value={"container_id": "first", "container_start": "past", "pid": 674},
                )
            )
            first.enter_context(patch.object(life, "_HELD_READS", set()))
            if interrupt == "before_confirm":
                first.enter_context(patch.object(stop, "_confirm_gone", side_effect=asyncio.CancelledError))
            else:
                first.enter_context(patch.object(adapter, "observe_instance", side_effect=crash_in_confirm))
                first.enter_context(patch.object(life._DurableRead, "_close", close_except_crash))
            with pytest.raises(asyncio.CancelledError):
                await stop_node(session, comp_bio_user, nid)
        before = await nodes._fresh(nid)
        state = (before.provider_metadata or {})["stop"]
        assert (
            before.status == "stopping"
            and before.stop_attempts == prior
            and state["delete"] == "accepted"
            and state["save"]["vm"] == before.provider_instance_id
        )
        assert bool(read_journal(before.provider_metadata).open_read) == (interrupt != "before_confirm")
        async with database.async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET stop_claimed_at=now()-interval '16 minutes', provider_metadata=jsonb_set(provider_metadata,'{stop,attempt,started_at}',to_jsonb(now()-interval '16 minutes')) WHERE id=:i"
                ),
                dict(i=nid),
            )
            await db.commit()
        stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "other"))
        stack.enter_context(fresh_runner())
        seen = []

        async def observations(*a, **kw):
            answer = await original(*a, **kw)
            seen.append((answer.state, proves_released(answer)))
            return answer

        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=observations))
        outcome = await stop_node(session, comp_bio_user, nid)
        row = await nodes._fresh(nid)
        retry = await stop_node(session, comp_bio_user, nid) if outcome != "stopped" else None
        print(
            "REVIEW real crash",
            cloud,
            interrupt,
            outcome,
            row.stop_failure,
            row.stop_attempts,
            bool(read_journal(row.provider_metadata).open_read),
            seen,
            retry,
        )
        assert (
            seen
            and seen[0][1]
            and outcome == "stopped"
            and released_record(row)
            and not row.sync_private_key
            and len(nodes._vm_deletes(cloud, fake)) == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("change", ["other_stop", "different_vm"])
async def test_keep_actual_conflicts(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    change,
):
    """A marker closes but the target changed as well or another Stop got there first. Never retry blindly."""
    from app.exceptions import ConflictError
    from app.platform.work_node_inventory import binding_of

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        before = await nodes._fresh(nid)
        observed = asyncio.Event()
        resume = asyncio.Event()
        observe = adapter.observe_instance

        async def held(*a, **kw):
            answer = await observe(*a, **kw)
            observed.set()
            await asyncio.wait_for(resume.wait(), 10)
            return answer

        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=held))
        reader = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
        await asyncio.wait_for(observed.wait(), 10)
        claim = service.WorkNodeService._claim_stop

        async def overlap(db, node):
            if not resume.is_set():
                assert read_journal(node.provider_metadata).open_read
                resume.set()
                assert (await asyncio.wait_for(reader, 10)).identity_matches
                if change == "other_stop":
                    async with database.async_session_factory() as other:
                        assert await claim(other, await nodes._fresh(nid))
                else:
                    await nodes._replace_bound_vm(cloud, fake, nid)
            return await claim(db, node)

        stack.enter_context(patch.object(service.WorkNodeService, "_claim_stop", side_effect=overlap))
        with pytest.raises(ConflictError):
            await stop_node(session, comp_bio_user, nid)
        row = await nodes._fresh(nid)
        print(
            "REVIEW negative control", cloud, change, row.status, row.stop_attempts, len(nodes._vm_deletes(cloud, fake))
        )
        assert row.sync_private_key and not row.stop_attempts and not nodes._vm_deletes(cloud, fake)
        if change == "other_stop":
            assert row.status == "stopping" and row.stop_claimed_at
        else:
            assert row.provider_instance_id != before.provider_instance_id and not row.stop_claimed_at


# -- Round 41: binding handoff and report ownership (independent review of the round 40 state) ---------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("when", ["control", "before_claim", "after_claim", "at_release", "before_observe"])
async def test_stop_final_read_handoff(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """One Stop caller only. Let an in-flight read of the SAME target finish just after selection or claim."""
    from app.exceptions import ConflictError
    from app.platform.work_node_inventory import binding_of

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        before = await nodes._fresh(nid)
        observed = asyncio.Event()
        resume = asyncio.Event()
        original = adapter.observe_instance

        async def held(*a, **kw):
            answer = await original(*a, **kw)
            observed.set()
            await asyncio.wait_for(resume.wait(), 10)
            return answer

        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=held))
        reader = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
        await asyncio.wait_for(observed.wait(), 10)

        async def finish():
            resume.set()
            result = await asyncio.wait_for(reader, 10)
            assert result.identity_matches and result.state == "running" and not result.evidence_added
            now = await nodes._fresh(nid)
            assert not read_journal(now.provider_metadata).open_read
            assert records.binding_doc(binding_of(now)) == records.binding_doc(binding_of(before))

        claim = service.WorkNodeService._claim_stop

        async def overlap(db, node):
            if when != "control":
                assert read_journal(node.provider_metadata).open_read
            if when == "before_claim":
                await finish()
            prior = await claim(db, node)
            if when == "after_claim":
                await finish()
            return prior

        stack.enter_context(patch.object(service.WorkNodeService, "_claim_stop", side_effect=overlap))
        from app.services import work_node_stop as stop

        release = stop.release

        async def on_release(*a, **kw):
            await finish()
            return await release(*a, **kw)

        observe = life.observe_bound

        async def on_observe(*a, **kw):
            if not resume.is_set():
                await finish()
            return await observe(*a, **kw)

        if when == "at_release":
            stack.enter_context(patch.object(stop, "release", side_effect=on_release))
        if when == "before_observe":
            stack.enter_context(patch.object(life, "observe_bound", side_effect=on_observe))
        if when == "control":
            await finish()
        try:
            outcome = await stop_node(session, comp_bio_user, nid)
        except ConflictError as e:
            outcome = "409 " + str(e)
        finally:
            resume.set()
        row = await nodes._fresh(nid)
        print(
            "REVIEW read-stop",
            cloud,
            when,
            outcome,
            row.status,
            row.stop_failure,
            row.stop_attempts,
            bool(row.stop_claimed_at),
            len(nodes._vm_deletes(cloud, fake)),
        )
        assert outcome == "stopped" and not row.sync_private_key and len(nodes._vm_deletes(cloud, fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "when",
    [
        "clean",
        "marker",
        "closed_before_claim",
        "closed_after_claim",
        "other_org",
        "other_type",
        "later_claim",
        "later_policy",
    ],
)
async def test_report_handoff(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """A healthy node reports. Complete a concurrent read at the selected barrier, or change row ownership while the SSH reply is outstanding."""
    from sqlalchemy import text
    from app.models.organization import Organization
    from app.adapters.work_nodes.node_ssh import NodeReport
    from app.services import work_node_contact as contact, work_node_reports as reports
    from app.platform.work_node_inventory import binding_of

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        with patch.object(life, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        assert await life.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        before = await nodes._fresh(nid)
        dbf = database.async_session_factory

        async def write(sql, **kw):
            async with dbf() as s:
                await s.execute(text("UPDATE compute_sessions SET " + sql + " WHERE id=:i"), {"i": nid, **kw})
                await s.commit()

        if when.startswith("closed_"):
            original = adapter.observe_instance
            gate, go = asyncio.Event(), asyncio.Event()

            async def pause(*a, **kw):
                answer = await original(*a, **kw)
                gate.set()
                await asyncio.wait_for(go.wait(), 10)
                return answer

            stack.enter_context(patch.object(adapter, "observe_instance", side_effect=pause))
            reader = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
            await asyncio.wait_for(gate.wait(), 10)

            async def finish():
                go.set()
                assert (await asyncio.wait_for(reader, 10)).identity_matches
                assert records.binding_doc(binding_of(await nodes._fresh(nid))) == records.binding_doc(
                    binding_of(before)
                )

        if when == "marker":
            await mark(nid, "bound")
            stack.enter_context(fresh_runner())
        now = datetime.now(timezone.utc) - (timedelta(minutes=6) if when == "later_claim" else timedelta(0))
        target = next(t for t in await reports._candidates(dbf, now) if t.id == nid)
        if when == "closed_before_claim":
            await finish()
        if when == "closed_after_claim":
            old = reports._claim

            async def claim(*a, **kw):
                got = await old(*a, **kw)
                await finish()
                return got

            stack.enter_context(patch.object(reports, "_claim", side_effect=claim))
        calls = []

        async def reply(*a, **kw):
            calls.append(True)
            if when == "other_org":
                async with dbf() as db:
                    org = Organization(name="Review org")
                    db.add(org)
                    await db.flush()
                    await db.execute(
                        text("UPDATE compute_sessions SET organization_id=:org WHERE id=:id"), dict(org=org.id, id=nid)
                    )
                    await db.commit()
            if when == "other_type":
                await write("session_type='jupyter'")
            if when == "later_claim":
                with patch.object(
                    contact, "read_node_report", return_value=NodeReport(ssh_policy_status="failed_closed")
                ):
                    await reports._report_one(dbf, adapter, target, now + timedelta(minutes=6), 15, set())
                assert ((await nodes._fresh(nid)).provider_metadata or {})["ssh_policy_status"] == "failed_closed"
            if when == "later_policy":
                async with dbf() as db:
                    assert await service.WorkNodeService.record_heartbeat(
                        db, nid, before.heartbeat_token, ssh_policy_status="failed_closed"
                    )
                    await db.commit()
                assert ((await nodes._fresh(nid)).provider_metadata or {})["ssh_policy_status"] == "failed_closed"
            return NodeReport(ssh_policy_status="applied")

        stack.enter_context(patch.object(contact, "read_node_report", side_effect=reply))
        await reports._report_one(dbf, adapter, target, now, 15, set())
        row = await nodes._fresh(nid)
        policy = row.provider_metadata.get("ssh_policy_status")
        print(
            "REVIEW report",
            cloud,
            when,
            len(calls),
            row.report_failure,
            policy,
            row.heartbeat_at != before.heartbeat_at,
            row.report_attempted_at is not None,
        )
        if when in ("other_org", "other_type"):
            assert (
                calls
                and row.heartbeat_at == before.heartbeat_at
                and policy == before.provider_metadata.get("ssh_policy_status")
            )
        elif when in ("later_claim", "later_policy"):
            assert calls and policy == "failed_closed"
        else:
            assert calls and policy == "applied" and row.heartbeat_at != before.heartbeat_at and not row.report_failure


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("timing", ["control", "after_stop", "stop_in_between"])
async def test_token_receipt_uses_current_row(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    timing,
):
    """An authenticated legacy heartbeat wins or loses to Stop. A heartbeat validated before Stop may finish only while still eligible."""
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake):
        with patch.object(life, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        assert await life.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        start = await nodes._fresh(nid)
        from sqlalchemy import text

        async def heartbeat(db):
            accepted = await service.WorkNodeService.record_heartbeat(
                db, nid, start.heartbeat_token, ssh_policy_status="applied"
            )
            await db.commit()
            return accepted

        async with database.async_session_factory() as db:
            if timing == "stop_in_between":
                # Pause Stop only after it has flushed 'stopped' and before it commits. A valid token heartbeat
                # previously allowed during 'stopping' must recheck once PostgreSQL wakes it on the committed row.
                pid = await db.scalar(text("SELECT pg_backend_pid()"))
                audit = service.log_action
                receipt = []

                async def race(stop_db, *a, **kw):
                    if kw.get("action") == "stop":
                        receipt.append(asyncio.create_task(heartbeat(db)))
                        async with asyncio.timeout(12):
                            while not receipt[0].done() and not await stop_db.scalar(
                                text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), dict(pid=pid)
                            ):
                                await asyncio.sleep(0.01)
                    return await audit(stop_db, *a, **kw)

                with patch.object(service, "log_action", side_effect=race):
                    assert await stop_node(session, comp_bio_user, nid) == "stopped"
                accepted = await asyncio.wait_for(receipt[0], 12)
            else:
                if timing == "after_stop":
                    assert await stop_node(session, comp_bio_user, nid) == "stopped"
                accepted = await heartbeat(db)
        row = await nodes._fresh(nid)
        print(
            "REVIEW token",
            cloud,
            timing,
            accepted,
            row.status,
            row.provider_metadata.get("ssh_policy_status"),
            row.heartbeat_at is not None,
        )
        if timing == "control":
            assert accepted and row.heartbeat_at and row.provider_metadata.get("ssh_policy_status") == "applied"
        else:
            assert (
                row.status == "stopped"
                and not accepted
                and row.heartbeat_at == start.heartbeat_at
                and row.provider_metadata.get("ssh_policy_status") == start.provider_metadata.get("ssh_policy_status")
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("interrupted", [True, False])
async def test_unconfirmed_poll_returns_current_binding(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    interrupted,
):
    """The confirming polls cannot prove removal. Check that the original operation is still reconciled, including after takeover."""
    from app.platform.work_node_inventory import binding_of
    from tests.support.work_node_clouds import FakeGceOperation

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        with contextlib.ExitStack() as first:
            if cloud == "aws":
                first.enter_context(patch.object(fake, "terminate_error", TimeoutError("reply lost")))
            else:

                def unanswered_delete(project, zone, instance):
                    fake.calls.append(("delete", dict(project=project, zone=zone, instance=instance)))
                    op = FakeGceOperation(fake, zone, instance, "running")
                    op.name = "operation-first-attempt"
                    fake.operations.append(
                        dict(
                            zone=zone,
                            name=instance,
                            type="delete",
                            status="RUNNING",
                            error=None,
                            target_id=fake.instances[(zone, instance)].id,
                            user=fake.caller,
                            insert_time=datetime.now(timezone.utc).isoformat(),
                            op_name=op.name,
                        )
                    )
                    return op

                first.enter_context(patch.object(fake, "delete", side_effect=unanswered_delete))
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        first_row = await nodes._fresh(nid)
        state = (first_row.provider_metadata or {})["stop"]
        assert state["delete"] == "sent" and state["save"]["vm"] == first_row.provider_instance_id
        if cloud == "gcp":
            fake.operations[-1].update(status="DONE", error="PERMISSION_DENIED")
        correct = await adapter.settle_deletion(binding_of(first_row), operation=state.get("delete_operation"))
        assert correct == ("refused" if cloud == "gcp" else "unknown")
        if interrupted:
            await mark(nid, "bound")
        stack.enter_context(fresh_runner())
        observed = []
        original = life.observe_bound

        async def see(*a, **kw):
            answer = await original(*a, **kw)
            observed.append((answer.state, answer.failure_reason))
            return answer

        stack.enter_context(patch.object(life, "observe_bound", side_effect=see))
        query = stack.enter_context(patch.object(adapter, "settle_deletion", wraps=adapter.settle_deletion))
        result = await stop_node(session, comp_bio_user, nid)
        final = await nodes._fresh(nid)
        print(
            "REVIEW exhausted polls",
            cloud,
            interrupted,
            result,
            final.stop_failure,
            len(observed),
            observed[-1],
            query.await_count,
            len(nodes._vm_deletes(cloud, fake)),
        )
        assert query.await_count == 1
        if cloud == "aws":
            assert (
                result == "stop_failed"
                and final.stop_failure == "delete_unconfirmed"
                and len(nodes._vm_deletes(cloud, fake)) == 1
            )
        else:
            assert result == "stopped" and released_record(final) and len(nodes._vm_deletes(cloud, fake)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_older_report_failure_after_newer_report(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """An older report round whose claim a newer round replaced fails late: the newer round's successful report stands
    (no ``report_failure``), because a round's completion requires its own report claim."""
    from app.adapters.work_nodes.node_ssh import NodeReport
    from app.services import work_node_contact as contact, work_node_reports as reports

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter:
        with patch.object(life, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        assert await life.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        dbf = database.async_session_factory
        older = datetime.now(timezone.utc) - timedelta(minutes=6)
        target = next(t for t in await reports._candidates(dbf, older) if t.id == nid)

        async def reply(*a, **kw):
            with patch.object(contact, "read_node_report", return_value=NodeReport(ssh_policy_status="applied")):
                await reports._report_one(dbf, adapter, target, older + timedelta(minutes=6), 15, set())
            fresh = await nodes._fresh(nid)
            assert fresh.heartbeat_at and not fresh.report_failure
            raise ConnectionError("the older round's reply failed")

        with patch.object(contact, "read_node_report", side_effect=reply):
            await reports._report_one(dbf, adapter, target, older, 15, set())
        row = await nodes._fresh(nid)
        assert not row.report_failure and row.heartbeat_at


# -- Round 42: observation ownership (independent review of facf7abb) --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("mode", ["clean", "fail_one", "fail_all"])
async def test_confirmation_progress_after_takeover(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, mode
):
    """An interrupted confirmation. First inventory fails once, or always, or succeeds. A later poll must still reach the provider."""
    from app.services import work_node_stop as stop

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        with patch.object(stop, "_confirm_gone", return_value=None):
            assert await stop_node(session, comp_bio_user, nid) == "stop_failed"
        before = await nodes._fresh(nid)
        assert (before.provider_metadata or {})["stop"]["delete"] == "accepted" and before.stop_attempts == 1
        await mark(nid, "bound")
        stack.enter_context(fresh_runner())
        inventory = []
        method = "describe_instances" if cloud == "aws" else "aggregated_list"
        orig = getattr(fake, method)

        def listing(*args, **kw):
            if cloud == "gcp" or any(f["Name"] == "tag:bioaf-managed" for f in kw.get("Filters", [])):
                inventory.append(True)
                if mode == "fail_all" or (mode == "fail_one" and len(inventory) == 1):
                    raise TimeoutError("inventory temporarily unavailable")
            return orig(*args, **kw)

        stack.enter_context(patch.object(fake, method, side_effect=listing))
        observe = life.observe_bound
        answers = []

        async def check(*a, **kw):
            o = await observe(*a, **kw)
            answers.append((o.state, o.failure_reason, bool(o.evidence_journal)))
            return o

        stack.enter_context(patch.object(life, "observe_bound", side_effect=check))
        outcome = await stop_node(session, comp_bio_user, nid)
        after = await nodes._fresh(nid)
        count = len(inventory)
        captured = answers[:]
        retry = await stop_node(session, comp_bio_user, nid) if mode == "fail_one" and outcome != "stopped" else None
        print(
            "REVIEW polls",
            cloud,
            mode,
            outcome,
            after.stop_failure,
            after.stop_attempts,
            count,
            captured[:2],
            len(captured),
            retry,
        )
        assert count and len(nodes._vm_deletes(cloud, fake)) == 1
        if mode == "fail_all":
            assert outcome == "stop_failed" and after.sync_private_key and not released_record(after)
        else:
            assert outcome == "stopped" and released_record(after) and not after.sync_private_key
            if mode == "fail_one":
                assert count >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("next_writer", ["none", "token", "report"])
async def test_delayed_token_write(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    next_writer,
):
    """A valid token heartbeat reaches its write, then a newer authenticated receipt commits first."""
    from app.services import work_node_contact as contact, work_node_reports as reports
    from app.adapters.work_nodes.node_ssh import NodeReport

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter:
        with patch.object(life, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        assert await life.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        start = await nodes._fresh(nid)
        dbf = database.async_session_factory

        async def token(db, policy):
            ok = await service.WorkNodeService.record_heartbeat(
                db, nid, start.heartbeat_token, ssh_policy_status=policy
            )
            await db.commit()
            return ok

        async with dbf() as db:
            waiting, go = asyncio.Event(), asyncio.Event()
            execute = db.execute

            async def delay(stmt, *args, **kw):
                if str(stmt).lstrip().upper().startswith("UPDATE"):
                    waiting.set()
                    await asyncio.wait_for(go.wait(), 15)
                return await execute(stmt, *args, **kw)

            with patch.object(db, "execute", side_effect=delay):
                first = asyncio.create_task(token(db, "applied"))
                await asyncio.wait_for(waiting.wait(), 10)
                try:
                    if next_writer == "token":
                        async with dbf() as other:
                            assert await token(other, "failed_closed")
                    if next_writer == "report":
                        now = datetime.now(timezone.utc)
                        target = next(t for t in await reports._candidates(dbf, now) if t.id == nid)
                        with patch.object(
                            contact, "read_node_report", return_value=NodeReport(ssh_policy_status="failed_closed")
                        ) as ssh:
                            await reports._report_one(dbf, adapter, target, now, 15, set())
                            ssh.assert_awaited_once()
                    newer = await nodes._fresh(nid)
                    if next_writer != "none":
                        assert (
                            newer.heartbeat_at
                            and (newer.provider_metadata or {})["ssh_policy_status"] == "failed_closed"
                        )
                finally:
                    go.set()
                    accepted = await first
        final = await nodes._fresh(nid)
        policy = final.provider_metadata.get("ssh_policy_status")
        print("REVIEW receipt", cloud, next_writer, accepted, final.heartbeat_at == newer.heartbeat_at, policy)
        if next_writer == "none":
            assert accepted and final.heartbeat_at and policy == "applied"
        else:
            assert final.heartbeat_at == newer.heartbeat_at and policy == "failed_closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("when", ["clean", "finishes_after_claim", "still_reading"])
async def test_stop_while_unbound_discovery_finishes(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """An unbound launch with its immutable ID saved. Discovery verifies it. Stop claims it first, then discovery closes its own read and its bind loses as intended."""
    from app.platform.work_node_inventory import binding_of

    dbf = database.async_session_factory
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        with contextlib.ExitStack() as sending:
            init_unbound(sending, fake, cloud)
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        initial = await nodes._fresh(nid)
        journal = read_journal(initial.provider_metadata)
        assert not initial.provider_instance_id and journal.requests[0].named_ids
        if when != "clean":
            now = life._now()
            assert await life._claim_discovery_round(dbf, initial, journal, now)
            before = await nodes._fresh(nid)
            observed, resume = asyncio.Event(), asyncio.Event()
            orig = adapter.observe_instance

            async def held(*a, **kw):
                answer = await orig(*a, **kw)
                if not observed.is_set():
                    assert answer.identity_matches
                    observed.set()
                    await asyncio.wait_for(resume.wait(), 15)
                return answer

            stack.enter_context(patch.object(adapter, "observe_instance", side_effect=held))
            worker = asyncio.create_task(life._run_round(adapter, dbf, initial, journal, now))
            await asyncio.wait_for(observed.wait(), 10)
            claim = service.WorkNodeService._claim_stop

            async def overlap(db, node):
                assert read_journal(node.provider_metadata).open_read
                prior = await claim(db, node)
                assert prior
                if when == "finishes_after_claim":
                    resume.set()
                    await asyncio.wait_for(worker, 10)
                    closed = await nodes._fresh(nid)
                    assert not read_journal(closed.provider_metadata).open_read
                    assert records.binding_doc(binding_of(before)) == records.binding_doc(binding_of(closed))
                return prior

            stack.enter_context(patch.object(service.WorkNodeService, "_claim_stop", side_effect=overlap))
        first = len(fake.calls)
        try:
            with patch.object(adapter, "launch_facts", wraps=adapter.launch_facts) as facts:
                status = await stop_node(session, comp_bio_user, nid)
        finally:
            if when != "clean":
                resume.set()
                await asyncio.wait_for(worker, 10)
        final = await nodes._fresh(nid)
        print(
            "REVIEW unbound",
            cloud,
            when,
            status,
            final.stop_failure,
            final.stop_attempts,
            facts.await_count,
            len(fake.calls) - first,
            len(nodes._vm_deletes(cloud, fake)),
        )
        if when == "still_reading":
            assert status == "stop_failed" and final.sync_private_key and not nodes._vm_deletes(cloud, fake)
        else:
            assert status == "stopped" and not final.sync_private_key and len(nodes._vm_deletes(cloud, fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("when", ["clean", "closes", "replacement"])
async def test_stop_opens_on_committed_marker(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """One Stop caller only. Let an in-flight read of the SAME target finish just after selection or claim."""
    from app.exceptions import ConflictError
    from app.platform.work_node_inventory import binding_of

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        before = await nodes._fresh(nid)
        observed = asyncio.Event()
        resume = asyncio.Event()
        original = adapter.observe_instance

        async def held(*a, **kw):
            answer = await original(*a, **kw)
            observed.set()
            await asyncio.wait_for(resume.wait(), 10)
            return answer

        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=held))
        reader = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
        await asyncio.wait_for(observed.wait(), 10)

        async def finish():
            resume.set()
            result = await asyncio.wait_for(reader, 10)
            assert result.identity_matches and result.state == "running" and not result.evidence_added
            now = await nodes._fresh(nid)
            assert not read_journal(now.provider_metadata).open_read
            assert records.binding_doc(binding_of(now)) == records.binding_doc(binding_of(before))

        # Finish the observer after the caller last read its binding, immediately before Stop opens the durable read.
        if when == "clean":
            await finish()
        original_open = life._DurableRead._open

        async def at_open(self):
            if not resume.is_set():
                await finish()
                if when == "replacement":
                    await nodes._replace_bound_vm(cloud, fake, nid)
            return await original_open(self)

        stack.enter_context(patch.object(life._DurableRead, "_open", at_open))
        try:
            outcome = await stop_node(session, comp_bio_user, nid)
        except ConflictError as e:
            outcome = "409 " + str(e)
        finally:
            resume.set()
        row = await nodes._fresh(nid)
        print(
            "REVIEW read-stop",
            cloud,
            when,
            outcome,
            row.status,
            row.stop_failure,
            row.stop_attempts,
            bool(row.stop_claimed_at),
            len(nodes._vm_deletes(cloud, fake)),
        )
        if when == "replacement":
            assert outcome != "stopped" and row.sync_private_key and not nodes._vm_deletes(cloud, fake)
            return
        assert outcome == "stopped" and not row.sync_private_key and len(nodes._vm_deletes(cloud, fake)) == 1


# -- Round 43: read and report guards (independent review of 3043316f) ----------------------------------------------


@contextlib.contextmanager
def other_reader(stack):
    """Marker written in a second process in the same container. Its read can end while the PID lives."""
    stack.enter_context(patch.object(runner_identity, "pid_alive", return_value=True))
    stack.enter_context(
        patch.object(
            runner_identity, "current_runner", return_value=dict(container_id="backend", container_start="one", pid=12)
        )
    )
    with (
        patch.object(service, "_PROCESS_TOKEN", "other-process"),
        patch.object(
            runner_identity, "current_runner", return_value=dict(container_id="backend", container_start="one", pid=13)
        ),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("when", ["clean", "closes", "replacement"])
async def test_stop_after_other_workers_observation(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """One Stop caller only. Let an in-flight read of the SAME target finish just after selection or claim."""
    from app.exceptions import ConflictError
    from app.platform.work_node_inventory import binding_of

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        before = await nodes._fresh(nid)
        observed = asyncio.Event()
        resume = asyncio.Event()
        original = adapter.observe_instance

        async def held(*a, **kw):
            answer = await original(*a, **kw)
            observed.set()
            await asyncio.wait_for(resume.wait(), 10)
            return answer

        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=held))
        with other_reader(stack):
            reader = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
            await asyncio.wait_for(observed.wait(), 10)

        async def finish():
            resume.set()
            result = await asyncio.wait_for(reader, 10)
            assert result.identity_matches and result.state == "running" and not result.evidence_added
            now = await nodes._fresh(nid)
            assert not read_journal(now.provider_metadata).open_read
            assert records.binding_doc(binding_of(now)) == records.binding_doc(binding_of(before))

        # Finish the observer after the caller last read its binding, immediately before Stop opens the durable read.
        if when == "clean":
            await finish()
        original_open = life._DurableRead._open

        async def at_open(self):
            if not resume.is_set():
                await finish()
                if when == "replacement":
                    await nodes._replace_bound_vm(cloud, fake, nid)
            return await original_open(self)

        stack.enter_context(patch.object(life._DurableRead, "_open", at_open))
        try:
            outcome = await stop_node(session, comp_bio_user, nid)
        except ConflictError as e:
            outcome = "409 " + str(e)
        finally:
            resume.set()
        row = await nodes._fresh(nid)
        print(
            "REVIEW read-stop",
            cloud,
            when,
            outcome,
            row.status,
            row.stop_failure,
            row.stop_attempts,
            bool(row.stop_claimed_at),
            len(nodes._vm_deletes(cloud, fake)),
        )
        if when == "replacement":
            assert outcome != "stopped" and row.sync_private_key and not nodes._vm_deletes(cloud, fake)
            return
        assert outcome == "stopped" and not row.sync_private_key and len(nodes._vm_deletes(cloud, fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("when", ["clean", "finishes_after_claim", "still_reading"])
async def test_stop_after_other_workers_discovery(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """An unbound launch with its immutable ID saved. Discovery verifies it. Stop claims it first, then discovery closes its own read and its bind loses as intended."""
    from app.platform.work_node_inventory import binding_of

    dbf = database.async_session_factory
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        with contextlib.ExitStack() as sending:
            sending.enter_context(
                patch.object(
                    runner_identity,
                    "current_runner",
                    return_value=dict(container_id="backend", container_start="prior", pid=9),
                )
            )
            sending.enter_context(patch.object(service, "_PROCESS_TOKEN", "prior-launch"))
            init_unbound(sending, fake, cloud)
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        stack.enter_context(
            patch.object(
                runner_identity,
                "current_runner",
                return_value=dict(container_id="backend", container_start="one", pid=12),
            )
        )
        nodes._boot(cloud, fake)
        initial = await nodes._fresh(nid)
        journal = read_journal(initial.provider_metadata)
        assert not initial.provider_instance_id and journal.requests[0].named_ids
        if when != "clean":
            now = life._now()
            assert await life._claim_discovery_round(dbf, initial, journal, now)
            before = await nodes._fresh(nid)
            observed, resume = asyncio.Event(), asyncio.Event()
            orig = adapter.observe_instance

            async def held(*a, **kw):
                answer = await orig(*a, **kw)
                if not observed.is_set():
                    assert answer.identity_matches
                    observed.set()
                    await asyncio.wait_for(resume.wait(), 15)
                return answer

            stack.enter_context(patch.object(adapter, "observe_instance", side_effect=held))
            with other_reader(stack):
                worker = asyncio.create_task(life._run_round(adapter, dbf, initial, journal, now))
                await asyncio.wait_for(observed.wait(), 10)
            claim = service.WorkNodeService._claim_stop

            async def overlap(db, node):
                assert read_journal(node.provider_metadata).open_read
                prior = await claim(db, node)
                assert prior
                if when == "finishes_after_claim":
                    resume.set()
                    await asyncio.wait_for(worker, 10)
                    closed = await nodes._fresh(nid)
                    assert not read_journal(closed.provider_metadata).open_read
                    assert records.binding_doc(binding_of(before)) == records.binding_doc(binding_of(closed))
                return prior

            stack.enter_context(patch.object(service.WorkNodeService, "_claim_stop", side_effect=overlap))
        first = len(fake.calls)
        try:
            with patch.object(adapter, "launch_facts", wraps=adapter.launch_facts) as facts:
                status = await stop_node(session, comp_bio_user, nid)
        finally:
            if when != "clean":
                resume.set()
                await asyncio.wait_for(worker, 10)
        final = await nodes._fresh(nid)
        print(
            "REVIEW unbound",
            cloud,
            when,
            status,
            final.stop_failure,
            final.stop_attempts,
            facts.await_count,
            len(fake.calls) - first,
            len(nodes._vm_deletes(cloud, fake)),
        )
        if when == "still_reading":
            assert status == "stop_failed" and final.sync_private_key and not nodes._vm_deletes(cloud, fake)
        else:
            assert status == "stopped" and not final.sync_private_key and len(nodes._vm_deletes(cloud, fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "when",
    [
        "clean",
        "marker",
        "closed_before_claim",
        "closed_after_claim",
        "node_trust_version",
        "sync_private_key",
        "host_public_key",
    ],
)
async def test_report_guard_on_return(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, when
):
    """A healthy node reports. Complete a concurrent read at the selected barrier, or change row ownership while the SSH reply is outstanding."""
    from sqlalchemy import text
    from app.adapters.work_nodes.node_ssh import NodeReport
    from app.services import work_node_contact as contact, work_node_reports as reports
    from app.platform.work_node_inventory import binding_of

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        with patch.object(life, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        assert await life.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        before = await nodes._fresh(nid)
        dbf = database.async_session_factory

        async def write(sql, **kw):
            async with dbf() as s:
                await s.execute(text("UPDATE compute_sessions SET " + sql + " WHERE id=:i"), {"i": nid, **kw})
                await s.commit()

        if when.startswith("closed_"):
            original = adapter.observe_instance
            gate, go = asyncio.Event(), asyncio.Event()

            async def pause(*a, **kw):
                answer = await original(*a, **kw)
                gate.set()
                await asyncio.wait_for(go.wait(), 10)
                return answer

            stack.enter_context(patch.object(adapter, "observe_instance", side_effect=pause))
            with other_reader(stack):
                reader = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
                await asyncio.wait_for(gate.wait(), 10)

            async def finish():
                go.set()
                assert (await asyncio.wait_for(reader, 10)).identity_matches
                assert records.binding_doc(binding_of(await nodes._fresh(nid))) == records.binding_doc(
                    binding_of(before)
                )

        if when == "marker":
            await mark(nid, "bound")
            stack.enter_context(fresh_runner())
        now = datetime.now(timezone.utc) - (timedelta(minutes=6) if when == "later_claim" else timedelta(0))
        target = next(t for t in await reports._candidates(dbf, now) if t.id == nid)
        if when == "closed_before_claim":
            await finish()
        if when == "closed_after_claim":
            old = reports._claim

            async def claim(*a, **kw):
                got = await old(*a, **kw)
                await finish()
                return got

            stack.enter_context(patch.object(reports, "_claim", side_effect=claim))
        calls = []

        async def reply(*a, **kw):
            calls.append(True)
            if when in ("node_trust_version", "sync_private_key", "host_public_key"):
                await write(when + "=NULL")
            return NodeReport(ssh_policy_status="applied")

        stack.enter_context(patch.object(contact, "read_node_report", side_effect=reply))
        await reports._report_one(dbf, adapter, target, now, 15, set())
        row = await nodes._fresh(nid)
        policy = row.provider_metadata.get("ssh_policy_status")
        print(
            "REVIEW report",
            cloud,
            when,
            len(calls),
            row.report_failure,
            policy,
            row.heartbeat_at != before.heartbeat_at,
            row.report_attempted_at is not None,
        )
        if when in ("node_trust_version", "sync_private_key", "host_public_key"):
            assert (
                calls
                and row.heartbeat_at == before.heartbeat_at
                and policy == before.provider_metadata.get("ssh_policy_status")
            )
        else:
            assert calls and policy == "applied" and row.heartbeat_at != before.heartbeat_at and not row.report_failure


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("next_writer", ["none", "token", "report"])
async def test_delayed_heartbeat_auth(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    next_writer,
):
    """A token heartbeat reaches the service first. Its account lookup is delayed while a later receipt commits."""
    from app.services import work_node_contact as contact, work_node_reports as reports
    from app.adapters.work_nodes.node_ssh import NodeReport

    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter:
        with patch.object(life, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        assert await life.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        start = await nodes._fresh(nid)
        dbf = database.async_session_factory

        async def token(db, policy):
            ok = await service.WorkNodeService.record_heartbeat(
                db, nid, start.heartbeat_token, ssh_policy_status=policy
            )
            await db.commit()
            return ok

        async with dbf() as db:
            waiting, go = asyncio.Event(), asyncio.Event()
            execute = db.execute

            async def delay(stmt, *args, **kw):
                answer = await execute(stmt, *args, **kw)
                if str(stmt).lstrip().upper().startswith("SELECT"):
                    waiting.set()
                    await asyncio.wait_for(go.wait(), 15)
                return answer

            with patch.object(db, "execute", side_effect=delay):
                first = asyncio.create_task(token(db, "applied"))
                await asyncio.wait_for(waiting.wait(), 10)
                try:
                    if next_writer == "token":
                        async with dbf() as other:
                            assert await token(other, "failed_closed")
                    if next_writer == "report":
                        now = datetime.now(timezone.utc)
                        target = next(t for t in await reports._candidates(dbf, now) if t.id == nid)
                        with patch.object(
                            contact, "read_node_report", return_value=NodeReport(ssh_policy_status="failed_closed")
                        ) as ssh:
                            await reports._report_one(dbf, adapter, target, now, 15, set())
                            ssh.assert_awaited_once()
                    newer = await nodes._fresh(nid)
                    if next_writer != "none":
                        assert (
                            newer.heartbeat_at
                            and (newer.provider_metadata or {})["ssh_policy_status"] == "failed_closed"
                        )
                finally:
                    go.set()
                    accepted = await first
        final = await nodes._fresh(nid)
        policy = final.provider_metadata.get("ssh_policy_status")
        print("REVIEW receipt", cloud, next_writer, accepted, final.heartbeat_at == newer.heartbeat_at, policy)
        if next_writer == "none":
            assert accepted and final.heartbeat_at and policy == "applied"
        else:
            assert final.heartbeat_at == newer.heartbeat_at and policy == "failed_closed"


# -- Round 44: marker publication (independent review of 923ceb1c) ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("origin", ["discovery", "report", "report_after_close"])
@pytest.mark.parametrize("pause", ["after_commit", "in_provider", "done"])
async def test_live_reader_publication(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    origin,
    pause,
):
    """A live reader, same backend as Stop. PostgreSQL commits its marker. Pause delivery of that commit to the reader.
    If a second worker decides to replace this live read, let the first enter its provider call before that write.
    Compare a pause during the call and an already finished read."""
    from app.services import work_node_contact as contact, work_node_reports as reports
    from app.adapters.work_nodes.node_ssh import NodeReport
    from app.platform.work_node_inventory import binding_of

    dbf = database.async_session_factory
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(life, "start_readiness"))
        with contextlib.ExitStack() as sending:
            if origin == "discovery":
                init_unbound(sending, fake, cloud)
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        now = life._now()
        if origin == "discovery":
            initial = await nodes._fresh(nid)
            journal = read_journal(initial.provider_metadata)
            assert not initial.provider_instance_id and journal.requests[0].named_ids
            assert await life._claim_discovery_round(dbf, initial, journal, now)
            original_work = life._run_round(adapter, dbf, initial, journal, now)
        else:
            assert await life.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
            before = await nodes._fresh(nid)
            if origin == "report_after_close":
                # The report selected an earlier marker, then the earlier observer finished normally.
                with patch.object(adapter, "observe_instance", wraps=adapter.observe_instance):
                    original = adapter.observe_instance
                    started, finish = asyncio.Event(), asyncio.Event()

                    async def wait_for_claim(*a, **kw):
                        answer = await original(*a, **kw)
                        started.set()
                        await asyncio.wait_for(finish.wait(), 10)
                        return answer

                    with patch.object(adapter, "observe_instance", side_effect=wait_for_claim):
                        previous = asyncio.create_task(life.observe_bound(adapter, binding_of(before)))
                        await asyncio.wait_for(started.wait(), 10)
                        target = next(t for t in await reports._candidates(dbf, now) if t.id == nid)
                        finish.set()
                        assert (await previous).identity_matches
                assert target.binding["raw_journal"]["open_read"]
            else:
                target = next(t for t in await reports._candidates(dbf, now) if t.id == nid)
            stack.enter_context(
                patch.object(contact, "read_node_report", return_value=NodeReport(ssh_policy_status="applied"))
            )
            original_work = reports._report_one(dbf, adapter, target, now, 15, set())
        stored, deliver, in_provider, finish_read = (asyncio.Event() for _ in range(4))
        original_marker = records.set_open_read
        original_observe = adapter.observe_instance
        first = None

        async def write_marker(*args, **kw):
            nonlocal first
            if (
                first is not None
                and kw["held"] == first
                and kw["token"]
                and pause == "after_commit"
                and not deliver.is_set()
            ):
                # The second worker has judged the first dead. Let the live worker process its commit now.
                deliver.set()
                await asyncio.wait_for(in_provider.wait(), 10)
            result = await original_marker(*args, **kw)
            if first is None and result is not None and kw["token"] and kw["held"] is None:
                first = kw["token"]
                stored.set()
                if pause == "after_commit":
                    await asyncio.wait_for(deliver.wait(), 15)
            return result

        async def observe(*a, **kw):
            answer = await original_observe(*a, **kw)
            if asyncio.current_task() is reader:
                assert answer.identity_matches
                in_provider.set()
                if pause != "done":
                    await asyncio.wait_for(finish_read.wait(), 15)
            return answer

        stack.enter_context(patch.object(records, "set_open_read", side_effect=write_marker))
        stack.enter_context(patch.object(adapter, "observe_instance", side_effect=observe))
        reader = asyncio.create_task(original_work)
        await asyncio.wait_for(stored.wait(), 10)
        if pause == "in_provider":
            await asyncio.wait_for(in_provider.wait(), 10)
        if pause == "done":
            await asyncio.wait_for(reader, 10)
        else:
            row = await nodes._fresh(nid)
            assert read_journal(row.provider_metadata).open_read == first
        calls = len(fake.calls)
        try:
            status = await stop_node(session, comp_bio_user, nid)
            pending = not reader.done()
            row = await nodes._fresh(nid)
            delta = len(fake.calls) - calls
            deletes = len(nodes._vm_deletes(cloud, fake))
            print(
                "CHECK",
                origin,
                cloud,
                pause,
                status,
                pending,
                in_provider.is_set(),
                bool(row.sync_private_key),
                deletes,
                delta,
                bool(released_record(row)),
            )
        finally:
            deliver.set()
            finish_read.set()
            await asyncio.wait_for(reader, 10)
        if pause == "done":
            assert status == "stopped" and deletes == 1 and not row.sync_private_key
        else:
            assert pending and not deletes and row.sync_private_key and not released_record(row)
            assert (await stop_node(session, comp_bio_user, nid)) == "stopped"
            assert len(nodes._vm_deletes(cloud, fake)) == 1


# -- Round 45: ambiguous marker commit (independent review of 4d0af1c7) ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "fault",
    [
        "clean",
        "confirmed",
        "before_commit",
        "lost_reply",
        "cancel_reply",
        "confirmed_restart",
        "lost_reply_restart",
        "cancel_reply_restart",
    ],
)
async def test_ambiguous_marker_commit(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):
    """Extends test_takeover_listing with a DB write outage. First the request lookup reports the VM, then a listing reports X. The marker write carrying the first identity commits but its acknowledgement is lost. Omit X from the next listing. Stop cannot lose X and release the launch."""
    restart = fault.endswith("_restart")
    fault = fault.removesuffix("_restart")
    fake = lost_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        stack.enter_context(patch.object(life, "_HELD_READS", set()))
        with patch.object(
            runner_identity, "current_runner", return_value=dict(container_id="first", container_start="next", pid=675)
        ):
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        ((key, vm),) = fake.instances.items()
        x = "i-00000000000000777" if cloud == "aws" else "7777"
        if fault != "clean":
            if cloud == "aws":
                fake.instances[x] = {**copy.deepcopy(vm), "InstanceId": x, "ClientToken": "unrelated"}
            else:
                extra = copy.deepcopy(vm)
                extra.name, extra.id = key[1] + "-x", int(x)
                fake.instances[(key[0], extra.name)] = extra
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        writes = records.update_journal
        markers = records.set_open_read
        passed = []
        commits = []

        async def outage(*a, **kw):
            if fault != "clean" and "_evidence_change" in kw["change"].__qualname__:
                raise RuntimeError("journal write unavailable")
            return await writes(*a, **kw)

        async def reply(*a, **kw):
            import json

            token = kw["token"]
            if not token or "l" not in json.loads(token):
                return await markers(*a, **kw)
            passed.append([iid for _, iid in json.loads(token)["l"]["pairs"]])
            if fault == "before_commit":
                raise RuntimeError("marker write failed before commit")
            result = await markers(*a, **kw)
            if result is not None:
                commits.append(token)
                if len(commits) == 1:
                    if fault == "lost_reply":
                        raise ConnectionError("commit acknowledgement lost")
                    if fault == "cancel_reply":
                        raise asyncio.CancelledError()
            return result

        with (
            patch.object(records, "update_journal", side_effect=outage),
            patch.object(records, "set_open_read", side_effect=reply),
        ):
            first = await stop_node(session, comp_bio_user, nid)
        row = await nodes._fresh(nid)
        if fault == "clean":
            assert first == "stopped" and len(nodes._vm_deletes(cloud, fake)) == 1 and not row.sync_private_key
            return
        j = read_journal(row.provider_metadata)
        assert first == "stop_failed" and j.open_read and row.sync_private_key
        m = read_marker(j.open_read, j)
        owned = life.marker_owner_running(j.open_read, journal=j)
        kept = x in j.listed or any(x in r.named_ids for r in j.requests) or (None, x) in m.carried.pairs
        if cloud == "aws":
            fake.hidden.add(x)
        else:
            stack.enter_context(
                patch.object(
                    fake,
                    "aggregated_list",
                    side_effect=lambda request: iter([("zone", SimpleNamespace(instances=[vm]))]),
                )
            )
        if restart:
            stack.enter_context(patch.object(service, "_PROCESS_TOKEN", "next-process"))
            stack.enter_context(patch.object(life, "_HELD_READS", set()))
            stack.enter_context(
                patch.object(
                    runner_identity,
                    "current_runner",
                    return_value=dict(container_id="first", container_start="third", pid=676),
                )
            )
        second = await stop_node(session, comp_bio_user, nid)
        end = await nodes._fresh(nid)
        deletes = nodes._vm_deletes(cloud, fake)
        print(
            "CHECK",
            cloud,
            fault,
            restart,
            len(commits),
            owned,
            kept,
            first,
            second,
            bool(end.sync_private_key),
            len(deletes),
            bool(released_record(end)),
        )
        assert passed and any(x in ids for ids in passed)
        if fault in ("lost_reply", "cancel_reply"):
            assert commits
        if cloud == "aws":
            assert fake.instances[x]["State"]["Name"] == "running"
        else:
            assert fake.instances[(key[0], extra.name)].status == "RUNNING"
        assert second == "stop_failed" and end.sync_private_key and not deletes and not released_record(end)
        assert kept or owned


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fault", ["lost_reply", "cancel_reply"])
async def test_ambiguous_marker_commit_unconfirmable(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):
    """The ambiguous commit above, with the check of what committed failing too: the outcome stays unknown, so the
    running read keeps every token it may own and decides nothing; the VM it met but could not record is never
    released by a later Stop."""
    markers = records.set_open_read

    async def unconfirmable(*a, **kw):
        if kw["token"] and kw["held"] == kw["token"]:
            raise ConnectionError("database unavailable")
        return await markers(*a, **kw)

    with patch.object(records, "set_open_read", side_effect=unconfirmable):
        await test_ambiguous_marker_commit(
            session,
            comp_bio_user,
            seed_environment,
            seed_project,
            seed_session_credentials,
            seed_platform_config,
            cloud,
            fault,
        )


# Round 46: an ambiguous marker replacement whose first confirmation fails, across a restart.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("failure", ["lost_reply", "cancel_reply"])
@pytest.mark.parametrize("check", ["confirmed", "once", "unavailable"])
@pytest.mark.parametrize("restart", [False, True])
async def test_marker_confirmation_restart(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    failure,
    check,
    restart,
):
    """Combine the two existing fault dimensions. Each case executes the branch's actual test code."""
    fault = failure + ("_restart" if restart else "")
    args = (
        session,
        comp_bio_user,
        seed_environment,
        seed_project,
        seed_session_credentials,
        seed_platform_config,
        cloud,
        fault,
    )
    if check == "unavailable":
        await test_ambiguous_marker_commit_unconfirmable(*args)
        return
    if check == "confirmed":
        await test_ambiguous_marker_commit(*args)
        return
    markers = records.set_open_read
    missed = []

    async def unavailable_once(*a, **kw):
        if not missed and kw["token"] and kw["held"] == kw["token"]:
            missed.append(True)
            raise ConnectionError("the initial confirmation failed, the database is reachable again")
        result = await markers(*a, **kw)
        if missed and kw["held"] and kw["token"]:
            print("AFTER CONFIRMATION", cloud, fault, "held still matches", result is not None)
        return result

    with patch.object(records, "set_open_read", side_effect=unavailable_once):
        await test_ambiguous_marker_commit(*args)
    assert missed


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("fault", ["lost_reply", "cancel_reply"])
async def test_unresolved_marker_carries_forward(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, fault
):
    """The ambiguous commit above, its first confirmation failing: the read's next replacement is written over the
    marker that committed and carries everything it carried, so no observation the row held is dropped."""
    import json

    markers = records.set_open_read
    missed, written = [], []

    async def unavailable_once(*a, **kw):
        if not missed and kw["token"] and kw["held"] == kw["token"]:
            missed.append(True)
            raise ConnectionError("the initial confirmation failed")
        result = await markers(*a, **kw)
        token = kw["token"]
        if result is not None and token and kw["held"] != token and "l" in json.loads(token):
            written.append({tuple(p) for p in json.loads(token)["l"]["pairs"]})
        return result

    with patch.object(records, "set_open_read", side_effect=unavailable_once):
        await test_ambiguous_marker_commit(
            session,
            comp_bio_user,
            seed_environment,
            seed_project,
            seed_session_credentials,
            seed_platform_config,
            cloud,
            fault,
        )
    assert missed and len(written) >= 2
    assert all(earlier <= later for earlier, later in zip(written, written[1:]))


# Round 47: a cancelled waiter whose shielded marker write is still running; superseded tokens retired.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("timing", ["no_cancel", "after_commit", "before_commit"])
@pytest.mark.parametrize("restart", [False, True])
async def test_cancel_during_shielded_write(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    timing,
    restart,
):
    """Run the branch's two-VM case. Cancel the actual task awaiting the first shielded evidence write.
    Its inner task can still succeed after the confirmation reads the old row."""
    markers = records.set_open_read
    carry = lifecycle._DurableRead._carry
    first = None
    parent = None
    confirmed = asyncio.Event()
    committed = asyncio.Event()
    events = []

    async def enter(self, *a, **kw):
        nonlocal parent
        if parent is None:
            parent = asyncio.current_task()
        return await carry(self, *a, **kw)

    async def delay(*a, **kw):
        nonlocal first
        token = kw["token"]
        if not token or "l" not in json.loads(token):
            return await markers(*a, **kw)
        if first is None:
            first = token
            if timing == "before_commit":
                assert parent is not asyncio.current_task()
                assert parent.cancel()
                events.append("cancelled waiter")
                # Release on the pre-commit check, or naturally finish if the owner waits for the write itself.
                try:
                    await asyncio.wait_for(confirmed.wait(), 0.5)
                except TimeoutError:
                    events.append("writer finishes first")
            result = await markers(*a, **kw)
            assert result is not None
            events.append("commit")
            committed.set()
            if timing == "after_commit":
                assert parent is not asyncio.current_task()
                assert parent.cancel()
            return result
        if kw["held"] == token and token == first:
            result = await markers(*a, **kw)
            events.append("confirmed" if result is not None else "absent")
            confirmed.set()
            return result
        await asyncio.wait_for(committed.wait(), 5)
        result = await markers(*a, **kw)
        events.append("updated" if result is not None else "stale")
        return result

    try:
        with (
            patch.object(lifecycle._DurableRead, "_carry", enter),
            patch.object(records, "set_open_read", side_effect=delay),
        ):
            await test_ambiguous_marker_commit(
                session,
                comp_bio_user,
                seed_environment,
                seed_project,
                seed_session_credentials,
                seed_platform_config,
                cloud,
                "confirmed_restart" if restart else "confirmed",
            )
    finally:
        print("CHECK cancellation", cloud, timing, restart, events)
    assert committed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("check", ["confirmed", "once", "unavailable"])
async def test_token_cleanup(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, check
):
    """A confirmed replacement ends uncertainty. Only the marker still owed by this read may remain in the process set."""
    close = lifecycle._DurableRead._close
    captured = []

    async def end(self, *a, **kw):
        held = self._token
        result = await close(self, *a, **kw)
        if self._failure == "lost" and held and not self._unresolved:
            captured.append((held, set(lifecycle._HELD_READS)))
        return result

    with patch.object(lifecycle._DurableRead, "_close", end):
        await test_marker_confirmation_restart(
            session,
            comp_bio_user,
            seed_environment,
            seed_project,
            seed_session_credentials,
            seed_platform_config,
            cloud,
            "lost_reply",
            check,
            False,
        )
    assert captured
    for due, active in captured:
        print("CHECK cleanup", cloud, check, len(active), due in active)
        assert due in active
        assert len(active) == 1


# Round 48: the settlement deadline bounds waiting for the journal row lock.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["initial", "carried", "confirm", "close", "evidence"])
@pytest.mark.parametrize("locked", [False, True])
async def test_journal_lock_budget(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    locked,
    phase,
):
    """The Stop settlement deadline includes waiting for an interrupted reader's marker to be replaced."""
    from sqlalchemy import text
    from app import database
    import contextlib

    nodes = lifecycle_tests
    dbf = database.async_session_factory
    fake = lost_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        if phase == "carried":
            from app.platform.work_node_journal import read_journal

            row = await nodes._fresh(nid)
            request = read_journal(row.provider_metadata).requests[0]
            vm = next(iter(fake.instances.values()))
            iid = str(vm["InstanceId"] if cloud == "aws" else vm.id)
            token = json.loads(dead_token("launch"))
            token["l"] = {"pairs": [[request.key, iid]], "deletions": []}
            assert await records.set_open_read(
                dbf,
                node_id=nid,
                org_id=row.organization_id,
                attempt_id=row.launch_attempt_id,
                held=None,
                token=json.dumps(token),
            )
        else:
            await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        node = await nodes._fresh(nid)
        marker = records.set_open_read
        takeover = asyncio.Event()
        async with dbf() as blocker:

            async def contend():
                if not takeover.is_set():
                    if locked:
                        row = await blocker.execute(
                            text("SELECT id FROM compute_sessions WHERE id=:nid FOR UPDATE"), {"nid": nid}
                        )
                        assert row.scalar_one() == nid
                    takeover.set()

            update = records.update_journal

            async def journal(*a, **kw):
                if (phase == "carried" and kw["change"].__name__ == "take_over") or (
                    phase == "evidence" and "_evidence_change" in kw["change"].__qualname__
                ):
                    await contend()
                return await update(*a, **kw)

            async def write(*a, **kw):
                held, token = kw["held"], kw["token"]
                if phase == "initial" and held is None and token:
                    await contend()
                if phase == "confirm" and held and token:
                    if held != token and not takeover.is_set():
                        assert await marker(*a, **kw) is not None
                        raise ConnectionError("takeover reply lost")
                    if held == token:
                        await contend()
                if phase == "close" and held and token is None:
                    await contend()
                return await marker(*a, **kw)

            with (
                patch.object(records, "set_open_read", side_effect=write),
                patch.object(records, "update_journal", side_effect=journal),
            ):
                budget = 0.35 if locked else 3
                task = asyncio.create_task(
                    lifecycle.coordinated_settlement(
                        dbf,
                        node,
                        lambda timeout: lifecycle.settle_unbound(adapter, dbf, node, timeout=timeout),
                        budget=budget,
                    )
                )
                try:
                    await asyncio.wait_for(takeover.wait(), 3)
                    done, pending = await asyncio.wait([task], timeout=budget + 0.55)
                finally:
                    await blocker.rollback()
                    result = await asyncio.wait_for(task, 4)
                print(
                    "CHECK lock",
                    cloud,
                    phase,
                    locked,
                    "settled before releasing lock",
                    bool(done),
                    "result",
                    type(result).__name__,
                )
                if locked:
                    assert not nodes._vm_deletes(cloud, fake)
                    assert done, "Stop settlement is waiting past its budget for the marker lock"
                    assert result in (None, "unknown")
                else:
                    assert done and isinstance(result, dict)


@pytest.mark.asyncio
async def test_journal_lock_budget_is_transaction_local(session):
    """The settlement's lock timeout bounds only its own transaction: the pooled connection it ran on keeps the
    server's default afterwards."""
    from sqlalchemy import text

    async with database.async_session_factory() as db:
        default = (await db.execute(text("SHOW lock_timeout"))).scalar_one()
        await db.commit()
        with records.within(5):
            await records._locked_journal(db, node_id=-1, org_id=-1, attempt_id="none")
            bounded = (await db.execute(text("SHOW lock_timeout"))).scalar_one()
            await db.commit()
        after = (await db.execute(text("SHOW lock_timeout"))).scalar_one()
    assert bounded != default and after == default


# Round 49: every _DurableRead caller's deadline bounds its journal row lock waits.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["first_contact", "recheck", "delete", "confirm"])
@pytest.mark.parametrize("locked", [False, True])
async def test_bound_journal_budget(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    locked,
):
    """Bound Stop must leave release within its phase budget even if another transaction holds its journal row.
    Release the row only afterwards so the final status write itself can proceed."""
    import contextlib
    from datetime import timedelta
    from sqlalchemy import text
    from app import database
    from app.services import work_node_stop as stop

    nodes = lifecycle_tests
    fake = nodes.FakeEc2() if cloud == "aws" else nodes.FakeGce()
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        enter = asyncio.Event()
        finished = asyncio.Event()
        original_marker = records.set_open_read
        original_release = stop.release
        starts = []
        deadline = []

        async def release(*a, **kw):
            try:
                return await original_release(*a, **kw)
            finally:
                finished.set()

        budget = 0.6 if locked else 5.0
        stack.enter_context(patch.object(stop, "FINAL_RECORD_RESERVE", stop.ATTEMPT_BUDGET - timedelta(seconds=budget)))
        stack.enter_context(patch.object(stop, "release", side_effect=release))
        async with database.async_session_factory() as blocker:

            async def marker(*a, **kw):
                if kw["held"] is None and kw["token"] and json.loads(kw["token"])["s"] == "bound":
                    starts.append(kw["token"])
                    if len(starts) == ["first_contact", "recheck", "delete", "confirm"].index(phase) + 1:
                        if locked:
                            row = await blocker.execute(
                                text("SELECT id FROM compute_sessions WHERE id=:nid FOR UPDATE"), {"nid": nid}
                            )
                            assert row.scalar_one() == nid
                        deadline.append((records.SETTLEMENT_DEADLINE.get(), stop._bounded(120)))
                        enter.set()
                return await original_marker(*a, **kw)

            stack.enter_context(patch.object(records, "set_open_read", side_effect=marker))
            task = asyncio.create_task(stop_node(session, comp_bio_user, nid))
            try:
                await asyncio.wait_for(enter.wait(), 4)
                done, _ = await asyncio.wait([asyncio.create_task(finished.wait())], timeout=budget + 0.45)
            finally:
                await blocker.rollback()
                result = await asyncio.wait_for(task, 5)
        end = await nodes._fresh(nid)
        deletes = len(nodes._vm_deletes(cloud, fake))
        print(
            "CHECK bound",
            cloud,
            phase,
            locked,
            "deadlines",
            deadline,
            "within budget",
            bool(done),
            result,
            "deletes",
            deletes,
            "key",
            bool(end.sync_private_key),
        )
        if locked:
            assert deletes == int(phase == "confirm")
            assert result == "stop_failed" and end.sync_private_key
            assert done, "Bound Stop still inside release after the phase deadline, waiting for the journal row"
        else:
            assert done and result == "stopped" and deletes == 1 and not end.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["discovery", "report"])
@pytest.mark.parametrize("locked", [False, True])
async def test_other_journal_budget(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    locked,
):
    """The deadline includes opening the read, before the cloud is called. Exclude final recording from timing."""
    import contextlib
    from sqlalchemy import text
    from app import database
    from app.services import work_node_contact as contact, work_node_reports as reports
    from app.adapters.work_nodes.node_ssh import NodeReport

    nodes = lifecycle_tests
    dbf = database.async_session_factory
    fake = lost_cloud(cloud) if phase == "discovery" else make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(life, "start_readiness"))
        nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        enter, finished = asyncio.Event(), asyncio.Event()
        budget = 0.40 if locked else 5.0
        if phase == "discovery":
            await mark(nid, "launch")
            stack.enter_context(fresh_runner())
            stack.enter_context(patch.object(life, "SETTLE_READ_TIMEOUT", budget))
            settle = lifecycle.settled_outcome

            async def watch(*a, **kw):
                try:
                    return await settle(*a, **kw)
                finally:
                    finished.set()

            stack.enter_context(patch.object(life, "settled_outcome", side_effect=watch))
            work = lifecycle.advance_launches(adapter, dbf)
        else:
            assert await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
            now = lifecycle._now()
            target = next(t for t in await reports._candidates(dbf, now) if t.id == nid)
            report = stack.enter_context(
                patch.object(contact, "read_node_report", return_value=NodeReport(ssh_policy_status="applied"))
            )
            complete = reports._complete

            async def recording(*a, **kw):
                finished.set()
                return await complete(*a, **kw)

            stack.enter_context(patch.object(reports, "_complete", side_effect=recording))
            work = reports._report_one(dbf, adapter, target, now, budget, set())
        original = records.set_open_read
        deadline = []
        async with dbf() as blocker:

            async def marker(*a, **kw):
                if not enter.is_set() and kw["token"]:
                    if locked:
                        row = await blocker.execute(
                            text("SELECT id FROM compute_sessions WHERE id=:nid FOR UPDATE"), {"nid": nid}
                        )
                        assert row.scalar_one() == nid
                    deadline.append(records.SETTLEMENT_DEADLINE.get())
                    enter.set()
                return await original(*a, **kw)

            stack.enter_context(patch.object(records, "set_open_read", side_effect=marker))
            task = asyncio.create_task(work)
            try:
                await asyncio.wait_for(enter.wait(), 3)
                done, _ = await asyncio.wait([asyncio.create_task(finished.wait())], timeout=budget + 0.45)
            finally:
                await blocker.rollback()
                await asyncio.wait_for(task, 5)
        end = await nodes._fresh(nid)
        action = bool(end.provider_instance_id) if phase == "discovery" else report.called
        print("CHECK other", cloud, phase, locked, "deadlines", deadline, "within budget", bool(done), "action", action)
        assert done, "The journal wait exceeds the read deadline"
        assert action != locked
        assert not nodes._vm_deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["placement", "readiness"])
@pytest.mark.parametrize("locked", [False, True])
async def test_start_journal_budget(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    locked,
):
    """Hold the journal row during initial send admission or readiness. Observe when the shared read returns,
    excluding later state recording. Do not initiate a send after placement expires."""
    import contextlib
    from datetime import timedelta
    from sqlalchemy import text
    from app import database

    nodes = lifecycle_tests
    dbf = database.async_session_factory
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        ready = stack.enter_context(patch.object(life, "start_readiness"))
        enter, finished = asyncio.Event(), asyncio.Event()
        budget = 0.45 if locked else 5.0
        if phase == "readiness":
            await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
            nodes._boot(cloud, fake)
            args = dict(ready.call_args.kwargs)
            args["deadline"] = lifecycle._now() + timedelta(seconds=budget)
            work = lifecycle.observe_readiness(*ready.call_args.args, **args)
        else:
            stack.enter_context(patch.object(life, "PLACEMENT_DEADLINE", timedelta(seconds=budget)))
            work = nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        original = records.set_open_read
        run = lifecycle._DurableRead.run

        async def watch(self, *a, **kw):
            try:
                return await run(self, *a, **kw)
            finally:
                finished.set()

        stack.enter_context(patch.object(lifecycle._DurableRead, "run", watch))
        deadline = []
        async with dbf() as blocker:

            async def marker(*a, **kw):
                if not enter.is_set() and kw["token"]:
                    if locked:
                        row = await blocker.execute(
                            text("SELECT id FROM compute_sessions WHERE id=:nid FOR UPDATE"), {"nid": kw["node_id"]}
                        )
                        assert row.scalar_one() == kw["node_id"]
                    deadline.append(records.SETTLEMENT_DEADLINE.get())
                    enter.set()
                return await original(*a, **kw)

            stack.enter_context(patch.object(records, "set_open_read", side_effect=marker))
            task = asyncio.create_task(work)
            try:
                await asyncio.wait_for(enter.wait(), 4)
                done, _ = await asyncio.wait([asyncio.create_task(finished.wait())], timeout=budget + 0.45)
                before = len(fake.instances)
            finally:
                await blocker.rollback()
                result = await asyncio.wait_for(task, 6)
        print(
            "CHECK start",
            cloud,
            phase,
            locked,
            "deadline",
            deadline,
            "within budget",
            bool(done),
            "instances",
            before,
            len(fake.instances),
            result,
        )
        if phase == "placement":
            assert len(fake.instances) == int(not locked), "placement sent after its deadline"
        else:
            assert (result == "running") == (not locked)
        assert done, "journal wait still blocks the read past its deadline"


@pytest.mark.asyncio
async def test_journal_lock_deadline_keeps_the_earliest():
    """A read run within its caller's deadline (a Stop phase, a settlement) waits no longer than the earlier of the
    two: its own longer budget never extends the caller's, and a shorter one still applies."""
    with records.within(0.5):
        outer = records.SETTLEMENT_DEADLINE.get()
        with records.within(60):
            assert records.SETTLEMENT_DEADLINE.get() == outer
        with records.within(0.1):
            inner = records.SETTLEMENT_DEADLINE.get()
            assert inner is not None and outer is not None and inner < outer
        with records.within(None):
            assert records.SETTLEMENT_DEADLINE.get() == outer
        assert records.SETTLEMENT_DEADLINE.get() == outer
    assert records.SETTLEMENT_DEADLINE.get() is None


# Round 50: the earliest deadline is authoritative for every effect, provider call and write of an operation.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["marker", "request"])
@pytest.mark.parametrize("late", [False, True])
async def test_placement_admission_deadline(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    late,
):
    """The guarded write commits, but its result reaches the worker after placement ran out of time."""
    import contextlib
    from datetime import timedelta

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        stack.enter_context(patch.object(life, "PLACEMENT_DEADLINE", timedelta(seconds=0.35 if late else 4)))
        name = "set_open_read" if phase == "marker" else "open_request"
        original = getattr(records, name)
        observed = []

        async def delay(*a, **kw):
            result = await original(*a, **kw)
            if (
                result
                and not observed
                and (phase == "request" or (kw["token"] and json.loads(kw["token"])["s"] == "send"))
            ):
                if late:
                    await asyncio.sleep(0.55)
                observed.append(True)
            return result

        stack.enter_context(patch.object(records, name, side_effect=delay))
        send = stack.enter_context(patch.object(adapter, "send_request", wraps=adapter.send_request))
        nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        end = await nodes._fresh(nid)
        print("CHECK launch", cloud, phase, late, observed, send.await_count, len(fake.instances), end.status)
        assert observed
        assert send.await_count == int(not late) and len(fake.instances) == int(not late)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["renew", "check_page", "range_page", "save_commit"])
@pytest.mark.parametrize("locked", [False, True])
async def test_save_commit_deadline(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    locked,
):
    """Keep release time available. Hold the session row past the shorter save deadline at one real guarded write."""
    import contextlib
    from datetime import timedelta
    from sqlalchemy import text
    from app import database
    from app.services import work_node_stop as stop

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        for p in nodes._saved_then():
            stack.enter_context(p)
        budget = 0.45 if locked else 4
        stack.enter_context(patch.object(stop, "SAVE_BUDGET", timedelta(seconds=budget)))
        stack.enter_context(patch.object(stop, "RENEW_INTERVAL", timedelta(seconds=0)))
        target = {
            "renew": "renew_stop_claim",
            "check_page": "write_stop_part",
            "range_page": "append_stop_ranges",
            "save_commit": "write_stop_state",
        }[phase]
        origin = getattr(records, target)
        attempted = asyncio.Event()
        settled = asyncio.Event()

        async def save(**kw):
            progress = kw["progress"]
            if phase == "renew":
                await progress.tick()
            elif phase in ("check_page", "range_page"):
                check = {"size": 1, "ident": "source"}
                if phase == "range_page":
                    check["ranges"] = [[0, 1, "a" * 64]]
                await progress.save({"test.bin": check}, force=True)
            return stop.SaveResult(True)

        if phase != "save_commit":
            stack.enter_context(patch.object(stop, "save_with_recovery", side_effect=save))
        async with database.async_session_factory() as blocker:

            async def contend(*a, **kw):
                if attempted.is_set() or (phase == "save_commit" and kw["state"].get("delete") != "requested"):
                    return await origin(*a, **kw)
                if locked:
                    row = await blocker.execute(
                        text("SELECT id FROM compute_sessions WHERE id=:nid FOR UPDATE"), {"nid": nid}
                    )
                    assert row.scalar_one() == nid
                attempted.set()
                try:
                    return await origin(*a, **kw)
                finally:
                    settled.set()

            stack.enter_context(patch.object(records, target, side_effect=contend))
            task = asyncio.create_task(nodes._stop(comp_bio_user, nid))
            try:
                await asyncio.wait_for(attempted.wait(), 4)
                try:
                    await asyncio.wait_for(settled.wait(), budget + 0.35)
                except TimeoutError:
                    pass
                ontime = settled.is_set()
            finally:
                await blocker.rollback()
                result = await asyncio.wait_for(task, 5)
        end = await nodes._fresh(nid)
        deletes = len(nodes._vm_deletes(cloud, fake))
        print("CHECK save", cloud, phase, locked, ontime, result, end.stop_failure, deletes, bool(end.sync_private_key))
        if locked:
            assert result == "stop_failed" and deletes == 0 and end.sync_private_key
            assert end.stop_failure == "save_failed" and end.stop_attempts == 1
            assert ontime
        else:
            assert result == "stopped" and deletes == 1 and not end.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["first_contact", "recheck", "delete", "confirm"])
@pytest.mark.parametrize("locked", [False, True])
async def test_shorter_call_budget(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    locked,
):
    """Make only the per-call timeout short. Keep the longer release deadline available."""
    import contextlib
    from sqlalchemy import text
    from app import database
    from app.services import work_node_stop as stop

    nodes = lifecycle_tests
    fake = nodes.FakeEc2() if cloud == "aws" else nodes.FakeGce()
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        enter = asyncio.Event()
        finished = asyncio.Event()
        original_marker = records.set_open_read
        original_read = lifecycle._DurableRead.run
        starts = []
        deadline = []

        async def watch(self, *a, **kw):
            try:
                return await original_read(self, *a, **kw)
            finally:
                if enter.is_set():
                    finished.set()

        budget = 0.6 if locked else 5.0
        bounded = stop._bounded

        def limited(seconds):
            return min(budget, bounded(seconds)) if seconds in (60, 120) else bounded(seconds)

        stack.enter_context(patch.object(stop, "_bounded", side_effect=limited))
        stack.enter_context(patch.object(lifecycle._DurableRead, "run", watch))
        async with database.async_session_factory() as blocker:

            async def marker(*a, **kw):
                if kw["held"] is None and kw["token"] and json.loads(kw["token"])["s"] == "bound":
                    starts.append(kw["token"])
                    if len(starts) == ["first_contact", "recheck", "delete", "confirm"].index(phase) + 1:
                        if locked:
                            row = await blocker.execute(
                                text("SELECT id FROM compute_sessions WHERE id=:nid FOR UPDATE"), {"nid": nid}
                            )
                            assert row.scalar_one() == nid
                        deadline.append((records.SETTLEMENT_DEADLINE.get(), stop._bounded(120)))
                        enter.set()
                return await original_marker(*a, **kw)

            stack.enter_context(patch.object(records, "set_open_read", side_effect=marker))
            task = asyncio.create_task(stop_node(session, comp_bio_user, nid))
            try:
                await asyncio.wait_for(enter.wait(), 4)
                try:
                    await asyncio.wait_for(finished.wait(), timeout=budget + 0.45)
                except TimeoutError:
                    pass
                done = finished.is_set()
            finally:
                await blocker.rollback()
                result = await asyncio.wait_for(task, 5)
        end = await nodes._fresh(nid)
        deletes = len(nodes._vm_deletes(cloud, fake))
        print(
            "CHECK call",
            cloud,
            phase,
            locked,
            "deadlines",
            deadline,
            "within budget",
            bool(done),
            result,
            "deletes",
            deletes,
            "key",
            bool(end.sync_private_key),
        )
        if locked:
            assert deletes == int(phase == "confirm")
            if phase == "confirm" and result == "stopped":
                from app.platform.work_node_inventory import released_record

                assert released_record(end) and not end.sync_private_key
            else:
                assert result == "stop_failed" and end.sync_private_key
            assert done, "Bound Stop still inside its read after the shorter call timeout, waiting for the journal row"
        else:
            assert done and result == "stopped" and deletes == 1 and not end.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("delayed", [False, True])
async def test_discovery_does_not_restart_budget(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    delayed,
):
    """Both steps individually fit. Together they exceed the read deadline."""
    import contextlib
    from app import database

    nodes = lifecycle_tests
    fake = lost_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        await mark(nid, "launch")
        stack.enter_context(fresh_runner())
        stack.enter_context(patch.object(life, "SETTLE_READ_TIMEOUT", 0.65))
        orig = records.set_open_read
        listing = adapter.inventory_instances
        calls = []

        async def pause(*a, **kw):
            value = await orig(*a, **kw)
            if kw["token"] and value and not calls:
                calls.append("opened")
                if delayed:
                    await asyncio.sleep(0.43)
            return value

        async def slow(*a, **kw):
            calls.append("inventory")
            await asyncio.sleep(0.38)
            return await listing(*a, **kw)

        with (
            patch.object(records, "set_open_read", side_effect=pause),
            patch.object(adapter, "inventory_instances", side_effect=slow),
        ):
            await lifecycle.advance_launches(adapter, database.async_session_factory)
        end = await nodes._fresh(nid)
        print("CHECK discovery", cloud, delayed, calls, bool(end.provider_instance_id))
        assert "opened" in calls
        if not delayed:
            assert "inventory" in calls and end.provider_instance_id
        else:
            assert not end.provider_instance_id


# Round 51: what an expired operation authorizes and the failure reason it records.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["marker", "request"])
@pytest.mark.parametrize("late", [False, True])
async def test_placement_deadline_reason(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    late,
):
    """The guarded write commits, but its result reaches the worker after placement ran out of time."""
    import contextlib
    from datetime import timedelta

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake) as adapter, contextlib.AsyncExitStack() as stack:
        stack.enter_context(patch.object(life, "start_readiness"))
        stack.enter_context(patch.object(life, "PLACEMENT_DEADLINE", timedelta(seconds=0.35 if late else 4)))
        name = "set_open_read" if phase == "marker" else "open_request"
        original = getattr(records, name)
        observed = []

        async def delay(*a, **kw):
            result = await original(*a, **kw)
            if (
                result
                and not observed
                and (phase == "request" or (kw["token"] and json.loads(kw["token"])["s"] == "send"))
            ):
                if late:
                    await asyncio.sleep(0.55)
                observed.append(True)
            return result

        stack.enter_context(patch.object(records, name, side_effect=delay))
        send = stack.enter_context(patch.object(adapter, "send_request", wraps=adapter.send_request))
        nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        end = await nodes._fresh(nid)
        print(
            "CHECK launch",
            cloud,
            phase,
            late,
            observed,
            send.await_count,
            len(fake.instances),
            end.status,
            end.failure_reason,
            end.failure_message,
        )
        if late:
            from app.platform.work_node_journal import read_journal

            journal = read_journal(end.provider_metadata)
            recovered = lifecycle.failure_for(
                lifecycle._placed_without_vm(journal), machine_type=end.machine_type, region="region"
            )
            print("CHECK recovery", cloud, phase, recovered, [r.reason for r in journal.requests])
        assert observed
        assert send.await_count == int(not late) and len(fake.instances) == int(not late)

        if late:
            assert end.status == "failed" and end.failure_reason == "unknown"
            assert "capacity" not in end.failure_message.lower()
            assert recovered is not None and recovered[0] == end.failure_reason
            assert "cloud refused" not in recovered[1].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("delay", ["none", "save_result", "before_commit"])
async def test_save_cutoff_without_lock(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, delay
):
    """The storage reply or the DB commit can cross the cutoff without waiting for any row lock.
    A late save must not authorize a delete during this attempt."""
    import contextlib
    from datetime import timedelta
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.services import work_node_stop as stop

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        events = []

        async def verified():
            events.append("verified")
            if delay == "save_result":
                await asyncio.sleep(0.6)

        for p in nodes._saved_then(verified):
            stack.enter_context(p)
        stack.enter_context(patch.object(stop, "SAVE_BUDGET", timedelta(seconds=4 if delay == "none" else 0.4)))
        write = records.write_stop_state
        commit = AsyncSession.commit

        async def before_commit(db):
            events.append("wrote")
            if delay == "before_commit":
                await asyncio.sleep(0.6)
            events.append("past cutoff" if records.expired() else "in time")
            return await commit(db)

        async def save(*a, **kw):
            if kw["state"].get("delete") == "requested":
                with patch.object(AsyncSession, "commit", new=before_commit):
                    return await write(*a, **kw)
            return await write(*a, **kw)

        stack.enter_context(patch.object(records, "write_stop_state", side_effect=save))
        result = await nodes._stop(comp_bio_user, nid)
        end = await nodes._fresh(nid)
        deletes = len(nodes._vm_deletes(cloud, fake))
        print("CHECK save", cloud, delay, events, result, end.stop_failure, deletes, bool(end.sync_private_key))
        assert "verified" in events
        if delay == "none":
            assert "in time" in events and result == "stopped" and deletes == 1 and not end.sync_private_key
        else:
            if delay == "before_commit":
                assert "wrote" in events
            assert result == "stop_failed" and deletes == 0 and end.sync_private_key
            assert end.stop_failure == "save_failed" and end.stop_attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["accepted", "gone"])
@pytest.mark.parametrize("locked", [False, True])
async def test_after_delete_timeout_reason(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    locked,
):
    """After a committed save and actual delete request, block the acceptance record or release proof."""
    import contextlib
    from datetime import timedelta
    from app.services import work_node_stop as stop
    from app import database
    from sqlalchemy import text

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        for p in nodes._saved_then():
            stack.enter_context(p)
        budget = 0.7 if locked else 5
        stack.enter_context(patch.object(stop, "FINAL_RECORD_RESERVE", stop.ATTEMPT_BUDGET - timedelta(seconds=budget)))
        target = "write_stop_state" if phase == "accepted" else "write_stop_part"
        origin = getattr(records, target)
        observed = []
        async with database.async_session_factory() as blocker:

            async def contend(*a, **kw):
                matching = kw["state"].get("delete") == "accepted" if phase == "accepted" else kw["key"] == "gone"
                if not matching or observed:
                    return await origin(*a, **kw)
                observed.append(True)
                if locked:
                    row = await blocker.execute(
                        text("SELECT id FROM compute_sessions WHERE id=:nid FOR UPDATE"), {"nid": nid}
                    )
                    assert row.scalar_one() == nid
                try:
                    return await asyncio.wait_for(origin(*a, **kw), budget + 1.0)
                finally:
                    await blocker.rollback()

            stack.enter_context(patch.object(records, target, side_effect=contend))
            result = await nodes._stop(comp_bio_user, nid)
        end = await nodes._fresh(nid)
        deletes = len(nodes._vm_deletes(cloud, fake))
        state = end.provider_metadata.get("stop", {})
        print(
            "CHECK delete",
            cloud,
            phase,
            locked,
            result,
            end.stop_failure,
            deletes,
            bool(end.sync_private_key),
            bool(state.get("save")),
            state.get("delete"),
            bool(state.get("gone")),
        )
        assert observed and deletes == 1 and state.get("save")
        if locked:
            assert result == "stop_failed" and end.sync_private_key and not state.get("gone")
            assert end.stop_failure == "delete_unconfirmed" and end.stop_attempts == 1
        else:
            assert result == "stopped" and not end.sync_private_key


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_late_save_result_is_not_committed(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud
):
    """A save proven only after its cutoff is checked before it is committed: no save is recorded as committed for
    deletion."""
    write = records.write_stop_state
    written: list[dict] = []

    async def recording(*a, **kw):
        written.append(dict(kw["state"]))
        return await write(*a, **kw)

    with patch.object(records, "write_stop_state", side_effect=recording):
        await test_save_cutoff_without_lock(
            session,
            comp_bio_user,
            seed_environment,
            seed_project,
            seed_session_credentials,
            seed_platform_config,
            cloud,
            "save_result",
        )
    assert not any(state.get("delete") == "requested" for state in written)


# Round 52: the final Stop decision is made on the freshly locked row.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "case", ["normal", "before", "wrong_vm", "after", "lost_reply", "after_no_lookup", "before_no_lookup"]
)
async def test_release_proof_ack(
    session, comp_bio_user, seed_environment, seed_project, seed_session_credentials, seed_platform_config, cloud, case
):
    """Use a real PostgreSQL commit and lose its acknowledgment. The same claimant can still read the row.
    Controls cover missing proof, mismatched VM and a normal reply."""
    import contextlib
    from app.platform.work_node_inventory import released_record

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session, cloud, fake, comp_bio_user, seed_environment["ready_version"].id, seed_project.id
        )
        for p in nodes._saved_then():
            stack.enter_context(p)
        orig = records.write_stop_part
        writes = []

        async def receipt(*a, **kw):
            if kw["key"] != "gone":
                return await orig(*a, **kw)
            writes.append(True)
            if case.startswith("before"):
                raise TimeoutError("proof write never committed")
            if case == "wrong_vm":
                kw["value"] = {**kw["value"], "instance_id": "other-instance"}
            committed = await orig(*a, **kw)
            assert committed
            if case == "normal":
                return committed
            if case == "lost_reply":
                raise ConnectionError("lost reply after commit")
            raise TimeoutError("timeout after commit")

        if case.endswith("no_lookup"):
            stack.enter_context(
                patch.object(
                    records, "read_stop_state", side_effect=ConnectionError("transient lookup outage"), create=True
                )
            )
        stack.enter_context(patch.object(records, "write_stop_part", side_effect=receipt))
        result = await nodes._stop(comp_bio_user, nid)
        end = await nodes._fresh(nid)
        deletes = len(nodes._vm_deletes(cloud, fake))
        state = end.provider_metadata.get("stop", {})
        valid = released_record(end) is not None
        work = bool(end.provider_metadata.get("file_work"))
        print(
            "CHECK receipt",
            cloud,
            case,
            "valid",
            valid,
            result,
            end.stop_failure,
            end.stop_attempts,
            "key",
            bool(end.sync_private_key),
            "work",
            work,
            "deletes",
            deletes,
        )
        assert writes == [True] and deletes == 1 and state.get("save")
        assert valid == (case in ("normal", "after", "lost_reply", "after_no_lookup"))
        if valid:
            assert result == "stopped" and end.status == "stopped" and not end.stop_failure
            assert not end.stop_attempts and not end.sync_private_key and end.stopped_at and work
        else:
            assert result == "stop_failed" and end.sync_private_key
            assert end.stop_attempts == 1 and end.stop_failure == "delete_unconfirmed"


# Round 53: one owner for the Stop attempt lifecycle (claim with attempt, external removal, retry exhaustion).


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["claim", "save"])
@pytest.mark.parametrize("previous", [0, 1, 2])
@pytest.mark.parametrize("minutes", [17, 51])
async def test_attempt_origin(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    previous,
    minutes,
):
    """Lose the worker right after it commits the claim, or after it reaches the save. Age the same attempt and resume through the background job."""
    import asyncio
    import contextlib
    from app import database
    from app.services import work_node_stop as stop
    from app.services.work_node_service import WorkNodeService
    from sqlalchemy import text

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake):
        nid = await nodes._launched_vm(
            session,
            cloud,
            fake,
            comp_bio_user,
            seed_environment["ready_version"].id,
            seed_project.id,
        )
        if previous:
            with patch.object(stop, "save_with_recovery", return_value=stop.SaveResult(False)):
                for _ in range(previous):
                    assert await nodes._stop(comp_bio_user, nid) == "stop_failed"
        prior = await nodes._fresh(nid)
        old_id = prior.provider_metadata.get("stop", {}).get("attempt", {}).get("id")
        cut = (
            patch.object(WorkNodeService, "_finish_stop", side_effect=asyncio.CancelledError)
            if phase == "claim"
            else patch.object(stop, "save_with_recovery", side_effect=asyncio.CancelledError)
        )
        with cut, pytest.raises(asyncio.CancelledError):
            await nodes._stop(comp_bio_user, nid)
        abandoned = await nodes._fresh(nid)
        assert abandoned.status == "stopping" and abandoned.stop_claimed_at and not nodes._vm_deletes(cloud, fake)
        at_claim = abandoned.provider_metadata.get("stop", {}).get("attempt", {})
        active = bool(
            at_claim.get("id")
            and at_claim["id"] != old_id
            and at_claim.get("started_at")
            and not at_claim.get("finished")
        )
        async with database.async_session_factory() as db:
            # Advance just the clocks, leaving the actual committed attempt untouched if it is absent.
            await db.execute(
                text("""UPDATE compute_sessions
              SET stop_claimed_at=stop_claimed_at-:elapsed * interval '1 minute',
                  provider_metadata=CASE WHEN :active THEN jsonb_set(provider_metadata,'{stop,attempt,started_at}', to_jsonb(CAST(provider_metadata#>>'{stop,attempt,started_at}' AS timestamptz)-:elapsed * interval '1 minute')) ELSE provider_metadata END
              WHERE id=:nid"""),
                {"nid": nid, "elapsed": minutes, "active": active},
            )
            await db.commit()
        with contextlib.ExitStack() as s:
            for p in nodes._saved_then():
                s.enter_context(p)
            await WorkNodeService._background_stop(nid, prior.organization_id, "stopping")
        end = await nodes._fresh(nid)
        latest = (end.provider_metadata or {})["stop"]["attempt"]
        resumed = latest["id"] == at_claim.get("id") and bool(latest.get("resumed"))
        print(
            "CHECK origin",
            cloud,
            minutes,
            phase,
            previous,
            "active",
            active,
            "resumed",
            resumed,
            end.status,
            end.stop_attempts,
            len(nodes._vm_deletes(cloud, fake)),
        )
        if previous == 2 and minutes >= 50:
            assert end.status == "stop_failed" and not nodes._vm_deletes(cloud, fake) and end.sync_private_key
        else:
            assert end.status == "stopped" and len(nodes._vm_deletes(cloud, fake)) == 1
        assert (end.stop_attempts or 0) == previous + int(minutes >= 50)
        assert active and resumed == (minutes < 50)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("receipt", ["ok", "timeout", "lost", "before"])
async def test_removed_release_ack(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    bound,
    receipt,
):
    """Same removal and PostgreSQL commit, with and without a binding. Only the acknowledgment varies."""
    import contextlib
    from app.platform.work_node_inventory import released_record

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(lifecycle, "start_readiness"))
            if not bound:
                if cloud == "gcp":
                    stack.enter_context(initial_timeout(fake, 4242))
                else:
                    fake.run_behaviors = [("lost", TimeoutError("launch reply lost"))]
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        assert bool((await nodes._fresh(nid)).provider_instance_id) == bound
        operator_remove(cloud, fake)
        count = len(nodes._vm_deletes(cloud, fake))
        write = records.write_stop_part
        writes = []

        async def receipt_at_gone(*a, **kw):
            if kw["key"] != "gone":
                return await write(*a, **kw)
            writes.append(True)
            if receipt == "before":
                raise TimeoutError("never committed")
            committed = await write(*a, **kw)
            assert committed
            if receipt == "timeout":
                raise TimeoutError("reply timed out after commit")
            if receipt == "lost":
                raise ConnectionError("reply lost after commit")
            return committed

        with patch.object(records, "write_stop_part", side_effect=receipt_at_gone):
            try:
                status = await stop_node(session, comp_bio_user, nid)
            except (ConnectionError, TimeoutError) as exc:
                status = type(exc).__name__
        end = await nodes._fresh(nid)
        gap = end.provider_metadata.get("file_work", {}).get("evidence_gap")
        valid = released_record(end) is not None
        print(
            "CHECK removal",
            cloud,
            bound,
            receipt,
            status,
            end.status,
            "valid",
            valid,
            "held",
            bool(end.stop_claimed_at),
            "key",
            bool(end.sync_private_key),
            "gap",
            gap,
        )
        assert writes == [True] and len(nodes._vm_deletes(cloud, fake)) == count
        assert valid == (receipt != "before")
        if valid:
            assert (
                status == end.status == "stopped"
                and gap == "vm_removed_before_save"
                and not end.sync_private_key
                and not end.stop_attempts
            )
        else:
            assert status == end.status == "stop_failed" and end.sync_private_key and end.stop_attempts == 1
        assert not end.stop_claimed_at


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("phase", ["during_save", "before_gone", "after_gone"])
@pytest.mark.parametrize("restart", [False, True])
async def test_final_retry_reason(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    phase,
    restart,
):
    """After two save failures, compare a timeout with a crash at exactly the same point and an expired handoff."""
    import asyncio
    import contextlib
    from app import database
    from app.services import work_node_stop as stop
    from app.services.work_node_service import (
        WorkNodeService,
        MAX_BACKGROUND_STOP_ATTEMPTS,
    )
    from app.platform.work_node_inventory import released_record
    from sqlalchemy import text

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session,
            cloud,
            fake,
            comp_bio_user,
            seed_environment["ready_version"].id,
            seed_project.id,
        )
        with patch.object(stop, "save_with_recovery", return_value=stop.SaveResult(False)):
            for _ in range(MAX_BACKGROUND_STOP_ATTEMPTS - 1):
                assert await nodes._stop(comp_bio_user, nid) == "stop_failed"
        prior = await nodes._fresh(nid)
        assert prior.stop_failure == "save_failed" and prior.stop_attempts == MAX_BACKGROUND_STOP_ATTEMPTS - 1
        hits = []

        def interrupt():
            hits.append(True)
            if restart:
                raise asyncio.CancelledError
            raise TimeoutError("timed out")

        async def save():
            if phase == "during_save":
                interrupt()

        for p in nodes._saved_then(save):
            stack.enter_context(p)
        orig = records.write_stop_part

        async def at_gone(*a, **kw):
            if kw["key"] != "gone":
                return await orig(*a, **kw)
            if phase == "before_gone":
                interrupt()
            success = await orig(*a, **kw)
            assert success
            if phase == "after_gone":
                interrupt()
            return success

        with patch.object(records, "write_stop_part", side_effect=at_gone):
            if restart:
                with pytest.raises(asyncio.CancelledError):
                    await WorkNodeService._background_stop(nid, prior.organization_id, "stop_failed")
            else:
                await WorkNodeService._background_stop(nid, prior.organization_id, "stop_failed")
        assert hits == [True]
        if restart:
            snapshot = await nodes._fresh(nid)
            assert snapshot.status == "stopping"
            async with database.async_session_factory() as db:
                await db.execute(
                    text("""UPDATE compute_sessions
                  SET stop_claimed_at=now()-interval '17 minutes',
                      provider_metadata=jsonb_set(provider_metadata,'{stop,attempt,started_at}', to_jsonb(now()-interval '51 minutes'))
                  WHERE id=:nid"""),
                    {"nid": nid},
                )
                await db.commit()
            await WorkNodeService._background_stop(nid, prior.organization_id, "stopping")
        end = await nodes._fresh(nid)
        state = (end.provider_metadata or {})["stop"]
        deletes = len(nodes._vm_deletes(cloud, fake))
        print(
            "CHECK final",
            cloud,
            phase,
            restart,
            end.status,
            end.stop_failure,
            end.stop_attempts,
            state.get("delete"),
            bool(released_record(end)),
            deletes,
        )
        assert deletes == int(phase != "during_save")
        if phase == "after_gone":
            assert (
                released_record(end)
                and end.status == "stopped"
                and end.stop_attempts == MAX_BACKGROUND_STOP_ATTEMPTS - 1
                and not end.sync_private_key
            )
        else:
            assert (
                end.status == "stop_failed"
                and end.stop_attempts == MAX_BACKGROUND_STOP_ATTEMPTS
                and end.sync_private_key
            )
            if phase == "before_gone":
                assert state["save"] and state["delete"] == "accepted" and not state.get("gone")
                assert end.stop_failure == "delete_unconfirmed"
            else:
                assert end.stop_failure == "save_failed"


# Round 54: takeover decisions on the facts read under the lock.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("age_seconds", [35 * 60, 50 * 60 - 1, 51 * 60])
async def test_claim_lock_clock(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    age_seconds,
):
    """Take the row lock first, then let the claimant wait across minute 50. Only the clock is advanced."""
    import asyncio
    import contextlib
    from datetime import datetime, timedelta
    from app import database
    from sqlalchemy import text
    from app.services import work_node_stop as stop, work_node_service as service

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        nid = await nodes._launched_vm(
            session,
            cloud,
            fake,
            comp_bio_user,
            seed_environment["ready_version"].id,
            seed_project.id,
        )
        await nodes._competing_attempt(nid, started_ago=timedelta(seconds=age_seconds), attempts=2)
        prior = await nodes._fresh(nid)
        started = datetime.fromisoformat((prior.provider_metadata or {})["stop"]["attempt"]["started_at"])
        current = started + timedelta(seconds=age_seconds)

        class TestClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return current

        for p in nodes._saved_then():
            stack.enter_context(p)
        stack.enter_context(patch.object(service, "datetime", TestClock))
        stack.enter_context(patch.object(stop, "datetime", TestClock))
        async with database.async_session_factory() as blocker:
            await blocker.execute(
                text("SELECT id FROM compute_sessions WHERE id=:id FOR UPDATE"),
                {"id": nid},
            )
            task = asyncio.create_task(service.WorkNodeService._background_stop(nid, prior.organization_id, "stopping"))
            try:
                async with asyncio.timeout(5):
                    while not (
                        await blocker.execute(
                            text(
                                "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))"
                            )
                        )
                    ).scalar():
                        await blocker.execute(text("SELECT pg_stat_clear_snapshot()"))
                        await asyncio.sleep(0.01)
                current += timedelta(seconds=2)
            finally:
                await blocker.rollback()
                await asyncio.wait_for(task, timeout=10)
        after = await nodes._fresh(nid)
        deletes = len(nodes._vm_deletes(cloud, fake))
        print(
            "CHECK lock",
            cloud,
            age_seconds,
            after.status,
            after.stop_attempts,
            after.stop_failure,
            bool(after.stop_claimed_at),
            deletes,
        )
        if age_seconds + 2 >= 50 * 60:
            assert (
                after.status == "stop_failed"
                and after.stop_attempts == 3
                and after.stop_failure == "save_failed"
                and after.sync_private_key
                and not deletes
            )
        else:
            assert (
                after.status == "stopped" and after.stop_attempts == 2 and not after.sync_private_key and deletes == 1
            )
        assert not after.stop_claimed_at


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("case", ["resumed", "expired", "exhausted", "unbound"])
async def test_stop_takeover_evidence(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    case,
):
    """The same expired attempt in the audit, retry and final outcome, checked on a fresh session."""
    import contextlib
    from datetime import timedelta
    from sqlalchemy import select
    from app import database
    from app.models.audit_log import AuditLog
    from app.services.work_node_service import WorkNodeService
    from app.platform.work_node_inventory import vm_evidence

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake), contextlib.AsyncExitStack() as stack:
        if case == "unbound":
            with contextlib.ExitStack() as s:
                s.enter_context(patch.object(lifecycle, "start_readiness"))
                if cloud == "gcp":
                    s.enter_context(initial_timeout(fake, 4242))
                else:
                    fake.run_behaviors = [("lost", TimeoutError("no launch response"))]
                nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        else:
            nid = await nodes._launched_vm(
                session,
                cloud,
                fake,
                comp_bio_user,
                seed_environment["ready_version"].id,
                seed_project.id,
            )
        prior = 2 if case in ("exhausted", "unbound") else 0
        await nodes._competing_attempt(
            nid,
            started_ago=timedelta(minutes=35 if case == "resumed" else 51),
            attempts=prior,
        )
        before = await nodes._fresh(nid)
        assert vm_evidence(before) == ("unbound_launch" if case == "unbound" else "bound")
        old = (before.provider_metadata or {})["stop"]["attempt"]["id"]
        for p in nodes._saved_then():
            stack.enter_context(p)
        await WorkNodeService._background_stop(nid, before.organization_id, "stopping")
        after = await nodes._fresh(nid)
        async with database.async_session_factory() as db:
            actions = (
                (
                    await db.execute(
                        select(AuditLog.details_json).where(
                            AuditLog.entity_type == "work_node",
                            AuditLog.entity_id == nid,
                            AuditLog.action == "stop_failed",
                        )
                    )
                )
                .scalars()
                .all()
            )
        expired = [row["attempt_id"] for row in actions if row.get("reason") == "attempt_expired"]
        new = (after.provider_metadata or {})["stop"]["attempt"]["id"]
        deletes = len(nodes._vm_deletes(cloud, fake))
        print(
            "CHECK expiry",
            cloud,
            case,
            after.status,
            after.stop_failure,
            after.stop_attempts,
            expired,
            old,
            new,
            deletes,
        )
        assert after.stop_attempts == prior + int(case != "resumed") and not after.stop_claimed_at
        if prior == 2:
            assert after.status == "stop_failed" and not deletes and after.sync_private_key
            assert after.stop_failure == ("state_unknown" if case == "unbound" else "save_failed")
        else:
            assert after.status == "stopped" and deletes == 1 and not after.sync_private_key
        assert (new != old) == (case == "expired")
        assert expired == ([] if case == "resumed" else [old])


# Round 55: an expired Stop's outcome uses the shared VM identity authorization.


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("identity", ["bound", "partial", "second", "open", "deleted"])
@pytest.mark.parametrize("expired", [False, True])
async def test_stop_identity_at_exhaustion(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    identity,
    expired,
):
    """Same evidence on the last allowed attempt in a live Stop and after takeover. Inspect the API's actual message and SSH fields."""
    from datetime import timedelta
    from sqlalchemy import text
    from app import database
    from app.services.work_node_service import WorkNodeService
    from app.services import work_node_stop as stop
    from app.api.work_nodes import _work_node_response
    from app.platform.work_node_inventory import vm_evidence
    from app.platform.work_node_evidence import covers_bound
    from app.platform.work_node_journal import read_journal

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake):
        with patch.object(lifecycle, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        if identity != "partial":
            assert await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        await nodes._seed(session, working_bucket_name="bioaf-working")
        row = await nodes._fresh(nid)
        if identity == "partial":
            # Existing installations can have only the name. No provider read can recover the ID here.
            async with database.async_session_factory() as db:
                await db.execute(
                    text("UPDATE compute_sessions SET provider_instance_id=NULL WHERE id=:id"),
                    {"id": nid},
                )
                await db.commit()
            fake.instances.clear()
            if cloud == "gcp":
                fake.operations.clear()
        if identity == "second":
            other = "9999" if cloud == "gcp" else "i-00000000000009999"
            key = read_journal(row.provider_metadata).requests[0].key
            assert await records.update_journal(
                database.async_session_factory,
                node_id=nid,
                org_id=row.organization_id,
                attempt_id=row.launch_attempt_id,
                change=lifecycle._evidence_change([(key, other)], []),
            )
        if identity == "deleted":
            assert await records.update_journal(
                database.async_session_factory,
                node_id=nid,
                org_id=row.organization_id,
                attempt_id=row.launch_attempt_id,
                change=lifecycle._evidence_change([], [row.provider_instance_id]),
            )
        if identity == "open":
            assert await records.set_open_read(
                database.async_session_factory,
                node_id=nid,
                org_id=row.organization_id,
                attempt_id=row.launch_attempt_id,
                held=None,
                token=nodes._foreign_marker("bound"),
            )
        await nodes._competing_attempt(nid, started_ago=timedelta(minutes=51 if expired else 35), attempts=2)
        before = await nodes._fresh(nid)
        assert vm_evidence(before) == ("partial" if identity == "partial" else "bound")
        assert covers_bound(
            read_journal(before.provider_metadata),
            str(before.provider_instance_id or ""),
        ) == (identity in ("bound", "deleted"))
        import contextlib

        with (
            patch.object(stop, "save_with_recovery", return_value=stop.SaveResult(False)) as save,
            (
                patch.object(lifecycle, "runner_may_still_run", return_value=True)
                if identity == "open"
                else contextlib.nullcontext()
            ),
        ):
            await WorkNodeService._background_stop(nid, row.organization_id, "stopping")
        async with database.async_session_factory() as db:
            after = await WorkNodeService.get_work_node(db, nid, org_id=row.organization_id)
            resp = _work_node_response(after)
        print(
            "CHECK takeover",
            cloud,
            identity,
            expired,
            resp.status,
            resp.stop_failure,
            "attempts",
            after.stop_attempts,
            "url",
            bool(resp.access_url),
            "saves",
            save.await_count,
        )
        assert (
            after.sync_private_key
            and resp.status == "stop_failed"
            and not after.stop_claimed_at
            and after.stop_attempts == 3
        )
        assert not nodes._vm_deletes(cloud, fake)
        assert save.await_count == int(identity == "bound" and not expired)
        assert resp.stop_failure == ("save_failed" if identity == "bound" else "state_unknown")


# Round 56: one complete identity decision (row reading and persisted evidence together).


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "identity",
    [
        "bound",
        "no_name",
        "zone",
        "location",
        "missing_answer",
        *sorted(lifecycle_tests._CONTRACT_CHANGES),
        *sorted(lifecycle_tests._REQUEST_CHANGES),
    ],
)
@pytest.mark.parametrize("expired", [False, True])
async def test_stop_contract_at_exhaustion(
    session,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    cloud,
    identity,
    expired,
):
    """Compare the current worker and the successor at the retry limit, using the existing launch contract"""
    from datetime import timedelta
    from sqlalchemy import text
    from app import database
    from app.services.work_node_service import WorkNodeService
    from app.services import work_node_stop as stop
    from app.api.work_nodes import _work_node_response
    from app.platform.work_node_inventory import vm_evidence, binding_of

    nodes = lifecycle_tests
    fake = make_cloud(cloud)
    async with nodes._cloud(session, cloud, fake):
        with patch.object(lifecycle, "start_readiness") as ready:
            nid = await nodes._launch(comp_bio_user, seed_environment["ready_version"].id, seed_project.id)
        nodes._boot(cloud, fake)
        assert await lifecycle.observe_readiness(*ready.call_args.args, **ready.call_args.kwargs) == "running"
        await nodes._seed(session, working_bucket_name="bioaf-working")
        row = await nodes._fresh(nid)
        assert row.access_url and row.gce_instance_name and row.provider_instance_id
        if identity in nodes._CONTRACT_CHANGES:
            await nodes._change_contract(nid, identity)
        elif identity in nodes._REQUEST_CHANGES:
            await nodes._change_requests(nid, identity)
        elif identity != "bound":
            change = {
                "no_name": "gce_instance_name=NULL",
                "zone": "gce_zone='other-zone'",
                "location": "gce_project_id='other-location'",
                "missing_answer": "provider_metadata=provider_metadata #- '{launch_journal,answer}'",
            }[identity]
            async with database.async_session_factory() as db:
                await db.execute(
                    text(f"UPDATE compute_sessions SET {change} WHERE id=:id"),
                    {"id": nid},
                )
                await db.commit()
            if identity == "no_name":
                # The provider cannot currently refill the missing binding.
                fake.instances.clear()
                if cloud == "gcp":
                    fake.operations.clear()
        await nodes._competing_attempt(nid, started_ago=timedelta(minutes=51 if expired else 35), attempts=2)
        before = await nodes._fresh(nid)
        evidence = vm_evidence(before)
        assert evidence == (
            "bound" if identity == "bound" else "unbound_launch" if identity == "no_name" else "unresolved"
        )
        with patch.object(stop, "save_with_recovery", return_value=stop.SaveResult(False)) as save:
            await WorkNodeService._background_stop(nid, row.organization_id, "stopping")
        async with database.async_session_factory() as db:
            after = await WorkNodeService.get_work_node(db, nid, org_id=row.organization_id)
            resp = _work_node_response(after)
        print(
            "CHECK takeover",
            cloud,
            identity,
            expired,
            resp.status,
            resp.stop_failure,
            "attempts",
            after.stop_attempts,
            "url",
            bool(resp.access_url),
            "saves",
            save.await_count,
            "binding",
            evidence,
            binding_of(before).get("conflict"),
        )
        assert (
            after.sync_private_key
            and resp.status == "stop_failed"
            and not after.stop_claimed_at
            and after.stop_attempts == 3
        )
        assert not nodes._vm_deletes(cloud, fake)
        assert save.await_count == int(identity == "bound" and not expired)
        assert resp.stop_failure == ("save_failed" if identity == "bound" else "state_unknown")
