"""The one Work Node startup sequence for both clouds (step 11, stage 5.1).

Account, login policy, Git keys and clones, input staging under ``/data``, ``/outputs`` and
``/scratch``, the backend sync account, the best-effort shutdown capture, conda, MOTD, the report
token and ownership are rendered here once. Only the storage commands differ by provider and come
from its ``StartupTooling``: the GCE renderer passes gsutil commands (with the verified JSON API
fallback for names gsutil cannot represent), the EC2 renderer aws s3 commands.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable
from dataclasses import dataclass

from app.adapters.work_nodes.node_ssh import host_key_install_lines
from app.adapters.work_nodes.sshd_policy import sshd_policy_install_lines
from app.platform.git_trust import (
    LEGACY_UNVERIFIED_OPTIONS,
    STRICT_OPTIONS,
    github_known_hosts,
    ssh_host,
    write_known_hosts_lines,
)
from app.platform.shell_args import ShellExpr, safe_relative_path, shell_word

# The loop variable `find -exec sh -c '...' sh {} +` binds each found name to.
EACH_FILE = ShellExpr('"$f"')


@dataclass(frozen=True)
class StartupTooling:
    """A provider's storage commands for the startup script."""

    label: str  # the storage's name in messages ("GCS", "S3")
    tool: str  # the CLI the sync account runs ("gsutil", "aws s3")
    scheme: str  # the URI scheme ("gs", "s3")
    copy_in: Callable[[str, str], str]  # (uri, dest path) -> one shell command
    # (local dir, prefix, metadata) -> one shell command writing each object with ``metadata``
    sync_out: Callable[[str, str, dict[str, str]], str]
    # (prefix, metadata) -> the per-file copy `find -exec sh -c` runs
    capture_each: Callable[[str, dict[str, str]], str]
    # (uri, dest path, recorded version) -> a copy of exactly that version, failing when it is gone (the
    # storage BAL's ``cli_copy_in_version``)
    copy_in_version: Callable[[str, str, str], str] | None = None
    # Shell lines rendered once before the first exact-version copy (the BAL's shared helper)
    copy_in_version_setup: Callable[[], str] | None = None


def render_startup_script(vm_spec: dict, tooling: StartupTooling) -> str:
    """The VM startup script for a work node spec (the Packer-built image already has conda, sshd and the
    provider's storage CLI; this configures the user session)."""
    creds = vm_spec.get("session_credentials", {})
    username = creds.get("username", "bioaf")
    password_hash = creds.get("password_hash", "")
    home_dir = f"/home/{username}"

    ssh_private_key = vm_spec.get("ssh_private_key", "")
    ssh_public_key = vm_spec.get("ssh_public_key", "")
    heartbeat_token = vm_spec.get("heartbeat_token", "")
    github_repos = vm_spec.get("github_repos", [])
    input_files = vm_spec.get("input_files", [])
    working_bucket = vm_spec.get("working_bucket", "")
    session_id = vm_spec.get("session_id", 0)
    env_name = vm_spec.get("conda_env_name", "base")
    env_label = vm_spec.get("environment_label", "")

    lines = [
        "#!/bin/bash",
        "# Log all output for debugging",
        "exec > >(tee -a /var/log/bioaf-startup.log) 2>&1",
    ]
    host_private_key = vm_spec.get("host_private_key", "")
    host_public_key = vm_spec.get("host_public_key", "")
    if host_private_key and host_public_key:
        lines += host_key_install_lines(host_private_key, host_public_key)
    lines += [
        "",
        "# 1. Create PAM user with session credentials",
        f"useradd -m -d {home_dir} -s /bin/bash {username} || true",
    ]

    if password_hash.startswith("$2"):
        lines.append(f"echo '{username}:{password_hash}' | chpasswd -e")
    else:
        lines.append(f"echo '{username}:{password_hash}' | chpasswd")

    # 1b. Account-scoped SSH login policy (plan 03B, D03-5); no global password override.
    ssh_policy = vm_spec.get("ssh_policy") or {}
    lines += sshd_policy_install_lines(username, list(ssh_policy.get("ranges") or []))

    # 2. SSH keys for GitHub
    if ssh_private_key:
        escaped_key = ssh_private_key.replace("'", "'\\''")
        lines += [
            "",
            "# 2. SSH keys for GitHub",
            f"mkdir -p {home_dir}/.ssh",
            f"printf '%s\\n' '{escaped_key}' > {home_dir}/.ssh/id_rsa",
            f"chmod 600 {home_dir}/.ssh/id_rsa",
        ]
        # Git server trust: shipped GitHub keys plus operator-approved hosts, never a key scan.
        lines += write_known_hosts_lines(
            f"{home_dir}/.ssh/known_hosts", vm_spec.get("git_known_hosts") or github_known_hosts()
        )
        if ssh_public_key:
            escaped_pub = ssh_public_key.replace("'", "'\\''")
            lines.append(f"printf '%s\\n' '{escaped_pub}' > {home_dir}/.ssh/id_rsa.pub")
        lines.append(f"chown -R {username}:{username} {home_dir}/.ssh")

    # 2b. The user's own login key (plan 03B, D03-6): only this user's public key, in their own
    # authorized_keys, with sshd's required ownership and permissions.
    login_public_key = (vm_spec.get("login_public_key") or "").strip()
    if login_public_key:
        safe_login = login_public_key.replace("'", "")
        lines += [
            "",
            "# 2b. The user's login key",
            f"mkdir -p {home_dir}/.ssh",
            f"printf '%s\\n' '{safe_login}' > {home_dir}/.ssh/authorized_keys",
            f"chmod 700 {home_dir}/.ssh",
            f"chmod 600 {home_dir}/.ssh/authorized_keys",
            f"chown -R {username}:{username} {home_dir}/.ssh",
        ]

    # 3. Clone GitHub repos
    if github_repos:
        lines += [
            "",
            "# 3. Clone GitHub repos",
            f"mkdir -p {home_dir}/repos",
        ]
        untrusted = set(vm_spec.get("git_untrusted_hosts") or [])
        strict = STRICT_OPTIONS.format(path=f"{home_dir}/.ssh/known_hosts")
        for repo in github_repos:
            url = repo["git_ssh_url"]
            name = repo["display_name"]
            safe_name = name.replace("'", "'\\''")
            safe_url = url.replace("'", "'\\''")
            host = ssh_host(url)
            # A custom host with no approved key keeps its previous behavior for this repository only
            # (plan 03C deferral; reported to operators). Everything else is verified.
            options = LEGACY_UNVERIFIED_OPTIONS if host and f"{host[0]}:{host[1]}" in untrusted else strict
            lines.append(
                f"cd {home_dir}/repos && "
                f"GIT_SSH_COMMAND='ssh {options} -i {home_dir}/.ssh/id_rsa' "
                f"git clone '{safe_url}' '{safe_name}' || "
                f"echo 'Warning: failed to clone {safe_name}'"
            )
        lines.append(f"chown -R {username}:{username} {home_dir}/repos")

    # 4. Copy input files from object storage
    if input_files:
        lines += [
            "",
            f"# 4. Copy input files from {tooling.label}",
            "mkdir -p /data",
        ]
        if tooling.copy_in_version_setup is not None and any(f.get("version") for f in input_files):
            setup = tooling.copy_in_version_setup()
            if setup:
                lines.append(setup)  # once, however many inputs are staged
        for input_file in input_files:
            # Every operand is one quoted literal (a filename is data, never shell) and the path
            # cannot leave /data. The provider's copy command (``tooling.copy_in``) handles names its
            # CLI cannot represent.
            rel_path = safe_relative_path(input_file["relative_path"])
            dest_path = f"/data/{rel_path}"
            version = input_file.get("version")
            if version and tooling.copy_in_version is not None:
                fetch = tooling.copy_in_version(input_file["gcs_uri"], dest_path, version)
            else:
                fetch = tooling.copy_in(input_file["gcs_uri"], dest_path)
            lines.append(
                f"mkdir -p {shell_word(posixpath.dirname(dest_path))} && "
                + fetch
                + f" || echo {shell_word('Warning: failed to copy ' + rel_path)}"
            )
        # The inputs stay root's (the script runs as root at every boot, so the scientist never controls what
        # it later writes into); everyone may read them and traverse their directories, nobody else may write.
        lines.append("chmod -R u=rwX,go=rX /data")

    # 5. Create output and scratch directories
    lines += [
        "",
        "# 5. Create output and scratch directories",
        "mkdir -p /outputs /scratch",
        f"chown {username}:{username} /outputs /scratch",
    ]

    # 6. Create bioaf-sync user for backend SSH access (output sync at stop)
    sync_public_key = vm_spec.get("sync_public_key", "")
    if sync_public_key:
        lines += [
            "",
            "# 6. Create bioaf-sync user for output sync",
            "useradd -r -m -s /bin/bash bioaf-sync || true",
            "mkdir -p /home/bioaf-sync/.ssh",
            f"echo '{sync_public_key}' > /home/bioaf-sync/.ssh/authorized_keys",
            "chmod 700 /home/bioaf-sync/.ssh",
            "chmod 600 /home/bioaf-sync/.ssh/authorized_keys",
            "chown -R bioaf-sync:bioaf-sync /home/bioaf-sync/.ssh",
            f"# Allow bioaf-sync to read /outputs/ and run {tooling.tool}",
            "usermod -aG root bioaf-sync 2>/dev/null || true",
        ]

    # 7. Install shutdown sync service (fallback for unclean stops)
    if working_bucket and session_id:
        from app.adapters.models import shutdown_capture_metadata

        tags = shutdown_capture_metadata(int(session_id))
        output_prefix = f"{tooling.scheme}://{working_bucket}/sessions/{session_id}/outputs/"
        scripts_prefix = f"{tooling.scheme}://{working_bucket}/sessions/{session_id}/scripts/"
        lines += [
            "",
            "# 6. Install shutdown sync service",
            "cat > /usr/local/bin/bioaf-shutdown-sync.sh << 'SYNCEOF'",
            "#!/bin/bash",
            # Best effort, and never through a link: a linked /outputs or a linked file is another tree.
            'if [ -d /outputs ] && [ ! -L /outputs ] && [ "$(ls -A /outputs)" ]; then',
            f"  {tooling.sync_out('/outputs', output_prefix, tags)}",
            "fi",
            f"find -P /home -maxdepth 4 "
            r"\( -name '*.ipynb' -o -name '*.Rmd' -o -name '*.R' -o -name '*.py' \) "
            f"-type f "
            f"-exec sh -c {shell_word(tooling.capture_each(scripts_prefix, tags))} sh {{}} +",
            "SYNCEOF",
            "chmod +x /usr/local/bin/bioaf-shutdown-sync.sh",
            "",
            "cat > /etc/systemd/system/bioaf-shutdown-sync.service << 'SVCEOF'",
            "[Unit]",
            "Description=bioAF output sync on shutdown",
            "DefaultDependencies=no",
            "Before=shutdown.target reboot.target halt.target",
            "",
            "[Service]",
            "Type=oneshot",
            "ExecStart=/usr/local/bin/bioaf-shutdown-sync.sh",
            "TimeoutStartSec=300",
            "",
            "[Install]",
            "WantedBy=halt.target reboot.target shutdown.target",
            "SVCEOF",
            "systemctl daemon-reload",
            "systemctl enable bioaf-shutdown-sync.service",
        ]

    # 7. Activate conda env in user's shell
    if env_name and env_name != "base":
        lines += [
            "",
            "# 6. Activate conda environment",
            f"echo 'source /opt/conda/etc/profile.d/conda.sh && conda activate {env_name}' >> {home_dir}/.bashrc",
        ]

    # 7. Generate MOTD
    repo_names = ", ".join(r["display_name"] for r in github_repos) if github_repos else "(none)"
    file_count = len(input_files)
    lines += [
        "",
        "# 7. Generate MOTD",
        "cat > /etc/motd << 'MOTD_EOF'",
        "",
        "=== bioAF Work Node ===",
        "",
        f"  Input data:     /data/                    (copied from {tooling.label} at boot)",
        f"  Your repos:     {home_dir}/repos/          (cloned from GitHub)",
        f"  Output files:   /outputs/                  (synced to {tooling.label} on stop)",
        "  Scratch space:  /scratch/                  (LOST on stop)",
        "",
        f"  Environment:    {env_label}",
        f"  Repos:          {repo_names}",
        f"  Input files:    {file_count} file(s)",
        "",
        "MOTD_EOF",
    ]

    # 8. Heartbeat token
    if heartbeat_token:
        lines += [
            "",
            "# 8. Heartbeat token (kept for existing clients; the backend reads reports over SSH)",
            "mkdir -p /etc/bioaf",
            f"echo '{heartbeat_token}' > /etc/bioaf/token",
        ]

    # 9. Ownership
    lines += [
        "",
        "# 9. Final ownership",
        f"chown -R {username}:{username} {home_dir}",
    ]

    return "\n".join(lines)
