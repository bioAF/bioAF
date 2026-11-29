### Container security

- The backend, notebook gateway, frontend and cellxgene now run as an unprivileged service account
  (UID/GID 65532) instead of root. Only a new one-shot `backend-init` container runs as root, before the
  backend starts: it prepares the encryption keyring, the shared host folders and the database upgrade, then
  exits. Updating to this release needs no manual steps; `./bioaf update` and the in-app update handle it.
  The host filesystem must support POSIX ACLs (the default ext4/xfs on the supported cloud images do);
  `./bioaf logs backend-init` explains any preparation failure.
- The backend and gateway no longer see `docker/.env` or the recovery backups. They read a read-only copy of
  the encryption keyring that `backend-init` refreshes from `docker/.env` on every start. A missing keyring on
  an installation that had one now stops with a message instead of generating a new key.
- New `./bioaf rotate-encryption-keys` flow and `./bioaf activate-encryption-keys`, with a runbook in
  `docs/operations/encryption-key-rotation.md`.
- GEO file association advisory reports move out of `backups/` into their own private volume. Save one with
  `./bioaf geo-association-report <report> --output <file>`; older reports stay in `backups/`.
- Every service runs with no extra privileges and only the Linux capabilities it needs; the gateway and
  frontend run with read-only filesystems.

### Image integrity

- Every external image (application bases, PostgreSQL 16, nginx, storage and build helpers) is pinned by
  digest and recorded in `docker/image-inputs.json`; the Terraform download is verified against HashiCorp's
  signature and a recorded hash before use. Builds target linux/amd64.
- The frontend moves to Node.js 24 LTS.
- The built-in scientific notebook image moves to the maintained Jupyter release on Ubuntu 26.04 with
  Python 3.13 and R 4.6 (Bioconductor 3.24). The next build adds it as a new version of the default
  scientific environment; existing environment versions and their runs keep the image they were built with.
- Cellxgene images are built from one locked recipe for every package, and the deployed viewer runs the
  exact image its build produced.
