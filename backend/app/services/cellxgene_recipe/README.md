# Cellxgene image recipe

The single source for the bioAF cellxgene image:

- `requirements.in`: the direct dependencies, pinned exactly.
- `requirements.lock`: every package, direct and transitive, with hashes, resolved for Python 3.11 on
  linux/amd64. The image installs it with `pip --require-hashes`.
- `Dockerfile`: builder and runtime stages on the digest-pinned Python 3.11 base recorded in
  `docker/image-inputs.json`; the runtime serves as 65532:65532.

Customer cloud builds (`app/services/cellxgene_image_service.py`) upload this directory's `Dockerfile` and
`requirements.lock` as the build context, so a running backend needs no checkout. The release builds the same
files: `docker/Dockerfile.cellxgene` must stay byte-identical to `Dockerfile` (`tests/test_cellxgene_recipe.py`).

To update, edit `requirements.in`, then regenerate the lock with the repository's uv version:

```bash
cd backend/app/services/cellxgene_recipe
uvx uv@0.13.5 pip compile requirements.in --python-version 3.11 --python-platform x86_64-manylinux_2_28 \
  --generate-hashes --no-header --output-file requirements.lock
cp Dockerfile ../../../../docker/Dockerfile.cellxgene
```
