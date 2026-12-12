# Terraform state lock recovery

How bioAF holds each module's Terraform state lock, when it releases one on its own, and what an
administrator does when it cannot. Applies to Google Cloud (GCS state) and AWS (S3 state) alike.

## How bioAF holds the lock

Terraform does not report the ID of a lock it takes, so a lock Terraform leaves behind cannot be
proved to be bioAF's. bioAF therefore takes the lock itself for each plan, apply and destroy, right
after `terraform init`. Init comes first because, for a module with no state yet, Terraform's GCS and S3
backends create the empty state under their own short lock, which `-lock=false` does not skip.

1. Before `terraform init`, it records a **lock claim** in its database (module, state bucket and
   key, lock key, a new lock ID, and the backend container and process). The claim is committed
   before anything is written, so a crash at any point, including during init, leaves evidence of the
   module and the exact lock bioAF may own. A lock init left behind then shows in that operation's
   lock inspection for review.
2. It writes the backend's own lock object, in Terraform's format, only if no lock exists:
   - Google Cloud: `gs://<state bucket>/<module>/default.tflock`, created only if absent.
   - AWS: `s3://<state bucket>/<module>/terraform.tfstate.tflock`, written with `If-None-Match: *`.
   The lock's `Info` field reads `bioAF operation <n> run <n> (<command>)`.
3. It runs every later Terraform command for that module with `-lock=false`, because bioAF holds
   the lock. If the lock write does not answer in time, nothing runs; bioAF keeps the claim open until
   the write ends, then releases any lock it took. An outside Terraform run, or `terraform force-unlock`, sees an ordinary lock.
4. When every Terraform process has exited, it releases the lock: it reads the lock object, checks
   that it carries the claimed lock ID at the claimed location, and deletes the current object only
   on a provider condition naming exactly that object (the GCS generation; the S3 ETag). It never
   deletes an older stored version, so on a versioned bucket no older lock becomes current again.
   After a delete whose answer was lost, it reads the lock again before deciding anything.

If another writer already holds the lock, bioAF runs nothing and leaves that lock alone. A write
answered "already exists" whose lock carries bioAF's own claimed ID (a retried request whose first
attempt applied) is bioAF's lock. The error
names the lock's ID (the one `terraform force-unlock` takes), its operation and when it was taken.

Foundation bootstrap uses temporary local state and takes no remote lock.

## When bioAF releases a lock on its own

A lock is released only with **both**:

- **Proof that its Terraform exited**: bioAF stopped the process itself and confirmed the exit (the
  10-second stop, then 5-second kill), or the recorded backend container restarted. A server
  reload, another container, a missing process record, age or a stale heartbeat prove nothing.
- **Proof that the lock is the claim's**: the lock object at the claim's exact location carries
  the claim's lock ID.

After a confirmed container restart, bioAF releases the lock in the background once the server is
up. Until every lock of an operation is resolved, the operation stays **Recovery required** with
the outcome its work reached kept, and no other infrastructure action starts. Once the locks are
released, that kept outcome is recorded, after any image build or storage change the operation
started has finished; until then the operation keeps installation-wide exclusion.

## What the recovery outcomes mean

| Outcome | Meaning | Next step |
| --- | --- | --- |
| `released` | bioAF's lock was removed and confirmed gone. | None. |
| `no_lock` | Nothing is at the lock key. | None. |
| `foreign` | Another writer's lock is current; bioAF's is not there. | None for this operation. The next action waits for that writer. |
| `not_acquired` | The lock was already held when bioAF tried; nothing ran. | Wait for that writer. |
| `owned_active` | bioAF's lock, but nothing proves its Terraform stopped. | Check the old container (below), then recover the operation. |
| `inspection_denied`, `release_denied` | The application may not read or delete the lock. | Fix the application's access to the state bucket, then recover again. |
| `unavailable`, `uncertain`, `changed` | The lock could not be read, or a release could not be confirmed. | Recover again; bioAF reads the lock before changing anything. |
| `malformed` | The object at the lock key is not a Terraform lock bioAF can verify. | Review it (below). |
| `target_changed` | The installation's state location changed since the lock was taken. | Review the lock at the recorded location before changing configuration back. |
| `busy` | Another recovery of the same lock is running. | Wait, then check again. |

## Recovering an operation

Needs `infrastructure:configure`. Every step is recorded in the audit log.

1. Open the operation from the banner (**View details**). The popup lists each Terraform state lock
   bioAF has not released and its next step, and the recovery form shows each lock as stored now.
2. Check the backend container that ran the operation, not only the current one. The operation
   records it; if the backend was replaced, check the old host or container too:
   - `docker compose exec backend ps -ef | grep '[t]erraform'`
   - `ps -ef | grep '[t]erraform'` on the host
   Also make sure nobody is running Terraform against this installation's state from elsewhere.
3. Enter a reason, tick the confirmation and click **Mark as recovered**. bioAF records that
   Terraform stopped, then releases every lock it claimed for the operation that is still its own.
   If the operation was waiting only for its lock, it then records the outcome its work reached
   (for example succeeded); otherwise it is recorded as interrupted.
4. If a lock cannot be released yet (for example the application may not delete it), the
   operation stays **Recovery required** and shows why. Fix the cause and recover again.

The same through the API:

```bash
# Inspect the operation's locks (sanitized: no user or host names from the lock).
curl -H "Authorization: Bearer $TOKEN" https://<host>/api/v1/infrastructure/operations/<id>/locks

# Record the recovery.
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"reason": "old container checked: no terraform", "confirm": true}' \
  https://<host>/api/v1/infrastructure/operations/<id>/recover
```

## A lock bioAF cannot attribute

A lock with no matching claim was taken by Terraform itself (a release from before this change, or
someone's own Terraform run), or is not readable as a Terraform lock. bioAF never releases it on
its own. In the inspection it shows as `reviewable: true` with its lock ID, operation, creation time
and `version` (the exact stored object).

Release it only when you have established both that every writer that could hold it has stopped,
and that it belongs to this operation (for example its creation time falls in this operation's run,
and no other Terraform was running then). Then tick that lock in the recovery form, or send it:

```json
{
  "reason": "lock left by the earlier release; checked no terraform is running",
  "confirm": true,
  "release_locks": [{"module": "compute", "version": "<observed.version>", "lock_id": "<observed.lock_id>"}]
}
```

bioAF releases it only if the stored object is still exactly the one you reviewed; a lock that
changed since is refused with 409 and nothing is released. This works for an operation that an
earlier release already settled: bioAF holds installation-wide exclusion again while it releases
the lock, and refuses while another operation runs. A lock that is not part of the operation's
modules is refused.

Do not use `terraform force-unlock` on a lock bioAF holds for a running or recovery-required
operation. On S3 it deletes by key without a condition, so a lock taken in between could be removed.

## After recovery

Run the action again. The next plan or apply reads the current state and goes through every
existing protection (state backup and receipt, the Terraform binary check, the reviewed-plan
comparison and the saved plan file). An interrupted action is never replayed automatically, and
releasing a lock never restores or rewrites state. Restoring a state backup is a separate,
controlled procedure: see [terraform-version-upgrades.md](terraform-version-upgrades.md).

## Upgrades and rollback

Runs and operations from before this change have no lock claims; their locks are never presumed to
be bioAF's and go through the review above. Do not roll back to a release without lock claims
while an operation is waiting on its lock: older releases deleted the lock without checking whose
it was and released exclusion even when that failed. Recover the operation first.

## Permissions

bioAF reads, creates and deletes only the lock object at each module's exact key in the
installation's own state bucket. The application's existing state bucket access covers it on both
clouds (Google Cloud: the state bucket's object permissions; AWS: the installer's `s3:*` grant on
`bioaf-*` buckets in the account). No new permission is needed.
