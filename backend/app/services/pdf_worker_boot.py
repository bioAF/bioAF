"""Start a PDF worker under its memory limit: ``python -m app.services.pdf_worker_boot LIMIT_BYTES ARGS...``.

Lowers RLIMIT_AS (address space) to LIMIT_BYTES, then replaces itself with ``python ARGS...``; the limit survives
exec. An allocation past the limit then fails inside the worker (MemoryError or a native allocation failure), which
exits non-zero, instead of exhausting the memory the API shares with it. Linux (production) enforces the limit;
where it cannot be lowered (macOS) the worker runs without one and the aggregate budget in pdf_worker still applies.
"""

import os
import resource
import sys

if __name__ == "__main__":
    limit = int(sys.argv[1])
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ValueError, OSError) as exc:
        print(f"pdf worker memory limit not applied: {exc}", file=sys.stderr)
    os.execv(sys.executable, [sys.executable, *sys.argv[2:]])
