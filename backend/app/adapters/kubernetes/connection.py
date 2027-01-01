"""Shared GKE connection + auth collaborator.

`GkeConnection` owns the Kubernetes connection state and the plumbing that was
previously copy-pasted into the compute, notebook, and cellxgene providers:
reading cluster config from platform_config, building an out-of-cluster API
client with a GCP bearer token, token-expiry tracking, and the cached API
client. Per-provider differences (which config keys to read, whether to
invalidate the cached client on a forced reload, and how aggressively to
refresh) are passed in at construction so each provider keeps its exact
current behavior while sharing one implementation.
"""

import asyncio
import base64
import hashlib
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable

from kubernetes import client, config
from app.logging_config import get_app_logger

logger = get_app_logger(__name__)

# Fallback first-time setup text for the legacy string API when the deployment's cluster settings
# are not loaded. Terminal instructions use the provider-selected guide from
# ``exec_access.cluster_access`` (GKE or EKS, with the real cluster name and location).
KUBECTL_SETUP_GUIDE = """First-time setup for terminal access:

1. Install kubectl: https://kubernetes.io/docs/tasks/tools/
2. Sign in to your cloud provider with your own account.
3. Ask an administrator for the cluster name and location, then add the cluster to your kubectl
   configuration with your cloud provider's command.
4. Check access with kubectl get pods in the workload's namespace."""


# Every Kubernetes API call is bounded, and makes one attempt. The kubernetes client sends no timeout at all when a
# call passes no ``_request_timeout``, silently drops a float one, and lets urllib3 retry three more times, so an
# unreachable cluster could hold a caller for minutes. Calls that need longer pass their own ``_request_timeout``.
# From async code, run calls through ``k8s_call`` so the event loop is never blocked while one waits.
K8S_CONNECT_TIMEOUT_SECONDS = 10
K8S_READ_TIMEOUT_SECONDS = 60


def bound_requests(api_client: client.ApiClient) -> client.ApiClient:
    """Make every request through ``api_client`` a single attempt with a timeout (default, or the caller's)."""
    rest = api_client.rest_client
    if getattr(rest, "_bioaf_bounded", False):
        return api_client
    original = rest.request
    pool = rest.pool_manager
    pool_request = pool.request

    def single_attempt(*args, **kwargs):
        # The client never passes retries, so urllib3 would apply its default (3 retries) to every call.
        kwargs.setdefault("retries", False)
        return pool_request(*args, **kwargs)

    def request(method, url, *args, _request_timeout=None, **kwargs):
        if _request_timeout is None:
            _request_timeout = (K8S_CONNECT_TIMEOUT_SECONDS, K8S_READ_TIMEOUT_SECONDS)
        elif isinstance(_request_timeout, float):
            # The client only reads an int or a (connect, read) pair; a float would mean no timeout.
            _request_timeout = (_request_timeout, _request_timeout)
        return original(method, url, *args, _request_timeout=_request_timeout, **kwargs)

    pool.request = single_attempt
    rest.request = request
    rest._bioaf_bounded = True
    return api_client


async def k8s_call(fn, /, *args, **kwargs):
    """Run one synchronous Kubernetes SDK call off the event loop and return its result.

    The call itself is bounded by ``bound_requests`` (one attempt, connect + read timeout), so the worker thread ends
    when the call does; meanwhile the event loop keeps serving requests and scheduled work.
    """
    return await asyncio.to_thread(fn, *args, **kwargs)


# A pod exec (kubernetes.stream) is a websocket, outside bound_requests. The Kubernetes client connects it with no
# socket timeout (websocket-client takes one only as a per-connection option, which the client never passes), so
# a silent peer holds the connect and handshake until it closes; the run is bounded only by ``_request_timeout``.
# ``k8s_exec`` gives every exec a connection deadline (below) and an execution deadline, and runs it off the loop.
K8S_EXEC_CONNECT_TIMEOUT_SECONDS = 10


def _bound_exec_connections() -> None:
    """Give the Kubernetes client's exec websockets a socket timeout (connect, handshake and every read)."""
    from kubernetes.stream import ws_client

    if getattr(ws_client.WebSocket, "_bioaf_bounded", False):
        return

    class BoundedWebSocket(ws_client.WebSocket):  # type: ignore[name-defined,misc]
        _bioaf_bounded = True

        def connect(self, url, **options):
            options.setdefault("timeout", K8S_EXEC_CONNECT_TIMEOUT_SECONDS)
            return super().connect(url, **options)

    ws_client.WebSocket = BoundedWebSocket  # type: ignore[misc]


async def k8s_exec(connect, /, *, timeout: float, **kwargs):
    """Run a pod exec (``stream(connect, ...)``) off the event loop with a connection and an execution deadline.

    ``timeout`` is required: the exec's output is collected for at most that many seconds (the command itself may
    keep running in the pod). Connecting, the handshake and each socket read are bounded by
    K8S_EXEC_CONNECT_TIMEOUT_SECONDS.
    """
    from kubernetes.stream import stream

    _bound_exec_connections()

    def _run_pod_exec():
        # ``stream`` swaps its API client's ``request`` for the websocket call while it runs, so an exec on the
        # shared client would turn concurrent ordinary requests into websockets (and overlapping execs could leave
        # it swapped). Each exec runs on its own client: same configuration (host, CA verification) and headers
        # (authorization), closed afterwards.
        exec_connect, own = _isolated_exec_target(connect)
        try:
            return stream(exec_connect, _request_timeout=timeout, **kwargs)
        finally:
            if own is not None:
                own.close()

    return await asyncio.to_thread(_run_pod_exec)


def _isolated_exec_target(connect):
    """(the same API method bound to a private client, that client), or (connect, None) for a non-SDK callable."""
    api: Any = getattr(connect, "__self__", None)
    shared = getattr(api, "api_client", None)
    if api is None or not isinstance(shared, client.ApiClient):
        return connect, None
    own = private_client(shared)
    return getattr(type(api)(api_client=own), connect.__name__), own


def private_client(shared: client.ApiClient) -> client.ApiClient:
    """A private API client for the same cluster as ``shared``: its configuration (host, CA verification), default
    headers (authorization) and cookie, with the connection's request policy (``bound_requests``: one bounded
    attempt). The caller owns and closes it; a header it adds (an impersonation) never reaches the shared client."""
    own = client.ApiClient(configuration=shared.configuration)
    for name, value in shared.default_headers.items():
        own.set_default_header(name, value)
    own.cookie = shared.cookie
    return bound_requests(own)


def service_get(api_client: client.ApiClient, namespace: str, name: str, timeout: float = 10.0):
    """One raw ``GET`` of a Service through the API server, with the client's bearer token and CA.

    The SDK returns a stale ``status.loadBalancer.ingress``, so callers read the Service document directly. The API
    server is always verified before the token is sent: with no cluster CA file the default trust store applies,
    never an unverified connection. Raises on any transport failure, and ``RuntimeError`` without a token.
    """
    import httpx

    config = api_client.configuration
    auth = api_client_auth_header(api_client)
    if not auth:
        raise RuntimeError("K8s ApiClient has no Authorization header")
    return httpx.get(
        f"{config.host}/api/v1/namespaces/{namespace}/services/{name}",
        headers={"Authorization": auth},
        verify=config.ssl_ca_cert or True,
        timeout=timeout,
    )


async def probe_version(api_client: client.ApiClient, timeout: float) -> None:
    """One ``GET /version`` through the REST client, bounded by ``timeout`` (the transport probe's REST check)."""
    await k8s_call(client.VersionApi(api_client).get_code, _request_timeout=(timeout, timeout))


async def probe_exec(api_client: client.ApiClient, namespace: str, pod: str, container: str, timeout: float) -> None:
    """One pod exec running ``true`` in ``container`` through the isolated exec client (the probe's exec check)."""
    await k8s_exec(
        client.CoreV1Api(api_client).connect_get_namespaced_pod_exec,
        name=pod,
        namespace=namespace,
        container=container,
        command=["true"],
        stderr=True,
        stdin=False,
        stdout=True,
        tty=False,
        timeout=timeout,
    )


def api_client_for(endpoint: str, ca_cert: bytes, auth_header_name: str, authorization: str | None) -> client.ApiClient:
    """The backend's Kubernetes API client for one API server: its CA, one bounded attempt per request, and the
    bearer credential as a default header. Shared by the cluster connection and the transport probe
    (``app.cli.cluster_transport_probe``), so both reach the API server the same way."""
    ca_file = tempfile.NamedTemporaryFile(delete=False, suffix=".crt")
    ca_file.write(ca_cert)
    ca_file.close()

    configuration = client.Configuration()
    configuration.host = endpoint
    configuration.ssl_ca_cert = ca_file.name

    api_client = bound_requests(client.ApiClient(configuration))
    # The kubernetes-python client does not route Configuration.api_key into
    # request headers unless an OpenAPI security scheme references it. The
    # K8s OpenAPI spec the library ships with does not declare one for the
    # simple bearer-token case, so api_key is a silent no-op and every
    # request goes out anonymously, yielding 401 Unauthorized. Set the
    # header on the client directly instead. The header KEY comes from the
    # ClusterAuthProvider: both GKE and EKS use the lowercase ``authorization``
    # the kubernetes websocket-exec client forwards (a capital ``Authorization``
    # makes pod-exec go out anonymous -> 401/403). Read sites use
    # ``api_client_auth_header`` to stay casing-agnostic.
    if authorization is not None:
        api_client.set_default_header(auth_header_name, authorization)
    return api_client


class ClusterTargetMismatch(RuntimeError):
    """The client is not on the cluster instance the operation is bound to (replaced, or unreadable)."""


_EMPTY_CONFIG: Mapping[str, Any] = MappingProxyType({})


def frozen_config(cfg: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """A read-only copy of one loaded cluster configuration (a later reload or edit cannot change it)."""
    return MappingProxyType(dict(cfg or {}))


@dataclass(frozen=True)
class ClusterHandle:
    """One operation's view of one cluster: the instance, every client the operation uses, all built from
    the same cached client inside one consistency window (``GkeConnection.acquire``), and ``config``: the
    read-only configuration of that same cluster. Runner selection and credential staging read ``config``,
    never the connection's current settings, which another operation's refresh may have replaced."""

    instance: str | None
    core: Any = None
    apps: Any = None
    rbac: Any = None
    batch: Any = None
    api_client: Any = None
    config: Mapping[str, Any] = field(default=_EMPTY_CONFIG)


class GkeConnection:
    """Managed-Kubernetes connection + auth shared by the K8s BAL providers.

    Cloud-neutral plumbing (CA-to-tempfile, ``Configuration`` assembly,
    in-cluster-first fallback, cached-client refresh). The cloud-specific bits -
    the control-plane endpoint, CA cert, bearer token, and refresh TTL - come
    from a ``ClusterAuthProvider`` resolved from ``cloud_provider`` (Stage 4a).
    """

    def __init__(
        self,
        *,
        config_keys: list[str],
        session_factory=None,
        invalidate_client_on_force: bool = True,
        refresh_strategy: str = "simple",
        skip_unused_credentials: bool = False,
    ):
        self._config_keys = config_keys
        # Leave out the stored credentials the resolved cluster auth never uses (EKS reads no Google
        # key). Compute, notebooks and cellxgene all opt in.
        self._skip_unused_credentials = skip_unused_credentials
        self._session_factory = session_factory
        self._invalidate_client_on_force = invalidate_client_on_force
        self._refresh_strategy = refresh_strategy
        # The cached client and the (endpoint, ca_cert) fingerprint of the config it was built from, as one
        # immutable pair replaced by a single assignment: a reader takes it once and always gets a client
        # with its own fingerprint, and no concurrent rebuild can mix them. Nothing waits on a lock.
        self._entry: tuple[client.ApiClient | None, tuple[str, str]] = (None, ("", ""))
        self._client_created_at: float = 0.0
        self._cluster_config: dict | None = None
        self._cluster_auth_provider = None

    @property
    def _cluster_auth(self):
        """The cloud-resolved ClusterAuthProvider (lazy; GKE by default)."""
        if self._cluster_auth_provider is None:
            from app.adapters.cluster_auth import get_cluster_auth_provider

            self._cluster_auth_provider = get_cluster_auth_provider()
        return self._cluster_auth_provider

    @staticmethod
    def instance_of(endpoint: str, ca_cert: str) -> str | None:
        """A fingerprint of one cluster instance: its API endpoint and CA, or None when either is unset.

        The recorded ``owner/location/name`` survives a same-name replacement; the endpoint and CA do
        not, so work is bound to this as well. Not a secret: both inputs are public cluster facts.
        """
        endpoint, ca_cert = (endpoint or "").strip(), (ca_cert or "").strip()
        if not endpoint or endpoint == "null" or not ca_cert or ca_cert == "null":
            return None
        if not endpoint.startswith("https://"):
            endpoint = f"https://{endpoint}"
        return hashlib.sha256(f"{endpoint}\n{ca_cert}".encode()).hexdigest()[:32]

    @property
    def _api_client(self) -> client.ApiClient | None:
        return self._entry[0]

    @_api_client.setter
    def _api_client(self, value: client.ApiClient | None) -> None:
        self._entry = (value, self._entry[1])

    @property
    def _cached_cluster_fingerprint(self) -> tuple[str, str]:
        return self._entry[1]

    @_cached_cluster_fingerprint.setter
    def _cached_cluster_fingerprint(self, value: tuple[str, str]) -> None:
        self._entry = (self._entry[0], value)

    def client_entry(self) -> tuple[client.ApiClient | None, str | None]:
        """The cached client and the cluster instance it was built for, read as one pair (None, None: none)."""
        api_client, fingerprint = self._entry
        return api_client, (self.instance_of(*fingerprint) if api_client is not None else None)

    def client_instance(self) -> str | None:
        """The cluster instance the cached out-of-cluster client was built for (None: none built)."""
        return self.client_entry()[1]

    async def acquire(
        self,
        expected: str | None,
        *,
        refresh: bool = True,
        core: Callable[[], Any] | None = None,
        apps: Callable[[], Any] | None = None,
        rbac: Callable[[], Any] | None = None,
        batch: Callable[[], Any] | None = None,
        api: Callable[[], Any] | None = None,
    ) -> ClusterHandle:
        """The one way an operation gets its clients: verified against ``expected`` and consistent.

        ``refresh`` reloads the config first (off the event loop) when there is an expected instance to
        check. Then, on a worker thread, the requested clients are built from the cached client inside one
        window: the cached client and its instance are read before and after, and a rebuild in between is
        retried, so every client in the handle targets the instance it reports. A handle whose instance is
        not ``expected`` raises ``ClusterTargetMismatch``. Each retry of an operation acquires anew.
        """
        if expected and refresh:
            await self.get_api_client_async()

        def optional(getter):
            # The raw API client serves address reads only: when it cannot be built the operation goes on
            # without it (its address reads report unreadable), never with a client from elsewhere.
            try:
                return getter()
            except Exception:
                return None

        def bind() -> ClusterHandle:
            if self.client_entry()[0] is None:
                try:
                    self.get_api_client()  # build the cached client first, so the window agrees at once
                except Exception:
                    pass  # the getters below report it (or supply their own clients)
            for _attempt in range(3):
                entry = self._entry
                before_client, before = self.client_entry()[0], self.client_instance()
                if before_client is not entry[0]:
                    continue  # a rebuild landed between the two reads
                handle = ClusterHandle(
                    instance=before,
                    config=self._config_for(entry),
                    core=core() if core else None,
                    apps=apps() if apps else None,
                    rbac=rbac() if rbac else None,
                    batch=batch() if batch else None,
                    api_client=optional(api) if api else None,
                )
                after_client, after = self.client_entry()[0], self.client_instance()
                if after_client is before_client and after == before:
                    return handle
            raise ClusterTargetMismatch("the cluster client changed repeatedly while an operation acquired it")

        handle = await k8s_call(bind)
        if expected and handle.instance != expected:
            raise ClusterTargetMismatch("the client is not on the cluster instance this operation is bound to")
        return handle

    def _config_for(self, entry: tuple[client.ApiClient | None, tuple[str, str]]) -> Mapping[str, Any]:
        """The configuration of the cluster ``entry``'s client reaches, read-only.

        The current loaded configuration when it names that same cluster (a rotated key or a changed
        runner record on the same cluster is used at once); otherwise the configuration the client was
        built from. A client of a known cluster whose configuration is not available is refused: another
        cluster's settings are never staged through it.
        """
        api_client, fingerprint = entry
        cfg = self._cluster_config  # one reference: a reload replaces the dict, never mutates it
        if api_client is None or fingerprint == ("", "") or self._cluster_fingerprint(cfg or {}) == fingerprint:
            return frozen_config(cfg)
        stamped = getattr(api_client, "_bioaf_config", None)
        if isinstance(stamped, Mapping):
            return frozen_config(stamped)
        raise ClusterTargetMismatch("the configuration of the cluster this client reaches is not available")

    async def current_config(self, handle: ClusterHandle) -> Mapping[str, Any]:
        """The configuration as stored now, re-read, for the cluster ``handle`` reaches: what credential staging
        must use (a mode or key changed after the operation acquired its cluster is the one that counts).

        Only for a verified target: the handle must name its cluster instance, and the stored settings must
        still name that same instance. Anything uncertain (no instance on the handle, an endpoint or CA now
        missing, another cluster) raises ``ClusterTargetMismatch``: nothing is staged, and stale credentials
        are never used instead. Without a database (a seeded configuration) the loaded one is re-checked."""
        if not handle.instance:
            raise ClusterTargetMismatch("the operation's cluster instance is not verified; no credential is staged")
        if self._session_factory is not None:
            await self.load_cluster_config(force=True)
        cfg = self._cluster_config or {}
        if self.instance_of(*self._cluster_fingerprint(cfg)) != handle.instance:
            raise ClusterTargetMismatch("the stored settings no longer name this operation's cluster")
        return frozen_config(cfg)

    def uses_credential(self, key: str) -> bool:
        """Whether the resolved cluster backend uses the stored credential ``key`` at all.

        A cached or injected config can still carry a key the backend never uses (loaded before a provider
        change); callers that stage credentials into pods check this, not the key's presence.
        """
        return key not in self._cluster_auth.unused_credential_keys

    async def load_cluster_config(self, force: bool = False) -> dict:
        """Read GKE cluster config from platform_config into _cluster_config.

        Must be awaited (e.g. during app startup) so the DB query runs on the
        correct event loop; the result is cached for later sync access. Re-reads
        when forced or when the cached endpoint is missing/null so a newly
        deployed cluster is picked up without a restart. When
        ``invalidate_client_on_force`` is set, a forced reload also drops the
        cached API client so it rebuilds against the fresh config.
        """
        if self._cluster_config is not None and not force:
            endpoint = self._cluster_auth.cluster_endpoint(self._cluster_config)
            if endpoint and endpoint != "null":
                return self._cluster_config

        if not self._session_factory:
            self._cluster_config = {}
            return self._cluster_config

        from app.platform.platform_config_service import PlatformConfigService

        async with self._session_factory() as session:
            # get_many decrypts gcp_service_account_key; the credential consumers
            # (credential_injector / kube client) expect the plaintext JSON.
            keys = self._config_keys
            if self._skip_unused_credentials:
                unused = self._cluster_auth.unused_credential_keys
                keys = [key for key in keys if key not in unused]
            self._cluster_config = await PlatformConfigService.get_many(session, keys)

        if force and self._invalidate_client_on_force:
            self._api_client = None

        return self._cluster_config

    def is_token_expired(self) -> bool:
        """Check if the cached bearer token is older than the provider's TTL."""
        if self._client_created_at == 0.0:
            return False
        return (time.monotonic() - self._client_created_at) > self._cluster_auth.token_ttl_seconds

    def build_out_of_cluster_client(self) -> client.ApiClient:
        """Build a K8s ApiClient using platform_config credentials.

        Requires cluster config to have been loaded first so _cluster_config is populated. Reads one
        reference to the loaded config (a reload replaces the dict, never mutates it) and stamps the client
        with that config's fingerprint, so whoever stores it records exactly the cluster it targets.
        """
        cfg = self._cluster_config or {}

        endpoint = self._cluster_auth.cluster_endpoint(cfg)
        ca_cert_b64 = self._cluster_auth.cluster_ca_cert(cfg)

        if not endpoint or endpoint == "null":
            raise RuntimeError("No cluster endpoint in platform_config. Deploy the compute stack first.")

        if not endpoint.startswith("https://"):
            endpoint = f"https://{endpoint}"

        token = self._cluster_auth.bearer_token(cfg)
        api_client = api_client_for(
            endpoint, base64.b64decode(ca_cert_b64), self._cluster_auth.auth_header_name, f"Bearer {token}"
        )
        api_client._bioaf_fingerprint = self._cluster_fingerprint(cfg)
        api_client._bioaf_config = frozen_config(cfg)
        api_client._bioaf_signing = self._signing_inputs(cfg)
        self._client_created_at = time.monotonic()
        return api_client

    def _store_built(self, api_client: client.ApiClient, fallback: tuple[str, str]) -> client.ApiClient:
        """Store a built client with the fingerprint it was built for, in one assignment."""
        stamped = getattr(api_client, "_bioaf_fingerprint", None)
        fingerprint = stamped if isinstance(stamped, tuple) and len(stamped) == 2 else fallback
        self._entry = (api_client, fingerprint)
        return api_client

    def _build_and_store(self) -> client.ApiClient:
        """In-cluster config when available, else a client from platform_config, stored as one pair."""
        try:
            config.load_incluster_config()
            api_client = bound_requests(client.ApiClient())
            self._entry = (api_client, self._entry[1])
            logger.info("Using incluster K8s config")
            return api_client
        except Exception:
            logger.info("Not running in cluster, using platform_config credentials")
        try:
            fallback = self._cluster_fingerprint()
            api_client = self._store_built(self.build_out_of_cluster_client(), fallback)
            logger.info("K8s client built for endpoint %s", self._entry[1][0])
            return api_client
        except Exception as exc:
            # Credential handling: the class only, never the error text or traceback.
            logger.error("Failed to build out-of-cluster K8s client (error_type=%s)", type(exc).__name__)
            raise

    def get_api_client(self) -> client.ApiClient:
        """Get or create a K8s ApiClient, trying incluster first (sync).

        Uses the cached client when present and the token is not near expiry;
        does not reload cluster config from the DB.
        """
        cached, _fingerprint = self._entry
        if cached is not None and not self.is_token_expired():
            return cached
        if self.is_token_expired():
            logger.info("GCP access token approaching expiry, refreshing K8s client")
        return self._build_and_store()

    def _signing_inputs(self, cfg) -> tuple[str, ...]:
        """The inputs the cluster auth signs the bearer token with (``ClusterAuthProvider.signing_inputs``)."""
        return tuple(self._cluster_auth.signing_inputs(dict(cfg or {})))

    def _cluster_fingerprint(self, cfg: dict | None = None) -> tuple[str, str]:
        """(endpoint, ca_cert) identity of the cluster in ``cfg`` (default: the current config)."""
        cfg = cfg if cfg is not None else (self._cluster_config or {})
        return (
            self._cluster_auth.cluster_endpoint(cfg),
            self._cluster_auth.cluster_ca_cert(cfg),
        )

    async def get_api_client_async(self) -> client.ApiClient:
        """Get or create a K8s ApiClient, trying incluster first (async).

        Dispatches on the configured refresh strategy. ``simple`` reloads
        cluster config only in the out-of-cluster fallback branch; ``fingerprint``
        reloads on every call and rebuilds the client when the cluster identity
        changed (e.g. a teardown + redeploy), not just when the token expires.
        """
        if self._refresh_strategy == "fingerprint":
            return await self._get_api_client_async_fingerprint()
        return await self._get_api_client_async_simple()

    async def _get_api_client_async_simple(self) -> client.ApiClient:
        cached, _fingerprint = self._entry
        if cached is not None and not self.is_token_expired():
            return cached
        if self.is_token_expired():
            logger.info("GCP access token approaching expiry, refreshing K8s client")
        try:
            config.load_incluster_config()
            api_client = bound_requests(client.ApiClient())
            self._entry = (api_client, self._entry[1])
            logger.info("Using incluster K8s config")
            return api_client
        except Exception:
            logger.info("Not running in cluster, using platform_config credentials")
        # Reload config in case it was stale at startup.
        await self.load_cluster_config(force=True)
        try:
            fallback = self._cluster_fingerprint()
            built = await asyncio.to_thread(self.build_out_of_cluster_client)
            api_client = self._store_built(built, fallback)
            logger.info("K8s client built for endpoint %s", self._entry[1][0])
            return api_client
        except Exception as exc:
            # Credential handling: the class only, never the error text or traceback.
            logger.error("Failed to build out-of-cluster K8s client (error_type=%s)", type(exc).__name__)
            raise

    async def _get_api_client_async_fingerprint(self) -> client.ApiClient:
        # Re-read platform_config every call so a cluster teardown + redeploy
        # (which rewrites endpoint and ca_cert) invalidates the cached client.
        await self.load_cluster_config(force=True)
        return await asyncio.to_thread(self.client_for_loaded_config)

    def client_for_loaded_config(self) -> client.ApiClient:
        """The cached client, rebuilt when the loaded config names another cluster or the token aged.

        Synchronous (building a client can mint a token), so callers that must stay bounded run it
        off the event loop after an async ``load_cluster_config(force=True)``. A rebuilt client is stored
        with the fingerprint of the config it was built from, so a concurrent reload can never pair one
        cluster's fingerprint with another cluster's client.
        """
        current_fp = self._cluster_fingerprint(self._cluster_config or {})
        cached, cached_fp = self._entry
        cluster_changed = cached is not None and cached_fp != current_fp
        stamped_signing = getattr(cached, "_bioaf_signing", None)
        # A token minted from other inputs (an EKS region or cluster name, a rotated GKE key) is not reused.
        signing_changed = isinstance(stamped_signing, tuple) and stamped_signing != self._signing_inputs(
            self._cluster_config
        )
        if cached is not None and not self.is_token_expired() and not cluster_changed and not signing_changed:
            return cached
        if self.is_token_expired():
            logger.info("GCP access token approaching expiry, refreshing K8s client")
        elif cluster_changed:
            logger.info(
                "Cluster identity changed in platform_config, rebuilding K8s client (old endpoint=%s, new endpoint=%s)",
                cached_fp[0],
                current_fp[0],
            )
        try:
            config.load_incluster_config()
            api_client = bound_requests(client.ApiClient())
            self._entry = (api_client, self._entry[1])
            logger.info("Using incluster K8s config")
            return api_client
        except Exception:
            logger.info("Not running in cluster, using platform_config credentials")
        try:
            api_client = self._store_built(self.build_out_of_cluster_client(), current_fp)
            logger.info("K8s client built for endpoint %s", self._entry[1][0])
            return api_client
        except Exception as exc:
            # Credential handling: the class only, never the error text or traceback.
            logger.error("Failed to build out-of-cluster K8s client (error_type=%s)", type(exc).__name__)
            raise

    def core_v1(self):
        """CoreV1Api bound to the shared API client."""
        return client.CoreV1Api(api_client=self.get_api_client())

    def batch_v1(self):
        """BatchV1Api bound to the shared API client."""
        return client.BatchV1Api(api_client=self.get_api_client())

    def rbac_v1(self):
        """RbacAuthorizationV1Api bound to the shared API client."""
        return client.RbacAuthorizationV1Api(api_client=self.get_api_client())

    def apps_v1(self):
        """AppsV1Api bound to the shared API client."""
        return client.AppsV1Api(api_client=self.get_api_client())


def api_client_auth_header(api_client) -> str | None:
    """The bearer auth header value on ``api_client``, read case-insensitively.

    ``build_out_of_cluster_client`` installs the token under the key the active
    ClusterAuthProvider names - ``Authorization`` on GKE, the lowercase
    ``authorization`` on EKS (the casing the kubernetes websocket-exec client
    forwards). Read sites that re-use the token for a raw httpx call must accept
    either casing; on GKE the capital lookup hits first, so behavior is
    unchanged there.
    """
    headers = api_client.default_headers
    return headers.get("Authorization") or headers.get("authorization")
