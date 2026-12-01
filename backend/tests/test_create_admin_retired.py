"""The password-taking admin commands are retired (nov_sec plan 08C).

``python -m app.cli.create_admin`` and ``python -m app.cli`` used to take the admin password in process arguments,
visible to other accounts on the host. Both now refuse with a fixed message pointing to ``./bioaf setup`` and exit 64
(usage): no argument is parsed or echoed, nothing is read from stdin, and neither settings nor the database is
touched. The ``create_admin_user`` helper stays importable for internal callers.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
PASSWORD = "SENTINEL-argv-password-7f3a9c"
EMAIL = "sentinel-admin@example.invalid"

RUNNER = """
import runpy, sys
class _NoStdin:
    def __getattr__(self, name):
        raise AssertionError("stdin was used")
sys.stdin = _NoStdin()
sys.argv = [{module!r}, *{argv!r}]
code = 0
try:
    runpy.run_module({module!r}, run_name="__main__", alter_sys=True)
except SystemExit as exc:
    code = exc.code
heavy = sorted(m for m in ("app.config", "app.database", "sqlalchemy", "app.models", "app.services.auth_service")
               if m in sys.modules)
print("HEAVY=" + ",".join(heavy))
sys.exit(code)
"""


def _run(module: str, argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", RUNNER.format(module=module, argv=argv)],
        cwd=BACKEND,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(BACKEND), "BIOAF_DATABASE_URL": "postgresql://x@127.0.0.1:9/z"},
        capture_output=True,
        text=True,
        timeout=60,
    )


ARGVS = [
    [],
    ["--email", EMAIL, "--password", PASSWORD, "--org-name", "Acme", "--org-slug", "acme"],
    [f"--password={PASSWORD}"],
    ["--help"],
]


@pytest.mark.parametrize("module", ["app.cli.create_admin", "app.cli"])
@pytest.mark.parametrize("argv", ARGVS, ids=["none", "full", "equals", "help"])
def test_both_entrypoints_refuse_without_echo_stdin_settings_or_database(module, argv):
    done = _run(module, argv)
    assert done.returncode == 64, done.stdout + done.stderr
    assert "./bioaf setup" in done.stderr and "retired" in done.stderr
    assert PASSWORD not in done.stdout + done.stderr
    assert EMAIL not in done.stdout + done.stderr
    assert "stdin was used" not in done.stderr and "Traceback" not in done.stderr
    assert done.stdout.strip().endswith("HEAVY=")


def test_the_module_no_longer_documents_an_argv_password():
    import app.cli.create_admin as module

    assert "--password" not in (module.__doc__ or "")
    assert "SecurePass" not in Path(module.__file__).read_text()


def test_the_helper_stays_importable_for_internal_callers():
    from app.cli.create_admin import create_admin_user

    assert callable(create_admin_user)
