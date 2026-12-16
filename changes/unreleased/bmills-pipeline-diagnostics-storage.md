### Pipelines

- On AWS installations a Pipeline Run's System Logs, Nextflow report and process progress now stay
  available after its head pod is removed and after a backend restart, as on GCP. bioAF saves the
  log to the RAW bucket when the run ends or is cancelled and reads all three through the
  installation's own storage (S3 or Cloud Storage). No new permissions are needed.
- New launches keep their log, report and trace under their own launch ID, so no launch can read
  or replace another's, even after a database restore. Runs launched earlier keep their objects
  where they are.
- The `report.html` and `trace.tsv` of nf-core runs on AWS are registered as Files, as on GCP, and
  are served, downloaded, moved and exported like any other File.
- Run logs, reports, provenance, references and comparisons answer only for runs of the caller's
  own Organization. Opening a report directly cannot run its scripts with bioAF's origin.
- On GCP, a run's System Logs read from Cloud Logging now keep their blank lines and final line
  ending, so they match the log shown while the pod was running and the saved copy.
- On GCP, nf-core task pods no longer ask for more disk than a pipelines node can grant. bioAF now
  sizes each task's disk request from GKE's own storage reservation, so a 100 GB pipelines pool
  (the default) schedules tasks again; pools of 300 GB and larger keep the 120 GB request for
  genome-scale steps.
- When a Pipeline Run launched by this release is cancelled or fails, bioAF removes the task pods
  Nextflow left behind (only that launch's, after recording how they ended), retrying until the
  launch's Job has ended and none are left, also after a restart or an interrupted cancellation.
  Runs launched earlier are not cleaned up automatically; the backend log names them. Database
  migration 160 adds the private table that tracks this.
- Failure notifications and activity-feed entries no longer include workload log text. The run page
  still shows the end of the log.

### Files

- Moving a File between Experiments never removes its last good copy. A move interrupted by a
  storage failure keeps both copies until the new one is confirmed, and finishes on retry.
- Deleting a File whose earlier location is still being cleaned up removes both copies or neither.
  While an administrator has paused storage writes, such a delete is refused and nothing changes.
- Deleting a File whose storage was already removed by a storage teardown succeeds without
  contacting storage.
- Two simultaneous deletes of one File delete it once.

### Operations

- Applying a reviewed Terraform plan (and the other streamed infrastructure actions) no longer hangs
  after Terraform finishes, and a reviewed plan is applied once even when it is submitted twice. The
  operation used to wait on the request's own open transaction, so it stayed "running" and kept every
  other infrastructure action blocked until the backend restarted. Database migration 159 changes how
  the one-operation-at-a-time rule is enforced; the rule itself is unchanged, and the migration can be
  downgraded.
- New operator guide: `docs/operations/pipeline-diagnostics.md` (what is kept and where, missing
  versus denied, access, upgrade and rollback, File moves and cleanup).
