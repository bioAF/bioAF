# Backend dependencies

`pyproject.toml` is the only place backend dependencies are declared:

- `[project].dependencies`: what the application needs at runtime. Every third-party module imported by `app/` or
  `alembic/` is declared here directly, not left to arrive through another package
  (`tests/test_dependency_authority.py` checks this).
- `[dependency-groups].dev`: test and lint tools, and anything only the tests import.

`uv.lock` pins the exact versions (with artifact hashes) of both groups. Every installer uses it strictly:

| Consumer | Command |
| --- | --- |
| Backend image (`docker/Dockerfile.backend`) | `uv sync --locked --no-dev` into `/app/.venv`, first on `PATH` |
| CI lint and tests, benchmark workflow | `uv sync --locked` |
| Manual development | `uv sync --locked` |

`--locked` fails when the lock no longer matches `pyproject.toml`; it never rewrites the lock. `./bioaf build` and
`./bioaf update` need no uv on the host: the image build brings its own.

## uv version

uv **0.13.5** is used everywhere: the `COPY --from=ghcr.io/astral-sh/uv:...` line in `docker/Dockerfile.backend` and
the `astral-sh/setup-uv` steps in `.github/workflows/ci.yml`, `backend-benchmark.yml` and `release.yml`
(`tests/test_dependency_installers.py` holds them equal). Use the same version locally when changing the lock
(`uvx uv@0.13.5 lock ...`): another version may rewrite the lock's format without changing any selection.

To move to a newer uv, change all four places in one pull request, run `uv lock --check` with the new version, and
commit any format-only rewrite of `uv.lock` on its own so it is not mistaken for a dependency change.

## Changing dependencies

From `backend/`:

```bash
# Add or change a declaration, then lock without touching unrelated selections:
uv add 'somepackage>=1.2'              # runtime
uv add --group dev 'sometool>=3'       # development only

# Update one package (and only what it requires) within its declared range:
uv lock --upgrade-package somepackage

# Before pushing:
uv lock --check                         # the lock matches pyproject.toml
uv sync --locked                        # the environment matches the lock
```

Review the lock diff, not just the declaration: list every package whose version moved and why. `uv lock --upgrade`
(everything at once) is a deliberate, separate change, never part of another one.

`uv lock --check` proves only that the lock agrees with `pyproject.toml`. It says nothing about whether the
selections are current or free of known vulnerabilities.

### Floors, caps and pins

Security floors (`fastapi`, `starlette`, `cryptography`, `pydantic-settings`, `python-multipart`, `PyJWT`, `pyasn1`), the
`boto3` and `kubernetes` major caps, and the exact `ruff` and `mypy` pins carry their reasons as comments in
`pyproject.toml`. Raise a floor when an advisory requires it; move a cap or pin only after the re-test its comment
describes. Never relax one to make a resolution succeed: diagnose the conflict instead.

### PDF libraries and licensing

Literature PDF text/metadata and Plot Archive thumbnails use **pypdfium2** (wrapper Apache-2.0/BSD-3-Clause; PDFium
BSD-3-Clause), always through `app/services/pdfium_access.py`, which serializes PDFium process-wide because PDFium is
not thread-safe. Pillow encodes the thumbnail PNG. The wheel installs its own licence texts, including those of
PDFium's bundled libraries (FreeType, ICU, libjpeg-turbo, OpenJPEG, libpng, libtiff, Little CMS, zlib and others),
under `pypdfium2-*.dist-info/licenses/` in the image's `/app/.venv`; keep them there.

Two pure-Python helpers support it, inside the PDF worker processes only: **pdfminer.six** (MIT) reads the built-in
encodings of embedded TeX math fonts so they can be given /ToUnicode maps (`app/services/pdf_font_encodings.py`), and
**pypdf** (BSD-3-Clause) writes an unencrypted copy of a PDF that opens without a password when PDFium cannot read it
or before that font update (`app/services/pdf_compat.py`). All PDF parsing and rendering runs in bounded worker
processes (`app/services/pdf_worker.py`), never in the API process.

PyMuPDF (with MuPDF) is licensed AGPL-3.0 or under a commercial Artifex licence, and from 2.x it requires
`pymupdf4llm` and `pymupdf-layout`. The project replaced the whole stack rather than distribute under either
licence, so none of these may be declared, locked or imported, in the application or the tests
(`tests/test_dependency_authority.py`). Test PDFs are built without a PDF library by `tests/support/pdf_documents.py`.
Check the licence of any new PDF or document library before adding it.

## Automated updates

Dependabot (`.github/dependabot.yml`) opens weekly pull requests against `uv.lock` for the `/backend` project. It
leaves `ruff` and `mypy` alone and does not propose `kubernetes` or `boto3` major versions. Each pull request runs
the full CI gate; review it as above before merging. Repository-level security alerts and security update pull
requests are GitHub settings, not files in this repository.

## Releases

The release workflow changes only the project's version. Because `uv.lock` records that version, the workflow then
runs `uv lock` (without `--upgrade`) and `uv lock --check`, and commits the lock together with the version before
tagging. No third-party selection changes in a release commit; the image built from the tag installs that lock
strictly.
