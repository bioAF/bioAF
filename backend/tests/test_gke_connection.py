"""Unit tests for the shared GkeConnection collaborator.

GkeConnection holds the GKE connect + auth plumbing that was previously
copy-pasted into the compute, notebook, and cellxgene Kubernetes providers.
These tests pin its behavior directly so the providers can delegate to one
tested implementation.
"""

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.kubernetes.connection import GkeConnection

# Minimal config key set; individual tests seed _cluster_config directly.
_KEYS = ["gke_cluster_endpoint", "gke_cluster_ca_cert", "gcp_credential_source"]
_CA_B64 = base64.b64encode(b"-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n").decode()

_GET_MANY = "app.platform.platform_config_service.PlatformConfigService.get_many"


def _conn(**kwargs) -> GkeConnection:
    return GkeConnection(config_keys=_KEYS, **kwargs)


def _session_factory():
    """A session_factory whose () returns an async context manager (like AsyncSession)."""
    mock_ctx = AsyncMock()
    mock_ctx.__aenter__.return_value = MagicMock()
    mock_ctx.__aexit__.return_value = False
    return MagicMock(return_value=mock_ctx)


class TestTokenExpiry:
    def test_not_expired_when_client_never_built(self):
        """_client_created_at == 0.0 means no client yet, so not expired."""
        conn = _conn()
        assert conn.is_token_expired() is False

    def test_expired_after_ttl_elapsed(self, monkeypatch):
        conn = _conn()
        conn._client_created_at = 1000.0
        monkeypatch.setattr(
            "app.adapters.kubernetes.connection.time.monotonic",
            lambda: 1000.0 + conn._cluster_auth.token_ttl_seconds + 1,
        )
        assert conn.is_token_expired() is True

    def test_not_expired_within_ttl(self, monkeypatch):
        conn = _conn()
        conn._client_created_at = 1000.0
        monkeypatch.setattr(
            "app.adapters.kubernetes.connection.time.monotonic",
            lambda: 1000.0 + 10,
        )
        assert conn.is_token_expired() is False


class TestBuildOutOfClusterClient:
    def _seed(self, conn, endpoint="1.2.3.4"):
        conn._cluster_config = {
            "gke_cluster_endpoint": endpoint,
            "gke_cluster_ca_cert": _CA_B64,
            "gcp_credential_source": "vm_default",
        }

    def test_installs_bearer_auth_via_default_header(self):
        """The bearer token must be on ApiClient.default_headers, not
        Configuration.api_key (which is a silent no-op in the shipped client,
        causing anonymous requests and 401s)."""
        conn = _conn()
        self._seed(conn)
        fake_creds = MagicMock()
        fake_creds.token = "tok-123"
        with patch(
            "app.adapters.credentials.credential_injector.load_gcp_credentials",
            return_value=fake_creds,
        ):
            api_client = conn.build_out_of_cluster_client()

        headers = api_client.default_headers
        auth_key = next((k for k in headers if k.lower() == "authorization"), None)
        assert auth_key is not None
        assert headers[auth_key] == "Bearer tok-123"

    def test_prepends_https_scheme_to_endpoint(self):
        conn = _conn()
        self._seed(conn, endpoint="1.2.3.4")
        fake_creds = MagicMock()
        fake_creds.token = "tok"
        with patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value=fake_creds):
            api_client = conn.build_out_of_cluster_client()
        assert api_client.configuration.host == "https://1.2.3.4"

    def test_preserves_existing_https_scheme(self):
        conn = _conn()
        self._seed(conn, endpoint="https://5.6.7.8")
        fake_creds = MagicMock()
        fake_creds.token = "tok"
        with patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value=fake_creds):
            api_client = conn.build_out_of_cluster_client()
        assert api_client.configuration.host == "https://5.6.7.8"

    def test_records_client_creation_time(self):
        conn = _conn()
        self._seed(conn)
        assert conn._client_created_at == 0.0
        fake_creds = MagicMock()
        fake_creds.token = "tok"
        with patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value=fake_creds):
            conn.build_out_of_cluster_client()
        assert conn._client_created_at > 0.0

    @pytest.mark.parametrize("bad_endpoint", ["", "null"])
    def test_raises_when_endpoint_missing_or_null(self, bad_endpoint):
        conn = _conn()
        conn._cluster_config = {
            "gke_cluster_endpoint": bad_endpoint,
            "gke_cluster_ca_cert": _CA_B64,
        }
        with pytest.raises(RuntimeError, match="endpoint"):
            conn.build_out_of_cluster_client()


class TestLoadClusterConfig:
    @pytest.mark.asyncio
    async def test_returns_empty_without_session_factory(self):
        conn = _conn(session_factory=None)
        cfg = await conn.load_cluster_config()
        assert cfg == {}
        assert conn._cluster_config == {}

    @pytest.mark.asyncio
    async def test_reads_exactly_the_configured_keys(self):
        conn = _conn(session_factory=_session_factory())
        with patch(
            _GET_MANY, new_callable=AsyncMock, return_value={"gke_cluster_endpoint": "https://1.2.3.4"}
        ) as mock_get:
            cfg = await conn.load_cluster_config()
        assert cfg["gke_cluster_endpoint"] == "https://1.2.3.4"
        assert mock_get.call_args.args[1] == _KEYS

    @pytest.mark.asyncio
    async def test_caches_and_skips_reread_when_endpoint_present(self):
        conn = _conn(session_factory=_session_factory())
        conn._cluster_config = {"gke_cluster_endpoint": "https://cached"}
        with patch(_GET_MANY, new_callable=AsyncMock) as mock_get:
            cfg = await conn.load_cluster_config()
        mock_get.assert_not_called()
        assert cfg["gke_cluster_endpoint"] == "https://cached"

    @pytest.mark.asyncio
    async def test_rereads_when_cached_endpoint_is_null(self):
        conn = _conn(session_factory=_session_factory())
        conn._cluster_config = {"gke_cluster_endpoint": "null"}
        with patch(
            _GET_MANY, new_callable=AsyncMock, return_value={"gke_cluster_endpoint": "https://fresh"}
        ) as mock_get:
            cfg = await conn.load_cluster_config()
        mock_get.assert_called_once()
        assert cfg["gke_cluster_endpoint"] == "https://fresh"

    @pytest.mark.asyncio
    async def test_force_rereads_even_when_endpoint_present(self):
        conn = _conn(session_factory=_session_factory())
        conn._cluster_config = {"gke_cluster_endpoint": "https://cached"}
        with patch(
            _GET_MANY, new_callable=AsyncMock, return_value={"gke_cluster_endpoint": "https://fresh"}
        ) as mock_get:
            cfg = await conn.load_cluster_config(force=True)
        mock_get.assert_called_once()
        assert cfg["gke_cluster_endpoint"] == "https://fresh"

    @pytest.mark.asyncio
    async def test_force_invalidates_cached_client_when_enabled(self):
        conn = _conn(session_factory=_session_factory(), invalidate_client_on_force=True)
        conn._api_client = MagicMock()
        with patch(_GET_MANY, new_callable=AsyncMock, return_value={"gke_cluster_endpoint": "https://x"}):
            await conn.load_cluster_config(force=True)
        assert conn._api_client is None

    @pytest.mark.asyncio
    async def test_force_preserves_cached_client_when_disabled(self):
        conn = _conn(session_factory=_session_factory(), invalidate_client_on_force=False)
        sentinel = MagicMock()
        conn._api_client = sentinel
        with patch(_GET_MANY, new_callable=AsyncMock, return_value={"gke_cluster_endpoint": "https://x"}):
            await conn.load_cluster_config(force=True)
        assert conn._api_client is sentinel


_INCLUSTER = "app.adapters.kubernetes.connection.config.load_incluster_config"
_APICLIENT = "app.adapters.kubernetes.connection.client.ApiClient"


class TestGetApiClientSync:
    def test_uses_incluster_when_available(self):
        conn = _conn()
        sentinel = MagicMock()
        with patch(_INCLUSTER) as mock_incluster, patch(_APICLIENT, return_value=sentinel):
            with patch.object(conn, "build_out_of_cluster_client") as mock_build:
                result = conn.get_api_client()
        mock_incluster.assert_called_once()
        mock_build.assert_not_called()
        assert result is sentinel
        assert conn._api_client is sentinel

    def test_falls_back_to_out_of_cluster_when_not_in_pod(self):
        conn = _conn()
        sentinel = MagicMock()
        with patch(_INCLUSTER, side_effect=Exception("not in cluster")):
            with patch.object(conn, "build_out_of_cluster_client", return_value=sentinel) as mock_build:
                result = conn.get_api_client()
        mock_build.assert_called_once()
        assert result is sentinel

    def test_returns_cached_client_without_rebuild(self):
        conn = _conn()
        cached = MagicMock()
        conn._api_client = cached  # _client_created_at == 0.0 -> not expired
        with patch(_INCLUSTER) as mock_incluster:
            with patch.object(conn, "build_out_of_cluster_client") as mock_build:
                result = conn.get_api_client()
        assert result is cached
        mock_incluster.assert_not_called()
        mock_build.assert_not_called()

    def test_rebuilds_when_token_expired(self, monkeypatch):
        conn = _conn()
        conn._api_client = MagicMock()  # stale
        conn._client_created_at = 1000.0
        monkeypatch.setattr(
            "app.adapters.kubernetes.connection.time.monotonic",
            lambda: 1000.0 + conn._cluster_auth.token_ttl_seconds + 1,
        )
        fresh = MagicMock()
        with patch(_INCLUSTER, side_effect=Exception("nope")):
            with patch.object(conn, "build_out_of_cluster_client", return_value=fresh):
                result = conn.get_api_client()
        assert result is fresh


class TestTypedClientGetters:
    @pytest.mark.parametrize(
        "method,api_cls",
        [
            ("core_v1", "CoreV1Api"),
            ("batch_v1", "BatchV1Api"),
            ("rbac_v1", "RbacAuthorizationV1Api"),
            ("apps_v1", "AppsV1Api"),
        ],
    )
    def test_getter_wraps_shared_api_client(self, method, api_cls):
        conn = _conn()
        sentinel = MagicMock()
        with patch.object(conn, "get_api_client", return_value=sentinel):
            with patch(f"app.adapters.kubernetes.connection.client.{api_cls}") as cls:
                getattr(conn, method)()
        cls.assert_called_once_with(api_client=sentinel)


class TestGetApiClientAsyncSimple:
    """Simple strategy (compute/cellxgene): cache while token valid, reload config
    only in the out-of-cluster fallback branch. No cluster-change detection."""

    @pytest.mark.asyncio
    async def test_returns_cached_without_reload(self):
        conn = _conn(refresh_strategy="simple")
        cached = MagicMock()
        conn._api_client = cached
        with patch.object(conn, "load_cluster_config", new_callable=AsyncMock) as mock_load:
            with patch(_INCLUSTER) as mock_incluster:
                result = await conn.get_api_client_async()
        assert result is cached
        mock_load.assert_not_called()
        mock_incluster.assert_not_called()

    @pytest.mark.asyncio
    async def test_uses_incluster_when_available(self):
        conn = _conn(refresh_strategy="simple")
        sentinel = MagicMock()
        with patch(_INCLUSTER) as mock_incluster, patch(_APICLIENT, return_value=sentinel):
            with patch.object(conn, "build_out_of_cluster_client") as mock_build:
                result = await conn.get_api_client_async()
        mock_incluster.assert_called_once()
        mock_build.assert_not_called()
        assert result is sentinel

    @pytest.mark.asyncio
    async def test_fallback_reloads_config_then_builds(self):
        conn = _conn(refresh_strategy="simple")
        fresh = MagicMock()
        with patch.object(conn, "load_cluster_config", new_callable=AsyncMock) as mock_load:
            with patch(_INCLUSTER, side_effect=Exception("not in cluster")):
                with patch.object(conn, "build_out_of_cluster_client", return_value=fresh) as mock_build:
                    result = await conn.get_api_client_async()
        mock_load.assert_awaited_once_with(force=True)
        mock_build.assert_called_once()
        assert result is fresh

    @pytest.mark.asyncio
    async def test_does_not_rebuild_on_cluster_change(self):
        """Simple strategy is blind to cluster identity changes: a still-valid
        token returns the cached client even if the config endpoint changed."""
        conn = _conn(refresh_strategy="simple")
        cached = MagicMock()
        conn._api_client = cached
        conn._cached_cluster_fingerprint = ("https://old", "caOld")
        conn._cluster_config = {"gke_cluster_endpoint": "https://new", "gke_cluster_ca_cert": "caNew"}
        with patch.object(conn, "build_out_of_cluster_client") as mock_build:
            result = await conn.get_api_client_async()
        assert result is cached
        mock_build.assert_not_called()


class TestGetApiClientAsyncFingerprint:
    """Fingerprint strategy (notebooks): reload config every call and rebuild the
    client when the cluster identity (endpoint, ca_cert) changed."""

    @pytest.mark.asyncio
    async def test_reloads_config_each_call(self):
        conn = _conn(refresh_strategy="fingerprint")
        conn._api_client = MagicMock()
        conn._cluster_config = {"gke_cluster_endpoint": "https://x", "gke_cluster_ca_cert": "ca"}
        conn._cached_cluster_fingerprint = ("https://x", "ca")
        with patch.object(conn, "load_cluster_config", new_callable=AsyncMock) as mock_load:
            await conn.get_api_client_async()
        mock_load.assert_awaited_once_with(force=True)

    @pytest.mark.asyncio
    async def test_returns_cached_when_fingerprint_unchanged(self):
        conn = _conn(refresh_strategy="fingerprint")
        cached = MagicMock()
        conn._api_client = cached
        conn._cluster_config = {"gke_cluster_endpoint": "https://x", "gke_cluster_ca_cert": "ca"}
        conn._cached_cluster_fingerprint = ("https://x", "ca")
        with patch.object(conn, "load_cluster_config", new_callable=AsyncMock):
            with patch(_INCLUSTER) as mock_incluster:
                with patch.object(conn, "build_out_of_cluster_client") as mock_build:
                    result = await conn.get_api_client_async()
        assert result is cached
        mock_incluster.assert_not_called()
        mock_build.assert_not_called()

    @pytest.mark.asyncio
    async def test_rebuilds_when_cluster_changed(self):
        conn = _conn(refresh_strategy="fingerprint")
        conn._api_client = MagicMock()  # built for the old cluster
        conn._cached_cluster_fingerprint = ("https://old", "caOld")
        conn._cluster_config = {"gke_cluster_endpoint": "https://new", "gke_cluster_ca_cert": "caNew"}
        fresh = MagicMock()
        with patch.object(conn, "load_cluster_config", new_callable=AsyncMock):
            with patch(_INCLUSTER, side_effect=Exception("not in cluster")):
                with patch.object(conn, "build_out_of_cluster_client", return_value=fresh):
                    result = await conn.get_api_client_async()
        assert result is fresh
        assert conn._cached_cluster_fingerprint == ("https://new", "caNew")


class TestClientAndFingerprintArePaired:
    """Thirteenth review: a reload landing between the fingerprint and the build paired cluster A's
    fingerprint with a client for cluster B."""

    def _cfg(self, endpoint):
        return {"gke_cluster_endpoint": endpoint, "gke_cluster_ca_cert": _CA_B64, "gcp_credential_source": "vm_default"}

    def _build_records(self, conn, built):
        def build():
            # As the real build does: it reads the loaded config once and stamps the client with it.
            cfg = conn._cluster_config
            used = cfg["gke_cluster_endpoint"]
            built.append(used)
            client = MagicMock()
            client.built_for = used
            client._bioaf_fingerprint = conn._cluster_fingerprint(cfg)
            return client

        return build

    def test_a_reload_during_a_rebuild_never_mismatches_the_pair(self):
        conn = _conn(refresh_strategy="fingerprint")
        conn._cluster_config = self._cfg("https://a")
        built: list[str] = []

        def reload_then_refuse():
            conn._cluster_config = self._cfg("https://b")  # a concurrent load_cluster_config lands here
            raise Exception("not in cluster")

        with patch(_INCLUSTER, side_effect=reload_then_refuse):
            with patch.object(conn, "build_out_of_cluster_client", side_effect=self._build_records(conn, built)):
                client = conn.client_for_loaded_config()
        assert conn._cached_cluster_fingerprint[0] == client.built_for

    def test_a_token_refresh_records_the_fingerprint_of_the_config_it_built_from(self, monkeypatch):
        conn = _conn()
        conn._api_client = MagicMock()
        conn._cached_cluster_fingerprint = ("https://a", _CA_B64)
        conn._cluster_config = self._cfg("https://b")  # reloaded since the cached client was built
        conn._client_created_at = 1.0
        monkeypatch.setattr("app.adapters.kubernetes.connection.time.monotonic", lambda: 10.0**9)
        built: list[str] = []
        with patch(_INCLUSTER, side_effect=Exception("not in cluster")):
            with patch.object(conn, "build_out_of_cluster_client", side_effect=self._build_records(conn, built)):
                client = conn.get_api_client()
        assert conn._cached_cluster_fingerprint[0] == client.built_for == "https://b"


def _stamped_client(endpoint: str):
    """A cached client as the real build leaves it: stamped with the configuration it was built from."""
    client = MagicMock(name=f"client-{endpoint}")
    client._bioaf_config = {"gke_cluster_endpoint": endpoint, "gke_cluster_ca_cert": _CA_B64}
    return client


class TestAcquireOncePerOperation:
    """Plan amendment step 2: one acquisition per operation, verified, every client from one cached client."""

    def _conn(self, endpoint="https://a"):
        conn = _conn()
        conn._cluster_config = {"gke_cluster_endpoint": endpoint, "gke_cluster_ca_cert": _CA_B64}
        conn._entry = (_stamped_client(endpoint), (endpoint, _CA_B64))
        return conn

    @pytest.mark.asyncio
    async def test_a_rebuild_between_apps_and_core_is_retried_so_both_target_one_cluster(self):
        conn = self._conn("https://a")
        swapped = []

        def apps():
            client = conn._entry[0]
            if not swapped:  # a concurrent refresh lands between the Apps and Core builds
                conn._entry = (_stamped_client("https://b"), ("https://b", _CA_B64))
                swapped.append(True)
            return ("apps", client)

        def core():
            return ("core", conn._entry[0])

        handle = await conn.acquire(None, apps=apps, core=core)
        assert handle.apps[1] is handle.core[1] is conn._entry[0]
        assert handle.instance == GkeConnection.instance_of("https://b", _CA_B64)

    @pytest.mark.asyncio
    async def test_a_client_for_another_instance_is_refused(self):
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        conn = self._conn("https://b")
        with pytest.raises(ClusterTargetMismatch):
            await conn.acquire(GkeConnection.instance_of("https://a", _CA_B64), refresh=False, core=MagicMock)

    @pytest.mark.asyncio
    async def test_a_slow_credential_renewal_never_stalls_the_event_loop(self):
        import asyncio
        import time

        conn = self._conn("https://a")

        def slow_core():
            time.sleep(0.4)  # minting a token while another request is served
            return "core"

        gaps: list[float] = []

        async def heartbeat():
            last = time.monotonic()
            for _ in range(8):
                await asyncio.sleep(0.05)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        await asyncio.gather(conn.acquire(None, core=slow_core), heartbeat())
        assert max(gaps) < 0.2, gaps

    @pytest.mark.asyncio
    async def test_compute_core_and_batch_come_from_one_cluster_across_a_refresh(self):
        conn = self._conn("https://a")
        swapped = []

        def batch():
            client = conn._entry[0]
            if not swapped:
                conn._entry = (_stamped_client("https://b"), ("https://b", _CA_B64))
                swapped.append(True)
            return client

        handle = await conn.acquire(None, core=lambda: conn._entry[0], batch=batch)
        assert handle.core is handle.batch


class TestHandleConfiguration:
    """Review of bb8ce971 (finding 1): the handle carries the configuration of the cluster its clients reach,
    so runner selection and credential staging never read another cluster's settings."""

    def _stamped(self, cfg):
        client = MagicMock(name=f"client-{cfg['gke_cluster_endpoint']}")
        client._bioaf_config = dict(cfg)
        return client

    def _cfg(self, endpoint, key):
        return {"gke_cluster_endpoint": endpoint, "gke_cluster_ca_cert": _CA_B64, "gcp_service_account_key": key}

    @pytest.mark.asyncio
    async def test_a_reload_for_another_cluster_never_reaches_a_handle_for_this_one(self):
        conn = _conn()
        cfg_a = self._cfg("https://a", "key-a")
        conn._entry = (self._stamped(cfg_a), ("https://a", _CA_B64))
        conn._cluster_config = self._cfg("https://b", "key-b")  # another operation's refresh landed
        handle = await conn.acquire(GkeConnection.instance_of("https://a", _CA_B64), refresh=False, core=lambda: "c")
        assert handle.config["gcp_service_account_key"] == "key-a"
        assert handle.config["gke_cluster_endpoint"] == "https://a"

    @pytest.mark.asyncio
    async def test_the_current_configuration_of_the_same_cluster_is_used(self):
        """A rotated key on the same cluster (same endpoint and CA) is the one staged."""
        conn = _conn()
        conn._entry = (self._stamped(self._cfg("https://a", "old")), ("https://a", _CA_B64))
        conn._cluster_config = self._cfg("https://a", "rotated")
        handle = await conn.acquire(None, core=lambda: "c")
        assert handle.config["gcp_service_account_key"] == "rotated"

    @pytest.mark.asyncio
    async def test_the_handle_configuration_cannot_be_changed_by_a_later_reload(self):
        conn = _conn()
        cfg = self._cfg("https://a", "key-a")
        conn._entry = (self._stamped(cfg), ("https://a", _CA_B64))
        conn._cluster_config = cfg
        handle = await conn.acquire(None, core=lambda: "c")
        cfg["gcp_service_account_key"] = "changed"
        conn._cluster_config = self._cfg("https://b", "key-b")
        assert handle.config["gcp_service_account_key"] == "key-a"
        with pytest.raises(TypeError):
            handle.config["gcp_service_account_key"] = "x"  # type: ignore[index]

    @pytest.mark.asyncio
    async def test_a_client_without_its_configuration_for_another_cluster_is_refused(self):
        from app.adapters.kubernetes.connection import ClusterTargetMismatch

        conn = _conn()
        conn._entry = (MagicMock(name="unstamped"), ("https://a", _CA_B64))
        conn._cluster_config = self._cfg("https://b", "key-b")
        with pytest.raises(ClusterTargetMismatch):
            await conn.acquire(None, core=lambda: "c")

    def test_a_built_client_is_stamped_with_the_configuration_it_read(self):
        conn = _conn()
        conn._cluster_config = {"gke_cluster_endpoint": "https://a", "gke_cluster_ca_cert": _CA_B64}
        with patch.object(type(conn._cluster_auth), "bearer_token", return_value="t"):
            client = conn.build_out_of_cluster_client()
        assert dict(client._bioaf_config) == conn._cluster_config


class TestSigningInputs:
    """Review of 4aefd563 (finding 6): a cached client is rebuilt when any input its token was signed with
    changes (EKS region or cluster name, GKE credential source or key), not only the endpoint and CA."""

    def _conn(self, provider):
        conn = _conn()
        conn._cluster_auth_provider = provider
        return conn

    def _rebuilt(self, conn, cfg_before, cfg_after):
        built = []

        def build():
            cfg = conn._cluster_config
            client = MagicMock(name=f"client-{len(built)}")
            client._bioaf_fingerprint = conn._cluster_fingerprint(cfg)
            client._bioaf_config = dict(cfg)
            client._bioaf_signing = conn._signing_inputs(cfg)
            built.append(client)
            return client

        conn._cluster_config = cfg_before
        with (
            patch(_INCLUSTER, side_effect=Exception("not in cluster")),
            patch.object(conn, "build_out_of_cluster_client", side_effect=build),
        ):
            first = conn.client_for_loaded_config()
            conn._cluster_config = cfg_after
            second = conn.client_for_loaded_config()
        return first, second

    @pytest.mark.parametrize("change", [{"aws_region": "eu-west-2"}, {"gke_cluster_name": "other"}])
    def test_an_eks_signing_input_change_rebuilds_the_client(self, change):
        from app.adapters.cluster_auth.aws import EksClusterAuthProvider

        conn = self._conn(EksClusterAuthProvider())
        cfg = {"gke_cluster_endpoint": "https://a", "gke_cluster_ca_cert": _CA_B64, "gke_cluster_name": "c"}
        cfg["aws_region"] = "us-east-1"
        first, second = self._rebuilt(conn, cfg, {**cfg, **change})
        assert first is not second

    @pytest.mark.parametrize(
        "change", [{"gcp_service_account_key": '{"k": 2}'}, {"gcp_credential_source": "vm_default"}]
    )
    def test_a_gke_credential_change_rebuilds_the_client(self, change):
        from app.adapters.cluster_auth.gcp import GkeClusterAuthProvider

        conn = self._conn(GkeClusterAuthProvider())
        cfg = {"gke_cluster_endpoint": "https://a", "gke_cluster_ca_cert": _CA_B64}
        cfg.update(gcp_credential_source="service_account_key", gcp_service_account_key='{"k": 1}')
        first, second = self._rebuilt(conn, cfg, {**cfg, **change})
        assert first is not second

    def test_unchanged_inputs_reuse_the_client(self):
        from app.adapters.cluster_auth.aws import EksClusterAuthProvider

        conn = self._conn(EksClusterAuthProvider())
        cfg = {"gke_cluster_endpoint": "https://a", "gke_cluster_ca_cert": _CA_B64, "gke_cluster_name": "c"}
        first, second = self._rebuilt(conn, cfg, dict(cfg))
        assert first is second

    def test_the_signing_inputs_never_carry_the_key_itself(self):
        from app.adapters.cluster_auth.gcp import GkeClusterAuthProvider

        conn = self._conn(GkeClusterAuthProvider())
        inputs = conn._signing_inputs({"gcp_service_account_key": "SECRET-KEY-MATERIAL"})
        assert "SECRET-KEY-MATERIAL" not in repr(inputs)


# --- Review round 8, finding 1: a rebuilt client establishes its own identity ---------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["gke", "eks"])
@pytest.mark.parametrize("rebuilder", ["same", "other-incluster"])
@pytest.mark.parametrize("via", ["acquire", "async-simple", "loaded-config"])
async def test_a_rebuilt_client_never_inherits_the_previous_clients_identity(monkeypatch, backend, rebuilder, via):
    """A verified client for cluster A; a settings refresh clears the cache; the next build is either A again or an
    in-cluster client for B. Through each rebuild path, an operation bound to A gets A's client or is refused: an
    in-cluster client carries no identity of its own, so it never reports A's."""
    from unittest.mock import AsyncMock, MagicMock

    from kubernetes import client

    from app.adapters.cluster_auth.aws import EksClusterAuthProvider
    from app.adapters.cluster_auth.gcp import GkeClusterAuthProvider
    from app.adapters.compute.kubernetes import KubernetesComputeProvider
    from app.adapters.kubernetes.connection import ClusterTargetMismatch
    from app.platform.platform_config_service import PlatformConfigService
    from app.settings_contract import ComputeMode

    provider = KubernetesComputeProvider(session_factory=MagicMock(), mode=ComputeMode.KUBERNETES)
    provider._gke._cluster_auth_provider = GkeClusterAuthProvider() if backend == "gke" else EksClusterAuthProvider()
    cfg = {"gke_cluster_endpoint": "https://a.invalid", "gke_cluster_ca_cert": "ca-a", "gke_cluster_name": "a"}
    monkeypatch.setattr(PlatformConfigService, "get_many", AsyncMock(return_value=cfg))
    in_cluster = MagicMock(side_effect=RuntimeError("outside"))
    monkeypatch.setattr("app.adapters.kubernetes.connection.config.load_incluster_config", in_cluster)
    monkeypatch.setattr(
        provider._gke,
        "build_out_of_cluster_client",
        lambda: client.ApiClient(client.Configuration(host="https://a.invalid")),
    )
    await provider._ensure_cluster_config_fresh()
    first = await provider._acquire(batch=True)
    assert first.instance and first.batch.api_client.configuration.host == "https://a.invalid"
    await provider._ensure_cluster_config_fresh()
    assert provider._gke.client_instance() is None
    if rebuilder == "other-incluster":
        in_cluster.side_effect = None
        monkeypatch.setattr(
            client.Configuration,
            "get_default_copy",
            staticmethod(lambda: client.Configuration(host="https://b.invalid")),
        )
    if via == "async-simple":
        await provider._gke.get_api_client_async()
    if via == "loaded-config":
        provider._gke.client_for_loaded_config()
    if rebuilder == "same":
        second = await provider._acquire(on=first, core=True)
        assert second.instance == first.instance
        assert second.core.api_client.configuration.host == "https://a.invalid"
    else:
        with pytest.raises(ClusterTargetMismatch):
            await provider._acquire(on=first, core=True)
