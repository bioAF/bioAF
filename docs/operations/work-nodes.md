# Work Nodes: failures, recovery and charges

For installation operators. Each case below gives what to look up, the evidence to expect, who retries,
when to stop retrying, what stays and what may still be charged. Use sanitized identifiers in reports
(session ID, operation ID, instance ID): never tokens, private keys, user data, signed URLs, datasets,
raw logs or Terraform state.

Related: [Work Node images](work-node-images.md),
[verifying a Work Node's SSH host with bioAF down](work-node-host-verification.md).

## Where the evidence is

Everything bioAF knows about a node is on its `compute_sessions` row:

- `provider_metadata.launch_journal`: every provider request of the launch (zone, subnet, idempotency
  token, state `requested`/`created`/`refused`, refusal reason, times), the bound target, the readiness
  deadline and the bounded discovery (`discovery.rounds`, `discovery.ended`).
- `provider_metadata.allocation`: the native machine the launch requested.
- `provider_metadata.stop`: the current Stop attempt, its copy operations (IDs, kinds, prefixes, states),
  the verified per-file checks, the committed save inventory and any evidence gap.
- `provider_metadata.file_work`: registration and relocation still owed after release.

Read individual fields; never dump the row or the metadata document.

## Launch did not finish

| What the user sees | Evidence | Who acts |
| --- | --- | --- |
| `failed`, capacity ("No … capacity is available in any … zone") | every journal request `refused` with reason `capacity` | The user launches again later or picks another machine. Nothing to clean up. |
| `failed`, quota, permission or configuration message | one request `refused` with that reason, no later request | Raise the quota, fix the installation's permissions or deployment. Nothing was created. |
| `failed`, "launch could not be confirmed … may still incur charges" | a request still `requested` after the readiness window; `discovery` running or ended | Discovery reads the provider once a minute for an hour. If it ends without proof, look the request up yourself (below). |
| `failed`, "does not match what was requested" | a bound instance whose type, GPU count, GPU model (GCE) or identity differs | Check the instance; it may be running and charged. |

A failed launch frees the user's admission slot at once, but its keys stay until creation is ruled out
or the VM is released, so the user's SSH key cannot be replaced meanwhile.

**Looking up an unresolved request.** With the recorded target (`launch_journal.target`) and request:

- AWS: `aws ec2 describe-instances --region <region> --filters Name=client-token,Values=<idempotency>`
  (also `Name=tag:bioaf-session,Values=<session>`), including terminated instances.
- GCP: `gcloud compute operations list --project <project> --zones <zone> --filter='targetLink~bioaf-worknode-<session> AND operationType=insert'`
  and `gcloud compute instances describe bioaf-worknode-<session> --zone <zone>`.

A VM found this way is not made available to the user. To release it, the owner (or an authorized manager)
requests Stop through `POST /api/v1/work-nodes/sessions/<id>/stop`; bioAF saves and deletes it only after
verifying its identity. If ownership, ID or image evidence conflicts, bioAF will not contact or delete it:
prove ownership and exact identity yourself, preserve its outputs, obtain explicit authorization, then
terminate it with your own cloud access. If the provider never gives a decisive answer, escalate to the
provider; never clear the journal by hand. Withholding the access URL does not revoke access already
installed on an unexpected image: treat that as a possible credential exposure.

## Stop failed

| Reason | Meaning | Retry |
| --- | --- | --- |
| `save_failed` | `/outputs` was not proven saved: a copy, a listing page, a checksum or the deadline failed, a file was written, changed or removed after the save was proven (checked again just before deletion), or the launch's storage generation is no longer the installation's. VM and disk kept. | bioAF retries in the background up to 3 failed attempts, then only Retry stop. Progress (checked files and ranges) is kept between attempts. |
| `delete_unconfirmed` | Saved, and the deletion was asked for, but the provider has not proved this exact VM gone. Proof is the VM itself reported `terminated` with its recorded identity, or (GCE, in the recorded project) "not found". An EC2 "not found" is never proof, however long after the termination: it can answer for a running instance. | Retry stop. While a deletion that may have been accepted (accepted, or sent without an answer) is outstanding, nothing is saved or deleted again, however long ago it was sent. It is settled only from the provider's own record of exactly that deletion: on GCE its own delete operation, recorded when it was sent (finished with an error lets a later attempt save the running VM again and delete it). EC2 keeps no such record the app can read, so an EC2 deletion whose reply was lost stays here: confirm in the console whether the instance is still running and escalate with the instance ID; never edit the node's record. An EC2 VM that drops out of listings without ever being seen `terminated` stays here, holding its admission and key: never delete or edit the node's record, its launch journal or its Stop state. Confirm the termination from the instance's `TerminateInstances` CloudTrail event and its absence from the console, record the instance ID and both findings in the support ticket, and escalate to bioAF support. |
| `state_unknown` | The VM or the launch could not be read, or the VM under the name is not the recorded target: its immutable ID, the `bioaf-managed`, `bioaf-session`, `bioaf-launch`, `bioaf-user` and (EC2) `bioaf:installation` labels, the launch's provider, account or project, Region, zones, subnets and network (VPC on EC2), and, while running, the pinned image. EC2 VMs are read in the Region their launch recorded. A node bound without an immutable ID is completed from its launch's own settlement first; until that succeeds nothing is contacted or deleted. | Retry stop once the provider answers; for a conflicting VM see above. |

Each attempt is bounded: up to 45 minutes to save and verify, 5 more to release. A long save renews its
claim while it makes progress; a stalled one ends with `save_failed`. A successor that takes over an
abandoned claim resumes the same attempt with its original deadlines. To tell progress from repeated
timeouts, compare the count of checked files and ranges in `stop.checks` between attempts. When nothing
progresses (files that keep changing, or an inventory too large for one attempt), coordinate with the
owner to finish writing or to move completed outputs, then Retry stop. Save verification is never
bypassed. Every kept node still counts toward the owner's limit and costs.

**Copies that outlived their connection.** Each copy runs under a wrapper with an operation record on the
node (`/home/bioaf-sync/.bioaf-ops/<operation>.json`) and a 300-second watchdog. After a timeout or a lost
reply its destination is retired and later copies use fresh `work-node-saves/<session>/<operation>/`
prefixes in the working bucket; a file whose own copy timed out is relayed through the backend (one relay
at a time per backend process). These prefixes are not session outputs: after release, bioAF publishes the
verified copies to `sessions/<id>/outputs/` in the results store and removes only those recorded copies,
by exact version, while no File or upload names them. A timed-out directory copy switches that Stop to one
file per copy for good; a later attempt keeps every copy an earlier one verified and copies only the rest.
Charges: the extra objects until cleanup, the relay's transfer, and server-side copies.

The Stop saves to the working bucket the launch recorded, even if the installation's default changed
since (the node was granted that bucket).

**VM removed outside bioAF before a proven save.** The Stop completes and records
`stop.evidence_gap = vm_removed_before_save`; whatever was saved to storage is registered, nothing is
invented. Tell the owner what may be missing.

## File work after release

`file_work.state` is `pending` or `cleanup` while registration, publication, relocation or cleanup is
owed; the job retries it up to 10 times, then `exhausted` (with `last_error`). It never touches the VM
again. Publication waits while storage writes are paused. A recovered copy is published only where nothing
is, or adopted where its own earlier publication is (this save's ownership tags and the same bytes). With no
results bucket, a replaced copy, or another object at its destination, it stays where it is: resolve the
destination, then the next retry publishes it. A saved file whose name now holds a later version (a write
that arrived after the save) is not registered in its place; its saved version stays for the operator.

Every retry proves each earlier publication again (its recorded version still at its destination) before it
removes the recovery copy behind it. A publication that was removed since is published again from the
recovery copy; one replaced by other bytes keeps the recovery copy and leaves the work owed.

Late objects under `sessions/<id>/` (outside the saved inventory) are registered only when they carry the
node's shutdown-capture tags (`bioaf-capture=shutdown`, `bioaf-capture-session=<id>`), which the node's
shutdown capture writes. Anything else there (for example what an interrupted, retired copy left behind) is
not registered and stays where it is. Nodes launched before this release write untagged captures; their late
objects still register as before only after one clean release (no failed, retried or interrupted Stop, and
exactly one finished directory sync on the usual prefix); otherwise they stay for the operator.

A registered output is only ever downloaded as the version it was registered with: if the object at its name
was replaced since, the download answers 409 and the bytes stay where they are for the operator to inspect.
Late objects that arrive under `work-node-saves/<session>/` during the late window are added to
`file_work.retained`.

After the inventory is registered and moved, `file_work.state` is `late` for 15 minutes from the release:
each pass registers shutdown captures that arrived since. Then it is `done`.

When the launch's storage generation is no longer the installation's (the storage was replaced), File work
goes straight to `exhausted` with `last_error` `storage_generation_changed`: nothing is published,
registered, moved or removed. Recover the outputs from the old store by hand.

`file_work.retained` (state `done`) lists objects bioAF found under `work-node-saves/<session>/` but did
not record: partial copies of abandoned attempts, late arrivals, replaced versions. They are never deleted
automatically. Check each one (bucket listing with versions), keep what is unique, then delete the rest.

## Inputs and stored versions

A Work Node stages each input File as the exact version it was registered with: a GCS generation, or an
S3 version ID (only the Work Node role, named by its exact Terraform name `bioaf-work-node-<stack uid>`,
may read object versions of the bioAF buckets it already reads; no tag grants it). A File
whose stored copy changed since registration, or whose storage was deleted, refuses the launch with a message
naming it; nothing is staged from it. Re-register the file (upload it again) to use the new bytes. Staged
inputs under `/data` stay owned by root and are readable by the scientist.

Supported storage versions every bucket (bioAF's Terraform enables S3 versioning and GCS generations). An S3
bucket that was never versioned, or whose versioning is suspended, is not a supported installation: no File
stored there can be shown, downloaded or staged (whether it was recorded by ETag, by version ID, or, for a
File registered before versions were recorded, by nothing at all), and the request is refused rather than
served from whatever is at the name. The bucket's versioning is read once for each File read. Objects written before versioning was turned on
remain usable while it stays on.

A GCP Work Node is read and acted on only in the project its row or launch recorded, and an AWS Work Node
only in the Region its launch recorded (or the one its recorded Availability Zone names). When those disagree
(including two requests of one launch recorded in different projects or Regions), or none was recorded, a
Stop ends `stop_failed` with an unknown state and the VM is left for an operator to check; the configured
project or Region is never assumed.

Each launch records its complete contract with its reservation (owner, route, the recorded target, journal
version, sending process, reservation time and requested machine allocation). A node whose row no longer
matches it is never made available, observed, saved or deleted: a launch in progress fails with its keys kept,
and a Stop ends `stop_failed` with an unknown state. A record of this release that has lost its journal, its
target or its version (or whose recorded times are not times, or whose launch attempt is gone) is damaged
evidence, never treated as one from an earlier release: nothing is decided on it, its key is kept, and once the
launch's window passes it fails with its evidence kept. A VM answers a request only when that request carries the
token the launch derives for its placement and, for a reply's answer, that reply's own insert operation (GCE) or
instance ID (EC2); the bind records the answer it read, and every later step requires it unchanged. Every opened request is counted with it, so a request list
that lost entries (or a refusal that names a VM) is unresolved evidence: the launch is never reported as never
made, the key is kept and a Stop keeps the node. A refusal of this release counts only with its reason and the
time it was answered (journals written by the earlier release keep their own reading, however often they are
rewritten). Every immutable ID a provider's reply reports is kept, even when the reply is not yet verified: a
different VM found later is never made available or deleted until the two are reconciled. That includes the VM a GCE insert's operation names before its wait timed out, and an
absence read later never settles a request whose reply named a VM: it stays unresolved with its key kept. A GCE
reply that contradicts itself (a failed insert naming a VM that exists, or an operation that names one VM and then
another) is marked `conflicting_evidence` on its request: nothing fails over from it, binds it or releases it. Every
ID the insert operation names is recorded as soon as it is seen (a cancelled launcher keeps it), and a failed insert
that names a VM never moves to another zone. Every ID any observation named is
kept on the request (`instance_id`, then `reported_ids`). To reconcile, find and delete every one of those VMs
yourself, whatever name it now has (a renamed VM is still one of them; its delete operation is found by its
immutable ID in the request's project and zone): a later Retry stop records `stopped` only
when GCE's own successful delete operation of each exact ID, dated after the request was sent, is still readable.
It then records the removal (`launch_journal.removal`: never a binding, so nothing can use or delete that VM),
`stop.gone` and the `vm_removed_before_save` gap, and the login key can change once GCE lists no VM for the work
node; one ID without that proof keeps `stop_failed` and the key. GCE operations are read one way everywhere:
any error evidence (a structured entry with or without a code, an HTTP status or message) is a failure, and
anything unreadable or undated decides nothing. An operation only counts as a request's own when it is
dated after that request was sent (for a launch the earlier release recorded, after the work node was created). GCE refusals are classified only by the operation's structured error codes (a confirmed zone
stockout moves to the next zone; a quota code stops placement), never by HTTP status or message wording. A VM is bound, at the first reply or in recovery alike, only when the provider itself ties it to the
request (the ClientToken the EC2 instance reports, or a GCE insert operation that names exactly that VM). Only the
launch's recorded readiness observer can make the node available, and readiness is claimed one way by every
worker (the launcher, discovery and the heartbeat): only while no other observer claimed it, with the launch's one
deadline (five minutes from the successful create, or from the request's send for an interrupted launch;
never restarted by discovery or a takeover), and never once the node left `starting` or a Stop owns it, and background discovery never writes to a
node a Stop owns. A launch whose sender or readiness observer ran in a container
that was replaced is taken over inside its original window: an observer not seen for 30 seconds is replaced, and
a sender is treated as gone only when its container restarted or a replacement backend's startup registration is
saved (never after any amount of time; only a launch recorded by a release before senders were recorded falls back
to its placement and readiness window); past the window the launch fails as unresolved with its keys kept. A VM is made available or released only when exactly one request of its
launch is answered as having made it and every other was refused (a Stop or discovery that finds the VM records
that answer when it binds it). A row that keeps a VM's immutable ID but neither its name nor its launch
attempt keeps its key, and a Stop of it ends `stop_failed` with an unknown state.

## Upgrade and rollback

- Readers ship before writers: version 1 launch journals, nodes with no Stop state and Stops interrupted
  before the upgrade keep working; an interrupted Stop resumes on a fresh prefix. Nothing is rewritten,
  rebuilt or rotated.
- AWS: run the installer's IAM reconciliation (identity tags fixed at launch, no bulk tag deletion), then
  run **Check for Infrastructure Updates** (Infrastructure > Components). It records the compute module's new
  `work_node_subnets` output (a plan that changes only outputs is applied, with no resource changes), which
  publishes every subnet as a placement candidate. Until then the one existing subnet stays the only candidate;
  to roll placement back, deploy the earlier compute output.
- Do not roll back to code older than this release while a node is `starting` with an unresolved request,
  a Stop is running, or File work is owed: older code cannot read the version 2 journal or the Stop state
  and could treat an unresolved launch as settled. Finish or settle those first. A rollback never deletes
  images, discards keys or undoes security checks.

A recorded removal (`launch_journal.removal`) is checked against its launch (every ID one the launch named, its
zone and operation the launch's own); a record that does not agree makes the launch evidence unreadable, and the
node keeps its keys. Once recorded, nothing ever binds, opens access to or deletes a VM it names: if GCE shows one
of those VMs again, Stop ends `stop_failed` with an unknown state and the keys stay until you delete that VM and
Retry stop.

Every launch decision (which VM a launch made, whether it may be used, contacted or deleted, whether it was
removed, whether its keys may be released) is made in one place from the facts the cloud reported, on both clouds.
A bound VM that GCE shows deleted, being deleted, or whose deletion history cannot be read is never made available,
contacted or deleted again. If you delete a VM and a second one later appears for the same launch, delete that one
too: the next Retry stop extends the recorded removal to cover both and then records `stopped`.

Every read the app makes of a launch's VMs (settling a launch, readiness, contact, Stop's checks, confirming a
deletion) first records that a read is open on the launch, keeps everything the cloud reports as it reports it, and
clears the record only once all of it is saved. While a read is open, nothing about that launch is made available,
deleted or released, and login-key replacement waits. A read that finishes without finding anything new only clears its record, which
is not a change to the node: a Stop requested while another check of the same VM was finishing goes ahead instead of
answering "already stopping" or ending with an unknown state. A Stop that continues an interrupted deletion
confirmation and proves the VM gone records `stopped` on that proof, even when one of its checks could not list the
VMs: each later check continues from the last. A check that starts just after another one finished, including a Stop
of a launch whose VM discovery just finished, reads the VM normally; a check still running elsewhere, a replaced
record or another VM still stops it.

A node's liveness report and the login policy it applied are recorded only while it is still that Organization's
running (or Stop-kept) work node with the same VM, and a report round records its result only while no later round has
replaced it: a slow, older report or heartbeat never overwrites a newer report's or heartbeat's policy (for example
`failed_closed` with `applied`), and a heartbeat that arrives while a Stop is finishing records nothing once the node is `stopped`. If the database stops accepting writes in the middle of a
read, the record stays: the launch keeps its keys and Stop ends `stop_failed` with an unknown state, even if every VM
you can see is gone, because the app cannot know what that read saw. When the evidence itself cannot be saved, the
app writes what it saw into that record instead, so whoever continues saves it first. The record names the process that
made the read. While that process is still running, nothing clears it, however long it takes. It ends when the backend
container restarts, or when a replacement backend container starts and its startup registration is saved: each backend
records itself as the installation's backend (`work_node_backend_runner` in the platform configuration), which hands
over every read the container it replaced left open. Until a replacement's registration is saved, a read held by
another container is treated as still running. The next Stop or check of that node then reads the same VMs again in
full, together with a list of every VM labelled for that work node in the project or Region the launch recorded (never
the configured one), and decides once on everything that one read found, including its verification, whether or not
the node was already bound to its VM. A VM the list shows being terminated is recorded as being deleted. Each listed VM is
kept as its page arrives; a VM found only there is kept attributed to no request, with its zone and name
(`launch_journal.listed`), and keeps the node unresolved until a read of exactly that VM where it was listed proves it
deleted (for example after an operator deletes it in the cloud console, the next Stop confirms it and releases). A VM
the list shows existing is never treated as deleted, whatever the other reads said. The list must be read in full and
must include every VM the other reads found; a page that cannot be read, a listed VM without an immutable ID, or a list
missing a VM that exists leaves the record for the next continuation. All of it runs within the one settlement time
limit, and the record is cleared only once all of it finishes and the evidence decides the launch: while the reads still
disagree (for example the VM reads deleted but the list still shows it), every Retry Stop lists the VMs again. A listed
VM whose zone was never recorded (an earlier release's record, or a list that omitted it) also makes the next Stop list
the VMs, which is where its zone is learned. A request an earlier release recorded without a send time is dated by the
node's creation on every path, bound or not. A read interrupted while it was waiting for the cloud's
reply to a launch request is continued once that request has the VM's ID or the cloud's operation reference recorded
(in the node's record, or in the read's own record when the database writes failed);
with neither recorded, the reply cannot be read again, so the node stays unresolved with its keys kept and needs the
escalation below. A read interrupted
before it asked the cloud anything clears its own record. If a node stays `stop_failed` with an unknown state after
the backend has restarted, escalate to bioAF support with the node ID; never edit the node's record, its launch journal
or the platform configuration. The first reply to a launch is kept the same way: if saving it fails, the VM it named is
still recorded. Login-key replacement and Stop apply the same rule to a node
whose launch named more than one VM: the key is kept until every one of them is proven deleted.
