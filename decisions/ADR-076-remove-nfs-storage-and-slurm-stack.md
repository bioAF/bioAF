# ADR-076: Remove NFS storage and the SLURM compute stack

**Status:** Accepted
**Date:** 2026-12-05
**Deciders:** Brent (repository owner)

## Context

bioAF carried an NFS storage adapter (with a protected-copy path for checksum verification) and a
SLURM compute stack whose compute and notebook adapters were stubs. Setup showed "SLURM + NFS" as not
yet available, no installer or Terraform provisioned NFS or SLURM, and no installation used either.
The NFS adapter was still reachable by hand-editing `storage_backend=nfs` in `platform_config` or by
posting `stack_type: "slurm"` to the compute deploy API, which did not validate it. On that path
Destroy Storage, which needs every stored version listed and removed, had no implementation and
reported a misleading provider failure. Keeping an unused backend also cost test and review effort on
every storage change.

## Decision

Remove the NFS storage backend and the SLURM compute option:

- The NFS adapter and its protected-copy module; the NFS-only file verification path, settings and
  error codes; the NFS-only compute-job refusal hook; the busybox staging image pin.
- The SLURM compute and notebook stubs, the `slurm` compute stack, the "SLURM + NFS" stack option and
  setup cards, the SLURM and Filestore component catalog entries, and the unused SLURM provisioning and
  pipeline templates.
- `storage_backend` resolves only to the cloud's own object store (`gcs` on GCP, `s3` on AWS), and the
  deploy API accepts only `stack_type: "kubernetes"`.

Stored data stays readable: the `slurm_job_id` database columns (a notebook session's column holds its
session id) and SlurmJob history, and the file verification artifact columns. They are not part of the
API. The legacy `BIOAF_COMPUTE_MODE=slurm` value is removed too: a host that still sets it fails startup
with a message naming the accepted values.

## Consequences

- A stored `compute_stack` of `slurm` or a `storage_backend` override of `nfs` now fails closed at
  startup instead of selecting an unsupported backend. Neither can be set through the UI.
- Storage contracts, version teardown and tests cover GCS and S3 only; filesystem behavior is exercised
  through the GCS/S3 local modes.
- Supporting HPC schedulers or shared filesystems again would be a new design, not a restoration of
  these stubs. ADR-020, ADR-022 and ADR-065 keep their historical NFS and SLURM text.
