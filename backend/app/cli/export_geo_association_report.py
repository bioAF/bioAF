"""Stream one GEO file association advisory report to stdout: ``python -m app.cli.export_geo_association_report <name>``.

The fixed command ``./bioaf geo-association-report`` runs in a one-off non-root backend container, so the host
operator can save a private report from the advisory report volume (app/services/geo/association_advisory.py).
Only a basename in the advisory's own report format is accepted; the file is opened without following links.
Report content goes to stdout only: never to logs, and there is no HTTP route for it.

Exit status: 0 streamed, 4 no such report in the volume (it may be a historical report in the host's backups/),
64 the name is not a report name, 74 the report could not be read.
"""

from __future__ import annotations

import errno
import os
import re
import sys

from app.services.geo.association_advisory import REPORT_PATTERN

EX_NOT_FOUND = 4
EX_USAGE = 64
EX_IOERR = 74


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not re.fullmatch(REPORT_PATTERN, argv[0]):
        print("usage: export_geo_association_report <bioaf_geo_association_advisory_...jsonl>", file=sys.stderr)
        return EX_USAGE
    from app.config import settings

    path = os.path.join(settings.geo_association_advisory_reports_dir, argv[0])
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        print(f"{argv[0]} is not in the advisory report volume.", file=sys.stderr)
        return EX_NOT_FOUND
    except OSError as exc:
        reason = "it is a link" if exc.errno == errno.ELOOP else type(exc).__name__
        print(f"{argv[0]} could not be read ({reason}).", file=sys.stderr)
        return EX_IOERR
    out = sys.stdout.buffer
    with os.fdopen(fd, "rb") as report:
        while chunk := report.read(1024 * 1024):
            out.write(chunk)
    out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
