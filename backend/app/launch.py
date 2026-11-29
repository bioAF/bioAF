"""The backend image's entrypoint: ``python -m app.launch <command...>`` (plan 05C; replaces entrypoint.sh).

Python, so the serving image needs no shell. For the server (``uvicorn``) it runs the settings check first
(app/cli/check_settings.py: 0 valid, 78 rejected, anything else the check could not run) and stops on either
failure: no server, no database change. Then it replaces itself with the command, so the server is the container's
main process and receives its signals and exit status directly. One-off commands (``docker compose run backend
<cmd>``) run as given, with no check.

Keys and the database are not this process's concern: backend-init (app/maintenance.py) projects the keyring and
runs the schema upgrade before Compose starts the backend, and the application's schema gate serves maintenance
responses until the database is ready.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Callable

EX_CONFIG = 78


def _check_settings() -> int:
    return subprocess.run([sys.executable, "-m", "app.cli.check_settings"], check=False).returncode


def main(
    argv: list[str],
    *,
    check: Callable[[], int] = _check_settings,
    execvp: Callable[[str, list[str]], None] = os.execvp,
) -> int | None:
    if not argv:
        print("usage: python -m app.launch <command> [args...]", file=sys.stderr)
        return 64
    if argv[0] == "uvicorn":
        status = check()
        if status != 0:
            if status == EX_CONFIG:
                print(
                    "FATAL: bioAF settings were rejected (above); the server was not started and the database "
                    "was not changed.",
                    file=sys.stderr,
                )
            else:
                print(
                    "FATAL: bioAF could not check its settings; the server was not started and the database was "
                    "not changed.",
                    file=sys.stderr,
                )
            print(
                "  Correct the setting where this container is configured (docker/.env for the bundled Compose "
                "stack). During ./bioaf update, rerun the update; otherwise recreate the backend container.",
                file=sys.stderr,
            )
            return status if status > 0 else 1
    sys.stdout.flush()
    sys.stderr.flush()
    execvp(argv[0], argv)
    return None


if __name__ == "__main__":
    result = main(sys.argv[1:])
    raise SystemExit(result if result is not None else 0)
