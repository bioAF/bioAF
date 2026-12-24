"""One connected Work Node success case on each backend (step 11, stage 7).

Build and rebuild a conda Work Node version, launch the rebuilt version through the API with a registered
input, observe readiness, check the SSH identity and input staging the VM was given, receive a report,
produce nested outputs and Stop, then follow the same session through confirmed release, File
registration and relocation, and read the bytes back through the registered Files. Real service, database
and adapter code throughout. Nothing is reseeded between steps.

Only external systems are replaced: the build services and cloud APIs (doubles), the node's sshd (an
in-process SSH server holding the node's own host key and authorizing only the backend's sync key, so the
product's pinned, key-authenticated connection runs for real), the node's provider CLI (shims over the
local-mode object store) and object storage (each cloud's own storage adapter in local mode). Input staging
is checked by running the delivered startup script's staging block and reading the staged bytes.
"""

import asyncio
import contextlib
import gzip
import hashlib
import json
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select, text

import app.platform.cloud_provider as cp
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.adapters.storage.local_fs import LocalObjectFilesystem
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.file import File
from app.models.notebook_session import ComputeSession
from app.services.environment_build_service import EnvironmentBuildService
from app.services.environment_service import EnvironmentService
from app.settings_contract import ComputeMode
from tests import test_work_nodes as _work_node_suite
from tests.support.mode_adapters import build_mode_adapter
from tests.support.work_node_clouds import FakeEc2, FakeGce, patch_gce
from tests.test_work_node_image_build import Cloud as BuildCloud

seed_session_credentials = _work_node_suite.seed_session_credentials
seed_platform_config = _work_node_suite.seed_platform_config

ACCOUNT, REGION, PROJECT = "111122223333", "us-west-1", "bioaf-test"


async def _seed(session, **kv):
    for k, v in kv.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": k, "v": v},
        )
    await session.commit()


async def _configure(session, cloud):
    common = {"working_bucket_name": "bioaf-working", "results_bucket_name": "bioaf-results"}
    if cloud == "aws":
        await _seed(
            session,
            cloud_provider="aws",
            aws_account_id=ACCOUNT,
            aws_region=REGION,
            aws_codebuild_project="bioaf-image-build",
            aws_work_node_subnet_id="subnet-a",
            aws_work_node_subnets=json.dumps(
                {"version": 1, "vpc_id": "vpc-1", "subnets": [{"id": "subnet-a", "availability_zone": "us-west-1a"}]}
            ),
            aws_work_node_security_group_id="sg-1",
            aws_work_node_instance_profile="bioaf-work-node",
            **common,
        )
        await cp.load_resolved_backends(session)
    else:
        await _seed(
            session,
            gcp_project_id=PROJECT,
            gcp_region="us-central1",
            gcp_zone="us-central1-b",
            gcp_service_account_email="sa@bioaf-test.iam.gserviceaccount.com",
            notebook_runner_sa_email="runner@bioaf-test.iam.gserviceaccount.com",
            **common,
        )


async def _build(session, builds: BuildCloud, user, env, version, image_id: str) -> None:
    for p in builds.patches():
        p.start()
    try:
        build_id = await EnvironmentBuildService.build_version(
            session, user.organization_id, user.id, env.id, version.id
        )
        builds.status[build_id] = "SUCCEEDED" if builds.name == "aws" else "SUCCESS"
        builds.produce(builds.submissions[-1], image_id=image_id, owner=ACCOUNT if builds.name == "aws" else PROJECT)
        await EnvironmentBuildService.poll_in_progress_builds(session)
    finally:
        patch.stopall()
    await session.refresh(version)
    assert version.status == "ready" and (version.vm_image or {})["image_id"] == image_id


NODE_ADDRESS = "34.0.0.9"


def _at_the_node_host(host, real):
    """The product's SSH call, aimed at the node host: only ever the node's recorded public address."""

    async def call(address, **kwargs):
        assert address == NODE_ADDRESS
        return await real("127.0.0.1", port=host.port, **kwargs)

    return call


def _run_staging(script: str, data_dir, env: dict) -> None:
    """Run the startup script's input staging block (section 4) with /data at ``data_dir``."""
    import subprocess

    import getpass
    import re

    block = script.split("# 4. Copy input files", 1)[1].split("# 5. ", 1)[0]
    block = "\n".join(block.splitlines()[1:]).replace("/data", str(data_dir))
    # The staging ends by giving the scientist the inputs; that account is created earlier in the real
    # script (useradd), so here the files are given to the user running the test.
    assert re.search(r"^chown -R \S+:\S+ ", block, re.M)
    block = re.sub(r"^chown -R \S+:\S+ ", f"chown -R {getpass.getuser()} ", block, flags=re.M)
    done = subprocess.run(["bash", "-ec", block], env={**__import__("os").environ, **env}, capture_output=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["gcp", "aws"])
async def test_one_work_node_from_build_to_registered_outputs(
    client, session, comp_bio_token, comp_bio_user, seed_session_credentials, seed_platform_config, tmp_path, cloud
):
    from app.database import async_session_factory
    from app.services import work_node_copy, work_node_lifecycle, work_node_stop
    from app.services.work_node_reports import report_round

    await _configure(session, cloud)
    try:
        # -- Build, then rebuild ----------------------------------------------------------------------
        env = Environment(
            name="Bench Env",
            organization_id=comp_bio_user.organization_id,
            created_by_user_id=comp_bio_user.id,
            environment_type="work_node",
            visibility="team",
        )
        session.add(env)
        await session.flush()
        version = EnvironmentVersion(
            environment_id=env.id,
            version_number=1,
            build_number=1,
            status="draft",
            definition_format="conda",
            definition_content="name: bench\nchannels: [conda-forge]\ndependencies: [python=3.12]\n",
            created_by_user_id=comp_bio_user.id,
        )
        session.add(version)
        await session.commit()
        builds = BuildCloud(cloud)
        first_image, rebuilt_image = ("ami-0aaa", "ami-0bbb") if cloud == "aws" else ("1001", "1002")
        await _build(session, builds, comp_bio_user, env, version, first_image)
        rebuilt = await EnvironmentService.rebuild_version(
            session, comp_bio_user.organization_id, comp_bio_user.id, env.id, version.id
        )
        await session.commit()
        await _build(session, builds, comp_bio_user, env, rebuilt, rebuilt_image)
        rebuilt_name = (rebuilt.vm_image or {})["image_name"]

        # -- A registered input in the working store --------------------------------------------------
        scheme = "s3" if cloud == "aws" else "gs"
        store = (S3StorageProvider if cloud == "aws" else GcsStorageProvider)(mode=ComputeMode.LOCAL)
        fs = LocalObjectFilesystem(str(tmp_path / "objects"), store._parse_uri, store.build_uri)
        root = tmp_path / "outputs"
        root.mkdir()
        input_uri = f"{scheme}://bioaf-raw/runs/sample one.fastq.gz"
        input_bytes = b"@r1\nACGTN\n+\nIIIII\n"
        with patch.object(store, "_local_fs", lambda: fs):
            await store.write_bytes(input_uri, input_bytes)
        input_file = File(
            organization_id=comp_bio_user.organization_id,
            filename="sample one.fastq.gz",
            storage_uri=input_uri,
            size_bytes=len(input_bytes),
            file_type="fastq",
            uploader_user_id=comp_bio_user.id,
            source_type="upload",
        )
        session.add(input_file)
        await session.commit()

        # -- The cloud and the node ------------------------------------------------------------------
        fake: Any
        if cloud == "aws":
            fake = FakeEc2()
            fake.images.append(
                {
                    "ImageId": rebuilt_image,
                    "Name": rebuilt_name,
                    "State": "available",
                    "OwnerId": ACCOUNT,
                    "Public": False,
                }
            )
            from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider

            adapter = build_mode_adapter(
                Ec2WorkNodeProvider, session_factory=async_session_factory, mode=ComputeMode.KUBERNETES
            )
            cloud_patches = [patch.object(adapter, "_client", return_value=fake)]
        else:
            from google.cloud import compute_v1

            from app.adapters.work_nodes.gce import GCEWorkNodeProvider

            fake = FakeGce(project=PROJECT, default_image_id=str(rebuilt_image))
            adapter = build_mode_adapter(
                GCEWorkNodeProvider, session_factory=async_session_factory, mode=ComputeMode.KUBERNETES
            )
            image = compute_v1.Image()
            image.id, image.name, image.status = int(rebuilt_image), rebuilt_name, "READY"
            images = MagicMock()
            images.get_iam_policy.return_value = compute_v1.Policy()  # not shared
            images.get.return_value = image
            cloud_patches = [
                *patch_gce(fake, adapter),
                patch("google.cloud.compute_v1.ImagesClient", return_value=images),
            ]
        from app.adapters.work_nodes import node_ssh
        from app.adapters.work_nodes.node_ssh import generate_node_identity
        from tests.support.work_node_host import NodeHost, cli_shims

        identity = generate_node_identity()
        node_env = cli_shims(tmp_path / "cli", objects=str(tmp_path / "objects"), outputs=str(root))
        host = NodeHost()
        await host.start(identity, node_env)
        from app.platform import cloud_provider

        real_backend = cloud_provider.backend_for
        with contextlib.ExitStack() as stack:
            for p in [
                *cloud_patches,
                patch(
                    "app.platform.cloud_provider.backend_for",
                    side_effect=lambda cap: (
                        ("ec2" if cloud == "aws" else "gce") if cap == "work_node" else real_backend(cap)
                    ),
                ),
                patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
                patch("app.services.work_node_reports.get_work_node_adapter", return_value=adapter),
                patch.object(work_node_lifecycle, "READINESS_INTERVAL", 0.01),
                patch.object(store, "_local_fs", lambda: fs),
                patch("app.adapters.registry.get_storage_adapter", return_value=store),
                # This launch's node identity is known to the node host (its sshd holds the host key).
                patch("app.services.work_node_service.generate_node_identity", return_value=identity),
                patch.object(
                    work_node_stop,
                    "run_node_command",
                    side_effect=_at_the_node_host(host, node_ssh.run_node_command),
                ),
                patch(
                    "app.services.work_node_contact.read_node_report",
                    side_effect=_at_the_node_host(host, node_ssh.read_node_report),
                ),
                patch.object(work_node_stop, "OUTPUTS", str(root)),
                patch.object(work_node_stop, "NODE_PYTHON", sys.executable),
                patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0),
                patch.object(work_node_copy, "RECORD_DIR", str(tmp_path / "ops")),
            ]:
                stack.enter_context(p)

            # -- Launch the rebuilt version through the API ----------------------------------------------
            response = await client.post(
                "/api/v1/work-nodes/sessions",
                json={
                    "environment_version_id": rebuilt.id,
                    "machine_type": "n2-standard-4",
                    "input_file_ids": [input_file.id],
                },
                headers={"Authorization": f"Bearer {comp_bio_token}"},
            )
            assert response.status_code == 200, response.text
            node_id = response.json()["id"]
            async with async_session_factory() as db:
                node = await db.get(ComputeSession, node_id)
            assert node.status == "starting" and node.gce_instance_name

            # The VM boots the rebuilt image with this launch's server identity and the registered input.
            if cloud == "aws":
                (request,) = fake.requests()
                assert request["ImageId"] == rebuilt_image
                script = gzip.decompress(request["UserData"]).decode()
                tags = {t["Key"]: t["Value"] for t in request["TagSpecifications"][0]["Tags"]}
                from app.platform.ssh_fingerprint import key_fingerprint

                assert tags["bioaf-host-key-sha256"] == key_fingerprint(node.host_public_key)
                fake.boot(node.gce_instance_name, NODE_ADDRESS)
            else:
                (insert,) = fake.inserts()
                resource = insert["instance"]
                assert resource.disks[0].initialize_params.source_image.endswith(f"/images/{rebuilt_name}")
                items = {i.key: i.value for i in resource.metadata.items}
                script = items["startup-script"]
                assert items["bioaf-host-public-key"] == node.host_public_key
                fake.boot(node.gce_zone, node.gce_instance_name, NODE_ADDRESS)
            assert node.host_public_key == identity.host_public_key
            assert identity.host_public_key.split()[1] in script  # installed as the server's own key
            assert identity.sync_public_key.split()[1] in script  # the only key bioaf-sync accepts
            # The staging the VM runs at boot puts the registered input's bytes under /data.
            _run_staging(script, tmp_path / "data", node_env)
            assert (tmp_path / "data" / "uploads" / "sample one.fastq.gz").read_bytes() == input_bytes

            for task in [t for t in asyncio.all_tasks() if t.get_name() == "bioaf:work-node-readiness"]:
                await asyncio.wait_for(task, 5)
            async with async_session_factory() as db:
                node = await db.get(ComputeSession, node_id)
            assert node.status == "running" and node.access_url.endswith("@34.0.0.9:22")
            assert node.heartbeat_at is None

            # -- A report from the node ------------------------------------------------------------------
            # Over the real verified connection: the host key pinned to this launch, the sync key authenticated.
            await report_round(async_session_factory)
            async with async_session_factory() as db:
                node = await db.get(ComputeSession, node_id)
            assert node.heartbeat_at is not None
            assert node_ssh.report_command() in host.commands

            # -- Nested outputs, then Stop ---------------------------------------------------------------
            outputs = {
                "results/counts.csv": b"gene,count\nA,3\n",
                "results/plots/umap.png": bytes(range(256)) * 30,
                "notes.txt": b"",
            }
            for rel, data in outputs.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(data)
            stopped = await client.post(
                f"/api/v1/work-nodes/sessions/{node_id}/stop", headers={"Authorization": f"Bearer {comp_bio_token}"}
            )
            assert stopped.status_code == 200 and stopped.json()["status"] == "stopped", stopped.text

        # -- Confirmed release, registration, relocation, bytes ----------------------------------------
        async with async_session_factory() as db:
            node = await db.get(ComputeSession, node_id)
            files = (await db.execute(select(File).where(File.source_notebook_session_id == node_id))).scalars().all()
        assert node.sync_private_key is None and node.stopped_at is not None
        save = (node.provider_metadata or {})["stop"]["save"]
        assert sorted(f["path"] for f in save["files"]) == sorted(outputs)
        assert (node.provider_metadata or {})["file_work"]["state"] == "late"  # late captures still reconciled
        with patch.object(store, "_local_fs", lambda: fs):
            registered = {f.storage_uri.split("/outputs/", 1)[-1]: f for f in files}
            assert sorted(registered) == sorted(outputs)
            for rel, data in outputs.items():
                file = registered[rel]
                assert file.storage_uri.startswith(f"{scheme}://bioaf-results/sessions/{node_id}/outputs/")
                assert (
                    hashlib.sha256(await store.read_bytes(file.storage_uri)).digest() == hashlib.sha256(data).digest()
                )
        # The save ran on the node through the provider's own sync command.
        assert any(("aws s3 sync" if cloud == "aws" else "gsutil -m rsync") in c for c in host.commands)
        if cloud == "aws":
            assert [c for c in fake.calls if c[0] == "terminate_instances"]
        else:
            assert [c for c in fake.calls if c[0] == "delete"]
        host.close()
    finally:
        cp.reset_resolved_backends()
