# Terraform version upgrades: state backups and recovery

The backend image ships one Terraform executable. When a release changes it, the first
state-writing operation by the new binary rewrites each module's remote state in its own format,
and an older Terraform may then refuse that state. So before any `terraform init` against remote
state, the backend backs up the module's raw state object for the exact Terraform binary that is
about to run. It refuses to start Terraform until that backup is verified.

Nothing here needs to be run by hand during a normal update. This page explains what the backend
does, the access it needs, and what to do when it blocks an operation.

## What happens automatically

Every infrastructure plan, apply, destroy and output read on a module with remote state (GCP
`storage`, `compute`, `billing_export`; AWS `storage`, `compute`, `image_build`) first:

1. reads the module's state object (`<module>/default.tfstate` in the GCS state bucket, or
   `<module>/terraform.tfstate` in the S3 state bucket), its generation or version id, and exactly
   that version's bytes;
2. if a verified receipt already exists for that exact state and Terraform binary, uses it and
   continues;
3. if this binary already wrote the current state after a receipt was made for the same state
   history (lineage), checks that receipt the same way (it must name this module's state object and
   this binary, and its backup must still match the recorded digest and size), then continues: the
   pre-upgrade copy is already kept. State of another lineage gets its own capture;
4. otherwise copies the object byte for byte, pinned to the version it read and never over an
   existing object, to
   `terraform-upgrades/<terraform version>-<binary hash prefix>/<module>/<source version>/pre-upgrade.tfstate`
   in the same bucket. It compares the copy's digest with the source, checks that the source has
   not changed, and then writes `manifest.json` beside it. The manifest is the completion receipt.

`terraform state pull` is never used for the backup: it converts the state to the running
Terraform version.

The manifest records the module, the source bucket/key/version/MD5/size, the backup object and its
version, the state's lineage, serial, Terraform version and resource count, the target binary's
version and SHA-256, the bioAF release and the capture time. It holds no state contents, outputs
or credentials, and neither do the backend logs. A module that has never had state (a new module)
gets a `no-prior-state/manifest.json` receipt instead. On Cloud Storage, `terraform init` then
creates an empty state object for it (no resources); bioAF backs that object up too and accepts it.
Foundation bootstrap uses temporary local state and is not affected.

A plan also records the state version and Terraform binary it was made against, after checking
that the state did not change while it was planned. The apply refuses to run if another writer
changed that state, or if the backend now runs a different Terraform binary. A plan made by an
earlier bioAF release carries no such record and is refused too. Plan again in each case. Plans
are never carried across Terraform versions.

The apply always runs a saved plan file. It plans again from the state in the bucket into that
file, and refuses it unless every change in it is one the review showed (same address, actions and
values; a targeted apply may do less, never more). It then checks that the state is still the
reviewed one and applies exactly that plan file. If the state changes after that check, Terraform
itself refuses the saved plan as stale.

A destroy works the same way without a review step: it plans the destroy into a plan file, checks
that the state it planned from is the state that was backed up, and applies exactly that file.

Backups and manifests stay in the state bucket and inherit its private access and encryption.
bioAF never deletes them. Keep them at least through the rollout and the rollback window.

## Access it needs

The installation's normal identity: on GCP, the `bioaf-app` service account (its scoped
`roles/storage.admin` on `bioaf-` buckets); on AWS, the `bioaf-app` instance profile (`s3:*` on
`bioaf-*`). It needs to read and list objects and read object metadata on the state bucket, and to
create objects under `terraform-upgrades/` there. On S3 the create is a conditional `PutObject`
or `CopyObject` (`If-None-Match: *`). No extra grant is needed on a standard installation.

## When an operation is blocked

A blocked operation fails before any Terraform process starts, with a message that names the
module and the object. Nothing in the infrastructure or the state changed. Resolve the cause and
retry from the UI.

- **The state could not be read.** The identity lacks read or list access to the state bucket, or
  the storage API failed. An unreadable state is never treated as absent. Fix access, then retry.
- **The state could not be copied, or its manifest could not be written.** This means create
  access is missing under `terraform-upgrades/`. A copy without a manifest is not a receipt. The
  retry verifies that copy against the source before it writes the manifest.
- **The state kept changing while it was backed up, or changed since the plan.** Another writer is
  using the state: a concurrent operation, or Terraform run outside bioAF. Stop the other writer
  and let it finish, then plan again. bioAF never applies an old plan over changed state.
- **The backup does not match its source, or a receipt does not describe the current state.** An
  object under `terraform-upgrades/` was changed or replaced. Do not delete the source state. Keep
  the object for review, compare it with the recorded MD5 and size, and move it aside only after
  review. The next run then makes a fresh capture.
- **The state no longer exists although the module had state before.** A completed apply or an
  earlier receipt proves the module had state. bioAF will not plan against missing state, because
  that would propose recreating existing infrastructure. Restore the state object from bucket
  versioning or from the latest `pre-upgrade.tfstate` for that module, following the restoration
  rules below.
- **Not a Terraform state file.** The object at the state key is not JSON Terraform state. Restore
  it from versioning or a backup before retrying.

## Rolling back the application

Whether an older Terraform can read, plan and operate on state written by the new one has to be
measured for each Terraform upgrade on disposable installations before rollout. The rollback
contract for a given upgrade is recorded with that release. The general rules do not change:

- If the older binary is proven compatible with the newer state, roll back the application and
  keep the current state. Do not restore anything.
- If it is not, roll forward: fix the problem on the newer Terraform. A backup alone does not make
  a rollback safe.

For the move from Terraform 1.10.5 to 1.17.2 the owner approved (2026-11-30): **rolling back the
application keeps the current Terraform state.** The current state holds the resource mappings that
match the infrastructure. Pre-upgrade backups are kept for controlled recovery only and are never
restored automatically after an apply. If 1.10.5 cannot safely use the current state, recover
forward on 1.17.2. Evidence so far covers the GCP storage module: 1.10.5 read, planned and applied
on state written by 1.17.2, including after a partly failed apply. Rollback is not yet claimed for
the other modules or for AWS until the same checks pass there.

## Restoring a pre-upgrade backup

Restoring is a manual operator procedure and never automatic. Use it only when it is proven safe:

1. Stop every infrastructure writer (no running or queued operation, no outside Terraform). Keep
   the state lock in place. Releasing a stuck lock is a different procedure that never touches
   state: see [terraform-lock-recovery.md](terraform-lock-recovery.md).
2. Copy the current state object aside first, so nothing is lost.
3. Check that the current object's generation or version, lineage and serial are the ones you
   expect.
4. Restore only when resource identity is unchanged since the backup, or after the infrastructure
   changes made since then have been reconciled or reverted using the current state. After a
   successful or partial apply by the new binary, restoring the pre-upgrade state alone can drop
   mappings to resources that apply created. That is not allowed.
5. Write the backup back with a conditional write on the expected current generation or version,
   never a forced push, and never edit the state's version fields.
6. Verify the resource identities, then run a plan with the older binary. It must propose no
   unexpected changes before operations resume.
