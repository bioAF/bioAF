"""Host OS status for bioAF host maintenance (dec-sec step 00).

Run by ``./bioaf host-os status --json`` (and the agents that publish it) as
``python3 -I scripts/host_os_status.py --state-dir <host-state> --policy <json>``.

Read-only and bounded. It takes no APT/dpkg lock, never downloads, never prompts (root-only probes use
``sudo -n``), and gives every probe its own timeout. Anything it cannot observe is reported as unknown
with a fixed reason code in ``errors``; nothing unknown is reported as healthy. Only allowlisted fields
are emitted: no raw command output, package lists beyond the policy's deferred packages, or paths
other than the Docker data-root.

Python 3.10 and the standard library only: it runs on unmigrated 22.04 hosts.

Environment (tests and internal use): ``BIOAF_HOST_ROOT`` prefixes the filesystem paths it reads,
``BIOAF_HOST_TODAY`` (YYYY-MM-DD) pins the date for support windows, ``BIOAF_HOST_PROBE_TIMEOUT``
bounds each probe in seconds (default 5).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys

SCHEMA = 1
ENDING_SOON_DAYS = 180
_PKG = re.compile(r"^[a-z0-9][a-z0-9+.-]*$")
_INST = re.compile(r"^Inst (\S+) (?:\[[^\]]*\] )?\(\S+ ([^\[]*)\[")


def _root_path(path: str) -> str:
    root = os.environ.get("BIOAF_HOST_ROOT", "")
    return os.path.join(root, path.lstrip("/")) if root else path


def _timeout() -> float:
    try:
        return max(0.1, float(os.environ.get("BIOAF_HOST_PROBE_TIMEOUT", "5")))
    except ValueError:
        return 5.0


def _today() -> datetime.date:
    pinned = os.environ.get("BIOAF_HOST_TODAY")
    if pinned:
        return datetime.date.fromisoformat(pinned)
    return datetime.datetime.now(datetime.timezone.utc).date()


def _run(args: list[str]) -> str | None:
    """Output of one bounded probe, or None if it failed, timed out or is missing."""
    env = dict(os.environ, LC_ALL="C", LANG="C", DEBIAN_FRONTEND="noninteractive")
    try:
        done = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_timeout(),
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout


def _read(path: str) -> str | None:
    try:
        with open(_root_path(path), encoding="utf-8", errors="replace") as handle:
            return handle.read(65536)
    except OSError:
        return None


def _os_release() -> dict[str, str] | None:
    text = _read("/etc/os-release")
    if text is None:
        return None
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in ("ID", "VERSION_ID", "VERSION_CODENAME"):
            values[key] = value.strip().strip('"').strip("'")
    return values


def _clean(value: str | None, pattern: str = r"^[A-Za-z0-9._:~+-]{1,128}$") -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value if re.match(pattern, value) else None


def os_section(policy: dict, errors: list[str]) -> tuple[dict, dict]:
    release = _os_release()
    kernel = _clean(_run(["uname", "-r"]))
    arch = _clean(_run(["dpkg", "--print-architecture"]))
    if release is None:
        errors.append("os_release_unreadable")
        release = {}
    distro = _clean(release.get("ID"))
    version = _clean(release.get("VERSION_ID"))
    codename = _clean(release.get("VERSION_CODENAME"))
    known = policy["releases"].get(version) if distro == "ubuntu" else None

    support_end = known["support_end"] if known else None
    if not support_end:
        support_state = "unknown"
    else:
        days_left = (datetime.date.fromisoformat(support_end) - _today()).days
        if days_left < 0:
            support_state = "ended"
        elif days_left <= ENDING_SOON_DAYS:
            support_state = "ending_soon"
        else:
            support_state = "supported"

    next_target = None
    if not distro or not version:
        state = "unknown"
    elif distro != "ubuntu":
        state = "not_ubuntu"
    elif arch is None:
        state = "unknown"
        errors.append("architecture_unknown")
    elif arch != policy["architecture"]:
        state = "unsupported_architecture"
    elif known is None:
        state = "unsupported_release"
    elif known["next"] is None:
        state = "current"
    else:
        state = "upgrade_available"
        next_target = known["next"]

    os_fields = {
        "id": distro,
        "version": version,
        "codename": codename,
        "kernel": kernel,
        "architecture": arch,
        "support_end": support_end,
        "support_state": support_state,
    }
    return os_fields, {"state": state, "next_target": next_target}


def _apt_simulation(deferred: set[str], errors: list[str]) -> dict:
    out = _run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "dist-upgrade"])
    if out is None:
        errors.append("apt_simulation_failed")
        return {"security_pending": None, "other_pending": None, "deferred_pending": None}
    security = other = 0
    deferred_pending: set[str] = set()
    for line in out.splitlines():
        match = _INST.match(line)
        if not match:
            continue
        name, origin = match.group(1), match.group(2)
        if name in deferred:
            deferred_pending.add(name)
        elif "-security" in origin:
            security += 1
        else:
            other += 1
    return {
        "security_pending": security,
        "other_pending": other,
        "deferred_pending": sorted(deferred_pending),
    }


def _reboot() -> dict:
    required = os.path.exists(_root_path("/run/reboot-required")) or os.path.exists(
        _root_path("/var/run/reboot-required")
    )
    packages: list[str] = []
    if required:
        text = _read("/run/reboot-required.pkgs") or _read("/var/run/reboot-required.pkgs") or ""
        packages = sorted({p for p in text.split() if _PKG.match(p)})
    return {"reboot_required": required, "reboot_packages": packages}


def _restart_services(errors: list[str]) -> list[str] | None:
    out = _run(["sudo", "-n", "needrestart", "-b", "-r", "l"])
    if out is None:
        errors.append("needrestart_unavailable")
        return None
    services = set()
    for token in out.split():
        if token.startswith("NEEDRESTART-SVC:"):
            name = token.split(":", 1)[1]
            if re.match(r"^[A-Za-z0-9@._-]{1,128}$", name):
                services.add(name)
    return sorted(services)


def _last_unattended_run() -> dict:
    out = _run(["systemctl", "show", "apt-daily-upgrade.service", "-p", "Result", "-p", "ExecMainExitTimestamp"])
    result = at = None
    if out is not None:
        for line in out.splitlines():
            key, _, value = line.partition("=")
            if key == "Result":
                result = _clean(value)
            elif key == "ExecMainExitTimestamp" and value.strip():
                at = _clean(value, r"^[A-Za-z0-9 :+-]{1,64}$")
    return {"last_automatic_run": at, "last_automatic_result": result}


_APPLIED = {"installed", "migrated", "unchanged"}


def _ownership(state_dir: str) -> tuple[str, str]:
    """(owner, policy_state) from host-state/host-maintenance.json."""
    try:
        with open(os.path.join(state_dir, "host-maintenance.json"), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return "unknown", "unknown"
    if not isinstance(data, dict):
        return "unknown", "unknown"
    owner = data.get("updates_owner")
    owner = owner if owner in ("bioaf", "organization", "conflict") else "unknown"
    if owner in ("organization", "conflict"):
        return owner, "not_managed"
    outcomes = data.get("policy")
    if not isinstance(outcomes, dict) or not outcomes:
        return owner, "unknown"
    return owner, "applied" if all(v in _APPLIED for v in outcomes.values()) else "drift"


def updates_section(policy: dict, state_dir: str, errors: list[str]) -> dict:
    owner, policy_state = _ownership(state_dir)
    section = {"owner": owner, "policy_state": policy_state}
    section.update(_apt_simulation(set(policy["deferred_packages"]), errors))
    section.update(_reboot())
    section["restart_services"] = _restart_services(errors)
    section.update(_last_unattended_run())
    return section


def _docker_runtime():
    """The shared strict Docker store classifier, loaded by path (python3 -I does not add this directory)."""
    import importlib.util

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docker_runtime.py")
    spec = importlib.util.spec_from_file_location("bioaf_docker_runtime", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def runtime_section(errors: list[str]) -> dict:
    unknown = {
        "engine": None,
        "api": None,
        "compose": None,
        "storage_driver": None,
        "image_store": "unknown",
        "data_root": None,
    }
    runtime = _docker_runtime()
    info = runtime.parse_info(_run(["docker", "info", "--format", "{{json .}}"]))
    if info is None:
        errors.append("docker_unavailable")
        return unknown
    store = runtime.classify_image_store(info)
    if store == "unknown":
        errors.append("image_store_unrecognized")
    data_root = info.get("DockerRootDir")
    return {
        "engine": _clean(str(info.get("ServerVersion"))),
        "api": _clean(_run(["docker", "version", "--format", "{{.Server.APIVersion}}"])),
        "compose": _clean(_run(["docker", "compose", "version", "--short"])),
        "storage_driver": _clean(str(info.get("Driver", ""))),
        "image_store": store,
        "data_root": data_root if isinstance(data_root, str) and data_root.startswith("/") and len(data_root) < 256 else None,
    }


def _load_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def maintenance_section(state_dir: str) -> dict:
    enrollment = _load_json(os.path.join(state_dir, "maintenance", "enrollment.json")) or {}
    state = enrollment.get("state")
    if state not in ("enrolling", "enrolled", "setup_incomplete", "drift"):
        state = "not_enrolled"
    journal = _load_json(os.path.join(state_dir, "os-upgrade.json"))
    operation = None
    if journal and journal.get("operation_id"):
        operation = {
            key: journal.get(key)
            for key in ("operation_id", "kind", "phase", "target", "stage")
            if isinstance(journal.get(key), (str, int)) or journal.get(key) is None
        }
    return {"enrollment": state, "operation": operation}


def build(policy: dict, state_dir: str) -> dict:
    errors: list[str] = []
    os_fields, eligibility = os_section(policy, errors)
    report = {
        "schema": SCHEMA,
        "checked_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "os": os_fields,
        "eligibility": eligibility,
        "updates": updates_section(policy, state_dir, errors),
        "runtime": runtime_section(errors),
        "maintenance": maintenance_section(state_dir),
    }
    report["errors"] = sorted(set(errors))
    return report


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--policy", required=True)
    args = parser.parse_args(argv)
    policy = json.loads(args.policy)
    report = build(policy, args.state_dir)
    sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
