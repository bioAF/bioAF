# cellxgene viewers: lifecycle, inventory, teardown and recovery (GCP and AWS)

A cellxgene publication runs one viewer per attempt in the cluster's `bioaf-cellxgene` namespace: a
Deployment (whose Pod downloads the dataset and serves it) and a `LoadBalancer` Service named
`cellxgene-<publication id>`. GCP and AWS installations follow the same rules. This page covers what
bioAF records, how it reaches each state, how an operator inventories and removes viewers, what a
compute teardown does, and upgrade and rollback.

**Exposure.** The viewer's address (`http://<load balancer>:5005`) is reachable by anyone who can
reach the load balancer. Application permissions protect the publication API, not that address.
This release does not change the viewer's listener, port or link behavior and adds no new public
access. Withdraw a publication (Unpublish) when it should no longer be reachable.

## What bioAF records

Every publish attempt has a private record (`cellxgene_viewer_workloads`, never returned by the API),
committed before anything is created:

| Field | Meaning |
| --- | --- |
| `publication_id`, `organization_id`, `attempt` | Which publication and attempt; the attempt is also a label on its resources |
| `cluster_instance` | A fingerprint of the cluster endpoint and CA the backend used; a replacement cluster never matches |
| `namespace`, `deployment_name`, `service_name`, `deployment_uid`, `service_uid` | The exact resources and the UIDs the cluster returned |
| `dataset_version` | The File object's version at publish |
| `startup_deadline`, `address_deadline` | 5 minutes to become ready, then up to 3 more for an address |
| `state` | `creating`, `observing`, `serving`, `releasing`, `released`, `retained` |
| `cleanup_cause` | `unpublish`, `failed_launch`, `dataset_replaced`, `superseded`, or empty |
| `observation` | The latest read: phase, failure (`scheduling`, `image_pull`, `init_download`, `application`), release results, teardown progress |
| `publication_deleted_at` | Set when the File, and with it the publication row, was deleted |

The record has no foreign key to the publication on purpose: it outlives the publication row.

## How a publication moves

The scheduled `cellxgene-lifecycle` job (every 30 seconds, any backend process) replaces the former
in-process poll. All state is in the record, so a restart resumes where it was; deadlines are never
reset.

- Ready with an address: the publication becomes `published` with its `access_url`.
- Ready without an address after the address deadline: `published` with no URL (as before).
- Not ready by the startup deadline: `failed`, and its resources are released.
- Publishing needs the dataset object's version: without it nothing is created and the publication
  is `failed`. The viewer downloads exactly that version (a Cloud Storage generation through the
  checksummed JSON API, an S3 version ID, or an S3 ETag that must still match), so the bytes served are
  the ones selected.
- The File's object must still be readable at its recorded version before the publication is
  `published`; a changed object fails and releases it, an unreadable one waits within the deadline.
- Readiness counts only a Ready Pod owned by a ReplicaSet this Deployment owns, behind a Service that
  selects exactly this viewer.
- A read that cannot finish is not a failure; the deadline still bounds it.
- Publication transitions are guarded by organization and expected status, so a late readiness
  result never revives an unpublished, failed or deleted publication. A failed transition is never a
  reason to delete: only Unpublish or a failed launch requests release, and a failed-launch cleanup is
  recorded only when its own guarded transition (`publishing` to `failed`) applies, or the publication
  already reads `failed`. When it does not apply, the publication's current state decides: a published
  one is left serving, an unpublishing one is released as an Unpublish, a deleted one is `retained`.
- Recording a viewer's identity commits (releasing the pass's hold on the record); the pass then
  re-reads the record under its lock and acts only if it is still in the state it decided from. A File
  deletion that retained the viewer meanwhile is never overwritten by the delayed observation. A deploy reply that arrives
  after another worker moved the attempt on (published it, or retained it after a File deletion) never
  overrides that state.

A viewer being created holds its attempt record until the create returns; an Unpublish, a File
deletion or the scheduled pass that arrives meanwhile waits for it and then acts on what was created,
so an Unpublish never reports `unpublished` while a Deployment or load balancer it raced survives.
The create also share-locks the publication's File and checks it again (File deletion locks the File
first): a File deleted after the first check is never served (the attempt is `released`,
`observation.refused: file deleted while publishing`, the publication `failed`), even when another File
keeps the stored object readable. Publishing needs the cluster the viewer is created on: when the
publish-time cluster lookup fails, nothing is created (the attempt is `released`,
`observation.refused: cluster unverified`, the publication `failed`). Every later observation and release
is verified against that recorded cluster; an attempt without one is never reported absent or released.

Before the create starts, the attempt records `observation.late_create_until` (one hour ahead), committed
with the record. It is cleared once every create has returned. While it is open (a create whose reply was
lost, or a worker that died during the create), absence is not final: the attempt stays `releasing`, a late
Deployment or Service is released under the attempt's labels when it appears, nothing is created again, and
only after the window does a confirmed absence close the attempt. A failed publish therefore stays
`releasing` for up to an hour.

A create that fails after something was created (the Service after the Deployment, or the Deployment after
the key Secret) reports what exists: the provider raises `ViewerLaunchIncomplete` (the notebook launch's
`LaunchIncomplete` contract) carrying exactly the UIDs the API server returned, and the attempt records them
before anything else acts. Its cleanup then releases the Deployment and key Secret under those identities; a
replacement under the same labels is never adopted or deleted. Only the creates that did not answer stay
covered by the creation window.

In key credential mode (GCP), each attempt mounts its own immutable key Secret
(`cellxgene-<publication id>-key-<attempt>`), created from the stored key current at its creation, owned by
its Deployment and released with it. A key rotation reaches only viewers created after it; a running viewer
keeps the key it started with. The Secret is staged, adopted, attached and deleted only when it carries
`bioaf.io/managed=true` and the attempt's labels. Its identity (UID) is the one staging created (or adopted
after a lost create reply), never looked up separately: it is recorded with the attempt (`key_secret_uid`), the
Deployment's owner reference is attached only to that object (the patch carries its UID and resource version),
and the release deletes exactly it. A Secret that replaced it never receives the owner reference and is never
deleted. Without a recorded UID (discovery only), the Secret must be owned by nothing but the attempt's
recorded Deployment. Viewers created before this release still mount the former shared `gcp-sa-key` Secret, which is
no longer written.

Unpublish records the cleanup first, then deletes both resources. The publication reads `unpublished`
once both deletes are accepted, and `failed` if a delete could not be attempted or was refused (the
API still answers `{"status": "unpublished"}`, as before). Either way the record stays `releasing`
until the Deployment, its Pods and the Service are confirmed gone, and the job retries it. A publication
that read `failed` keeps that status (as before); the completed cleanup shows on its record (`released`).
After 50 attempts it becomes `retained` for an operator.

Each viewer resource (Deployment, Service, key Secret) is deleted only under the UID recorded for it on the
viewer record (`deployment_uid`, `service_uid`, `key_secret_uid`). The provider's release enforces this itself,
whatever its caller passes: an object that carries the viewer's labels but whose UID was never recorded is
`unrecorded` and never deleted, and the provider's compatibility `teardown` reports `stopped` only once every
resource is confirmed gone.

Objects are identified by their labels (discovery) only while that is still possible, per resource: for an
attempt, a resource whose UID is not recorded, inside its creation window (a lost create reply, a worker that
stopped during the create); for a viewer from before attempts, every resource until it is first bound to its
cluster, and afterwards only the resources its binding could not read (`observation.discovery_pending`).
Unpublish, the scheduled pass and a compute teardown share one discovery: the cluster is read, then the decision
is made under the record's row lock on the clock as it is then (a window that closed while the cluster was read
admits nothing). If another worker bound the legacy viewer, closed the creation window or released the record
meanwhile, the read is stale and nothing new is recorded; otherwise each UID found is recorded only where none
is recorded yet. A read that fails records nothing and never holds back the release of what is already recorded.
Every release then acts on the identity stored, so a slower worker never adopts or deletes an object that
appeared later.

A compute teardown passes the Service it listed as the observation discovery must agree with. If the read finds
another object carrying the viewer's identity under that name (a replacement between the inventory and the
read), the observation is rejected: nothing is recorded, the column is marked as a conflict
(`observation.identity_conflicts`, never discovered again), the teardown refuses, and neither a later teardown
nor an Unpublish deletes the replacement. The listed Service's UID is committed to the record before the read
(`observation.observed_uids`). Each teardown pass reads its inventory once and records every listed Service this
way in the same transaction, holding the exclusive viewer inventory lock from before the read until the record
commits. Unpublish, File deletion, the scheduled pass and a teardown's verification hold that lock shared, then
their publication locks, first in their transactions, so none discovers while an inventory is read or before it is
recorded, and a teardown inventory never waits on a publication lock. One lock order applies everywhere: the
creation lock, the inventory lock, publication locks (ascending), viewer record rows, publication rows. A later read
that fails or answers for another cluster refuses and records nothing, and loses nothing already recorded. A read
that times out, or finds a Service gone, still leaves the whole inventory: every later
discovery (a retried teardown, Unpublish, the scheduled pass) may record only that UID for the Service, and an
object with any other UID under the name becomes a conflict, never the viewer's.

Each resource is decided on its own, and each keeps its own obligation:

- A resource that could not be read is not recorded (and the creation window stays open), while the others
  are recorded and released. An unreadable key Secret never holds back the Service and Deployment.
- A resource that is not the viewer's (another organization's Deployment, a replacement) is a permanent
  conflict: it is kept, and the Pods under its name are not awaited.
- A resource is owed while it can still be released (a read or delete that failed, a deletion not confirmed
  yet) or while it may still be identified (absent, or present without a recorded UID, while discovery is
  open for it: a late create, a Service discovery could not read). The record stays `releasing` while anything
  is owed, whatever conflict another resource has, so a late or unrecorded public Service beside a foreign
  Deployment is still identified and released. Only once nothing is owed and permanent conflicts remain is it
  left `retained` for an operator.

When the Deployment and Service are both recorded and every read finished, every create has landed and the
creation window closes. A read that cannot finish deletes nothing and is retried.

Every adoption, observation and delete applies one ownership rule: managed and publication labels, the
attempt label (an attempt's own; none at all for a viewer from before attempts), an organization label naming
the recorded organization when present, and the recorded UID. Deletes carry
the live UID as a precondition; a Service must also select exactly this viewer's Pods, checked on the exact
object deleted. A namesake is never deleted (`retained`, operator review).

Viewers from releases before attempt records (legacy) have no recorded cluster. Unpublish (and the
scheduled pass) first verifies such a viewer on the current cluster with the teardown's legacy rule: its
`cellxgene-<publication id>` Service with the managed and publication labels, a selector for its own
viewer, and its publication (in the same organization) vouching for it; or, with no Service left, its own
Deployment under those labels (with no attempt label, and an organization label only if it names the
publication's organization). The cluster and the UIDs found are recorded, then the viewer is released; a
resource that could not be read (an unreadable Deployment) stays `discovery_pending` and never holds back the
Service, which is released on its own; the pending resource is identified and released once it can be read.
From then on an object under its names without the recorded UIDs (a replacement) is never deleted. Ambiguous ownership (another organization label, a recorded attempt beside an unlabelled Service,
a recorded UID that differs) or nothing found on the current cluster leaves the record `retained` for an
operator (see removal below), and the publication reads `failed`.

## Deleting a File that has a viewer

Deleting a File removes its publication rows but **does not stop its viewer**, which keeps serving
its copy of the dataset at the same address. Unpublish first if it should stop. The viewer's record
is kept, marked `publication_deleted_at`, and a serving or starting one becomes `retained`: bioAF
never cleans it up automatically and it cannot be republished. An Unpublish already in progress still
completes.

A publication from before attempt records gets one legacy record, whichever operation reaches it first
(Unpublish, File deletion or a compute teardown): each first takes the publication's lock (a PostgreSQL
transaction advisory lock per publication) before it decides anything, then one idempotent creation works on the
winning record, and every lock after that follows the one order (viewer records, then publications). Concurrent
operations never fail on a duplicate and never deadlock.

## Inventory and removal (operator)

List what bioAF recorded:

```sql
SELECT id, organization_id, publication_id, attempt, state, cleanup_cause, publication_deleted_at,
       deployment_name, service_name, deployment_uid, service_uid, cluster_instance, updated_at
FROM cellxgene_viewer_workloads
WHERE state <> 'released'
ORDER BY updated_at;
```

List what the cluster has (`kubectl` configured for the installation's cluster):

```sh
kubectl -n bioaf-cellxgene get deploy,svc,pods -l bioaf.io/managed=true \
  -L bioaf.io/publication,bioaf.io/attempt,bioaf.io/organization
```

To remove one viewer, confirm its labels and UIDs match the record (`kubectl get svc <name> -o
jsonpath='{.metadata.uid}'`), then delete the Service and the Deployment by name. Never infer
ownership from a name alone, and never delete a Service that does not carry `bioaf.io/managed=true`
and the expected `bioaf.io/publication`. Deleting the Service lets the cloud controller remove its load
balancer: check afterwards that the Service is gone (`NotFound`) and, on AWS, that no classic ELB or
security group tagged `kubernetes.io/service-name=bioaf-cellxgene/<name>` remains; on GCP, that no
forwarding rule for it remains. Then set the record's `state` to `released`.

A record whose `observation.identity_conflicts` names a column saw two different objects carrying the viewer's
identity under one name (a replacement between a teardown's inventory and its read): bioAF never discovers that
column again. Decide which object is the viewer's before removing anything.

## Compute teardown

An accepted compute teardown already terminates every workload. On AWS, a viewer's Service owns a
classic ELB and a security group that only the in-cluster controller removes; destroying EKS first
left both behind and blocked VPC deletion. Now, after the destroy plan is captured and its state
verified, and only when that plan deletes the EKS cluster, bioAF:

1. checks the plan destroys this installation's recorded cluster (`gke_cluster_name`);
2. closes viewer creation: it waits for any publish that is creating a viewer, then new publishes
   fail (`cellxgene_viewer_creation_closed`), until the destroy ends however it ends; it then refuses
   (nothing destroyed) while any attempt on the cluster to be destroyed has an open
   `late_create_until` (a create whose outcome is unknown may still produce a load balancer): retry once
   the window has passed;
3. lists every `bioaf.io/managed` `LoadBalancer` Service in `bioaf-cellxgene`;
4. refuses (nothing destroyed) if any cannot be verified: no publication label, a selector other than
   its own viewer, a recorded attempt whose record lacks its cluster instance or Service UID (a create
   whose reply was lost), on another cluster instance (or when the current instance cannot be read)
   or with another UID, or (for a Service from before attempt records) no publication or record
   vouching for it, a recorded attempt for its publication (a Service without an attempt label is then
   unproven), a legacy record holding another UID or cluster instance, or a Service name other than
   `cellxgene-<publication id>`. A legacy Service needs a readable current cluster instance and goes through
   the same discovery as Unpublish: a viewer without a legacy record gets one (attempt `legacy`, state
   `retained`), and its cluster and UIDs are recorded once, before anything is deleted. A legacy record
   that is already bound (by an earlier Unpublish or teardown) never adopts a Service: one whose UID is not
   the recorded `service_uid` (including a record that recorded none) is refused, and the delete carries the
   recorded instance;
5. deletes each verified Service under its UID and resource version, verifying the complete identity
   (labels, UID, selector) on the exact object deleted (Deployments and publication status are left to
   the cluster's destruction), and records the progress on its record, and
6. re-reads the listing until it is empty, for up to 10 minutes.

If a Service cannot be verified or is still present at the deadline, the teardown fails before
Terraform starts: no Terraform launch is recorded, no orphaned cluster is logged, and the teardown can
be retried after resolving the named Service (see removal above). A retry whose plan no longer
destroys the cluster skips this step; a cluster that is already gone cannot prove the load balancers
were removed, so check the cloud for remnants from earlier teardowns (ELBs and security groups tagged
with the cluster name). GCP's destroy sequence is unchanged.

## Permissions

**AWS: one new permission, before upgrading.** The viewer downloads an exact object version, which
needs `s3:GetObjectVersion`. The installer-owned `bioaf-role-s3-readonly` policy now grants it beside
`s3:GetObject`. On an existing AWS installation, run the installer's IAM reconciliation
(`installer/aws_iam.sh`, see [AWS permissions reconciliation](aws-permissions-reconcile.md)) before
deploying this release; until then a publication on a versioned bucket fails to start (its download
is refused) and is released, nothing is exposed. GCP needs nothing new (generation reads are covered
by the existing object read).

Kubernetes: none new. The backend's cluster identity already creates and deletes Services and
Deployments in `bioaf-cellxgene`, and reads ReplicaSets and Pods there. Viewer Pods no longer mount a
Kubernetes API token, and new installations no longer grant the `bioaf-cellxgene-runner` account the
`edit` role; on upgrade, bioAF removes exactly the `bioaf-cellxgene-runner-binding` RoleBinding it
created (managed label, `ClusterRole/edit`, the runner as its only subject) and leaves any other
binding in place. On EKS, a viewer starts only after its runner account is confirmed bound to the
configured IRSA role.

If an interrupted process ever leaves `cellxgene_viewer_creation_closed` set to `true` in platform
configuration with no teardown running, set it to `false` to allow publishing again.

## Upgrade and rollback

Rollout: deploy the release and run migrations (`162` adds the record table, `163` the key Secret's UID).
Publications from
earlier releases keep running; nothing is backfilled. The first Unpublish or teardown of such a
publication creates its record and verifies the viewer on the current cluster before releasing it (see
the legacy rule above); one that cannot be verified is left `retained` for an operator.

Rolling back `163` only drops the key Secret UID column (an earlier build of this release did not record
it). Rollback below `162` is refused while any viewer record is not `released`, because an earlier release
would lose the only reference to a live listener. Unpublish (or remove, as above) the viewers and
mark their records released first. Rolling back the application never recreates a listener and never
reopens access that was removed.
