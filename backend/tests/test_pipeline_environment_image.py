"""A conda pipeline Environment image, built and run: can it save ``/outputs`` on its storage backend?

Opt-in, because it builds two real images (``BIOAF_PIPELINE_IMAGE_TESTS=1``; needs Docker with
``linux/amd64``). The contexts are the real ones ``_upload_version_build_context`` uploads for a
minimal user definition with no storage packages, rendered through the real GCS and S3 adapters.
Each Job command is the real ``CustomPipelineService._build_entrypoint_wrapper`` run the way
Kubernetes runs it (entrypoint overridden, ``/bin/sh -c``, an empty ``/outputs`` volume, as root).

The storage endpoints are controlled stand-ins on a private Docker network with test credentials
only: moto (S3 API, IAM authentication enforced, so a wrong key is a real denial) and
fake-gcs-server (JSON API, no authentication, so a GCS save is made to fail with a missing bucket).
Saved objects are read back independently and compared by key and bytes.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("BIOAF_PIPELINE_IMAGE_TESTS"),
    reason="builds real pipeline images; set BIOAF_PIPELINE_IMAGE_TESTS=1 (needs Docker, linux/amd64)",
)

PLATFORM = "linux/amd64"
MOTO = "motoserver/moto:5.1.18@sha256:c99ea4ab0881e1d95af5601c2cd42ef4dac15eefdf6597532c59d9631068818a"
FAKE_GCS = "fsouza/fake-gcs-server:1.52.2@sha256:d47b4cf8b87006cab8fbbecfa5f06a2a3c5722e464abddc0d107729663d40ec4"
ENV_NAME = "qa-minimal"
MINIMAL_YML = f"name: {ENV_NAME}\nchannels:\n  - conda-forge\ndependencies:\n  - python=3.12\n"
BUCKET = "bioaf-results-test"
REFERENCES = "bioaf-references-test"
BACKENDS = ("gcs", "s3")
OTHER = {"gcs": "s3", "s3": "gcs"}


def _docker(*args: str, check: bool = True, timeout: int = 1800, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout, **kwargs)


def _adapter(backend: str):
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    return {"gcs": GcsStorageProvider, "s3": S3StorageProvider}[backend](mode=ComputeMode.KUBERNETES)


def render_context(backend: str, directory: Path) -> Path:
    """Extract the archive the build would upload for this backend into ``directory``."""
    from app.services import environment_build_service as ebs

    storage = _adapter(backend)
    uploaded: dict[str, bytes] = {}

    async def upload(uri, body, content_type=None):
        uploaded["archive"] = body.getvalue()

    @contextlib.asynccontextmanager
    async def admitted(_operation):
        yield

    version = SimpleNamespace(
        id=7,
        environment_id=3,
        version_number=1,
        build_number=1,
        definition_format="conda",
        definition_content=MINIMAL_YML,
    )
    attempt = ebs.BuildContextAttempt(
        organization_id=1, environment_id=3, version_id=7, version_number=1, build_number=1
    )
    with (
        patch("app.services.storage_write_admission.background_write", admitted),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch.object(type(storage), "upload_file", AsyncMock(side_effect=upload)),
    ):
        asyncio.run(
            ebs._upload_version_build_context(None, "bioaf-working", version, "QA Env", "pipeline", attempt=attempt)
        )
    directory.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(uploaded["archive"]), mode="r:gz") as tar:
        tar.extractall(directory, filter="data")
    return directory


def wrapper(backend: str, entrypoint: str, output_uri: str) -> str:
    from app.services.custom_pipeline_service import CustomPipelineService

    with patch("app.adapters.registry.get_storage_adapter", return_value=_adapter(backend)):
        return CustomPipelineService._build_entrypoint_wrapper(entrypoint_command=entrypoint, output_uri=output_uri)


@pytest.fixture(scope="module")
def images(tmp_path_factory) -> dict[str, str]:
    if shutil.which("docker") is None or _docker("info", check=False).returncode != 0:
        pytest.fail("BIOAF_PIPELINE_IMAGE_TESTS is set but no Docker daemon is available")
    built: dict[str, str] = {}
    for backend in BACKENDS:
        context = render_context(backend, tmp_path_factory.mktemp(f"context-{backend}"))
        digest = hashlib.sha256((context / "Dockerfile").read_bytes() + (context / "environment.yml").read_bytes())
        tag = f"bioaf-test-pipeline-env-{backend}:{digest.hexdigest()[:16]}"
        _docker("buildx", "build", "--platform", PLATFORM, "--load", "-q", "-t", tag, str(context), timeout=3600)
        built[backend] = tag
    return built


@dataclass
class Result:
    exit_code: int
    output: str


class Stores:
    """The two stand-in storage endpoints and a way to run a Job command against them."""

    def __init__(self, network: str, moto: str, gcs: str, moto_port: int, gcs_port: int, key: dict, workdir: Path):
        self.network, self.moto, self.gcs = network, moto, gcs
        self.moto_url, self.gcs_url = f"http://127.0.0.1:{moto_port}", f"http://127.0.0.1:{gcs_port}"
        self.key, self.workdir = key, workdir

    def _environment(self, backend: str, *, denied: bool) -> list[str]:
        if backend == "s3":
            key_id = "AKIA0DENIED000000000" if denied else self.key["AccessKeyId"]
            values = {
                "AWS_ENDPOINT_URL": f"http://{self.moto}:5000",
                "AWS_DEFAULT_REGION": "us-east-1",
                "AWS_ACCESS_KEY_ID": key_id,
                "AWS_SECRET_ACCESS_KEY": self.key["SecretAccessKey"],
            }
        else:
            values = {
                "CLOUDSDK_API_ENDPOINT_OVERRIDES_STORAGE": f"http://{self.gcs}:4443/",
                "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE": "/w/token",
                "CLOUDSDK_CORE_PROJECT": "bioaf-test",
                "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
            }
        return [arg for name, value in values.items() for arg in ("-e", f"{name}={value}")]

    def shell(self, image: str, script: str, *, backend: str, denied: bool = False, env: dict | None = None) -> Result:
        """Run ``script`` as the Job's main container does: entrypoint overridden, ``/bin/sh -c``."""
        extra = [arg for name, value in (env or {}).items() for arg in ("-e", f"{name}={value}")]
        proc = _docker(
            "run", "--rm", "--platform", PLATFORM, "--network", self.network,
            "--mount", "type=tmpfs,destination=/outputs",
            "-v", f"{self.workdir}:/w:ro",
            *self._environment(backend, denied=denied), *extra,
            "--entrypoint", "/bin/sh", image, "-c", script,
            check=False,
        )  # fmt: skip
        return Result(proc.returncode, proc.stdout + proc.stderr)

    def run(self, image: str, backend: str, entrypoint: str, *, denied: bool = False, bucket: str = BUCKET, env=None):
        prefix = f"projects/1/runs/{uuid.uuid4().hex[:8]}"
        scheme = "s3" if backend == "s3" else "gs"
        result = self.shell(
            image,
            wrapper(backend, entrypoint, f"{scheme}://{bucket}/{prefix}"),
            backend=backend,
            denied=denied,
            env=env,
        )
        return result, prefix

    def objects(self, backend: str, prefix: str) -> dict[str, bytes]:
        """Every object under ``prefix/``, read back through the stand-in's own API, by relative key."""
        found: dict[str, bytes] = {}
        if backend == "s3":
            s3 = self._s3()
            # moto 5.1.18 rejects the signature of a prefixed listing; list the bucket and filter.
            for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
                for item in page.get("Contents", []):
                    if item["Key"].startswith(prefix + "/"):
                        body = s3.get_object(Bucket=BUCKET, Key=item["Key"])["Body"].read()
                        found[item["Key"][len(prefix) + 1 :]] = body
            return found
        query = urllib.parse.urlencode({"prefix": prefix + "/"})
        with urllib.request.urlopen(f"{self.gcs_url}/storage/v1/b/{BUCKET}/o?{query}") as response:
            items = json.load(response).get("items", [])
        for item in items:
            name = urllib.parse.quote(item["name"], safe="")
            with urllib.request.urlopen(f"{self.gcs_url}/storage/v1/b/{BUCKET}/o/{name}?alt=media") as response:
                found[item["name"][len(prefix) + 1 :]] = response.read()
        return found

    def _s3(self):
        import boto3

        return boto3.client(
            "s3",
            endpoint_url=self.moto_url,
            region_name="us-east-1",
            aws_access_key_id=self.key["AccessKeyId"],
            aws_secret_access_key=self.key["SecretAccessKey"],
        )


def _published_port(container: str, port: int) -> int:
    return int(_docker("port", container, str(port)).stdout.strip().rsplit(":", 1)[1])


def _wait(url: str, attempts: int = 60) -> None:
    for _ in range(attempts):
        try:
            urllib.request.urlopen(url, timeout=2).close()
            return
        except urllib.error.HTTPError:
            return
        except OSError:
            time.sleep(1)
    raise RuntimeError(f"{url} did not come up")


@pytest.fixture(scope="module")
def stores(tmp_path_factory):
    import boto3

    suffix = uuid.uuid4().hex[:8]
    network, moto, gcs = f"bioaf-p08-{suffix}", f"bioaf-p08-moto-{suffix}", f"bioaf-p08-gcs-{suffix}"
    workdir = tmp_path_factory.mktemp("stores")
    (workdir / "token").write_text("stand-in-token\n")
    _docker("network", "create", network)
    try:
        # Three unauthenticated requests create the runner's IAM user, key and policy; every later
        # request is authenticated, so a wrong key is refused like a denied role.
        _docker(
            "run", "-d", "--platform", PLATFORM, "--name", moto, "--network", network,
            "-p", "127.0.0.1:0:5000", "-e", "INITIAL_NO_AUTH_ACTION_COUNT=3", MOTO,
        )  # fmt: skip
        _docker(
            "run", "-d", "--platform", PLATFORM, "--name", gcs, "--network", network, "-p", "127.0.0.1:0:4443",
            FAKE_GCS, "-scheme", "http", "-port", "4443", "-public-host", f"{gcs}:4443",
        )  # fmt: skip
        moto_port, gcs_port = _published_port(moto, 5000), _published_port(gcs, 4443)
        _wait(f"http://127.0.0.1:{moto_port}/moto-api/")
        _wait(f"http://127.0.0.1:{gcs_port}/storage/v1/b")
        iam = boto3.client(
            "iam",
            endpoint_url=f"http://127.0.0.1:{moto_port}",
            region_name="us-east-1",
            aws_access_key_id="bootstrap",
            aws_secret_access_key="bootstrap",
        )
        iam.create_user(UserName="pipeline-runner")
        key = iam.create_access_key(UserName="pipeline-runner")["AccessKey"]
        policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]}
        iam.put_user_policy(UserName="pipeline-runner", PolicyName="results", PolicyDocument=json.dumps(policy))
        found = Stores(network, moto, gcs, moto_port, gcs_port, key, workdir)
        for bucket in (BUCKET, REFERENCES):
            found._s3().create_bucket(Bucket=bucket)
            request = urllib.request.Request(
                f"http://127.0.0.1:{gcs_port}/storage/v1/b?project=bioaf-test",
                data=json.dumps({"name": bucket}).encode(),
                headers={"content-type": "application/json"},
            )
            urllib.request.urlopen(request).close()
        yield found
    finally:
        _docker("rm", "-f", moto, gcs, check=False)
        _docker("network", "rm", network, check=False)


# -- the exit and persistence contract ---------------------------------------------------------------------

WRITES = (
    "mkdir -p /outputs/nested/deeper && printf 'alpha' > /outputs/nested/deeper/a.txt"
    " && printf 'dot' > /outputs/.hidden && : > /outputs/zero.bin && printf 'spaced' > '/outputs/a b.txt'"
)
EXPECTED = {"nested/deeper/a.txt": b"alpha", ".hidden": b"dot", "zero.bin": b"", "a b.txt": b"spaced"}
DIAGNOSTIC = "bioAF: pipeline outputs could not be copied to"


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_successful_command_saves_every_file_under_the_run_prefix(images, stores, backend):
    result, prefix = stores.run(images[backend], backend, WRITES)
    assert result.exit_code == 0, result.output
    assert stores.objects(backend, prefix) == EXPECTED


@pytest.mark.parametrize("backend", BACKENDS)
def test_empty_outputs_are_a_successful_save(images, stores, backend):
    result, prefix = stores.run(images[backend], backend, "true")
    assert result.exit_code == 0, result.output
    assert stores.objects(backend, prefix) == {}


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_failed_command_keeps_its_status_and_its_saved_files(images, stores, backend):
    result, prefix = stores.run(images[backend], backend, f"{WRITES} && exit 3")
    assert result.exit_code == 3, result.output
    assert stores.objects(backend, prefix) == EXPECTED


def _refused(stores: Stores, image: str, backend: str, entrypoint: str):
    # S3: a key the endpoint does not know, refused like a denied role. GCS: the stand-in does not
    # authenticate, so the save is refused by a bucket that does not exist.
    if backend == "s3":
        return stores.run(image, backend, entrypoint, denied=True)
    return stores.run(image, backend, entrypoint, bucket="bioaf-missing-bucket")


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_refused_save_fails_a_successful_command(images, stores, backend):
    result, prefix = _refused(stores, images[backend], backend, WRITES)
    assert result.exit_code == 1, result.output
    assert DIAGNOSTIC in result.output
    assert stores.objects(backend, prefix) == {}


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_refused_save_keeps_the_commands_own_failure(images, stores, backend):
    result, _ = _refused(stores, images[backend], backend, f"{WRITES} && exit 3")
    assert result.exit_code == 3, result.output
    assert DIAGNOSTIC in result.output


# A file the CLI cannot store, beside one it can: S3 skips a FIFO (and reports it), GCS refuses a name
# with a line break after copying the rest.
UNSTORABLE = {"s3": "mkfifo /outputs/pipe", "gcs": "printf 'x' > \"$(printf '/outputs/bad\\nname')\""}


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_partial_save_fails_the_run_and_keeps_what_arrived(images, stores, backend):
    result, prefix = stores.run(images[backend], backend, f"printf 'kept' > /outputs/kept.txt && {UNSTORABLE[backend]}")
    assert result.exit_code == 1, result.output
    assert DIAGNOSTIC in result.output
    assert stores.objects(backend, prefix) == {"kept.txt": b"kept"}


@pytest.mark.parametrize("backend", BACKENDS)
def test_an_image_without_the_backends_cli_cannot_save(images, stores, backend):
    """An Environment built before this change on AWS had only the Google CLI: its save fails and
    the run fails. Rebuilding the version is the fix; nothing is rebuilt automatically."""
    result, prefix = stores.run(images[OTHER[backend]], backend, "printf 'x' > /outputs/x.txt")
    assert result.exit_code == 1, result.output
    assert DIAGNOSTIC in result.output
    assert "not found" in result.output
    assert stores.objects(backend, prefix) == {}


LITERAL_NAMES = {
    "gcs": ["-rf", "x#12", "g[1].csv", "s*.txt", "$(touch PWNED)"],
    # moto 5.1.18 miscomputes the SigV4 signature of a key containing [ ] * ( ) or $, so those names
    # are proved for S3 by the recording-CLI tests (test_storage_cli_commands.py), not here.
    "s3": ["-rf", "x#12", "a b.txt"],
}


@pytest.mark.parametrize("backend", BACKENDS)
def test_names_the_cli_could_misread_are_saved_literally(images, stores, backend):
    names = LITERAL_NAMES[backend]
    writes = " && ".join(f"printf %s {json.dumps(n)} > {json.dumps('/outputs/' + n)}" for n in names)
    result, prefix = stores.run(images[backend], backend, writes.replace("$(", "\\$("))
    assert result.exit_code == 0, result.output
    assert stores.objects(backend, prefix) == {n: n.encode() for n in names}


@pytest.mark.parametrize("backend", BACKENDS)
def test_symlinks_in_outputs_are_not_followed(images, stores, backend):
    """A link to a file or directory outside /outputs saves nothing from outside it (inert canaries)."""
    entry = (
        "printf 'CANARY-FILE' > /tmp/canary && ln -s /tmp/canary /outputs/file-link"
        " && mkdir /tmp/elsewhere && printf 'CANARY-DIR' > /tmp/elsewhere/f && ln -s /tmp/elsewhere /outputs/dir-link"
        " && printf 'real' > /outputs/real.txt"
    )
    result, prefix = stores.run(images[backend], backend, entry)
    assert result.exit_code == 0, result.output
    assert stores.objects(backend, prefix) == {"real.txt": b"real"}


# -- the image itself -----------------------------------------------------------------------------------

CLI = {"s3": ("aws", "/usr/local/bin/aws"), "gcs": ("gcloud", "/usr/bin/gcloud")}


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_cli_resolves_outside_the_user_environment(images, stores, backend):
    name, path = CLI[backend]
    plain = stores.shell(images[backend], f"command -v {name}", backend=backend)
    activated = stores.shell(images[backend], f"conda run -n {ENV_NAME} sh -c 'command -v {name}'", backend=backend)
    assert plain.output.strip() == path
    assert activated.output.strip() == path


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_cli_of_the_same_name_in_the_user_environment_takes_precedence(images, stores, backend):
    """Characterization, the same on both clouds: the Job's PATH puts the user's environment first,
    so a definition that installs its own ``aws`` or ``gcloud`` supplies the save command."""
    name, _ = CLI[backend]
    shadow = f"/opt/conda/envs/{ENV_NAME}/bin/{name}"
    result = stores.shell(
        images[backend], f"printf '#!/bin/sh\\n' > {shadow} && chmod +x {shadow} && command -v {name}", backend=backend
    )
    assert result.output.strip() == shadow


def test_the_aws_cli_is_the_pinned_staging_release(images, stores):
    result = stores.shell(images["s3"], "aws --version", backend="s3")
    assert result.output.startswith("aws-cli/2.42.5 ")


def test_the_google_cli_runs_and_reports_its_release(images, stores):
    # The Google CLI comes from Google's signed apt repository at build time (a recorded floating input).
    result = stores.shell(images["gcs"], "gcloud --version", backend="gcs")
    assert result.exit_code == 0 and result.output.startswith("Google Cloud SDK ")


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_image_carries_no_credentials(images, backend):
    config = json.loads(_docker("image", "inspect", images[backend]).stdout)[0]["Config"]
    names = {entry.split("=", 1)[0] for entry in config.get("Env") or []}
    assert not {n for n in names if n.startswith(("AWS_", "GOOGLE_", "CLOUDSDK_AUTH"))}
    history = _docker("history", "--no-trunc", "--format", "{{.CreatedBy}}", images[backend]).stdout
    for marker in ("AKIA", "aws_secret", "private_key", "BEGIN ", "token"):
        assert marker not in history


# -- input staging (the init container that runs before the Job's command) ----------------------------------


def _stage_script(backend: str, specs: list[dict]) -> str:
    from app.services.custom_pipeline_service import CustomPipelineService

    with patch("app.adapters.registry.get_storage_adapter", return_value=_adapter(backend)):
        return " && ".join(CustomPipelineService._build_stage_commands(specs))


def _put(stores: Stores, backend: str, key: str, data: bytes, bucket: str = BUCKET) -> str:
    if backend == "s3":
        stores._s3().put_object(Bucket=bucket, Key=key, Body=data)
        return f"s3://{bucket}/{key}"
    query = urllib.parse.urlencode({"uploadType": "media", "name": key})
    request = urllib.request.Request(f"{stores.gcs_url}/upload/storage/v1/b/{bucket}/o?{query}", data=data)
    urllib.request.urlopen(request).close()
    return f"gs://{bucket}/{key}"


@pytest.mark.parametrize("backend", BACKENDS)
def test_input_staging_copies_files_and_stops_at_the_first_failure(stores, backend):
    """The stage-inputs init container joins its copies with ``&&`` (k8s_manifest), so a failed copy
    fails the init container and Kubernetes never starts the Job's command."""
    image = _adapter(backend).staging_image()
    run = uuid.uuid4().hex[:8]
    present = _put(stores, backend, f"inputs/{run}/present.txt", b"staged bytes")
    missing = present.replace("present.txt", "missing.txt")
    ok = _stage_script(backend, [{"gcs_uri": present, "relative_path": "dir/present.txt"}])
    good = stores.shell(image, f"{ok} && [ \"$(cat /data/dir/present.txt)\" = 'staged bytes' ]", backend=backend)
    assert good.exit_code == 0, good.output
    failing = _stage_script(
        backend,
        [{"gcs_uri": missing, "relative_path": "missing.txt"}, {"gcs_uri": present, "relative_path": "after.txt"}],
    )
    bad = stores.shell(image, f"mkdir -p /data && {{ {failing}; }}; rc=$?; ls /data; exit $rc", backend=backend)
    assert bad.exit_code != 0, bad.output
    assert "after.txt" not in bad.output


# -- conda names are data -------------------------------------------------------------------------------------

INJECTING_NAMES = [
    'qa"]\nRUN\techo\tINJECTED-BY-NAME\n#',
    'qa"]\nRUN\techo\tINJECTED-BY-NAME\n#"',
    "qa\nRUN\techo\tINJECTED-BY-NAME\n#",
]


@pytest.mark.parametrize("name", INJECTING_NAMES, ids=["closing-json", "balanced-quote", "bare-newline"])
def test_a_conda_name_cannot_add_a_build_step(tmp_path, name):
    """The name reaches the Dockerfile's SHELL (JSON) and ENV lines. Conda accepts quotes, tabs and
    line breaks in a name, but no name parses as both, so an injected line never runs: the build
    fails before its first step."""
    from app.services.environment_build_service import _build_conda_dockerfile

    definition = f"name: {json.dumps(name)}\nchannels:\n  - conda-forge\ndependencies: []\n"
    with patch("app.adapters.registry.get_storage_adapter", return_value=_adapter("s3")):
        dockerfile, yml = _build_conda_dockerfile(definition, "QA Env")
    (tmp_path / "Dockerfile").write_text(dockerfile)
    (tmp_path / "environment.yml").write_text(yml)
    proc = _docker(
        "buildx", "build", "--platform", PLATFORM, "--progress", "plain", "--no-cache", str(tmp_path), check=False
    )  # fmt: skip
    assert proc.returncode != 0
    log = proc.stdout + proc.stderr
    # No build step started at all (BuildKit logs each as "#N [stage-0 i/n] ..."), so no injected one did.
    steps = [line for line in log.splitlines() if re.match(r"#\d+ \[(?:\S+ )?\d+/\d+\]", line)]
    assert steps == [], steps


# -- Reference Dataset consumption by a test-owned pipeline (stage 6) ----------------------------------------


def _content(seed: str, size: int) -> bytes:
    """Deterministic bytes of ``size`` (no randomness: the summary must be reproducible)."""
    block = hashlib.sha256(seed.encode()).digest() * 2048
    return (block * (size // len(block) + 1))[:size]


# Stand-ins for the two step-02 transfers: a multi-file upload with one object over 64 MiB, and an
# imported archive with nested members.
FIXTURES = {
    "genome_ref": (
        "genome/tiny/v1/1b2c3d4e5f60718293a4b5c6d7e8f901/",
        {"tiny.fa": 30506, "tiny.gtf": 9467, "big.bin": 65 * 1024 * 1024 + 7},
    ),
    "kraken_db": (
        "index/kraken/v1/9a8b7c6d5e4f30211203f4e5d6c7b8a9/",
        {"kraken2/hash.k2d": 96580, "kraken2/opts.k2d": 64},
    ),
}


@pytest.fixture(scope="module")
def references(stores):
    """Per backend: the bindings the detail responses yield and the bytes each file holds."""
    from tests.support.reference_consumption import bind

    found = {}
    for backend in BACKENDS:
        bindings, contents = {}, {}
        for dataset_id, (variable, (prefix, files)) in enumerate(sorted(FIXTURES.items()), start=1):
            detail_files = []
            for rel, size in files.items():
                data = _content(f"{variable}/{rel}", size)
                contents[(variable, rel)] = data
                uri = _put(stores, backend, f"{prefix}{rel}", data, bucket=REFERENCES)
                detail_files.append(
                    {"storage_uri": uri, "filename": rel, "size_bytes": size,
                     "md5_checksum": hashlib.md5(data).hexdigest()}  # noqa: S324 - the recorded MD5, as stored
                )  # fmt: skip
            category, name, version = prefix.split("/")[:3]
            detail = {
                "id": dataset_id, "status": "active", "category": category, "name": name, "version": version,
                "gcs_prefix": prefix, "files": detail_files,
            }  # fmt: skip
            bindings[variable] = bind(
                detail, storage=_adapter(backend), references_bucket=REFERENCES, category=category
            )
        found[backend] = (bindings, contents)
    return found


def _selections(bindings, **override) -> dict[str, str]:
    from tests.support.reference_consumption import param_env

    values = {variable: b.picker_value for variable, b in bindings.items()} | override
    return {param_env(variable): value for variable, value in values.items()}


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_pipeline_reads_both_selected_references_and_saves_what_it_read(images, stores, references, backend):
    from tests.support.reference_consumption import reader_script

    bindings, contents = references[backend]
    script = reader_script(_adapter(backend), bindings)
    result, prefix = stores.run(images[backend], backend, script, env=_selections(bindings))
    assert result.exit_code == 0, result.output
    expected = sorted(
        f"{variable}\t{rel}\t{len(data)}\t{hashlib.md5(data).hexdigest()}\t{hashlib.sha256(data).hexdigest()}"  # noqa: S324
        for (variable, rel), data in contents.items()
    )
    summary = stores.objects(backend, prefix)["reference-consumption.tsv"].decode()
    assert summary.splitlines() == expected


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_selection_other_than_the_bound_one_reads_nothing(images, stores, references, backend):
    from tests.support.reference_consumption import WRONG_SELECTION, reader_script

    bindings, _ = references[backend]
    script = reader_script(_adapter(backend), bindings)
    wrong = _selections(bindings, kraken_db="/data/references/index/kraken/v1/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee/")
    result, prefix = stores.run(images[backend], backend, script, env=wrong)
    assert result.exit_code == WRONG_SELECTION, result.output
    assert "is not the bound selection" in result.output
    assert stores.objects(backend, prefix) == {}


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_missing_or_altered_reference_file_fails_the_run(images, stores, references, backend):
    import dataclasses

    from tests.support.reference_consumption import MISMATCH, ReferenceBinding, reader_script

    bindings, _ = references[backend]
    genome = bindings["genome_ref"]
    missing = dataclasses.replace(
        genome.files[0], storage_uri=genome.files[0].storage_uri.rsplit("/", 1)[0] + "/not-there.fa"
    )
    altered = dataclasses.replace(genome.files[0], md5="0" * 32)
    for files, expected in (((missing, *genome.files[1:]), None), ((altered, *genome.files[1:]), MISMATCH)):
        changed = dict(bindings, genome_ref=ReferenceBinding(genome.dataset_id, genome.picker_value, files))
        result, prefix = stores.run(
            images[backend], backend, reader_script(_adapter(backend), changed), env=_selections(bindings)
        )
        assert result.exit_code != 0, result.output
        if expected is not None:
            assert result.exit_code == expected, result.output
        assert "reference-consumption.tsv" not in stores.objects(backend, prefix)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "entrypoint,status",
    [("exec sh -c 'printf x > /outputs/a.txt'", 0), ("trap 'true' EXIT; printf x > /outputs/a.txt; exit 3", 3)],
    ids=["exec", "own-exit-trap"],
)
def test_an_entrypoint_cannot_bypass_the_save(images, stores, backend, entrypoint, status):
    result, prefix = stores.run(images[backend], backend, entrypoint)
    assert result.exit_code == status, result.output
    assert stores.objects(backend, prefix) == {"a.txt": b"x"}


# -- graceful termination (step 08 review, P1) -----------------------------------------------------------------

# A program with its own shutdown handler: on TERM it writes a file and exits 0.
GRACEFUL_APP = (
    'sh -c \'trap "printf cleaned > /outputs/cleanup.txt; exit 0" TERM; printf up > /outputs/started.txt;'
    " while :; do sleep 1 & wait $!; done'"
)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "entrypoint,status",
    [
        (f"exec {GRACEFUL_APP}", 0),
        (GRACEFUL_APP, 0),
        (f"cd /tmp && {GRACEFUL_APP}", 0),
        # Not the last command: the program still gets TERM, and the rest of the script does not run.
        (f"{GRACEFUL_APP}; printf late > /outputs/after.txt", 0),
        (f"{GRACEFUL_APP} && printf late > /outputs/after.txt", 0),
        # Pipelines: every member gets TERM; the status is the pipeline's (its last member's).
        (f"printf go | {GRACEFUL_APP}", 0),
        (f"{GRACEFUL_APP} | cat", 143),
    ],
    ids=["exec", "plain", "compound", "sequence", "and-list", "pipeline-last", "pipeline-first"],
)
def test_termination_reaches_the_program_and_the_save_still_runs(images, stores, backend, entrypoint, status):
    """Kubernetes stops a Job's pod by sending TERM to the container's main process (the wrapper).
    The program's own handler must run, its exit status must be the container's, and the save must
    still happen."""
    prefix = f"projects/1/runs/{uuid.uuid4().hex[:8]}"
    scheme = "s3" if backend == "s3" else "gs"
    script = wrapper(backend, entrypoint, f"{scheme}://{BUCKET}/{prefix}")
    name = f"bioaf-p08-term-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--name", name, "--platform", PLATFORM, "--network", stores.network,
        "--mount", "type=tmpfs,destination=/outputs", "-v", f"{stores.workdir}:/w:ro",
        *stores._environment(backend, denied=False), "--entrypoint", "/bin/sh", images[backend], "-c", script,
    )  # fmt: skip
    try:
        for _ in range(120):
            if _docker("exec", name, "test", "-f", "/outputs/started.txt", check=False).returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.fail("the program never started")
        _docker("stop", "-t", "30", name)
        exit_code = int(_docker("inspect", "-f", "{{.State.ExitCode}}", name).stdout.strip())
        logs = _docker("logs", name, check=False)
    finally:
        _docker("rm", "-f", name, check=False)
    assert exit_code == status, logs.stdout + logs.stderr
    assert stores.objects(backend, prefix) == {"started.txt": b"up", "cleanup.txt": b"cleaned"}
