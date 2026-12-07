"""Host maintenance (dec-sec step 00): the application host's OS status and update ownership.

The host agent publishes a fixed-schema report (schema 1) to ``update-status/host-os.json``; this module
reads it as untrusted input, keeps only the fields the schema defines (type-checked), and reports how old
it is. A missing, unreadable, unknown-schema or malformed report is ``unknown``; one older than
``STALE_AFTER`` is ``stale``. Neither is ever presented as healthy.

Changes on the host are requested from the host agent as fixed, argument-free operations written to
``update-requests/`` (the same channel as plan 03B's diagnostics). The backend never runs a host command.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("bioaf.host_maintenance")

STATUS_FILE = "host-os.json"
MAX_STATUS_BYTES = 64 * 1024
STALE_AFTER = timedelta(hours=12)
OWNERS = ("bioaf", "organization")

_STR = (str,)
_OPT_STR = (str, type(None))
_OPT_INT = (int, type(None))
_LIST = (list,)
_OPT_LIST = (list, type(None))

# The report's schema: section -> field -> accepted types. Anything else is dropped.
_SCHEMA: dict[str, dict[str, tuple]] = {
    "os": {
        "id": _OPT_STR,
        "version": _OPT_STR,
        "codename": _OPT_STR,
        "kernel": _OPT_STR,
        "architecture": _OPT_STR,
        "support_end": _OPT_STR,
        "support_state": _STR,
    },
    "eligibility": {"state": _STR, "next_target": _OPT_STR},
    "updates": {
        "owner": _STR,
        "policy_state": _STR,
        "security_pending": _OPT_INT,
        "other_pending": _OPT_INT,
        "deferred_pending": _OPT_LIST,
        "reboot_required": (bool,),
        "reboot_packages": _LIST,
        "restart_services": _OPT_LIST,
        "last_automatic_run": _OPT_STR,
        "last_automatic_result": _OPT_STR,
    },
    "runtime": {
        "engine": _OPT_STR,
        "api": _OPT_STR,
        "compose": _OPT_STR,
        "storage_driver": _OPT_STR,
        "image_store": _STR,
        "data_root": _OPT_STR,
    },
    "maintenance": {"enrollment": _STR, "operation": (dict, type(None))},
}
_OPERATION_KEYS = ("operation_id", "kind", "phase", "target", "stage")
_MAX_TEXT = 256
_MAX_ITEMS = 100


class HostUnavailable(Exception):
    """The host agent could not be asked (its request directory is missing or not writable)."""


@dataclass(frozen=True)
class HostStatus:
    state: str  # current | stale | unknown
    report: dict | None
    age_seconds: int | None


def _clean_value(value, types: tuple):
    if isinstance(value, bool) and bool not in types:
        raise ValueError("unexpected bool")
    if not isinstance(value, types):
        raise ValueError("wrong type")
    if isinstance(value, str) and len(value) > _MAX_TEXT:
        raise ValueError("too long")
    if isinstance(value, list):
        if len(value) > _MAX_ITEMS or not all(isinstance(v, str) and len(v) <= _MAX_TEXT for v in value):
            raise ValueError("bad list")
    if isinstance(value, dict):
        return {k: value.get(k) for k in _OPERATION_KEYS if isinstance(value.get(k), (str, int, type(None)))}
    return value


def _sanitize(raw) -> dict:
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        raise ValueError("unknown schema")
    report: dict = {"schema": 1}
    for section, fields in _SCHEMA.items():
        given = raw.get(section)
        if not isinstance(given, dict):
            raise ValueError(f"missing {section}")
        report[section] = {name: _clean_value(given.get(name), types) for name, types in fields.items()}
    errors = raw.get("errors", [])
    report["errors"] = _clean_value(errors, _LIST)
    checked = raw.get("checked_at")
    if not isinstance(checked, str):
        raise ValueError("no checked_at")
    parsed = datetime.fromisoformat(checked)
    if parsed.tzinfo is None:
        raise ValueError("naive checked_at")
    report["checked_at"] = parsed.isoformat()
    return report


def read_status(now: datetime | None = None) -> HostStatus:
    from app.config import settings

    path = os.path.join(settings.update_status_dir, STATUS_FILE)
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_STATUS_BYTES + 1)
        if len(data) > MAX_STATUS_BYTES:
            raise ValueError("too large")
        report = _sanitize(json.loads(data))
    except (OSError, ValueError, TypeError):
        return HostStatus(state="unknown", report=None, age_seconds=None)
    now = now or datetime.now(timezone.utc)
    age = now - datetime.fromisoformat(report["checked_at"])
    state = "stale" if age > STALE_AFTER else "current"
    return HostStatus(state=state, report=report, age_seconds=max(0, int(age.total_seconds())))


# The only requests the backend may write for the host agent (scripts/update_host_io.py runs each by name).
# The request file is named from this table's value, never from the caller's text.
HOST_OPERATIONS = {
    name: name
    for name in (
        "host-os-status",
        "host-updates-by-bioaf",
        "host-updates-by-organization",
        "host-maintenance-keygen",
        "host-maintenance-enroll",
    )
}


def request_operation(operation: str) -> None:
    """Write one fixed, argument-free host operation request for the host agent."""
    from app.config import settings

    known = HOST_OPERATIONS.get(operation)
    if known is None:
        raise ValueError(f"not a host operation: {operation!r}")
    operation = known
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    name = f"{operation}-{stamp}-{secrets.token_hex(4)}.json"
    path = os.path.join(settings.update_requests_dir, name)
    try:
        with open(path, "x", encoding="utf-8") as handle:
            json.dump({"operation": operation}, handle)
    except OSError as exc:
        logger.warning("host operation request could not be written", extra={"operation": operation})
        raise HostUnavailable(operation) from exc


def request_status_refresh() -> None:
    request_operation("host-os-status")


def request_owner(owner: str) -> None:
    if owner not in OWNERS:
        raise ValueError(owner)
    request_operation(f"host-updates-by-{owner}")
