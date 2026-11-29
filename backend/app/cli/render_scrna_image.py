"""Write the built-in scRNA image's build context: ``python -m app.cli.render_scrna_image --storage gcs|s3 --output-dir DIR``.

The same Dockerfile and check script notebook_image_service uploads for a cloud build, with the storage clients of an
explicitly named storage target. Needs no database, secrets or deployment settings: it renders the recipe and
nothing else (scripts/build-scrna-image.sh builds from it; docker/Dockerfile.bioaf-scrna is its GCS output).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

STORAGE_PROVIDERS = {
    "gcs": ("app.adapters.storage.gcs", "GcsStorageProvider"),
    "s3": ("app.adapters.storage.s3", "S3StorageProvider"),
}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--storage", required=True, choices=sorted(STORAGE_PROVIDERS))
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)

    # Rendering reads no setting; the import chain only needs a valid mode to load the settings module.
    os.environ.setdefault("BIOAF_COMPUTE_MODE", "local")
    import importlib

    from app.services import notebook_runtime, scrna_recipe

    module, cls = STORAGE_PROVIDERS[args.storage]
    packages = getattr(importlib.import_module(module), cls)().image_storage_pip_packages()
    dockerfile = scrna_recipe.DOCKERFILE_CONTENT.replace("__STORAGE_PIP_PACKAGES__", packages)

    args.output_dir.mkdir(parents=True, exist_ok=False)
    (args.output_dir / "Dockerfile").write_text(dockerfile)
    check = args.output_dir / "bioaf-notebook-check"
    check.write_text(notebook_runtime.CHECK_SCRIPT)
    check.chmod(0o755)
    print(f"Rendered the scRNA image build context ({args.storage} storage) in {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
