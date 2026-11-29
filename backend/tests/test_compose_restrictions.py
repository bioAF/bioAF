"""Per-service runtime restrictions in the production Compose file (plan 05F).

Every service gets no-new-privileges and drops all capabilities, adding back only what that service is known to
need: none for the non-root backend, gateway and frontend; the root maintenance phase keeps the few it uses to
prepare ownership and ACLs and to probe access as other users; PostgreSQL and nginx keep their entrypoints' user
switch (and nginx its low ports). Read-only root filesystems apply only where every write has a declared place:
the notebook gateway (writes nothing) and the frontend (its Next.js cache). The backend keeps a writable root for
its Terraform, export and backup scratch, which can outgrow memory.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SERVICES = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())["services"]

EXPECTED_CAPS = {
    "db": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"},
    "backend-init": {"CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER", "SETGID", "SETUID"},
    "backend": set(),
    "notebook-gateway": set(),
    "frontend": set(),
    "nginx": {"CHOWN", "DAC_OVERRIDE", "NET_BIND_SERVICE", "SETGID", "SETUID"},
}


def test_every_service_is_covered():
    assert set(SERVICES) == set(EXPECTED_CAPS)


@pytest.mark.parametrize("name", sorted(EXPECTED_CAPS))
def test_each_service_drops_all_capabilities_and_adds_back_only_its_own(name):
    service = SERVICES[name]
    assert "no-new-privileges:true" in service.get("security_opt", [])
    assert service.get("cap_drop") == ["ALL"]
    assert set(service.get("cap_add", [])) == EXPECTED_CAPS[name]
    assert not service.get("privileged")


def test_read_only_roots_only_where_every_write_has_a_place():
    assert SERVICES["notebook-gateway"]["read_only"] is True
    assert SERVICES["frontend"]["read_only"] is True
    frontend_tmpfs = " ".join(SERVICES["frontend"]["tmpfs"])
    assert "/app/.next/cache" in frontend_tmpfs and "uid=65532" in frontend_tmpfs and "/tmp" in frontend_tmpfs
    assert "/tmp" in " ".join(SERVICES["notebook-gateway"]["tmpfs"])
    for name in ("backend", "backend-init", "db", "nginx"):
        assert not SERVICES[name].get("read_only"), name


def test_restrictions_keep_the_backend_stop_grace():
    assert SERVICES["backend"]["stop_grace_period"] == "60s"
