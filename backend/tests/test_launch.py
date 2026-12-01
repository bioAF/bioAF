"""The serving launcher (app/launch.py) that replaces backend/entrypoint.sh (plan 05C).

A Python entrypoint so the image needs no shell. For the server it checks settings first (exit 0 valid, 78 rejected,
anything else: the check could not run), then replaces itself with the server so signals and the exit status are
the server's own. It no longer bootstraps keys or upgrades the database: backend-init owns both, and the
application's schema gate serves maintenance responses until the schema is ready. One-off commands run as given.
"""

from __future__ import annotations

import os
import secrets
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app import launch

BACKEND = Path(__file__).resolve().parents[1]


def test_a_server_start_checks_settings_then_execs_the_server():
    calls: list[object] = []

    def check() -> int:
        calls.append("check")
        return 0

    rc = launch.main(
        ["uvicorn", "app.main:app"],
        check=check,
        execvp=lambda f, a: calls.append(("exec", f, a)),
    )
    assert rc is None
    assert calls == ["check", ("exec", "uvicorn", ["uvicorn", "app.main:app"])]


def test_rejected_settings_stop_before_the_server(capsys):
    calls = []
    rc = launch.main(["uvicorn", "app.main:app"], check=lambda: 78, execvp=lambda f, a: calls.append(f))
    assert rc == 78 and calls == []
    err = capsys.readouterr().err
    assert "settings were rejected" in err and "maintenance" not in err and "./bioaf migrate" not in err


def test_a_check_that_cannot_run_also_stops_without_claiming_invalid_settings(capsys):
    calls = []
    rc = launch.main(["uvicorn", "app.main:app"], check=lambda: 1, execvp=lambda f, a: calls.append(f))
    assert rc == 1 and calls == []
    err = capsys.readouterr().err
    assert "could not check its settings" in err and "rejected" not in err


def test_one_off_commands_run_without_the_check():
    calls = []
    launch.main(
        ["python", "-m", "app.cli.export_openapi", "--check"],
        check=lambda: pytest.fail("checked"),
        execvp=lambda f, a: calls.append((f, a)),
    )
    assert calls == [("python", ["python", "-m", "app.cli.export_openapi", "--check"])]


def test_the_launcher_never_upgrades_the_database_or_writes_keys():
    source = Path(launch.__file__).read_text()
    assert "schema_upgrade" not in source and "/host/.env" not in source


def _fake_server(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    server = bin_dir / "uvicorn"
    server.write_text(
        textwrap.dedent(f"""\
        #!{sys.executable}
        import os, signal, sys, time
        open(os.environ["MARK"], "w").write(str(os.getpid()))
        signal.signal(signal.SIGTERM, lambda *a: sys.exit(42))
        time.sleep(30)
        """)
    )
    server.chmod(server.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def test_the_server_replaces_the_launcher_so_signals_and_exit_status_are_its_own(tmp_path):
    bin_dir = _fake_server(tmp_path)
    mark = tmp_path / "pid"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "MARK": str(mark),
        "PYTHONPATH": str(BACKEND),
        "BIOAF_COMPUTE_MODE": "local",
        # Generated: strict credential admission refuses the suite's shared, published test keys (nov_sec plan 08).
        "BIOAF_JWT_SECRET_KEY": secrets.token_hex(32),
        "BIOAF_ENCRYPTION_KEYS": Fernet.generate_key().decode(),
    }
    proc = subprocess.Popen([sys.executable, "-m", "app.launch", "uvicorn", "app.main:app"], env=env, cwd=tmp_path)
    for _ in range(200):
        if mark.exists() and mark.read_text():
            break
        subprocess.run(["sleep", "0.05"])
    assert int(mark.read_text()) == proc.pid  # exec: the same process, no wrapper in between
    proc.terminate()
    assert proc.wait(10) == 42


def test_rejected_settings_exit_78_end_to_end(tmp_path):
    bin_dir = _fake_server(tmp_path)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "MARK": str(tmp_path / "pid"),
        "PYTHONPATH": str(BACKEND),
        "BIOAF_COMPUTE_MODE": "bogus",
    }
    done = subprocess.run(
        [sys.executable, "-m", "app.launch", "uvicorn", "app.main:app"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 78
    assert not (tmp_path / "pid").exists()
