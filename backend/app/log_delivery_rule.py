"""The one normalization rule for ``BIOAF_LOG_DELIVERY``, shared by the application and the host.

A dependency-free leaf: ``app.settings_contract.parse_log_delivery`` imports it, and ``./bioaf`` runs it with the
host's Python (``runpy``) on the value Compose resolves, so both read the same input the same way. Compose's own
default (``${BIOAF_LOG_DELIVERY:-stdout}``) stays in Compose; this decides only what a given value means.
"""

VALUES = ("stdout", "direct")


def normalize(value: object) -> str | None:
    """``stdout`` or ``direct`` (surrounding whitespace and case ignored), or None for anything else."""
    normalized = value.strip().lower() if isinstance(value, str) else None
    return normalized if normalized in VALUES else None
