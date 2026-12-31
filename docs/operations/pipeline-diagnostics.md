# Pipeline Run diagnostics: logs, reports and progress after the pod is gone (GCP and AWS)

A finished Pipeline Run's Kubernetes Job and head pod are removed by Kubernetes one hour after the
Job ends (`ttlSecondsAfterFinished: 3600`). The run page keeps showing its logs, report and progress
after that because bioAF keeps copies in the installation's RAW bucket. GCP and AWS installations
follow the same rules, read and write through the installation's own storage (Cloud Storage or S3),
and need no new permissions.

## What is kept, and where

`<job>` is the run's recorded Kubernetes Job name, for example `bioaf-pipeline-42-1765700000`
(runs launched before the timestamp suffix existed have names like `bioaf-pipeline-42`). Every
launch from this release also gets its own launch id (`<launch>`, 32 hexadecimal characters,
recorded with the run as `launch_id`), and its objects are kept under it, so no two launches ever
share an object, even one that reuses a run number after a database restore. Runs launched earlier
keep their objects where they are, without the launch id.

| Object in the RAW bucket | Written by | Shown as |
| --- | --- | --- |
| `nextflow-traces/<job>/<launch>/pipeline.log` | bioAF, from the head pod's `pipeline` container, when the run ends or is cancelled | System Logs, once the pod is gone |
| `nextflow-reports/<job>/<launch>/report.html` | Nextflow (`-with-report`) | Report tab; registered as the run's `report.html` File |
| `nextflow-traces/<job>/<launch>/trace.tsv` | Nextflow (`-with-trace`) | Process progress; registered as the run's `trace.tsv` File |

For runs launched before launch ids, the same objects sit directly under `<job>/`.

The registered `report.html` and `trace.tsv` Files are served, downloaded, moved and exported like
any other File. The run page reads the report at the run's own key, as it always has: once that
object is gone (the File was deleted through bioAF, or File organization moved it elsewhere) the
run page shows no report, even where the bucket keeps an older version, while a moved File keeps
ordinary File access at its new location. A report is also shown only while the object at the run's
key is still the version the run recorded. For launches with a launch id no other launch can write their objects. For runs
launched earlier, a later run that reused the same run number and launch second (only possible
after a database restore) could have replaced them; that residual risk is accepted for those runs.

Custom Pipeline reports (`report/report.html` or `report/report.md`) and configured log files are
saved by the run itself into its own output folder in the results bucket, as before.

If the RAW bucket setting is missing, empty or `null`, nothing is written or read there: a launch
still runs, and the run page shows only what the live pod or Cloud Logging can provide.

## Where System Logs come from

The run page asks for the system log and bioAF tries, in order, stopping at the first answer:

1. **The live head pod** (its `pipeline` container), while it exists. An empty log from a running pod
   is shown as empty.
2. **The cluster's retained log service**, for the last 30 days, used only when it returns the complete log
   within 30 seconds (credential acquisition and every page included) and within bioAF's entry (200,000) and byte
   (64 MiB) limits; otherwise the saved copy answers, never a partial log. One entry is one line, blank lines
   included; bioAF rebuilds the text with every line and its line ending, so it matches the pod's own log and the
   saved copy (and also has any lines the pod printed after the copy was saved). The limits and the deadline are
   checked as each entry and each page arrives, so a read over a limit or past its time stops fetching at once.
   At most four such reads run at once; one the page has stopped waiting for ends at its next page and frees its
   place. Every entry must prove it is the recorded launch's head container, by the identity the provider recorded
   with it: one entry that is missing any of it or names anything else makes the whole read unusable, as does a
   run whose launch was recorded without its Job UID.
   - **GKE**: Cloud Logging. The query names this installation's cluster and location, the namespace, the
     `pipeline` container and the Job's own pod label (and its UID when recorded), and every entry's resource and
     pod labels must name them too; it is skipped when the project, cluster name or location setting is missing.
   - **EKS**: CloudWatch Logs `/bioaf/<account>-<region>/workload`, written by bioAF's workload collector (AWS for
     Fluent Bit on the pipeline-head nodes, installed by deploy and **Check for Infrastructure Updates**). The
     query names the recorded Job's streams (`<cluster>.<namespace>.<job>-...`) and its recorded UID. Every event
     must carry this cluster, this installation, the namespace, the `pipeline` container, the Job and its UID, and
     its pod (matching its stream) and pod UID (one UID per pod, and the head pod's own when it was still seen),
     which the collector takes from Kubernetes, never from the log text; events are shown in the order CloudWatch
     returns them, and one out of time order makes the read unusable rather than reordered. A run
     without a recorded Job UID (launched before UIDs were recorded) is not read here.

     Only bioAF's own launches are collected. The `bioaf-app` EKS access entry gives the backend the
     `bioaf:launchers` Kubernetes group, and an admission policy bioAF installs with the collector lets only that
     group create or change a Job or CronJob in the pipeline namespace: no other identity may, cluster
     administrators and the namespace's own service accounts (the pipeline runner, and every task pod, which runs
     as it) included. In that namespace only the Job controller may create a pod that claims a Job's ownership or
     labels, sets the launch-authority label, or has a container named `pipeline`. Each launch labels its head pod
     with the policy binding's UID, which the API server assigned when bioAF created the binding, and the collector
     exports only heads with that label: a Job that existed before the policy is never collected. Before configuring
     the collector, bioAF confirms its own identity carries the launcher group and that the API server is enforcing
     the policy (dry runs of a forged head pod and of a runner-created Job must both be refused). If either cannot
     be established, nothing is exported and the check reports **launch authority**; an installation created without
     `bioaf-app` (the cluster creator granted admin instead) has no such access entry and stays in that state, and an
     existing cluster gets the group with its next compute update. Launching Jobs in the pipeline namespace by hand,
     even as a cluster administrator, is refused.
3. **The saved copy** in the RAW bucket (above).
4. **The pod's termination details** (exit code, reason), if the pod still exists.

Otherwise the page says "No logs available for job `<job>` (the pod is gone and no saved log was
found)", on both clouds. The backend log names why a retained read was not used, by category only
(`outcome=timeout|entries|bytes|unavailable|denied|incomplete|ambiguous|busy`).

The EKS collector's state is reported by deploy and **Check for Infrastructure Updates**: configured with no
pipeline-head node yet is complete ("starts on the first eligible node"); not ready on its nodes, another
collector already reading the cluster's container logs, or a same-named object bioAF does not manage leaves the
check unfinished with that reason, and the next check retries it. EKS control-plane logging is not a workload log
and is not read here.

bioAF reads a live pod only when it can prove the pod is this run's: the Job must carry the run's
`bioaf.io/pipeline-run` label and the pod must be owned by that Job. If two pods claim the Job,
neither is read. If the Job found under the recorded name belongs to a different run (a reused run
number launched in the same second), no source is read for that run: the page shows the same "No
logs available" message and the backend log records `Job <job> does not belong to run <id>`. A run
whose recorded Job fields disagree with each other shows empty logs, no report and no progress.

Launches from this release also record the Job's Kubernetes UID with the run, and the saved log
records the UID and run it came from. A run with a recorded UID reads only its own launch's saved log,
so a later run that reuses an earlier run's number and Job name never shows the earlier log (the
earlier object is kept). Runs launched before this release read a saved log of their own run number,
or one saved before launches were recorded.

The Nextflow report and trace carry no launch record of their own. When the log is saved at the end
of a run, bioAF also records the exact versions of the report and trace it finds (or that there were
none) with the saved log. From then on the run page, progress and File registration use exactly
those versions; a report or trace that appears or changes later is another launch's and is not
shown. A run with no such record shows the current report and trace unless a collision is evident:
another run records the same Job name, or the saved log at that name belongs to another launch, or
that check cannot be completed. The backend log then says `... report and trace refused`.

Status polling and cancellation also use the recorded launch: a Job of another launch under the same
name is never reported as this run's or deleted (the delete carries the Job's UID as a
precondition). A run whose recorded Job fields disagree is still polled by its Job name so it can
finish, but it is cancelled in bioAF without deleting any Job, and none of its diagnostics are read.

## When the log is saved, and what can be missing

- **Normal completion or failure:** saved while the pod still exists, before outputs are collected.
- **Cancellation:** saved before the Job is deleted, then the Job is deleted whatever happened to the
  save. A cancellation snapshot can lack the last lines the pipeline printed while shutting down.
- **A run failed because its tasks could never be scheduled:** saved once, before its Job is deleted.

Each save waits at most 60 seconds, so a slow cluster or bucket cannot hold up cancellation or the
monitor. A save never replaces an object: if `pipeline.log` already holds exactly the same bytes (a
repeated attempt) that is success; if it holds anything else, bioAF keeps the existing object and logs
a conflict. While an administrator has paused storage writes, no log is saved.

A log that was not saved is recorded in the backend log as
`Pipeline log was not saved (run_id=<id> job=<job> outcome=<outcome>)`. Outcomes:

| Outcome | Meaning | What to do |
| --- | --- | --- |
| `not_saved` | The pod was already gone, its log could not be read, or the destination held a different object | Nothing to recover from the cluster. Check the bucket object if a conflict was logged. |
| `timed_out` | The save did not finish within 60 seconds | Check the bucket: the write may have completed after the wait ended. |
| `storage_writes_paused` | Storage writes were paused | Expected during storage changes. |
| `error_type=<class>` | The cluster or bucket refused or failed | Check the backend's cluster and bucket access. |

There is no later retry: bioAF does not recover a log after the pod is gone. While the Job still
exists (up to an hour after it ended), the live log is still shown on the run page.

## Leftover task pods

Nextflow creates each task as its own pod, and deleting a run's head Job does not remove them. When a
run launched by this release is cancelled or fails, bioAF removes that launch's task pods: only pods
carrying both its `bioaf.io/run-id` and its own `bioaf.io/launch-id` label, never the head pod, each
deleted under its Kubernetes UID so a different pod that later takes the same name is untouched. The
same rule applies on GKE and EKS.

How it stays safe and finishes:

- **Recorded first.** The cancellation (or failure) and the pending cleanup are committed before the
  Job is deleted. A backend interrupted after the delete leaves a cancelled run whose task pods the
  monitor still removes; the cancellation is not recorded twice. A run failed because its tasks could
  never be scheduled also records that its completion work (experiment status, outputs, audit entry,
  notification) is still owed; if the backend stops before that work, the monitor does it once, and
  two workers never both do it.
- **Evidence first.** Each pass reads how the tasks ended and commits it before deleting anything: on
  the run as before (the most recent 50), and privately in full (exit code, reason and finish time by
  exact pod and container), so how every removed pod ended stays on record. A pod is deleted
  only when every container of it that ended has its termination committed; a pod that ended after the
  read, or a new pod that took an old pod's name, is kept until a later pass records it. A pass that
  cannot read the evidence deletes no task pod.
- **The Job is stopped regardless.** Each pass first reads the launch's Job on its own (never through
  a pod list), with a share of the time kept for it. A cancelled run's Job that is still running (its
  first delete failed or was interrupted) is deleted again under the run's recorded identity, whether
  or not the pods or the task evidence could be read. After cleanup stops, a Job that may still run
  keeps being checked (and stopped) until it is gone, and the launch's task pods are checked (not
  deleted) until none remain.
- **Proof of the end.** Cleanup finishes (`done`) only when the launch's Job is gone, replaced by
  another launch's, or has ended, and none of its pods remain.
- **Bounded.** The monitor retries every 30 seconds, also after a restart, least recently tried first:
  up to 50 runs a pass, and a pass starts no new run after 60 seconds. One run's attempt covers the
  evidence read, the Job and pod reads, up to 50 deletes (rotating, so pods that keep failing do not
  starve the rest) and any repeated stop, and starts nothing new after 20 seconds. A single cluster
  call that has already started can run to its own request timeout, so an attempt or a pass can end
  somewhat later than these limits. A second monitor pass (another worker) skips a run another
  attempt is working on without waiting for it, and goes on to the other runs.
- **Simulated compute** never contacts a cluster; pending cleanups wait for a real one and are never
  given up on.

The state is private (`pipeline_task_cleanups`), never part of a run's API response or provenance.

| Backend log (`bioaf.pipeline_task_cleanup`) | Meaning | What to do |
| --- | --- | --- |
| `Run <id>: no task pods are left` | Cleanup finished | Nothing. |
| `Run <id>: its Job was still running and was stopped again` | A cancellation's first Job delete had failed or was interrupted | Nothing; cleanup continues. |
| `Run <id>: its Job <job> may still be running and could not be stopped` (warning) | The repeated stop failed this pass | Nothing unless it persists: check the backend's cluster access. |
| `Task evidence for run <id> could not be read` | The cluster did not answer; no task pod was deleted | Nothing unless it persists: check the backend's cluster access. |
| `Run <id>: its interrupted failure handling was finished` | Owed completion work was done after a restart | Nothing. |
| `Run <id>: its task pods were not all removed within 24 hours; cleanup stopped` | State `abandoned` | Delete the pods with the labels the message names, in the namespace it names. |
| `Run <id>: its Job <job> may still be running ... Check it and delete it by hand` (error) | Abandoned while the Job could still run (it can still start task pods and nodes) | Check the Job's `bioaf.io/pipeline-run` label, then `kubectl delete job <job>` in the namespace named. |
| `Run <id> was launched before launch IDs, so its task pods are not cleaned up automatically` | A run from an earlier release; bioAF never deletes by run ID alone | Check the pods labelled `bioaf.io/run-id=<id>` belong to it, then delete them. |
| `Run <id>: its recorded Job is ambiguous` | The run's Job record disagrees with itself | Check the pods' labels by hand before deleting any. |

To see a run's cleanup state: `SELECT state, attempts, last_outcome, last_attempt_at, job_may_run,
completion_pending FROM pipeline_task_cleanups WHERE run_id = <id>;` and how its removed pods ended:
`SELECT evidence FROM pipeline_task_cleanups WHERE run_id = <id>;`

Completed runs are not cleaned up this way: Nextflow removes the task pods of a run that finishes.

## Task disk requests on GKE

Each nf-core task asks Kubernetes for ephemeral storage, so two genome-scale steps cannot share one
node's disk. The request is the smaller of 120 GB and what one pipelines node can grant. On GKE that
is the disk size less GKE's own reservation (10% for eviction plus the smaller of 50%, 6 GiB + 35% and
100 GiB) and filesystem overhead: about 41 GB on the default 100 GB disk, 94 GB on 200 GB, and the
full 120 GB from 300 GB up. A larger pipelines disk is needed for genome-scale steps that write more
than the smaller request.

## Missing versus denied

The run page shows "No report available." or no log for several different reasons. The backend log
tells them apart (outcome names are the same for reports, traces and saved logs):

| Backend log | Meaning |
| --- | --- |
| no message | The object does not exist (for example, Nextflow failed before writing its report). |
| `outcome=denied` | The bucket refused the read: check the backend identity's access to the RAW bucket. |
| `outcome=unavailable` | The bucket did not answer, failed, or returned fewer bytes than the object holds. Nothing partial is shown. Try again. |
| `outside its own output location or role; refused` | A Custom Pipeline run's stored report or log reference points outside its own output folder. It is never read. |

Saved logs, reports and traces are read whole, whatever their size. A trace that is not valid text
produces no progress; the last valid progress stays.

## Failure messages

A failed run's page shows the end of its log (from the last `ERROR ~` banner) as before. The
failure notification and activity-feed entry no longer carry that log text: they say the run failed
and point to the run page, because a workload can print anything, including a signed URL.
Messages bioAF writes itself (out of memory, Spot interruptions, tasks that could not be scheduled)
are unchanged. A NUL character in a failure log is stored as U+FFFD.

## Access

Logs, reports, provenance, references and run comparisons need `pipelines:view` and answer only for
runs of the caller's own Organization: a run of another Organization gets the same answer as a run
that does not exist. File downloads and `/provenance/report` keep their own `files:view` and
`files:download` rules.

The report is shown inside a sandboxed frame on the run page. The report response itself carries a
`sandbox` Content Security Policy, so opening it directly cannot run its scripts with bioAF's
origin; opening it without signing in gets 401.

## Upgrade and rollback

- **Upgrade** moves no objects and rewrites no records. Logs, reports and traces saved by earlier
  versions keep their keys and stay readable. AWS installations start showing retained logs,
  reports and progress for runs whose objects exist; nothing is backfilled for runs whose pod was
  already gone.
- **Rollback** keeps every object and File record, but roll back only to a revision that keeps this
  release's access controls: the Organization checks on logs, reports, provenance, references and
  comparisons, the report response's sandbox policy, and the run-ownership checks. Earlier revisions
  lack them, so they are not safe rollback targets even during recovery; if no such revision exists,
  fix forward instead. Any earlier backend reads the RAW bucket through Google's storage client only,
  so on AWS installations it shows no saved log, report or progress once the pod is gone (the
  objects are still in S3); rolling forward shows them again.
- **Rollback and File cleanup.** This release's storage cleanup job (run in the backend every
  minute, starting at startup) removes a File's old object only after confirming the File's
  current object is present (and, for moves, at the version the move recorded). Earlier backends
  skip that check and can remove the last good copy when the current object is missing or was
  replaced. This applies to every pending record: moves, uploads, ingest, and records written
  before this release. Before rolling back to a revision without it:

  1. Stop the current backend, so no new records are written during the check.
  2. Count every pending record, including those out of automatic attempts:

     ```sql
     SELECT count(*) FROM files
     WHERE jsonb_typeof(pending_storage_cleanup) = 'object';
     ```

  3. If the count is not zero, do not start the earlier backend; fix forward. A zero count is
     necessary but not sufficient: the other rollback requirements above still apply.
- **Rollback and task cleanup.** Earlier backends do not retry task cleanup, finish owed failure
  handling or watch a launch after cleanup stopped, and database migration 160's downgrade refuses
  while any of that is unresolved. Before rolling back below this release:

  1. With the current backend running, list unresolved work:

     ```sql
     SELECT c.run_id, c.state, c.completion_pending, c.job_may_run,
            r.provider_metadata->>'job_name' AS job, r.provider_metadata->>'job_uid' AS job_uid,
            r.provider_metadata->>'launch_id' AS launch_id
     FROM pipeline_task_cleanups c JOIN pipeline_runs r ON r.id = c.run_id
     WHERE c.state IN ('pending', 'abandoned') OR c.completion_pending OR c.job_may_run;
     ```

  2. If rows remain, leave the current backend running. The monitor retries pending cleanups every
     30 seconds and finishes owed failure handling. After a cleanup stops (`abandoned`), it deletes
     nothing more but keeps checking the launch, stopping its Job again if it had to be stopped, and
     resolves the row only when the Job has ended and no task pod of the launch remains. What it
     cannot remove, remove by hand, checking identity first:
     - the Job: its name and its `metadata.uid` must equal `job` and `job_uid` above, and its
       `bioaf.io/pipeline-run` label the run ID (`kubectl get job <job> -o jsonpath='{.metadata.uid}'`);
     - task pods: both `bioaf.io/run-id=<run_id>` and `bioaf.io/launch-id=<launch_id>`.
     The next check sees them gone and resolves the row.
  3. Roll back only when the query returns no rows. Do not edit these rows to get past the check:
     they are what the downgrade protects. If the work cannot be resolved, fix forward instead.
- **Cancelling a finished run** through the API leaves it as it is: no status change, no audit
  entry and no cluster call.

## File moves and cleanup

Moving a File (linking it to another experiment, or unlinking it) copies its bytes, commits the
new location, then removes the old object. The removal waits in the File's
`pending_storage_cleanup` record until it succeeds. Report and trace Files move like any other
File.

- **The old object is kept whenever the new one cannot be confirmed.** If the File's current object
  is missing or is no longer the version the move recorded, cleanup keeps the old object and its
  record. The backend log shows
  `File <id>: superseded object could not be removed (attempt <n>, error_type=DestinationUnconfirmed)`.
  Cleanup retries after 1, 5, 15 and 60 minutes, then stops and leaves the record for an
  administrator.
- **Deleting such a File returns 502** ("The file's storage could not be reached, so nothing was
  deleted"), because the old object is then the File's only copy. When both objects are confirmed
  gone (for example, a delete whose reply was lost), the next delete finishes normally. A File's
  object at a different version than the move recorded is not "gone": the record is kept.
- **While storage writes are paused**, cleanup settles and deletes nothing, and deleting a File with
  a pending record returns 409 and changes nothing. This includes a record whose old object another
  File still uses: it is settled only after writes reopen, and that object is kept. Retry after
  writes reopen.
- **After a storage teardown** marks a File's storage removed, deleting the File needs no storage
  and succeeds even when the provider is gone. Any pending record stays for the background pass.
- **Recovering a kept copy.** Keep both objects: the record's `uri` (the old object, at the
  record's `version`) and whatever is at the File's `storage_uri`. Do not copy bytes over either
  one. A copy is a new object with a new identity on GCS and on versioned S3, so it does not match
  the version the record names: cleanup, first readiness and deletion stay blocked. A location
  alone does not say which bytes to trust. Escalate to engineering with the File ID, the pending
  record (`uri`, `version`, `destination_uri`, `destination_version`, `attempts`) and the version
  now at each location. Once `attempts` reaches 5 the worker no longer selects the record, so
  waiting does not restart it.
- **Records from before this release, and upload and ingest records,** name no destination
  version. For them, cleanup confirms
  only that the File's current object exists, so a replaced object there is not detected.
- **A move that cannot prove which copy is right** returns 409 ("This file's earlier copy could
  not be checked, so it was not moved. Try again.") and changes nothing. Retry the move; if it keeps
  failing, compare the File's current object with the copy at the destination.
