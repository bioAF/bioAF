"""Log-sink provider factory.

Like secrets, a bootstrap-time platform provider rather than a DB-backed registry entry: the direct sink is
attached during startup. The backend is this installation's resolved ``log_sink`` seam (``backend_for``), read
once per factory call.
"""

from __future__ import annotations

from app.adapters.observability.base import LogSinkProvider
from app.exceptions import ValidationError

VALID_LOG_SINK_BACKENDS = ("gcp", "aws")


def create_log_sink_provider(backend: str | None = None) -> LogSinkProvider:
    """The log-sink provider for ``backend``, by default this installation's resolved ``log_sink`` backend."""
    if backend is None:
        from app.platform.cloud_provider import backend_for

        backend = backend_for("log_sink")
    if backend not in VALID_LOG_SINK_BACKENDS:
        raise ValidationError(f"Unknown log sink backend '{backend}'. Valid options: {VALID_LOG_SINK_BACKENDS}")
    if backend == "aws":
        from app.adapters.observability.aws import AwsLogSinkProvider

        return AwsLogSinkProvider()
    from app.adapters.observability.gcp import GcpLogSinkProvider

    return GcpLogSinkProvider()
