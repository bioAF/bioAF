"""Observe the backend's own SSH key exchange: ``python -m app.cli.ssh_transport_probe`` (dec-sec step 03).

Run inside the backend image, where the AsyncSSH and ``cryptography`` that reach Work Nodes are loaded:

- ``capability``: what the loaded library can negotiate (ML-KEM required, SNTRUP optional and reported apart).
- ``connect --target HOST:PORT --sync-key FILE --host-key FILE [--rekey]``: one connection made exactly as the
  backend reaches a Work Node (``bioaf-sync``, the given host key and no other, no agent, config or password),
  running a fixed command. ``--rekey`` uploads a bounded amount of zeros, discarded by the node, with a small rekey limit, so at least one
  rekey happens. Reports every key exchange the library ran.
- ``work-node --organization-id N --session-id M``: the product's own liveness report for that Work Node session
  (its provider lookup, recorded host key and sync credential), with the key exchange observed.

Output is one JSON document with algorithm names, the server's SSH version string, the pinned host key's SHA256
fingerprint, and sanitized outcomes. Keys, addresses beyond the given target, and command output never appear.
Exit status: 0 observed; 1 the connection or capability check failed; 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import json
import os
import re
import sys
import threading
from typing import NoReturn

import asyncssh

from app.adapters.work_nodes import node_ssh
from app.platform import ssh_transport

SCHEMA = "bioaf-ssh-transport/1"
REKEY_BYTES = 65536
REKEY_STREAM_BYTES = 262144
NOOP_COMMAND = "true"
# AsyncSSH counts the bytes a side sends toward its rekey limit, so the probe uploads (and the node discards).
REKEY_COMMAND = "cat > /dev/null"
DEFAULT_TIMEOUT = 20.0

_TARGET = re.compile(r"^(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})|\[[0-9A-Fa-f:]{2,45}\]):(?P<port>[0-9]{1,5})$")


def _error_kind(exc: BaseException) -> str:
    """The sanitized failure for an exception raised by node_ssh or AsyncSSH."""
    chain = [exc]
    while chain[-1].__cause__ is not None and len(chain) < 5:
        chain.append(chain[-1].__cause__)
    for item in chain:
        if isinstance(item, asyncssh.HostKeyNotVerifiable):
            return "host_key_rejected"
        if isinstance(item, asyncssh.PermissionDenied):
            return "authentication_failed"
        if isinstance(item, asyncssh.KeyExchangeFailed):
            return "key_exchange_failed"
        if isinstance(item, (asyncio.TimeoutError, TimeoutError)):
            return "timeout"
        if isinstance(item, asyncssh.ConnectionLost):
            return "connection_lost"
        if isinstance(item, (asyncssh.ProtocolError, asyncssh.ProtocolNotSupported)):
            return "protocol_error"
        if isinstance(item, ConnectionError):
            return "connection_lost"
        if isinstance(item, OSError):
            return "unreachable"
    return "ssh_error"


def _fingerprint(host_public_key: str | None) -> str | None:
    try:
        return asyncssh.import_public_key(host_public_key or "").get_fingerprint("sha256")
    except (asyncssh.KeyImportError, ValueError):
        return None


def _observation(port: int, host_public_key: str | None) -> dict:
    return {
        "user": node_ssh.SYNC_USER,
        "port": port,
        "status": "failed",
        "exchanges": [],
        "trust": "unverified",
        "authenticated": False,
        "cipher": None,
        "mac": None,
        "server_version": None,
        "host_key_sha256": _fingerprint(host_public_key),
        "rekeyed": False,
        "error": None,
    }


async def observe_connection(
    address: str,
    *,
    port: int,
    sync_private_key: str | None,
    host_public_key: str | None,
    rekey: bool,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """One verified connection as the backend makes it, with its key exchanges observed."""
    obs = _observation(port, host_public_key)
    if not sync_private_key or not host_public_key or obs["host_key_sha256"] is None:
        obs["error"] = "credential_unavailable"
        return obs
    observer = ssh_transport.KexObserver()

    async def exchange() -> None:
        async with node_ssh._verified_connection(
            address,
            sync_private_key=sync_private_key,
            host_public_key=host_public_key,
            port=port,
            connect_timeout=timeout,
            rekey_bytes=REKEY_BYTES if rekey else None,
        ) as conn:
            obs["trust"] = "verified"
            obs["authenticated"] = True
            obs["cipher"] = conn.get_extra_info("send_cipher")
            obs["mac"] = conn.get_extra_info("send_mac")
            obs["server_version"] = node_ssh.sanitize_server_version(conn.get_extra_info("server_version"))
            if rekey:
                result = await conn.run(REKEY_COMMAND, input=b"\0" * REKEY_STREAM_BYTES, encoding=None, check=False)
            else:
                result = await conn.run(NOOP_COMMAND, encoding=None, check=False)
            if result.exit_status != 0:
                raise node_ssh.NodeSyncError("probe command failed")

    with observer.active():
        try:
            await asyncio.wait_for(exchange(), timeout=timeout)
        except Exception as exc:
            kind = _error_kind(exc)
            obs["error"] = "command_failed" if str(exc) == "probe command failed" else kind
            if kind == "host_key_rejected":
                obs["trust"] = "failed"
    if obs["error"] is None:
        obs["exchanges"] = observer.exchanges
        obs["status"] = ssh_transport.summarize(obs["exchanges"])
        obs["rekeyed"] = len(obs["exchanges"]) > 1
    else:
        # Only an authenticated connection to the pinned server is an observation.
        obs["authenticated"] = False
    return obs


async def _provider_adapter(factory):
    from app.adapters.registry import _create_work_node_adapter
    from app.platform.cloud_provider import backend_for, load_resolved_backends

    async with factory() as session:
        await load_resolved_backends(session)
    adapter = _create_work_node_adapter(backend_for("work_node"), session_factory=factory)
    await adapter.load_config(force=True)
    return adapter


async def observe_work_node(
    organization_id: int,
    session_id: int,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    factory=None,
    adapter=None,
) -> dict:
    """The product's liveness report for one of the organization's Work Node sessions, observed.

    Everything (the session lookup, provider configuration and the report) happens within ``timeout`` seconds.
    ``factory`` and ``adapter`` default to the Installation's database and configured Work Node provider.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.config import settings

    obs: dict = {
        "session_id": session_id,
        "user": node_ssh.SYNC_USER,
        "status": "failed",
        "exchanges": [],
        "report": None,
        "trust": "unverified",
        "authenticated": False,
        "cipher": None,
        "mac": None,
        "server_version": None,
        "host_key_sha256": None,
        "error": None,
    }
    engine = None
    if factory is None:
        engine = create_async_engine(settings.database_url)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        await asyncio.wait_for(
            _report_with_observation(obs, organization_id, session_id, factory, adapter, deadline), timeout
        )
    except asyncio.TimeoutError:
        obs["error"] = "timeout"
    except Exception as exc:
        obs["error"] = type(exc).__name__
    finally:
        if engine is not None:
            try:
                await asyncio.wait_for(engine.dispose(), 2)
            except Exception:
                pass
    if obs["error"] is not None:
        obs["status"] = "failed"
        obs["exchanges"] = []
    return obs


async def _report_with_observation(obs: dict, organization_id: int, session_id: int, factory, adapter, deadline):
    from sqlalchemy import select

    from app.models.notebook_session import ComputeSession

    async with factory() as session:
        node = (
            await session.execute(
                select(ComputeSession).where(
                    ComputeSession.id == session_id,
                    ComputeSession.organization_id == organization_id,
                    ComputeSession.session_type == "ssh",
                )
            )
        ).scalar_one_or_none()
    if node is None or not node.gce_instance_name:
        obs["error"] = "session_not_found"
        return
    obs["host_key_sha256"] = _fingerprint(node.host_public_key)
    if adapter is None:
        adapter = await _provider_adapter(factory)
    remaining = max(1.0, deadline - asyncio.get_running_loop().time())
    observer = ssh_transport.KexObserver()
    with observer.active():
        result = await adapter.report_vm(
            node.gce_instance_name,
            node.gce_zone or "",
            gcp_project_id=node.gce_project_id or "",
            session_id=node.id,
            sync_private_key=node.sync_private_key,
            host_public_key=node.host_public_key,
            provider_instance_id=node.provider_instance_id,
            launch_attempt_id=node.launch_attempt_id,
            sync_route=node.sync_route,
            timeout=remaining,
        )
    obs["report"] = result.outcome
    if result.outcome == node_ssh.REPORT_REPORTED:
        transport = result.transport or {}
        obs["trust"] = "verified"
        obs["authenticated"] = True
        obs["server_version"] = transport.get("server_version")
        obs["cipher"] = transport.get("cipher")
        obs["mac"] = transport.get("mac")
        obs["exchanges"] = observer.exchanges
        obs["status"] = ssh_transport.summarize(obs["exchanges"])
    else:
        if result.outcome == node_ssh.REPORT_UNTRUSTED:
            obs["trust"] = "failed"
        obs["error"] = result.outcome


# Grace after an observation's own deadline for its cleanup, before the command gives up on it.
_EXIT_GRACE = 2.0


def _run_bounded(make, deadline: float):
    """Run ``make()`` for at most ``deadline`` seconds: (result or None, whether work was left running).

    The observation runs on its own daemon thread with its own event loop and a private executor, and this thread
    only waits for it. So the deadline holds even when provider setup blocks that event loop (a synchronous
    credential or client call) or a provider SDK call is stuck in a worker thread, neither of which can be
    cancelled. Work left running is abandoned; the caller ends the process without waiting for it.
    """
    outcome: list = []

    def run() -> None:
        loop = asyncio.new_event_loop()
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="ssh-probe")
        loop.set_default_executor(executor)
        try:
            outcome.append(loop.run_until_complete(asyncio.wait_for(make(), deadline)))
        except BaseException:
            pass
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    worker = threading.Thread(target=run, name="ssh-probe-main", daemon=True)
    worker.start()
    worker.join(deadline)
    if worker.is_alive() or not outcome:
        return None, True
    stuck = any(t.is_alive() and t.name.startswith("ssh-probe") for t in threading.enumerate() if t is not worker)
    return outcome[0], stuck


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # never echo the offending argument
        raise _Usage("invalid arguments")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m app.cli.ssh_transport_probe", add_help=False)
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    sub.add_parser("capability", add_help=False)
    connect = sub.add_parser("connect", add_help=False)
    connect.add_argument("--target", required=True)
    connect.add_argument("--sync-key", required=True)
    connect.add_argument("--host-key", required=True)
    connect.add_argument("--rekey", action="store_true")
    connect.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    node = sub.add_parser("work-node", add_help=False)
    node.add_argument("--organization-id", type=int, required=True)
    node.add_argument("--session-id", type=int, required=True)
    node.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    return parser


def _read(path: str, limit: int = 65536) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read(limit + 1)
    except (OSError, UnicodeDecodeError):
        raise _Usage("key files must be readable text files") from None
    if len(text) > limit:
        raise _Usage("key files must be readable text files")
    return text


def _emit(document: dict) -> None:
    print(json.dumps({"schema": SCHEMA, **document}, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        if args.command == "capability":
            cap = ssh_transport.capability()
            _emit({"capability": cap})
            return 0 if cap["status"] == "hybrid_capable" else 1
        if not 1 <= args.timeout <= 120:
            raise _Usage("--timeout must be between 1 and 120 seconds")
        if args.command == "connect":
            match = _TARGET.match(args.target)
            if not match or not 0 < int(match.group("port")) < 65536:
                raise _Usage("--target must be HOST:PORT")
            host = match.group("host").strip("[]")
            sync_key, host_key = _read(args.sync_key), _read(args.host_key)
            port, timeout, rekey = int(match.group("port")), args.timeout, args.rekey

            def make():
                return observe_connection(
                    host,
                    port=port,
                    sync_private_key=sync_key,
                    host_public_key=host_key.strip(),
                    rekey=rekey,
                    timeout=timeout,
                )

        else:
            organization_id, session_id, timeout = args.organization_id, args.session_id, args.timeout

            def make():
                return observe_work_node(organization_id, session_id, timeout)

    except _Usage as exc:
        print(f"ssh_transport_probe: {exc}", file=sys.stderr)
        return 2
    try:
        obs, stuck = _run_bounded(make, args.timeout + _EXIT_GRACE)
        if obs is None:
            obs = {"status": "failed", "exchanges": [], "error": "timeout"}
        status = 0 if obs["error"] is None else 1
        _emit({"capability": ssh_transport.capability(), "observation": obs})
    except KeyboardInterrupt:
        # Ctrl+C while observing: a provider SDK thread may still be running and cannot be cancelled, and normal
        # interpreter exit would wait for it. End now.
        print("ssh_transport_probe: interrupted", file=sys.stderr)
        _hard_exit(130)
    if stuck:
        # A provider SDK thread outlived the deadline: end now rather than wait for it.
        _hard_exit(status)
    return status


def _hard_exit(status: int) -> NoReturn:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(status)


if __name__ == "__main__":
    raise SystemExit(main())
