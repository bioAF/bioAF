"""Host maintenance admission from the host agent: ``python -m app.cli.host_maintenance <command> <operation>``.

The host maintenance agent (dec-sec step 00) runs this inside the backend container to close admission of
new host-dependent work before a maintenance operation, and to reopen it afterwards. Only the operation
that closed admission may reopen it. The serving process picks the change up within a few seconds (its
watch job) and publishes readiness while admission is closed.

Commands: ``admission-close <operation>``, ``admission-reopen <operation>``, ``evidence <operation>`` (prints
the evidence JSON the host records before maintenance), ``evidence-compare <operation> <recorded-json>``
(collects it again and prints what no longer matches).
Exit status: 0 done; 2 bad arguments; 3 another operation holds admission, or the evidence does not match;
1 the database was unavailable.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys

EX_OK = 0
EX_FAILED = 1
EX_USAGE = 2
EX_HELD = 3
_OPERATION = re.compile(r"[A-Za-z0-9-]{1,64}")


def _session():
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.config import settings

    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    class _Ctx:
        # Adapters read their configuration (a cloud region, for one) through a session factory.
        factory = None

        async def __aenter__(self):
            self.session = factory()
            return self.session

        async def __aexit__(self, *exc):
            await self.session.close()
            await engine.dispose()
            return False

    ctx = _Ctx()
    ctx.factory = factory
    return ctx


async def _evidence(argv: list[str]) -> int:
    from app.services import host_maintenance_evidence as evidence

    if not _OPERATION.fullmatch(argv[1]) or len(argv) != (2 if argv[0] == "evidence" else 3):
        print(
            "Usage: python -m app.cli.host_maintenance evidence <operation> | evidence-compare <operation> <json>",
            file=sys.stderr,
        )
        return EX_USAGE
    recorded = None
    if argv[0] == "evidence-compare":
        try:
            recorded = json.loads(argv[2])
        except ValueError:
            return EX_USAGE
        if not isinstance(recorded, dict):
            return EX_USAGE
    try:
        from app.adapters.registry import initialize_adapters

        ctx = _session()
        async with ctx as session:
            try:
                await initialize_adapters(session, session_factory=getattr(ctx, "factory", None))
            except Exception:  # noqa: BLE001 - storage and Work Node checks then fail and are reported
                await session.rollback()
            current = await evidence.collect(session, operation=argv[1])
    except Exception as exc:  # noqa: BLE001 - one fixed line
        print(f"Host maintenance evidence could not be collected ({type(exc).__name__}).", file=sys.stderr)
        return EX_FAILED
    if recorded is None:
        print(json.dumps(current, sort_keys=True))
        problems = evidence.baseline_problems(current)
        if problems:
            print("Not a usable baseline; these checks failed: " + " ".join(problems), file=sys.stderr)
            return EX_HELD
        return EX_OK
    problems = evidence.compare(recorded, current)
    print(json.dumps({"match": not problems, "mismatches": problems}, sort_keys=True))
    return EX_HELD if problems else EX_OK


async def run(argv: list[str]) -> int:
    from app.services import host_maintenance_admission as admission

    if len(argv) >= 2 and argv[0] in ("evidence", "evidence-compare"):
        return await _evidence(argv)
    if len(argv) != 2 or argv[0] not in ("admission-close", "admission-reopen") or not _OPERATION.fullmatch(argv[1]):
        print("Usage: python -m app.cli.host_maintenance admission-close|admission-reopen <operation>", file=sys.stderr)
        return EX_USAGE
    command, operation = argv
    try:
        async with _session() as session:
            try:
                if command == "admission-close":
                    await admission.close(session, operation)
                else:
                    await admission.reopen(session, operation)
            except admission.OperationMismatch:
                await session.rollback()
                print("Host maintenance admission is held by another operation; nothing was changed.")
                return EX_HELD
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - one fixed line, never a traceback with connection details
        print(f"Host maintenance admission could not be changed ({type(exc).__name__}).", file=sys.stderr)
        return EX_FAILED
    print("Host maintenance admission " + ("closed." if command == "admission-close" else "reopened."))
    return EX_OK


def main() -> int:
    return asyncio.run(run(sys.argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
