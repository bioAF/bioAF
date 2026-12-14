"""The Job wrapper saves /outputs however the user's entrypoint ends.

The wrapper sets an EXIT trap that copies /outputs, then runs the entrypoint. An entrypoint that
``exec``s its program, or sets its own EXIT trap, used to replace the wrapper's shell or trap: the
save never ran, and with ``exec`` the run reported success with nothing saved. Recording CLIs, real
``/bin/sh``; ``test_pipeline_environment_image.py`` repeats these in the built images.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.services.custom_pipeline_service import CustomPipelineService
from tests.test_storage_cli_callers import _mapped
from tests.test_storage_cli_commands import Shell

URIS = {
    "gcs": "gs://bioaf-results/experiments/1/pipeline-runs/7",
    "s3": "s3://bioaf-results/experiments/1/pipeline-runs/7",
}
PROVIDERS = {"gcs": GcsStorageProvider, "s3": S3StorageProvider}


@pytest.mark.parametrize("backend", sorted(PROVIDERS))
@pytest.mark.parametrize(
    "entrypoint,status",
    [
        ("exec sh -c 'echo x > /outputs/a.txt'", 0),
        ("exec sh -c 'echo x > /outputs/a.txt; exit 4'", 4),
        ("trap 'true' EXIT; echo x > /outputs/a.txt; exit 3", 3),
        ("trap 'true' EXIT; echo x > /outputs/a.txt", 0),
        ("echo x > /outputs/a.txt", 0),
        ("echo x > /outputs/a.txt; exit 3", 3),
        ("false; echo never", 1),
    ],
)
def test_the_save_runs_and_the_entrypoints_status_is_kept(tmp_path, backend, entrypoint, status):
    (tmp_path / "outputs").mkdir()
    sh = Shell(tmp_path)
    with patch("app.adapters.registry.get_storage_adapter", return_value=PROVIDERS[backend]()):
        wrapper = CustomPipelineService._build_entrypoint_wrapper(entrypoint, URIS[backend])
    result = sh.run(_mapped(wrapper, tmp_path, "/outputs", "/secrets"), check=False)
    assert result.returncode == status, result.stderr
    copies = [c for c in sh.calls() if c[:2] in (["storage", "rsync"], ["s3", "cp"])]
    assert len(copies) == 1, sh.calls()
