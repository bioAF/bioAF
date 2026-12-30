"""One Work Node startup sequence for both clouds (step 11, stage 5.1).

The account, login policy, Git, input staging, output and shutdown handling are rendered once
(``app.adapters.work_nodes.startup``); only the storage commands differ by provider. GCP's script is
the reference: it is byte-identical to the golden file recorded before the two renderers were
merged. EC2's differs from it only in its storage commands and the storage name in messages.
"""

from pathlib import Path

GOLDEN = Path(__file__).parent / "data" / "work_node_startup"

SPEC = {
    "session_id": 42,
    "user_id": 3,
    "session_credentials": {"username": "scientist", "password_hash": "$2b$12$" + "h" * 53},
    "ssh_private_key": "-----BEGIN RSA PRIVATE KEY-----\nMIIfake\n-----END RSA PRIVATE KEY-----",
    "ssh_public_key": "ssh-rsa AAAAgit scientist@example.org",
    "login_public_key": "ssh-rsa AAAAlogin scientist@example.org",
    "ssh_policy": {"revision": 2, "ranges": ["203.0.113.0/24"]},
    "sync_public_key": "ssh-ed25519 AAAAsync bioaf-sync",
    "host_private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nfakehost\n-----END OPENSSH PRIVATE KEY-----",
    "host_public_key": "ssh-ed25519 AAAAhost",
    "heartbeat_token": "t" * 43,
    "github_repos": [
        {"git_ssh_url": "git@github.com:lab/analysis.git", "display_name": "analysis"},
        {"git_ssh_url": "ssh://git@git.example.org:2222/lab/tools.git", "display_name": "it's tools"},
    ],
    "git_untrusted_hosts": ["git.example.org:2222"],
    "working_bucket": "bioaf-working",
    "conda_env_name": "bioaf-work",
    "environment_label": "Bench Env v1.2",
}


def _spec(scheme: str) -> dict:
    return {
        **SPEC,
        "input_files": [
            {"file_id": 1, "gcs_uri": f"{scheme}://bioaf-raw/run 1/a.fastq.gz", "relative_path": "run 1/a.fastq.gz"},
            {"file_id": 2, "gcs_uri": f"{scheme}://bioaf-raw/b[1].txt", "relative_path": "b[1].txt"},
        ],
    }


def test_the_gcp_script_is_byte_identical_to_the_recorded_reference():
    from app.adapters.work_nodes.gce import _build_startup_script

    assert _build_startup_script(_spec("gs")) == (GOLDEN / "gce.sh").read_text()


def test_the_ec2_script_matches_its_recorded_output():
    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script

    assert _build_ec2_startup_script(_spec("s3")) == (GOLDEN / "ec2.sh").read_text()


def test_the_two_scripts_differ_only_in_storage_commands_and_names():
    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script
    from app.adapters.work_nodes.gce import _build_startup_script

    storage = ("gsutil", "gs://", "GCS", "gcs", "aws s3", "s3://", "S3", "storage.googleapis")

    def rest(script: str) -> list[str]:
        lines = script.splitlines()
        # The input copies are each provider's own command (GCE's includes a multi-line verified fetch).
        start, end = lines.index("mkdir -p /data") + 1, lines.index("# 5. Create output and scratch directories")
        lines = lines[:start] + lines[end:]
        return [line for line in lines if not any(word in line for word in storage)]

    assert rest(_build_startup_script(_spec("gs"))) == rest(_build_ec2_startup_script(_spec("s3")))


def test_the_shutdown_capture_never_follows_links_on_either_cloud():
    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script
    from app.adapters.work_nodes.gce import _build_startup_script

    for script, sync in (
        (_build_startup_script(_spec("gs")), " -m rsync -r -e /outputs "),
        (_build_ec2_startup_script(_spec("s3")), "aws s3 sync --no-follow-symlinks "),
    ):
        shutdown = script.split("cat > /usr/local/bin/bioaf-shutdown-sync.sh << 'SYNCEOF'", 1)[1].split("SYNCEOF", 1)[0]
        assert "[ ! -L /outputs ]" in shutdown  # a linked /outputs is another tree: not captured
        assert sync in shutdown
        assert "find -P /home" in shutdown and "-type f" in shutdown


def test_the_shutdown_capture_tags_every_object_it_writes_on_either_cloud():
    """Only a tagged object is registered as a late write; a retired transfer's leftovers carry no tags."""
    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script
    from app.adapters.work_nodes.gce import _build_startup_script

    gcs_tags = "-h x-goog-meta-bioaf-capture:shutdown -h x-goog-meta-bioaf-capture-session:42"
    s3_tags = "--metadata bioaf-capture=shutdown,bioaf-capture-session=42"
    for script, sync, each in (
        (_build_startup_script(_spec("gs")), f"gsutil {gcs_tags} -m rsync -r -e /outputs ", f"gsutil {gcs_tags} cp "),
        (
            _build_ec2_startup_script(_spec("s3")),
            f"aws s3 sync --no-follow-symlinks {s3_tags} /outputs ",
            f"aws s3 cp {s3_tags} ",
        ),
    ):
        shutdown = script.split("cat > /usr/local/bin/bioaf-shutdown-sync.sh << 'SYNCEOF'", 1)[1].split("SYNCEOF", 1)[0]
        assert sync in shutdown
        assert each in shutdown
