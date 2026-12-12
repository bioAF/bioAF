### Infrastructure

- Release a stuck Terraform state lock safely on Google Cloud and AWS. bioAF now takes each module's
  Terraform state lock itself, records which lock it took before writing it, and releases only its own
  lock, conditioned on the exact stored object, once the Terraform process is proven to have stopped.
  A lock another writer holds is never removed, and on AWS a versioned state bucket never brings back an
  older lock.
- An infrastructure operation whose state lock could not be released stays in **Recovery required** and
  keeps the outcome its work reached; other infrastructure actions wait until the lock is resolved. After a
  confirmed server restart bioAF releases its lock in the background.
- The operation status window lists each unreleased Terraform state lock with its next step, and the
  recovery form shows the locks as stored now. A lock bioAF did not take (for example one left by an
  earlier release) is released only when an administrator ticks that exact lock.
- New `GET /api/v1/infrastructure/operations/{id}/locks` (needs `infrastructure:configure`), and
  `POST .../recover` accepts reviewed locks to release.

### Fixes

- Abandoning a run, a failed run, recovering a stale run, or recording an operation's recovery no longer
  deletes the Terraform state lock without checking whose it is. Previously a failed lock acquisition could
  remove another writer's lock on Google Cloud, and AWS locks were never cleaned up.

### Operators

- See `docs/operations/terraform-lock-recovery.md`. Migration 158 adds the `terraform_lock_claims` table.
  Recover any operation waiting on its lock before rolling back to an earlier release.
