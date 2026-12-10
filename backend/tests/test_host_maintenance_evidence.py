"""Host maintenance evidence (dec-sec step 00).

Before maintenance stops bioAF, the host records evidence of what bioAF serves; after an upgrade stage or a
restore it records the same evidence again, and admission reopens only if they match. A healthy service
alone does not show it is serving the original data. Evidence: row counts and checksums of the lab's core
records, that stored encrypted values still decrypt with the keyring, that object storage can be written,
read and deleted, and that the Work Node provider's inventory answers.
"""

import json

import pytest
from sqlalchemy import text

from app.services import host_maintenance_evidence as evidence

pytestmark = pytest.mark.asyncio


class Storage:
    def __init__(self, fail=False):
        self.objects, self.fail = {}, fail

    async def resolve_uri(self, store, key):
        return f"gs://system/{key}"

    async def write_bytes(self, uri, data, **kw):
        if self.fail:
            raise PermissionError("denied")
        self.objects[uri] = data

    async def read_bytes(self, uri):
        return self.objects[uri]

    async def delete(self, uri):
        self.objects.pop(uri, None)


async def _inventory():
    return []


async def _unreachable():
    from app.platform.work_node_inventory import InventoryUnavailable

    raise InventoryUnavailable("ConnectionError")


async def test_record_fingerprints_change_when_a_core_record_changes(session, admin_user):
    first = await evidence.tables(session)
    assert first["organizations"]["count"] >= 1
    assert first == await evidence.tables(session)
    await session.execute(text("UPDATE organizations SET name = name || ' renamed'"))
    changed = await evidence.tables(session)
    assert changed["organizations"]["count"] == first["organizations"]["count"]
    assert changed["organizations"]["checksum"] != first["organizations"]["checksum"]


async def test_stored_encrypted_values_must_decrypt(session, admin_user):
    from app.platform.platform_config_service import PlatformConfigService

    assert await evidence.keyring(session) in ("none_stored", "ok")
    await PlatformConfigService.set(session, "gcp_service_account_key", '{"type": "service_account"}')
    assert await evidence.keyring(session) == "ok"
    await session.execute(
        text("UPDATE platform_config SET value = 'gAAAAABnot-a-token' WHERE key = 'gcp_service_account_key'")
    )
    assert await evidence.keyring(session) == "failed"


async def test_storage_is_probed_by_writing_reading_and_deleting_one_object():
    storage = Storage()
    assert await evidence.storage(lambda: storage, operation="op-1") == "ok"
    assert storage.objects == {}
    assert await evidence.storage(lambda: Storage(fail=True), operation="op-1") == "failed"


async def test_work_node_reachability_is_the_providers_inventory():
    assert await evidence.work_nodes(_inventory) == "ok"
    assert await evidence.work_nodes(_unreachable) == "failed"


async def test_evidence_after_must_match_evidence_before():
    before = {
        "tables": {"samples": {"count": 3, "checksum": "a"}},
        "keyring": "ok",
        "storage": "ok",
        "work_nodes": "ok",
    }
    assert evidence.compare(before, json.loads(json.dumps(before))) == []
    after = dict(before, tables={"samples": {"count": 2, "checksum": "b"}}, keyring="failed", storage="failed")
    assert evidence.compare(before, after) == ["tables:samples", "keyring", "storage"]
    # Something that could not be checked here (simulated compute) is not required after; a failure always is.
    assert evidence.compare(dict(before, work_nodes="unavailable"), dict(before, work_nodes="unavailable")) == []
    assert evidence.compare(dict(before, work_nodes="unavailable"), dict(before, work_nodes="failed")) == ["work_nodes"]


async def test_the_cli_prints_evidence_and_compares_it(session, admin_user, monkeypatch, capsys):
    from app.cli import host_maintenance as cli

    monkeypatch.setattr(evidence, "default_storage", lambda: Storage())
    monkeypatch.setattr(evidence, "default_inventory", _inventory)

    class _Ctx:  # the CLI's own session, on the test database (as in test_host_maintenance_cli)
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "_session", lambda: _Ctx())
    assert await cli.run(["evidence", "op-1"]) == cli.EX_OK
    recorded = json.loads(capsys.readouterr().out)
    assert set(recorded) == {"tables", "keyring", "storage", "work_nodes"}
    assert await cli.run(["evidence-compare", "op-1", json.dumps(recorded)]) == cli.EX_OK
    capsys.readouterr()
    changed = dict(recorded, keyring="failed" if recorded["keyring"] == "ok" else "ok")
    changed["tables"] = {**recorded["tables"], "organizations": {"count": 0, "checksum": "x"}}
    assert await cli.run(["evidence-compare", "op-1", json.dumps(changed)]) == cli.EX_HELD
    assert "tables:organizations" in capsys.readouterr().out


async def test_a_failed_check_is_never_an_acceptable_baseline_or_result():
    healthy = {"tables": {}, "keyring": "ok", "storage": "ok", "work_nodes": "ok"}
    for item in ("keyring", "storage", "work_nodes"):
        broken = dict(healthy, **{item: "failed"})
        assert item in evidence.compare(broken, broken)
        assert item in evidence.compare(healthy, broken)
        assert evidence.baseline_problems(broken) == [item]
    assert evidence.baseline_problems(healthy) == []
    assert evidence.baseline_problems(dict(healthy, keyring="none_stored", work_nodes="unavailable")) == []


async def test_the_cli_refuses_a_baseline_with_a_failed_check(session, admin_user, monkeypatch, capsys):
    from app.cli import host_maintenance as cli

    from app.platform.platform_config_service import PlatformConfigService

    monkeypatch.setattr(evidence, "default_storage", lambda: Storage(fail=True))
    monkeypatch.setattr(evidence, "default_inventory", _inventory)
    await PlatformConfigService.set(session, "storage_deployed", "true")

    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "_session", lambda: _Ctx())
    assert await cli.run(["evidence", "op-1"]) == cli.EX_HELD
    assert "storage" in capsys.readouterr().out


async def test_what_is_not_deployed_yet_is_unavailable_not_failed(session, admin_user, monkeypatch):
    """An Installation that has not deployed storage or compute can still be maintained."""
    from app.platform.platform_config_service import PlatformConfigService

    monkeypatch.setattr(evidence, "default_storage", lambda: Storage(fail=True))
    monkeypatch.setattr(evidence, "default_inventory", _unreachable)
    monkeypatch.setattr(evidence, "_simulated", lambda: False)
    collected = await evidence.collect(session, operation="op-1")
    assert (collected["storage"], collected["work_nodes"]) == ("unavailable", "unavailable")
    assert evidence.baseline_problems(collected) == []
    await PlatformConfigService.set(session, "storage_deployed", "true")
    await PlatformConfigService.set(session, "compute_deployed", "true")
    collected = await evidence.collect(session, operation="op-1")
    assert (collected["storage"], collected["work_nodes"]) == ("failed", "failed")


async def test_the_cli_initializes_adapters_with_a_session_factory(session, admin_user, monkeypatch, capsys):
    """Found live on AWS: without a factory the EC2 Work Node adapter cannot read its region."""
    from app.adapters import registry
    from app.cli import host_maintenance as cli

    seen = {}

    async def initialize(s, session_factory=None):
        seen["factory"] = session_factory

    monkeypatch.setattr(registry, "initialize_adapters", initialize)
    monkeypatch.setattr(evidence, "default_storage", lambda: Storage())
    monkeypatch.setattr(evidence, "default_inventory", _inventory)
    marker = object()

    class _Ctx:
        factory = marker

        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "_session", lambda: _Ctx())
    await cli.run(["evidence", "op-1"])
    assert seen["factory"] is marker
