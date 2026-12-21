# Notebook Sessions: saving, recovery and headless runs (GCP and AWS)

Jupyter and RStudio Notebook Sessions run as one Pod per session in the cluster's `bioaf-notebooks`
namespace; headless executions (curated templates run by the validation driver) use the same Pod
shape without a Service. GCP and AWS installations follow the same rules. This page covers how a
session's work is saved, what is recorded when something cannot be confirmed, and how an operator
recovers it.

## Where work is saved

| What | Saved to (working bucket) | When |
| --- | --- | --- |
| The user's home (`/home/jovyan`) | `notebooks/<user id>/` | Stop, idle stop, manual sync |
| `/outputs` | `sessions/<session id>/outputs/` | Stop, idle stop |
| Notebooks and scripts (up to three folders deep) | `sessions/<session id>/scripts/<path below the home>` | Stop, idle stop |
| A home whose restore was not confirmed (below) | `sessions/<session id>/home-unverified/` | Stop, idle stop, manual sync |

After a save, the saved files are recorded on the session (`lifecycle.outputs_pending`), then each
output is registered as a File by its exact path below `sessions/<session id>/` and moved, one File at
a time, to the same path in the results bucket. The working copy is removed only after the new
reference commits (the storage cleanup pass). If registration fails, or some Files cannot move yet,
the record stays and the periodic notebook pass finishes it without the Pod; the session's output
prefix moves to the results bucket only once every File has. A stop with no working bucket configured
saves nothing and keeps the Pod.

Saves never follow a symbolic link out of the home or `/outputs` (S3 `--no-follow-symlinks`, GCS
`gsutil rsync -e`): a link is skipped, not copied as the file it points to. Only a confirmed save is
registered; a failed attempt's files are not, and a later confirmed save that replaced a registered
file's bytes updates that File and verifies it again. The saved files are recorded before the Pod is
deleted, so a crash between the two leaves them to finish once the session has finished (a session
still running after its Stop died keeps working, and its next confirmed save replaces that record).
A record is finished only once no further save is owed (`cleanup.save_outputs` is not `true`): a save
still owed, such as one waiting on a crashed worker's claim, replaces the record with what it saves.
Unfinished output records are retried least recently attempted first (`lifecycle.outputs_attempted_at`),
and a session another worker holds is skipped, never waited on. One registration of a session runs at
a time, serialized on the session's row lock (the lock every lifecycle path takes first); an output
already registered and moved is skipped, as before. Once they are recorded the save counts
as confirmed: if the release that follows fails (its reply lost, say), the retry only releases and
never saves again. Every exec and delete addresses the Pod by the UID recorded at launch (or, for an
older session, the UID read when the save starts), and that UID is checked again before each command:
a replacement Pod with the same labels is never touched, and a save interrupted by a replacement is
not reported saved. A manual sync takes the same claim as Stop and is skipped
(`manual_sync.state: not_attempted`) while another save runs. A Stop that arrives while a manual sync
holds the claim records the save as owed (`cleanup.save_outputs`, `cleanup.state: pending`); the
periodic pass saves it once the sync finishes, before anything is released.

Credentials the launch writes into the home (`.ssh/id_rsa`, `.ssh/known_hosts` and `.ssh/config`, the
RStudio Git setup) are never saved and never restored from an older save. Copies saved by earlier
releases stay in the working bucket under `notebooks/<user id>/.ssh/`; remove them there if the key
should no longer exist anywhere.

Every step of a save is checked on its own: a home or outputs sync, any copy in the script batch,
and the listing of saved files. A step that fails, an exit status that is missing, or a listing that
was denied or could not be read keeps the Pod and records that a save is still owed; the periodic
notebook pass retries it. Only a listing that says the session's prefix holds no objects counts as
empty. Competing saves (Stop, both idle checks, the periodic pass) are serialized by a claim
committed before any command runs; a claim older than 45 minutes belongs to a worker that died and
can be taken over. A claim holds only while the session's whole recorded identity is unchanged: its cluster
instance and the UIDs of its Pod, Service, access Secret and key Secret. An identity recorded after the claim was
taken (a late launch reply reporting a Secret, for example) ends that claim before its next write or delete, and
the next claim acts under the new identity.

## The home restore

When a session starts, its saved home is restored into the Pod. The restore never stops the session
from starting, as before, but it now records `complete`, `empty` (a first session) or `failed` in a
small volume only the storage containers mount; the IDE cannot write it, so nothing a user does can
make an unrestored home look restored.

Every write back to the home reads that record first:

- `complete` or `empty`: the home is saved to `notebooks/<user id>/`, as before.
- Anything else: the session's home is saved to `sessions/<session id>/home-unverified/` instead, and
  the user's saved home is left as it was. The session's cleanup record names this prefix
  (`provider_metadata.lifecycle.cleanup.home_recovery_prefix`). The edits are not merged into the
  user's home; the next session starts from the last verified home.

Sessions started before this release have no record and save their home as before.

**Recovering a home-unverified copy.** Compare `sessions/<session id>/home-unverified/` with the
user's `notebooks/<user id>/` and copy back the files the user wants,
for example with `gcloud storage cp` or `aws s3 cp`, never a sync that deletes. Then tell the user.

## What is recorded when work cannot be saved

The session record's `provider_metadata.lifecycle` holds:

| Key | Meaning |
| --- | --- |
| `cleanup.save_outputs: true` | A save is owed; the Pod is kept until a save is confirmed |
| `cleanup.state` | `pending` (retried), `blocked` (needs an operator), `complete` |
| `cleanup.work_lost` | The Pod was gone before its owed save; nothing more can be saved |
| `cleanup.home_recovery_prefix` | Where an unconfirmed home was saved (above) |
| `save_claim` | The save in progress (token and start time) |
| `manual_sync` | The last manual sync's outcome (`saved`, `failed`, `not_attempted`); the API still answers "Sync triggered" |
| `cluster`, `cluster_instance` | The cluster (owner, location, name) and the instance (endpoint and CA) the session was reserved on |

A session whose cluster was replaced (same name, new endpoint or CA) or whose cluster cannot be read
is not acted on: `blocked` and deferred respectively. A teardown that destroys the cluster while a
save is owed leaves the owed save recorded; if the Pod's only copy went with the cluster, that work is
lost and the record says so when cleanup next runs.

## Headless executions

A headless run's session and its link from the validation study are committed before its Pod is
created, so a restart or a lost launch reply never starts a second run. Its outputs are saved under
its numeric session ID, it never writes the user's interactive home, and every end (success, failure,
deadline, failed launch) saves what it can and releases the Pod, sidecar included, after checking the
Pod is that run's. A launch with no recorded outcome is looked up after 30 minutes (and fails if its Pod is
confirmed absent; the late-launch watch then runs to the end of its one-hour window); a run still unfinished
after 24 hours fails. Unfinished runs are observed by the notebook lifecycle job whether or not the driver still polls,
one observer at a time, least recently observed first (`lifecycle.observed_at`), so long runs never
crowd out later ones. Results whose registration did not finish are finished from the record
without the Pod, and the Pod is then released if that never happened: the release is recorded as
owed in the same commit as the saved files, for every ending (success, failure, idle stop). A failed
run's files are saved but never registered, including by the periodic pass. Every terminate reads the
run's Pod and deletes it through one refreshed client pinned to one cluster instance. A run's status
is read only from its own Pod (labels, organization, recorded UID); another Pod under its name reports
`pod_state: foreign` and decides nothing. A launch that raises (its reply may have been lost) fails at once with its classified launch reason,
as before, and deletes nothing. The run keeps a late-launch watch for its launch window (`lifecycle.late_launch_until`,
one hour from its reservation): the periodic pass looks for the run's own Pod, and one that appears is
saved (never registered: the run failed) and released. A confirmed absence after the window closes the
watch; a Pod that cannot be verified is left `blocked` for an operator at the run deadline. A launch
whose outcome was never recorded (the worker died) is looked up at the start deadline: an existing Pod
that is the run's is adopted (`launch: adopted`), pinned to its UID, and observed like any other.
Adoption needs the run's recorded cluster instance; a status read through a client for another
instance reports `pod_state: cluster_changed` (or `cluster_unknown`) and decides nothing. A run's
input links are remembered with its reservation and written on success or adoption.  Interactive sessions and headless runs share one cluster identity rule
(`notebook_lifecycle.bind_identity`), and identity is only ever recorded, never inferred. A record is
acted on only through a client for its recorded cluster instance (from the reservation, from the create
when the reservation could not read it, or from the upgrade identity step below), and its objects only
under the UIDs recorded for them (from the launch, a lost create's adoption, the late-launch watch, or
the upgrade step). A record without an instance is never acted on automatically (`blocked`). From the
reservation until the launch outcome is recorded (`lifecycle.late_launch_until`, one hour; a lost reply
leaves it open), the launch's own objects on the recorded instance may be adopted by their labels;
nothing found yet is not final until it passes. Outside that window an object whose UID was never
recorded is not this session's, whatever its labels. A late Pod whose notebook has not started is left
alone until it starts or the run deadline; then a save is attempted (never released unsaved), a save
that fails `5` times (`cleanup.save_attempts`) leaves the run `blocked` with its Pod kept, a finished run
in that state is failed, and nothing acts on a `blocked` run automatically again. A confirmed save
(`cleanup.save_outputs: false`, committed with the saved files) is never repeated. Objects adopted inside a launch
window have their UIDs recorded before anything acts on them, so every retry is pinned to them; a Stop
that finds nothing while the window is open leaves cleanup pending. A launch's identity (instance, Pod
and Service UIDs) is recorded even when readiness or a Stop moved the session first. A Service's address
is accepted only from the Service with the recorded UID. The session's Secrets (the Jupyter access Secret and,
in key mode, the key Secret) are recorded the same way: the launch reports the UID of each Secret it created
(also when any step after the first object fails, from the staged key Secret on: the Pod manifest, the access
Secret, the Pod or the Service; `LaunchIncomplete` carries every identity created, the Secrets' included). The
identities a launch reports are recorded only where nothing is recorded, whatever moved the session meanwhile
(reconciliation, a Stop, an operator's block). A complete reply and a partial one get the same decision: on a
session that already ended, a cleanup already complete is reopened, and for a headless run a Pod recorded only
now owes its save unless a save was confirmed (`cleanup.save_confirmed`; a cleanup that completed because no Pod
existed is not one). A block stays a block, with the save recorded as owed. A result is recorded only on a
compatible record: its workload reference unset or the one the launch was made under or reports, and every cluster
instance and UID it reports unrecorded or the same. An incompatible result records nothing actionable and moves no
status; its evidence is kept as `lifecycle.launch_conflict` for an operator and the launch window closes. Before a
headless save, a status read decides: the notebook started or its Pod is confirmed gone (the save or the loss is
recorded), still starting (recovery waits until the run deadline, then its bounded save attempts decide), or
unverifiable (a failed read, or a Pod not provably the run's: recovery waits, and past the run deadline the run is
left for an operator with its save owed). The provider reports what each termination found about the owed save
(`save_outcome`) and never raises for it; one application rule decides the consequences:

| Outcome | Meaning | Save attempts |
| --- | --- | --- |
| `client_unavailable` | No verified client for the recorded cluster (a refresh that failed or timed out, a client on another cluster, no recorded cluster); nothing ran | Kept |
| `ownership_unverified` | The Pod's ownership could not be read, at the first check or before a command | Kept |
| `pod_replaced` | The Pod under the name is not the session's (its release is blocked) | Kept |
| `save_failed` | A save step ran and failed, or there is no working bucket | One added |
| `save_unknown` | A save step ran and its result could not be read, its files could not be recorded, or the call failed | One added |
| `confirmed` | Every save step succeeded and was recorded; a release that failed afterwards is retried with no save owed | Not owed |
| `pod_gone` | The Pod was gone before its owed save (`work_lost`) | Not owed |

A wait never spends a save attempt either, and the count belongs to the owed save: whichever operation writes the
cleanup next (an idle stop, a failure, a deferral, a block), the count is kept until the save is confirmed or no
longer owed. A headless run is left for an operator after five real save failures. An outage spends none of them:
within the run deadline the save is retried and runs once connectivity returns. Past the run deadline a run whose
state still cannot be verified is left for an operator (`blocked`, its save owed and its count kept), and stays
blocked after connectivity returns until an operator acts. A launch result is decided
atomically: the session row is locked before its compatibility is read and stays locked until the result's
identity, input provenance and status change are committed, so another worker's change waits for it. Its input
provenance follows that decision: a compatible result naming the created Pod links the session's inputs (retried
until linked), a conflicting one never does. Every caller then works from the stored session (a conflicting
result included), so what it returns, audits and decides from (the validation driver's Level-2 fallback) is what
is stored. An
adoption inside the launch window records them with the Pod's, and the upgrade step binds them once. Each Secret
is deleted only under its recorded UID, or as owned by nothing but the recorded Pod; one carrying the session's
labels with neither is `unrecorded` (never deleted; inside the launch window it is adopted, afterwards it is left
for an operator, `blocked`). A Secret that replaced the session's is therefore never deleted, while one whose
owner reference could not be attached is still released under its recorded UID. A Stop, idle
stop or timeout that is blocked for want of identity still records the owed save, so the cleanup that
follows the upgrade step saves before it deletes. Polls and idle stops decide from the locked row,
so a run another worker already finished is never changed or terminated again, and the idle monitor
announces a stop only when one happened. A headless run past the idle
timeout is stopped through its own path (its organization, cluster instance and Pod UID), saved,
registered and released like any other ending; its status reads `stopped`. A run counts as completed only when the adapter confirms its results were saved;
a run whose Pod disappeared before that is failed (`cleanup.work_lost`), so the validation driver's
fallback applies. A save or release that cannot be confirmed keeps a pending record that the notebook
lifecycle job settles, including for a run still marked running. The executed notebook and captured
scripts never count as the run's result. A headless launch that failed after staging its key Secret reports it;
one whose worker stopped is identified by a pass while its launch window is open, so the Secret is released under
its UID once the window closes.

The provider enforces one authority rule itself, the same as the viewer's (`workload_authority`): a release,
containment's change of a public Service and every command run in a Pod (a Stop's or a timeout's save, the output
listing, a manual sync) act only through the session's recorded cluster instance and only on objects under their
recorded UIDs, whatever the caller passes (`strict` is forced; label-only objects are `unrecorded`). A command
also needs the session's recorded Pod UID and the live Pod read as owned under it before each command. A
termination or manual sync without a verified workload, without a recorded cluster or with label-only
verification runs no command and deletes nothing; an owed save stays owed.

Known limitation: the run's shell ends with `|| true`, so a notebook that raises still exits 0. The
validation driver's required-output check catches a run that produced no result.

## Runner identity and permissions

None new. On EKS a session starts only after its runner account (`bioaf-notebook-runner`) is
confirmed bound to the configured IRSA role (a Pod without it would use the node's instance role);
the Google key is never read or staged on EKS. On GKE the annotation is patched as before. New
installations no longer grant the runner the `edit` role (its Pods never mount the token); on upgrade
bioAF removes exactly the binding it created. A namespace that predates the runner account gets it.

In key credential mode (GCP), each session and headless run mounts its own immutable key Secret
(`bioaf-notebook-key-<session id>`), created from the stored key current at its launch, owned by its Pod and
released with it (also when its launch failed before a Pod existed). A key rotation reaches only sessions
launched after it; a running session keeps the key it started with until it stops. The Secret, like the
Jupyter access Secret, is adopted, attached and deleted only when it carries `bioaf.io/managed=true` and the
session's labels and its recorded UID (or is owned by nothing but the session's recorded Pod). Sessions launched
before this release
still mount the former shared `bioaf-gcs-sa-key` Secret, which notebooks no longer write.

## Upgrade and rollback

No database migration is needed for Notebook Sessions, but one upgrade step is.

### Binding records from before the upgrade

Sessions and headless runs started before this release recorded no cluster instance and no Pod or
Service UIDs, so nothing recorded can prove which cluster's objects are theirs. bioAF does not act on
them (Stop, idle stop, cleanup, status) until this step records it. Run it once after upgrading:

```bash
docker compose exec backend python -m app.cli.bind_notebook_identity
docker compose exec backend python -m app.cli.bind_notebook_identity --confirm-cluster-not-replaced
```

The first command only reports. Confirm only if the compute cluster was not replaced (destroyed and
recreated under the same name) since those sessions started: each record's current instance, and the
UIDs of the objects under its names that carry its identity, are then recorded
(`lifecycle.identity_bound`). A UID already recorded must match; the binding is written only while the
record still has no instance (a record bound or launched meanwhile reports `changed`), and a cleanup
blocked only for want of identity is reopened as stored at that moment. A record whose names hold something that is not its own, or that could
not be read, is not bound and stays `blocked`: inspect it (`kubectl get pod,svc -n bioaf-notebooks -l
bioaf.io/session=<id> --show-labels`) and remove its resources by hand if they are its own. Until the
step runs, Stop of an older session marks it stopped without saving or deleting anything; running the
step and then the periodic pass completes those stops. Pods launched earlier save as before once bound
(no restore record).
Rolling back keeps saved bytes and records; an earlier release ignores the new record keys and the
`home-unverified/` copies (reconcile those by hand first, above).
