"""What the backend's own SSH library can negotiate, and what it did negotiate (dec-sec step 03).

The backend reaches Work Nodes with AsyncSSH. Its ML-KEM comes from the loaded ``cryptography`` (pyca) backend; its
optional SNTRUP comes only from liboqs, which bioAF does not install. ``capability()`` reports both from the library
that is actually loaded, never from a version number.

AsyncSSH has no public API for the key exchange a connection ran. The only library signal is its debug-level-2
record ``"  Key exchange alg: %s"``, written once per exchange (the first and every rekey). ``KexObserver`` raises
the AsyncSSH debug level for its own duration, keeps those records for one client connection, and restores the
library's logging afterwards. It is for a short-lived diagnostic process with one connection at a time, never for
the long-running backend. If the record text changes, nothing is observed: an unobserved exchange is reported as
such and is never taken for a hybrid one.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager

import asyncssh

# Key exchanges that combine a post-quantum KEM with a classical one, and the classical ones bioAF may meet.
HYBRID_KEX = frozenset(
    {
        "mlkem768x25519-sha256",
        "mlkem768nistp256-sha256",
        "mlkem1024nistp384-sha384",
        "sntrup761x25519-sha512",
        "sntrup761x25519-sha512@openssh.com",
    }
)
_CLASSICAL_KEX = re.compile(
    r"^(curve25519-sha256(@libssh\.org)?|curve448-sha512|ecdh-sha2-[a-z0-9.]+|diffie-hellman-[a-z0-9-]+(@ssh\.com)?)$"
)
_KEX_NAME = re.compile(r"^[a-z0-9][a-z0-9@.+-]{0,63}$")

KEX_LOG_MESSAGE = "  Key exchange alg: %s"
_CLIENT_CONNECTED = "Connected to SSH server at %s"
_CONTEXT = re.compile(r"^\[conn=(\d+)[,\]]")


def classify_kex(name: str) -> str:
    """``hybrid``, ``classical`` or ``unknown`` for a key exchange name."""
    if name in HYBRID_KEX:
        return "hybrid"
    if _CLASSICAL_KEX.match(name):
        return "classical"
    return "unknown"


def _mlkem_available() -> bool:
    from asyncssh.crypto import mlkem_available

    return bool(mlkem_available)


def _sntrup_available() -> bool:
    from asyncssh.crypto import sntrup_available

    return bool(sntrup_available)


def _default_kex() -> list[str]:
    from asyncssh.kex import get_default_kex_algs

    return [alg.decode("ascii") for alg in get_default_kex_algs()]


def _crypto_library() -> str | None:
    try:
        from cryptography.hazmat.backends.openssl import backend

        return backend.openssl_version_text()
    except Exception:
        return None


def capability() -> dict:
    """The loaded AsyncSSH's key exchange capability, from the running library."""
    import cryptography

    mlkem = _mlkem_available()
    default = _default_kex()
    # Only registered algorithms are in the default list, so this is what the library can actually offer.
    hybrid = [alg for alg in default if alg in HYBRID_KEX]
    return {
        "asyncssh": asyncssh.__version__,
        "cryptography": cryptography.__version__,
        "crypto_library": _crypto_library(),
        "mlkem_available": mlkem,
        "sntrup_available": _sntrup_available(),
        "default_kex": default,
        "hybrid_kex": hybrid,
        "status": "hybrid_capable" if mlkem and any(a.startswith("mlkem") for a in hybrid) else "hybrid_unavailable",
    }


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.client_conns: set[str] = set()
        self.exchanges: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.msg if isinstance(record.msg, str) else ""
        match = _CONTEXT.match(msg)
        if not match:
            return
        conn = match.group(1)
        if msg.endswith(_CLIENT_CONNECTED):
            self.client_conns.add(conn)
        elif msg.endswith(KEX_LOG_MESSAGE) and record.args:
            value = record.args[0] if isinstance(record.args, tuple) else None
            if isinstance(value, bytes):
                value = value.decode("ascii", "replace")
            if isinstance(value, str) and _KEX_NAME.match(value):
                self.exchanges.append((conn, value))


class KexObserver:
    """The key exchanges of the client connections made while it is active (see the module docstring)."""

    def __init__(self) -> None:
        self._collector = _Collector()

    @property
    def exchanges(self) -> list[str]:
        clients = self._collector.client_conns
        return [alg for conn, alg in self._collector.exchanges if conn in clients]

    @contextmanager
    def active(self):
        pkg = asyncssh.logging.logger.logger  # the library's own "asyncssh" stdlib logger
        level, propagate = pkg.level, pkg.propagate
        debug_level = asyncssh.logging.SSHLogger._debug_level
        pkg.addHandler(self._collector)
        pkg.setLevel(logging.DEBUG)
        # Debug records stay with the collector; nothing new reaches the process's own log handlers.
        pkg.propagate = False
        asyncssh.set_debug_level(2)
        try:
            yield self
        finally:
            asyncssh.set_debug_level(debug_level)
            pkg.removeHandler(self._collector)
            pkg.setLevel(level)
            pkg.propagate = propagate


def summarize(exchanges: list[str]) -> str:
    """The observation status for a connection's exchanges."""
    if not exchanges:
        return "kex_unobserved"
    kinds = {classify_kex(alg) for alg in exchanges}
    if kinds == {"hybrid"}:
        return "hybrid_observed"
    if "unknown" in kinds:
        return "kex_unrecognized"
    return "classical_observed"
