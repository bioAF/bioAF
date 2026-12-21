"""Record cluster identity for notebook sessions and headless runs made before it was recorded (upgrade step).

    python -m app.cli.bind_notebook_identity                                 # report only
    python -m app.cli.bind_notebook_identity --confirm-cluster-not-replaced  # record it

Run once after upgrading, before anything else acts on older sessions. Records from before this release
carry no cluster instance and no Pod or Service UIDs, and nothing recorded can prove which cluster's
objects are theirs; bioAF does not act on them until this step records it. Confirm only if the cluster
was not replaced (destroyed and recreated under the same name) since those sessions started: each
record's instance and the UIDs of the objects under its names that carry its identity are then recorded.
Something under its names that is not its own, or an unreadable cluster, records nothing; those records
stay blocked for an operator (docs/operations/notebook-sessions.md).

Exit status: 0 every record was bound (or none needed it), 3 some records were not bound (or report
only), 1 the step could not run.
"""

from __future__ import annotations

import argparse
import asyncio
import sys


async def run(apply: bool) -> int:
    from app.adapters.registry import get_notebook_adapter, initialize_adapters
    from app.database import async_session_factory
    from app.services.notebook_lifecycle import bind_records_at_upgrade

    async with async_session_factory() as session:
        await initialize_adapters(session, session_factory=async_session_factory)
        findings = await bind_records_at_upgrade(session, get_notebook_adapter(), apply=apply)
    unbound = 0
    for f in findings:
        if f.state not in ("bound", "nothing"):
            unbound += 1
        action = ("recorded" if apply else "would be recorded") if f.state in ("bound", "nothing") else "NOT bound"
        detail = f": {f.detail}" if f.detail else ""
        print(f"{f.session_type} session {f.session_id}: {f.state} ({action}){detail}")
    if not findings:
        print("No older notebook records need identity.")
        return 0
    if not apply:
        print("Nothing was written. Rerun with --confirm-cluster-not-replaced to record it.")
        return 3
    return 3 if unbound else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--confirm-cluster-not-replaced",
        action="store_true",
        help="record identity (only if the cluster was not replaced since these sessions started)",
    )
    args = parser.parse_args(argv)
    try:
        return asyncio.run(run(args.confirm_cluster_not_replaced))
    except Exception as exc:
        print(f"The notebook identity step could not run ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
