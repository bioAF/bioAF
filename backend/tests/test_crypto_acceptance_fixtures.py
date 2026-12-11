"""Fixed inputs for the S1-S7 acceptance cases (tests/integration/fixtures/crypto-acceptance; dec-sec step 05).

The transfer files and the expected outputs are generated, never downloaded, and are byte-for-byte reproducible:
their SHA-256 values are committed in expected.json, so a run can compare what came back with what was sent. The
tiny Nextflow pipeline copies the staged fixture in one process and writes its byte count and SHA-256 in a second.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "integration" / "fixtures" / "crypto-acceptance"
EXPECTED = json.loads((FIXTURES / "expected.json").read_text())


def generate(out: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(FIXTURES / "generate.py"), "--out", str(out)], capture_output=True, text=True
    )


def test_generated_fixtures_match_the_committed_digests_and_sizes(tmp_path):
    done = generate(tmp_path)
    assert done.returncode == 0, done.stderr
    for name, spec in EXPECTED["files"].items():
        data = (tmp_path / name).read_bytes()
        assert len(data) == spec["bytes"], name
        assert hashlib.sha256(data).hexdigest() == spec["sha256"], name
    assert EXPECTED["files"]["transfer-1mib.bin"]["bytes"] == 1 << 20
    assert EXPECTED["files"]["transfer-16mib.bin"]["bytes"] == 16 << 20
    assert (tmp_path / "s2-output.txt").read_text() == "42\n"
    assert (tmp_path / "s3-output.txt").read_text() == "21\n"


def test_generation_is_reproducible(tmp_path):
    generate(tmp_path / "a")
    generate(tmp_path / "b")
    for name in EXPECTED["files"]:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_the_two_transfer_files_differ(tmp_path):
    generate(tmp_path)
    assert (tmp_path / "transfer-1mib.bin").read_bytes() != (tmp_path / "transfer-16mib.bin").read_bytes()[: 1 << 20]


def test_the_expected_pipeline_output_is_the_1mib_fixture_count_and_digest():
    spec = EXPECTED["files"]["transfer-1mib.bin"]
    assert EXPECTED["pipeline_output"] == f"{spec['bytes']} {spec['sha256']}\n"


def test_the_pipeline_has_a_copy_and_a_digest_process():
    text = (FIXTURES / "pipeline" / "main.nf").read_text()
    assert "process COPY" in text and "process DIGEST" in text
    assert "sha256sum" in text and "wc -c" in text


def test_the_variable_outputs_are_recorded_per_run_not_committed():
    # The .h5ad and the scanpy result depend on library versions: their digests go in the run's manifest.
    assert "anndata-50x20.h5ad" not in EXPECTED["files"]
    for script in ("make_h5ad.py", "s5_scanpy.py"):
        text = (FIXTURES / script).read_text()
        assert "seed" in text.lower()
