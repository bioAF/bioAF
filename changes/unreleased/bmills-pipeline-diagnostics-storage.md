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
  Nextflow left behind: only that launch's, each only after recording how it ended, retrying until
  the launch's Job has ended and none are left. A cancelled run's Job that is still running is
  stopped again. This continues after a restart or an interrupted cancellation, and a failure
  interrupted before its completion work (experiment status, outputs, audit, notification) gets that
  work done once. Runs launched earlier are not cleaned up automatically; the backend log names them.
  Database migration 160 adds the private table that tracks this; its downgrade refuses while any of
  it is unresolved, including a Job that may still be running (see the operator guide's rollback
  steps).
- Cancelling a Pipeline Run now stops its Nextflow head pod with its Job. The cancel used to leave
  the head pod running, still creating task pods; a head pod already left behind is removed by the
  next cancel or cleanup pass.
- On AWS, task pods can start again: the pipelines, interactive and pipeline-head node groups tell the
  cluster autoscaler their disk size, so it scales a group up from zero for tasks that request disk.
  Existing installations get the tags with the next compute apply ("Check for Infrastructure Updates").
  Each task also asks for slightly less disk (105 GB on the default 120 GB pool, was 107), matching
  what an EKS node grants: the request used to exceed it by a fraction of a GiB, so no task scheduled.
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

- A reviewed Terraform plan is applied at most once, by any route (the apply button, stack
  deployment, background cluster changes): before Terraform starts, its operation records that it
  launched Terraform for that plan, so the plan is refused afterwards whatever else fails. If bioAF
  then cannot record the result (of an apply or a teardown), the operation waits for an administrator
  to mark it recovered instead of ending as failed, and keeps other infrastructure changes waiting. A
  request that ends before Terraform starts releases its operation and leaves the plan ready to
  apply. Applying no longer hangs after Terraform finishes, and status polling no longer fails while
  a teardown runs beside a plan awaiting approval. Database migrations 159 (how the
  one-operation-at-a-time rule is enforced; the rule is unchanged) and 161 (the launch record) can be
  downgraded.
- New operator guide: `docs/operations/pipeline-diagnostics.md` (what is kept and where, missing
  versus denied, access, upgrade and rollback, File moves and cleanup).
