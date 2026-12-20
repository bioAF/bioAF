"""Kubernetes notebook adapter.

Supports local/mock mode for development and real K8s API for production.
Mode is the resolved settings.compute_mode (BIOAF_COMPUTE_MODE), fixed when the adapter is built.

When running outside the cluster (e.g., Docker Compose on a VM), the adapter
builds a K8s client from platform_config credentials (gke_cluster_endpoint,
gke_cluster_ca_cert) and a GCP access token from the credential injector
(impersonated bootstrap on vm_default installs, JSON key on legacy installs).
"""

import asyncio
from dataclasses import dataclass, field
import secrets
from collections.abc import Callable, Mapping
from typing import Any
import logging
import posixpath
import shlex
import uuid
from datetime import datetime, timezone

from kubernetes import client

from app.config import compute_mode_for
from app.settings_contract import ComputeMode, is_simulated
from app.platform.shell_args import ShellExpr, safe_relative_path, shell_word
from app.platform.notebook_jupyter_auth import JUPYTER_CONFIG_DIR, JUPYTER_CONFIG_KEY, JUPYTER_GATEWAY_CONFIG
from app.adapters.base import NotebookProvider
from app.adapters.capabilities import ProviderCapabilities
from app.adapters.kubernetes.connection import GkeConnection, api_client_auth_header, k8s_call, k8s_exec
from app.adapters.notebooks.lifecycle import (
    access_secret_name,
    key_secret_name,
    pod_is_owned,
    secret_is_owned,
    service_is_owned,
)
from app.adapters.kubernetes.service_account import (
    confirm_service_account_annotations,
    ensure_service_account,
    ensure_service_account_annotations,
    on_eks,
    recorded_identity,
    retire_runner_edit_binding,
)
from app.adapters.session_status import update_compute_session
from app.exceptions import ConnectionTargetInvalidError, ConnectionUnavailableError, ValidationError
from app.adapters.models import (
    ConnectionDescription,
    ConnectionTarget,
    ExposureObservation,
    LaunchIncomplete,
    NotebookWorkload,
    OwnedIdentity,
    ResourceRelease,
    SessionInfo,
    SessionStatus,
    StoredObject,
    TerminationResult,
    WorkloadRelease,
    to_service_state,
)

logger = logging.getLogger("bioaf.adapters.notebooks.k8s")


class _LaunchStepFailed(Exception):
    """A launch step that failed after something was created: its description, the API error as its cause."""


@dataclass(frozen=True)
class SessionFileDiscovery:
    """One listing of a session's saved files. ``complete`` is False when the listing could not be read."""

    complete: bool
    files: list = field(default_factory=list)
    detail: str = ""


class NotebookPodReplacedError(RuntimeError):
    """The Pod under a session's name is no longer the one its save started in."""


class NotebookClusterChangedError(RuntimeError):
    """The backend's cluster client targets another cluster instance than the session's, so nothing was done.

    Raised before any create, exec or delete. A replacement cluster never receives the old session's work.
    """


# The Kubernetes service account every notebook Pod runs as; its annotation binds it to the cloud identity.
NOTEBOOK_RUNNER_SERVICE_ACCOUNT = "bioaf-notebook-runner"

_SESSION_INFO_KEYS = {"session_id", "status", "access_url", "session_type", "created_at"}
_SESSION_STATUS_KEYS = {"session_id", "status", "access_url", "session_type", "user_id"}


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _session_info_from_dict(d: dict) -> SessionInfo:
    """The adapter's internal launch result as the normalized model (typed create result included)."""
    return SessionInfo(
        session_id=str(d.get("session_id", "")),
        status=to_service_state(d.get("status")),
        access_url=d.get("access_url"),
        session_type=d.get("session_type"),
        created_at=d.get("created_at"),
        pod_name=_text(d.get("pod_name")),
        namespace=_text(d.get("namespace")),
        pod_uid=_text(d.get("pod_uid")),
        service_uid=_text(d.get("service_uid")),
        access_secret_uid=_text(d.get("access_secret_uid")),
        key_secret_uid=_text(d.get("key_secret_uid")),
        cluster_instance=_text(d.get("cluster_instance")),
        home_prefix=_text(d.get("gcs_home_prefix")),
        provider_details={k: v for k, v in d.items() if k not in _SESSION_INFO_KEYS},
    )


def _session_status_from_dict(d: dict) -> SessionStatus:
    """The adapter's internal status read as the normalized model (what it proved about the Pod included)."""
    pod_state = d.get("pod_state")
    return SessionStatus(
        session_id=str(d.get("session_id", "")),
        status=to_service_state(d.get("status")),
        access_url=d.get("access_url"),
        session_type=d.get("session_type"),
        user_id=d.get("user_id"),
        pod_state=pod_state
        if pod_state in ("owned", "absent", "foreign", "cluster_changed", "cluster_unknown")
        else None,
        pod_name=_text(d.get("pod_name")),
        pod_uid=_text(d.get("pod_uid")),
        workload_missing=bool(d.get("workload_missing")),
        failure_reason=_text(d.get("failure_reason")),
        failure_message=_text(d.get("failure_message")) or _text(d.get("message")),
        waiting_reason=_text(d.get("waiting_reason")),
        waiting_message=_text(d.get("waiting_message")),
        provider_details={k: v for k, v in d.items() if k not in _SESSION_STATUS_KEYS},
    )


def _session_termination_from_dict(d: dict) -> TerminationResult:
    return TerminationResult(
        status=to_service_state(d.get("status")),
        output_files=[
            StoredObject(filename=o["filename"], storage_uri=o.get("gcs_uri", ""), size_bytes=o.get("size_bytes"))
            for o in d.get("output_files", [])
        ],
        output_prefix=d.get("gcs_output_prefix", ""),
        save_outcome=d.get("save_outcome"),
        release=WorkloadRelease.model_validate(d["release"]) if d.get("release") else None,
        home_recovery_prefix=_text(d.get("home_recovery_prefix")),
        # Diagnostics and compatibility only; decisions read the typed fields above.
        provider_details={
            "session_id": d.get("session_id"),
            "stopped_at": d.get("stopped_at"),
            **({"release": d["release"]} if d.get("release") else {}),
            **({"save_outcome": d["save_outcome"]} if d.get("save_outcome") else {}),
            **({"home_recovery_prefix": d["home_recovery_prefix"]} if d.get("home_recovery_prefix") else {}),
        },
    )


# In-memory session store for local mode
_local_sessions: dict[str, dict] = {}

DEFAULT_NOTEBOOK_NAMESPACE = "bioaf-notebooks"


def _not_confirmed_release() -> WorkloadRelease:
    held = ResourceRelease(state="failed", detail="the caller's decision no longer holds; nothing released")
    return WorkloadRelease(pod=held, service=held)


def _release_not_made() -> WorkloadRelease:
    """A release that could not be made now (its client or a read failed): nothing is reported released."""
    held = ResourceRelease(state="failed", detail="the release could not be made now; retried")
    return WorkloadRelease(pod=held, service=held)


def _running_owned_uid(pod, workload) -> str | None:
    """The Pod's UID when it is ``workload``'s running Pod under the shared ownership rule (its recorded UID,
    session, owner, type and Organization labels), not ending; else None. Access grants, their revalidation
    and every proxied request apply this one check."""
    from app.adapters.notebooks.lifecycle import pod_is_owned

    meta = getattr(pod, "metadata", None)
    phase = getattr(getattr(pod, "status", None), "phase", None)
    if meta is None or not meta.uid or meta.deletion_timestamp or phase != "Running":
        return None
    return str(meta.uid) if pod_is_owned(pod, workload) else None


def notebook_pod_name(session_id) -> str:
    """The pod name launch gives a session: one ``bioaf-notebook-`` prefix on the bare id."""
    return f"bioaf-notebook-{session_id}"


from app.adapters.notebooks.readiness import INTERACTIVE_SESSION_TYPES  # noqa: E402
from app.platform.git_trust import GIT_CLIENT_IMAGE, github_known_hosts  # noqa: E402


def _config_text(value) -> str:
    text_value = value.strip() if isinstance(value, str) else ""
    return "" if text_value == "null" else text_value


# The Kubernetes exec client returns captured output only, never the remote exit code, so a save
# command reports its own status on a final line and is trusted only when that line says 0.
EXIT_MARKER = "BIOAF_EXIT_STATUS="


def with_exit_status(command: list[str]) -> list[str]:
    """``command`` run in a subshell, followed by a line carrying its exit status."""
    import shlex

    if len(command) == 3 and command[:2] == ["/bin/sh", "-c"]:
        script = command[2]
    else:
        script = shlex.join(command)
    return ["/bin/sh", "-c", f'( {script} ); echo "{EXIT_MARKER}$?"']


class CommandFailed(RuntimeError):
    """A command ran and reported a non-zero exit status (its outcome is known: it failed)."""


def require_clean_exit(output, what: str) -> None:
    """Raise unless ``output`` ends with this command's own zero exit status: ``CommandFailed`` for a reported
    non-zero status, a plain ``RuntimeError`` when no status was reported (the outcome is unknown)."""
    status = None
    for line in str(output or "").splitlines():
        if line.startswith(EXIT_MARKER):
            status = line[len(EXIT_MARKER) :].strip()
    if status is None:
        raise RuntimeError(f"{what} reported no exit status")
    if status != "0":
        raise CommandFailed(f"{what} did not succeed (exit status {status})")


# Restore evidence (step 10): an emptyDir only the staging containers mount, never the IDE, so the
# user cannot write the evidence their home was restored. Pods launched before it have no such mount.
RESTORE_STATE_DIR = "/bioaf-state"
HOME_RESTORE_STATE = "home-restore"
RESTORE_STATE_VOLUME = "bioaf-state"
# Credentials the launch writes into the home (RStudio Git SSH setup, rewritten every launch): never
# saved, and never restored from an older save (a key removed from the user's profile stays removed).
INJECTED_HOME_CREDENTIALS = (".ssh/id_rsa", ".ssh/known_hosts", ".ssh/config")
HOME_RECOVERY_NOTICE = "home restore unconfirmed; saving to the recovery prefix"


def home_recovery_prefix(storage_adapter, working_bucket: str, session_id) -> str:
    """Where a session's home is saved when its restore was not confirmed (never the user's home)."""
    return storage_adapter.build_uri(working_bucket, f"sessions/{session_id}/home-unverified/")


def home_save_shell(storage_adapter, home_dir: str, home_prefix: str, recovery_prefix: str, *, auth_prefix: str) -> str:
    """The one write back to a session's home (Stop, idle stop, manual sync), guarded by the restore evidence.

    A complete or empty restore saves to ``home_prefix``, as before. An uncertain one (failed, missing
    or unrecognized evidence) saves the local copy to ``recovery_prefix`` and leaves the last verified
    home untouched. A Pod without the state volume (launched before it existed) saves as before.
    """

    def inner(prefix: str) -> str:
        cmd = storage_adapter.sync_out_command(home_dir, prefix, exclude=INJECTED_HOME_CREDENTIALS)
        return cmd[-1] if cmd[:2] == ["/bin/sh", "-c"] else shlex.join(cmd)

    state = shell_word(f"{RESTORE_STATE_DIR}/{HOME_RESTORE_STATE}")
    return (
        f"{auth_prefix}"
        f"if [ ! -d {shell_word(RESTORE_STATE_DIR)} ]; then {inner(home_prefix)}; "
        f'else S=$(cat {state} 2>/dev/null); case "$S" in complete|empty) {inner(home_prefix)};; '
        f'*) echo "{HOME_RECOVERY_NOTICE}"; {inner(recovery_prefix)};; esac; fi'
    )


def notebook_workload(
    session_id,
    user_id,
    session_type: str,
    *,
    organization_id: int | None = None,
    namespace: str | None = None,
    pod_name: str | None = None,
    service_name: str | None = None,
) -> NotebookWorkload:
    """The one way a notebook workload identity is built (reservation, launch, cleanup, stop).

    Names default to the launch naming rule; recorded names are passed in when they exist.
    """
    return NotebookWorkload(
        session_id=int(session_id),
        user_id=int(user_id or 0),
        session_type=session_type,
        namespace=namespace or DEFAULT_NOTEBOOK_NAMESPACE,
        pod_name=pod_name or notebook_pod_name(session_id),
        service_name=service_name or notebook_service_name(session_id),
        organization_id=int(organization_id) if organization_id is not None else None,
    )


def launch_workload(session_spec: dict, namespace: str) -> NotebookWorkload:
    """The workload a launch creates, with the same identity its ownership labels carry."""
    return notebook_workload(
        session_spec.get("session_id", 0),
        session_spec.get("user_id"),
        session_spec.get("session_type", "jupyter"),
        organization_id=session_spec.get("organization_id"),
        namespace=namespace,
    )


def ownership_labels(session_spec: dict) -> dict[str, str]:
    """Labels every resource of a session carries, so its owner can be verified before any delete."""
    labels = {
        "bioaf.io/managed": "true",
        "bioaf.io/session": str(session_spec.get("session_id", 0)),
        "bioaf.io/user": str(session_spec.get("user_id", "")),
        "bioaf.io/type": session_spec.get("session_type", "jupyter"),
    }
    if session_spec.get("organization_id") is not None:
        labels["bioaf.io/organization"] = str(session_spec["organization_id"])
    return labels


def notebook_service_name(session_id) -> str:
    """The LoadBalancer Service name launch gives an interactive session."""
    return f"bioaf-notebook-svc-{session_id}"


HOME_DIR = "/home/jovyan"
# The jupyter image's notebook user (jovyan) and group (users).
JUPYTER_UID = 1000
JUPYTER_GID = 100
JUPYTER_UID_GID = f"{JUPYTER_UID}:{JUPYTER_GID}"


def gateway_path(session_id) -> str:
    """The session's path on the protected notebook gateway; the IDE is configured to serve under it."""
    return f"/s/{int(session_id)}/"


def rstudio_git_ssh_setup(*, home_dir: str, username: str, ssh_private_key: str, known_hosts: str) -> str:
    """The RStudio session's Git SSH setup: the user's key, shipped/approved server keys, strict checking.

    Plan 03C: no key scan; ``~/.ssh/config`` makes every Git or ssh use in the session verify the
    server against the written known_hosts file.
    """
    escaped_key = ssh_private_key.replace("'", "'\\''")
    escaped_hosts = known_hosts.strip().replace("'", "'\\''")
    return (
        f"mkdir -p {home_dir}/.ssh && "
        f"printf '%s\\n' '{escaped_key}' > {home_dir}/.ssh/id_rsa && "
        f"chmod 600 {home_dir}/.ssh/id_rsa && "
        f"printf '%s\\n' '{escaped_hosts}' > {home_dir}/.ssh/known_hosts && "
        f"printf 'Host *\\n    StrictHostKeyChecking yes\\n    UserKnownHostsFile {home_dir}/.ssh/known_hosts\\n' "
        f"> {home_dir}/.ssh/config && "
        f"chmod 600 {home_dir}/.ssh/config && "
        f"chown -R {username}:{username} {home_dir}/.ssh && "
    )


class KubernetesNotebookProvider(NotebookProvider):
    """Kubernetes notebook backend with local mode for development."""

    # GCP access tokens expire after 3600s; rebuild client before that
    # GKE cluster config keys this provider reads from platform_config.
    _CONFIG_KEYS = [
        "gke_cluster_endpoint",
        "gke_cluster_ca_cert",
        "gcp_credential_source",
        "gcp_service_account_key",
        "gcp_service_account_email",
        "gcp_bootstrap_sa_email",
        "gke_cluster_name",
        "gcp_project_id",
        "gcp_zone",
        # Terminal-instruction setup names the cluster's location (GKE) or region (EKS).
        "gcp_region",
        # Terminal setup: the deployed GKE location and, on EKS, the account in the context alias.
        "gke_cluster_location",
        "aws_account_id",
        "aws_region",
        # The shared runner setting (GKE service account, EKS role) and, on EKS, its ARN mirror: read with the
        # cluster configuration each launch loads, never from a value carried by the request.
        "notebook_runner_sa_email",
        "notebook_runner_role_arn",
        # The stored key's version (set when it is saved): a staged key is never replaced backwards.
        "gcp_service_account_key_version",
    ]

    def __init__(self, session_factory=None, *, mode: ComputeMode | None = None):
        self._mode = compute_mode_for(mode)
        self._session_factory = session_factory
        # Notebook launches must survive a cluster teardown + redeploy mid-process,
        # so the connection rebuilds its client when the cluster identity changes
        # (fingerprint strategy) rather than only when the token TTL elapses.
        self._gke = GkeConnection(
            config_keys=self._CONFIG_KEYS,
            session_factory=session_factory,
            invalidate_client_on_force=False,
            refresh_strategy="fingerprint",
            skip_unused_credentials=True,
        )
        self._namespace_ready = False
        # The cluster instance ``_namespace_ready`` was established on (GkeConnection.instance_of).
        self._namespace_instance: str | None = None
        self._pod_identity_provider = None

    @property
    def _pod_identity(self):
        """The cloud-resolved PodIdentityProvider (lazy; GKE by default)."""
        if self._pod_identity_provider is None:
            from app.adapters.pod_identity import get_pod_identity_provider

            self._pod_identity_provider = get_pod_identity_provider()
        return self._pod_identity_provider

    @property
    def _cluster_config(self):
        """Cluster config is owned by the shared GKE connection."""
        return self._gke._cluster_config

    @_cluster_config.setter
    def _cluster_config(self, value):
        self._gke._cluster_config = value

    @property
    def _api_client(self):
        return self._gke._api_client

    @_api_client.setter
    def _api_client(self, value):
        self._gke._api_client = value

    @property
    def _client_created_at(self):
        return self._gke._client_created_at

    @_client_created_at.setter
    def _client_created_at(self, value):
        self._gke._client_created_at = value

    def capabilities(self) -> ProviderCapabilities:
        """Kubernetes notebook backend supports interactive notebook sessions."""
        return ProviderCapabilities(notebooks=True)

    @property
    def is_local(self) -> bool:
        return is_simulated(self._mode)

    async def launch_session(self, session_spec: dict) -> SessionInfo:
        d = self._local_launch_session(session_spec) if self.is_local else await self._k8s_launch_session(session_spec)
        return _session_info_from_dict(d)

    async def terminate_session(self, session_id: str, **kwargs) -> TerminationResult:
        d = (
            self._local_terminate_session(session_id)
            if self.is_local
            else await self._k8s_terminate_session(session_id=session_id, **kwargs)
        )
        return _session_termination_from_dict(d)

    async def get_session_status(self, session_id: str, **kwargs) -> SessionStatus:
        d = (
            self._local_get_session_status(session_id)
            if self.is_local
            else await self._k8s_get_session_status(session_id=session_id, **kwargs)
        )
        return _session_status_from_dict(d)

    async def list_sessions(self, filters: dict | None = None) -> list[SessionStatus]:
        items = self._local_list_sessions(filters) if self.is_local else await self._k8s_list_sessions(filters)
        return [_session_status_from_dict(d) for d in items]

    async def get_connection_command(self, session_id: str) -> str:
        """Unverified legacy form for a bare canonical session id (never an already-prefixed name).

        Terminal instructions use ``describe_connection``.
        """
        from app.adapters.kubernetes.exec_access import NOTEBOOK_CONTAINER, render_exec_command

        return render_exec_command(
            pod=notebook_pod_name(session_id),
            namespace=DEFAULT_NOTEBOOK_NAMESPACE,
            container=NOTEBOOK_CONTAINER,
            context=None,
        )

    def _connection_clients(self, expected: str | None = None):
        # Runs in the bounded worker thread under the provider error mapping. The fingerprint check
        # rebuilds the cached client when the freshly loaded config names another cluster; the live check
        # then reads through the cached client and its instance taken as one pair, and only on the recorded
        # instance (``expected``).
        if self._session_factory is not None:
            self._gke.client_for_loaded_config()
        api_client, instance = self._gke.client_entry()
        if expected and instance != expected:
            raise ConnectionUnavailableError(
                "The cluster this session ran on has been replaced or is not the one bioAF is connected to.",
                reason="cluster_changed",
            )
        if api_client is None:
            return self._gke.core_v1(), None
        return client.CoreV1Api(api_client=api_client), None

    def _gke_cluster_manager(self):
        """GKE ClusterManager client with platform_config credentials."""
        from google.cloud import container_v1

        from app.adapters.credentials import credential_injector

        credentials = credential_injector.load_gcp_credentials(self._cluster_config or {})
        return container_v1.ClusterManagerClient(credentials=credentials)

    def _gke_list_clusters(self, parent: str, timeout: float):
        """Blocking GKE list under ``parent``: the whole response (``missing_zones`` included),
        one attempt within ``timeout``."""
        return self._gke_cluster_manager().list_clusters(parent=parent, timeout=timeout, retry=None)

    def connection_reference(self, target: ConnectionTarget) -> ConnectionTarget:
        # A legacy record with no recorded pod gets the launch naming rule applied to its id.
        return target.model_copy(
            update={
                "provider_ref": target.provider_ref or notebook_pod_name(target.record_id),
                "namespace": target.namespace or DEFAULT_NOTEBOOK_NAMESPACE,
            }
        )

    async def describe_connection(self, target: ConnectionTarget) -> ConnectionDescription:
        from app.adapters.kubernetes import exec_access

        if self.is_local:
            raise ConnectionTargetInvalidError(
                "Terminal instructions are not available in simulated compute mode.", reason="simulated_mode"
            )
        target = self.connection_reference(target)
        if not target.cluster_instance or not target.pod_uid:
            # The shared access decision: without the recorded instance and Pod UID nothing is opened.
            raise ConnectionUnavailableError("bioAF could not confirm this session's workload.", reason="unconfirmed")

        backend = exec_access.backend_for_cluster_auth()

        async def load(budget: Callable[[], float]) -> dict:
            # Database reads only (plus GKE location discovery off the event loop); the client is
            # refreshed for this config in _connection_clients.
            if self._session_factory is not None:
                await self._gke.load_cluster_config(force=True)
            cfg = self._cluster_config if self._cluster_config is not None else {}
            if backend == "gke":
                await exec_access.discover_gke_location(
                    cfg, list_clusters=self._gke_list_clusters, session_factory=self._session_factory, budget=budget
                )
            return cfg

        return await exec_access.resolve_connection(
            target,
            default_namespace=DEFAULT_NOTEBOOK_NAMESPACE,
            backend=backend,
            load_config=load,
            clients=lambda: self._connection_clients(target.cluster_instance),
        )

    def connection_setup_guide(self) -> str:
        """The provider-selected guide for the loaded cluster settings, else the neutral fallback."""
        from app.adapters.kubernetes import exec_access
        from app.adapters.kubernetes.connection import KUBECTL_SETUP_GUIDE
        from app.exceptions import ConnectionTargetInvalidError

        try:
            backend = exec_access.backend_for_cluster_auth()
            return exec_access.cluster_access(
                backend, self._cluster_config or {}, DEFAULT_NOTEBOOK_NAMESPACE
            ).setup_guide
        except ConnectionTargetInvalidError:
            return KUBECTL_SETUP_GUIDE

    async def sync_session_storage(  # type: ignore[override]
        self,
        session_id: str,
        *,
        pod_name: str,
        namespace: str = DEFAULT_NOTEBOOK_NAMESPACE,
        gcs_prefix: str,
        local_dir: str = HOME_DIR,
        workload: NotebookWorkload | None = None,
        **kwargs,
    ) -> None:
        """Save the running session's home, as Stop does: guarded by the restore evidence, in ``gcs-sync``.

        Raises when the Pod is not this session's (live labels), when the cluster instance changed, or when
        the save does not report a zero exit status. The caller decides what to tell the user.
        """
        if self.is_local:
            return
        from app.adapters.notebooks.lifecycle import pod_ownership
        from app.adapters.registry import get_storage_adapter

        from app.adapters.kubernetes.workload_authority import exec_target

        # The one authority rule for a Pod command (``exec_target``): the session's recorded cluster and Pod UID, never
        # a Pod matched by its labels or reached on whatever cluster the client targets now.
        target, why_not = exec_target(workload)
        if target is None:
            raise RuntimeError(f"manual sync skipped: {why_not}")
        core_client, _instance = await self._client_on(target.cluster_instance)
        pod_name, namespace = target.pod_name, target.namespace
        ownership = await asyncio.to_thread(pod_ownership, core_client, target)
        if ownership != "owned":
            raise RuntimeError(f"manual sync skipped: the pod is not this session's ({ownership})")
        storage = get_storage_adapter()
        key = "/secrets/gcp/key.json"
        auth = storage.cli_auth_command(key)
        auth_prefix = f"if [ -f {shell_word(key)} ]; then {auth}; fi; " if auth else ""
        bucket = gcs_prefix.split("://", 1)[-1].split("/", 1)[0]
        recovery = home_recovery_prefix(storage, bucket, target.session_id)
        shell = home_save_shell(storage, local_dir, gcs_prefix, recovery, auth_prefix=auth_prefix)
        logger.info("Syncing session data to storage from pod %s", pod_name)
        output = await k8s_exec(
            core_client.connect_get_namespaced_pod_exec,
            name=pod_name,
            namespace=namespace,
            container="gcs-sync",
            command=with_exit_status(["/bin/sh", "-c", shell]),
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
            timeout=60,
        )
        require_clean_exit(output, "home directory sync")
        logger.info("Storage sync complete for pod %s", pod_name)

    # -- K8s client helpers --

    async def load_cluster_config(self, force: bool = False) -> dict:
        """Read GKE cluster config from platform_config (shared connection)."""
        return await self._gke.load_cluster_config(force=force)

    def _build_out_of_cluster_client(self) -> client.ApiClient:
        return self._gke.build_out_of_cluster_client()

    def _is_token_expired(self) -> bool:
        return self._gke.is_token_expired()

    async def _get_api_client_async(self) -> client.ApiClient:
        return await self._gke.get_api_client_async()

    def _get_api_client(self) -> client.ApiClient:
        return self._gke.get_api_client()

    def _get_k8s_core_client(self):
        """Get a Kubernetes CoreV1Api client. Tests mock this method."""
        return self._gke.core_v1()

    def _get_k8s_rbac_client(self):
        """Get a Kubernetes RbacAuthorizationV1Api client. Tests mock this method."""
        return self._gke.rbac_v1()

    # -- Namespace setup --

    async def ensure_notebook_namespace(
        self, namespace: str = DEFAULT_NOTEBOOK_NAMESPACE, gcp_sa_email: str = "", handle=None
    ) -> None:
        """Ensure the notebook namespace and runner service account exist, bound to ``gcp_sa_email``.

        GKE patches the pod-identity annotation and logs a failure, as before. EKS confirms the IRSA
        binding on every call (``ServiceAccountBindingError`` when it cannot), because a pod whose
        account lacks it runs with the node's instance role.
        """
        from kubernetes.client.rest import ApiException

        # The caller's acquisition (a launch sets up and creates on one cluster), or this call's own.
        if handle is None:
            handle = await self._acquire(None, refresh=False, rbac=True)
        eks = on_eks()
        if self._namespace_ready and self._namespace_instance != handle.instance:
            # Set up on another cluster instance: a replacement starts with no namespace or account.
            self._namespace_ready = False
        if self._namespace_ready:
            await self._bind_runner(namespace, gcp_sa_email, eks, handle.core)
            return
        if handle.rbac is None:
            # Setup needs RBAC too: acquired for the same verified instance as the caller's handle.
            handle = await self._acquire(handle.instance, refresh=False, rbac=True)

        core_v1, rbac_v1 = handle.core, handle.rbac

        try:
            await k8s_call(core_v1.read_namespace, name=namespace)
            logger.info("Namespace %s already exists, skipping setup", namespace)
            # A namespace created by an older release can lack the runner account (or its annotation).
            await k8s_call(
                ensure_service_account,
                core_v1,
                namespace=namespace,
                service_account=NOTEBOOK_RUNNER_SERVICE_ACCOUNT,
                annotations=self._pod_identity.pod_identity_annotations(gcp_sa_email),
            )
            # The pods never mount the runner's Kubernetes token, so the edit grant older releases gave it goes.
            await k8s_call(
                retire_runner_edit_binding,
                rbac_v1,
                namespace=namespace,
                binding="bioaf-notebook-runner-binding",
                service_account=NOTEBOOK_RUNNER_SERVICE_ACCOUNT,
            )
            await self._bind_runner(namespace, gcp_sa_email, eks, core_v1)
            self._namespace_ready = True
            self._namespace_instance = handle.instance
            return
        except ApiException as e:
            if e.status != 404:
                raise

        await k8s_call(
            core_v1.create_namespace,
            body=client.V1Namespace(
                metadata=client.V1ObjectMeta(
                    name=namespace,
                    labels={"bioaf.io/managed": "true"},
                )
            ),
        )
        logger.info("Created namespace %s", namespace)

        # KSA annotations binding the pod to a cloud IAM identity (GKE Workload
        # Identity today); empty when no SA email is configured.
        sa_annotations = self._pod_identity.pod_identity_annotations(gcp_sa_email)

        await k8s_call(
            core_v1.create_namespaced_service_account,
            namespace=namespace,
            body=client.V1ServiceAccount(
                metadata=client.V1ObjectMeta(
                    name=NOTEBOOK_RUNNER_SERVICE_ACCOUNT,
                    labels={"bioaf.io/managed": "true"},
                    annotations=sa_annotations or None,
                )
            ),
        )
        logger.info("Created service account bioaf-notebook-runner in %s", namespace)

        if eks:
            await self._bind_runner(namespace, gcp_sa_email, eks, core_v1)
        self._namespace_ready = True
        self._namespace_instance = handle.instance

    async def _bind_runner(self, namespace: str, identity: str, eks: bool, core_v1) -> None:
        """Patch the runner binding (GKE, failures logged) or confirm it (EKS, failures raised), on the
        operation's cluster (``core_v1``)."""
        if not eks and not identity:
            return
        if eks:
            await k8s_call(
                confirm_service_account_annotations,
                core_v1,
                namespace=namespace,
                service_account=NOTEBOOK_RUNNER_SERVICE_ACCOUNT,
                desired=self._pod_identity.pod_identity_annotations(identity),
                workload="notebook session",
            )
        else:
            await k8s_call(self._patch_sa_annotation, core_v1, namespace, identity)

    def _runner_identity(self, cfg: Mapping[str, Any]) -> str:
        """The runner identity from ``cfg``, the launch's freshly loaded cluster configuration
        (``ClusterHandle.config``): the shared runner setting, and on EKS also its role ARN mirror."""
        candidates = [cfg.get("notebook_runner_sa_email", "")]
        if on_eks():
            candidates.append(cfg.get("notebook_runner_role_arn"))
        return recorded_identity(candidates, workload="notebook session")

    def _ensure_gcs_secret(self, namespace: str, core_client, cfg: Mapping[str, Any], session_spec: dict):
        """The session's own key Secret for GCS access through ``core_client`` with the key from ``cfg`` (the
        client and configuration of one cluster, ``ClusterHandle``), by the one staging rule
        (``key_secret.stage_workload_key``: key mode only, immutable, this session's own, never replaced, so a
        later rotation never reaches its containers): its verified identity (``StagedSecret``) when it may be
        mounted, else None."""
        from app.adapters.kubernetes import key_secret

        discovery = launch_workload(session_spec, namespace).model_copy(update={"strict": False})
        try:
            return key_secret.stage_workload_key(
                core_client,
                namespace=namespace,
                name=key_secret_name(session_spec.get("session_id", 0)),
                cfg=cfg,
                uses_key=self._gke.uses_credential("gcp_service_account_key"),
                labels=ownership_labels(session_spec),
                owned=lambda obj: secret_is_owned(obj, discovery),
            )
        except key_secret.KeySecretConflict:
            raise
        except Exception as exc:
            logger.warning("Error staging the GCS key secret (error_type=%s)", type(exc).__name__)
            return None

    def _patch_sa_annotation(self, core_v1, namespace: str, gcp_sa_email: str) -> None:
        """Ensure the bioaf-notebook-runner KSA carries the pod-identity binding (the upgrade path, where it
        predates pod identity)."""
        ensure_service_account_annotations(
            core_v1,
            namespace=namespace,
            service_account=NOTEBOOK_RUNNER_SERVICE_ACCOUNT,
            desired=self._pod_identity.pod_identity_annotations(gcp_sa_email),
        )

    # -- K8s API implementations (production) --

    def _build_pod_manifest(self, session_spec: dict, has_gcs_secret: bool = False) -> dict:
        """Build a Kubernetes Pod manifest from a session spec.

        Extracted from _k8s_launch_session so it can be unit-tested without
        requiring a live K8s API client.
        """
        session_id = session_spec.get("session_id", 0)
        session_type = session_spec.get("session_type", "jupyter")
        user_id = session_spec.get("user_id", 0)
        namespace = DEFAULT_NOTEBOOK_NAMESPACE

        pod_name = notebook_pod_name(session_id)
        working_bucket = session_spec.get("working_bucket", "bioaf-working")
        # Stage data through the cloud-selected storage adapter so the staged URIs
        # and copy commands match the backend (gs:// + gcloud on GCS; s3:// + aws on
        # S3). The init/sidecar containers run the adapter's staging_image, so a
        # hardcoded gs:// / gsutil here would break a non-GCS install (e.g. on AWS
        # the amazon/aws-cli staging image has no gsutil and cannot read gs://).
        from app.adapters.registry import get_storage_adapter

        from app.adapters.session_files import notebook_home_prefix

        storage_adapter = get_storage_adapter()
        # The destination the application recorded with the reservation (else the same rule).
        gcs_home_prefix = session_spec.get("home_prefix") or notebook_home_prefix(
            storage_adapter, working_bucket, user_id
        )

        # Determine container command based on session type
        if session_type == "jupyter":
            container_port = 8888
            # Plan 03.5A: served only through the protected gateway, under its session path, with its
            # own token (JUPYTER_TOKEN, from the session's Secret) as defense in depth.
            container_command = [
                "jupyter",
                "lab",
                "--ip=0.0.0.0",
                f"--port={container_port}",
                "--no-browser",
                f"--ServerApp.base_url={gateway_path(session_id)}",
            ]
        elif session_type == "ssh":
            # SSH work node (ADR-034): sshd as main process with PAM auth
            session_creds = session_spec.get("session_credentials")
            if not session_creds:
                raise ValidationError("Session credentials are required for SSH work nodes")

            container_port = 22
            cred_username = session_creds["username"]
            cred_password = session_creds.get("password_hash") or session_creds.get("password", "")
            home_dir = f"/home/{cred_username}"

            if cred_password.startswith("$2"):
                chpasswd_cmd = f"echo '{cred_username}:{cred_password}' | chpasswd -e"
            else:
                chpasswd_cmd = f"echo '{cred_username}:{cred_password}' | chpasswd"

            # Write heartbeat token to /etc/bioaf/token for the bioaf CLI
            heartbeat_token = session_spec.get("heartbeat_token", "")
            startup_script = (
                f"useradd -m -d {home_dir} -s /bin/bash {cred_username} || true && "
                f"{chpasswd_cmd} && "
                f"chown -R {cred_username}:{cred_username} {home_dir} && "
                f"mkdir -p /etc/bioaf && echo '{heartbeat_token}' > /etc/bioaf/token && "
                "mkdir -p /run/sshd && "
                "exec /usr/sbin/sshd -D"
            )
            container_command = ["/bin/sh", "-c", startup_script]
        elif session_type == "headless":
            # Headless (non-interactive) execution (lit_validation Level-3): run the injected,
            # already-parameterized notebook to completion with nbconvert, writing any result files
            # to /outputs, then exit. Completion is detected off THIS container's terminated state
            # (the gcs-sync sidecar keeps the pod phase Running), and terminate_session syncs /outputs
            # the same way it does for interactive sessions. The kernel is whatever the template
            # declares (IRkernel for the R DE/DA templates; python3 otherwise).
            import base64
            import json as _json

            notebook_json = session_spec.get("notebook_json")
            if notebook_json is None:
                raise ValidationError("headless execution requires notebook_json in the session spec")
            nb_b64 = base64.b64encode(_json.dumps(notebook_json).encode()).decode()
            cell_timeout = int(session_spec.get("cell_timeout_seconds", 3600))
            container_port = 8888  # unused; a headless run exposes no server
            exec_script = (
                "set -e && mkdir -p /outputs /tmp/exec && cd /tmp/exec && "
                f"printf '%s' '{nb_b64}' | base64 -d > input.ipynb && "
                "jupyter nbconvert --to notebook --execute --output executed.ipynb "
                f"--ExecutePreprocessor.timeout={cell_timeout} input.ipynb && "
                "cp -f /tmp/exec/executed.ipynb /outputs/ 2>/dev/null || true"
            )
            container_command = ["/bin/sh", "-c", exec_script]
        else:
            # RStudio uses PAM auth -- session credentials are required.
            # User creation must happen inside the main container (not an
            # init container) because /etc/passwd and /etc/shadow are part
            # of each container's own root filesystem and are not shared.
            session_creds = session_spec.get("session_credentials")
            if not session_creds:
                raise ValidationError("Session credentials are required for RStudio sessions")

            container_port = 8787
            cred_username = session_creds["username"]
            cred_password = session_creds.get("password_hash") or session_creds.get("password", "")

            if cred_password.startswith("$2"):
                chpasswd_cmd = f"echo '{cred_username}:{cred_password}' | chpasswd -e"
            else:
                chpasswd_cmd = f"echo '{cred_username}:{cred_password}' | chpasswd"

            # SSH key setup for git
            ssh_setup = ""
            ssh_private_key = session_spec.get("ssh_private_key")
            if ssh_private_key:
                ssh_setup = rstudio_git_ssh_setup(
                    home_dir=HOME_DIR,
                    username=cred_username,
                    ssh_private_key=ssh_private_key,
                    known_hosts=session_spec.get("git_known_hosts") or github_known_hosts(),
                )

            # Build git setup commands if git_config is provided
            git_setup = ""
            git_config = session_spec.get("git_config")
            if git_config:
                repo_url = git_config["repo_url"]
                branch = git_config["branch"]
                git_user_name = git_config.get("user_name", "bioaf")
                git_user_email = git_config.get("user_email", "bioaf@localhost")
                git_setup = (
                    f"git config --global user.name '{git_user_name}' && "
                    f"git config --global user.email '{git_user_email}' && "
                    f"git config --global init.defaultBranch main && "
                    f"cd {HOME_DIR} && "
                    f"git clone {repo_url} notebooks 2>/dev/null || "
                    f"(mkdir -p notebooks && cd notebooks && git init && "
                    f"git remote add origin {repo_url} && "
                    f"echo '# Notebook workspace' > README.md && "
                    f"git add -A && git commit -m 'Initial commit' && "
                    f"git push -u origin main 2>/dev/null) && "
                    f"cd {HOME_DIR}/notebooks && "
                    f"git checkout -b {branch} && "
                    f"chown -R {cred_username}:{cred_username} {HOME_DIR}/notebooks && "
                )

            startup_script = (
                f"useradd -m -d {HOME_DIR} -s /bin/bash {cred_username} || true && "
                f"{chpasswd_cmd} && "
                f"chown -R {cred_username}:{cred_username} {HOME_DIR} && "
                f"{ssh_setup}"
                f"{git_setup}"
                f"exec /usr/lib/rstudio-server/bin/rserver "
                f"--www-address=0.0.0.0 --www-port={container_port} --server-daemonize=0 "
                f"--www-root-path={gateway_path(session_id)}"
            )
            container_command = ["/bin/sh", "-c", startup_script]

        # Determine home directory and GCS prefix based on session type
        if session_type == "ssh":
            session_creds = session_spec.get("session_credentials", {})
            cred_username = session_creds.get("username", "bioaf")
            home_dir = f"/home/{cred_username}"
            gcs_home_prefix = storage_adapter.build_uri(working_bucket, f"home/{user_id}/")
        else:
            home_dir = HOME_DIR

        # The init/sidecar containers that stage data run the storage backend's
        # CLI image (CopyStager seam); GCS -> google/cloud-sdk:slim, S3 ->
        # amazon/aws-cli. The same adapter supplies read-only input mounts
        # (ReadOnlyInputMount seam).
        staging_image = storage_adapter.staging_image()

        # Build the home stage-in init container (CopyStager sync seam)
        if session_type in INTERACTIVE_SESSION_TYPES:
            # Interactive homes record whether the restore completed (see home_save_shell).
            sync_in_cmd = [
                "/bin/sh",
                "-c",
                storage_adapter.home_restore_shell(
                    gcs_home_prefix,
                    home_dir,
                    f"{RESTORE_STATE_DIR}/{HOME_RESTORE_STATE}",
                    exclude=INJECTED_HOME_CREDENTIALS,
                ),
            ]
        else:
            sync_in_cmd = storage_adapter.sync_in_command(gcs_home_prefix, home_dir)
        if session_type == "jupyter" and len(sync_in_cmd) == 3 and sync_in_cmd[:2] == ["/bin/sh", "-c"]:
            # The init container restores the saved home as root, but JupyterLab runs as jovyan
            # (uid 1000, gid 100) and must write under it: hand it over, and drop the previous
            # server's runtime files (connection files valid only for a server that has exited).
            # RStudio runs as root and chowns its own home at startup.
            runtime_dir = f"{home_dir}/.local/share/jupyter/runtime"
            sync_in_cmd = [
                "/bin/sh",
                "-c",
                f"{sync_in_cmd[2]}; rm -rf {shell_word(runtime_dir)}; chown -R {JUPYTER_UID_GID} {shell_word(home_dir)}",
            ]
        init_container = {
            "name": "gcs-sync-in",
            "image": staging_image,
            "command": sync_in_cmd,
            "volumeMounts": [{"name": "home", "mountPath": home_dir}],
        }
        has_restore_state = session_type in INTERACTIVE_SESSION_TYPES
        if has_restore_state:
            init_container["volumeMounts"].append({"name": RESTORE_STATE_VOLUME, "mountPath": RESTORE_STATE_DIR})

        init_containers = [init_container]

        # Build main container
        image = session_spec.get("image", "bioaf-scrna:latest")
        volume_mounts = [{"name": "home", "mountPath": home_dir}]
        volumes = [{"name": "home", "emptyDir": {"sizeLimit": "10Gi"}}]

        # Input file data sync init container
        input_files = session_spec.get("input_files", [])
        if input_files:
            # Create subdirectories and copy files preserving hierarchy, through the storage
            # adapter's copy command on every backend: each URI and path is one literal argument,
            # whatever the uploaded filename contains. A relative path that would leave /data is
            # refused before the pod exists.
            copy_cmds: list[str] = []
            inventory_lines = ["# File Inventory", "", "Files mounted at session start:", ""]
            for f in input_files:
                dest_path = f"/data/{safe_relative_path(f['relative_path'])}"
                copy_cmds.append(
                    f"mkdir -p {shell_word(posixpath.dirname(dest_path))} && "
                    f"{storage_adapter.cli_copy_in(f['gcs_uri'], dest_path)}"
                )
                inventory_lines.append(f"- /data/{f['relative_path']} (source: {f['gcs_uri']})")
            # FILE_INVENTORY.md is written by printf from one quoted argument: no heredoc, so no
            # delimiter a filename could end early, and no expansion of backticks or $().
            inventory_content = "\n".join(inventory_lines)
            copy_cmds.append(f"printf '%s\\n' {shell_word(inventory_content)} > /data/FILE_INVENTORY.md")
            data_sync_cmd = " && ".join(copy_cmds)
            init_containers.append(
                {
                    "name": "gcs-data-sync",
                    "image": staging_image,
                    "command": ["/bin/sh", "-c", data_sync_cmd],
                    "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                }
            )
            volumes.append({"name": "data", "emptyDir": {"sizeLimit": "50Gi"}})
            volume_mounts.append({"name": "data", "mountPath": "/data", "readOnly": True})

        # Writable /outputs/ directory for all session types (ADR-040)
        volume_mounts.append({"name": "outputs", "mountPath": "/outputs"})
        volumes.append({"name": "outputs", "emptyDir": {"sizeLimit": "50Gi"}})

        # Pod annotations the read-only input mounts require (e.g. GCS gcsfuse
        # CSI sidecar injection); accumulated from the ReadOnlyInputMount seam.
        input_mount_annotations: dict[str, str] = {}

        # SSH work nodes get additional volumes: scratch and data mounts
        if session_type == "ssh":
            volume_mounts.append({"name": "scratch", "mountPath": "/scratch"})
            volumes.append({"name": "scratch", "emptyDir": {"sizeLimit": "100Gi"}})

            # Read-only object input mounts (ReadOnlyInputMount seam): the storage
            # backend supplies the volume / mount / pod annotations (GCS gcsfuse CSI).
            data_mount_paths = session_spec.get("data_mount_paths", [])
            for i, mount_path in enumerate(data_mount_paths):
                volume, volume_mount, pod_annotations = storage_adapter.input_mount_spec(
                    name=f"data-{i}",
                    bucket=working_bucket,
                    mount_path=f"/data/{mount_path.lstrip('/')}",
                )
                volume_mounts.append(volume_mount)
                volumes.append(volume)
                input_mount_annotations.update(pod_annotations)

        notebook_container: dict = {
            "name": "notebook",
            "image": image,
            "command": container_command,
            "ports": [{"containerPort": container_port}],
            "volumeMounts": volume_mounts,
            "resources": {
                "requests": {
                    "cpu": str(session_spec.get("cpu_cores", 2)),
                    "memory": f"{session_spec.get('memory_gb', 4)}Gi",
                },
                "limits": {
                    "cpu": str(session_spec.get("cpu_cores", 2)),
                    "memory": f"{session_spec.get('memory_gb', 4)}Gi",
                },
            },
        }

        # RStudio and SSH require root for user management (RStudio's PAM launcher; R sessions run as
        # the signed-in user). Jupyter never runs as root (plan 03.5B).
        if session_type in ("rstudio", "ssh"):
            notebook_container["securityContext"] = {"runAsUser": 0}
        elif session_type == "jupyter":
            notebook_container["securityContext"] = {
                "runAsUser": JUPYTER_UID,
                "runAsGroup": JUPYTER_GID,
                "runAsNonRoot": True,
                "allowPrivilegeEscalation": False,
            }
            notebook_container.setdefault("env", []).extend(
                [
                    {
                        "name": "JUPYTER_TOKEN",
                        "valueFrom": {"secretKeyRef": {"name": access_secret_name(session_id), "key": "token"}},
                    },
                    # Merged with the image's own config: accept the token from the gateway's header.
                    {"name": "JUPYTER_CONFIG_PATH", "value": JUPYTER_CONFIG_DIR},
                ]
            )
            volumes.append(
                {
                    "name": "bioaf-jupyter-config",
                    "secret": {
                        "secretName": access_secret_name(session_id),
                        "items": [{"key": JUPYTER_CONFIG_KEY, "path": "jupyter_server_config.py"}],
                    },
                }
            )
            notebook_container["volumeMounts"].append(
                {"name": "bioaf-jupyter-config", "mountPath": JUPYTER_CONFIG_DIR, "readOnly": True}
            )
        if session_type in INTERACTIVE_SESSION_TYPES:
            # Readiness from the IDE itself (plan 03.5C): Jupyter's API root and RStudio's sign-in page
            # answer only once the IDE is serving. The startup probe covers initialization within the
            # 30-minute launch deadline.
            probe_path = f"{gateway_path(session_id)}api" if session_type == "jupyter" else "/auth-sign-in"
            http_get = {"path": probe_path, "port": container_port}
            notebook_container["startupProbe"] = {"httpGet": http_get, "periodSeconds": 10, "failureThreshold": 150}
            notebook_container["readinessProbe"] = {
                "httpGet": dict(http_get),
                "periodSeconds": 10,
                "failureThreshold": 3,
            }

        # GPU support for SSH work nodes
        gpu = session_spec.get("gpu")
        if gpu and session_type == "ssh":
            notebook_container["resources"]["limits"]["nvidia.com/gpu"] = "1"

        # Determine node pool based on session type
        node_pool = session_spec.get("node_pool", "interactive")

        # Git auto-commit sidecar
        containers = [notebook_container]
        git_config = session_spec.get("git_config")
        if git_config:
            git_branch = git_config.get("branch", f"session/{session_id}")
            git_user_name = git_config.get("user_name", "bioaf")
            git_user_email = git_config.get("user_email", "bioaf@localhost")
            notebooks_dir = f"{home_dir}/notebooks"
            autocommit_script = (
                f"git config --global user.name '{git_user_name}' && "
                f"git config --global user.email '{git_user_email}' && "
                "LAST_COMMIT=$(date +%s) && "
                "while true; do "
                "  sleep 60; "
                f"  cd {notebooks_dir} 2>/dev/null || continue; "
                "  NOW=$(date +%s); "
                "  DIFF=$((NOW - LAST_COMMIT)); "
                '  if [ $DIFF -ge 900 ] && [ -n "$(git status --porcelain 2>/dev/null)" ]; then '
                f'    git add -A && git commit -m "Auto-save: $(date -u +%Y-%m-%dT%H:%M:%SZ)" && git push origin {git_branch} && '
                "    LAST_COMMIT=$(date +%s); "
                "  fi; "
                "done"
            )
            containers.append(
                {
                    "name": "git-autocommit",
                    "image": GIT_CLIENT_IMAGE,
                    "command": ["/bin/sh", "-c", autocommit_script],
                    "volumeMounts": [{"name": "home", "mountPath": home_dir}],
                }
            )

        # Mount GCS SA key secret into all init containers and the main container
        # so gsutil / GCP client libraries can authenticate.
        # On GKE with Workload Identity enabled, gsutil prefers the metadata
        # server over GOOGLE_APPLICATION_CREDENTIALS, so we explicitly activate
        # the service account in each init container command.
        _GCS_KEY_PATH = "/secrets/gcp/key.json"
        _GCS_AUTH_PREFIX = f"gcloud auth activate-service-account --key-file={_GCS_KEY_PATH} && "
        if has_gcs_secret:
            gcs_vol_mount = {"name": "gcp-sa-key", "mountPath": "/secrets/gcp", "readOnly": True}
            gcs_env = {"name": "GOOGLE_APPLICATION_CREDENTIALS", "value": _GCS_KEY_PATH}
            for ic in init_containers:
                ic.setdefault("volumeMounts", []).append(gcs_vol_mount)
                ic.setdefault("env", []).append(gcs_env)
                # Prepend gcloud auth activation to the shell command
                cmd: list[str] = ic.get("command", [])
                if len(cmd) >= 3 and cmd[0] == "/bin/sh" and cmd[1] == "-c":
                    cmd[2] = _GCS_AUTH_PREFIX + str(cmd[2])
            notebook_container.setdefault("env", []).append(gcs_env)
            notebook_container["volumeMounts"].append(gcs_vol_mount)
            # The session's own immutable key Secret (``key_secret_name``), never a shared one a rotation replaces.
            volumes.append({"name": "gcp-sa-key", "secret": {"secretName": key_secret_name(session_id)}})

        # GCS sync sidecar: sleeps until exec'd at shutdown to sync /outputs/
        # and capture scripts. Uses google/cloud-sdk:slim which has gsutil.
        gcs_sync_mounts = [
            {"name": "outputs", "mountPath": "/outputs"},
            {"name": "home", "mountPath": home_dir},
        ]
        if has_restore_state:
            gcs_sync_mounts.append({"name": RESTORE_STATE_VOLUME, "mountPath": RESTORE_STATE_DIR, "readOnly": True})
            volumes.append({"name": RESTORE_STATE_VOLUME, "emptyDir": {"sizeLimit": "1Mi"}})
        gcs_sync_env: list[dict] = []
        if has_gcs_secret:
            gcs_sync_mounts.append({"name": "gcp-sa-key", "mountPath": "/secrets/gcp", "readOnly": True})
            gcs_sync_env.append({"name": "GOOGLE_APPLICATION_CREDENTIALS", "value": _GCS_KEY_PATH})
        containers.append(
            {
                "name": "gcs-sync",
                "image": staging_image,
                "command": ["/bin/sh", "-c", "trap 'exit 0' TERM; while true; do sleep 3600; done"],
                "volumeMounts": gcs_sync_mounts,
                "env": gcs_sync_env,
                "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}},
            }
        )

        # Pod annotations required by the read-only input mounts (e.g. the GCS
        # FUSE CSI driver's sidecar-injection annotation), supplied by the seam.
        annotations: dict[str, str] = dict(input_mount_annotations)

        # Pod manifest
        metadata: dict = {
            "name": pod_name,
            "namespace": namespace,
            "labels": {
                **ownership_labels(session_spec),
                "bioaf.io/pool": node_pool,
                # Reachable only through the protected notebook gateway (plan 03.5A).
                **({"bioaf.io/access": "gateway"} if session_type in INTERACTIVE_SESSION_TYPES else {}),
            },
        }
        if annotations:
            metadata["annotations"] = annotations

        pod_manifest = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": metadata,
            "spec": {
                "nodeSelector": {"bioaf.io/pool": node_pool},
                "tolerations": [
                    {
                        "key": "bioaf.io/pool",
                        "value": node_pool,
                        "effect": "NoSchedule",
                    }
                ],
                "serviceAccountName": NOTEBOOK_RUNNER_SERVICE_ACCOUNT,
                # The runner account can act in the shared notebook namespace (other sessions' Pods and
                # Secrets), so its API token is never mounted where user code runs (plan 03.5A). Cloud
                # identity does not use it: GKE Workload Identity and EKS IRSA/Pod Identity inject
                # their own credentials.
                "automountServiceAccountToken": False,
                "initContainers": init_containers,
                "containers": containers,
                "volumes": volumes,
                "restartPolicy": "Never",
            },
        }

        # Stash gcs_home_prefix on the manifest for the caller to use
        pod_manifest["_gcs_home_prefix"] = gcs_home_prefix

        return pod_manifest

    async def _k8s_launch_session(self, session_spec: dict) -> dict:
        """Launch a notebook pod on the GKE interactive node pool."""
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        # One acquisition for the whole launch: namespace setup, the credentials Secret and every create use
        # clients for one cluster, verified against the reservation's instance (a client for any other one,
        # a replacement, creates nothing), and the instance recorded is that cluster's.
        handle = await self._acquire(session_spec.get("cluster_instance"))

        session_id = session_spec.get("session_id", 0)
        namespace = DEFAULT_NOTEBOOK_NAMESPACE

        # The runner and the staged key come from the handle's configuration: the cluster its clients reach,
        # never settings another operation's refresh loaded for another cluster.
        runner = self._runner_identity(handle.config)
        await self.ensure_notebook_namespace(namespace, gcp_sa_email=runner, handle=handle)

        # The key Secret from the configuration as stored now (for this cluster): a mode or key changed since the
        # cluster was acquired is the one staged (or not).
        from app.adapters.kubernetes.key_secret import staging_config

        try:
            current = await staging_config(
                self._gke, handle, uses_key=self._gke.uses_credential("gcp_service_account_key")
            )
        except ClusterTargetMismatch as exc:
            raise NotebookClusterChangedError(
                "The cluster could not be confirmed while the session was being started."
            ) from exc
        staged_key = (
            await k8s_call(self._ensure_gcs_secret, namespace, handle.core, current, session_spec)
            if current is not None
            else None
        )
        has_gcs_secret = staged_key is not None
        # Everything this launch creates, with the identity its create (or adoption) returned, from the first
        # object (the staged key Secret) on: any later failure reports exactly these (``LaunchIncomplete``).
        created: dict[str, str | None] = {
            "key_secret_uid": staged_key.uid if staged_key is not None else None,
            "access_secret_uid": None,
            "pod_uid": None,
            "home_prefix": None,
        }
        try:
            return await self._k8s_create_session_objects(session_spec, handle, namespace, has_gcs_secret, created)
        except LaunchIncomplete:
            raise
        except Exception as exc:
            if not any(created[key] for key in ("key_secret_uid", "access_secret_uid", "pod_uid")):
                raise
            # Nothing is deleted here (a Pod whose create reply was lost may exist and need its Secrets): the
            # application records these identities and its shared, claimed cleanup decides.
            evidence = SessionInfo(
                session_id=str(session_id),
                status="starting",
                pod_name=notebook_pod_name(session_id),
                namespace=namespace,
                cluster_instance=handle.instance,
                **created,
            )
            # A failed step's own description, with the API error (or timeout) as the cause.
            cause = exc.__cause__ if isinstance(exc, _LaunchStepFailed) and exc.__cause__ is not None else exc
            raise LaunchIncomplete(evidence, str(exc) or type(exc).__name__) from cause

    async def _k8s_create_session_objects(
        self, session_spec: dict, handle, namespace: str, has_gcs_secret: bool, created: dict
    ) -> dict:
        """The launch's objects after its key Secret, each identity added to ``created`` as it is returned."""
        session_id = session_spec.get("session_id", 0)

        pod_manifest = self._build_pod_manifest(session_spec, has_gcs_secret=has_gcs_secret)
        gcs_home_prefix = pod_manifest.pop("_gcs_home_prefix")
        created["home_prefix"] = gcs_home_prefix

        # Re-derive pod_name from session_id rather than reading it off the
        # manifest dict. Reading off the dict would propagate CodeQL taint from
        # the chpasswd command embedded in pod_manifest into pod_name, which
        # then trips py/clear-text-logging at every subsequent log call.
        pod_name = notebook_pod_name(session_id)
        service_name = notebook_service_name(session_id)

        session_type = session_spec.get("session_type", "jupyter")
        if session_type == "jupyter":
            container_port = 8888
        elif session_type == "ssh":
            container_port = 22
        else:
            container_port = 8787

        core_client, pinned_instance = handle.core, handle.instance
        secret_name = access_secret_name(session_id) if session_type == "jupyter" else None
        workload = launch_workload(session_spec, namespace).model_copy(update={"cluster_instance": pinned_instance})
        # A lost create reply is read back and adopted by its labels: an explicit discovery (a verified create
        # result, on the instance this launch acquired), the only place a launch matches without a UID.
        discovery = workload.model_copy(update={"strict": False})
        access_secret = None
        if secret_name:
            access_secret = await self._create_or_adopt(
                "secret",
                secret_name,
                core_client.read_namespaced_secret,
                lambda obj: secret_is_owned(obj, discovery),
                core_client.create_namespaced_secret,
                namespace=namespace,
                body={
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": secret_name, "namespace": namespace, "labels": ownership_labels(session_spec)},
                    "type": "Opaque",
                    "stringData": {
                        "token": session_spec.get("ide_secret") or secrets.token_urlsafe(32),
                        JUPYTER_CONFIG_KEY: JUPYTER_GATEWAY_CONFIG,
                    },
                },
            )
        # Each Secret with the identity its create (or adoption) returned: owner attachment is bound to it, and the
        # launch reports it (complete or partial) so the application records it and deletes it only under it.
        access_uid = getattr(getattr(access_secret, "metadata", None), "uid", None)
        access_uid = access_uid if isinstance(access_uid, str) else None
        created["access_secret_uid"] = access_uid
        key_uid = created["key_secret_uid"]
        created_pod = await self._create_or_adopt(
            "pod",
            pod_name,
            core_client.read_namespaced_pod,
            lambda obj: pod_is_owned(obj, discovery),
            core_client.create_namespaced_pod,
            namespace=namespace,
            body=pod_manifest,
        )
        logger.info("Created pod %s in %s", pod_name, namespace)
        pod_uid = getattr(getattr(created_pod, "metadata", None), "uid", None)
        created["pod_uid"] = pod_uid if isinstance(pod_uid, str) else None
        owned_secrets = [
            (name, uid)
            for name, uid in ((secret_name, access_uid), (key_secret_name(session_id), key_uid))
            if name and uid
        ]
        if isinstance(pod_uid, str):
            from app.adapters.kubernetes.key_secret import attach_owner

            owned_by_pod = discovery.model_copy(update={"pod_uid": pod_uid})
            owner = {"apiVersion": "v1", "kind": "Pod", "name": pod_name, "uid": pod_uid}
            for owned_secret, staged_uid in owned_secrets:
                # Owned by the Pod (Kubernetes deletes it with it), under the one Secret rule and only the object
                # created (its UID); the release also deletes it under that rule.
                if not await k8s_call(
                    attach_owner,
                    core_client,
                    namespace=namespace,
                    name=owned_secret,
                    uid=staged_uid,
                    owned=lambda obj: secret_is_owned(obj, owned_by_pod),
                    owner=owner,
                ):
                    logger.warning("A Secret of session %s is not owned by its pod; it stays labelled", session_id)

        service_uid = None
        # A headless run exposes no server: skip the LoadBalancer Service and the readiness poll
        # (there is nothing to reach). Its completion is polled off the notebook container's exit.
        if session_type != "headless":
            service_manifest = {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": service_name,
                    "namespace": namespace,
                    "labels": ownership_labels(session_spec),
                },
                "spec": {
                    "selector": {"bioaf.io/session": str(session_id)},
                    "ports": [
                        {
                            "port": container_port,
                            "targetPort": container_port,
                            "protocol": "TCP",
                        }
                    ],
                    # Cluster-internal only: browsers reach the IDE through the protected gateway
                    # (plan 03.5A), never through a public address.
                    "type": "ClusterIP",
                },
            }
            try:
                created_service = await self._create_or_adopt(
                    "service",
                    service_name,
                    core_client.read_namespaced_service,
                    lambda obj: service_is_owned(obj, discovery),
                    core_client.create_namespaced_service,
                    namespace=namespace,
                    body=service_manifest,
                )
            except Exception as exc:
                # The Pod was accepted: reported (its UID) with nothing deleted. The cleanup decision is the
                # application's (it may be running, or stopped with a save owed meanwhile).
                logger.warning(
                    "Creating service %s failed (error_type=%s); reporting pod %s to the application",
                    service_name,
                    type(exc).__name__,
                    pod_name,
                )
                raise _LaunchStepFailed(f"the session's Service could not be created ({type(exc).__name__})") from exc
            logger.info("Created service %s in %s", service_name, namespace)
            created_uid = getattr(getattr(created_service, "metadata", None), "uid", None)
            service_uid = created_uid if isinstance(created_uid, str) else None

            # Readiness is observed by the periodic notebook pass and the session list
            # (app.services.notebook_lifecycle), not by a task tied to this process.

        return {
            "session_id": session_id,
            "pod_name": pod_name,
            "namespace": namespace,
            "status": "starting",
            "access_url": None,
            "gcs_home_prefix": gcs_home_prefix,
            # Recorded so every later exec and delete addresses exactly this Pod, not a replacement.
            "pod_uid": pod_uid if isinstance(pod_uid, str) else None,
            "service_uid": service_uid,
            # The session's Secrets as created: each is deleted only under its recorded UID.
            "access_secret_uid": access_uid,
            "key_secret_uid": key_uid,
            # The cluster instance the creates went through (recorded when the reservation could not read it).
            "cluster_instance": pinned_instance,
        }

    @staticmethod
    async def _create_or_adopt(kind: str, name: str, read, owned, create, **kwargs):
        """Create one launch object; when the reply is lost, adopt it only if it is this session's.

        The API server may apply a create whose reply never arrives. Reading the name back tells:
        the session's own labels mean it was created; absent, foreign or unreadable re-raises the
        original error (the launch fails as before, and cleanup verifies labels before deleting).
        """
        try:
            return await k8s_call(create, **kwargs)
        except Exception:
            try:
                existing = await k8s_call(read, name=name, namespace=kwargs["namespace"])
            except Exception:
                existing = None
            if existing is not None and owned(existing):
                logger.warning("Notebook %s %s create reply was lost; it exists and is this session's", kind, name)
                return existing
            raise

    def reserve_workload(
        self, session_id: int, user_id: int, session_type: str, *, organization_id: int | None = None
    ) -> NotebookWorkload | None:
        """Interactive Jupyter/RStudio sessions only: headless runs and Work Nodes have their own lifecycles."""
        if self.is_local or session_type not in INTERACTIVE_SESSION_TYPES:
            return None
        return notebook_workload(session_id, user_id, session_type, organization_id=organization_id)

    @property
    def manages_workloads(self) -> bool:
        return not self.is_local

    def resolve_workload(self, ns) -> tuple[NotebookWorkload | None, str | None]:
        """The workload a recorded interactive session owns, or (None, why not).

        Uses the shared recorded-identity rules (``exec_access.recorded_notebook_identity``):
        conflicting or invalid recorded values are refused, never resolved by precedence. Only
        when no pod is recorded at all does the launch naming rule supply one; ownership is then
        still verified against the live object's labels before anything is deleted.
        """
        from app.adapters.kubernetes.exec_access import is_resource_name, recorded_notebook_identity
        from app.exceptions import ConnectionTargetInvalidError

        if self.is_local or ns.session_type not in INTERACTIVE_SESSION_TYPES:
            return None, "not a managed interactive session"
        try:
            pod_name, namespace = recorded_notebook_identity(ns)
        except ConnectionTargetInvalidError as exc:
            detail = (
                "conflicting recorded identity" if exc.reason == "conflicting_identity" else "invalid recorded identity"
            )
            logger.warning("Notebook session %s: %s; not acting on its resources", ns.id, detail)
            return None, detail
        service_name = (ns.provider_metadata or {}).get("service_name") or notebook_service_name(ns.id)
        if not is_resource_name(service_name):
            return None, "invalid recorded identity"
        return (
            notebook_workload(
                ns.id,
                ns.user_id,
                ns.session_type,
                organization_id=getattr(ns, "organization_id", None),
                namespace=namespace,
                pod_name=pod_name,
                service_name=service_name,
            ).model_copy(
                update={
                    "cluster_instance": ((ns.provider_metadata or {}).get("lifecycle") or {}).get("cluster_instance"),
                    "pod_uid": ((ns.provider_metadata or {}).get("lifecycle") or {}).get("pod_uid"),
                    "service_uid": ((ns.provider_metadata or {}).get("lifecycle") or {}).get("service_uid"),
                    "access_secret_uid": ((ns.provider_metadata or {}).get("lifecycle") or {}).get("access_secret_uid"),
                    "key_secret_uid": ((ns.provider_metadata or {}).get("lifecycle") or {}).get("key_secret_uid"),
                }
            ),
            None,
        )

    def recorded_workload(self, ns) -> NotebookWorkload | None:
        return self.resolve_workload(ns)[0]

    async def read_owned_identity(self, workload: NotebookWorkload) -> OwnedIdentity:
        """The current cluster instance and the UIDs of the live objects under a record's names that are its own.

        Used only where identity may be taken from what exists: the operator's upgrade step (on their
        confirmation that the cluster was not replaced) and an open launch window on the recorded instance.
        Each object that carries the session's identity (labels, organization, selector) contributes its
        UID; a UID already recorded must match (a different one is a replacement, never adopted). Returns ``{"state", "cluster_instance", "pod_uid", "service_uid"}``:
        ``bound`` (something of it was found and recorded), ``nothing`` (none of it exists: the instance
        alone is recorded), ``foreign`` (something under its names is not its own: nothing is recorded),
        ``unreadable``.
        """
        from app.adapters.notebooks.lifecycle import REQUEST_TIMEOUT_SECONDS, _pod_belongs, service_is_owned

        if self.is_local:
            return OwnedIdentity(state="unreadable")
        try:
            # Fresh config, then clients verified against the recorded instance (a launch window): never another
            # cluster's UIDs. The upgrade step has no recorded instance and reads the current one.
            await self._get_api_client_async()
            core, instance = await self._client_on(workload.cluster_instance, refresh=False)
        except Exception:
            return OwnedIdentity(state="unreadable")
        if not instance:
            return OwnedIdentity(state="unreadable")
        # Recorded UIDs are kept: only what was never recorded may be read from the cluster.
        loose = workload.model_copy(update={"strict": False})

        def read(fn, name):
            try:
                return fn(name=name, namespace=workload.namespace, _request_timeout=REQUEST_TIMEOUT_SECONDS), None
            except Exception as exc:
                return None, getattr(exc, "status", None)

        found: dict = {
            "cluster_instance": instance,
            "pod_name": None,
            "pod_uid": None,
            "service_uid": None,
            "access_secret_uid": None,
            "key_secret_uid": None,
        }
        pod_name = workload.pod_name or notebook_pod_name(workload.session_id)
        pod, pod_status = await asyncio.to_thread(read, core.read_namespaced_pod, pod_name)
        if pod is None and pod_status != 404:
            return OwnedIdentity(state="unreadable")
        if pod is not None:
            if not _pod_belongs(pod, loose):
                return OwnedIdentity(state="foreign", **found)
            found["pod_uid"] = pod.metadata.uid
            found["pod_name"] = pod_name
        if workload.service_name and workload.session_type != "headless":
            svc, svc_status = await asyncio.to_thread(read, core.read_namespaced_service, workload.service_name)
            if svc is None and svc_status != 404:
                return OwnedIdentity(state="unreadable")
            if svc is not None:
                if not service_is_owned(svc, loose):
                    return OwnedIdentity(state="foreign", **found)
                found["service_uid"] = svc.metadata.uid
        # The session's Secrets, under the one Secret rule (its labels; owned by nothing but the Pod found, if any): a
        # Secret UID already recorded must match. Each on its own: one that is not the session's, or cannot be read
        # now, is simply not recorded (never a reason to hold back the Pod's or Service's identity). A Secret proves
        # no workload on its own (``bound`` needs the Pod or Service), but its identity is recorded with theirs.
        from app.adapters.notebooks.lifecycle import access_secret_name, key_secret_name, secret_is_owned

        secrets_of = loose.model_copy(update={"pod_uid": found["pod_uid"] or workload.pod_uid})
        names = [("key_secret_uid", key_secret_name(workload.session_id))]
        if workload.session_type == "jupyter":
            names.insert(0, ("access_secret_uid", access_secret_name(workload.session_id)))
        for column, secret_name in names:
            secret, _secret_status = await asyncio.to_thread(read, core.read_namespaced_secret, secret_name)
            if secret is not None and secret_is_owned(secret, secrets_of, getattr(workload, column)):
                found[column] = secret.metadata.uid
        return OwnedIdentity(state="bound" if (found["pod_uid"] or found["service_uid"]) else "nothing", **found)

    async def inspect_exposure(self, workload: NotebookWorkload, *, apply: bool) -> ExposureObservation:
        """Containment (plan 03.5F) of ``workload``'s own Service, on its recorded cluster.

        Read-only unless ``apply``: then a verified public Service (the shared ownership rule, its recorded
        UID) is changed to ClusterIP, replaced only if unchanged since it was read. Nothing is deleted.
        """
        from app.adapters.kubernetes.workload_authority import workload_authority
        from app.adapters.notebooks.lifecycle import REQUEST_TIMEOUT_SECONDS, contain_service, pod_mounts_api_token

        # The one authority rule: the recorded cluster, and the Service only under its recorded UID.
        authorized = workload_authority(workload)
        if authorized is None:
            return ExposureObservation(exposed=None, detail="the session's cluster is not recorded; left unchanged")
        workload = authorized
        try:
            handle = await self._acquire(workload.cluster_instance, refresh=False)
        except NotebookClusterChangedError:
            return ExposureObservation(exposed=None, detail="the session's cluster was replaced; left unchanged")
        except Exception as exc:
            return ExposureObservation(exposed=None, detail=f"cluster unreadable ({type(exc).__name__})")
        exposed, contained, detail = await asyncio.to_thread(
            contain_service, handle.core, workload, apply, REQUEST_TIMEOUT_SECONDS
        )
        relaunch = await asyncio.to_thread(pod_mounts_api_token, handle.core, workload, REQUEST_TIMEOUT_SECONDS)
        return ExposureObservation(exposed=exposed, contained=contained, relaunch_needed=relaunch, detail=detail)

    async def proxy_client(self, workload: NotebookWorkload):
        """The API client the gateway proxies one request through: acquired for the verified workload's
        recorded instance and checked, through that same client, to still serve its running Pod under the
        shared rule (``_running_owned_uid``: recorded UID, owner and Organization labels, Running, not ending)."""
        from app.exceptions import ConnectionUnavailableError

        refused = ConnectionUnavailableError("This session's destination cannot be confirmed.", reason="unconfirmed")
        if not workload.cluster_instance or not workload.pod_uid or not workload.strict:
            raise refused
        handle = await self._acquire(workload.cluster_instance, api=True)
        if handle.api_client is None:
            raise refused
        try:
            pod = await k8s_call(handle.core.read_namespaced_pod, name=workload.pod_name, namespace=workload.namespace)
        except Exception as exc:
            raise refused from exc
        if _running_owned_uid(pod, workload) != workload.pod_uid:
            raise ConnectionUnavailableError(
                "This session's Pod is not the one it was opened for.", reason="unconfirmed"
            )
        return handle.api_client

    async def live_pod_uid(self, workload: NotebookWorkload) -> str:
        """The UID of the running, not-deleting Pod carrying this workload's ownership labels (plan 03.5A).

        Any other Pod, a read failure or a timeout is ConnectionUnavailableError: no access is granted
        to something bioAF cannot confirm.
        """
        from app.adapters.notebooks.lifecycle import REQUEST_TIMEOUT_SECONDS
        from app.exceptions import ConnectionUnavailableError

        refused = ConnectionUnavailableError("bioAF could not confirm this session's workload.", reason="unconfirmed")
        if self.is_local:
            raise refused
        try:
            # The notebook gateway loads adapters at start, before compute exists on a new installation; read
            # the cluster now if none is recorded yet (a database read only while the endpoint is missing).
            await self._gke.load_cluster_config()
            # A grant is only for the cluster instance the session was reserved on (fresh config, pinned client).
            core, _instance = await self._client_on(workload.cluster_instance)
            pod = await asyncio.to_thread(
                core.read_namespaced_pod,
                workload.pod_name,
                workload.namespace,
                _request_timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                "Notebook session %s: Pod read for access failed (%s)", workload.session_id, type(exc).__name__
            )
            raise refused from None
        uid = _running_owned_uid(pod, workload)
        if uid is None:
            raise refused
        return uid

    async def labelled_workloads(self) -> dict[int, list[str]]:
        """Session id -> pod and Service names carrying a ``bioaf.io/session`` label (raises on read errors)."""
        from app.adapters.notebooks.lifecycle import REQUEST_TIMEOUT_SECONDS

        if self.is_local:
            return {}
        core = (await self._acquire(None, refresh=False)).core

        def read() -> dict[int, list[str]]:
            found: dict[int, list[str]] = {}
            for lister in (core.list_namespaced_pod, core.list_namespaced_service):
                listing = lister(
                    namespace=DEFAULT_NOTEBOOK_NAMESPACE,
                    label_selector="bioaf.io/session",
                    _request_timeout=REQUEST_TIMEOUT_SECONDS,
                )
                for obj in listing.items or []:
                    raw = ((obj.metadata.labels or {}) if obj.metadata else {}).get("bioaf.io/session", "")
                    if raw.isdigit():
                        found.setdefault(int(raw), []).append(obj.metadata.name)
            return found

        return await asyncio.to_thread(read)

    async def workload_cluster(self) -> str | None:
        """``<project or account>/<location or region>/<cluster>``, complete, or None.

        GKE: project, deployed location (recorded, else discovered and recorded; see
        cluster_location), cluster name. EKS: account, region, cluster name. A partial identity
        is None: it cannot tell two clusters apart.
        """
        from app.adapters.kubernetes import exec_access
        from app.adapters.kubernetes.cluster_location import resolve_gke_cluster_location

        if self.is_local:
            return None
        try:
            cfg = dict(await self._gke.load_cluster_config() or {})
            name = _config_text(cfg.get("gke_cluster_name"))
            if exec_access.backend_for_cluster_auth() == "eks":
                owner, where = _config_text(cfg.get("aws_account_id")), _config_text(cfg.get("aws_region"))
            else:
                owner = _config_text(cfg.get("gcp_project_id"))
                where = ""
                if name and owner:
                    where = await resolve_gke_cluster_location(
                        cfg, list_clusters=self._gke_list_clusters, session_factory=self._session_factory
                    )
        except Exception as exc:
            logger.warning("Cluster identity unavailable for a notebook launch record (%s)", type(exc).__name__)
            return None
        return f"{owner}/{where}/{name}" if name and owner and where else None

    async def workload_cluster_instance(self) -> str | None:
        """The cluster instance this adapter's client targets now (fresh config), or None if unreadable."""
        if self.is_local:
            return None
        try:
            await self._get_api_client_async()
        except Exception as exc:
            logger.warning("Cluster instance unavailable for a notebook record (%s)", type(exc).__name__)
            return None
        return self._gke.client_instance()

    async def _acquire(self, expected: str | None, *, refresh: bool = True, rbac: bool = False, api: bool = False):
        """This operation's clients, from the shared connection (``GkeConnection.acquire``): verified against
        ``expected`` (when recorded) and all built from one cached client, so every create, read, exec and
        delete in the operation reaches the cluster the handle reports."""
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        if refresh:
            await self._get_api_client_async()  # fresh config (the adapter's refresh seam), before any comparison
        try:
            return await self._gke.acquire(
                expected,
                refresh=False,
                core=self._get_k8s_core_client,
                rbac=self._get_k8s_rbac_client if rbac else None,
                api=self._get_api_client if api else None,
            )
        except ClusterTargetMismatch as exc:
            raise NotebookClusterChangedError(
                "The cluster this session ran on has been replaced or is not the one bioAF is connected to, "
                "so bioAF did not act on it. An administrator can recover its resources."
            ) from exc

    async def _client_on(self, expected: str | None, *, refresh: bool = True):
        """The operation's Core client and the instance it targets (``_acquire``)."""
        handle = await self._acquire(expected, refresh=refresh)
        return handle.core, handle.instance

    async def release_session_resources(self, workload: NotebookWorkload, confirm_release=None) -> WorkloadRelease:
        """Delete the session's Pod, Service, access Secret and key Secret, each verified and independently (see
        lifecycle).

        ``confirm_release`` (the caller's authority: its claim, workload and obligation) is awaited after each
        resource is read and right before its delete is issued (under the UID read): a worker that lost its
        claim at any point (paused, displaced, expired) deletes nothing further. What was not deleted is
        reported as not released (retried by the current owner)."""
        from app.adapters.kubernetes.workload_authority import NO_RECORDED_CLUSTER, workload_authority
        from app.adapters.notebooks.lifecycle import release_steps, workload_release

        # Delete authority is the recorded identity, enforced here whatever the caller passes (the viewer's rule):
        # the recorded cluster, and each object only under its recorded UID (label-only objects are ``unrecorded``).
        authorized = workload_authority(workload)
        if authorized is None:
            unverified = ResourceRelease(state="blocked", detail=NO_RECORDED_CLUSTER)
            return WorkloadRelease(pod=unverified, service=unverified, secret=unverified, key_secret=unverified)
        workload = authorized
        core_client, _instance = await self._client_on(workload.cluster_instance)
        outcomes: dict[str, ResourceRelease] = {}
        held = _not_confirmed_release().pod
        for step in release_steps(core_client, workload):
            final, uid = await asyncio.to_thread(step.inspect)
            if final is not None:
                outcomes[step.kind] = final  # nothing to delete (gone, terminating, someone else's, unreadable)
                continue
            # After the read and right before the delete is issued: the caller's authority, again.
            if confirm_release is not None and not await confirm_release():
                outcomes[step.kind] = held
                continue
            outcomes[step.kind] = await asyncio.to_thread(step.delete, uid)
        return workload_release(outcomes)

    async def _update_session_in_db(
        self,
        organization_id: int | None,
        session_id: int,
        status: str,
        access_url: str | None,
        failure_reason: str | None = None,
        failure_message: str | None = None,
    ) -> None:
        """Record the poll's outcome on the session row (id AND organization; see
        ``app.adapters.session_status``). Failure fields are written only when set."""
        await update_compute_session(
            self._session_factory,
            organization_id=organization_id,
            session_id=session_id,
            status=status,
            access_url=access_url,
            failure_reason=failure_reason,
            failure_message=failure_message,
        )

    async def _k8s_terminate_session(
        self,
        session_id: int | str = 0,
        pod_name: str = "",
        namespace: str = DEFAULT_NOTEBOOK_NAMESPACE,
        gcs_home_prefix: str = "",
        working_bucket: str = "",
        session_type: str = "jupyter",
        user_id: int | None = None,
        ran: bool = True,
        workload: NotebookWorkload | None = None,
        organization_id: int | None = None,
        cluster_instance: str | None = None,
        pod_uid: str | None = None,
        before_release=None,
        confirm_release=None,
    ) -> dict:
        """Final git commit, sync outputs to GCS, then delete pod and service.

        ``confirm_release`` (the caller's check that its decision still holds: its claim, reference and owed
        save) is awaited right before anything is deleted; False releases nothing (a fresh decision is due).

        ``ran=False`` (the session never became usable) skips the in-pod save steps: there is no
        work to save, and exec into a pod that never started only fails. An interactive session
        whose owner is given is released through the verified path and reports the outcome.
        """
        from app.adapters.notebooks.lifecycle import pod_ownership, pod_ownership_uid

        from app.adapters.kubernetes.workload_authority import (
            NO_RECORDED_CLUSTER,
            NO_VERIFIED_WORKLOAD,
            exec_target,
            workload_authority,
        )

        pod_gone_before_save = False
        if session_type == "headless":
            # A background execution never writes the user's interactive home, whatever the caller
            # passes; its results are /outputs and its executed notebook. Addressed by numeric id.
            gcs_home_prefix = ""
            pod_name = pod_name or notebook_pod_name(session_id)
        expected_instance = (workload.cluster_instance if workload is not None else None) or cluster_instance
        if workload is not None:
            # A launch that never recorded its names is addressed by the naming rule (never an empty name).
            pod_name, namespace = workload.pod_name or pod_name, workload.namespace
            workload = workload.model_copy(update={"pod_name": pod_name})
        elif user_id is not None and session_type in (*INTERACTIVE_SESSION_TYPES, "headless") and pod_name:
            # A caller that names the owner but not a verified workload: same builder, legacy names. The
            # organization the launch labelled the Pod with is part of its identity (headless runs).
            workload = notebook_workload(
                session_id,
                user_id,
                session_type,
                organization_id=organization_id,
                namespace=namespace,
                pod_name=pod_name,
            ).model_copy(update={"cluster_instance": expected_instance, "pod_uid": pod_uid})
        # The one authority rule (``workload_authority``), before any client is used: no command runs and nothing is
        # deleted without a workload on its recorded cluster, and from here the workload is strict, so a command runs
        # only in a Pod read as ``owned`` under its recorded UID (checked before every command).
        authorized = workload_authority(workload)
        if authorized is None:
            why = NO_VERIFIED_WORKLOAD if workload is None else NO_RECORDED_CLUSTER
            logger.warning("Session %s: %s; no command was run and nothing was deleted", session_id, why)
            unverified = ResourceRelease(state="blocked", detail=why)
            result = self._terminated(
                session_id,
                [],
                "",
                WorkloadRelease(pod=unverified, service=unverified, secret=unverified, key_secret=unverified),
            )
            # No verified client can exist without a recorded cluster: nothing ran (an owed save stays owed).
            result["save_outcome"] = "client_unavailable" if ran else "not_owed"
            return result
        workload = authorized
        # One client for the whole call: refreshed first and checked against the recorded instance, so the ownership
        # read, every command and the delete all go to the same cluster. A refresh later in the call (the release) is
        # refused if it changed. The current cluster is never substituted for the recorded one.
        try:
            core_client, _current = await self._client_on(workload.cluster_instance)
        except Exception as exc:
            # A refresh that failed or timed out, or a client on another cluster: reported, never raised, so the
            # application decides what it means (no command ran: no save attempt is spent).
            logger.warning(
                "Session %s: no verified client for its recorded cluster (error_type=%s); no command was run and "
                "nothing was deleted",
                session_id,
                type(exc).__name__,
            )
            unavailable = ResourceRelease(state="failed", detail="no verified client for the recorded cluster")
            result = self._terminated(session_id, [], "", WorkloadRelease(pod=unavailable, service=unavailable))
            result["save_outcome"] = "client_unavailable" if ran else "not_owed"
            return result
        # Commands only through the one execution rule (``exec_target``: the recorded cluster and Pod UID).
        commandable = exec_target(workload)[0] is not None
        pod_name_for_exec = pod_name if ran and commandable else ""
        # Live ownership before the first command runs in the pod, not only before the delete.
        # Owned only under the recorded UIDs (the workload is strict): nothing is adopted here.
        ownership, _live_uid = await asyncio.to_thread(pod_ownership_uid, core_client, workload)
        if ownership == "foreign":
            # release_workload reports the pod blocked and deletes nothing that is not ours.
            try:
                release = await self.release_session_resources(workload, confirm_release)
            except Exception as exc:
                logger.warning(
                    "Session %s: its release was not made now (error_type=%s)", session_id, type(exc).__name__
                )
                release = _release_not_made()
            result = self._terminated(session_id, [], "", release)
            result["save_outcome"] = "pod_replaced" if ran else "not_owed"
            return result
        if ownership == "unknown" or (ran and ownership == "owned" and not commandable):
            # Uncertain, not a failed save: nothing ran and nothing was deleted (a Pod with no recorded UID is never
            # commanded: its ownership is not established). The retry must save before it deletes.
            unread = ResourceRelease(state="failed", detail="pod ownership could not be read")
            result = self._terminated(session_id, [], "", WorkloadRelease(pod=unread, service=unread))
            result["save_outcome"] = "ownership_unverified" if ran else "not_owed"
            return result
        if ownership == "absent":
            pod_name_for_exec = ""
            # Unsaved work lived only in the Pod: report the loss rather than a save.
            pod_gone_before_save = bool(ran)
        elif pod_name_for_exec and not working_bucket:
            # No known place to save outputs and scripts (and no recovery prefix for an unconfirmed
            # home): nothing is copied and nothing is deleted; the Pod stays for a retry.
            logger.warning("Keeping pod %s: no working bucket is configured to save its work", pod_name)
            kept = WorkloadRelease(
                pod=ResourceRelease(state="failed", detail="no working bucket; pod kept for a retry"),
                service=ResourceRelease(state="failed", detail="kept until outputs are saved"),
            )
            result = self._terminated(session_id, [], "", kept)
            # Nowhere to save: a failed save (bounded by the attempts, then left for an operator).
            result["save_outcome"] = "save_failed"
            return result
        # What each save step found: "save_failed" (it ran and failed) or "save_unknown" (its result could not be
        # read). A step stopped by the ownership check before it (``ensure_ours``) adds nothing here.
        failures: set[str] = set()
        replaced = False
        unverified = False

        def failed_step(exc: Exception) -> None:
            if isinstance(exc, NotebookPodReplacedError):
                return
            failures.add("save_failed" if isinstance(exc, CommandFailed) else "save_unknown")

        async def ensure_ours() -> None:
            """Before each command: the Pod under the name is still the one checked (its UID).

            A Kubernetes exec names a Pod, never a UID, so a replacement under the same name would
            receive the command. Once the Pod is not ours, no further command runs and nothing is
            reported saved.
            """
            nonlocal replaced, unverified
            if replaced:
                raise NotebookPodReplacedError(f"pod {pod_name} is no longer this session's pod")
            ownership = await asyncio.to_thread(pod_ownership, core_client, workload)
            if ownership == "owned":
                return
            replaced = True  # no further command runs
            if ownership == "unknown":
                # Uncertain, not a replacement or a failed save: reported as ``ownership_unverified``.
                unverified = True
                raise NotebookPodReplacedError(f"pod {pod_name}'s ownership could not be read")
            raise NotebookPodReplacedError(f"pod {pod_name} is no longer this session's pod")

        # Final git commit + push before sync-out
        git_branch = None
        git_commit = None
        if pod_name_for_exec:
            try:
                git_cmd = [
                    "/bin/sh",
                    "-c",
                    "cd /home/jovyan/notebooks 2>/dev/null || cd /home/jovyan && "
                    "if [ -d .git ]; then "
                    "  git add -A && "
                    f"  git commit -m 'Session {session_id} stopped: '$(date -u +%Y-%m-%dT%H:%M:%SZ) 2>/dev/null; "
                    "  BRANCH=$(git rev-parse --abbrev-ref HEAD 2>/dev/null); "
                    "  HASH=$(git rev-parse --short HEAD 2>/dev/null); "
                    "  git push origin $BRANCH 2>/dev/null; "
                    '  echo "GIT_BRANCH=$BRANCH"; '
                    '  echo "GIT_HASH=$HASH"; '
                    "fi",
                ]
                await ensure_ours()
                result = await k8s_exec(
                    core_client.connect_get_namespaced_pod_exec,
                    name=pod_name,
                    namespace=namespace,
                    container="notebook",  # the pod has two containers; an unnamed exec is refused
                    command=git_cmd,
                    stderr=True,
                    stdin=False,
                    stdout=True,
                    tty=False,
                    timeout=60,
                )
                if result:
                    for line in str(result).split("\n"):
                        if line.startswith("GIT_BRANCH="):
                            git_branch = line.split("=", 1)[1].strip()
                        elif line.startswith("GIT_HASH="):
                            git_commit = line.split("=", 1)[1].strip()
                logger.info("Final git commit for pod %s: branch=%s hash=%s", pod_name, git_branch, git_commit)
            except Exception as e:
                logger.warning("Final git commit failed for pod %s: %s", pod_name, e)

        # Store git info in DB
        if git_branch and self._session_factory:
            try:
                async with self._session_factory() as db:
                    from sqlalchemy import text as sa_text

                    await db.execute(
                        sa_text(
                            "UPDATE compute_sessions SET git_branch_name = :branch, git_commit_hash = :hash "
                            "WHERE id = :id"
                        ),
                        {"branch": git_branch, "hash": git_commit, "id": session_id},
                    )
                    await db.commit()
            except Exception:
                logger.exception("Failed to store git info for compute session")

        # Sync home directory to GCS before termination (CopyStager sync seam)
        home_recovery = ""
        if gcs_home_prefix and pod_name_for_exec:
            try:
                from app.adapters.registry import get_storage_adapter

                home_storage = get_storage_adapter()
                # Run in the gcs-sync sidecar: it mounts the home volume and has the storage CLI and
                # credentials (the same place the outputs save runs). The pod has two containers,
                # so an exec that names none is refused by the API server.
                key = "/secrets/gcp/key.json"
                auth = home_storage.cli_auth_command(key)
                auth_prefix = f"if [ -f {shell_word(key)} ]; then {auth}; fi; " if auth else ""
                home_shell = self._home_save_command(
                    home_storage, gcs_home_prefix, working_bucket, session_id, auth_prefix, session_type
                )
                await ensure_ours()
                output = await k8s_exec(
                    core_client.connect_get_namespaced_pod_exec,
                    name=pod_name,
                    namespace=namespace,
                    container="gcs-sync",
                    command=with_exit_status(["/bin/sh", "-c", home_shell]),
                    stderr=True,
                    stdin=False,
                    stdout=True,
                    tty=False,
                    timeout=60,
                )
                require_clean_exit(output, "home directory sync")
                if HOME_RECOVERY_NOTICE in str(output):
                    # Saved, but beside the home: its restore was never confirmed (home_save_shell).
                    home_recovery = home_recovery_prefix(home_storage, working_bucket, session_id)
                    logger.warning("Saved pod %s's home to its recovery prefix: restore unconfirmed", pod_name)
                logger.info("GCS sync-out complete for pod %s", pod_name)
            except Exception as e:
                logger.warning("GCS sync-out failed for pod %s: %s", pod_name, e)
                failed_step(e)

        # Sync /outputs/ and capture scripts to the working bucket via the gcs-sync
        # sidecar (ADR-040). The sidecar runs the storage backend's staging_image
        # (google/cloud-sdk on GCS, amazon/aws-cli on S3), so the COMMANDS come from
        # the storage adapter, not hardcoded gsutil: a non-GCS install (e.g. AWS)
        # would otherwise run gsutil under amazon/aws-cli and silently lose outputs.
        # Auth is ambient on S3 (IRSA) -> empty; an explicit SA activation on GCS.
        from app.adapters.registry import get_storage_adapter

        storage_adapter = get_storage_adapter()
        _SYNC_CONTAINER = "gcs-sync"
        _GCS_KEY = "/secrets/gcp/key.json"
        # The key file is mounted only in service_account_key mode; under Workload Identity / IRSA
        # the activation is skipped rather than failing noisily in front of every command.
        _auth = storage_adapter.cli_auth_command(_GCS_KEY)
        _auth_prefix = f"if [ -f {shell_word(_GCS_KEY)} ]; then {_auth}; fi; " if _auth else ""

        output_files: list[dict] = []
        gcs_output_prefix = ""
        if working_bucket and pod_name_for_exec:
            gcs_output_prefix = storage_adapter.build_uri(working_bucket, f"sessions/{session_id}/outputs/")
            gcs_scripts_prefix = storage_adapter.build_uri(working_bucket, f"sessions/{session_id}/scripts/")

            # Determine home directory based on session type
            if session_type == "ssh":
                exec_home = "/home"
            else:
                exec_home = HOME_DIR

            # 1. Sync /outputs/ to the working bucket (CopyStager sync seam).
            try:
                # sync_out_command returns ["/bin/sh", "-c", "<cli> sync ..."]; reuse
                # its inner command inside the empty-dir guard + auth prefix.
                sync_inner = storage_adapter.sync_out_command("/outputs", gcs_output_prefix)[-1]
                outputs_shell = f'{_auth_prefix}if [ -d /outputs ] && [ "$(ls -A /outputs)" ]; then {sync_inner}; fi'
                await ensure_ours()
                output = await k8s_exec(
                    core_client.connect_get_namespaced_pod_exec,
                    name=pod_name,
                    namespace=namespace,
                    container=_SYNC_CONTAINER,
                    command=with_exit_status(["/bin/sh", "-c", outputs_shell]),
                    stderr=True,
                    stdin=False,
                    stdout=True,
                    tty=False,
                    timeout=1800,
                )
                require_clean_exit(output, "outputs sync")
                logger.info("Outputs sync complete for pod %s", pod_name)
            except Exception as e:
                logger.warning("Outputs sync failed for pod %s: %s", pod_name, e)
                failed_step(e)

            # 2. Capture notebook/script files (flat) into the scripts prefix. `find -exec` hands
            #    the names to the copy as arguments (no `read`, so newlines and backslashes
            #    survive), and the copy takes each one as data through the adapter.
            try:
                # Each script keeps its path below the home (scripts/<path>), so equal names in different
                # folders never overwrite each other. Every copy counts: one failure fails the batch.
                copy_each = storage_adapter.cli_copy_out_file(ShellExpr('"$f"'), ShellExpr('"$d"'))
                home_root = exec_home.rstrip("/") + "/"
                batch = (
                    f'rc=0; for f do rel=${{f#{shell_word(home_root)}}}; d={shell_word(gcs_scripts_prefix)}"$rel"; '
                    f"{copy_each} || rc=1; done; exit $rc"
                )
                scripts_shell = (
                    f"{_auth_prefix}"
                    f"find {shell_word(exec_home)} -maxdepth 3 "
                    r"\( -name '*.ipynb' -o -name '*.Rmd' -o -name '*.R' -o -name '*.py' \) "
                    "-type f "
                    f"-exec sh -c {shell_word(batch)} sh {{}} +"
                )
                await ensure_ours()
                output = await k8s_exec(
                    core_client.connect_get_namespaced_pod_exec,
                    name=pod_name,
                    namespace=namespace,
                    container=_SYNC_CONTAINER,
                    command=with_exit_status(["/bin/sh", "-c", scripts_shell]),
                    stderr=True,
                    stdin=False,
                    stdout=True,
                    tty=False,
                    timeout=300,
                )
                require_clean_exit(output, "script capture")
                logger.info("Script capture complete for pod %s", pod_name)
            except Exception as e:
                logger.warning("Script capture failed for pod %s: %s", pod_name, e)
                failed_step(e)

            # 3. List all output files for registration: one discovery result on every backend (GCS
            #    keeps its in-Pod `gsutil ls`, other backends list through the adapter). A listing
            #    that could not be read is not an empty one: the save is retried with the Pod kept.
            list_prefix = storage_adapter.build_uri(working_bucket, f"sessions/{session_id}/")
            try:
                await ensure_ours()
                discovery = await self._discover_session_files(
                    storage_adapter, core_client, pod_name, namespace, list_prefix, _auth_prefix
                )
            except NotebookPodReplacedError as exc:
                discovery = None
                logger.warning("Output file listing not made for pod %s: %s", pod_name, exc)
            if discovery is not None and discovery.complete:
                output_files = discovery.files
                logger.info("Found %d output files for compute session", len(output_files))
            elif discovery is not None:
                logger.warning("Output file listing failed for pod %s: %s", pod_name, discovery.detail)
                failures.add("save_failed")

        if workload is not None and pod_name_for_exec and not replaced:
            # The last command may have run while the Pod was replaced: confirm it outlived the save.
            try:
                await ensure_ours()
            except NotebookPodReplacedError:
                pass
        if replaced:
            logger.warning(
                "Pod %s was replaced, or could not be confirmed, while its work was being saved; nothing is reported "
                "saved",
                pod_name,
            )
        save_outcome = next((o for o in ("save_failed", "save_unknown") if o in failures), None)
        if save_outcome is None and replaced:
            save_outcome = "ownership_unverified" if unverified else "pod_replaced"
        if save_outcome is not None and pod_name_for_exec:
            # The session's work was not saved: keep its pod and Service so a retry can save
            # before anything is deleted.
            logger.warning("Keeping pod %s: the session's work was not saved", pod_name)
            kept = WorkloadRelease(
                pod=ResourceRelease(state="failed", detail="outputs not saved; pod kept for a retry"),
                service=ResourceRelease(state="failed", detail="kept until outputs are saved"),
            )
            result = self._terminated(session_id, output_files, gcs_output_prefix, kept)
            # A real failure counts first; then an unknown result; then an ownership check that could not be made,
            # or a replacement (the application decides what each costs: ``record_outcome``).
            result["save_outcome"] = save_outcome
            return result
        if before_release is not None and pod_name_for_exec:
            # The caller makes the saved files durable (its output inventory) before the Pod, the
            # last place they could otherwise be recovered from, is deleted.
            try:
                # The confirmed save's evidence: its files, and where an unverified home went.
                await before_release(output_files, home_recovery_prefix=home_recovery or None)
            except Exception as exc:
                logger.warning(
                    "Keeping pod %s: its saved files could not be recorded (%s)", pod_name, type(exc).__name__
                )
                kept = WorkloadRelease(
                    pod=ResourceRelease(state="failed", detail="saved files not recorded; pod kept"),
                    service=ResourceRelease(state="failed", detail="kept until the files are recorded"),
                )
                result = self._terminated(session_id, output_files, gcs_output_prefix, kept)
                # The files were copied but their record failed: the save is not confirmed.
                result["save_outcome"] = "save_unknown"
                return result
        # Each delete is authorized by the caller right before it runs (``release_session_resources``). A release that
        # cannot be made now (its client, a read) is reported as not released; a confirmed save stays confirmed.
        try:
            release = await self.release_session_resources(workload, confirm_release)
        except Exception as exc:
            logger.warning("Session %s: its release was not made now (error_type=%s)", session_id, type(exc).__name__)
            release = _release_not_made()
        result = self._terminated(session_id, output_files, gcs_output_prefix, release)
        # Saved, or nothing left to save: the saves ran and succeeded, the session never
        # ran, or its pod is already gone. Only now may an owed save be cleared.
        result["save_outcome"] = "pod_gone" if pod_gone_before_save else ("confirmed" if ran else "not_owed")
        if home_recovery:
            result["home_recovery_prefix"] = home_recovery
        return result

    @staticmethod
    def _home_save_command(storage, home_prefix, working_bucket, session_id, auth_prefix, session_type) -> str:
        """The guarded home save for an interactive session; the plain sync for anything else."""
        if session_type in INTERACTIVE_SESSION_TYPES and working_bucket:
            recovery = home_recovery_prefix(storage, working_bucket, session_id)
            return home_save_shell(storage, HOME_DIR, home_prefix, recovery, auth_prefix=auth_prefix)
        sync_cmd = storage.sync_out_command(HOME_DIR, home_prefix)
        return auth_prefix + (sync_cmd[-1] if sync_cmd[:2] == ["/bin/sh", "-c"] else shlex.join(sync_cmd))

    async def _discover_session_files(
        self, storage_adapter, core_client, pod_name, namespace, list_prefix, auth_prefix
    ) -> "SessionFileDiscovery":
        """The session prefix's files, and whether that listing is complete (empty counts as complete).

        One discovery contract: a backend that lists from inside the Pod (GCS: ``gsutil ls``) supplies
        the shell and reads its output; any other lists through the adapter.
        """
        from app.adapters.session_files import listing_skips

        listing = storage_adapter.in_pod_listing_shell(list_prefix)
        if isinstance(listing, str):
            try:
                raw_output = await k8s_exec(
                    core_client.connect_get_namespaced_pod_exec,
                    name=pod_name,
                    namespace=namespace,
                    container="gcs-sync",
                    command=with_exit_status(["/bin/sh", "-c", f"{auth_prefix}{listing}"]),
                    stderr=True,
                    stdin=False,
                    stdout=True,
                    tty=False,
                    timeout=60,
                )
            except Exception as exc:
                return SessionFileDiscovery(complete=False, detail=type(exc).__name__)
            text_output = str(raw_output or "")
            try:
                require_clean_exit(text_output, "output listing")
                clean = True
            except RuntimeError:
                clean = False
            complete, listed = storage_adapter.in_pod_listing_result(text_output, exited_cleanly=clean)
            return SessionFileDiscovery(
                complete=complete, files=listed, detail="" if complete else "the listing did not complete"
            )
        try:
            objects = await storage_adapter.list_objects(list_prefix)
        except Exception as exc:
            return SessionFileDiscovery(complete=False, detail=type(exc).__name__)
        files: list[dict] = []
        for obj in objects:
            filename = obj.storage_uri.rsplit("/", 1)[-1] if "/" in obj.storage_uri else obj.storage_uri
            if not filename or listing_skips(filename):
                continue
            files.append({"gcs_uri": obj.storage_uri, "size_bytes": obj.size_bytes or 0, "filename": filename})
        return SessionFileDiscovery(complete=True, files=files)

    @staticmethod
    def _terminated(session_id, output_files, gcs_output_prefix, release: WorkloadRelease) -> dict:
        return {
            "session_id": session_id,
            "status": "stopped",
            "stopped_at": datetime.now(timezone.utc).isoformat(),
            "output_files": output_files,
            "gcs_output_prefix": gcs_output_prefix,
            "release": release.model_dump(),
        }

    async def _k8s_get_session_status(
        self,
        session_id: int | str = 0,
        pod_name: str = "",
        namespace: str = DEFAULT_NOTEBOOK_NAMESPACE,
        session_type: str = "",
        workload: NotebookWorkload | None = None,
    ) -> dict:
        """Query K8s API for pod status, resolving the LoadBalancer URL if live.

        For a starting/running session this also resolves the service's external
        URL so callers read access_url off the normalized SessionStatus rather
        than reaching into the K8s client themselves.
        """
        # Read only the recorded cluster, through clients acquired for this observation (the Core client and
        # the raw Service reads from one cached client): another cluster's namesakes never decide this state.
        # Headless reads refresh first, as before; interactive ones (session lists read many) compare the
        # cached client with the record, and a stale one reads as changed until refreshed.
        interactive = session_type in INTERACTIVE_SESSION_TYPES
        expected = workload.cluster_instance if workload is not None else None
        try:
            handle = await self._acquire(expected, refresh=session_type == "headless", api=interactive)
        except NotebookClusterChangedError:
            return {"session_id": session_id, "status": "unknown", "pod_name": pod_name, "pod_state": "cluster_changed"}
        except Exception:
            if not expected:
                raise
            return {"session_id": session_id, "status": "unknown", "pod_name": pod_name, "pod_state": "cluster_unknown"}
        core_client = handle.core
        if interactive:
            return await asyncio.to_thread(
                self._interactive_status,
                core_client,
                session_id,
                pod_name,
                namespace,
                session_type,
                workload,
                handle.api_client,
            )

        if session_type == "headless":
            # Addressed by the run's numeric id when no name was recorded (a launch whose outcome was lost).
            pod_name = pod_name or (workload.pod_name if workload is not None else "") or notebook_pod_name(session_id)
        try:
            pod = await k8s_call(core_client.read_namespaced_pod, name=pod_name, namespace=namespace)
        except Exception as exc:
            result = {"session_id": session_id, "status": "unknown", "pod_name": pod_name}
            if getattr(exc, "status", None) == 404:
                result["pod_state"] = "absent"
            return result
        if workload is not None and not pod_is_owned(pod, workload):
            # Another Pod under the run's name (a replacement, another run): it never decides this run's state.
            logger.warning("Pod %s is not this run's (labels or UID differ); its state is ignored", pod_name)
            return {"session_id": session_id, "status": "unknown", "pod_name": pod_name, "pod_state": "foreign"}

        # A headless run's completion is NOT visible in the pod phase: the gcs-sync sidecar runs
        # `while true; sleep`, so with restartPolicy=Never the pod stays "Running" after the notebook
        # container exits. Key off the notebook container's terminated state instead (exit 0 -> done,
        # non-zero -> failed). Detected from the pod's own `bioaf.io/type` label so the caller need
        # not pass session_type.
        labels = (pod.metadata.labels or {}) if pod.metadata else {}
        is_headless = session_type == "headless" or labels.get("bioaf.io/type") == "headless"
        if is_headless:
            status = self._headless_container_status(pod)
        else:
            phase = pod.status.phase
            if phase == "Running":
                conditions = pod.status.conditions or []
                ready = any(c.type == "Ready" and c.status == "True" for c in conditions)
                status = "running" if ready else "starting"
            elif phase == "Pending":
                status = "starting"
            elif phase in ("Failed", "Unknown"):
                status = "error"
            elif phase == "Succeeded":
                status = "stopped"
            else:
                status = "unknown"

        result = {
            "session_id": session_id,
            "status": status,
            "pod_name": pod_name,
            "namespace": namespace,
        }
        if workload is not None:
            result["pod_state"] = "owned"  # verified above as the run's own Pod
            if pod.metadata is not None and pod.metadata.uid:
                # The UID of the Pod verified above as the run's: an adopter pins every later command to it.
                result["pod_uid"] = pod.metadata.uid
        if session_type:
            result["session_type"] = session_type

        # Resolve the LoadBalancer URL for live sessions so the API layer never
        # builds K8s service URLs itself. Headless runs have no Service, so skip it.
        if status in ("running", "starting") and not is_headless:
            container_port = 8888 if session_type == "jupyter" else 8787
            url = await k8s_call(
                self._resolve_service_url, f"bioaf-notebook-svc-{session_id}", namespace, container_port
            )
            if url:
                result["access_url"] = url

        return result

    def _interactive_status(
        self,
        core_client,
        session_id,
        pod_name: str,
        namespace: str,
        session_type: str,
        workload: NotebookWorkload | None = None,
        api_client=None,
    ) -> dict:
        """A Jupyter/RStudio session's status from the shared launch assessment (blocking).

        Unknown or unreadable is ``unknown``, never ``error``; a missing pod is ``error``;
        ``running`` needs the notebook container ready and a LoadBalancer address.
        """
        from app.adapters.failure_classification import classify_pod_failure
        from app.adapters.notebooks.lifecycle import REQUEST_TIMEOUT_SECONDS, assess_pod, pod_is_owned

        base = {"session_id": session_id, "pod_name": pod_name, "namespace": namespace, "session_type": session_type}
        try:
            pod = core_client.read_namespaced_pod(
                name=pod_name, namespace=namespace, _request_timeout=REQUEST_TIMEOUT_SECONDS
            )
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return {
                    **base,
                    "status": "error",
                    "pod_state": "absent",
                    "workload_missing": True,
                    "failure_reason": "unknown",
                    "failure_message": "The session's workload no longer exists in the cluster.",
                }
            logger.warning("Could not read pod %s: %s", pod_name, type(exc).__name__)
            return {**base, "status": "unknown"}

        if workload is not None and not pod_is_owned(pod, workload):
            # Not this session's pod (another session, user, type or organization): never ready.
            logger.warning("Pod %s does not carry session %s's identity; not reporting it ready", pod_name, session_id)
            return {**base, "status": "unknown", "ownership": "pod mismatch", "pod_state": "foreign"}
        base["pod_state"] = "owned"
        if getattr(pod, "metadata", None) is not None and isinstance(getattr(pod.metadata, "uid", None), str):
            base["pod_uid"] = pod.metadata.uid
        assessment = assess_pod(pod, [])
        events: list[dict] = []
        if assessment.state != "ready":
            events = self._pod_events(core_client, pod_name, namespace)
            assessment = assess_pod(pod, events)
        if assessment.state == "uncertain":
            return {**base, "status": "unknown"}
        if assessment.state == "failed":
            return {
                **base,
                "status": "error",
                "failure_reason": assessment.reason,
                "failure_message": assessment.message,
            }
        if assessment.state == "ready":
            if ((pod.metadata.labels or {}) if pod.metadata else {}).get("bioaf.io/access") == "gateway":
                # Readiness probes passed: the IDE itself answers. Open goes through the gateway.
                return {**base, "status": "running", "access_url": gateway_path(session_id)}
            port = 8888 if session_type == "jupyter" else 8787
            if workload is not None:
                # Ownership and the address from one Service response (see _verified_service_url).
                url, why = self._verified_service_url(workload, port, api_client)
                if why == "service not verified":
                    logger.warning(
                        "Service for session %s is not verified as its own; no address published", session_id
                    )
                if not url:
                    return {**base, "status": "starting", "ownership": why}
                return {**base, "status": "running", "access_url": url}
            url = self._resolve_service_url(notebook_service_name(session_id), namespace, port)
            return {**base, "status": "running", "access_url": url} if url else {**base, "status": "starting"}

        result = {**base, "status": "starting"}
        cause_reason, cause_message = classify_pod_failure(events) if events else ("unknown", "")
        if cause_reason != "unknown":
            result.update(waiting_reason=cause_reason, waiting_message=(cause_message or "")[:500])
        return result

    @staticmethod
    def _pod_events(core_client, pod_name: str, namespace: str) -> list[dict]:
        from app.adapters.notebooks.lifecycle import REQUEST_TIMEOUT_SECONDS

        try:
            listing = core_client.list_namespaced_event(
                namespace=namespace,
                field_selector=f"involvedObject.name={pod_name}",
                _request_timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.warning("Could not read events for pod %s", pod_name)
            return []
        return [
            {"reason": getattr(e, "reason", "") or "", "message": getattr(e, "message", "") or ""}
            for e in (getattr(listing, "items", None) or [])
        ]

    @staticmethod
    def _headless_container_status(pod) -> str:
        """Map a headless pod's `notebook` container terminated state to a session status.

        The pod phase is unreliable for headless (the sleeping gcs-sync sidecar keeps it Running),
        so we read the notebook container directly: terminated exit 0 -> stopped (done), non-zero ->
        error, still running -> running, otherwise starting.
        """
        statuses = (pod.status.container_statuses or []) if pod.status else []
        nb = next((c for c in statuses if c.name == "notebook"), None)
        if nb is None or nb.state is None:
            return "starting"
        terminated = getattr(nb.state, "terminated", None)
        if terminated is not None:
            return "stopped" if terminated.exit_code == 0 else "error"
        if getattr(nb.state, "running", None) is not None:
            return "running"
        return "starting"

    def _service_document(self, service_name: str, namespace: str, api_client=None) -> tuple[int | None, dict | None]:
        """One raw read of a Service: (HTTP status, document), or (None, None) on any error.

        Uses raw httpx instead of the python K8s client (which returns a stale ``ingress: None``
        even when kubectl shows the IP). Never raises, so read paths stay safe.
        """
        from app.adapters.kubernetes.connection import service_get

        try:
            # The operation's own client (from the same acquisition as its Core reads), else the cached one.
            api_client = api_client if api_client is not None else self._get_api_client()
            if not api_client_auth_header(api_client):
                return None, None
            resp = service_get(api_client, namespace, service_name)
            return resp.status_code, (resp.json() if resp.status_code == 200 else None)
        except Exception:
            return None, None

    @staticmethod
    def _ingress_url(doc: dict | None, container_port: int) -> str | None:
        ingress_list = (((doc or {}).get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
        if not ingress_list:
            return None
        ext_ip = ingress_list[0].get("ip") or ingress_list[0].get("hostname")
        return f"http://{ext_ip}:{container_port}" if ext_ip else None

    def _resolve_service_url(self, service_name: str, namespace: str, container_port: int) -> str | None:
        """Single-attempt LoadBalancer external-IP lookup -> http URL, or None (no ownership check)."""
        _, doc = self._service_document(service_name, namespace)
        return self._ingress_url(doc, container_port)

    def _verified_service_url(
        self, workload: NotebookWorkload, container_port: int, api_client
    ) -> tuple[str | None, str]:
        """The address of ``workload``'s Service, from the same response that proves it is the session's.

        One read: ownership (the shared Service rule) and the address come from one document, so a
        Service replaced between two reads can never supply the address. Returns (url, reason).
        """
        from app.adapters.notebooks.lifecycle import service_document_belongs

        if api_client is None:
            return None, "service unreadable"  # no raw client for this observation's cluster
        status, doc = self._service_document(workload.service_name, workload.namespace, api_client)
        if doc is None:
            return None, "service absent" if status == 404 else "service unreadable"
        if not service_document_belongs(doc, workload):
            return None, "service not verified"
        url = self._ingress_url(doc, container_port)
        return url, "verified" if url else "address pending"

    async def _k8s_list_sessions(self, filters: dict | None = None) -> list[dict]:
        """List notebook pods in the namespace."""
        core_client = (await self._acquire(None, refresh=False)).core
        namespace = DEFAULT_NOTEBOOK_NAMESPACE

        label_selector = "bioaf.io/pool=interactive"
        if filters and "session_type" in filters:
            label_selector += f",bioaf.io/type={filters['session_type']}"

        pod_list = await k8s_call(
            core_client.list_namespaced_pod,
            namespace=namespace,
            label_selector=label_selector,
        )

        sessions = []
        for pod in pod_list.items:
            labels = pod.metadata.labels or {}
            phase = pod.status.phase
            status = "running" if phase == "Running" else "starting"
            if phase in ("Failed", "Unknown"):
                status = "error"

            sessions.append(
                {
                    "session_id": labels.get("bioaf.io/session", ""),
                    "pod_name": pod.metadata.name,
                    "session_type": labels.get("bioaf.io/type", ""),
                    "user_id": labels.get("bioaf.io/user", ""),
                    "status": status,
                    "namespace": namespace,
                }
            )
        return sessions

    # -- Local mode implementations --

    def _local_launch_session(self, session_spec: dict) -> dict:
        session_id = f"local-{uuid.uuid4().hex[:12]}"
        session_type = session_spec.get("session_type", "jupyter")
        if session_type == "ssh":
            port = 22
        elif session_type == "jupyter":
            port = 8888
        else:
            port = 8787

        session_data = {
            "session_id": session_id,
            "status": "running",
            "url": f"http://localhost:{port}" if session_type != "ssh" else None,
            "access_url": f"ssh://localhost:{port}" if session_type == "ssh" else None,
            "session_type": session_type,
            "resource_profile": session_spec.get("resource_profile", "small"),
            "namespace": "bioaf-interactive",
            "node_pool": session_spec.get("node_pool", "bioaf-interactive"),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "gcs_home_prefix": f"gs://{session_spec.get('working_bucket', 'bioaf-working')}/home/{session_spec.get('user_id', 0)}/",
        }
        _local_sessions[session_id] = session_data
        logger.info("Local mode: launched session %s (%s)", session_id, session_type)
        return session_data

    def _local_terminate_session(self, session_id: str) -> dict:
        if session_id in _local_sessions:
            _local_sessions[session_id]["status"] = "stopped"
            _local_sessions[session_id]["stopped_at"] = datetime.now(timezone.utc).isoformat()
        logger.info("Local mode: terminated session")
        return {
            "session_id": session_id,
            "status": "stopped",
            "stopped_at": datetime.now(timezone.utc).isoformat(),
            "output_files": [],
            "gcs_output_prefix": "",
            # Simulated sessions keep no work to save: none was owed. Reported as confirmed, so the application
            # records the (empty) save through the same path as any backend that manages no workloads.
            "save_outcome": "confirmed",
        }

    def _local_get_session_status(self, session_id: str) -> dict:
        if session_id in _local_sessions:
            return _local_sessions[session_id]
        return {
            "session_id": session_id,
            "status": "unknown",
        }

    def _local_list_sessions(self, filters: dict | None = None) -> list[dict]:
        sessions = list(_local_sessions.values())
        if filters:
            if "status" in filters:
                sessions = [s for s in sessions if s.get("status") == filters["status"]]
            if "session_type" in filters:
                sessions = [s for s in sessions if s.get("session_type") == filters["session_type"]]
        return sessions
