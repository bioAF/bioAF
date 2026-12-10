"""Which recovery points may be deleted (dec-sec step 00).

Kept: the newest point; any point younger than 30 days after a newer point superseded it; any point still
under its provider lock; and any point an open, failed (needs attention) or restoring operation refers
to. Everything else is eligible. The coordinator's daily cleanup deletes only eligible points it owns.
"""

from __future__ import annotations

import datetime

KEEP_AFTER_SUPERSEDED = datetime.timedelta(days=30)
_KEEPING_STATES_EXCEPT = ("completed", "refused", "restored", "restored_over")


def eligible(points: list[dict], *, operations: list[dict], now: datetime.datetime) -> list[str]:
    ordered = sorted(points, key=lambda p: p["created_at"])
    if len(ordered) <= 1:
        return []
    referenced: set[str] = set()
    for op in operations:
        if op.get("state") not in _KEEPING_STATES_EXCEPT:
            referenced.update(p["id"] for p in points if p.get("operation_id") == op.get("id"))
            restore = op.get("restore_point") or {}
            if restore.get("id"):
                referenced.add(restore["id"])
    out = []
    for older, newer in zip(ordered, ordered[1:]):
        superseded_at = datetime.datetime.fromisoformat(newer["created_at"])
        locked = older.get("locked_until")
        if older["id"] in referenced:
            continue
        if now - superseded_at < KEEP_AFTER_SUPERSEDED:
            continue
        if locked and datetime.datetime.fromisoformat(locked) > now:
            continue
        out.append(older["id"])
    return out
