"""backend-init: the one bounded, root-run maintenance phase (plan 05C). ``python -m app.maintenance <operation>``.

Operations, and nothing else (no arbitrary Python, shell command, database URL or extra argument):

- ``bootstrap``: default Compose startup. Prepare, then run the schema upgrade lifecycle to head. A schema failure
  that the lifecycle durably recorded for this target exits 0, so the backend starts and serves its maintenance
  page with the recorded reason; Compose's ``service_completed_successfully`` means "safely prepared and the schema
  outcome recorded", not "upgraded".
- ``prepare``: keys, settings and mounts only. Never touches the schema or re-encrypts rows.
- ``schema-upgrade``: prepare, then upgrade to head; a failure exits 1 (host setup/migrate/update/reset callers).
- ``schema-downgrade <revision>``: prepare, then downgrade to an explicit revision resolved by Alembic.
- ``recovery-prepare``: offline keyring recovery only (``./bioaf recover-encryption-keys``, services stopped).
  Refresh the projection, then run the recovery settings check (published readers allowed under an unpublished
  primary). No mounts, no schema work. Every other operation applies strict credential admission.
- ``recovery-project``: keyring recovery's first step, before anything changes. Project docker/.env's existing ring
  as it is (structural checks only, never generating a key) so recovery's read-only checks can load settings on an
  installation that never had a projection. No settings check, no mounts, no schema work.

Preparation, in order: read docker/.env's keyring afresh and refresh the read-only projection
(app/platform/keyring_file.py); check the settings the serving processes will load, through that projection; then
prepare the declared mounts (app/maintenance_mounts.py). Schema work runs the existing lifecycle owner
(app.schema_upgrade through Alembic's env.py: database lock, verified recovery backup, status record) as a child
process with argument arrays. Exit codes are listed in :data:`EXIT_CODES`.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from app.maintenance_mounts import MountUnsafe, ToolMissing
from app.platform import keyring_file

EX_OK, EX_SCHEMA_FAILED, EX_USAGE, EX_SOFTWARE, EX_CANTCREAT, EX_CONFIG = 0, 1, 64, 70, 73, 78
EXIT_CODES = {
    EX_USAGE: "unsupported operation, extra argument or invalid downgrade target",
    EX_CONFIG: "settings or key configuration rejected",
    EX_CANTCREAT: "unsafe or unwritable mounts, unsupported ACLs or failed key persistence",
    EX_SOFTWARE: "a check could not run, ACL tools are missing, or no reliable schema outcome was recorded",
    EX_SCHEMA_FAILED: "the requested schema operation failed (recorded)",
}
OPERATIONS = ("bootstrap", "prepare", "schema-upgrade", "schema-downgrade", "recovery-prepare", "recovery-project")
REVISION_TOKEN = re.compile(r"[A-Za-z0-9_]{1,64}")

APP = Path(__file__).resolve().parent.parent
ALEMBIC_INI = APP / "alembic" / "alembic.ini"
# Fixed by backend-init's Compose definition (docker/docker-compose.yml).
HOST_ENV = Path(os.environ.get("BIOAF_INIT_HOST_ENV", "/host/.env"))
KEYRING_STATE = Path(os.environ.get("BIOAF_INIT_KEYRING_STATE", "/host/keyring-state"))
KEYS_DIR = Path(os.environ.get("BIOAF_INIT_KEYS_DIR", "/run/bioaf/keys"))
CERTS_DIR = os.environ.get("BIOAF_INIT_CERTS_DIR", "/etc/nginx/certs")
# The first revision whose data is encrypted: a database before it predates encryption keys.
ENCRYPTION_REVISION = "076"


class EvidenceUnavailable(Exception):
    """The database evidence for a missing keyring could not be read (exit 70)."""


class Steps(Protocol):
    def keys(self) -> None: ...
    def project_keys(self) -> None: ...
    def check_settings(self) -> int: ...
    def check_recovery_settings(self) -> int: ...
    def mounts(self) -> None: ...
    def schema(self, operation: str, target: str) -> int: ...
    def read_record(self) -> dict: ...
    def code_head(self) -> str: ...
    def resolve(self, revision: str) -> str | None: ...


def child_environment() -> dict[str, str]:
    """Children read the projected keyring only; an inherited raw keyring never reaches them."""
    env = {k: v for k, v in os.environ.items() if k.upper() != "BIOAF_ENCRYPTION_KEYS"}
    env["BIOAF_ENCRYPTION_KEYS_FILE"] = str(KEYS_DIR / keyring_file.PROJECTION_NAME)
    return env


def _libpq_url(url: str) -> str:
    return re.sub(r"^postgresql\+[a-z0-9]+://", "postgresql://", url)


class SystemSteps:
    """The real steps, as run inside backend-init."""

    def resolve(self, revision: str) -> str | None:
        if revision == "base":
            return "base"
        if not REVISION_TOKEN.fullmatch(revision) or revision in ("head", "heads"):
            return None
        from alembic.script import ScriptDirectory
        from alembic.util import CommandError

        script = ScriptDirectory(str(APP / "alembic"))
        try:
            found = script.get_revision(revision)
        except CommandError:
            return None
        return found.revision if found is not None else None

    def _generation_evidence(self) -> bool:
        """True only for an empty database (fresh) or one before the encryption revision (verified legacy)."""
        url = os.environ.get("BIOAF_DATABASE_URL", "")
        if not url:
            raise EvidenceUnavailable("BIOAF_DATABASE_URL is not set")

        async def probe() -> tuple[bool, str | None, int]:
            import asyncpg

            conn = await asyncpg.connect(_libpq_url(url), timeout=30)
            try:
                has_version = await conn.fetchval("SELECT to_regclass('public.alembic_version') IS NOT NULL")
                revision = await conn.fetchval("SELECT version_num FROM alembic_version") if has_version else None
                tables = await conn.fetchval(
                    "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                )
                return has_version, revision, tables
            finally:
                await conn.close()

        try:
            has_version, revision, tables = asyncio.run(probe())
        except Exception as exc:
            raise EvidenceUnavailable(f"the database could not be read ({type(exc).__name__})") from None
        if not has_version:
            return tables == 0
        if revision is None:
            return tables == 0
        from alembic.script import ScriptDirectory

        script = ScriptDirectory(str(APP / "alembic"))
        lineage = {r.revision for r in script.iterate_revisions(revision, "base")}
        return ENCRYPTION_REVISION not in lineage

    def keys(self) -> None:
        from app import maintenance_mounts as mm

        # docker/.env holds the keyring: private before any key work, so no later failure leaves it readable.
        mm.make_private_file(str(HOST_ENV))
        keyring_file.prepare(HOST_ENV, KEYS_DIR, may_generate=self._generation_evidence, state_dir=KEYRING_STATE)

    def project_keys(self) -> None:
        """Project docker/.env's existing ring as it is (structural checks only), never generating one."""
        from app import maintenance_mounts as mm

        mm.make_private_file(str(HOST_ENV))
        keyring_file.prepare(HOST_ENV, KEYS_DIR, may_generate=lambda: False, state_dir=KEYRING_STATE)

    def check_settings(self) -> int:
        done = subprocess.run([sys.executable, "-m", "app.cli.check_settings"], env=child_environment(), cwd=APP)
        return done.returncode

    def check_recovery_settings(self) -> int:
        done = subprocess.run(
            [sys.executable, "-m", "app.cli.check_settings", "--recovery"], env=child_environment(), cwd=APP
        )
        return done.returncode

    def mounts(self) -> None:
        from app import maintenance_mounts as mm

        os.environ.update(child_environment())
        os.environ.pop("BIOAF_ENCRYPTION_KEYS", None)
        from app.config import settings

        operator = mm.owner_of_file(str(HOST_ENV))
        mm.make_private_file(str(HOST_ENV))
        mm.prepare_shared(
            [
                mm.Shared(settings.update_requests_dir),
                mm.Shared(settings.update_status_dir, others_traverse=True),
                mm.Shared(settings.tls_upload_dir),
            ],
            operator_uid=operator[0],
            tools=mm.SystemAclTools(),
            probe=mm.system_probe,
        )
        mm.check_readable(settings.tls_report_dir, probe=mm.system_probe)
        mm.check_certificates(CERTS_DIR, probe=mm.system_probe)
        mm.prepare_private_volume(settings.geo_association_advisory_reports_dir)
        mm.prepare_operator_dir(settings.upgrade_backups_dir, operator)

    def schema(self, operation: str, target: str) -> int:
        if operation == "upgrade":
            argv = [sys.executable, "-m", "app.schema_upgrade", "run"]
        else:
            argv = [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), "downgrade", target]
        return subprocess.run(argv, env=child_environment(), cwd=APP).returncode

    def read_record(self) -> dict:
        os.environ.update(child_environment())
        from app import schema_upgrade

        return schema_upgrade.read_status()

    def code_head(self) -> str:
        from app import schema_upgrade

        return schema_upgrade.code_head()


def _settled(record: dict, target: str, started: str, status: str) -> bool:
    return (
        record.get("status") == status
        and record.get("target_revision") == target
        and str(record.get("started_at", "")) >= started
    )


def main(argv: list[str], *, steps: Steps | None = None) -> int:
    steps = steps or SystemSteps()
    if not argv or argv[0] not in OPERATIONS:
        print(f"usage: python -m app.maintenance {{{'|'.join(OPERATIONS)}}}", file=sys.stderr)
        return EX_USAGE
    operation, rest = argv[0], argv[1:]
    target = "head"
    if operation == "schema-downgrade":
        resolved = steps.resolve(rest[0]) if len(rest) == 1 else None
        if resolved is None:
            print("schema-downgrade needs exactly one explicit revision Alembic can resolve", file=sys.stderr)
            return EX_USAGE
        target = resolved
    elif rest:
        print(f"{operation} takes no arguments", file=sys.stderr)
        return EX_USAGE

    started = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        if operation == "recovery-project":
            # Keyring recovery's first step, before anything changes: older installations may have valid keys in
            # docker/.env but no projection, and the read-only checks that follow (Work Node readiness) load settings
            # from it. The ring is projected as it is, published entries included; nothing is admitted or generated.
            steps.project_keys()
            print("backend-init: keyring projected for recovery's checks; nothing else was done.")
            return EX_OK
        steps.keys()
    except keyring_file.KeyringError as exc:
        print(f"backend-init: {exc}", file=sys.stderr)
        return exc.exit_code
    except EvidenceUnavailable as exc:
        print(f"backend-init: the keyring could not be prepared: {exc}", file=sys.stderr)
        return EX_SOFTWARE
    except MountUnsafe as exc:
        print(f"backend-init: {exc}", file=sys.stderr)
        return EX_CANTCREAT

    if operation == "recovery-prepare":
        rc = steps.check_recovery_settings()
        if rc == EX_CONFIG:
            print("backend-init: the keyring was refused for recovery (above); nothing else was done.", file=sys.stderr)
            return EX_CONFIG
        if rc != 0:
            print("backend-init: the recovery settings check could not run; nothing else was done.", file=sys.stderr)
            return EX_SOFTWARE
        print("backend-init: keyring projected for recovery; no service was started and the schema was not touched.")
        return EX_OK

    rc = steps.check_settings()
    if rc == EX_CONFIG:
        print("backend-init: settings were rejected (above); nothing was prepared or upgraded.", file=sys.stderr)
        return EX_CONFIG
    if rc != 0:
        print("backend-init: the settings check could not run; nothing was prepared or upgraded.", file=sys.stderr)
        return EX_SOFTWARE

    try:
        steps.mounts()
    except MountUnsafe as exc:
        print(f"backend-init: {exc}", file=sys.stderr)
        return EX_CANTCREAT
    except ToolMissing as exc:
        print(f"backend-init: {exc}", file=sys.stderr)
        return EX_SOFTWARE
    except OSError as exc:
        print(f"backend-init: a mount could not be prepared ({type(exc).__name__})", file=sys.stderr)
        return EX_CANTCREAT

    if operation == "prepare":
        print("backend-init: prepared (keys, settings, mounts); the schema was not touched.")
        return EX_OK

    if operation == "schema-downgrade":
        kind = "downgrade"
    else:
        kind, target = "upgrade", "head"
    rc = steps.schema(kind, target)
    record_target = steps.code_head() if target == "head" else target
    record = steps.read_record()
    if rc == 0 and _settled(record, record_target, "", "completed"):
        return EX_OK
    if rc != 0 and _settled(record, record_target, started, "failed"):
        if operation == "bootstrap":
            print(
                "backend-init: the database upgrade did not complete; the backend will serve maintenance responses "
                "with the recorded reason. Fix the cause, then run ./bioaf migrate.",
                file=sys.stderr,
            )
            return EX_OK
        return EX_SCHEMA_FAILED
    print("backend-init: no reliable schema outcome was recorded; the backend stays stopped.", file=sys.stderr)
    return EX_SOFTWARE


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
