"""A Work Node's host for connected tests: its sshd and its provider storage CLI, with only the cloud faked.

``NodeHost`` is an in-process AsyncSSH server holding the node's own host key and authorizing only the
backend's sync key as ``bioaf-sync``, so the product's verified connection (host key pinned, key
authentication) runs for real. Commands run in a local shell; the report command answers as the node's
report script does. ``cli_shims`` puts ``aws``, ``gsutil`` and ``gcloud`` on PATH: each copies between the
node's paths and the local-mode object store, the one external boundary they stand in for.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import asyncssh

from app.adapters.work_nodes.node_ssh import report_command


class _Server(asyncssh.SSHServer):
    def __init__(self, authorized):
        self._authorized = authorized

    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        return username == "bioaf-sync" and key.export_public_key() == self._authorized.export_public_key()


class NodeHost:
    """The node's sshd: started with ``start(identity, env)``; ``port`` once listening."""

    def __init__(self):
        self.server = None
        self.port = 0
        self.commands: list[str] = []
        self.env: dict = {}

    async def start(self, identity, env: dict) -> None:
        self.env = env

        async def handle(process):
            command = process.command or ""
            self.commands.append(command)
            if command == report_command():
                process.stdout.write(b"bioaf-node-report 1\nssh_policy=applied\n")
                process.exit(0)
                return
            proc = await asyncio.create_subprocess_exec(
                "bash",
                "-c",
                command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                env={**os.environ, **self.env},
            )
            assert proc.stdin is not None and proc.stdout is not None

            async def feed():
                # As sshd: the command starts at once and reads its input as it arrives (a client that
                # sends none may never send end-of-file either).
                while chunk := await process.stdin.read(65536):
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
                proc.stdin.close()

            feeding = asyncio.create_task(feed())
            while chunk := await proc.stdout.read(65536):
                process.stdout.write(chunk)
            feeding.cancel()
            process.exit(await proc.wait())

        self.server = await asyncssh.listen(
            "127.0.0.1",
            0,
            server_host_keys=[asyncssh.import_private_key(identity.host_private_key)],
            server_factory=lambda: _Server(asyncssh.import_public_key(identity.sync_public_key)),
            process_factory=handle,
            encoding=None,
        )
        self.port = self.server.sockets[0].getsockname()[1]

    def close(self) -> None:
        if self.server is not None:
            self.server.close()


_SHIM = r"""
import json, os, shutil, stat, sys
cfg = json.load(open(os.environ["BIOAF_NODE_SHIM"]))
tool, args = sys.argv[1], [a for a in sys.argv[2:] if not a.startswith("-")]
if tool == "gcloud" and args[:1] == ["storage"]:
    args = args[1:]
if tool == "aws" and args[:1] == ["s3"]:
    args = args[1:]
verb, src, dest = args[0], args[-2], args[-1]

def local(path):
    return cfg["outputs"] + path[len("/outputs"):] if path == "/outputs" or path.startswith("/outputs/") else path

def objpath(uri):
    return os.path.join(cfg["objects"], uri.split("://", 1)[1])

def put(src, uri):
    out = objpath(uri)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    shutil.copyfile(src, out)

if verb == "cp" and "://" in src:
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    shutil.copyfile(objpath(src), dest)
elif verb == "cp":
    put(local(src), dest)
elif verb in ("sync", "rsync"):
    root = local(src)
    for d, dirs, files in os.walk(root):  # never follows links
        for name in files:
            path = os.path.join(d, name)
            if not stat.S_ISREG(os.lstat(path).st_mode):
                continue
            uri = dest.rstrip("/") + "/" + os.path.relpath(path, root)
            target = objpath(uri)
            if os.path.exists(target) and open(target, "rb").read() == open(path, "rb").read():
                continue
            put(path, uri)
else:
    sys.exit(2)
"""


def cli_shims(directory: Path, *, objects: str, outputs: str) -> dict:
    """Write the CLI shims under ``directory``; the environment a node command runs with."""
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "shim.json"
    config.write_text(json.dumps({"objects": objects, "outputs": outputs}))
    program = directory / "shim.py"
    program.write_text(_SHIM)
    for tool in ("aws", "gsutil", "gcloud"):
        path = directory / tool
        path.write_text(f'#!/bin/sh\nexec {sys.executable} -I {program} {tool} "$@"\n')
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return {"PATH": f"{directory}{os.pathsep}{os.environ.get('PATH', '')}", "BIOAF_NODE_SHIM": str(config)}
