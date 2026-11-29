"""Post-startup advisory: which GEO downloads legacy unlinked files will block.

An owned background task of the started backend (app/main.py), never part of the upgrade lifecycle, so it
cannot delay the entrypoint or the API. It waits a short delay after startup, then runs once per schema
revision and policy revision; a failed or interrupted run is retried on the next start, a completed one
is not repeated. It never fails anything else: a timeout, query error or report-write failure only marks
this advisory, and runtime GEO readiness and download recompute findings regardless.

Same detector as readiness and download (app/services/geo/file_associations.py), over every Organization's
export candidates (the Organization's files under ``/experiments/{id}/``, not ``files.experiment_id``),
under both QC filters. Prefix matches are diagnostic only; nothing is written to the database.

Bounds:
- time: one deadline (``geo_association_advisory_timeout_seconds``) for the whole scan and report, and the
  same value as a per-statement ``statement_timeout`` in a read-only transaction;
- memory: one Experiment's Samples and one chunk of its unlinked files at a time; findings stream to
  the report;
- the event loop: matching and report writes run in a worker thread in bounded chunks, with the
  deadline checked between files, so a large installation never stalls the serving API.

Outputs:
- bounded counts in the upgrade record (``geo_association_advisory``), written only beside the completed
  upgrade to this code's head (app.schema_upgrade.update_advisory): no filenames, URIs or metadata;
- the detail as JSON Lines in a private report (0600) in the advisory report volume
  (``geo_association_advisory_reports_dir``), created exclusively without following links. It is never served
  and never written beside the recovery backups; the host operator exports it with
  ``./bioaf geo-association-report``. Reports from before this volume existed stay in the host's ``backups/``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.services.geo.file_associations import (
    POLICY_REVISION,
    RAW_FILE_TYPES,
    detect_findings,
    pair_fingerprint,
)
from app.services.geo.qc_filter import GeoQcFilter

logger = logging.getLogger("bioaf.geo.association_advisory")

RECORD_KEY = "geo_association_advisory"

# Unlinked candidates joined to their Experiment exactly as the export selects them
# (file_associations.candidate_filter: Organization, storage URI, live and not storage-deleted).
_CANDIDATES = (
    "FROM experiments e JOIN files f ON f.organization_id = e.organization_id "
    "AND strpos(f.storage_uri, '/experiments/' || e.id || '/') > 0 "
    "AND f.deleted_at IS NULL AND NOT f.storage_deleted "
    "WHERE NOT EXISTS (SELECT 1 FROM sample_files sf WHERE sf.file_id = f.id)"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_current(advisory: dict | None, revision: str) -> bool:
    """A completed scan for this schema revision and policy needs no retry."""
    return bool(
        advisory
        and advisory.get("status") == "completed"
        and advisory.get("policy_revision") == POLICY_REVISION
        and advisory.get("revision") == revision
    )


def _empty_counts() -> dict[str, dict[str, int]]:
    return {
        f.value: {"experiments": 0, "files": 0, "sample_pairs": 0, "raw_files": 0, "processed_files": 0}
        for f in GeoQcFilter
    }


# Matching work per thread call, in file x Sample comparisons: small enough that one call ends well
# within a deadline check interval.
_CHUNK_COMPARISONS = 200_000
_MAX_CHUNK_FILES = 1000


def _check(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise TimeoutError("GEO association advisory deadline passed")


def _match_chunk(
    org_id: int,
    exp_id: int,
    files: list[Any],
    selections: dict[GeoQcFilter, list[Any]],
    acks: dict[tuple[int, int], str],
    counts: dict,
    seen: dict[GeoQcFilter, bool],
    report: IO[str],
    deadline: float,
) -> None:
    """Match one chunk of files and write its findings. Runs in a worker thread, never on the event loop."""
    for qc_filter, selected in selections.items():
        tally = counts[qc_filter.value]
        for f in files:
            _check(deadline)
            for _, matched in detect_findings([f], selected):
                pending = [s for s in matched if acks.get((f.id, s.id)) != pair_fingerprint(f, set(), s)]
                if not pending:
                    continue
                kind = "raw" if f.file_type in RAW_FILE_TYPES else "processed"
                line = {
                    "organization_id": org_id,
                    "experiment_id": exp_id,
                    "qc_status_filter": qc_filter.value,
                    "file_id": f.id,
                    "filename": f.filename,
                    "file_kind": kind,
                    "samples": [
                        {"sample_id": s.id, "external_id": s.external_id, "qc_status": s.qc_status} for s in pending
                    ],
                }
                report.write(json.dumps(line) + "\n")
                tally["files"] += 1
                tally["sample_pairs"] += len(pending)
                tally[f"{kind}_files"] += 1
                if not seen[qc_filter]:
                    seen[qc_filter] = True
                    tally["experiments"] += 1


async def _scan_experiment(
    conn: AsyncConnection, org_id: int, exp_id: int, counts: dict, report: IO[str], deadline: float
) -> int:
    """One Experiment's unresolved findings, streamed to ``report``; returns its unlinked candidate count.

    Holds one Experiment's Samples and one chunk of its unlinked files at a time. Matching and report
    writes run in a worker thread in bounded chunks, so the event loop keeps serving requests, and the
    deadline is checked between every file.
    """
    samples = [
        SimpleNamespace(**row._mapping)
        for row in await conn.execute(
            text("SELECT id, experiment_id, external_id, qc_status FROM samples WHERE experiment_id = :e ORDER BY id"),
            {"e": exp_id},
        )
    ]
    acks = {
        (row.file_id, row.sample_id): row.fingerprint
        for row in await conn.execute(
            text(
                "SELECT file_id, sample_id, fingerprint FROM geo_file_association_acknowledgments "
                "WHERE experiment_id = :e AND policy_revision = :rev"
            ),
            {"e": exp_id, "rev": POLICY_REVISION},
        )
    }
    selections = {f: [s for s in samples if f is GeoQcFilter.INCLUDE_ALL or s.qc_status != "fail"] for f in GeoQcFilter}
    seen = {f: False for f in GeoQcFilter}
    chunk = max(1, min(_MAX_CHUNK_FILES, _CHUNK_COMPARISONS // max(1, len(samples))))
    unlinked = 0
    stream = await conn.stream(
        text(f"SELECT f.id, f.filename, f.storage_uri, f.file_type {_CANDIDATES} AND e.id = :e ORDER BY f.id"),
        {"e": exp_id},
    )
    async for rows in stream.partitions(chunk):
        _check(deadline)
        files = [SimpleNamespace(**row._mapping) for row in rows]
        unlinked += len(files)
        await asyncio.to_thread(_match_chunk, org_id, exp_id, files, selections, acks, counts, seen, report, deadline)
    return unlinked


def _sync_report(report: IO[str]) -> None:
    report.flush()
    os.fsync(report.fileno())


# Where new reports are written, recorded beside the report name so the CLI and docs can tell them from the
# historical reports still under the host's backups/.
REPORT_STORE = "advisory-reports"
REPORT_PATTERN = r"bioaf_geo_association_advisory_[0-9A-Za-z]+_[0-9]{8}T[0-9]{6}Z(?:_[0-9]+)?\.jsonl"
_MAX_REPORT_ATTEMPTS = 100


def _report_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _open_report(reports: Path, revision: str) -> tuple[IO[str], Path]:
    """A new report in the prepared report directory: created exclusively, 0600, never through a link."""
    stamp = _report_stamp()
    for attempt in range(1, _MAX_REPORT_ATTEMPTS + 1):
        suffix = "" if attempt == 1 else f"_{attempt}"
        path = reports / f"bioaf_geo_association_advisory_{revision}_{stamp}{suffix}.jsonl"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        return os.fdopen(fd, "w"), path
    raise FileExistsError("no free GEO advisory report name")


async def _scan_and_report(
    engine: AsyncEngine, revision: str, reports: Path, timeout: float, step: dict[str, str]
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    step["name"] = "report"
    report, path = _open_report(reports, revision)
    try:
        header = {
            "policy_revision": POLICY_REVISION,
            "revision": revision,
            "started_at": _now(),
            "note": (
                "One line per unlinked file whose name matches selected Samples by the pre-link prefix rule. "
                "Diagnostic only: a match is not ownership. Resolve each in the Experiment's GEO readiness "
                "check (link the file to its Sample, or keep it at experiment level)."
            ),
        }
        report.write(json.dumps(header) + "\n")
        step["name"] = "scan"
        counts = _empty_counts()
        unlinked_total = 0
        async with engine.connect() as conn:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            await conn.execute(
                text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(max(1, int(timeout * 1000)))}
            )
            organizations = (await conn.execute(text("SELECT count(*) FROM organizations"))).scalar_one()
            experiments = (
                await conn.execute(
                    text(f"SELECT DISTINCT e.organization_id, e.id {_CANDIDATES} ORDER BY e.organization_id, e.id")
                )
            ).all()
            for org_id, exp_id in experiments:
                _check(deadline)
                unlinked_total += await _scan_experiment(conn, org_id, exp_id, counts, report, deadline)
            await conn.rollback()
        step["name"] = "report"
        await asyncio.to_thread(_sync_report, report)
    finally:
        report.close()
    return {
        "organizations_scanned": organizations,
        "experiments_with_unlinked_candidates": len(experiments),
        "unlinked_candidate_files": unlinked_total,
        "unresolved": counts,
        "report": path.name,
        "report_store": REPORT_STORE,
    }


async def run_once(engine: AsyncEngine) -> None:
    """Scan, report, record, if this revision's upgrade completed and its advisory has not. Never raises."""
    from app.config import settings
    from app.schema_upgrade import code_head, read_status, update_advisory

    revision = code_head()
    record = read_status()
    if record.get("status") != "completed" or record.get("target_revision") != revision:
        return
    if is_current(record.get(RECORD_KEY), revision):
        return

    advisory: dict[str, Any] = {
        "status": "running",
        "policy_revision": POLICY_REVISION,
        "revision": revision,
        "started_at": _now(),
    }
    step = {"name": "record"}
    timeout = float(settings.geo_association_advisory_timeout_seconds)
    try:
        if not update_advisory(RECORD_KEY, advisory, revision):
            return
        summary = await asyncio.wait_for(
            _scan_and_report(engine, revision, Path(settings.geo_association_advisory_reports_dir), timeout, step),
            timeout,
        )
        advisory = {**advisory, **summary, "status": "completed", "completed_at": _now()}
        update_advisory(RECORD_KEY, advisory, revision)
    except Exception as exc:
        error = "TimeoutError" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else type(exc).__name__
        logger.warning("GEO file association advisory did not complete at %s: %s", step["name"], error)
        try:
            update_advisory(
                RECORD_KEY,
                {**advisory, "status": "failed", "step": step["name"], "error": error, "failed_at": _now()},
                revision,
            )
        except Exception:
            logger.warning("Could not record the GEO advisory failure", exc_info=True)
        return

    pending = advisory["unresolved"]["include_all"]
    if pending["files"]:
        logger.warning(
            "%d file(s) in %d experiment(s) need review before their GEO export: open each experiment's GEO "
            "readiness check to link them to their samples or keep them at experiment level (details: report %s, "
            "exported on the host with ./bioaf geo-association-report)",
            pending["files"],
            pending["experiments"],
            advisory["report"],
        )


async def run_after_startup(engine: AsyncEngine, *, stopping: asyncio.Event | None, delay: float | None = None) -> None:
    """The owned startup task: wait ``delay`` (or stop), then run once."""
    from app.config import settings
    from app.tasks.periodic import wait_or_stop

    wait = settings.geo_association_advisory_delay_seconds if delay is None else delay
    if await wait_or_stop(wait, stopping):
        return
    await run_once(engine)
