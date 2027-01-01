"""A Pipeline Run's diagnostics survive its head pod, on either cloud, through the selected storage.

The real Kubernetes branch runs with controlled Kubernetes clients and the real GCS or S3 storage
adapter over an in-memory provider. The cloud is selected through the cloud policy (the bootstrap
cloud setting), not by handing in an S3-shaped mock. Google's storage and logging clients are
replaced with traps: on EKS neither may be constructed, even with stale Google settings present.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from kubernetes.client.rest import ApiException

from app.adapters import registry
from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.config import settings
from app.platform import cloud_provider
from app.platform.run_diagnostics_layout import pipeline_log_key, report_key, trace_key
from app.settings_contract import ComputeMode
from tests.support.bound_cluster import verified_connection, with_identity
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3

pytestmark = pytest.mark.asyncio

RAW = "bioaf-raw-diag"
RUN_ID = 7
JOB = "bioaf-pipeline-7-1765700000"
NS = "bioaf-pipelines"
JOB_UID = "job-uid-7"
POD_LOG = b"N E X T F L O W  ~  version 25.04\nexecutor >  k8s (3)\n\xc3\xa9 done\n"
REPORT = "<html><head></head><body><h1>Nextflow report</h1></body></html>"
TRACE = (
    "task_id\thash\tnative_id\tname\tstatus\texit\tsubmit\tduration\trealtime\t%cpu\tpeak_rss\tattempt\n"
    "1\tab/cd\tnf-1\tFASTQC (s1)\tCOMPLETED\t0\t-\t1m\t50s\t95.0%\t1.5 GB\t1\n"
    "2\tef/gh\tnf-2\tSTAR (s1)\tFAILED\t143\t-\t2m\t1m 50s\t180.0%\t3 GB\t1\n"
)


class _Trap:
    """A Google client constructor that records every construction and refuses to work."""

    def __init__(self):
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("a Google client was constructed")


@pytest.fixture(params=["gcp", "aws"])
def cloud(request, monkeypatch, mode_adapter_factory):
    """The selected cloud, its real storage adapter over a fake, and Google client traps."""
    monkeypatch.setattr(settings, "cloud_provider", request.param)
    cloud_provider.reset_resolved_backends()
    backend = registry._resolve_storage_backend("kubernetes")
    storage_cls = type(registry._create_storage_adapter(backend))
    assert (request.param, backend) in {("gcp", "gcs"), ("aws", "s3")}

    async def creds():
        return None

    if backend == "s3":
        storage = mode_adapter_factory(storage_cls, org_slug="t", mode=ComputeMode.KUBERNETES)
        storage._region = "us-east-1"
        fake = FakeS3(versioning=True)
        monkeypatch.setattr(storage, "_get_s3_client", lambda credentials=None, **_: fake)
    else:
        storage = mode_adapter_factory(storage_cls, mode=ComputeMode.KUBERNETES)
        fake = FakeGcs(versioning=True)
        monkeypatch.setattr(storage, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    monkeypatch.setattr(storage, "_get_credentials", creds)
    monkeypatch.setattr(registry, "_storage_adapter", storage)

    storage_trap, logging_trap = _Trap(), _Trap()
    monkeypatch.setattr("google.cloud.storage.Client", storage_trap)
    monkeypatch.setattr("google.cloud.logging.Client", logging_trap)
    yield SimpleNamespace(
        name=request.param, storage=storage, fake=fake, storage_trap=storage_trap, logging_trap=logging_trap
    )
    cloud_provider.reset_resolved_backends()


def _stored(cloud, key: str) -> bytes | None:
    obj = cloud.fake.objects.get((RAW, key))
    return None if obj is None else obj.data


def _seed(cloud, key: str, data: bytes) -> None:
    cloud.fake.put(RAW, key, data)


def _pod(name: str, *, owner_uid: str | None = JOB_UID):
    # Owner-approved change (review round 4, finding 7): a Job's pod names its Job as its one controller, as the
    # API server writes it; the head pod rule (head_pod.controlling_job) requires that.
    owners = [SimpleNamespace(kind="Job", uid=owner_uid, name=JOB, controller=True)] if owner_uid else []
    terminated = SimpleNamespace(exit_code=1, reason="Error", message="")
    status = SimpleNamespace(name="pipeline", state=SimpleNamespace(terminated=terminated, waiting=None))
    return SimpleNamespace(
        # Owner-approved change (review round 6, finding 5): the pod carries its own UID, as the API writes it; the
        # head pod rule (head_pod.is_head_of) requires the pod's name and UID.
        metadata=SimpleNamespace(name=name, uid=f"uid-{name}", owner_references=owners, deletion_timestamp=None),
        status=SimpleNamespace(phase="Failed", container_statuses=[status], init_container_statuses=[]),
    )


def _job(run_label: str = str(RUN_ID), uid: str = JOB_UID):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=JOB, uid=uid, labels={"bioaf.io/pipeline-run": run_label}, deletion_timestamp=None
        )
    )


class _Cluster:
    """Controlled Kubernetes clients: a Job, its pods and their logs."""

    def __init__(self, pods=None, job=None, logs: bytes = POD_LOG):
        self.pods = [_pod(f"{JOB}-abcde")] if pods is None else pods
        self.job = _job() if job is None else job
        self.logs = logs
        self.list_error: Exception | None = None
        self.core = MagicMock()
        self.core.list_namespaced_pod.side_effect = self._list
        self.core.read_namespaced_pod_log.side_effect = self._read_log
        self.batch = MagicMock()
        self.batch.read_namespaced_job.side_effect = self._read_job
        self.log_reads: list[str] = []

    def _list(self, namespace, label_selector, **_kw):
        if self.list_error is not None:
            raise self.list_error
        assert label_selector == f"job-name={JOB}"
        return SimpleNamespace(items=list(self.pods))

    def _read_log(self, name, namespace, container, **_kw):
        assert container == "pipeline"
        self.log_reads.append(name)
        return self.logs

    def _read_job(self, name, namespace, **_kw):
        if self.job is None or name != JOB:
            raise ApiException(status=404, reason="Not Found")
        return self.job


def _adapter(mode_adapter_factory, monkeypatch, cluster: _Cluster, cfg: dict | None = None):
    adapter = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    adapter._namespace_ready = True
    adapter._cluster_config = {"raw_bucket_name": RAW} if cfg is None else cfg
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: cluster.core)
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", lambda: cluster.batch)
    # Owner-approved change (review round 8, finding 2): live reads and capture need a client positively on the
    # cluster the settings name (its endpoint and CA), as a deployed installation has.
    verified_connection(adapter)
    return adapter


def _stale_google(cloud) -> dict:
    """On EKS, leftover Google settings from another installation must not select a Google path."""
    if cloud.name == "aws":
        return {"raw_bucket_name": RAW, "gcp_project_id": "stale-project", "gcp_service_account_key": "{}"}
    # The optional Cloud Logging source is disabled (no project) so it cannot mask the storage path.
    return {"raw_bucket_name": RAW}


def _assert_no_google(cloud) -> None:
    assert cloud.storage_trap.calls == 0
    if cloud.name == "aws":
        assert cloud.logging_trap.calls == 0


async def test_launch_names_the_exact_raw_destinations(cloud, mode_adapter_factory, monkeypatch):
    from app.adapters.job_specs import NextflowJobSpec

    adapter = _adapter(
        mode_adapter_factory,
        monkeypatch,
        _Cluster(),
        _stale_google(cloud) | {"results_bucket_name": "bioaf-results-diag"},
    )
    spec = NextflowJobSpec(
        run_id=RUN_ID,
        pipeline_key="nf-core/rnaseq",
        pipeline_source="nf-core/rnaseq",
        pipeline_version="3.14.0",
        parameters={},
        sample_sheet="sample\n",
        experiment_id=3,
    )
    launch = adapter._resolve_nextflow_launch(
        spec, JOB, False, cloud.name == "aws", cloud.storage, cfg=adapter._cluster_config
    )
    command = launch.command[2]
    assert cloud.storage.build_uri(RAW, report_key(JOB)) in command
    assert cloud.storage.build_uri(RAW, trace_key(JOB)) in command
    _assert_no_google(cloud)


async def test_saved_log_report_and_trace_are_read_after_the_pod_is_gone(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster()
    live = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await live.persist_job_logs(JOB, run_id=RUN_ID) is True
    assert _stored(cloud, pipeline_log_key(JOB)) == POD_LOG
    assert cloud.fake.objects[(RAW, pipeline_log_key(JOB))].content_type == "text/plain"

    # Nextflow wrote these itself, at the launch destinations.
    _seed(cloud, report_key(JOB), REPORT.encode())
    _seed(cloud, trace_key(JOB), TRACE.encode())

    # The Job's TTL removed the Job and its pod; the backend restarted (new adapter instances).
    cluster.pods, cluster.job = [], None
    after = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await after.get_job_logs(JOB, run_id=RUN_ID) == POD_LOG.decode()
    assert await after.get_job_report(JOB) == REPORT
    progress = await after.get_job_progress(JOB)
    assert [(p.name, p.status) for p in progress.processes] == [("FASTQC (s1)", "completed"), ("STAR (s1)", "failed")]
    assert progress.percent_complete == 50.0
    _assert_no_google(cloud)


async def test_a_failed_pod_listing_still_reads_the_saved_log(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, pipeline_log_key(JOB), POD_LOG)
    cluster = _Cluster()
    cluster.list_error = TimeoutError("list timed out")
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID) == POD_LOG.decode()
    _assert_no_google(cloud)


async def test_an_unreachable_cluster_still_reads_the_saved_log(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, pipeline_log_key(JOB), POD_LOG)
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))

    def unreachable():
        raise ConnectionError("cluster endpoint unreachable")

    monkeypatch.setattr(adapter, "_get_k8s_core_client", unreachable)
    monkeypatch.setattr(adapter, "_get_k8s_batch_client", unreachable)
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID) == POD_LOG.decode()


async def test_the_live_pod_answers_first_including_an_empty_log(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, pipeline_log_key(JOB), b"an older saved copy")
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(logs=b""), _stale_google(cloud))
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID) == ""


async def test_a_pod_the_job_does_not_own_is_never_read(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, pipeline_log_key(JOB), POD_LOG)
    cluster = _Cluster(pods=[_pod(f"{JOB}-zzzzz", owner_uid="someone-else")])
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID) == POD_LOG.decode()
    assert cluster.log_reads == []
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID) is False


async def test_two_pods_of_one_job_are_ambiguous_and_neither_is_picked(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster(pods=[_pod(f"{JOB}-aaaaa"), _pod(f"{JOB}-bbbbb")])
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID) is False
    assert cluster.log_reads == []
    assert _stored(cloud, pipeline_log_key(JOB)) is None


async def test_a_job_of_another_run_under_the_recorded_name_refuses_every_source(
    cloud, mode_adapter_factory, monkeypatch
):
    """A recycled run id launched in the same second: the name no longer identifies this run."""
    _seed(cloud, pipeline_log_key(JOB), b"the other run's log")
    cluster = _Cluster(job=_job(run_label="99"))
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    logs = await adapter.get_job_logs(JOB, run_id=RUN_ID)
    assert "the other run's log" not in logs
    assert cluster.log_reads == []
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID) is False
    assert _stored(cloud, pipeline_log_key(JOB)) == b"the other run's log"


async def test_a_different_saved_log_is_preserved_not_overwritten(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, pipeline_log_key(JOB), b"an earlier capture")
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID) is False
    assert _stored(cloud, pipeline_log_key(JOB)) == b"an earlier capture"


async def test_a_repeated_capture_of_the_same_log_succeeds(cloud, mode_adapter_factory, monkeypatch):
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID) is True
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID) is True


@pytest.mark.parametrize("raw", ["", "null", None])
async def test_unconfigured_raw_writes_and_reads_nothing(cloud, mode_adapter_factory, monkeypatch, raw):
    cluster = _Cluster()
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, {"raw_bucket_name": raw})
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID) is False
    assert cloud.fake.objects == {}
    assert await adapter.get_job_report(JOB) == ""
    progress = await adapter.get_job_progress(JOB)
    assert (progress.percent_complete, progress.processes) == (0.0, [])
    cluster.pods, cluster.job = [], None
    assert "No logs available" in await adapter.get_job_logs(JOB, run_id=RUN_ID)


async def test_no_source_at_all_keeps_the_existing_no_log_outcome(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster(pods=[], job=None)
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    logs = await adapter.get_job_logs(JOB, run_id=RUN_ID)
    assert logs.startswith(f"No logs available for job {JOB}")


async def test_a_log_above_64_mib_is_saved_and_shown_whole(cloud, mode_adapter_factory, monkeypatch):
    """No cutoff until real GCP sizes are measured (owner decision, 2026-12-14): what is saved is
    what the run page shows after cleanup, whatever its size."""
    big = b"x" * (64 * 1024 * 1024) + b"\n"
    cluster = _Cluster(logs=big)
    live = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await live.persist_job_logs(JOB, run_id=RUN_ID) is True
    cluster.pods, cluster.job = [], None
    after = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    shown = await after.get_job_logs(JOB, run_id=RUN_ID)
    assert len(shown) == len(big)


async def test_a_trace_above_200000_rows_still_gives_progress(cloud, mode_adapter_factory, monkeypatch):
    header = TRACE.splitlines(keepends=True)[0]
    rows = "".join(f"{i}\tab/cd\tnf-{i}\tT ({i})\tCOMPLETED\t0\t-\t-\t1s\t1%\t1 MB\t1\n" for i in range(200_001))
    _seed(cloud, trace_key(JOB), (header + rows).encode())
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    progress = await adapter.get_job_progress(JOB)
    assert len(progress.processes) == 200_001


async def test_a_trace_that_is_not_text_gives_no_progress(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, trace_key(JOB), b"task_id\tstatus\n\xff\xfe\xfd\n")
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    progress = await adapter.get_job_progress(JOB)
    assert progress.processes == []


async def test_eks_never_queries_cloud_logging_even_with_a_project_id(cloud, mode_adapter_factory, monkeypatch):
    if cloud.name != "aws":
        pytest.skip("EKS only")
    cluster = _Cluster(pods=[], job=None)
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    await adapter.get_job_logs(JOB, run_id=RUN_ID)
    assert cloud.logging_trap.calls == 0


NO_LOGS = f"No logs available for job {JOB} (the pod is gone and no saved log was found)"


async def test_the_no_log_message_is_the_same_neutral_text_on_both_clouds(cloud, mode_adapter_factory, monkeypatch):
    """Owner-approved wording (2026-12-14): it names no provider-specific source."""
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(pods=[], job=None), _stale_google(cloud))
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID) == NO_LOGS


async def test_a_job_of_another_run_gets_the_same_neutral_text(cloud, mode_adapter_factory, monkeypatch):
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(job=_job(run_label="99")), _stale_google(cloud))
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID) == NO_LOGS


async def test_reads_use_the_freshly_loaded_raw_setting(cloud, mode_adapter_factory, monkeypatch):
    """A changed RAW setting is read before each retained read, as the launch reads it."""
    _seed(cloud, report_key(JOB), REPORT.encode())
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), {"raw_bucket_name": "bioaf-raw-old"})

    async def refreshed():
        adapter._cluster_config = {"raw_bucket_name": RAW}

    monkeypatch.setattr(adapter, "_ensure_cluster_config_fresh", refreshed)
    assert await adapter.get_job_report(JOB) == REPORT


# -- attribution of the saved log to one launch (review finding 1) -------------------------------


async def test_a_reused_run_id_and_job_name_never_shows_the_earlier_launchs_log(
    cloud, mode_adapter_factory, monkeypatch
):
    """Same run id and full Job name, a different Job UID (a recycled id launched in the same second)."""
    earlier = _Cluster(
        job=_job(uid="uid-earlier"), pods=[_pod(f"{JOB}-old", owner_uid="uid-earlier")], logs=b"earlier log"
    )
    first = _adapter(mode_adapter_factory, monkeypatch, earlier, _stale_google(cloud))
    assert await first.persist_job_logs(JOB, run_id=RUN_ID, job_uid="uid-earlier") is True

    later = _Cluster(job=_job(uid="uid-later"), pods=[_pod(f"{JOB}-new", owner_uid="uid-later")], logs=b"later log")
    second = _adapter(mode_adapter_factory, monkeypatch, later, _stale_google(cloud))
    assert await second.get_job_logs(JOB, run_id=RUN_ID, job_uid="uid-later") == "later log"
    assert await second.persist_job_logs(JOB, run_id=RUN_ID, job_uid="uid-later") is False  # earlier bytes kept
    assert _stored(cloud, pipeline_log_key(JOB)) == b"earlier log"

    later.pods, later.job = [], None  # cleanup, then a restart
    after = _adapter(mode_adapter_factory, monkeypatch, later, _stale_google(cloud))
    assert await after.get_job_logs(JOB, run_id=RUN_ID, job_uid="uid-later") == NO_LOGS
    # The earlier launch still reads its own log.
    assert await after.get_job_logs(JOB, run_id=RUN_ID, job_uid="uid-earlier") == "earlier log"


async def test_a_live_job_with_another_uid_than_recorded_is_not_read(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster(job=_job(uid="uid-other"), pods=[_pod(f"{JOB}-x", owner_uid="uid-other")])
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) == NO_LOGS
    assert cluster.log_reads == []
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) is False


async def test_the_saved_log_records_its_launch(cloud, mode_adapter_factory, monkeypatch):
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) is True
    stored = cloud.fake.objects[(RAW, pipeline_log_key(JOB))]
    assert stored.metadata == {
        "bioaf-job-uid": JOB_UID,
        "bioaf-run-id": str(RUN_ID),
        "bioaf-report-version": "absent",
        "bioaf-trace-version": "absent",
    }


@pytest.mark.parametrize(
    "metadata,readable",
    [
        (None, True),  # saved before launches were recorded: a historical run keeps reading it
        ({"bioaf-run-id": str(RUN_ID), "bioaf-job-uid": "uid-captured"}, True),  # captured after upgrade
        ({"bioaf-run-id": "99", "bioaf-job-uid": "uid-captured"}, False),  # another run's
    ],
)
async def test_a_historical_run_without_a_recorded_uid(cloud, mode_adapter_factory, monkeypatch, metadata, readable):
    cloud.fake.put(RAW, pipeline_log_key(JOB), b"historical log", metadata=metadata)
    cluster = _Cluster(pods=[], job=None)
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    logs = await adapter.get_job_logs(JOB, run_id=RUN_ID)
    assert (logs == "historical log") is readable


async def test_a_run_with_a_recorded_uid_does_not_read_an_unattributed_object(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, pipeline_log_key(JOB), b"no recorded launch")
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(pods=[], job=None), _stale_google(cloud))
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) == NO_LOGS


# -- capture uses the current settings (follow-up review finding 4) ------------------------------


def _refreshing(adapter, monkeypatch, cfg_after=None, error=None):
    async def refresh():
        if error is not None:
            raise error
        # Owner-approved change (review round 8, finding 2): refreshed settings still name the same cluster.
        adapter._cluster_config = with_identity(cfg_after or {})

    monkeypatch.setattr(adapter, "_ensure_cluster_config_fresh", refresh)


async def test_capture_writes_to_the_refreshed_bucket_and_reads_it_back(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster()
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, {"raw_bucket_name": "bioaf-raw-old"})
    _refreshing(adapter, monkeypatch, {"raw_bucket_name": RAW})
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) is True
    assert _stored(cloud, pipeline_log_key(JOB)) == POD_LOG
    assert cloud.fake.objects.get(("bioaf-raw-old", pipeline_log_key(JOB))) is None
    cluster.pods, cluster.job = [], None
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) == POD_LOG.decode()


async def test_removed_raw_settings_write_nothing(cloud, mode_adapter_factory, monkeypatch):
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), {"raw_bucket_name": RAW})
    _refreshing(adapter, monkeypatch, {"raw_bucket_name": ""})
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) is False
    assert cloud.fake.objects == {}


async def test_a_failed_settings_refresh_writes_nothing_and_reads_do_not_fail(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, report_key(JOB), REPORT.encode())
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(pods=[], job=None), {"raw_bucket_name": RAW})
    _refreshing(adapter, monkeypatch, error=ConnectionError("database unavailable"))
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) is False
    assert _stored(cloud, pipeline_log_key(JOB)) is None
    assert await adapter.get_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) == NO_LOGS
    assert await adapter.get_job_report(JOB) == ""


# -- cancellation deletes only this launch's Job (follow-up review finding 2) --------------------


def _deletes(cluster) -> list[dict]:
    return [c.kwargs for c in cluster.batch.delete_namespaced_job.call_args_list]


async def test_cancel_deletes_the_verified_job_with_a_uid_precondition(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster()
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    await adapter.cancel_job(JOB, run_id=RUN_ID, job_uid=JOB_UID)
    [delete] = _deletes(cluster)
    assert delete["name"] == JOB
    # With a body, Kubernetes takes the propagation policy from it: an empty one orphans the Job's pods.
    assert delete["body"].propagation_policy == "Background"
    assert delete["body"].preconditions.uid == JOB_UID


@pytest.mark.parametrize(
    "job",
    [_job(uid="uid-replacement"), _job(run_label="99")],
    ids=["replacement-launch", "another-run"],
)
async def test_cancel_never_deletes_a_job_of_another_launch(cloud, mode_adapter_factory, monkeypatch, job):
    cluster = _Cluster(job=job)
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    with pytest.raises(Exception):
        await adapter.cancel_job(JOB, run_id=RUN_ID, job_uid=JOB_UID)
    assert _deletes(cluster) == []


async def test_cancel_of_a_job_already_gone_deletes_nothing(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster()
    cluster.job = None  # the Job is already gone
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    status = await adapter.cancel_job(JOB, run_id=RUN_ID, job_uid=JOB_UID)
    assert "cancelled" in str(status.status).lower()
    assert _deletes(cluster) == []


async def test_a_historical_runs_cancel_pins_the_uid_it_verified(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster()
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    await adapter.cancel_job(JOB, run_id=RUN_ID)  # no recorded UID: the run label is checked
    [delete] = _deletes(cluster)
    assert delete["body"].preconditions.uid == JOB_UID


async def test_status_of_a_replacement_job_is_not_this_runs_status(cloud, mode_adapter_factory, monkeypatch):
    cluster = _Cluster(job=_job(uid="uid-replacement"))
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    with pytest.raises(Exception):
        await adapter.get_job_status(JOB, run_id=RUN_ID, job_uid=JOB_UID)


async def test_status_reports_the_verified_uid_for_a_run_that_has_none_recorded(
    cloud, mode_adapter_factory, monkeypatch
):
    cluster = _Cluster()
    cluster.job.status = SimpleNamespace(conditions=None, active=1)
    cluster.pods[0].spec = SimpleNamespace(node_name="node-1")
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    status = await adapter.get_job_status(JOB, run_id=RUN_ID)
    assert status.provider_details["job_uid"] == JOB_UID


# -- the capture records which report and trace are this launch's (follow-up review finding 1) ---


async def test_the_capture_records_the_exact_report_and_trace_versions(cloud, mode_adapter_factory, monkeypatch):
    _seed(cloud, report_key(JOB), REPORT.encode())
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) is True
    meta = cloud.fake.objects[(RAW, pipeline_log_key(JOB))].metadata
    report = await cloud.storage.object_identity(cloud.storage.build_uri(RAW, report_key(JOB)))
    assert (meta["bioaf-report-version"], meta["bioaf-report-size"]) == (report.version, str(report.size_bytes))
    assert meta["bioaf-trace-version"] == "absent"  # Nextflow wrote no trace before this capture


async def test_the_adapter_serves_exactly_the_recorded_version(cloud, mode_adapter_factory, monkeypatch):
    from app.adapters.models import ObjectIdentity

    _seed(cloud, report_key(JOB), REPORT.encode())
    uri = cloud.storage.build_uri(RAW, report_key(JOB))
    recorded = await cloud.storage.object_identity(uri)
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    assert await adapter.get_job_report(JOB, expected=recorded) == REPORT
    _seed(cloud, report_key(JOB), b"<html>another launch's report</html>")  # replaced afterwards
    # A versioned store may still hold the recorded version: exactly it, or nothing; never the new one.
    assert await adapter.get_job_report(JOB, expected=recorded) in (REPORT, "")
    other = ObjectIdentity(uri=uri, size_bytes=recorded.size_bytes, version="generation:1")
    assert await adapter.get_job_report(JOB, expected=other) == ""


# -- every launch has its own file mappings (owner decision, 2026-12-14) -------------------------

LAUNCH_A = "a" * 32
LAUNCH_B = "b" * 32


async def test_the_launch_records_a_launch_id_and_names_its_destinations_with_it(
    cloud, mode_adapter_factory, monkeypatch
):
    adapter = _adapter(
        mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud) | {"results_bucket_name": "r"}
    )
    from app.adapters.job_specs import NextflowJobSpec

    spec = NextflowJobSpec(
        run_id=RUN_ID,
        pipeline_key="nf-core/rnaseq",
        pipeline_source="nf-core/rnaseq",
        pipeline_version="3.14.0",
        parameters={},
        sample_sheet="sample\n",
        experiment_id=3,
    )
    launch = adapter._resolve_nextflow_launch(
        spec, JOB, False, False, cloud.storage, cfg=adapter._cluster_config, launch_id=LAUNCH_A
    )
    assert cloud.storage.build_uri(RAW, report_key(JOB, LAUNCH_A)) in launch.command[2]
    assert cloud.storage.build_uri(RAW, trace_key(JOB, LAUNCH_A)) in launch.command[2]


async def test_two_launches_under_one_job_name_never_share_an_object(cloud, mode_adapter_factory, monkeypatch):
    first_cluster = _Cluster(job=_job(uid="uid-a"), pods=[_pod(f"{JOB}-a", owner_uid="uid-a")], logs=b"launch a")
    first = _adapter(mode_adapter_factory, monkeypatch, first_cluster, _stale_google(cloud))
    assert await first.persist_job_logs(JOB, run_id=RUN_ID, job_uid="uid-a", launch_id=LAUNCH_A) is True
    second_cluster = _Cluster(job=_job(uid="uid-b"), pods=[_pod(f"{JOB}-b", owner_uid="uid-b")], logs=b"launch b")
    second = _adapter(mode_adapter_factory, monkeypatch, second_cluster, _stale_google(cloud))
    assert await second.persist_job_logs(JOB, run_id=RUN_ID, job_uid="uid-b", launch_id=LAUNCH_B) is True
    assert _stored(cloud, pipeline_log_key(JOB, LAUNCH_A)) == b"launch a"
    assert _stored(cloud, pipeline_log_key(JOB, LAUNCH_B)) == b"launch b"
    _seed(cloud, report_key(JOB, LAUNCH_A), b"<html>a</html>")
    _seed(cloud, report_key(JOB, LAUNCH_B), b"<html>b</html>")
    first_cluster.pods, first_cluster.job = [], None
    assert await first.get_job_logs(JOB, run_id=RUN_ID, job_uid="uid-a", launch_id=LAUNCH_A) == "launch a"
    assert await first.get_job_report(JOB, launch_id=LAUNCH_A) == "<html>a</html>"
    assert await second.get_job_report(JOB, launch_id=LAUNCH_B) == "<html>b</html>"


# -- status uses the same pod selection as the live log read (third review, finding 4) -----------


def _failed_pod(name, owner_uid, reason):
    pod = _pod(name, owner_uid=owner_uid)
    pod.spec = SimpleNamespace(node_name=f"node-{name}")
    pod.status.container_statuses = [
        SimpleNamespace(
            name="pipeline",
            state=SimpleNamespace(
                terminated=SimpleNamespace(exit_code=137 if reason == "OOMKilled" else 1, reason=reason)
            ),
        )
    ]
    return pod


@pytest.mark.parametrize("reverse", [False, True])
async def test_status_evidence_comes_from_the_verified_jobs_own_pod(cloud, mode_adapter_factory, monkeypatch, reverse):
    stale = _failed_pod(f"{JOB}-stale", "uid-stale", "OOMKilled")
    mine = _failed_pod(f"{JOB}-mine", JOB_UID, "Error")
    cluster = _Cluster(pods=[mine, stale][::-1] if reverse else [mine, stale])
    cluster.job.status = SimpleNamespace(conditions=[SimpleNamespace(type="Failed", status="True")], active=None)
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    status = await adapter.get_job_status(JOB, run_id=RUN_ID, job_uid=JOB_UID)
    assert status.provider_details["pod_name"] == f"{JOB}-mine"
    assert [r.reason for r in status.termination_reasons] == ["Error"]


async def test_two_owned_pods_keep_the_job_state_but_attribute_no_pod_evidence(
    cloud, mode_adapter_factory, monkeypatch
):
    cluster = _Cluster(pods=[_failed_pod(f"{JOB}-a", JOB_UID, "OOMKilled"), _failed_pod(f"{JOB}-b", JOB_UID, "Error")])
    cluster.job.status = SimpleNamespace(conditions=[SimpleNamespace(type="Failed", status="True")], active=None)
    adapter = _adapter(mode_adapter_factory, monkeypatch, cluster, _stale_google(cloud))
    status = await adapter.get_job_status(JOB, run_id=RUN_ID, job_uid=JOB_UID)
    assert "failed" in str(status.status).lower()
    assert status.provider_details.get("pod_name") is None
    assert status.termination_reasons == []


async def test_a_failed_version_lookup_at_capture_is_recorded_as_unchecked(cloud, mode_adapter_factory, monkeypatch):
    """Third review, finding 3: a lookup that failed is not the historical 'no record' case."""
    _seed(cloud, trace_key(JOB), TRACE.encode())
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))

    async def timed_out(uri):
        raise TimeoutError("metadata read timed out")

    monkeypatch.setattr(cloud.storage, "object_identity", timed_out)
    assert await adapter.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID) is True
    meta = cloud.fake.objects[(RAW, pipeline_log_key(JOB))].metadata
    assert meta["bioaf-trace-version"] == "unchecked"
    assert meta["bioaf-report-version"] == "unchecked"


# -- task evidence belongs to the launch (fourth review, finding 5) ------------------------------


def test_task_pods_carry_the_launch_id_as_well_as_the_run_id():
    config = KubernetesComputeProvider._build_nextflow_k8s_config(
        namespace="bioaf-pipelines", has_gcs_secret=False, run_id=RUN_ID, launch_id=LAUNCH_A
    )
    assert f"[label: 'bioaf.io/run-id', value: '{RUN_ID}']" in config
    assert f"[label: 'bioaf.io/launch-id', value: '{LAUNCH_A}']" in config


def _task_pod(name, *, launch, pending=True, killed=None):
    labels = {"bioaf.io/run-id": str(RUN_ID)}
    if launch:
        labels["bioaf.io/launch-id"] = launch
    condition = SimpleNamespace(type="PodScheduled", status="False", reason="Unschedulable", message="0/3 nodes")
    statuses = []
    if killed:  # a task container that ended, e.g. OOMKilled
        terminated = SimpleNamespace(exit_code=137, reason=killed, finished_at=None)
        statuses = [SimpleNamespace(name="nf-task", state=SimpleNamespace(terminated=terminated))]
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels=labels),
        spec=SimpleNamespace(node_name=None if pending else "n1"),
        status=SimpleNamespace(
            phase="Pending" if pending else "Running",
            conditions=[condition] if pending else [],
            container_statuses=statuses,
        ),
    )


class _TaskCluster:
    def __init__(self, pods):
        self.pods = pods
        self.selectors = []
        self.core = MagicMock()
        self.core.list_namespaced_pod.side_effect = self._list

    def _list(self, namespace, label_selector, **_kw):
        self.selectors.append(label_selector)
        wanted = dict(part.split("=", 1) for part in label_selector.split(","))
        return SimpleNamespace(
            items=[p for p in self.pods if all(p.metadata.labels.get(k) == v for k, v in wanted.items())]
        )


@pytest.mark.parametrize(
    "pods,unschedulable",
    [
        ([_task_pod("stale", launch=None)], 0),  # a day-old task of an earlier launch with this run number
        ([_task_pod("current", launch=LAUNCH_A)], 1),
        (
            [
                _task_pod("stale", launch=LAUNCH_B, killed="OOMKilled"),
                _task_pod("current", launch=LAUNCH_A, pending=False),
            ],
            0,
        ),
    ],
    ids=["stale", "current", "mixed"],
)
async def test_scheduling_counts_only_this_launchs_tasks(cloud, mode_adapter_factory, monkeypatch, pods, unschedulable):
    tasks = _TaskCluster(pods)
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: tasks.core)
    result = await adapter.get_task_scheduling(RUN_ID, "bioaf-pipelines", launch_id=LAUNCH_A)
    assert result["unschedulable"] == unschedulable
    assert tasks.selectors == [f"bioaf.io/run-id={RUN_ID},bioaf.io/launch-id={LAUNCH_A}"]
    terminations = await adapter.get_task_terminations(RUN_ID, "bioaf-pipelines", launch_id=LAUNCH_A)
    assert all(t["pod"] != "stale" for t in terminations)  # another launch's OOMKilled is never this run's


async def test_this_launchs_own_termination_is_reported(cloud, mode_adapter_factory, monkeypatch):
    tasks = _TaskCluster([_task_pod("mine", launch=LAUNCH_A, pending=False, killed="OOMKilled")])
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: tasks.core)
    terminations = await adapter.get_task_terminations(RUN_ID, "bioaf-pipelines", launch_id=LAUNCH_A)
    assert [(t["pod"], t["reason"]) for t in terminations] == [("mine", "OOMKilled")]


async def test_a_run_from_before_launch_ids_keeps_the_run_id_selector(cloud, mode_adapter_factory, monkeypatch):
    tasks = _TaskCluster([_task_pod("old", launch=None)])
    adapter = _adapter(mode_adapter_factory, monkeypatch, _Cluster(), _stale_google(cloud))
    monkeypatch.setattr(adapter, "_get_k8s_core_client", lambda: tasks.core)
    result = await adapter.get_task_scheduling(RUN_ID, "bioaf-pipelines")
    assert result["unschedulable"] == 1
    assert tasks.selectors == [f"bioaf.io/run-id={RUN_ID}"]


# --- Review round 7, finding 2: one RAW binding per diagnostic operation ---------------------------------------


@pytest.mark.parametrize("operation", ["capture", "versions", "legacy_read"])
@pytest.mark.parametrize("swap", [False, True], ids=["stable", "changed-settings"])
async def test_a_raw_destination_never_follows_another_clusters_settings(cloud, mode_adapter_factory, operation, swap):
    """Through both storage adapters: the stored settings move from cluster A to cluster B while a capture reads its
    log or checks its artifacts, or while a legacy run's log is looked up. Nothing is written to or read from B's
    bucket; with stable settings the capture and the read use A's bucket as before."""
    from unittest.mock import AsyncMock

    from app.adapters.compute import kubernetes as k8s
    from app.adapters.kubernetes.connection import ClusterHandle

    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    api = _Cluster(logs=b"cluster-A")
    a, b = [
        {
            "gke_cluster_name": name,
            "gke_cluster_endpoint": f"https://{name}.invalid",
            "gke_cluster_ca_cert": f"ca-{name}",
            "raw_bucket_name": f"bioaf-raw-{name}",
        }
        for name in ("a", "b")
    ]
    current = [a]

    async def refresh():
        provider._cluster_config = dict(current[0])

    provider._ensure_cluster_config_fresh = refresh
    provider._acquire = AsyncMock(
        return_value=ClusterHandle(
            instance=provider._gke.instance_of(a["gke_cluster_endpoint"], a["gke_cluster_ca_cert"]),
            config=dict(a),
            core=api.core,
            batch=api.batch,
        )
    )
    provider._retained_log_source = lambda: None  # the optional cloud log source is off
    launch_id = None if operation == "legacy_read" else "a" * 32
    key = k8s.pipeline_log_key(JOB, launch_id)
    if operation == "legacy_read":

        def removed(**_kwargs):
            if swap:
                current[0] = b
            raise ApiException(status=404)

        api.batch.read_namespaced_job.side_effect = removed
        cloud.fake.put(a["raw_bucket_name"], key, b"cluster-A")
        cloud.fake.put(b["raw_bucket_name"], key, b"cluster-B")
        shown = await provider.get_job_logs(JOB, run_id=RUN_ID)
        assert api.batch.read_namespaced_job.called
        assert shown == "cluster-A"
        return
    probes = []
    identity = cloud.storage.object_identity

    async def probe(uri):
        probes.append(uri)
        if operation == "versions" and swap and uri.endswith("/report.html"):
            current[0] = b
            await refresh()  # another operation refreshes the shared settings while this check is in flight
        return await identity(uri)

    cloud.storage.object_identity = probe

    def read_log(**kwargs):
        if swap and operation == "capture":
            current[0] = b
        return api._read_log(**kwargs)

    api.core.read_namespaced_pod_log.side_effect = read_log
    saved = await provider.persist_job_logs(JOB, run_id=RUN_ID, job_uid=JOB_UID, launch_id=launch_id)
    assert api.log_reads
    assert (b["raw_bucket_name"], key) not in cloud.fake.objects
    assert not any(b["raw_bucket_name"] in uri for uri in probes), probes
    if swap:
        assert saved is False and (a["raw_bucket_name"], key) not in cloud.fake.objects
    else:
        assert saved is True and cloud.fake.objects[(a["raw_bucket_name"], key)].data == b"cluster-A"
        assert [uri.rsplit("/", 1)[-1] for uri in probes] == ["report.html", "trace.tsv"]


# --- Review round 8, finding 2: one positive cluster verification for live reads and capture -------------------


@pytest.mark.parametrize("operation", ["capture", "live"])
@pytest.mark.parametrize("target", ["verified", "different", "unknown-different"])
async def test_live_access_and_capture_need_positive_evidence_of_the_same_cluster(
    cloud, mode_adapter_factory, operation, target
):
    """Another caller refreshes the shared connection between the operation's settings snapshot and its client.
    Only a client positively on the snapshot's cluster is read or captured from; two clusters without a CA (no
    identity on either side) are never taken for the same one. The historical run records no Job UID."""
    from app.adapters.compute import kubernetes as k8s
    from kubernetes import client as k8s_client

    provider = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    a, b = [
        {
            "gke_cluster_name": name,
            "gke_cluster_endpoint": f"https://{name}.invalid",
            "gke_cluster_ca_cert": "" if target == "unknown-different" else f"ca-{name}",
            "raw_bucket_name": f"bioaf-raw-{name}",
        }
        for name in ("a", "b")
    ]
    using = a if target == "verified" else b
    source = _Cluster(logs=b"A" if using is a else b"B")
    provider._get_k8s_core_client = lambda: source.core
    provider._get_k8s_batch_client = lambda: source.batch
    provider._retained_log_source = lambda: None
    acquire = provider._acquire

    async def settings():
        provider._cluster_config = dict(a)

    async def refreshed_then_acquired(**kwargs):
        provider._cluster_config = dict(using)
        provider._gke._entry = (
            k8s_client.ApiClient(k8s_client.Configuration(host=using["gke_cluster_endpoint"])),
            provider._gke._cluster_fingerprint(),
        )
        return await acquire(**kwargs)

    provider._ensure_cluster_config_fresh = settings
    provider._acquire = refreshed_then_acquired
    if operation == "capture":
        result = await provider.persist_job_logs(JOB, run_id=RUN_ID)
    else:
        result = await provider.get_job_logs(JOB, run_id=RUN_ID)
    if using is a:
        assert source.log_reads
        if operation == "capture":
            assert result is True and cloud.fake.objects[(a["raw_bucket_name"], k8s.pipeline_log_key(JOB))].data == b"A"
        else:
            assert result == "A"
    else:
        assert not source.batch.read_namespaced_job.called and not source.log_reads
        assert not list(cloud.fake.objects) and result != "B"
