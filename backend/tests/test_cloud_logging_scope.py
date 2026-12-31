"""The optional GKE Cloud Logging read names exactly this installation's cluster, or is skipped.

A Job label alone cannot tell apart same-named Jobs in two clusters of one project, so the query
also names the configured cluster and its location; when either is unknown the attribution is
uncertain and Cloud Logging is not asked. The result is bounded in UTF-8 bytes (not characters),
in entries and in time; an incomplete result is not used.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.adapters.compute import kubernetes
from app.adapters.compute.kubernetes import KubernetesComputeProvider

JOB = "bioaf-pipeline-9-1765700000"
CFG = {
    "gcp_project_id": "my-project",
    "gcp_service_account_key": '{"type": "service_account"}',
    "gke_cluster_name": "bioaf-cluster",
    "gke_cluster_location": "us-east1",
}


UID = "0f8b2c1e-7d3a-4b5e-9c6f-123456789abc"


class _Listed:
    """What ``list_entries`` returns: an iterator over pages of entries, fetched as they are iterated.

    Owner-approved change (review round 1, finding 7 and 8): entries carry the resource and pod labels Cloud
    Logging records for a Job's head container (the earlier double had a payload only), and pages are visible.
    """

    def __init__(self, pages):
        self._pages = pages
        self.fetched = 0

    @property
    def pages(self):
        for page in self._pages:
            self.fetched += 1
            yield iter(page)

    def __iter__(self):
        for page in self.pages:
            yield from page


def _entry(payload, *, job=None, uid=UID, **resource):
    labels = {"cluster_name": "bioaf-cluster", "location": "us-east1", "namespace_name": "bioaf-pipelines"}
    labels.update({"container_name": "pipeline", "pod_name": f"{job or JOB}-x7k2p"})
    labels.update(resource)
    pod_labels = {"k8s-pod/job-name": job or JOB}
    if uid is not None:
        pod_labels["k8s-pod/batch_kubernetes_io/controller-uid"] = uid
    return MagicMock(payload=payload, resource=MagicMock(labels=labels), labels=pod_labels)


def _entries(*payloads):
    return _Listed([[_entry(p) for p in payloads]])


def _read(cfg, entries, monkeypatch=None):
    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(cfg)
    client = MagicMock()
    client.list_entries.return_value = entries
    with (
        patch("google.cloud.logging.Client", return_value=client) as ctor,
        patch("app.adapters.compute.kubernetes._load_gcp_credentials", return_value=MagicMock()),
    ):
        result = provider._read_cloud_logging(JOB)
    return result, client, ctor


def test_the_query_names_the_cluster_location_namespace_container_and_job():
    result, client, _ = _read(CFG, _entries("line one", "line two"))
    assert result == "line one\nline two\n"
    query = client.list_entries.call_args.kwargs["filter_"]
    for clause in (
        'resource.type="k8s_container"',
        'resource.labels.cluster_name="bioaf-cluster"',
        'resource.labels.location="us-east1"',
        'resource.labels.namespace_name="bioaf-pipelines"',
        'resource.labels.container_name="pipeline"',
        f'labels."k8s-pod/job-name"="{JOB}"',
    ):
        assert clause in query


@pytest.mark.parametrize("missing", ["gke_cluster_name", "gke_cluster_location"])
@pytest.mark.parametrize("value", [None, "", "null"])
def test_an_unknown_cluster_or_location_skips_cloud_logging(missing, value):
    cfg = dict(CFG)
    if value is None:
        cfg.pop(missing)
    else:
        cfg[missing] = value
    result, client, ctor = _read(cfg, _entries("someone else's line"))
    assert result is None
    assert ctor.call_count == 0


def test_the_byte_budget_counts_utf8_bytes(monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_BYTES", 10)
    # Four characters, twelve bytes: over the budget, so the incomplete result is not used.
    result, _, _ = _read(CFG, _entries("éééééé"))
    assert result is None


def test_the_read_is_bounded_in_time(monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.0)
    result, _, _ = _read(CFG, _entries("line one", "line two"))
    assert result is None


def test_a_run_with_a_recorded_uid_reads_only_its_own_launchs_entries():
    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(CFG)
    client = MagicMock()
    client.list_entries.return_value = _entries("mine")
    with (
        patch("google.cloud.logging.Client", return_value=client),
        patch("app.adapters.compute.kubernetes._load_gcp_credentials", return_value=MagicMock()),
    ):
        assert provider._read_cloud_logging(JOB, job_uid=UID) == "mine\n"
    query = client.list_entries.call_args.kwargs["filter_"]
    assert f'labels."k8s-pod/controller-uid"="{UID}"' in query
    assert f'labels."k8s-pod/batch_kubernetes_io/controller-uid"="{UID}"' in query


def test_a_run_from_before_uids_keeps_the_name_scoped_query():
    """Owner decision (2026-12-14): older runs keep Cloud Logging, scoped by cluster and Job name."""
    result, client, _ = _read(CFG, _entries("older run"))
    assert result == "older run\n"
    assert "controller-uid" not in client.list_entries.call_args.kwargs["filter_"]


@pytest.mark.asyncio
async def test_the_deadline_bounds_the_whole_call_including_a_slow_first_page(monkeypatch):
    import asyncio
    import time

    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.05)
    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(CFG)

    def slow_page():
        time.sleep(0.5)  # the first page takes far longer than the budget
        yield _entry("late line")

    def slow_pages(**_kw):
        return _Listed([slow_page()])

    client = MagicMock()
    client.list_entries.side_effect = slow_pages
    with (
        patch("google.cloud.logging.Client", return_value=client),
        patch("app.adapters.compute.kubernetes._load_gcp_credentials", return_value=MagicMock()),
    ):
        started = asyncio.get_running_loop().time()
        # Owner-approved change (review round 1, finding 7): the read carries the recorded launch.
        from app.adapters.compute.retained_logs import RecordedLaunch

        result = await provider._cloud_logging(RecordedLaunch(job_name=JOB, namespace="bioaf-pipelines", job_uid=UID))
        elapsed = asyncio.get_running_loop().time() - started
    assert result is None
    assert elapsed < 0.4


# A head pod log as the container wrote it: blank lines between blocks, a whitespace-only line, and a
# final newline. Cloud Logging stores one entry per line without its line ending, blank lines
# included (blackbird, run 12: 44 of 146 entries were empty).
POD_LOG = (
    "N E X T F L O W  ~  version 25.04.6\n"
    "\n"
    "Launching `nextflow-io/hello` [mad_curie]\n"
    "   \n"
    "executor >  k8s (4)\n"
    "\n"
    "\n"
    "WARN: K8s pod cannot be scheduled\n"
)


def _as_entries(text: str):
    return _entries(*text[:-1].split("\n"))


def test_blank_and_whitespace_only_lines_are_kept_with_the_final_newline():
    result, _, _ = _read(CFG, _as_entries(POD_LOG))
    assert result == POD_LOG


def test_an_entry_with_no_payload_is_a_blank_line_not_a_dropped_one():
    entries = _entries("first", None, "third")
    result, _, _ = _read(CFG, entries)
    assert result == "first\n\nthird\n"


def test_a_structured_entry_still_reads_its_message():
    result, _, _ = _read(CFG, _entries("plain", {"message": "structured"}))
    assert result == "plain\nstructured\n"


def test_blank_lines_count_against_the_byte_budget(monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_BYTES", 4)
    # "a" and its line ending are two bytes; three blank lines add three more: over the budget.
    result, _, _ = _read(CFG, _entries("a", "", "", ""))
    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["live pod", "Cloud Logging", "saved copy"])
async def test_every_log_source_shows_exactly_the_same_text(source):
    """The run page shows the same bytes whichever source answers (finding A, live on blackbird)."""
    from unittest.mock import AsyncMock

    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(CFG)
    pod = MagicMock()
    head = ("bioaf-pipeline-9-abc", pod, UID) if source == "live pod" else None
    client = MagicMock()
    client.list_entries.return_value = _as_entries(POD_LOG) if source == "Cloud Logging" else _Listed([[]])
    with (
        patch.object(provider, "_head_pod", AsyncMock(return_value=head)),
        patch.object(provider, "_read_head_log", AsyncMock(return_value=POD_LOG)),
        patch.object(provider, "_read_saved_log", AsyncMock(return_value=POD_LOG if source == "saved copy" else None)),
        patch("app.adapters.compute.kubernetes._on_eks", return_value=False),
        patch("google.cloud.logging.Client", return_value=client),
        patch("app.adapters.compute.kubernetes._load_gcp_credentials", return_value=MagicMock()),
    ):
        shown = await provider._k8s_get_job_logs(JOB, run_id=9, job_uid=UID)
    assert shown == POD_LOG


# --- Review round 1, finding 7: every entry proves the recorded head ----------------------------------------


def _read_uid(entries, job_uid=UID):
    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(CFG)
    client = MagicMock()
    client.list_entries.return_value = entries
    with (
        patch("google.cloud.logging.Client", return_value=client),
        patch("app.adapters.compute.kubernetes._load_gcp_credentials", return_value=MagicMock()),
    ):
        return provider._read_cloud_logging(JOB, job_uid=job_uid)


@pytest.mark.parametrize(
    "changed",
    [
        {"cluster_name": "another-cluster"},
        {"location": "europe-west1"},
        {"namespace_name": "elsewhere"},
        {"container_name": "task"},
        {"pod_name": ""},
    ],
)
def test_an_entry_from_another_resource_makes_the_read_unusable(changed):
    assert _read_uid(_Listed([[_entry("mine"), _entry("changed secret", **changed)]])) is None


def test_an_entry_of_another_launch_or_without_its_uid_makes_the_read_unusable():
    assert _read_uid(_Listed([[_entry("mine"), _entry("other launch", uid="another-uid")]])) is None
    assert _read_uid(_Listed([[_entry("mine"), _entry("no uid", uid=None)]])) is None
    assert _read_uid(_Listed([[_entry("mine"), _entry("other job", job="bioaf-pipeline-8-1")]])) is None


def test_a_run_from_before_uids_still_reads_only_its_own_job_and_resource():
    """Owner decision (2026-12-14): the legacy name-scoped read stays, and its entries are still checked."""
    assert _read_uid(_Listed([[_entry("older run", uid="any-uid")]]), job_uid=None) == "older run\n"
    assert _read_uid(_Listed([[_entry("older run"), _entry("x", cluster_name="other")]]), job_uid=None) is None


# --- Review round 1, finding 8: limits stop the paging where they are reached --------------------------------


def test_an_entry_over_the_byte_limit_stops_the_read_on_its_first_page(monkeypatch):
    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_MAX_BYTES", 4)
    listed = _Listed([[_entry(f"longer-than-four-bytes-{i}")] for i in range(12)])
    assert _read_uid(listed) is None
    assert listed.fetched == 1


def test_the_deadline_is_checked_between_empty_pages(monkeypatch):
    import time

    monkeypatch.setattr(kubernetes, "CLOUD_LOGGING_DEADLINE_SECONDS", 0.05)

    class SlowEmpty(_Listed):
        @property
        def pages(self):
            for page in self._pages:
                time.sleep(0.02)
                self.fetched += 1
                yield iter(page)

    listed = SlowEmpty([[] for _ in range(40)] + [[_entry("late")]])
    assert _read_uid(listed) is None
    assert listed.fetched < 10


@pytest.mark.asyncio
async def test_a_launch_recorded_without_its_job_uid_is_never_read():
    """Review round 1, finding 7: a launch id binds the run to a Job UID; without one the record is inconsistent."""
    from app.adapters.compute.retained_logs import RecordedLaunch

    provider = KubernetesComputeProvider()
    provider._cluster_config = dict(CFG)
    client = MagicMock()
    client.list_entries.return_value = _entries("someone else's line")
    with (
        patch("google.cloud.logging.Client", return_value=client),
        patch("app.adapters.compute.kubernetes._load_gcp_credentials", return_value=MagicMock()),
        patch("app.adapters.compute.kubernetes._on_eks", return_value=False),
    ):
        launch = RecordedLaunch(job_name=JOB, namespace="bioaf-pipelines", run_id=9, launch_id="a" * 32)
        assert await provider._cloud_logging(launch) is None
    assert client.list_entries.call_count == 0
