# Release Notes

> Starting with the first release after v0.15.1, bioAF uses CalVer instead of
> SemVer. Version tags are `vYYYY.MM.N` (year, month, monthly increment), for
> example `v2026.5.0` for the first release in May 2026, `v2026.5.1` for the
> second, and so on. The format is three numeric segments by design: every
> deployed client (including pre-cutover `0.x` releases) accepts it as a
> valid install target, so the in-app Update button continues to surface and
> install the latest release across the cutover with no user action. The
> release date is recoverable from the GitHub release timestamp and the
> changelog section. Sections below v0.15.1 remain in their original SemVer
> format.

## v2026.12.36

### Upgrading

- **AWS installations: run the installer's IAM reconciliation, then Check for Infrastructure Updates.**
  The reconciliation fixes a Work Node's identity tags at launch (no later change or removal, and no bulk tag
  deletion) and lets only the Work Node role read object versions. The update check then records the compute
  module's new `work_node_subnets` output, which makes every deployed subnet a Work Node placement candidate.
  Until it runs, the one existing subnet stays the only candidate.
- **Work Node versions built before this release launch only after their image is verified:** the stored name
  must resolve to exactly one private image owned by this installation. Otherwise the launch is refused, and
  rebuilding the version fixes it. Nothing is rebuilt or rewritten automatically.
- **Do not roll back while a Work Node is starting with an unanswered request, a Stop is running, or output
  registration is still owed.** Older code cannot read the new launch and Stop records. Finish or settle those
  first ([Work Nodes: failures, recovery and charges](docs/operations/work-nodes.md#upgrade-and-rollback)).

### Work Node images

- Give every Work Node build its own image and build archive. A retry or rebuild never replaces, deregisters
  or deletes an earlier image, so earlier ready builds and running nodes keep theirs. Earlier images keep
  accruing storage charges until an operator retires them ([Work Node images](docs/operations/work-node-images.md)).
- Mark a version ready only when its build produced exactly one private image owned by this installation, and
  boot that exact image by ID. A launch never picks the newest image that shares a name.
- Build the template's conda environment under `/opt/conda/envs`, readable by every node user and writable by
  none. It was being built in the build user's home, so nodes had only the base install. Its packages install
  as a temporary account with no sudo (package scripts never run as root), which is removed after the build.

### Machines and placement

- Offer and launch exactly the machine a choice advertises, listed at the size its provider launches (memory
  in GiB on AWS). On AWS the 16-CPU V100 choice would launch an 8-vCPU `p3.2xlarge`, so it is shown as
  unavailable instead of being shrunk. Each node records the native machine it was requested as (`allocation`
  in the API).
- Try another zone only when the cloud confirms the previous one had no capacity. On AWS this now uses every
  deployed zone; on GCP only the zones the region actually has are tried, or only the configured zone when the
  region cannot be read. The region is read before the launch locks anything.
- Refuse a launch before anything is created when its image cannot run on the chosen machine, when an input
  File's stored copy changed since registration, or when the AWS startup script cannot fit (it is now sent
  compressed, so many inputs fit).

### Launch and recovery

- Keep one record of every provider request a launch makes. A lost reply, a restart or an application outage
  is reconciled from the provider's own answer to that request. A VM is made available, contacted or deleted
  only when it is provably the one the launch made. An unanswered request is never retried elsewhere.
- Show a new node as awaiting its first report until the node actually reports.
- Keep a node's SSH key until every VM its launch may have made is proven gone. Replacing the key while a node
  may still need it is refused.

### SSH access

- Publish each AWS node's host key fingerprint in a tag fixed at launch, and require instance metadata session
  tokens. An operator can verify a node's SSH host with bioAF, or bioAF and its database, down
  ([runbook](docs/operations/work-node-host-verification.md)).

### Stopping a Work Node

- Save `/outputs` file by file before deleting the VM. Every regular file must be stored with the same size and
  contents; links are never followed. Large saves continue from their checked progress on the next attempt,
  and the outputs are checked once more just before deletion.
- Release a VM only on proof that this exact VM is gone: on EC2, the instance itself reported terminated with its
  recorded identity (a subnet or VPC it no longer reports is accepted, a different one is not); an EC2 "not
  found" is never treated as proof.
- Register outputs from what was proven saved, as the exact versions saved. Registration and moves that fail
  stay owed and are retried in the background instead of being dropped.

### Files

- Download and show a registered File only as the version it was registered with. A stored copy replaced since
  registration is refused (409) instead of serving other bytes, and the Files page now says "This file could
  not be downloaded." instead of doing nothing.

### Infrastructure updates

- Check for Infrastructure Updates now applies a module whose plan changes only Terraform outputs (no resource
  changes) and records those outputs. Before, a release that only added an output was reported up to date and
  the app never learned the value. An update is finished only once every module's outputs are read back and
  recorded; if that fails, or a module's plan changes during the update, the update fails, nothing is marked up
  to date, and the next check tries again.

## v2026.12.35

### Upgrading

- **Run the notebook identity step once after upgrading** (`python -m app.cli.bind_notebook_identity`, then
  again with `--confirm-cluster-not-replaced`). Sessions started before this release are not stopped, cleaned
  up or opened (browser access and terminal instructions are refused) until it records their identity.
- **AWS installations: run the installer's IAM reconciliation before upgrading.** It adds
  `s3:GetObjectVersion` to the viewer's read-only policy, so each viewer downloads the exact published
  dataset version.

### Notebook Sessions

- Save a session's work through one checked path on Stop, both idle stops and manual sync. Idle stops now save
  `/outputs` and scripts and register them. Every copy and the output listing are checked, and a save that
  cannot be confirmed keeps the session's Pod for a retry instead of looking saved.
- Record whether a session's home was restored when it started. When that was not confirmed, save the home
  beside the user's home (`sessions/<id>/home-unverified/`) instead of over it.
- Register outputs that share a file name in different folders, and remove each working copy only after its
  results-bucket copy is recorded.
- Act on a session only through the cluster, Pod, Service and Secrets recorded for it. A replacement cluster
  that reuses the old name, or an object that later takes a session's name, is never touched. No command
  (save, output listing, manual sync) runs in a Pod unless it is the session's recorded Pod.
- Show a session as stopped as soon as Stop (or an idle stop) is accepted; its save and release follow and
  are finished by the periodic cleanup if the server restarts meanwhile. A second Stop adds nothing.
- Keep a session's Pod when its launch fails after the Pod was created, and record what a launch created
  even when a later step fails, so cleanup saves any owed work and then removes exactly those objects.
- Record a session's home destination when it is reserved, and link its input files only once its launch
  (or its later recovery) confirms the Pod. A launch answer that does not match the session, including one
  that arrives late or while another worker is changing the session, links nothing and is kept for an
  operator.
- Run one save or cleanup of a session at a time. After a crash, cleanup waits for the dead worker's claim to
  expire (45 minutes) before it releases the Pod. A session left for an operator stays as it is.
- Skip a manual sync (reported as not attempted) until bioAF has confirmed the session's Pod, and once the
  session is stopping or its cluster changed.
- Refuse terminal instructions and browser access for a Pod whose Organization, owner or state no longer
  matches the session, checked on every request.
- Count only saves that actually ran and failed. While bioAF cannot reach or confirm the session's cluster no
  attempt is used, and the count is kept through every later stop, failure or deferral.
- On EKS, start a session only after its runner role is confirmed; no Google key is read there.

### Headless notebook runs

- Commit a validation reproduction run before its Pod is created, save its results under its own session,
  never touch the user's interactive home, and release its Pod on every ending, including an idle stop and
  recovery after a crash.
- Keep a run's completed or stopped result when a delayed launch error or a slower worker arrives
  afterwards, and never save a run twice.
- Never add a failed run's files to the File list; they stay recorded on the run.
- Save and remove a run's Pod when its launch answers only after the run was settled, waiting for the
  notebook to start first. A run whose state cannot be read is waited on, and left for an operator (its save
  still owed) if that lasts past the run deadline.
- Stop retrying a run's save after five real failures, whatever happened between them.
- Report and audit a run's stored state when its launch answer is ignored, so a validation study falls back
  to Level 2 at once when the run had already failed.
- Remove a run's copy of the Google key when its launch fails before its Pod exists.

### cellxgene

- Track each publication's viewer through a scheduled, restart-safe lifecycle with the same startup time
  limits, and keep a viewer recorded for operators when its File is deleted.
- Publish a viewer only when bioAF can confirm the cluster it is created on, and publish its address only
  from the Service bioAF verified for it.
- Remove a viewer's Deployment, Service and key Secret only under the identity recorded for each one, and
  keep removing the viewer's own resources when another object under its name belongs to something else.
- Unpublish a viewer published before this release once bioAF confirms it is that publication's viewer; one
  whose ownership is unclear is left for an operator.
- On AWS, remove viewer load balancers before a compute teardown destroys the cluster, so their ELBs and
  security groups no longer block VPC deletion. The teardown never removes a viewer Service that replaced
  the one it listed, and Unpublish, File deletion and teardown never fail or deadlock when they meet.
- Give each notebook session and viewer its own copy of the stored Google key, taken when it starts and
  removed with it, staged only when the deployment uses key credentials on a confirmed cluster.
- Reconnect to the cluster when its AWS region or Google credentials change, and use a changed notebook
  runner setting on the next launch.

### Security

- Never save or restore the Git SSH credentials written into an RStudio home, and never follow a symbolic
  link out of a notebook home or outputs folder when saving.

## v2026.12.34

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

## v2026.12.33

### Pipelines

- Custom Pipelines on AWS installations now save their outputs: conda pipeline Environment images
  carry the AWS CLI on S3 installations (the Google Cloud CLI on GCS, as before). Environment
  Versions built before this release on AWS must be rebuilt.
- A Custom Pipeline's outputs are saved even when its entrypoint uses `exec` or sets its own EXIT
  trap; before, such a run could report success with nothing saved.
- Symlinks in `/outputs` are skipped on AWS as they are on GCP.
- Cancelling a Custom Pipeline run lets the program's own shutdown handling run before outputs are saved.
- On EKS, pipeline Jobs run only as the configured IRSA runner role and never receive a Google
  service account key; a launch whose runner binding cannot be confirmed is refused.

### Environments

- New Environment images are named with their Organization and Environment IDs and tagged with
  their build attempt, so no build can overwrite another's image. Existing versions keep their image.
- Each build reads its own source archive, and a version builds one attempt at a time; a late result
  for an earlier attempt no longer marks a version ready.
- A build that fails to start shows a plain message; the cloud provider's error is in the server log.
- Deleting an Environment or Environment Version that pipelines or sessions still ran in (including
  deleted pipelines) is refused with a clear message instead of failing with a server error.

## v2026.12.32

### Infrastructure

- On AWS, the cluster quota check on Configure now reads the account's applied
  Service Quotas limits, current usage and what the pipeline node group already
  holds, and reports the same verdicts as on GCP, including refusing a pool
  that could not build a single node. Each quota is judged on its own
  evidence: a quota that cannot be measured completely (a refused or throttled
  read, a stale metric, resources that disagree between reads, a node group
  that is changing) is shown as not verified instead of as free, and the other
  quotas can still refuse the change.
- Existing AWS installations keep the "not verified" result until an operator
  reconciles the app policy (`./install-aws.sh --reconcile-permissions`),
  which adds two read-only permissions. Fresh installs get them from the
  installer.
- On AWS, the backend logs one warning per quota that could not be checked,
  naming the AWS operation that failed and the next step.
- On AWS, a denied cluster read is reported on the Cluster Status card as a
  permission problem, as on GCP, and the cost estimate keeps today's compute
  figures instead of reading unavailable AWS prices as zero.

## v2026.12.31

### Infrastructure

- Apply the pipeline and interactive pool settings on AWS installations. Until now the Components page
  saved them but the AWS compute stack ignored them. The form now shows EC2 instance types, EBS `gp3`/`gp2`
  node disks in GiB and what the cluster actually runs. An upgrade changes nothing by itself: a setting
  changes only once an **Apply and redeploy** includes it.
- Change the AWS pipeline node disk. The first disk change on an existing installation replaces the
  pipeline node group (the confirmation says so), keeps the current disk type unless a new one is chosen,
  and keeps the root volume's encryption. Later disk changes replace the group's nodes. New AWS
  installations start with 100 GiB `gp3`.
- Describe each AWS change's effect in the redeploy confirmation: a machine, Spot or disk change replaces
  nodes, and lowering a node limit can remove running nodes. GCP's choices and confirmations are unchanged.
- Size notebook tiers and Nextflow task limits from the pool's real EC2 shape on AWS, instead of the GCE
  defaults.
- Existing AWS installations: reconcile the app policy (it gains `Ec2LaunchViaOwnedTemplate`) before the
  first pipeline disk change; EKS refuses the new launch template without it.
- See `docs/operations/cluster-configuration.md` for the AWS upgrade behavior, permissions and rollback
  limits.

## v2026.12.30

### AWS installations

- AWS installations stay on AWS on every restart, even when instance metadata is unavailable. The backend now reads
  the stored cloud before anything talks to a cloud service; previously the direct log sink could pick Google Cloud
  on an AWS installation.
- The backend authenticates as the EC2 instance profile through refreshing credentials, so each credential rotation
  is picked up without a restart. It uses IMDSv2 only, and getting credentials is time-limited.
- AWS credential validation now reports a fixed cause and next step (credentials unavailable, rejected or expired,
  permission denied, timed out, unreachable) instead of the raw AWS error text, and no longer blocks the server
  while it waits for AWS.
- Google Sheets import, Cloud Build, GKE, BigQuery billing and Google Cloud validation always use Google
  credentials. On an AWS installation, Google Sheets now answers exactly as it does on Google Cloud.
- `./bioaf setup --prefill` records the installation's cloud, AWS account and region in `docker/.env` before the
  first startup. These settings are optional, and existing installations need no change. See
  [Cloud identity and credentials](docs/operations/cloud-identity-and-credentials.md).

## v2026.12.29

### Internal

- 187 more backend test files now run on the shared migration-built schemas (reset or rolled back after each test) instead of building a fresh schema per test. They were checked in parallel, shuffled, serial and two concurrent runs. Every database test file must now have a recorded route decision.
- The upgrade tests no longer spend about 90 seconds per case working out each release's migration head from Git. That lookup now runs once per migration tree and once per test process. Schema-upgrade cases are cloned from one prior-release template database per worker.
- Weak tests were replaced with stronger ones, and every removal was checked against a planted fault:
  - Migration seed tests read the migrated database instead of inserting the seeds themselves.
  - Google Sheets errors are classified directly, then checked once per route.
  - Paging is proven on populated, ordered results.
  - Failed-read handling is proven on mounted pages instead of by source regexes.
  - The primary/danger button ratchet is enforced per file by a lint rule.
  - Finished refactor checkpoints were retired.
- Repeated tooling work runs once per process: the repository test inventory, the BAL layering scans, the typed-module mypy probes (one run per module) and the OpenAPI export cases.
- Local runs no longer hang a worker, or open a macOS crash dialog, when a workstation's disk is below the backup and restore free-space floor.

## v2026.12.28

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

## v2026.12.27

### Security

- Every release now runs the full post-quantum transport fixture matrix against the backend image it just published
  and records the result in a **Transport fixture verification** block in its release notes (pending, passed or
  unverified, with the published digests); an unverified release opens one tracking issue that closes when the same
  release later passes. A release is marked passed only when its verification job succeeded in that run and attempt
  for the exact published backend digest. This is fixture verification of the published images, not live acceptance.
- Pull requests run the Docker transport fixtures in two shards only when they change a transport input, including
  any API, service or SDK code (or carry `ci:full`), and the backend image build now checks that the image keeps
  hybrid SSH key exchange.
- New operator documentation: [Transport acceptance](docs/operations/crypto-acceptance.md) states exactly what bioAF's
  post-quantum transport protects and how to run the targeted S1-S7 acceptance cases; the
  [cryptography inventory](docs/operations/crypto-inventory.md) now records every path's coverage state, owner and
  next action; [follow-on work](docs/operations/crypto-followups.md) orders the remaining transport, key-wrapping and
  signature items.
- The Work Node SSH probe's output now records when it was generated, so acceptance evaluation can place it in its
  run.

## v2026.12.26

### Security

- Verify the mail server's certificate and host name before bioAF sends SMTP credentials, for STARTTLS and
  SSL/TLS, at every send path (notifications, email channels and the admin test email). A STARTTLS server that
  does not offer STARTTLS is refused instead of falling back to plaintext; the test email explains either refusal.
- Always verify the Kubernetes API server when reading a Service's load-balancer address for notebook sessions and
  cellxgene publications. A missing cluster CA now falls back to the system trust store, never to no verification.

### Operations

- Add passive observation of a running service's own TLS connections to `scripts/security/crypto_diagnostics.py`
  (`--observe-container`, `--observe-peer`), reporting the key-exchange group each connection negotiated without
  keeping packets or payloads.
- Add `python -m app.cli.cluster_transport_probe` to check the backend's Kubernetes REST and exec transports and the
  notebook gateway's pod-proxy transports, and `scripts/security/browser_tls_observer.py` to record what Chrome
  negotiates for direct uploads and downloads to Cloud Storage and S3.
- Add `scripts/security/go_buildinfo.py` to report the Go release and default key exchange of Terraform, its
  providers and Packer.

## v2026.12.25

### Dependencies

- Bump the frontend-runtime group across 1 directory with 2 updates (frontend).

## v2026.12.24

### Dependencies

- Bump the backend-routine group across 1 directory with 18 updates (backend).

## v2026.12.23

### Dependencies

- Update the frontend container to Node 24.24.0 LTS on Alpine 3.24, with the image inventory kept in sync.

## v2026.12.22

### Dependencies

- Bump jupyter/scipy-notebook from 2026-11-30 to 2026-12-07 in /docker (container images).

## v2026.12.21

### Infrastructure

- **New Work Node images use Ubuntu 26.04, so the backend's SSH to them is post-quantum.** Work Node environment
  builds on GCP and AWS now start from Ubuntu 26.04, whose OpenSSH negotiates the hybrid `mlkem768x25519-sha256`
  key exchange with the backend (Stop-time save and liveness reports) and with Git servers that support it. Existing
  Environment Versions and running Work Nodes are unchanged and stay classical; rebuild an environment to move it to
  26.04. New images are labelled `bioaf-base-os` (GCP) / `bioaf:base-os` (AWS). See
  [SSH key exchange](docs/operations/ssh-key-exchange.md).
- **The Git client for custom-pipeline clones and notebook autocommit is now pinned.** It was pulled as
  `alpine/git:latest`; it is now one recorded release (git 2.56.1, OpenSSH 10.6p2). Host verification is unchanged.
- **New `python -m app.cli.ssh_transport_probe`** in the backend reports whether its SSH library can negotiate
  post-quantum key exchange and what it negotiated with a given Work Node. No keys or command output are printed.

### Fixes

- **Work Node image builds work in every GCP region.** The builder VM's zone was picked from fixed suffixes, so
  regions without a `-f` zone (such as `us-east1`) failed every build. The zone now comes from the region's real
  zones.
- **AWS Work Node image builds and launches work again.** The build role can now launch Canonical's Ubuntu images
  (AWS reports their owner as `amazon`), and the app can pass Work Node roles to EC2 (AWS does not supply the role's
  tags for that check, so the pass is scoped by role path and the EC2 service). Run
  `install-aws.sh --reconcile-permissions` on an existing AWS installation to apply this.
- **New AWS installations deploy their cluster again.** New EKS clusters start at Kubernetes 1.36 (1.31 is no
  longer accepted by AWS). Existing clusters keep their version; the Cluster Autoscaler now matches each cluster's
  running version, and is left unchanged if that version cannot be read.
- **A second AWS compute deploy no longer cuts the application off from its cluster.** The route back to the
  application network is now kept with the cluster's route table, so later deploys keep it.
- **An unreachable cluster no longer freezes the application.** Kubernetes calls now run in the background with a
  time limit and a single attempt, so the rest of bioAF keeps responding.
- **AWS permission reconcile completes when resources were deleted recently.** Resources that no longer exist are
  reported and skipped instead of stopping the run.
- **macOS administrators:** a Mac's default SSH configuration negotiates the classical `ecdh-sha2-nistp256` key
  exchange; [SSH key exchange](docs/operations/ssh-key-exchange.md) shows the one-line client setting that
  prefers the post-quantum exchange.

## v2026.12.20

### Dependencies

- Bump the frontend-development group across 1 directory with 7 updates (frontend).

## v2026.12.19

### Dependencies

- Keep automated container updates on the tested Python 3.12/3.11 and Node 24 runtime lines.

## v2026.12.18

### Infrastructure

- **Post-quantum key exchange on both web origins is now tested on every change.** The application (`:443`)
  and notebook (`:8443`) listeners already prefer hybrid `X25519MLKEM768` key exchange with no configuration
  change; tests now run nginx exactly as deployed and fail if either listener stops supporting or preferring
  it. Clients without post-quantum support (classical TLS 1.3 and TLS 1.2) keep working and are reported as
  classical. See [Cryptography diagnostics](docs/operations/crypto-diagnostics.md).
- **The cryptography report now recognizes verified TLS 1.2 connections.** They were reported as an
  inspection error; they are now reported as classical.
- **Setup right after a new cloud VM starts no longer reports Docker missing.** If the VM's first-boot
  script is still installing Docker, `./bioaf setup` waits for it (up to 15 minutes) instead of failing
  with "docker compose ... NOT FOUND".
- **Notebooks open on a new installation without a restart.** On a fresh install the notebook gateway
  started before the compute stack existed and refused every session launched afterwards ("This session
  cannot be opened here") until bioAF was restarted. It now reads the cluster when it first needs it.
- **Notebooks keep opening after `./bioaf restart`.** `stop`, `start` and `restart` now include the notebook
  gateway. Before, a restart left it running while the database restarted underneath it, and opening a
  notebook failed until its stale connections were replaced. `./bioaf status` lists it too.

## v2026.12.17

### Fixes

- **An update no longer leaves the site showing a gateway error.** nginx looked up the application containers
  only when it started, and an update replaces those containers without restarting nginx. When a replaced
  container came back on a different internal address, every page returned 502 until nginx was restarted by
  hand. nginx now follows the containers by name, and an update that changes nginx's configuration restarts
  nginx on it. Updating to this release restarts nginx once.

## v2026.12.16

### Infrastructure

- **A read-only cryptography report for your server.** `python3 scripts/security/crypto_diagnostics.py` reports
  the TLS and SSH libraries your server and each running bioAF service use, whether they support post-quantum
  (hybrid ML-KEM) key exchange, and, for listeners you name, what a real verified connection actually
  negotiated, and, for an SSH server you name, the key exchange of one authenticated connection. An optional
  probe container (Python 3.12 Debian image with OpenSSL 3.5, pulled only with
  `--allow-pull`) measures this from any host. It changes nothing and reads no secrets. See
  [Cryptography diagnostics](docs/operations/crypto-diagnostics.md) and the
  [cryptography inventory](docs/operations/crypto-inventory.md).
- **Host maintenance no longer guesses Docker's image store.** A store bioAF cannot recognize is reported as
  unknown in host status, and maintenance refuses to start (before stopping anything) rather than risk
  being unable to prove the store was preserved.

## v2026.12.15

### Fixes

- **Host maintenance reads each entry of a deb822 `.sources` file on its own.** An organization's enabled
  Docker entry is now respected even when the same file also has a disabled entry, so maintenance no longer
  re-adds Docker's public repository beside it. Disabled entries and comments naming Docker still do not count.

## v2026.12.14

### Infrastructure

- **New installations run Ubuntu 26.04 LTS.** `install-gcp.sh` and `install-aws.sh` resolve one exact
  Canonical Ubuntu 26.04 amd64 image before creating the server, check its architecture (and, on AWS, that
  Canonical published it), and stop with a plain message if it cannot be found instead of falling back to an
  older release. Rerunning an installer against an existing server never changes its operating system.
- **bioAF now manages automatic security updates on its server, unless your organization does.** Ubuntu
  installs security updates daily; bioAF turns off automatic reboots and holds back Docker and containerd
  updates (installing them restarts every bioAF container) for planned maintenance. A server that already has
  its own update settings keeps them, and bioAF reports that someone needs to choose who manages updates.
  Setup, every update, and `./bioaf start` (without ever waiting on package downloads) keep the settings
  current.
- **bioAF reports its server's operating system health.** The release, Canonical's end of support, upgrade
  availability, security updates waiting, needed restarts and the Docker image store are published for
  bioAF and refreshed every six hours. Anything bioAF cannot check is reported as unknown, never as healthy.
- **Groundwork for browser-run server maintenance.** A new host maintenance agent, independent of Docker,
  runs fixed, signed maintenance steps; bioAF can hold back new work and check what is still running before
  maintenance; and the maintenance portal, coordinator and recovery-point code for GCP and AWS is included.
  Setting it up from the browser is not available in this release yet: the screens are awaiting review and the
  portal artifacts are not yet published. See [Ubuntu host maintenance and upgrades](../../docs/operations/ubuntu-host-upgrades.md).
- While a server maintenance operation is recorded on the server, `./bioaf start`, `restart`, `setup`,
  `update` and `build` wait for it to finish; `stop` and `status` still work.

## v2026.12.13

### Infrastructure

- **Destroy Storage checks that each bucket is still this installation's before deleting from it.** Bucket
  names are global, so a bucket can be deleted and its name reused, by another AWS account or within the
  same one, while bioAF is emptying it. Each S3 listing and deletion names this installation's AWS
  account, so a bucket another account has taken over is refused. Objects and delete markers written
  before versioning was turned on are deleted last, one at a time, each right after bioAF rechecks the
  bucket and confirms the entry is still what it listed; anything else is kept and the destroy stops.
  S3 cannot tie a deletion to one bucket within the same account, so an administrator of this AWS account
  who deletes and recreates a bioAF bucket at that moment could still lose an entry at the same key. Do not
  replace bioAF's buckets while Destroy Storage runs.
- **Destroy Storage on Google Cloud says how long deleted data stays recoverable.** Google Cloud keeps
  deleted objects recoverable (and billed) under each bucket's soft-delete policy, 7 days unless changed.
  The completion message now gives the period that applied to that run's deletions and notes that data
  deleted earlier can stay recoverable longer. If bioAF cannot read the policy, it says so.
- **A rerun of Destroy Storage reports every deletion it confirmed**, including those made before an
  interruption, and says a bucket that is already gone "was already removed" instead of claiming it was
  removed outside bioAF.
- **A running Reference Dataset URL import that holds Destroy Storage is listed as "Importing reference
  data"**, with bioAF's other background work, instead of as a user upload.
- **AWS:** the activity feed says storage was deployed or destroyed as "S3 buckets" instead of "GCS
  buckets, Pub/Sub".
- **AWS: a fresh installation's first deployment no longer fails at the image build step.** AWS can
  briefly refuse to use the image build role Terraform just created; the deployment now waits and tries
  that step again (up to four times) instead of failing.
- **AWS: the notebook image builds again.** The R package installs in the JupyterHub image failed on AWS
  CodeBuild ("Cannot mkdir: Function not implemented") because the base image's tar needs a newer kernel
  than CodeBuild runs; R now unpacks packages itself.
- Destroy Storage limits how long one storage request can take: at most three attempts of about 40
  seconds each for an S3 listing or deletion batch (previously up to about ten minutes), and about 90
  seconds for a Google Cloud listing page. Uploads are not affected.

### Removed

- **NFS storage and the SLURM compute option are removed.** Neither was available in setup or ever
  provisioned by bioAF. Setup and Infrastructure > Components no longer show the "SLURM + NFS" card, the
  `BIOAF_NFS_PRODUCER_UIDS` setting is gone, the compute deploy API accepts only `kubernetes`, and
  pipeline runs no longer carry a `slurm_job_id` field. An
  installation whose configuration was hand-edited to use NFS storage or the SLURM stack now refuses to
  start instead of running on an unsupported backend. `BIOAF_COMPUTE_MODE` no longer accepts the legacy
  `slurm` value; a host that sets it must change it to `kubernetes`.

## v2026.12.12

### Reference Datasets

- **Uploading reference files works on AWS** as it does on GCP. Each file is sent to its own storage
  upload (a GCS resumable session or S3 multipart parts) and confirmed on its own. A dataset becomes
  active (or awaits approval) only after every file is stored and bioAF knows the MD5 of exactly the
  stored bytes. While bioAF is still reading a large file's MD5 the page keeps checking instead of
  failing. A page loaded before the upgrade is asked to reload on AWS; on GCP it keeps working.
- **Importing a reference from a URL works on AWS** and no longer uses the server's disk. The
  download is staged in the references bucket in small pieces and removed when the import ends, so a
  very large genome or archive cannot fill the server. Each imported file may be up to 1.2 TiB, on GCP
  and AWS alike; a larger file is refused before anything is written.
  An interrupted download resumes where it stopped when bioAF can tell the source has not changed, and
  otherwise starts again from the beginning; it never mixes two versions of a file.
- After a restart, an import that was running continues by itself within about a minute. Restarting
  or upgrading bioAF while an import runs no longer fails it. If any
  staged piece of the download is missing it starts the download again instead of continuing.
- Every imported file is checked against its stored MD5 before the dataset is saved, the same way as
  an upload. **Finalize import** on the reference page keeps checking while those MD5s are read.
- **Cancel** on an import stops the download first, then removes what it had stored.

### Infrastructure

- **AWS:** the references bucket removes multipart uploads left incomplete for 7 days. bioAF already
  aborts the uploads it abandons; this is a fallback. Applied by the next AWS deploy.

### Fixes

- URL imports now fetch only from public addresses: private, internal and cloud metadata addresses are
  refused, every redirect is checked the same way, a password or token you supply is never sent to
  another site or to the MD5 file, and a source that stops sending times out instead of hanging.
- Archive imports stop when a file inside would land outside the dataset (`../`, absolute paths,
  backslashes, encoded paths), is a link or a device, or repeats another file's name (ignoring case
  and Unicode form). Nothing is written outside the dataset.
- **Abort** and **Cancel** are refused for a dataset that is active, awaiting approval, or deprecated,
  so they can no longer delete files a pipeline may be using. Aborting or failing an upload removes only that
  upload's own files.
- A URL import's **Source MD5 URL** can point to an `MD5SUMS` listing of many files: bioAF uses the
  line for the imported file and fails the import if the listing does not name it. Before, it always
  used the first line, so such an import failed with an MD5 mismatch. Fetching the MD5 file now
  waits out a burst of refused connections (up to about two minutes) instead of failing a finished
  download, and a download that keeps making progress is no longer failed by connection drops spread
  over a long transfer.
- A reference file whose declared MD5 does not match, or whose stored bytes change or vanish before
  the dataset is saved, now fails the dataset with *bioAF could not confirm the stored reference
  file ...* instead of saving it.
- Recovering a stuck dataset (**Finalize import**) now reports an error when storage refuses the
  listing, instead of treating it as empty, and never deletes the files it finds. It is refused while
  the import is still running, and it follows the same rules as the transfer itself: an upload is
  saved only with every declared file and matching declared MD5s, and an import only with every file
  it recorded. It can never save only some of a dataset's files.
- A reference is saved once even when two requests finish it at the same moment.
- **Destroy Storage** now waits for a reference import that was running when the server restarted.
  An imported file that bioAF cannot match to its import after a restart (including one recorded
  without an import) is kept, still holds Destroy Storage, and can be released by an administrator;
  nothing is deleted.

## v2026.12.11

### Dependencies

- Bump recharts from 3.11.1 to 3.11.2 in /frontend in the frontend-runtime group (frontend).

## v2026.12.10

### Fixes

- **Destroy Storage** now removes every stored version from a versioned bucket before removing the
  bucket, on both AWS and GCP: historical versions, S3 delete markers, and objects stored before
  versioning was turned on. On AWS it previously deleted only current objects, left their history
  behind, and failed with `BucketNotEmpty`. bioAF confirms a bucket is empty by listing it again
  before Terraform runs.
- While emptying a bucket, Destroy Storage checks again before each batch of deletions that the
  bucket is still this installation's. If it no longer matches bioAF's records, Destroy Storage stops
  and deletes nothing more from it.
- If storage refuses to delete some versions (a retention policy, Object Lock, or a hold), Destroy
  Storage stops and says how many were refused and how many were deleted. Uploads stay paused, and
  running it again continues from where it stopped. Deletions whose answer was lost, or that happened
  just before a restart, are confirmed by listing the bucket again and are counted once. A file is
  marked as lost only when nothing readable remains at its location, not when only an older version
  was removed, and is marked as stored again if a later deletion makes an older version readable.
  The final result counts the versions deleted by every run. One run spends at most 30 minutes
  emptying a bucket; run it again to continue.
- Inviting a user now reports the account and the invitation email separately: sent, not sent
  because email (SMTP) is not set up, or failed. Without SMTP, the invite result names the next
  steps (**Set Password Manually**, then **Activate**), and the new account appears in the list
  without reloading the page. **Resend Invite** no longer says "Invitation resent" when no email went
  out. Signing in to an account that is not yet active now says an administrator can activate it.
- When bioAF cannot tell which cloud it runs on, it no longer assumes Google Cloud. The **Cluster
  Status** card, the stack labels on **Infrastructure > Components**, storage wording, the dashboard,
  and **Settings > Integrations** use neutral wording, no cloud's settings are read, and **Deploy**
  waits until the cloud is known. **Integrations** offers **Retry**. On AWS, the Cluster Status card
  names AWS instead of Google Cloud.
- Resuming setup with cloud credentials already saved and validated shows them as **Configured**,
  with **Continue** and **Edit**, instead of asking for them again. If the saved settings cannot be
  read, setup offers **Retry** instead of a form, and nothing can be saved until they are read.
- Choosing **Do this later** for infrastructure during setup no longer says a deployment has
  started. It says infrastructure was deferred and links to **Infrastructure**, or shows the state of
  a deployment that already exists.
- After setup requests a deployment, the last setup step shows the deployment's recorded state
  (queued, running, finished, or didn't finish) instead of always saying it has started. If the
  request's answer is lost, setup checks the recorded deployments instead of saying nothing was
  created, and trying again cannot start a second deployment. While that is still unconfirmed,
  setup does not offer **Do this later**, so it never says nothing was deployed. Instead it offers
  **Check again** and lists recent deployments, each with **View details**.
- Setup no longer assumes Google Cloud when it cannot tell which cloud it runs on: the credentials
  step offers **Retry** and **Do this later** instead of a Google Cloud form.

## v2026.12.9

### Lab Documents

- Lab Document uploads now go straight to storage the same way data file uploads do, on both GCP and
  AWS. A document is saved only when storage holds exactly the file that was sent. An upload storage
  cut short is refused with "Nothing was saved" and its bytes are removed, and the previous version
  stays as it was. Empty files are refused before anything is sent.
- An upload survives a server restart between sending and saving, and saving it twice returns the
  same document or version.
- Cancelling a document upload stops it and saves nothing, including while bioAF is still confirming
  or checking it. Stopping a data file upload while bioAF confirms it also cancels it.
- Every saved document and version carries its MD5 on every storage provider. When storage does
  not report one (every AWS browser upload), bioAF reads the stored bytes before saving, and the
  upload keeps confirming until it has. Stored bytes that change or cannot be read are not saved.

### Upgrade notes

- AWS installations: run **Infrastructure > Components > Check for Infrastructure Updates** after
  updating. It adds a CORS rule to the working bucket that browser document uploads need; the rule
  itself needs no IAM change. Pages loaded before the update are asked to reload before uploading a
  document.
  See [Lab Document uploads](docs/operations/lab-document-uploads.md).
- AWS installations: run `./install-aws.sh --reconcile-permissions` from this release to replace the
  `bioaf-app` policies. Until then, deploying compute fails with an `iam:PassRole` access denial. See
  [AWS permissions reconciliation](docs/operations/aws-permissions-reconcile.md).

### Fixes

- AWS Lab Document uploads no longer send to a single presigned PUT link with an uploader that could
  treat a larger file as finished after its first 8 MiB.
- Data file upload routes no longer accept a Lab Document or reference upload's ID.
- On AWS, **Infrastructure > Components** no longer keeps **Initialize Infrastructure** disabled with
  "AWS credentials must be configured" after setup configured them: it now checks the installation's
  own cloud, as the server's bootstrap check does.
- On AWS, deploying compute no longer fails creating the image build project with an `iam:PassRole`
  access denial. The installer's policies checked a role's ownership tag with a key AWS does not
  evaluate for passing a role, so no role could be passed to EKS, EC2 or CodeBuild. A role tagged
  `bioaf:protected=true` can no longer be passed either.

## v2026.12.8

### Fixes

- Include Terraform's license in the backend and backend-init images. The
  bundled `terraform` binary is under the Business Source License 1.1, which
  must accompany every copy; its text now ships at
  `/usr/local/share/doc/terraform/LICENSE.txt`.
- Include third-party notices in the frontend image. The production build
  compiles its dependencies into its own files and drops their license texts,
  so the image now carries `/app/THIRD_PARTY_NOTICES.txt`, generated at build
  time. It lists each third-party package the web frontend is built from with
  its version and declared license, plus every license and notice file the
  package carries, including those for components it vendors (such as the
  packages Next.js bundles under `dist/compiled`).

## v2026.12.7

### Literature and Plot Archive

- Read uploaded and open-access literature PDFs and render Plot Archive PDF thumbnails with PDFium (pypdfium2)
  instead of PyMuPDF. PyMuPDF and its required `pymupdf4llm` and `pymupdf-layout` packages are licensed AGPL-3.0 or
  commercially, and are no longer installed in the backend image; `onnxruntime` and three other packages that only
  they required are gone too.
- Keep the extracted title, authors, DOI, publication date, page count, `[Page N]` markers and first-20-page text
  limit, and the thumbnail size (150 DPI, longest edge at most 1280 pixels). Math symbols in LaTeX papers (such as
  "′", "⊤", "∑") are kept. Extracted text can differ slightly in whitespace, ligatures such as "ﬁ" now read as "fi",
  and a symbol the PDF itself maps to no character shows as "�" where it was previously dropped.

### Fixes

- Find the abstract of papers whose next section heading carries its number on the same line ("1 Introduction"),
  as LaTeX papers do; those papers previously had no abstract, or one ending in a stray section number.
- Read and render every PDF in a separate, time-limited process (at most 60 seconds, a few at a time), so a slow or
  broken PDF can no longer pause or crash the API. An upload whose PDF cannot be read in time still succeeds with
  the details you enter, and a thumbnail that cannot be rendered is skipped.

## v2026.12.6

### Security

- Require FastAPI 0.163.2 or later. Earlier releases spent quadratic CPU collecting unused query, header and form
  fields (GHSA-f56c-v883-vx8r). The installed version was already 0.165.0; the declared minimum now matches it.
- The backend and frontend service images now apply Debian and Alpine security updates published after their base
  images (including libzstd, shadow, OpenSSL and BusyBox fixes). Release builds and every `./bioaf` build
  (including setup's build from source when no release image can be pulled) refresh these updates instead of
  reusing a cached layer.
- The backend images no longer ship the base image's global pip, and the frontend image no longer ships npm, npx,
  corepack or yarn. The services never run them. `docker compose exec backend pip ...` and
  `docker compose exec frontend npm ...` stop working; Work Nodes and notebook images keep their package managers.
- The backend image no longer installs cairo or gdk-pixbuf, which PDF reports never used. This also removes libtiff,
  libX11, libxml2 and related libraries from the image. Provenance PDFs render as before.

### Maintenance

- Floor the development tools' `cross-spawn` at 7.1.0 (GHSA-ghv9-86vm-4v8m).

## v2026.12.5

### Security

- Move the web application to Next.js 16 and React 19. Next.js 15 receives security fixes only until January 31,
  2027; Next.js 16 is the supported release line. Pages, sign-in, permissions, both PDF viewers, charts, uploads,
  downloads and the notebook pages behave as before. Next.js 16.4.6 and React 19.3.1 run on Node 24, and the
  production build still uses Webpack so the PDF viewers load their worker the same way.

### Maintenance

- Lint the frontend with ESLint 10 through `npm run lint` (`eslint src`), which replaces the removed `next lint`.
  The rules in force are unchanged. The React Compiler rules that the new hooks plugin recommends stay off until
  they are adopted as their own change.
- The frontend image smoke test now checks that the PDF worker is bundled and served as JavaScript, directly and
  through nginx.

## v2026.12.4

### Security

- Refuse published credentials outside development. The API, notebook gateway, backend-init, the settings check,
  schema upgrades and key rotation now stop with a configuration error (exit 78) when the signing key or any
  encryption keyring entry is a value published with bioAF's development, test or integration files. They also
  refuse a short or placeholder signing key and a missing or malformed keyring. Only `BIOAF_ENVIRONMENT=development`
  (exactly) accepts the published development values. Error messages name the setting and keyring position, never
  a value.
- Refuse `BIOAF_USE_SECRET_MANAGER=true` outside development. The supported installation reads its signing key from
  `docker/.env`.
- Add `./bioaf recover-encryption-keys` to replace a published encryption key without losing data. It runs offline
  in the checked-out release's images, so it also works after an update was refused for a published key: it then
  completes that update instead of restarting the older release. It backs
  up the database and the keyring, re-encrypts every encrypted value under a new key, and checks that each one opens
  without a published key before retiring any. It starts services only after the strict check passes. If it fails
  or is interrupted, it stops the backend again, and rerunning the command resumes where it left off.
- Re-encryption now covers every encrypted column, including LLM provider keys, literature source keys and webhook
  secrets.

### Operations

- `./bioaf start`, `stop` and `restart` now refuse to run during an update, build, setup or key recovery instead of
  running alongside it. `stop` still works on a host without a usable python3. `start` and `restart` refuse while a
  key recovery is unfinished.
- Retire `python -m app.cli.create_admin`; create the first administrator with `./bioaf setup`.
- A refusal of a bad signing key or keyring no longer suggests `install.sh generate-env --force`, which would make
  stored secrets unreadable.

## v2026.12.3

### Dependencies

- Bump the backend-routine group in /backend with 22 updates (backend).

## v2026.12.2

### Literature security

- PubMed and Europe PMC XML is now parsed with entity declarations and external references refused, so a
  malicious or compromised provider response cannot expand entities or make the backend read local files or
  contact other hosts. Normal provider documents, including their standard DOCTYPE declarations, parse as before.
- Literature XML responses are now size-limited while they are read: 32 MiB per PubMed metadata response and
  16 MiB per Europe PMC full-text article (both far above measured real responses). The backend asks for
  uncompressed responses and refuses compressed ones instead of decompressing them, and it never follows a
  redirect while reading one. A response over its limit, compressed, malformed (including one that declares a
  character encoding that cannot be read) or unsafe counts as a failed PubMed search attempt (the search or AI Literature Review
  shows that source as failed, not as zero results) and as unavailable full text for a validation study, which
  can still be started by pasting the paper's text.

### Fixes

- PubMed searches that return many results no longer fail. PubMed metadata is now fetched in batches of 200
  papers; previously a search returning roughly 400 or more papers failed with an HTTP 414 error from NCBI. If any
  batch fails, no PubMed results from that search are kept, so partial metadata is never saved.

## v2026.12.1

### Dependencies

- Bump jupyter/scipy-notebook from 2026-11-23 to 2026-11-30 in /docker (container images).

## v2026.12.0

### Infrastructure security

- The backend now runs Terraform 1.17.2 (built with Go 1.26.10) instead of 1.10.5 (Go 1.23.3). This clears the
  critical `golang.org/x/crypto` and gRPC findings and most other findings embedded in the old binary. Three
  advisories remain in this Terraform release (GO-2026-6859, GO-2026-6974, GO-2026-6975). They are shipped as a
  recorded, scoped exception (bioAF never runs the code paths they affect), not as fixed, and the pin stays interim
  until a 1.17.x release built with their fixes is inspected and adopted (follow-up due 2026-12-31).
- Before Terraform first uses a module's remote state, the backend saves a byte-for-byte backup of that state
  in the installation's own state bucket, under `terraform-upgrades/`, with a verified receipt. If the backup
  cannot be made or verified, if the state cannot be read, or if state that existed is missing, the operation
  stops before Terraform runs and says what to fix. See `docs/operations/terraform-version-upgrades.md`.
- Rolling the application back keeps the current Terraform state; the backups are for controlled, manual recovery
  only and are never restored automatically. This was checked on GCP: Terraform 1.10.5 read, planned and applied
  on state written by 1.17.2 for the storage and compute modules.
- An apply now refuses to run if the module's state changed after its plan was reviewed, or if the backend's
  Terraform binary changed since then. Plans reviewed before this release are refused as well. Plan again in
  each case.
- Every apply now runs a saved plan file made from the reviewed state, and refuses it if it would make any
  change the review did not show. Terraform then refuses that file if another writer changes the state
  before the apply starts. Destroy also runs a saved plan file checked against the backed-up state.
- Every Terraform module ships a provider lock file (google 5.45.2, aws 5.100.0, tls 4.4.2), so each run uses
  the reviewed provider releases instead of whatever is newest.
- Work-node image builds use Packer 1.16.3 and pin the googlecompute (1.2.9) and amazon (1.8.4) plugins
  exactly. The GCP build step is digest-pinned, and both clouds check the installed plugin's hash before
  building.
- The image build checks the packaged Terraform against its recorded evidence (file hash, Go release and every
  linked module), and the weekly dependency review now reports newer Terraform, Packer and plugin releases.

### Fixes

- Stopping a Work Node works again on installations running the non-root backend: the service identity now has a
  user name, which the SSH connection used to save the node's work requires. Before, Stop kept the node and
  reported an unknown state.

## v2026.11.59

### Dependencies

- Bump actions/checkout from 5.1.0 to 7.0.1 (CI workflow actions).

## v2026.11.58

### Dependencies

- Bump actions/setup-python from 6.3.0 to 7.1.0 (CI workflow actions).
- Bump DavidAnson/markdownlint-cli2-action from 19.1.0 to 25.1.0 (CI workflow actions).

## v2026.11.57

### Dependencies

- Bump @dagrejs/dagre from 2.0.4 to 3.1.4 in /frontend (frontend).

## v2026.11.56

### Dependencies

- Bump @types/node from 20.19.37 to 26.6.11 in /frontend (frontend).

## v2026.11.55

### Container security

- The backend, notebook gateway, frontend and cellxgene now run as an unprivileged service account
  (UID/GID 65532) instead of root. Only a new one-shot `backend-init` container runs as root, before the
  backend starts: it prepares the encryption keyring, the shared host folders and the database upgrade, then
  exits. Updating to this release needs no manual steps; `./bioaf update` and the in-app update handle it.
  The host filesystem must support POSIX ACLs (the default ext4/xfs on the supported cloud images do);
  `./bioaf logs backend-init` explains any preparation failure.
- The backend and gateway no longer see `docker/.env` or the recovery backups. They read a read-only copy of
  the encryption keyring that `backend-init` refreshes from `docker/.env` on every start. A missing keyring on
  an installation that had one now stops with a message instead of generating a new key.
- New `./bioaf rotate-encryption-keys` flow and `./bioaf activate-encryption-keys`, with a runbook in
  `docs/operations/encryption-key-rotation.md`.
- GEO file association advisory reports move out of `backups/` into their own private volume. Save one with
  `./bioaf geo-association-report <report> --output <file>`; older reports stay in `backups/`.
- Every service runs with no extra privileges and only the Linux capabilities it needs; the gateway and
  frontend run with read-only filesystems.

### Image integrity

- Every external image (application bases, PostgreSQL 16, nginx, storage and build helpers) is pinned by
  digest and recorded in `docker/image-inputs.json`; the Terraform download is verified against HashiCorp's
  signature and a recorded hash before use. Builds target linux/amd64.
- The frontend moves to Node.js 24 LTS.
- The built-in scientific notebook image moves to the maintained Jupyter release on Ubuntu 26.04 with
  Python 3.13 and R 4.6 (Bioconductor 3.24). The next build adds it as a new version of the default
  scientific environment; existing environment versions and their runs keep the image they were built with.
- Cellxgene images are built from one locked recipe for every package, and the deployed viewer runs the
  exact image its build produced.

## v2026.11.54

### Cloud security

- Enforce public-access prevention on all nine GCP buckets, so a future IAM grant cannot make
  scientific, Terraform-state or backup data public. Signed uploads and downloads keep working.
  Existing installations get it on the seven application buckets through **Check for
  Infrastructure Updates**, and a background job applies it to the state and backup buckets
  shortly after the backend starts on this release, only to buckets that belong to the
  installation's own project, without delaying startup
  (`docs/operations/foundation-bucket-guards.md`). No commands to run.
- Refuse a foundation plan or apply that would recreate an initialized installation's state or
  backup bucket, and point to that procedure instead.
- New AWS clusters get a private-only Kubernetes API, reached by the backend over the existing VPC
  peering. Restricted public access is an explicit opt-in with approved CIDRs; `0.0.0.0/0` is
  refused. An existing cluster keeps its current endpoint, reported as pending hardening, until an
  administrator runs the reviewed cutover in `docs/operations/eks-endpoint-and-logs.md`.
- Export all five EKS control-plane log types to CloudWatch with 30-day retention (configurable).
  The log group is kept on teardown, and reads are for operators only.
- Narrow the `bioaf-app` AWS role to this installation's own resources, using installer-owned
  managed policies. The app can no longer write role policies or trust policies, change its own
  permissions, pass or claim roles it does not own, claim resources by retagging, or share images.
  Each role it creates holds only the policies meant for it under a permissions boundary and can be
  passed only to its own service. The cluster autoscaler can scale only its own cluster. The
  image-build role is confined to its own builds, logs and images. bioAF on AWS now requires a
  dedicated AWS account.
  Existing AWS installations move over with `./install-aws.sh --reconcile-permissions`
  (`docs/operations/aws-permissions-reconcile.md`) before their next infrastructure update.
  Reconciliation stops, leaving the old policy in place, if AWS refuses to tag any resource.
- A compute plan stops if a role the EKS cluster or a node group uses no longer exists at its recorded
  ARN, and refuses any plan that would replace them because of their role. The operator restores
  the role, its instance profiles and its node access entry (`docs/operations/aws-permissions-reconcile.md`).
- Work-node AMIs record their description as a `Description` tag instead of the AMI description
  field, which the build role can no longer set.

## v2026.11.53

### Dependencies

- Bump docker/setup-buildx-action from 3.12.0 to 4.4.1 (CI workflow actions).

## v2026.11.52

### Maintenance

- Give each Dependabot pull request a templated changelog entry, so dependency updates no longer fail the
  changelog check and appear in the release notes.

## v2026.11.51

### Dependencies

- Bump the actions-routine group with 3 updates (CI workflow actions).

## v2026.11.50

### Dependencies

- Bump crazy-max/ghaction-import-gpg from 6.3.0 to 7.0.0 (CI workflow actions).

## v2026.11.49

### Dependencies

- Bump docker/build-push-action from 6.19.2 to 7.4.0 (CI workflow actions).

## v2026.11.48

### Dependencies

- Bump actions/setup-node from 5.0.0 to 7.1.0 (CI workflow actions).

## v2026.11.47

### Notebook sessions

- Open Jupyter and RStudio sessions through a protected address on the same server (port 8443) with a
  one-time sign-in from bioAF. Only the person who started a session can open it. New sessions no longer
  get a public address, and Jupyter now has its own sign-in token behind the protected address.
- Run Jupyter as an unprivileged user, and keep notebook code from using the cluster credential that let
  one session reach other sessions in the shared notebook namespace.
- Build the built-in notebook image and notebook environments on one pinned base with a checksum-verified
  RStudio Server. A build now fails unless Jupyter runs a Python cell as the notebook user and, for
  environments with R, R runs and RStudio serves its sign-in page. Each environment version records what
  its build proved; older versions show as unverified.
- Show a session as running only once Jupyter or RStudio itself answers. Refuse a launch of a tool the
  environment was proven not to have, and fail an image without the tool with a plain reason.
- Signing out of bioAF also ends access to notebook sessions opened through the protected address, and
  an open notebook connection closes when its sign-in expires.
- Run each environment version, and the built-in scientific image, exactly as its build recorded it (by
  image digest). Jupyter and RStudio are shown as verified only from the build's own check result.
- Add `./bioaf contain-notebook-exposure [--apply]` to remove the public address of sessions started
  before this release without stopping them or deleting files.

### HTTPS

- Request and automatically renew a Let's Encrypt certificate for a public IP-only installation
  (`./bioaf tls-issue-ip`). The installers keep the public address static and open port 8443; an
  existing installation opens port 8443 on its own after updating, following its HTTPS firewall rules
  (including exceptions and later narrowing or removal) without changing access to port 443.
- Upload a certificate from your organization's own certificate authority for a private installation in
  Settings > Networking.
- Show the installed certificate's expiry and renewal health in Settings > Networking on installations
  without a hostname. An uploaded certificate is never replaced by automatic renewal.

### Work Nodes

- Show the Experiment a Work Node was launched for in the list and its details; saved outputs carry the
  same Experiment.
- Check each running Work Node about every five minutes over its verified connection. Last Heartbeat is
  the last successful check, and a Reporting row says whether checks are succeeding. Missing reports never
  stop a Work Node.

### Navigation

- The sidebar under the bioAF logo now reads "Biotech Automation Framework", matching bioaf.co.

### Fixes

- Refuse setup and invitation tokens wherever a signed-in session is required.
- A failed nginx reload during certificate renewal keeps the certificate nginx is serving and retries at
  the next renewal check.

## v2026.11.46

### Updating from an earlier release (one-time retry)

- If you update from v0.13.0 through v2026.11.21, the first attempt only prepares the new update helper and
  stops without changing bioAF or your work nodes. Your update page may show **Update failed: encryption key
  bootstrap failed** or **Update failed: Update process exited with code 1**; the new helper then shows
  **The update helper is ready. bioAF and your work nodes are still running. Retry the update to continue.**
  Nothing is wrong with your encryption key: do not change any keys. Select **Install Update** again (or run
  `./bioaf update` again). Releases before v0.13.0 need support before updating while work nodes run.
- Before replacing the backend, an update now checks that no work node launched by an earlier release is
  still running, because those nodes' save keys live only in the running backend. If one might be, the update
  waits: **Some older work nodes are still running. Finish saving your work and stop them when convenient,
  then retry the update. bioAF will leave them running.** Use **View work nodes** and **Check again** on
  Settings > Platform Info. Nothing is stopped for you. New work node launches pause for a few minutes while
  the backend is replaced, and bioAF does not answer for about a minute during the final check (the restart
  warning is shown first). If an update is stopped partway, bioAF resumes on its own within seconds and
  shows **The update stopped before it finished. bioAF is running again and nothing was changed. Retry the
  update.**

### Work nodes

- Stopping a work node now saves `/outputs` before the VM is deleted. If saving or deletion cannot be
  confirmed, the node is kept and shows **Stop failed** with a plain reason and **Retry stop**; it stays
  connectable while its files are unsaved. Stop no longer searches home folders for scripts.
- bioAF no longer stops a running work node on its own because it has not reported in; nodes run until
  their owner stops them. The work node **Idle Timeout** in Workbench Settings is paused until nodes can
  report activity.
- Work nodes launched after this release keep their save credentials across backend restarts and updates,
  use a server key bioAF records at launch, and are saved over the private network.
- Your bioAF Git key is also your work node login key. **Download key** on your profile, then
  `ssh -i ~/.ssh/bioaf_id_rsa <username>@<address>`. bioAF will not replace the key while your work nodes may
  still need it.
- Git cloning on work nodes, RStudio sessions and custom pipelines verifies GitHub with keys shipped in
  each release instead of trusting whatever server answers. Another Git server needs its keys approved with
  `./bioaf import-git-known-hosts <file> "<source>"`.
- The unsupported SLURM status poll and its SSH connection were removed. Stored SLURM job records are kept.

### Security and SSH access (Settings)

- New page **Settings > Security and SSH access**, all optional: work node ranges (password or key inside a
  range, key only elsewhere, for work nodes launched afterwards), an SSH-only filter for the application
  server, and **Cloud recovery access is always allowed. Your cloud-account permissions are still
  required.**, with **Configured (automatic checks)** or **Login tested** evidence and **Restore SSH access**,
  a link to this server's page in your cloud console.
- On an installation from before this release, cloud recovery access shows **Not set up yet** with **Set up
  cloud recovery access** (needs permission to deploy infrastructure); no SSH filter or installer rerun is
  needed. **Needs attention** means recovery was changed, removed or is broken; the same action repairs it,
  and a setup that does not finish is recorded as failed with its reason.
- Applying the SSH filter is refused, with the rule named and current access kept, when an existing
  firewall or security group rule would let SSH bypass it. Only one filter change (or other
  infrastructure operation) runs at a time; one that is interrupted is undone before the next.
- The installers prepare cloud recovery access, can **Require this computer's SSH key for administrator
  access?** (password login is turned off for the administrator; other SSH keys already allowed for that
  account keep working), check recovery login with a temporary key, and save a non-secret access sheet with
  the console link in `~/.bioaf/`.
- The GCP installer creates the server so it publishes its SSH host keys, so the administrator key step and
  the recovery login check can verify the server on a new installation.
- The GCP installer waits and retries when Google Cloud rate-limits its permission changes, instead of
  stopping partway; permission and configuration errors still stop it at once.
- People without permission to manage SSH access who open the page see **You don’t have permission to view
  SSH access settings.**
- After updating an AWS installation, re-apply the compute stack (Infrastructure) so new work nodes are
  saved over the private network; until then they keep the existing route.

### Fixes

- The experiment filter on Literature Library, Plot Archive and Files lines up with the other filters again.

## v2026.11.45

### CI

- Routine Dependabot updates arrive as grouped pull requests on separate weekday mornings (Pacific): backend on
  Tuesday, frontend on Wednesday, workflow actions on Thursday. Minor and patch updates for the backend and for
  workflow actions are grouped; major upgrades and security updates still arrive as their own pull requests.
- The full-scope backend benchmark now runs exactly the CI backend test command on the CI runner image, with full
  Git history and CI's coverage report, so its results apply to CI.
- Every backend test file is now listed in the test isolation inventory, and a check fails when a new file is not.

## v2026.11.44

### Lab documents and literature

- PDF viewing uses a patched PDF reader (pdf.js 6.5) that closes font-name style injection, slow pattern matching
  and looping form-field structures in crafted PDFs. Embedded PDF scripts stay disabled.
- Closing a PDF, opening another document or version, or opening a file that cannot be read now stops the
  background PDF reader instead of leaving it running, including when the reader is stuck and does not respond.
- A PDF that cannot be opened, or that takes more than 30 seconds to open or to show a page (after it has
  downloaded), is stopped and shows "This PDF could not be displayed. Reload the page to try again." instead of
  keeping the browser busy. Large scanned papers display well within that time.
- A page that cannot be drawn shows "Page N could not be displayed. Try another page or download the PDF."; the other
  pages, paging and Download stay available. Turning pages quickly no longer lets a slow page draw over the one you
  moved to.

### Security and dependencies

- Charts and Markdown dependencies are updated to patched releases: Recharts 3.11, Redux Toolkit 2.15, Immer 11.2,
  es-toolkit 1.53, structured-clone 1.4 and the inline style parser 0.2.9. The PDF reader's optional native canvas
  package moves to 1.2 (not included in the frontend image).

## v2026.11.43

### CI and releases

- Pull requests now run only the checks their changes need: documentation-only changes skip the application test
  suites, CI-configuration-only changes add workflow linting, and everything else (including any workflow change)
  runs the full suite. The `ci:full` label forces full validation. See CONTRIBUTING.md.
- The backend benchmark accepts only `auto` or 1 to 4 workers and rejects anything else before installing or running
  tests.
- Workflow actions are pinned to reviewed commits, and the secret scanner runs a pinned image instead of `latest`.
- Checkouts no longer keep their credential, and the release token is used only to push the signed release commit
  and tag.
- The release commit and tag are pushed together: if a concurrent merge rejects the commit, no tag is created.

## v2026.11.42

### Files and uploads

- Two files with the same name uploaded into one experiment are now stored separately. Before, the second
  upload replaced the first one's bytes while both files stayed listed. Each file filed into an experiment
  is stored under its own permanent file ID (`experiments/<experiment>/files/<file ID>/<file name>`, or
  `unlinked/files/<file ID>/<file name>` after **Unlink**), and keeps its original name everywhere in bioAF.
  This applies to browser uploads, direct uploads, automatic filing retries, **Retry now**, and to
  assigning, reassigning and unlinking existing files. Files stored before this release keep their paths
  until they are moved. An upload without an experiment stays at its own upload path until it is assigned.
- Filing and moving a file never overwrites anything already stored, and never claims an object it cannot
  prove is its own. If something unexpected is already where the file would go, the upload stays
  "Received, not yet filed" (with **Retry now** and **Cancel upload**) or the move is refused, and nothing is
  deleted. The original copy is removed only after the file's new location is saved; if that cleanup
  cannot finish right away, bioAF retries it in the background.
- A file name containing `/`, `\`, control characters or more than 255 bytes, or named `.` or `..`, is
  refused before anything is uploaded.
- **Cancel upload** for an upload that was already received now shows it as stopping until its stored
  copies are removed, then cancelled; it never removes a copy that belongs to another file. An upload
  cancelled while its bytes are still arriving is no longer saved as a file when the transfer finishes,
  and any bytes that arrived are removed even if the transfer then fails. On
  S3 buckets with versioning, a cancellation finishes only once no version of the upload is readable,
  however many versions it takes.
- On NFS, the copy a verified file's protected copy replaces is removed (a pipeline's own output is kept),
  so moving a verified file leaves exactly one copy. If an earlier cleanup for that file has not finished,
  verification waits and tries again rather than leaving a copy untracked.
- On filesystem stores (NFS, and local development storage), bioAF's private staging and lock folders must
  be owned by bioAF and closed to other users; copying into a store whose folders are not is refused.
- Moving a file whose checksum was verified checks it again at its new location instead of carrying the
  old result over. A file whose old copy is still waiting to be removed is fully removed when deleted.
- Assigning or unlinking a file through `/api/v1/files/{id}/assign` and `/api/v1/files/{id}/unlink` is now
  limited to the caller's own organization's files and experiments. A file whose stored copy other file
  records also use is not moved.
- Operators can find files from earlier releases that already share one stored object with a read-only
  query; see "Check for shared file storage references" in the deployment guide. bioAF does not change
  those records.

### Setup

- An administrator who closed the browser, or returns on another device, before setup finished can sign in
  and finish it. The sign-in page no longer redirects in a loop to setup and back. After signing in,
  **Finish setting up bioAF** offers **Review saved setup**, which opens the saved settings from the
  organization step. Continuing with unchanged settings does not save or validate them again; saved cloud
  credentials that were never validated are validated without being saved again; SMTP keeps its saved
  encryption and password.
- An infrastructure deployment that was already started is shown instead of being created again: either
  **Deployment already in progress** with **Continue to components**, or **The last deployment didn't
  finish** with **View details** and **Retry deployment**. Retry is available only with deploy permission,
  when no other infrastructure action is running, and after any required recovery is recorded; it asks
  **Continue infrastructure setup?** first. If bioAF cannot read whether a deployment already exists, it
  does not offer to create one.
- Components that are already enabled stay selected during setup review and are not queued again.
  Components added after a failed completion are still queued when you try again.
  Selecting a component that is already enabled, from any screen, no longer restarts it.
- If setup cannot be marked complete, setup says "Setup couldn't be marked complete. Your settings are
  saved." with **Try again**, instead of moving on as if it had worked.
- A signed-in user without setup permission sees "Setup isn't finished yet" with **Sign out** instead of
  the setup wizard. Opening any other page while setup is unfinished goes to setup.
- Setup's organization name, SMTP settings and completion now act on the signed-in administrator's own
  organization.

### API

- `GET /api/bootstrap/org-settings` returns the saved organization name to callers with infrastructure
  configure permission.
- `GET /api/v1/infrastructure/operations` accepts `action` (for example `action=compute_deploy`) to list
  only that kind of operation.

## v2026.11.41

### Infrastructure operations

- Deploy, teardown, Destroy Storage, Check for Infrastructure Updates, cluster settings changes, image
  builds, configuration sync and initialization now run one at a time across the installation. While one
  runs, every administrator's conflicting controls are unavailable and a banner names it; administrators
  open the same live status from the banner on any page. A second request is refused and told which action
  started first, instead of overlapping it.
- A status window states each explanation once: a step's detail that the outcome repeats is shown only in the
  outcome.
- Each status window shows its own action's steps and outcome. A failure before Terraform starts (for
  example while emptying a bucket) is reported as that action's failure, never as an earlier run's success.
- **Check for Infrastructure Updates** now asks for confirmation first, then plans and applies additive
  changes automatically with no second approval. Changes that would delete or replace an existing resource
  are listed and never applied. An update stops at the first real failure. A finished update says
  "Infrastructure updated." instead of a count, which called changes to existing resources "added".
- Any administrator with infrastructure configure can **Cancel** a running action from its status window.
  bioAF stops at the next safe point and never undoes finished work. This replaces **Abort deployment**.
  Cancelling a notebook image build is now reported only once the build provider confirms it. A
  cancellation made before the action starts prevents it from running.
- A component change is its own infrastructure action: no other action can start while it runs, and an
  image build it starts keeps other actions unavailable until the build finishes.
- After a server restart, an interrupted action is reported once to administrators. When bioAF cannot prove
  Terraform stopped, infrastructure actions pause until an administrator records the recovery (audited). An
  image build still running in the cloud keeps other actions unavailable until its provider reports it
  finished.
- An infrastructure update whose plan for a change fails is reported as failed, not up to date.
- Retried API requests with the same `Idempotency-Key` return the same operation, including requests that
  overlap or arrive after the first one finished; a key reused for different inputs is refused (422).

### Storage

- Destroy Storage no longer stops on a bucket that was already deleted outside bioAF, retries an
  unresponsive provider, reports a refused bucket with what to fix, and continues where it stopped when run
  again. It pauses uploads first and deletes nothing while uploads are still running; it then ends, says
  when to try again when it can, and leaves other infrastructure actions available. Files are marked as
  deleted as each object is confirmed deleted. A bucket whose owner or creation time cannot be read is
  never emptied.
- A new storage deployment after Destroy Storage creates buckets with new names; a retry after a failed
  storage deployment reuses the same names.
- Components shows each bucket's health (Available, Not found, No access, and so on) with **Check again**.
  Checking never creates a bucket.
- A bucket whose owner, identity marker or creation time differs from bioAF's records is shown as **Does not
  match bioAF's records**, whether it belongs to another project or was recreated in this one, and bioAF will
  not change or delete it.
- A confirmed bucket that went missing and that bioAF recreated (with its identity marker, during a
  recorded storage change) is trusted again instead of being reported as not matching bioAF's records.
- A bucket missing or refused outside bioAF no longer stops the other buckets' details from loading on
  Components.
- bioAF no longer takes bucket names from Terraform state alone.

### Uploads

- An upload whose bytes arrived but could not be filed into its experiment is kept, retried automatically,
  and can be retried or cancelled by the uploader (and by admins and comp_bio users from **Files**). Upload
  errors no longer show internal storage addresses; they show a plain message and a reference.
- While storage is being destroyed, new uploads are refused before anything is sent. Uploads are also
  refused before anything is sent when their storage is missing, refused or belongs to another
  installation.
- Browser uploads now go to a storage upload session that bioAF can check and cancel (a resumable session
  on Google Cloud, a multipart upload on AWS, which also lifts the 5 GiB single-upload limit there).
  Cancelling an upload that is still being sent stops it from being filed, and it counts as running until
  storage confirms it stopped. Sessions with no new bytes for an hour are cancelled, so a closed browser tab does not keep Destroy Storage waiting; browsers send Google Cloud uploads in chunks so storage records progress. An upload that
  finished in storage but was never reported back is filed automatically, and filing happens once even
  when requests overlap.
- When bioAF cannot confirm whether an upload has stopped, an administrator with infrastructure configure
  can choose **Stop waiting…**, with a reason and an acknowledgement that Destroy Storage could delete the
  file while it is still uploading (audited; nothing is deleted by that step). The attention list shows
  why an upload was stopped: cancelled, interrupted, or timed out after an hour without progress.
- While storage confirms the last bytes of an upload, the uploader shows **Confirming upload** instead of
  an error.
- Uploads with a declared checksum are verified against it even when bioAF finds them finished on its own.
- Upload session links (bearer credentials for one upload) are encrypted in the database and re-encrypted by
  key rotation; links stored before this release are encrypted by the update.
- An upload waiting to be filed is shown as done only once it is filed. If it is cancelled elsewhere (for
  example from **Files**) the uploader shows it as cancelled, and if filing fails for good it shows an error
  asking for the file to be uploaded again.
- Each reference dataset upload is stored under its own path.
- Lab document and reference dataset uploads, filing received uploads, and bioAF's own background writes
  (thumbnails, QC caches, export archives, environment build contexts, reference imports) count as storage
  writers too, and are paused with uploads.

### Plot Archive

- When the results storage is missing, unreadable, or known not to match bioAF's records, the Plot
  Archive says new plots are not being added, and bioAF checks the storage every 30 minutes instead of
  every minute. A readable results bucket that is only waiting for confirmation keeps supplying new plots.

### After an update

- When a bioAF update brings infrastructure changes, each administrator with infrastructure deploy is asked
  once to apply them. Updating bioAF itself never changes cloud resources.

### Upgrade notes

- The Google Cloud ingest bucket now exposes the `Range` header to browsers (for chunked uploads); it is
  applied by Check for Infrastructure Updates. Until then, uploads still work.
- New infrastructure buckets carry a `storage_uid` label (GCP) or tag (AWS) and a `bioaf_marker` that bioAF
  records to tell each bucket apart from one deleted and recreated under the same name. Existing buckets
  get both only when an administrator applies Check for Infrastructure Updates.
- Storage deploys, infrastructure updates and storage destroys are refused while a confirmed bucket has
  been replaced by another bucket with the same name, or cannot be checked, so an update never copies the
  confirmed bucket's marker onto a replacement.
- On installations deployed before this release, the storage buckets may show **Not confirmed**. Uploads,
  downloads, pipelines and the Plot Archive keep working; an administrator confirms the buckets under
  Infrastructure > Components before Destroy Storage is available. On AWS, run Check for Infrastructure
  Updates first so the buckets carry bioAF's marker, then confirm them.
- No new cloud permissions are needed. On AWS, bioAF checks a bucket's owner against the account ID the
  installer recorded, using the bucket permissions it already has, and no longer uses AWS's bucket creation
  date (which can change after a bucket policy edit).
- Uploads that were waiting in memory for completion when the update restarted the backend cannot be
  completed; upload those files again.
- Upload links issued before this release count as running uploads until an hour after they expire; then
  bioAF files any upload that arrived, and lists the rest for an administrator to release.

### Installation

- Setup on a new Google Cloud VM no longer stops at "Configure Cloud Logging": the Ops Agent's own default
  config, written when setup installs the agent, is kept aside as `config.yaml.package-default` and
  replaced by bioAF's. A config that existed before setup installed the agent is still left unchanged.

## v2026.11.40

### Fixes

- A project export with the provenance report now checks every report it
  includes (the project's and each experiment's) before generating any of
  them. Before, when the project's report, or a later experiment's, was too
  large to include, the export still generated the earlier experiments'
  reports first, using memory and time, and only then refused. It now refuses
  straight away with the same "too large" message.

## v2026.11.39

### Fixes

- Installing and managing bioAF now checks the server's own Python before
  changing anything. `./install.sh`, `./bioaf setup`, `start`, `restart`,
  `build`, `update` and the update agent stop with a clear message and
  installation guidance when `python3` is missing, cannot run, is older than
  3.10 or lacks part of its standard library. Before, the prerequisite check
  passed without Python and the command failed partway through. `help`,
  `status`, `stop`, `logs` and commands that run inside the backend container
  still work without it.
- When the update agent cannot start for this reason, it leaves pending
  updates and the last update status untouched and explains why in
  `sudo journalctl -u bioaf-update-agent`.
- `./bioaf help` and its version errors now show release versions in the
  current `YYYY.M.N` form (for example `./bioaf update 2026.11.21`) instead of
  old `0.8.1`-style examples. Older version pins are still accepted.

### Upgrade notes

- Servers whose `python3` is older than 3.10 (for example Ubuntu 20.04,
  Debian 11, RHEL 9 or Amazon Linux 2023) need Python 3.10 or newer before
  updating. Installing the distribution's `python3` package does not raise
  it there: install a newer interpreter (for example `python3.11`) and link
  it as `/usr/local/bin/python3`, then restart the update agent. On such a
  server the update stops before the services change and reports
  "encryption key bootstrap failed"; the update log names the Python problem
  and these steps.

## v2026.11.38

### Fixes

- Notifications, activity feed entries and internal events now go out only
  after the change they describe has been saved. Before, an upload, work node
  launch or stop, notebook idle stop, pipeline completion or failure, run
  review, reference deprecation, budget or quota alert, environment build,
  auto-run budget stop, validation study error or ingest notice could be
  announced before it was saved, so a link in the notification could open an
  out-of-date page, and a change that failed to save could still notify people.
- An environment rebuild no longer creates cascade pipeline versions before
  the rebuilt environment is saved as ready.
- When a notebook launch or headless notebook run is refused for exceeding a
  compute quota, the refusal is now kept in the audit log alongside the quota
  warning, as pipeline launches already did.

## v2026.11.37

### Fixes

- In the experiment Agent Review form, clicking the "HTML report" column
  heading now toggles HTML reports for all included runs instead of
  deselecting the first run.

## v2026.11.36

### Fixes

- Refuse Agent Review requests when the active LLM provider cannot run reviews
  (self-hosted Gemma). The request now fails with an explanation instead of
  leaving a review card pending forever. The assistant's review tool follows
  the same rule.
- On startup, fail Gemma reviews that earlier releases accepted but never ran,
  so their cards show a clear failure and new reviews are no longer blocked.
- LLM settings no longer claim Agent Review still works when Gemma is the
  active provider.
- Agent Review requests now accept only the requesting organization's own runs
  and experiments, and an experiment review can include only that
  experiment's runs.

## v2026.11.35

### Custom pipelines

- Fix pipeline versions created automatically by an environment rebuild losing
  their QC settings. They now keep the source version's QC template and QC
  config, so later runs show the same QC dashboard layout as before the
  rebuild, and reference variables keep their category, so the launch picker
  stays limited to it. Versions created by earlier releases are not changed:
  their runs use the default custom QC layout and offer every reference
  category. The New Version form pre-fills from such a version without these
  settings, so re-enter them there to restore them for future runs.
- Operators can list the affected versions, the runs that used them, and those
  runs' QC dashboards with the read-only
  `python -m app.cli.assess_cascade_qc` command. It changes nothing.
- A pipeline version can no longer use an environment from another
  organization: it is rejected like an environment that does not exist. An
  environment rebuild now creates new versions only for pipelines in its own
  organization.
- **Rebuild** on the Pipeline Templates page now starts building the new image,
  as its confirmation says. Before, it only added a draft build that also had
  to be built by hand. If the build cannot start, the draft is kept and you
  are told to use **Build** on it.

## v2026.11.34

### Custom pipelines

- Fix custom pipeline runs that finished as completed but never saved their
  outputs. When the results bucket was not set directly (for example, when it
  is derived from a `bioaf-raw-<name>` raw bucket), the run skipped the upload
  while the run page looked for outputs in the derived bucket. Runs now upload
  to the same output location the run page collects from, for experiment and
  project runs alike. This does not restore outputs from earlier runs that were
  never uploaded; relaunch those runs.
- A custom pipeline launch on a GCS or S3 install with no results bucket is now
  refused before anything is submitted or recorded, instead of starting a run
  whose outputs would be lost.
- If a run's outputs cannot be uploaded, the run fails with "pipeline outputs
  could not be copied to ..." rather than completing without them. A pipeline
  that had already failed keeps its own exit status.
- On an install whose storage is NFS, a custom pipeline launch is refused before
  anything is submitted. Pipeline jobs do not have NFS mounted, so their outputs
  could not be saved.
- QC dashboards now read metrics and plots from the run's own output location.
  Project-scoped custom runs get their QC metrics and plots, whichever QC
  template they use, and installs with no results bucket setting no longer show
  an empty QC dashboard for runs whose outputs were saved. A project-scoped
  run's QC plot files are now listed under its project.

## v2026.11.33

### GEO export

- Fix **Exclude failed samples** in Export to GEO, which worked backwards:
  checking it included failed samples and unchecking it left them out. Checked
  now leaves out samples whose QC is `fail` and keeps `pass`, `warning` and
  not-yet-set QC; unchecked includes every sample. Check Readiness and Download
  Export always select the same samples. If you downloaded a GEO export
  before this release, check which samples it contains before submitting it.
- The GEO export API accepts only `qc_status_filter=exclude_failed` (the
  default) or `include_all`. Any other value, including `pass`, is now refused
  instead of being treated as "include everything".
- A sample's files in the GEO spreadsheet now come from the file's sample link,
  not from the filename. Files linked only to left-out samples are no longer
  listed. Files linked to no sample, such as a count matrix, stay listed for
  the experiment but on no sample row. Each file is listed once, even when
  several samples share it.
- GEO exports no longer list deleted files, or files whose stored data has
  been removed.
- Files without a sample link whose names match a sample (how older uploads
  were matched) are listed under **File Associations** in Check Readiness.
  Download waits until you either link each file to its sample or keep it at
  experiment level, with a reason. Both need permission to edit files. A
  project (SuperSeries) export waits on the same decisions in its experiments,
  rather than leaving those experiments out of the archive.

### Updating

- Shortly after an updated bioAF starts, it reports which experiments have
  files waiting for that decision. The counts are in
  `update-status/schema-upgrade.json` and the file details in a private report
  in `backups/`. The report runs in the background: it never stops an update
  or delays bioAF starting, and only the affected GEO downloads wait. Resolve
  them from each experiment's Export to GEO, Check Readiness.

## v2026.11.32

### Security

- Keep Work Node detail and Stop inside the caller's organization. A node in
  another organization now answers "not found", exactly like a missing one, so
  its owner, SSH address, and instance details are no longer readable from
  outside the organization, and an administrator can no longer stop it.
- Listing everyone's Work Nodes and stopping another user's node now require
  the `users:deactivate` grant in an API key's scopes as well as in its role.
  A key without that scope sees and stops only its own nodes. Signed-in users
  are unaffected.

## v2026.11.31

### Fixes

- Show the Work Nodes link in the Workbench menu only to users who can view
  Work Nodes. It previously followed notebook permission, so users with
  notebook access but not Work Nodes access (including the built-in Bench
  role) saw a link that sent them back to the dashboard, and custom roles with
  Work Nodes access but not notebook access had no link.

## v2026.11.30

### Fixes

- Notebook sessions no longer fail after five minutes while a new node is still starting or the notebook image
  is still downloading. A launch now stays "starting" until its notebook container is ready and has an
  address, fails early only for a definite error, and otherwise fails after 30 minutes with the last cause
  observed. A brief "Unknown" pod state is no longer treated as a failure.
- Stopping a notebook session can no longer be overwritten by a launch result that arrives later; a stopped
  session previously could show as failed five minutes after it was stopped.
- A notebook session that fails, stops or never starts no longer leaves its pod and LoadBalancer running.
  A background pass deletes them every minute, after checking that they belong to the session, and keeps
  retrying until they are confirmed gone. It also cleans up such leftovers from earlier sessions. A session
  that failed while running has its outputs saved first.
- Stopping a notebook session never deletes it while its work is unsaved: if saving the home directory or
  outputs fails, the session's pod is kept and the save is retried first. bioAF also checks that a pod belongs
  to the session before running any command in it, and refuses to start a session when it cannot confirm
  which cluster the session would run on.
- Stopping a notebook session now saves its home directory. The save previously failed silently on every stop
  because it ran in a container without storage access, so files outside the git repository were lost. The
  restored home is owned by the notebook user, and retrying a stop no longer registers the same outputs twice.

## v2026.11.29

### Terminal access

- Pipeline run details (catalog and custom runs, while running) and Jupyter or RStudio session details
  (while running or idle) have a **Terminal instructions** section. **Show instructions** first checks with the
  cluster that the recorded workload still exists, belongs to this run or session, and has its main container
  running. It then gives a `kubectl exec` command to run on your own computer and a first-time setup guide for
  this installation's cluster. Requires `notebooks:launch` and a compute backend that supports exec. API keys
  cannot request instructions.
- The command always names an explicit cluster context, namespace, pod and container, so it does not depend on
  your current kubectl context. On GKE the setup guide uses the region or zone the cluster was deployed in, not
  the installation's default region. On EKS the kubeconfig alias includes the AWS account, region and cluster
  name.
- A collapsed **Connection details** section lists the exact workload, pod, container, namespace and cluster
  context, each with a short definition.
- Refusals say what to do: refresh the details when the workload is no longer running, try again when it has
  not started running yet or the cluster could not be reached in time, or ask an administrator when bioAF's own
  cluster access or setup is the problem. Simulated compute mode offers no terminal instructions.
- Each request writes a `connection_command_generated` audit entry naming the run or session, workload,
  namespace, container and cluster context. It records that instructions were shown, not that anyone connected.
- Open notebook session details stay current, so a session stopped elsewhere loses its instructions.

### Compute

- Cluster status, the stack view's cluster detail and the daily compute cost estimate now read the GKE cluster
  at its deployed location instead of the installation's default region. Installations deployed before bioAF
  recorded that location find it once, by listing the project's clusters across all locations, and record it.
  This needs bioAF's Google Cloud identity to be allowed `container.clusters.list`; otherwise an administrator
  re-applies the compute stack.
- When the cluster cannot be read, the Cluster Status card stays on screen and says why, and the daily cost sync
  keeps the day's existing compute estimate instead of recording $0.

### Fixes

- Orphaned clusters from a failed deploy or teardown are recorded at the cluster's real location, and an
  orphaned cluster is treated as already gone only when Google Cloud confirms it no longer exists. A cluster
  whose check is refused or fails, or whose location is unknown, is shown in the deployment recovery dialog as
  "could not be checked", with the reason. **Clean up all** skips it, and it stays visible beside a resumable or
  still-provisioning deployment.

## v2026.11.28

### Webhooks

- Webhooks now reach only public HTTPS receivers by default. Private, loopback, link-local and cloud metadata
  addresses are refused when a subscription is saved, tested, replayed and delivered, and the address is checked
  again at connection time. An operator can allow specific internal receivers per organization with
  `BIOAF_WEBHOOK_INTERNAL_DESTINATIONS`. A refused address is explained beside the address field, with a
  different explanation for a blocked, an incorrectly formatted, and an unreachable address. A failed delivery
  records a short error code instead of the receiver's response.
- The webhook screen names events and delivery states in plain words ("Experiment status changed", "Delivery
  stopped after repeated failures"), with the technical identifiers still shown, and "Replay" is now "Send
  again".
- All eight webhook events now carry the documented fields, including the experiment's and sample's external IDs,
  and are sent only after the change is saved. An event from a change that was rolled back is never sent.
  Experiment and sample events now come from every place those records change, including bulk import, sample
  sheet writeback and the Integration API.
- `file.registered` and `file.ready` are now sent for uploads, pipeline outputs, fetched public data, notebook
  and session outputs, QC plots and the plot scanner. `file.ready` is sent once, when the stored file is confirmed
  complete (and its checksum verified, when one is expected).
- `./bioaf register-outputs` sends the same webhook events as the server and exits with an error, naming the
  affected files, when an event could not be recorded or an output matches more than one older file record. Its
  summary counts new files registered and existing files made ready separately.

### Files

- Files can carry an external ID (your LIMS or sequencing provider's identifier), set at upload or output
  registration and shown in the file details.
- When an expected MD5 is known (stated at upload, or listed in a fetchngs samplesheet), bioAF checks it against
  the stored file on S3, GCS and NFS in a background worker, retrying storage errors on a fixed schedule. File
  details show the result in plain words with the supplied and stored checksums side by side, progress, and a
  failure reason with "Check file again"; how the checksum was computed and the storage location are under
  Technical details. The uploader is notified when a check fails ("File verification failed" notification
  setting).
- On NFS, a file being verified is first copied to a protected, read-only location that pipelines and uploads
  cannot change, and that copy becomes the file's stored location. Verification on NFS needs
  `BIOAF_NFS_PRODUCER_UIDS`; see the deployment guide.
- `BIOAF_FILE_VERIFICATION_CONCURRENCY` (1 to 8, default 1) sets how many verifications each backend runs at once.

### Validation studies

- A validation study waits for its fetched FASTQs to pass checksum verification before analysis, and stops with a
  clear error (not a "missing data" classification) when one fails. The analysis runs on exactly the verified
  inputs of the selected samples, never an unselected sample or an earlier download.

### Reproduction

- Reproducing a pipeline run uses the input files the original run recorded. Files linked to a sample afterward
  are ignored, and a recorded input that is no longer available is never replaced. When original files are
  unavailable, the run page names the affected samples and offers "Run with remaining samples", which excludes
  those entire samples (a sample that lost one lane is not run on the rest). A run whose inputs were not
  recorded cannot be reproduced exactly.

### Fixes

- One organization can no longer claim another organization's unclaimed experiments or samples by ID.
- The notebook register-outputs endpoint accepts only the session's own storage location and only sessions of the
  caller's organization.
- The plot scanner files each image under the organization that owns its experiment or run.
- A notification addressed to a specific user reaches only an active user of the same organization.
- Every user can read, mark and delete their own notifications and set their own notification preferences
  (Profile > Notifications). Before, only administrators could, so notifications sent to other roles could not
  be read. Organization-wide notification settings remain administrator-only.

## v2026.11.27

### Installation metrics

- Add optional, opt-in installation metrics. Nothing is sent unless an admin chooses **Share installation
  metrics**. New installations make the choice on the setup wizard's Organization Name step, with neither
  option preselected. On existing installations, admins who can configure the installation are asked on
  entering the app until one of them saves a choice. Reports carry only a random installation ID, the UTC
  reporting date and release versions, for setup completion, first observation and successful upgrades. They go to PostHog (US Cloud)
  with IP addresses discarded and location lookup disabled. See
  [Installation Metrics](docs/installation-metrics.md) for the full field list, the 12-month retention, and
  how to request deletion through [privacy@bioaf.co](mailto:privacy@bioaf.co).
- Add **Settings > System Settings** to view, change or withdraw the choice and see the installation ID.
  Withdrawing cancels every report still waiting to be sent.
- `./bioaf update` records each update as an operation (ID, original start and source version, completion)
  in `host-state/deployments.json`, keeps it across retries of the same target, and finishes an interrupted
  update to the running target with its readiness checks instead of skipping it.
- Add `BIOAF_INSTALL_METRICS_DISABLED`, `BIOAF_POSTHOG_PROJECT_TOKEN` and `BIOAF_POSTHOG_HOST` host settings,
  and `./bioaf reset-install-metrics-identity --confirm` to give a deliberate copy of an installation its own
  identity.

## v2026.11.26

### Documentation

- Rewrite the README, user guides, workflow guides and API reference to match current behavior, and add
  Current Architecture, Configuration, Development and Data Exports pages.
- Replace the architecture diagram and logo, and add PNG exports.
- Add proposed architecture decisions ADR-070 through ADR-074: Organization ownership as an
  authorization boundary, a single serving process with owned background work, safe database upgrades
  and recoverable restores, run-owned storage with pipeline parameters as data, and a bounded
  data-export architecture. The decisions index records which parts of ADR-004, ADR-005, ADR-021 and
  ADR-036 they supersede.

## v2026.11.25

### Security

- Update Next.js to 15.5.29 and the frontend's DOMPurify, sharp, fflate, source-map-js and Handlebars to their
  patched releases, closing the critical and high advisories reported against the frontend.
- Turn off Next.js's unused server-side image optimizer and leave its native image library out of the frontend
  image, which is about a third smaller.
- Keep local environment files, Terraform state, database dumps and build caches out of image builds.
- Database backup and restore failures now show a reference to look up in the server log instead of the
  database tool's raw output, which could contain research data. Only one backup and one restore run at a time,
  a backup never replaces an existing one of the same name, and dump files are private and removed when the
  operation ends.
- Database backups record a checksum when they are made, and a restore checks it, the backup's size, free disk
  space (including room on the database disk, which the backend now sees read-only) and archive readability
  before touching any database, and stops the import if the database disk runs low. A restore now succeeds or fails as a whole: an
  import error no longer opens a review of a partly restored copy. Backups made before this release are listed as
  unverified and need an explicit, audited confirmation to restore.

### Fixes

- Settings > Users shows Lock, Deactivate and Reactivate only to roles with the users:deactivate permission, and
  Delete only with users:delete, and checks again when the action is confirmed (#107).
- A notebook launched in a project now records that project, and one launched for an experiment records the
  experiment's project, so its outputs and Recreate keep it (#103). Notebook and work-node launches refuse a
  project, experiment or template version from another organization, or an experiment outside the chosen
  project, before anything is created.
- Experiment pickers (AI Lit Review, Library filter, work-node and notebook launch, Data & Files filter and
  Associate dialog, Plot Archive, glossary scans) now search by name and page through every experiment instead of
  stopping at the first 100 or 500 (#104, #105). Deleted experiments no longer appear in experiment lists unless
  the deleted status is chosen.
- Backup & Recovery shows the restore review's Accept and Reject as soon as a restore is ready, instead of only
  after the page is reloaded.

### Updates

- `./bioaf update`, `build` and `setup` now run one at a time and record which backend and frontend images run
  now and which ran before (`host-state/deployments.json`), so an interrupted update is reported by the next run.
  `./bioaf build` no longer changes the deployed version when the build fails (#110).
- Before pulling or building, the updater removes bioAF images no generation uses and the oldest updater
  backups beyond the two newest of each kind, reports a build cache over 5 GiB, and stops if the disk would fall
  below its floor (#110). The images that ran before keep their own tag (`local_tag` in the record), so a
  rebuild of the same version cannot remove them, and setting `BIOAF_IMAGE_TAG` to that tag rolls back.
- The update agent's log (`host-only/agent.log`) rotates at 10 MiB, keeping two older files.

## v2026.11.24

### Data exports

- Experiment and project exports now contain the actual contents of every selected file. Previously
  each data file in the archive was an empty placeholder.
- Archives use a new, collision-free layout. An experiment export's root folder is
  `experiment_<uuid>_<name>/`, with each data file at `results/<file-uuid>/<filename>` (FASTQ files
  under `raw/`). A project export's root is `project_<uuid>_<name>/`, with each experiment under
  `experiments/` and files that belong to the project but to no experiment at the project root. Two
  files with the same name, or two experiments whose names look alike, no longer overwrite each other.
- Exports and their size estimates now include files linked to an experiment through its samples and,
  for projects, files attached to the project itself. Each file appears once. Deleted files are left
  out. A project estimate's per-experiment rows follow the same assignment, so its total can exceed
  the sum of the rows.
- An export whose files include one with missing or deleted stored contents now fails with a message
  naming the file, instead of producing an incomplete archive. The same applies when a requested
  provenance report cannot be generated: the export fails rather than leaving the report out.
- Exports run one at a time per installation. While one is in progress, another request is refused
  with "Another data export is in progress"; try again in a few minutes.
- Exports have limits: 2 GiB of source files, 10,000 files, and 10,000 experiments per project.
  A requested provenance report is also limited by how much history and metadata it covers. Over
  any limit, the export is refused with a message naming the limit and suggesting a smaller export
  (leaving out FASTQ files or the provenance report, or exporting one experiment at a time).
- An export is refused when the server's disk would drop below a safety margin (the larger of 3 GiB
  or 10% of the disk). Exports are built on disk rather than in memory and streamed to the browser.
  A download that stops receiving data for 60 seconds, or runs longer than 30 minutes, is closed.
- Downloaded archives are named after the experiment or project (`<name>_export_<timestamp>.zip`),
  including names with non-English characters.

### Download links

- "Get Download Link" now reports how long the link actually stays valid ("expires in 23.99 hours"
  rather than always "24 hours"). On AWS, a link is never issued for less than one hour: if the
  server's credentials are about to rotate, the request is refused and you can try again later or
  download directly.
- Each download link points to its own uniquely named object. Exported files behind links are
  removed 48 hours after they are created on every storage backend (previously only on Google Cloud,
  after 24 hours, which could be before a link expired).
- Signed links are not available on NFS storage; choose "Download Now" there.

### Operators

- Two new settings, both optional: `BIOAF_EXPORT_TRANSFER_STALL_SECONDS` (default 60) and
  `BIOAF_EXPORT_SIGNED_MIN_TTL_SECONDS` (default 3600). Export scratch space lives under
  `/tmp/bioaf-exports` in the backend container.
- The storage Terraform for GCP and AWS adds a lifecycle rule to the config-backups bucket that
  removes old versions of exported files (under `exports/`) one day after they are replaced or
  deleted, and on AWS clears the delete markers left behind. Nothing else in the bucket is affected.
  The rule takes effect the next time the storage Terraform is applied. Google Cloud's soft-delete
  retention still applies after that.
- nginx's client send timeout is now set explicitly to 60 seconds on API routes (it was already the
  default).

## v2026.11.23

### Updates

- The update agent now treats every file in `update-requests/` as untrusted. A trigger is read once
  without following links and must be a regular JSON file with a `version` like `1.2.3` (optional
  integer `upgrade_id`, optional string `requested_at`); anything else is removed without running an
  update, and its name is never logged.
- `update-status/current.json` is now written by both `./bioaf update` and the agent as one complete
  JSON record, staged in the private `host-state/` directory and renamed into place at mode 0644. A
  link planted in `update-status/` is replaced, never written through. A new `update-status/` is
  created at 0755 whatever the umask, so the backend can always read it.
- The agent's log moves from `update-status/agent.log` to `host-only/agent.log` (directory 0700, file
  0600, never mounted into the backend); an existing one readable by others is tightened. If it cannot
  be used safely the agent logs to its service output (`sudo journalctl -u bioaf-update-agent`) and
  keeps processing updates. The old file is no longer written and can be deleted.
- `./bioaf setup`, `start` and every update (including one started from an older release) now bring
  the `bioaf-update-agent` systemd unit to this release's version: verified with `systemd-analyze`,
  reloaded, restarted, and restored if the agent does not stay up. A unit you changed is left alone
  and reported; add `# bioaf-managed: operator` to keep managing it. An agent running older code is
  restarted. bioAF pauses the agent first and goes ahead only if it is between polls, so no update can
  start and then be cut off by the restart. While the agent is running an update nothing changes;
  the same steps run once that update has finished (`sudo journalctl -u bioaf-update-agent-activation`
  shows the outcome).
  `setup` now configures the agent after any `--version` checkout.

### Installers

- `install-aws.sh` now accepts `--region VALUE` and `--ssh-cidr VALUE` as documented (the `=` forms
  still work) and rejects missing, malformed or unknown options before doing anything. The region
  (from the flag, your AWS configuration or the prompt) and the SSH range are checked before use.
- If `install-aws.sh` cannot detect your public IP address (including a lookup that fails partway)
  it now stops before creating anything and asks for `--ssh-cidr`, instead of opening SSH to every
  address. An explicit `--ssh-cidr 0.0.0.0/0` still works. When it
  reuses an existing security group it lists any broader SSH rules that group keeps.
- `install-gcp.sh` rejects unknown options.
- Both installers, run as `curl ... | bash`, download their helper files and never use files from
  the directory you run them in. A helper that fails to download completely stops the install. To
  install a release instead of `main`, pass the same ref with `--ref` (or `BIOAF_INSTALLER_REF`); see
  "Pinned installer versions" in the deployment guide. Installers from v2026.11.22 and earlier ignore
  `--ref`. It covers only the installer's helpers: the automatic setup on the VM still uses `main`.

## v2026.11.22

### Logging

- The backend now writes each log record as one JSON object on one line of stdout (`time`, `severity`,
  `logger`, `message`, and `exception`, `stack` or `fields` when present), in development as in
  production. Tracebacks and multi-line or hostile text stay inside their record. Records from
  background jobs that were previously dropped (Kubernetes connection, cluster quota, orphaned
  resources, run output location, and the work-directory and validation-fetch reapers) now appear.
- Each backend record is now ingested into Cloud Logging once. `BIOAF_LOG_DELIVERY` selects the one
  path: `stdout` (the default in both Compose files; the VM's Ops Agent ships the backend's output) or
  `direct` (the backend ships to Cloud Logging itself, for hosts where nothing collects container
  output). Before, GCE installs sent every backend record twice, through the agent and through an
  automatically attached direct handler. A manual install that relied on that automatic handler and
  runs no collector must now set `BIOAF_LOG_DELIVERY=direct`.
- Redaction now covers the live JWT signing key, the Slack client and signing secret slots, each
  encryption key and the database password, as well as the SMTP password, in messages, tracebacks
  (including the first one written) and structured fields. A record that cannot be formatted or
  sanitized is replaced by a fixed "log record withheld" line. Request logs no longer include
  headers. Organization credentials stored in the database, Uvicorn's own output, other containers
  and nginx's access log are not covered; see the deployment guide's Logging section.

### Updates and setup

- `./bioaf setup`, `start` and `update` (including retries, and updates started from an older
  release) install a new Ops Agent config before the services restart. It parses the backend's JSON
  lines, so severity, logger and fields become Cloud Logging fields. The previously shipped config is
  replaced automatically after the agent validates the new one; if the agent does not come back, the
  previous config is restored. An agent config you changed yourself is left alone and the command
  stops, saving the new config to `host-only/` for you to merge, or add `# bioaf-managed: operator`
  to keep managing it.
- In `direct` delivery these commands install no agent, and stop if an agent config would also ship
  container logs. A config you have checked can be marked with `# bioaf-log-delivery: no-container-logs`.

## v2026.11.21

### Configuration

- `BIOAF_COMPUTE_MODE` is now required by the backend and has one meaning
  everywhere. `local` simulates the compute, notebook, storage and work-node
  adapters; `kubernetes` (or the alias `k8s`) contacts their real backends;
  `slurm` is still accepted as a legacy value. Case and surrounding spaces no
  longer matter, so `K8S` or ` Kubernetes ` work. `LOCAL` or a padded `local`
  now selects simulation; before, those spellings silently selected real
  execution. Empty or unknown values stop the backend with a message naming
  the setting and the accepted values, instead of selecting real execution.
- Installs using the bundled `docker/docker-compose.yml` need no change: an
  unset or empty mode still means real backends (now spelled `kubernetes`).
  Manual development, custom launchers, and Alembic or CLI commands outside
  Compose must set the mode, for example `BIOAF_COMPUTE_MODE=local`. The
  development Compose file and `.env.example` now set `local`.
- The backend logs its effective configuration once at startup:
  `Compute configuration: mode=... simulation=... active_compute_stack=...`.
- Setting `BIOAF_COMPUTE_MODE=slurm` alone no longer starts SLURM job-status
  polling. Polling runs only when the initialized compute stack is SLURM and
  the mode is not `local`. SLURM itself remains unavailable.

### Updates

- The backend checks its settings before upgrading the database. Rejected
  settings stop the container with a configuration message, rather than
  starting in maintenance with database-retry advice.
- `./bioaf update` checks the new release's settings before switching to it.
  A rejected check leaves the current release and its pinned image tag
  running, records the "Checking backend configuration" step as failed, and
  asks you to correct `docker/.env` and run the same update again. The update
  page shows the new step.
- Retrying an update to a release that is already installed now applies the
  current `docker/.env` to the services before upgrading the database, so an
  update that stopped on a bad setting recovers once the setting is corrected.
- `./bioaf migrate` checks settings first and, on a configuration problem,
  says so and explains how to recreate the backend with the corrected value.

## v2026.11.20

### Fixes

- Pipeline run reviews are scoped to your organization. A run in another
  organization, or one that does not exist, answers "not found", and a review's
  sample verdicts must name samples that belong to that run. Any bad, malformed
  or out-of-range sample reference, or more sample verdicts than the run has
  samples, rejects the whole review before anything changes.
- The run review panel no longer fails when a review has no recorded reviewer.

### Developer

- The internal API schema is exported offline to
  `backend/contracts/internal-openapi.json`
  (`python -m app.cli.export_openapi`), and frontend transport types for user
  summaries, project detail, notebook sessions, the provenance graph and run
  reviews are generated from it (`npm run contracts:generate`). CI fails when
  either is out of date. The export ignores inherited `BIOAF_*` settings and
  `.env` files, so it needs no configuration.
- Frontend shared types are split into domain modules under
  `frontend/src/lib/types/`; `@/lib/types` keeps every existing name.
- Three shared backend helper modules are held to a strict per-module mypy
  gate.

## v2026.11.19

### Data exports

- Experiment and project exports behave the same way. Closing the export
  dialog, or moving to another experiment or project, stops waiting for any
  export still in progress: a late answer no longer appears in the next
  dialog, and a download you cancelled is not saved.
- Get Download Link is available only when your storage can make download
  links. Otherwise it stays visible but disabled, with the reason, and the
  advice for exports over 1 GB no longer recommends it. Download Now always
  works.
- A download link shows how long it lasts only when the server says so; it no
  longer always claims 24 hours. A missing or unusable link is reported as a
  failure instead of "Download started".
- If copying the link fails, the dialog says so and the link stays on screen.
  A failed export can be retried with Back.

### Experiments

- Moving from one experiment to another no longer carries over the previous
  experiment's samples, edits, selection or errors.
- If the experiment cannot be refreshed after a change, the page keeps what it
  showed and says it may be out of date.

### Notebooks and work nodes

- Choosing a different experiment or workbench template while the previous
  choice is still loading no longer shows the earlier files or version.
- Launching sends one request however fast Launch or "Launch anyway" is
  pressed.
- A work node that is still provisioning no longer blocks launching another.
  Each launch keeps its own progress or error message.
- A recreated session or work node keeps its saved template version.
- Launch Session, Recreate and the launch buttons need notebooks launch. Without
  it they stay visible, disabled, with the reason, and your sessions are still
  listed.
- The notebook image (used by JupyterHub and RStudio) builds again. Every build
  since 2026-08-31 failed about 40 minutes in, while checking the single-cell
  file reader, so JupyterHub and RStudio showed "build failed".

### Custom pipelines

- An unsaved new version or name edit is no longer lost when the page reloads
  after deprecating a version or saving the name.
- Create Version sends one request however fast it is pressed.

### Setup

- Verify, Create Admin Account and Save & Validate each send one request
  however fast they are pressed.
- Settings filled in from the installer no longer overwrite a project ID,
  organization slug or role you typed while they were loading.

### Infrastructure

- Infrastructure actions now require the matching permission. Teardown,
  destroying storage, component and cluster changes, and cancelling an image
  build need infrastructure configure. Deploying, checking or applying
  infrastructure updates, deploying or updating storage, cleaning up or
  dismissing an orphaned resource, and recovering a deployment need
  infrastructure deploy. Initializing infrastructure and abandoning a running
  operation need infrastructure create. Auto-ingest settings need pipelines
  configure. Buttons you cannot use stay visible, disabled, with the reason.
- Cleaning up or dismissing a single orphaned resource, and deploying or
  updating storage, now require infrastructure deploy on the server as well.
  They previously needed only view access.
- If the infrastructure status cannot be read, the Components page says so
  with Retry instead of offering to deploy.
- Opening the Components page without infrastructure view, for example by its
  address, says your role does not include that permission instead of
  reporting a loading failure with Retry.
- Recent operations and the cluster configuration each say when they could
  not be loaded, with Retry. A failed refresh keeps what was shown and says
  it may be out of date, and retrying the cluster configuration keeps your
  unapplied changes.

## v2026.11.18

### Pipeline reports

- Pipeline reports, QC summaries and provenance details can no longer run
  scripts in your browser session. Text written by a pipeline or entered as
  metadata is shown as text.
- Markdown reports from custom pipelines show headings, lists, emphasis, code
  and links. Embedded HTML is not shown, images are not loaded (their
  description is shown instead), and only web, email and in-page links are
  clickable.
- HTML reports (Nextflow and custom) run in an isolated frame. Charts, tables,
  tabs and in-report links work as before, but the report cannot read your
  session or change the page around it.
- Markdown reports no longer end with stray script text.
- QC summaries keep their bold values. Anything else in a summary, such as
  link or image syntax, is shown exactly as written.
- The provenance preview shows names, filenames and other details exactly as
  recorded, without turning them into links, images or headings.

### Forms and dialogs

- New Project, Add Sample, Edit Sample, Bulk Edit, Create Sample Batch and
  Add GitHub Repo can be submitted with Enter. A second Enter or click while
  saving no longer creates a duplicate.
- Every field on these forms has a visible label. In Edit Sample, each custom
  field is now labelled with its own name.
- Errors on these forms, and a failed reference upload, are announced to
  screen readers.
- Escape closes only the dialog on top: a confirmation opened from another
  dialog no longer closes both, and a dialog that is still working keeps
  both open.
- Keyboard focus stays inside an open dialog while it is working and after a
  request fails.
- Dismissing a paper, reversing a dismissal and dismissing several papers now
  say when they fail. The dialog keeps what you entered so you can try again.

### Lists, tabs and detail pages

- Projects, experiments and reference data share one loading, empty and error
  presentation. A failed load is never shown as an empty list.
- The experiment and pipeline run lists share the same paging controls, with
  "Showing a–b of n" and the page number.
- The experiment and reference detail tabs can be used with the keyboard: the
  arrow keys, Home and End move between tabs, and Enter or Space opens one. On
  narrow screens the tabs scroll sideways instead of running off the page.
- Work node actions, messages and selection colours now match the rest of the
  app. A failed launch is announced, and a GitHub repo can be added with Enter.

### Fixes

- File sizes are shown the same way as before on every screen. A negative or
  invalid size shows the screen's usual placeholder instead of "NaN
  undefined". Very large and sub-byte sizes no longer show "undefined".
- Records with no creation time show the not-set placeholder instead of
  1 January 1970. An unreadable time no longer shows "Invalid Date".
- A run duration is never negative.

## v2026.11.17

### Pipeline launch

- Pipeline parameters now reach Nextflow exactly as entered. A value containing
  shell characters, quotes, a leading dash or text such as `--outdir` is passed
  as that parameter's value instead of being run as a command or read as
  another option.
- Parameter names must start with a letter or underscore and contain only
  letters, digits, `_`, `.` or `-`; a launch with any other name is refused at
  review and at launch with an explanation.
- `outdir` and `input` are set by bioAF for every run and can no longer be
  supplied as parameters. Each run writes its outputs to its own results
  location.

### Pipeline outputs

- Completed runs collect their outputs from their own results location only.
  An older run that recorded a different output location is skipped with a
  warning instead of collecting data from elsewhere.
- Outputs of custom pipelines started from a project (not an experiment) are
  now collected from where the pipeline wrote them.
- Local and NFS installs now register pipeline outputs; previously they found
  none.

### Files

- Files whose names contain `?` or `#` can be downloaded, previewed and used as
  inputs on every storage backend. Previously the part of the name from that
  character on was dropped, so the file could not be found.

### Storage cleanup

- Cleanup of failed runs' working files deletes only that run's files; a run
  numbered 1 no longer shares a prefix with runs 10 or 100. Cleanup actually
  runs now (it had been failing silently).
- Cleanup of stopped validation studies checks every file it would delete
  first. If any file lies outside the fetch run's own output location, nothing
  is deleted and the study is flagged for review. An interrupted cleanup is
  finished on a later pass, and a retry in between returns to the approval
  step instead of reusing deleted data.
- Retrying a stopped validation study and cleaning up its downloads can no
  longer happen at the same time: a study retried while cleanup is starting
  keeps its data, and cleanup that has begun is always finished rather than
  undone, even when storage reports an error for a delete it may have carried
  out.

### Notebooks, custom pipelines and work nodes

- Files whose names contain spaces, quotes, `$`, backticks, brackets, `*`, `?`,
  `#`, newlines or other special characters are copied into notebooks, custom
  pipelines, cellxgene and work nodes as exactly that file. Previously such a
  name could run a command or copy a different file, and on GCP a name with
  `[`, `*`, `?` or `#` followed by digits stopped the run before it started.
  On GCP, such files are checked against the stored checksum before use, and a
  failed download leaves any existing file in place.
- Custom pipelines on AWS copy all of their outputs (previously the copy failed
  when there was more than one output file).
- Custom pipelines on GCP copy every output exactly as named, including names
  with brackets, `*`, `?`, names ending in `#` and digits, and hidden files
  (previously such a name could copy a different file, be skipped, or be
  stored under a shorter name). Google Cloud Storage cannot hold a name with
  a line break or carriage return: such outputs are listed in the run's log,
  everything else is copied, and the run fails.
- A custom pipeline whose outputs could not be copied to storage now fails
  instead of being reported complete; a pipeline that already failed keeps its
  own exit status.
- On NFS storage, a session whose storage root is not mounted now reports that
  instead of appearing to save.

## v2026.11.16

### Pipeline launch

- The launch review now refuses an experiment, project, or run to resume from
  that does not exist or belongs to another organization, instead of
  previewing a sheet for it. The page explains that something the launch
  refers to could not be found, keeps Launch disabled, and offers Check again.
  Launching with such a reference is refused with the same message instead of
  failing with a server error.
- Opening a launch for an experiment that cannot be found no longer also shows
  a "Samples could not be loaded" outage message; the not-found explanation
  covers it. Server and network failures still show the outage message.
- A sample selection that includes samples from outside the experiment is now
  blocked at review, as it already was at launch, rather than previewing the
  remaining samples.
- The review now shows the pipeline's catalog defaults (for example a default
  strandedness) in the samplesheet, matching what the launch submits.
- A file linked to a sample can only reach a samplesheet, the review, or the
  run's recorded inputs if it belongs to your organization.
- The samplesheet shown at review, the one submitted to the pipeline, the
  run's recorded copy, and the sample names QC matches against now all come
  from one build of the sheet, so they cannot disagree.

### Experiments

- Creating an experiment with a project, template, or naming profile that does
  not exist or belongs to another organization is now refused with "not
  found", instead of linking it (and showing its name) or failing with a
  server error.

### Provenance and QC

- Project provenance (the graph and the report) lists only your
  organization's experiments, samples, runs, references, and snapshots, even
  where an older record links another organization's data to the project.
- A run report no longer shows a run from another organization as the run it
  resumed from.
- QC dashboards no longer show another organization's project name when a
  run's stored project belongs to someone else; the dashboard itself still
  opens.

## v2026.11.15

### Literature Sources

- Literature Source settings now govern real outbound traffic. Every request
  to a source is paced at that source's rate, including both PubMed calls per
  search, retries, OpenAlex paper lookups, Europe PMC full text, and
  connection tests. A saved rate override changes that rate.
- Literature Searches, AI Literature Reviews, and connection tests share each
  source's request allowance. When a source answers "too many requests", every
  caller waits as long as the source asks before trying it again.
- Brief source outages (rate limiting, 502/503/504 errors, dropped
  connections) are retried up to three times within the search's time limit
  instead of failing the source at once.
- A search or review stops waiting on a source when its time limit runs out,
  and records that source as failed rather than hanging.
- An ordinary Literature Search runs only the sources that are enabled.
  Asking for a disabled source is refused.
- OpenAlex is always on. It cannot be turned off, and it is always used for
  searches, AI Literature Reviews, citation searches, paper research context,
  and open-access lookup.
- A rate override can now be cleared by sending `null`. Negative, fractional,
  and non-numeric overrides are rejected.
- Semantic Scholar's default rate with an API key is now 1 request per
  second, the provider's documented starting rate.

### AI providers

- A malformed, truncated, or content-filtered response from OpenAI,
  Anthropic, or Google is now reported as a provider error. Before, it could
  appear as an empty answer, fail with an unexpected server error, or pass a
  malformed tool request to the assistant.
- Anthropic and Google timeouts now show the assistant's "did not respond in
  time" message.
- Loading a provider's model list retries brief outages before falling back
  to the built-in list. Completions and assistant turns are still sent
  exactly once, so a failure never repeats a paid request.

### Pipelines and studies

- Refreshing the nf-core pipeline registry, fetching pipeline parameter and
  samplesheet schemas, and reading GEO and ENA study data now retry brief
  outages. Existing registry entries are still kept when a refresh fails.

### Slack notifications

- Slack delivery retries only temporary failures: rate limiting (waiting as
  long as Slack asks, up to a minute), Slack server errors, and dropped
  connections. Other Slack errors, such as an archived channel or a deleted
  incoming webhook, now fail at once instead of being retried.
- A post that may already have reached Slack is still retried, so a channel
  can occasionally see a duplicate notification.

### Security and diagnostics

- A failed Literature Source connection test no longer returns the source's
  API key or request URL in its message. It shows a fixed description: HTTP
  status, rate limited, timed out, unreachable, or unreadable response.
- A failed Slack incoming-webhook delivery no longer logs the webhook URL.
- Server logs no longer include AI provider response bodies or raw
  connection error text from the provider clients or hosted Agent Review.
  They record the provider, error type, status, and whether the request
  timed out.

## v2026.11.14

### Database restore

- A restore review can no longer be accepted once its hour has run out. Before,
  a late Accept could replace the database with the expired review copy and
  lose everything written after the review ended. The Accept button stays, and
  a late Accept explains that the original database was kept.
- When the review times out, bioAF now finishes returning to the original
  database, removes the review copy, and lets a new restore start.
- While a review is open, background work pauses, and starting pipeline runs,
  deployments, notebook or cellxgene sessions, work nodes, image builds,
  imports, AI reviews, and glossary scans is refused with a message to accept
  or reject the review first. Browsing and the review controls keep working.
- A restore that cannot pause background work in time (for example, during a
  deployment) is refused before switching databases.
- If accepting or rejecting stops partway through renaming databases, bioAF
  keeps the review open and work paused, and says that an administrator must
  repair the databases, instead of reporting success.

### Auto-ingest

- Turning auto-ingest off now stops the listener, and turning it on twice
  quickly starts only one.
- A file event that fails to record no longer causes every later event to
  fail until a restart.

### Background jobs and restarts

- Starting an AI review, a glossary scan, or a lab-document import from a URL
  returns right away; the work continues in the background.
- After a restart, literature searches, AI literature reviews, lab-document URL
  imports, and PDF extractions that were cut off are marked failed, so they can
  be started again, instead of showing as in progress forever.
- Stopping a literature search stops all of its source queries.
- Storage statistics and billing sync no longer skip the remaining
  organizations after one organization fails.

### Operations

- The backend shuts down within a fixed time budget: requests get 10 seconds,
  then background work gets up to 35 seconds to finish or be stopped. The
  backend container's stop grace is now 60 seconds in both Compose files.

## v2026.11.13

### Sign-in and sessions

- Signing out, or a session expiring, now ends everything that session
  started: requests, retries, uploads, downloads, and background refreshes.
  A late answer from the previous session can no longer appear for, or sign
  in, the next user.
- A wrong password keeps you on the sign-in form with its message instead
  of reloading the page.
- Failed requests show the server's explanation (for rate limits, including
  the limit) instead of a bare error code.
- While bioAF finishes an upgrade, open pages say so and recover on their own
  when it is done.

### Lists, searches, and live status

- Searching projects, experiments, references, datasets, and the plot archive
  waits for a pause in typing, and an older search can no longer replace the
  results of the one you typed last. The file browser, audit log,
  activity feed, and other filtered lists always show the page and filters
  you chose.
- Pages that refresh on their own (pipeline runs and run detail, notebooks,
  work nodes, pipeline templates, cellxgene publications, reference imports,
  the glossary, validation studies, agent and QC AI reviews, notifications,
  infrastructure components, backups, service health, and deployment
  progress) check one request at a time and stop when you leave the page.
- When a refresh fails, the page keeps what it last showed and says it may be
  out of date, with Retry. A first load that fails says so instead of showing
  an empty list or an idle status. This includes literature search results,
  reference import progress, the glossary's AI scan and pending-review count,
  and the notebook and component image build status.

### Literature

- Stopping a watched search or AI literature review stays stopped when you
  start another. Clicking between searches always shows the results of the
  one you selected, and a watched search finishing does not take over the
  results you are reading.

### Downloads and upgrades

- Downloading a Terraform state file from Backups works: it is now sent with
  your session, which the server requires. Exports, the audit-log CSV, and run
  reports keep the server's file names and show its explanation on failure.
- Installing an update now follows only the new upgrade. A completed status
  left over from the previous upgrade is no longer reported as this one's
  outcome.

## v2026.11.12

### Assistant

- The assistant works with OpenAI models that support tool calling only
  through the Responses API (such as gpt-6.1-sol). Conversations continue
  across turns, page reloads, and reopened history.
- When the AI provider fails (rejected credentials or configuration, rate
  limiting, timeouts, outages, or an unusable reply), the chat shows a clear
  message saying what to do instead of "Unknown error", and your bioAF
  session stays signed in.
- After you confirm a plan, the assistant's next answers reflect what actually
  ran, including a launch the compute provider refused. Confirming one plan no
  longer marks other pending plans in the same chat as confirmed, and a plan
  runs at most once.
- Each confirmed step is kept as soon as it completes. If a later step fails,
  the plan card says the plan stopped partway and marks each step Done,
  Failed, or Not run. Confirm and Cancel are offered only while a plan is
  still pending, and reopened conversations show each plan's real state.
- When a confirmed step fails unexpectedly, the chat says which action failed
  without showing internal error details. Asking the assistant to add a sample
  with an ID that already exists in the experiment now says so plainly.

### Google Sheets import

- Reading a Google Sheet for column headers, sample preview, or sample import
  now gives a specific, plain message for each kind of problem: a spreadsheet
  or tab that cannot be opened, a sheet not shared with the reader account,
  the Sheets API not enabled, reader credentials that Google does not accept,
  rate limiting, timeouts, and Google outages.

## v2026.11.11

### Sample import

- Importing samples from a CSV or a Google Sheet no longer attaches custom
  field values to the wrong samples when an earlier row is rejected.
- A row that conflicts with an existing sample (a duplicate sample ID or a
  taken sequencing-batch position) is now reported as a row error, and the
  other rows still import. Before, one conflict failed the whole import with a
  server error and nothing was saved.
- A rejected row no longer leaves anything behind: no partial sample, custom
  field, new batch or audit entry.
- A custom field name longer than 255 characters is now reported as a row error
  instead of failing the whole import.
- Google Sheet sample preview and import now answer "Experiment not found" for
  an experiment that is missing or outside your organization, before the sheet
  is read.

### Notebooks

- Notebook session details, stop, sync and provenance now refuse sessions that
  belong to another organization.
- An API key without the user-management scope sees and stops only its own
  notebook sessions, even when its role could manage everyone's.

### Assistant

- When a confirmed assistant action fails with a specific reason (for example a
  conflict), the error now keeps that reason's status instead of a generic
  "action failed" 400.

## v2026.11.10

### Backend dependencies

- The backend's Python dependencies are now declared only in
  `backend/pyproject.toml` and pinned in `backend/uv.lock`. The backend image,
  CI and the benchmark workflow all install that lock with
  `uv sync --locked`, so the image ships exactly the versions CI tested.
  `requirements.txt` and `requirements-dev.txt` are gone.
- The image's locked environment is first on `PATH`: `./bioaf` commands from
  earlier releases (migrate, seed, register-outputs, rotate-encryption-keys)
  keep working unchanged, and `./bioaf build` and `./bioaf update` need no new
  tools on the host.
- Packages the backend imports directly (h5py, NumPy, botocore and others) are
  now declared instead of arriving through other packages.
- Each release commits the refreshed lock with its version, and Dependabot
  proposes backend dependency updates weekly.

### Fixes

- `alembic current` inside the backend container no longer fails with
  `KeyError: 'destination_rev'`.

## v2026.11.9

### SDKs

- Python SDK: `snapshot()` no longer drops a whole `adata.uns` parameter set
  when one of its values is a multi-element NumPy array. That value is now
  recorded as text. Scalars and single-element arrays keep their values.
- R SDK: the package now installs as a built source package and passes `R CMD
  check` without errors (one warning remains, about `Seurat::Layers`). It
  ships the MIT license file its DESCRIPTION refers to, declares `curl`,
  `methods` and `stats` (used by existing code) and the test packages `withr`
  and `mockery`, states its R 4.1.0 minimum, and documents
  `extract_seurat_metadata`.

### Continuous integration

- Pull requests now run the Python SDK tests against its built wheel, the R SDK
  tests (with Seurat) and `R CMD check` against its built package, the Bats
  suites for `./bioaf`, the installers and the update agent, and Terraform
  validation for both the GCP and AWS modules on Terraform 1.10.5, the version
  the backend image ships.
- The required Coverage Report check now fails unless every CI job succeeded.
- CI steps now run with `pipefail`, so a failing test run piped into a log can
  no longer pass its job.

## v2026.11.8

### Deployment

- Remove the unused Python deployment package (`cli/`, installed as `bioaf` with `deploy` and `destroy` commands) and the application Helm chart (`helm/bioaf/`) from the source tree. No installer, update path, or CI job used them. Supported management stays with the repository-root `./bioaf` script (`setup`, `update`, `backup`, `stop`) and the Infrastructure > Components page (compute Teardown, Destroy Storage). Older release tags still contain both for anyone reconstructing a historical install. Updating does not uninstall anything, delete cluster resources or Secrets, or change your database.

### Updates and the database

- Every database upgrade now makes a verified recovery backup first, on the host in `backups/` (`bioaf_pre_upgrade_<from>_to_<to>_<time>.dump` with a `.json` manifest). If the backup cannot be made, for example for lack of disk space, the update stops before changing anything and says why. Previously a failed backup was reported as a warning and the update carried on. Backups now stay private: `backups/` is readable only by the operator who runs `./bioaf` (0700), and every bioAF backup in it, including `./bioaf backup` dumps and earlier ones, is 0600 and owned by that operator so they can restore without root. Previously dumps were readable by every account on the host.
- The backend upgrades the database itself when a new version starts, so this protection also covers the first update run by an older `./bioaf`. Until the upgrade has completed it answers every request with an "upgrade in progress" message and does no background work; the web app shows that message, keeps any open page as it is, and resumes by itself.
- `./bioaf update` is no longer a no-op just because the new version's images are installed: if the database upgrade did not finish, running it again finishes it. Failures are recorded with the step and reason in `update-status/`, and the Settings page no longer reports an update as completed before the database upgrade has completed.
- `./bioaf migrate`, `setup` and `reset-db` use the same upgrade steps. `./bioaf backup` now checks the dump it wrote. The deployment guide has a recovery procedure.
- The backend's readiness check (`/api/health/ready`) answers 503 while an upgrade is in progress or has failed, and when the database does not answer (it used to answer 200 with an error body). Its message, and the app's message for a refused request, say the upgrade failed when it did, instead of saying it is finishing.
- Installs from before v0.15.0 whose experiments held the same sample ID more than once could not be updated at all. They now update: each of those samples gets its own ID (`<old ID>~<sample number>`) and keeps its old ID on record.

### Samples

- A sample whose ID was changed by that upgrade shows its old ID ("before upgrade") on the experiment's sample list and details, in `relabeled_from` on the sample APIs, and in the experiment export's sample manifest. Looking up a sample by such an old ID through the integration API answers 409 with the candidates (each sample's current ID, following any later rename) instead of picking one. No sample can take such an old ID again: creating, bulk-creating, renaming or claiming a sample with it answers 409 with the candidates and a plain explanation ("Sample ID “DUP” previously identified multiple samples and cannot be reused..."), which the app shows; CSV and Google Sheet imports skip that row with the same explanation, and accession imports and file ingest leave it out.
- Moving a sample to a different sequencing batch no longer fails with a server error when the new batch already has a sample in position 1.

### Fixes

- Records whose creation or update time is missing (possible only after changes made outside bioAF) no longer make roles, environments, custom pipelines, sample or sequencing batches, manifest entries or auto-run lists fail to load; the time shows as not set. These API fields can now be `null`.
- A notebook session's Recreate keeps its other input files when one recorded link has no file, and its provenance no longer lists a file of unknown direction as an output.

## v2026.11.7

### Internal

- Pull requests now fail CI when combined-suite coverage drops below its floor. Floors are set per stack and per metric, in `scripts/ci/coverage_policy.json`: backend lines 83% and branches 69%, frontend lines 75% and branches 77%. A failed, interrupted, or missing test run fails the gate instead of passing on partial numbers. Floors are raised by hand; the coverage comment notes when a metric is a point or more above its floor.
- Backend coverage now measures branches as well as lines. The coverage comment shows line and branch columns for each stack and area, and a Gates table.
- The backend test run in CI no longer stops at the first failure, so a failing run reports every failure.
- A reviewed unit selection (`python -m tests.support.unit_selection`, run from `backend/`) runs without PostgreSQL. CI measures it in its own step and reports it in a separate table; it is not gated.
- Tests that only read service source code for adapter names were replaced with tests that run the pipeline and notebook services against recording adapters. Notebook output registration on stop and the idle-session auto-stop now have executed tests; neither had one before. Removed 18 test patches of an SSH method nothing calls. No application behavior changes.

## v2026.11.6

### Cost Center

- Cost Center spend, its daily trend and component breakdown, the month-end projection, budget alerts, and the 90% budget check that pauses automatic pipeline runs now all count costs by UTC usage date for the current UTC calendar month. Previously a server whose clock was not in UTC could record today's costs under a different date than the summary read. Around midnight and month boundaries, spend could briefly disappear from the summary or be counted in the wrong month. Costs dated in the next month no longer count toward this month's total.
- With the BigQuery billing export configured, a day's costs now include every charge for that day's usage, even when Google bills part of it on the next month's invoice. Previously only the current invoice month was read, so a day split across two invoices could show only part of its cost, and late charges for last month were never picked up.
- Each billing sync now refreshes the previous and current months (UTC), excluding today. Charges that arrive late for those months now update the day they were used. They stay out of the current month's total when that day belongs to an earlier month.
- Once a day is two days old (UTC), its costs are rebuilt from the billing export. Estimates that the export no longer reports, such as a stale node estimate, stop counting toward spend, budget alerts, and the automatic-run budget check. Days the export has no data for keep their existing figures. Days from before this change in the refreshed months are repaired automatically on the next sync.
- New operator command for older dates: `python -m app.cli.backfill_costs --org-id <id> --start YYYY-MM-DD --end YYYY-MM-DD` re-imports those usage days the same way and lists any day the export has no data for.
- The billing-export query now scans only partitions from the one containing the start of the requested window onward, for daily, hourly, monthly, or yearly partitioned exports. It refuses a table it cannot limit this way, rather than scanning the whole table.
- `POST /api/costs/sync` now also returns `billing_import`, the outcome of the billing-export import (imported or failed, the dates covered, and which days were rebuilt or had no export data). The daily sync logs a warning for each organization whose import did not complete.
- Known limit: billing-export costs are the whole configured export's total. On a multi-organization installation each organization's Cost Center shows that same total; costs are not yet divided by organization.

## v2026.11.5

### Security

- Adding a Lab Document "From URL" now refuses an internal address written directly into the URL, such as `http://10.0.0.5/`, even when the server's DNS resolver answers that address with a public-looking one. Previously the server checked the resolver's answer instead and could go on to fetch the address.
- URL imports, and the open-access PDF downloads for literature papers that use the same downloader, now also refuse the shared address space `100.64.0.0/10`, both written into a URL and as a hostname's DNS answer. A hostname is refused if any of its DNS answers is not public.
- A malformed URL, such as an unclosed IPv6 bracket or a port that is not a number or is out of range, now gets an immediate "URL is malformed" refusal (HTTP 400) and creates no import job. Malformed redirect targets are refused the same way, before anything else is requested.
- When a paper's open-access PDF link is malformed, or its server sends an unreadable size header, bioAF now skips that copy and tries the paper's next open-access copy. Previously the error stopped the download attempt.
- Known limit: the address bioAF checks for a hostname is not pinned for the download itself, so a hostname that changes its DNS answer between the check and the download (DNS rebinding) is not yet blocked.

## v2026.11.4

### AI Literature Review

- A review whose literature sources all failed now ends as failed instead of complete with no recommendations. When only some sources fail, the review ends as partial, and its error message names each source and how many of its searches failed, for example `some_literature_sources_failed: pubmed 1/2 attempts failed`. Partial reviews keep their recommendations.
- A review can no longer start when the organization has no enabled literature sources. Starting one returns `no_literature_sources_enabled` (HTTP 409) without creating a run. A review whose sources were disabled after it was queued fails before any LLM call, and the automated cadence skips the organization with the same reason.
- A ranking from the LLM that cannot be read (not JSON, not a list, or with no usable entries) now fails the review instead of completing it with no recommendations. A valid empty ranking still counts as a successful review in which nothing was relevant. Malformed scores, such as NaN or out-of-range values, are ignored instead of becoming a perfect score.
- A cancelled review is recorded as failed with the message `cancelled`.
- Every review ends with a status, a completion time, and one terminal notification attempt, including reviews that fail early because their experiment or LLM provider is gone. An error while delivering that notification no longer changes the recorded outcome. The "papers added" notification for scheduled reviews is best effort if the review is cancelled at that moment.
- Review audit entries record per-source search counts and failure types, and record LLM provider failures as `<step>: provider_error (<class>)`, without provider response text or credentials.

### Literature search

- Europe PMC, bioRxiv, Semantic Scholar, and PubMed now report a failed search (such as rate limiting, an outage, or an unreadable response) instead of returning no results, so interactive search marks that source as failed and AI Literature Review counts it as a failed attempt.
- A second copy of a paper that has no DOI and no authors now reuses the existing paper. Previously it raised a database error, which left the interactive search running indefinitely and would have failed an AI Literature Review.

## v2026.11.3

### Internal

- The backend test suite runs about five times faster: roughly 3 minutes at `-n 4` instead of 16, with the same tests and outcomes. No application behavior changes.
- Tests hash passwords, API keys, and setup codes at a lower bcrypt cost through a test-only switch (`BIOAF_TEST_BCRYPT_ROUNDS`, default 4). Production keeps cost 12, and tests assert it.
- Most database tests now share a schema built by running the migrations once per worker, then reset or rolled back after each test, instead of creating and dropping every table per test. Tests therefore run against the production constraints. Files that depend on state production never has keep the old per-test schema.
- Each pytest invocation uses its own recorded schemas, so concurrent and serial runs no longer collide or wipe `public`. `python -m tests.plugins.invocation cleanup <id>` removes the schemas of an abandoned run.
- Fixed test isolation gaps: background work through module-level session factory aliases could reach the non-test database; module caches, event bus subscribers, settings, and encryption keys leaked between tests; background tasks from session-only tests were never cancelled.
- New test tooling: per-phase timing reports (`--phase-report`), a seeded, replayable shuffle of test order (`--shuffle-seed`), and disposable PostgreSQL servers for benchmarks. CI keeps timing and JUnit artifacts, and a manual workflow runs backend benchmarks.
- Tests now pin known differences between the migrated schema and the models (9 uniqueness rules exist only in migrations, and 28 columns are NOT NULL only in the models) until they are reconciled.

## v2026.11.2

### Pipeline runs

- When bioAF cannot confirm that the compute cluster accepted a pipeline run, the run is now kept and marked failed, with a plain message saying the job may not have started or may still be running on the cluster. Previously the launch returned an error and left no run to inspect. The technical error is in the server logs under the run's number. Such a run is not reconciled with the cluster automatically.
- The experiment moves to processing only when the cluster accepted its run.
- The assistant reports a run that could not be confirmed as "may not have started" instead of announcing it as launched. An automatic run that fails this way is cancelled with the reason `launch_failed`.
- Run started, run failed, automatic run, and quota warning notifications are sent only after the launch is saved, so an abandoned launch no longer announces a run that does not exist.
- A launch refused for exceeding quota still records the refusal in the audit log.

### Reproducing runs

- Reproducing a catalog run now relaunches what the original ran: its recorded parameters, per-sample values, reference genome label, alignment algorithm, project, and its choice to use derived inputs. Defaults added to the catalog since the original ran are not applied.
- A catalog run is reproduced only when it would be given exactly the samplesheet it was given before. Confirming that samples without files should be dropped allows rows to be removed, but never changed or added. Otherwise reproduction is refused before anything is created, with a message saying why.
- Reproduction is refused for a run made on a different pipeline version than the one installed, or when either version is unknown. It is also refused for a run recorded before bioAF kept its samplesheet, per-sample values, and parameters.
- Reproducing a custom pipeline run now relaunches it through the custom pipeline launcher, on the version, variables, inputs, experiment, and project it originally used. This requires permission to launch custom pipelines. Reproduction is refused if that version is deprecated, its environment is not ready, or any of its inputs has since been deleted.

### Fixes

- A run in another organization can no longer be reproduced by its ID; it is reported as not found.
- Launching a custom pipeline version through another pipeline's address is refused before a run is created.

## v2026.11.1

### Infrastructure deployment

- A deploy, teardown, or storage destroy that is interrupted no longer reports success or clears what identifies the resources. It ends with "The operation was interrupted before it finished. Check its status, then try again." The run stays `failed`, and no orphaned resources are recorded for it.
- When an apply, destroy, or foundation bootstrap stops early, its running `terraform apply` or `terraform destroy` process is stopped before the state lock or work directory is released. If it cannot be confirmed stopped, the lock is kept and the run is marked failed. This does not cover `terraform init`, `plan`, or `output`, which can still run on after an interruption.
- Cancelling the foundation bootstrap now stops its Terraform apply. An interrupted bootstrap no longer records the infrastructure as initialized without its state bucket. Partial bootstrap still cannot be resumed.
- Abandoning a run stops its Terraform apply or destroy before releasing the lock. If Terraform does not exit, the run is marked failed instead of cancelled and the lock is kept.
- A compute deploy with a region or zone override now also restores the defaults when it is cancelled or when no zone has capacity. An unexpected error can still leave the override in place, and a successful deploy still loses the cluster's location.

### Fixes

- Destroying storage now clears the reference and literature bucket names, so a later deploy cannot pick up stale ones.
- Syncing compute config on AWS now restores the IAM role ARNs, OIDC provider, Cluster Autoscaler role, and work-node networking outputs.

## v2026.11.0

### Permissions and ownership

- Every route now has a recorded permission decision, checked against the live route table by `backend/tests/test_route_permission_contract.py`. A new route with no gate fails that test until someone decides what it needs.
- Reads that any signed-in caller could reach now need a grant: experiments, samples, projects, files, datasets, templates, batches, documents, plots, cellxgene, storage, and health. No built-in role loses a page; viewer and bench lose document download, storage, and health by direct API only. Custom roles and API keys lose any of these they hold no grant for.
- User, component, and bootstrap routes now honor API-key scopes, which they previously ignored.
- A record owned by another Organization answers 404, including users, roles, samples, batches, and snapshots. Single-Organization installs see no change.
- Snapshots are authorized per record: `experiments:view` or `projects:view`, depending on what the snapshot links to. The project timeline and both project snapshot counts now include snapshots from the project's experiments.
- Content tokens are bound to their resource type, ID, Organization, purpose, and expiry, and can no longer be used as a session. File bytes need `files:view`, or results view for a file a plot or QC report names.
- Audit log entries from an API-key request now name the key.
- Project and reference actions follow exact grants instead of role names, so custom roles see what they can do.
- Forms that pick a project say when a role may not list projects, and keep what that role can still do: Associate Paper and custom pipeline launch list experiments without a project, deep links still select their experiment, uploads keep experiment, sample, and global scope, and Add to Project can still create a project. A list that failed to load stays visible as a failure, with Retry where the picker is inline.
- Add to Project in the dataset browser follows `projects:create` instead of the admin and comp_bio role names.
- Experiment pickers on Associate Paper, custom pipeline launch, and upload list every experiment instead of the first page.

### Fixes

- Add Samples on a project works again. It read a route that does not exist; it now reads a new `GET /api/samples` list, which needs `samples:view`.
- The project list counts experiments and samples the way project detail does, including samples added through `project_samples`.
- Invitations can be accepted. The email links to a new `/accept-invite` page, and bulk invites now send that email.
- Admins can activate an invited user from Settings > Users. A password reset still leaves an invited user invited. An activated user with no password of their own needs a password reset to sign in.
- Invited accounts no longer share one stored password. Any that still hold it have it replaced when activated or reactivated, and no account can sign in with it.

## v2026.10.2

### Literature Library

- Add OpenAlex as a literature source, enabled for every organization (new and
  existing). It works without an API key; an admin can add a free key on the
  Sources page to raise OpenAlex's limits. A rate-limited or misconfigured
  OpenAlex search now shows as failed instead of returning zero papers.
- Add a Research context card to each paper, read live from OpenAlex: whether
  the paper is known to be retracted, its citation count, its available yearly
  citation history, and its open-access copies with each copy's version
  (submitted, accepted or published) and license. Unknown values are shown as
  unknown, not as zero or "not retracted", and the card notes that citations do
  not establish validity and that no retraction flag does not guarantee a clean
  record. If OpenAlex cannot be reached, only this card says so.
- Add "Papers this builds on" and "Papers citing this" to the Research context
  card. Each starts an OpenAlex search of the paper's references or citing
  papers and opens Searches, where results can be added to the library,
  associated with projects, or dismissed like any other search result.
- Add "Get open-access copy" to the Full paper card for papers with no PDF.
  bioAF downloads the best openly available PDF that OpenAlex lists (published
  version first, at most three tries within one minute), attaches it, and
  extracts its text so literature reviews can use the full paper. The card then
  shows which version was attached. Only a DOI printed on the copy's first page
  counts as its own, so a paper that merely cites this one is not mistaken for
  it. A copy that appears to be a different paper, whose first page names
  several DOIs, or whose DOI belongs to another paper in the library, is not
  attached and is never merged automatically. A copy that could not be saved
  is not attached, and the paper is left as it was.

## v2026.10.1

### Dashboard

- Hide cost figures on the dashboard until the billing dashboard is set up.
  Before BigQuery billing export is configured, the Cost vs. Budget and Cost /
  spend trend widgets now say "Please enable the billing dashboard" and link to
  the Cost Center, instead of showing estimated spend that did not match the
  invoice. Once the dataset exists but the export has not been verified, they
  show "Pending" with a "Finish setup in Cost Center" link, and an info icon
  explaining that setup is finished by enabling export in Google Cloud and
  clicking Check Status (data can take up to 24 hours to arrive).
- Remove the two cost widgets from the default admin dashboard. Admins add them
  from the widget picker after setting up the billing dashboard.

### Cost Center

- Rename "Set Up Billing Export" and "Teardown Billing Export" to "Set Up
  Billing Dashboard" and "Teardown Billing Dashboard".

## v2026.10.0

### Installers

- Install bioAF from a new Mac with nothing on it. `install-gcp.sh` and
  `install-aws.sh` now install Homebrew when it is missing (it asks for the Mac
  password once), then gcloud or the AWS CLI, and carry on in the same run
  instead of stopping and asking the user to open a new terminal.
- Run gcloud on the Python its Homebrew package depends on, checked rather than
  assumed, so a Mac whose built-in Python is too old for gcloud no longer fails
  partway through. An existing gcloud on an unsupported Python is caught before
  sign-in, with a plain explanation.

### Fixes

- Make the documented `curl ... | bash` one-liner work. Every prompt used to read
  the next line of the script instead of the keyboard, so the first question
  always ended in "Cancelled." Prompts, the Mac password, Google sign-in, and
  SSH now all read from the terminal, and the installer says so plainly when it
  is not run in one.

## v2026.9.1

### Paper validation

- Route a paper on the assay it actually ran, not on the first family word its
  methods section happens to use. A paper saying "RNA-seq" while describing gene
  fusion detection now plans `nf-core/rnafusion`, alternative splicing plans
  `nf-core/rnasplice`, and viral amplicon sequencing plans `nf-core/viralrecon`.
  Ordinary bulk RNA-seq is unchanged.
- Say on the plan when a pipeline was WEIGHED rather than merely matched, so a
  scientist can see that the whole family was on the table, what the nearest
  alternative was, and that scoping the study to its accession would settle it
  outright.

### Documentation

- Add a Paper Validation guide covering the four levels, which assays are
  verified against which pipeline, and which still route to the wrong one. Linked
  from the docs index.

### Fixes

- Stop capturing metatranscriptomics papers for `nf-core/rnaseq`. An assay
  marker had been matched anywhere inside a word, so `transcriptom` matched
  inside `metatranscriptomics`.
- Stop offering `nf-core/rnaseq` for a circular RNA paper. Where no pipeline can
  be pinned to a released version, the plan now refuses rather than naming a
  pipeline that would answer confidently about the wrong thing.
- Reach `nf-core/bacass` for a bacterial assembly paper, which was previously
  refused as an unbreakable tie.
- Stop a paper that listed its QC tools (samtools, FastQC, MultiQC) from being
  routed on them.

## v2026.9.0

### Literature validation

- **A paper is no longer limited to the handful of assays bioAF had been taught by
  name.** Any nf-core pipeline this instance has installed can now validate a
  paper, and a paper that matches none of them is matched against the nf-core
  registry instead of being refused. A lab that installed the right pipeline is
  no longer told its paper is unreproducible.

  Assays bioAF now identifies directly: **CUT&RUN and CUT&Tag**, **small RNA and
  miRNA**, and **amplicon and 16S microbiome**, alongside the bulk RNA-seq,
  single-cell RNA-seq, ChIP-seq and ATAC-seq it already handled. Papers matched
  through the registry rather than by name stop at the data-quality tier, because
  bioAF has not verified what those pipelines publish. The plan says so before
  you approve it.

- **If the plan names a pipeline this bioAF does not have, the plan says so and
  offers to install it.** Until now, approval was accepted, the paper's whole
  dataset was downloaded, and only then did the launch refuse. This matters more
  now that a paper can map to any pipeline in the registry rather than to one of
  six: the common case is a real pipeline the lab simply has not installed yet.

- **bioAF now asks the data repository what the deposited data actually is, and
  believes it over the paper's prose where the two disagree.** A methods section
  saying "RRBS and RNA-seq" names two assays and bioAF used to take whichever it
  read first, so a methylation study could be planned as an RNA-seq run at full
  confidence. The deposited record is a controlled field, not prose, and it now
  decides. A compound methods sentence is also read as the several assays it
  names, rather than only the first.

  This applies to a study pinned to a specific dataset accession. Studies started
  from a paper in the Library are not pinned to one, so they still route on the
  paper's own words.

- **A plan whose pipeline cannot read the deposited data is refused before the
  money is spent, and now has two ways out.** Previously a scientist met the
  refusal only by pressing Approve and reading an error, with no control anywhere
  that resolved it and Decline, which is permanent, as the only remaining action.
  The gate now states the problem in its own panel above the approval controls
  and offers either **Use the pipeline the record names**, which corrects the plan
  in one click, or **Run it anyway**, which asks why and keeps the answer with the
  study so a result that later disagrees with the paper can be read against it.

- **A study pinned to a dataset reproduces that dataset only.** Papers cite other
  people's accessions alongside their own, and approving used to fetch every one
  the paper named. bioAF now fetches the one the study was requested for and says
  which others it left alone.

- **A study that stops on a technical failure now tells the person who asked for
  it**, in the app, with a link to the study and the Retry control. Nothing said
  anything before, so a stopped study was found by chance or not at all.

- **The data a stopped study downloaded is kept for three days and then freed.**
  Retry within that window and the download is reused, exactly as before. After
  it, the study is still retryable and downloads again. The study page says which
  side of that line it is on. Until now the download was billed indefinitely: one
  parked study held 114 GB for a week.

- **Approving after a retry says when it means downloading the data a second
  time**, in both the panel and the confirmation, instead of looking like a first
  approval.

- **Studies can now be run against organisms other than human and mouse**:
  zebrafish, rat, *C. elegans*, *Drosophila* and *Arabidopsis*. A run is also
  aligned against the genome the study identified rather than whichever one the
  pipeline was seeded with, and a paper naming more than one build has the choice
  stated on the plan instead of made silently.

- **Comparisons that need a per-sample design column can now launch.** The arms a
  scientist ratifies answer the columns the pipeline asks for, so routes that
  refused to launch for want of a group, replicate or patient column now run.

- **Single-cell studies read the authors' own deposited result tables**, including
  the Seurat format most single-cell papers publish, and the reproduced gene list
  is keyed by the same gene naming the paper deposited rather than a fixed one. 10x
  reads are parsed with the chemistry the samples declare instead of an assumed
  one.

- **ChIP-seq and ATAC-seq reproduce differential binding and accessibility.** Each
  sample is compared against its own control, and a deposited DiffBind result table
  is read as the ground truth it is.

- **A study that failed on infrastructure can be retried** from the furthest point
  its surviving work allows. A study whose data was already downloaded goes
  straight back to the analysis; one with nothing downloaded returns to the
  approval gate, so a re-download is a decision rather than a side effect. The
  state has been documented as retryable since it was written while nothing
  offered a way to do it.

### Pipelines

- **The disk on pipeline nodes is an operator setting** under Infrastructure >
  Components, and each step now declares the disk it needs so the scheduler stops
  packing nodes blind. Genome-scale alignments were being evicted part-way through
  after hours of work, twice on the same node, because the pool's disk was fixed
  in the installer and nothing asked for room.

- **A node pool that could not build a single node is refused before it is
  applied**, naming the quota that stops it and how many nodes the region will
  actually build. Faster disk types draw on a separate and typically much smaller
  quota, so a pool that looked reasonable could silently produce zero nodes and
  every run against it hung.

- **A run whose work can never be scheduled now fails and says why**, after ten
  minutes rather than never. A run with no schedulable work was indistinguishable
  from a healthy one.

- When a task is killed, bioAF records the reason while the evidence still exists,
  so an out-of-memory kill is no longer reported as an unknown failure with empty
  logs.

- Pipeline nodes no longer take public IP addresses, which removes an address
  ceiling that capped how many could run at once, and cancelling a run now
  cancels the work rather than leaving it running.

### Fixes

- A paper whose own wording was unusually long could make a study impossible to
  plan at all. The extraction failed and rolled back, and the study could not
  proceed.
- A reference genome bundled with the pipeline could override the one the study
  named, so a run aligned against a genome nobody chose.
- A finished peak-calling run could be discarded by a summary file sitting beside
  its real output.
- A study's result table is matched to the paper's columns with punctuation
  ignored, so a header written differently no longer reads as a missing column.
- Retrying a run asks for the same disk as the first attempt rather than an
  escalating amount, which had grown large enough to be unschedulable anywhere,
  and an abandoned run's intermediates are deleted after two days instead of
  being billed forever.

## v2026.8.9

### Literature validation

- Give bioAF a paper and it will try to reproduce the paper's findings from the
  authors' own deposited data, so you can judge whether a paper of unknown
  quality is worth a deeper look before committing a project to it. bioAF reads
  the methods, identifies the assay, fetches the deposited data, runs it through
  the matching nf-core pipeline on your infrastructure, and reports the paper's
  numbers against the measured ones. You do not pick a pipeline; bioAF chooses
  one from the methods.

  Works today on **bulk RNA-seq** papers (gene expression between conditions,
  reporting differentially expressed genes), **ChIP-seq** papers (protein binding
  or histone marks, reporting peaks), and **ATAC-seq** papers (open chromatin,
  reporting peaks or differentially accessible regions).

  Two things about the paper matter more than the assay. It must state a data
  accession in GEO or SRA, or there is nothing to re-run. And it should include
  the authors' own result table, their gene or peak list, usually supplementary:
  with it bioAF compares finding against finding, without it you learn only
  whether the deposited data is sound.

  Verdicts are suggestions for a person to ratify, not automatic judgements.
  `inconclusive` is a normal result and means the evidence did not settle the
  question.

- **Single-cell RNA-seq papers are now accepted, and the path is still in
  progress.** It has not yet been proven end to end, and how far a study gets
  depends on the paper. Expect difficulty when the study has fewer than two
  samples per condition (refused outright, the statistics need replicates), when
  the data is older 10x from roughly pre-2019 (often deposited as aligned BAMs,
  or in a read layout needing conversion), or when samples were pooled across
  donors (needs per-donor labels).

- A reproduction step that fails or cannot run no longer discards the study. The
  paper is still assessed on its data, and the study states which step did not
  run and why.

- A comparison with fewer than two samples in either arm is now refused at the
  gate and before launch, naming the arm and its count, instead of failing
  partway through a run.

- A difference caused by the authors' tools rather than their data is now
  explained by name instead of counting against the paper. A cell count that
  differs because they used CellRanger and bioAF used STARsolo is reported as a
  known difference between two tools.

- The reproduction step now names its input file, and the ChIP-seq and ATAC-seq
  routes select that file deterministically rather than picking among
  equally-named candidates.

### Pipelines

- New **10x bamtofastq** pipeline, which rebuilds the original FASTQ reads from
  an aligned 10x BAM. Older single-cell datasets are often deposited as BAMs,
  where the cell barcode survives only in the file's tags, so a general-purpose
  converter returns reads with no barcode. An administrator builds the template
  once under Pipelines > Pipeline Templates before its first run.

### Settings

- Literature validation moves to open beta. Any administrator can now enable it
  under Settings > Beta Features. It remains off by default.

## v2026.8.8

### Quality control

- Corrected the read depth shown for a sample whose Read Groups happened to
  yield the same number of reads. A quality report gives one entry per file and
  never says which files belong together, so bioAF told a paired mate from a
  separate Read Group by whether the two reported an identical count. Two Read
  Groups that landed on exactly the same count were therefore read as a single
  mate pair, and the sample's depth came out short by one Read Group's worth: a
  sample sequenced twice at 33.4M reads each showed 33.4M rather than 66.9M.

  bioAF no longer has to guess. The sample sheet it submits carries one row per
  Read Group, and every run keeps a copy of the sheet it sent, so a sample's
  files divided by the rows it was submitted over gives the answer outright.

  What changes when you regenerate a dashboard: a sample whose Read Groups
  produced identical read counts shows its full depth. Every other run is
  unaffected, including single-end runs, paired-end runs, and samples with one
  Read Group. A run launched before bioAF began keeping a copy of the submitted
  sheet is read exactly as it was. Existing dashboards keep their current
  numbers until regenerated.

## v2026.8.7

### Pipeline runs

- A run nobody has reviewed yet is no longer treated as a failed request. Every
  run starts unreviewed and stays there until a reviewer files a verdict, but
  asking bioAF for that run's review came back as an error, so opening the
  Review tab on a fresh run recorded a failure in the browser every time and
  buried the failures that matter. bioAF now answers plainly that there is no
  review yet.
- If a run's review genuinely cannot be read, the Review tab says so rather than
  showing the run as one nobody has reviewed, and it still refuses to arm a
  second review over a verdict the reviewer cannot see.

## v2026.8.6

### Files

- Deleting a file now frees the storage it occupied. Until now deletion removed
  the file from bioAF and left every byte in the bucket, so a scientist who
  deleted a 40 GB BAM to reclaim space reclaimed nothing and went on paying for
  it. bioAF still keeps a permanent record that the file existed, who deleted it
  and when, and which runs used it, so no result loses its provenance.
- The confirmation before a delete says what actually happens: the file is
  erased permanently, and neither it nor anything that still needs it can be
  recovered.
- A file whose storage cannot be reached is not deleted at all, rather than
  vanishing from bioAF while its data survives. Deleting several at once reports
  how many were erased instead of claiming that none were.

## v2026.8.5

### Pipeline launches

- Say a run cannot start when its selection holds a sample with no input files,
  before Launch is pressed rather than after. The check itself is not new: the
  launch has always refused these, and the preflight did not run it, so a sheet
  carrying a row with an empty required column was reviewed and reported as fine.
- Name the samples that have nothing attached, and offer to drop them from the
  block itself. Previously that offer arrived only as a dialog after the launch
  had already been refused.
- Preview the sheet with the dropped samples already gone, so the sheet reviewed
  is the sheet submitted rather than one carrying rows the run will not contain.
- Ask again when the selection changes, so a sample added after the decision is
  never dropped by an answer given before it existed.

## v2026.8.4

### Pipeline launches

- Build every samplesheet from the pipeline's own `schema_input.json` instead of
  a fixed `sample,fastq_1,fastq_2`, so each pipeline gets the columns it actually
  declares, in a stable order, with only the ones bioAF can fill.
- Say a run cannot start **before** Launch is pressed, naming the columns that
  are missing, the samples they are missing for, and what would fix each one.
  Previously a mismatched sheet failed inside Nextflow minutes later, after a
  node had scaled up.
- Show the sheet a launch would submit, as a table and as raw CSV, on every
  launch. Any cell can be corrected in place for that run.
- Ask for the values bioAF cannot derive, one row per sample, with the
  pipeline's own allowed values and error text as the hint.
- Launch from any per-sample file a pipeline declares, not only sequencing
  reads, which unblocks pipelines whose input is a BAM, CRAM or image.
- Name the exact characters a pipeline's schema rejects and recommend a spelling
  it would accept, rather than reporting a present value as missing. Nothing is
  ever renamed on the scientist's behalf.
- Refuse to emit a sheet whose rows the pipeline could not tell apart, and fill
  the distinguishing column where bioAF holds the fact: `lane` from the file's
  own lane, and `run` from its archive run accession or flow cell.
- Where no value could resolve a repetition, say so and name the remedy instead
  of offering a field that cannot help. Two lanes of one flow cell are one
  sequencing run, and ampliseq takes one row per sample whatever is typed.
- Declare the samplesheet columns for a pipeline that publishes no contract, and
  bind each to a sample field, a read, a file type, a custom field or a fixed
  value. The declaration binds the run in front of you, and saving it for next
  time stays a separate, deliberate step.
- Save a samplesheet design and have it offered back on the next run, at
  experiment, project or organisation scope.

### Provenance

- Keep the samplesheet each run was given, exactly as submitted, together with
  who stated each value in it. It is a record of what ran, never a sheet rebuilt
  from today's data.
- Show that sheet with each row's asset identifier beside it, behind a toggle,
  so a misattribution can be checked by eye. The identifier is never submitted
  to the pipeline.
- Attribute a pipeline output to its sample by identity, falling back to the
  name the run actually emitted rather than the name the sample carries now. An
  output that names no sample attaches to the run instead of to every sample in
  it.

### Samples and files

- Record a file's sequencing identity as typed columns (flow cell, lane, read
  type, index sequence, archive run accession), read from the FASTQ header on
  ingest rather than guessed from the filename.
- Name the unit between a sample and its files a **Read Group**, the term the
  SAM specification and every aligner already use, and expose it per sample.
- Give every file a catalogue identity that survives a move or a rename.
- Retire a deleted file from view without removing it from the catalogue, so an
  exported dataset or a published provenance record never dangles.

### Results and QC

- Count the samples a run covered, rather than the sequencing files it read. A
  pipeline that runs no aligner publishes nothing that says which files belong
  to one sample, so a single sample sequenced over two lanes was reported as
  four samples, and its "reads per sample" was a per-file mean: half the real
  depth. bioAF now takes the roster from the samplesheet the run itself
  submitted.
- Fall back to the run's own samples where no sheet was recorded, so a run
  that predates that record still reports its real sample count instead of
  nothing. Where neither exists, report neither the sample count nor the read
  depth, and say so, rather than showing a file count under the word "Samples".
  Existing dashboards keep their values until they are regenerated.
- Say "1 sample" rather than "1 samples".

### Fixes

- Keep the part of a failed run's log that says what failed. The stored message
  was capped in a way that discarded the process name and exit status.
- Stop the dashboard being scrolled by content inside a hidden table, and keep
  absolutely positioned elements inside the page scroller.
- Render the parameter form for schemas that use `$defs`, and read vocabularies
  a schema declares numerically or in branches.
- Re-fetch a pipeline's samplesheet contract when its version moves.
- Say when a registry pipeline has no release available to install.
- Offer the 10x protocol only to pipelines whose own schema accepts it.
- Refuse a lab-document import URL whose host cannot be shown to resolve to a
  public address, instead of attempting the fetch.

## v2026.8.3

### Quality control

- Corrected the read count and sample count shown on QC dashboards. Both were
  derived by counting the quality-report entries a run produced, but sequencers
  write one entry per file rather than per sample: paired-end runs produce two
  files per sample, and a sample split across lanes produces more still. A
  single-cell run of one sample across four files was reporting four samples,
  and either double or half its true read depth depending on the pipeline.
  bioAF now works out the real samples from the alignment step and adds up each
  sample's files correctly.

  What changes when you regenerate a dashboard: single-cell runs show the
  correct read depth and sample count, and paired-end ChIP-seq and ATAC-seq runs
  show the correct sample count. Read depth on bulk RNA-seq, ChIP-seq and
  ATAC-seq runs is unchanged, as are all other metrics. Existing dashboards keep
  their current numbers until regenerated.

  This also matters for literature validation, where a paper's reported reads
  per sample is compared against the run: on single-cell papers that comparison
  was previously made against a figure that counted every read twice.

## v2026.8.2

### Quality control

- QC dashboards now work for every pipeline, not just the four bioAF had been
  taught individually. Previously, running anything outside single-cell RNA-seq,
  bulk RNA-seq, ChIP-seq or ATAC-seq produced a dashboard with no numbers on it,
  because nobody had written a reader for that pipeline's output yet. bioAF now
  reads the standard quality report that every nf-core pipeline produces, so a
  methylation, variant-calling or any other pipeline you install shows real
  metrics straight away, with no work needed on our side first.

- Quality dashboards for these newly covered pipelines also list every other
  measurement their tools reported, labelled with the tool that produced it, so
  nothing a pipeline measured is thrown away just because bioAF does not have a
  standard name for it yet.

### Fixes

- Fixed missing sequencing numbers on single-cell RNA-seq quality dashboards.
  Read count, sample count, GC content, read length and duplication were blank
  on runs processed with recent versions of the underlying reporting tool, which
  had changed the layout of the file bioAF reads them from. The cell-level
  numbers on those dashboards (cell count, genes per cell, saturation, mapping
  rates) were never affected. Regenerating a run's QC dashboard fills the missing
  values in.

- A pipeline bioAF has no tailored quality template for is no longer read as
  though it were a single-cell run, which previously applied single-cell
  expectations, chart choices and quality wording to unrelated pipelines.

## v2026.8.1

### Security

- Updated the behind-the-scenes software libraries bioAF depends on, clearing
  every outstanding advisory raised by automated dependency scanning (29 in
  total, across the backend and the web interface). Routine security upkeep:
  how bioAF looks and works for you is unchanged.

- Hardened the built-in PDF viewer used for literature papers and lab
  documents. PDFs can carry embedded scripts, and the viewer previously ran
  them. Since these files come from outside sources (publishers, or whatever a
  colleague uploads), that was a way for a malicious document to run code in
  your browser session. The viewer no longer runs anything a PDF asks it to.
  Papers and documents display and page through exactly as before.

### Fixes

- Fixed a database upgrade step that could fail on installs where the bioAF
  database shares a server with other schemas, leaving the upgrade part-way
  through. Existing installations are unaffected.

## v2026.8.0

### Quality of life improvements

- **A failure now says so.** Across the app, a request that failed used to render
  as an empty list, a zero, or a confident wrong answer. Failed loads state what
  went wrong in plain language and offer a retry, dashboard widgets no longer
  report an outage as a number, and a form whose settings could not be read will
  not let you save component defaults over them. A run list that could not load
  no longer reads "No pipeline runs".

- **Cost history is recorded.** The billing sync ran on every Cost Center page
  load and discarded everything it wrote, so `cost_records` was permanently
  empty and the dashboard's spend trend had nothing to show. The sync now
  commits, runs shortly after startup rather than a day later, and is serialised
  per organisation so two overlapping syncs cannot double a day's spend.

- **Destructive actions confirm in proportion to what they destroy.** Every
  confirmation names what will be deleted and what survives, the strongest one
  requires a typed phrase, and the browser's own `confirm`, `alert` and `prompt`
  are gone from the product in favour of in-app dialogs that can be read,
  cancelled and styled.

- **The app can be driven from the keyboard.** A visible focus ring throughout,
  Escape closes any dialog that closes on a backdrop click, focus is trapped
  inside dialogs and returned to the control that opened them, 38 mouse-only
  controls gained a keyboard path, upload drop zones are reachable without a
  mouse, and 291 table headers are associated with the cells they label for
  screen readers.

- **Pipeline runs sort and page over the whole list.** Sorting is done by the
  server rather than over the rows already on screen, and the page size is
  selectable. The fleet view refreshes without a reload, an in-flight run's
  duration ticks, and a run that failed before Nextflow wrote a trace now shows
  the reason it failed instead of nothing.

- **Notification preferences are honoured.** In-app notifications respect the
  toggle that claimed to control them, email delivery is opt-in and routed
  through the configured SMTP server rather than requiring a rule no screen
  could create, and a partial save no longer wipes stored settings.

- **Smaller frictions.** Search no longer fires a request on every keystroke,
  launching a pipeline keeps the experiment you arrived with, the Plot Archive
  stops indexing report furniture as if it were a plot, and the boot screen
  distinguishes "still starting" from "failed to start".

### User interface improvements

- **Dark mode.** A real theme rather than a shim: colours resolve through
  semantic tokens, the saved theme is applied before first paint so there is no
  flash of the wrong one, and 444 tinted panels that painted light on a dark
  page are fixed.

- **One shell for every page.** The sidebar and header are mounted once by the
  layout instead of being re-declared by each page, which also fixes the
  loading splash, the auth redirect and the nav state drifting between screens.

- **Shared button, card and dialog.** The app has a `Button`, a `Card` and a
  `Modal`. 130 hand-spelled primary and danger actions, 74 hand-spelled panels
  and every hand-rolled dialog overlay now use them, so the same control is not
  re-invented per page. Buttons gained a focus ring and an explicit type, which
  stops a control that only opened a picker from submitting the form around it.

- **Navigation.** Literature and Validation Studies moved into Lab Knowledge,
  every nav label is now the heading of the page it opens, breadcrumbs appear
  across the app, and the sidebar has section icons and a collapsed icon rail.

- **The browser tab names the page.** Every route reported "bioAF", so tabs,
  history entries and bookmarks could not be told apart. Each page now names
  itself, on a full load and on in-app navigation.

- **Every page says what it is for** before it has any data to show, and a slow
  load shows the shape of what is coming rather than a spinner.

- **The Cost / spend trend chart can be read.** Each bar shows its date and
  total on hover or with the arrow keys, and the day of the month sits under the
  bar. The same figures are available to a screen reader as text.

- **A phone can reach the whole table.** Tables that were clipped on narrow
  screens scroll to their remaining columns, the layout uses the full width, and
  the header search is a usable control rather than a 26px sliver.

- **Consistency.** Status colours come from one place instead of per-page maps,
  a missing value renders as one placeholder defined once, and the terminology
  is unified on Templates, Provenance and Workbench Images.

### Validation studies and literature

- **Pick the samples a reproduction runs on.** The Level-3 gate now shows a
  sample manifest resolved from the study's accessions, with test and reference
  groups pre-grouped from the design, manual add, and a free-text fallback when
  the manifest cannot be retrieved.

- **A study that did not get all its samples stops instead of guessing.** Picked
  accessions are resolved to real sample identifiers after fetching, and a study
  whose samples are incomplete parks in a `samples_mismatch` state having spent
  no compute. The detail page names the samples that were not fetched and offers
  either running with what was retrieved or stopping.

- **Studies are named after the paper they reproduce** rather than by number,
  on the list, the detail header and the breadcrumb, with the numeric id kept as
  a secondary qualifier.

- **AI Lit Review reports progress** per source while it runs, with elapsed time
  and a control to stop watching, and library papers are searchable from the
  header.

## v2026.7.2

### Literature validation (Level 3)

- Add a `partially_reproduced` classification, surfaced as "Partially Reproduced", for a paper whose
  differential finding reproduced in part: the overlap with the paper's own result set is
  statistically real (enrichment clears) but directional recovery is below the agreement threshold.
  It always holds for a human, and it narrows `inconclusive` back to "we genuinely cannot tell"
  rather than lumping in "we clearly reproduced part of it."
- Support matched-pairs (paired / blocked) designs in the differential-expression reproduction.
  A per-sample subject/donor label captured at the reproduction gate makes the analysis run
  `~ subject + condition` (instead of the unpaired `~ condition`), cancelling donor-to-donor
  baseline variance and sharply raising power for paired studies. A confounded or unbalanced pairing
  is rejected at the gate before any compute spend.
- Auto-retry a transient data-acquisition failure (an ENA/SRA outage, connection-refused, or timeout)
  with bounded exponential backoff instead of parking the study in a terminal error that needs manual
  intervention. A genuinely unavailable accession is still classified `missing_data` immediately.

## v2026.7.1

### Quality control

- QC dashboards now analyze ChIP-seq and ATAC-seq pipeline runs, reporting peak counts,
  FRiP, and (for ChIP-seq) NSC/RSC strand cross-correlation, plus TSS enrichment for
  ATAC-seq. Bulk RNA-seq QC coverage is more thorough as well.

### Provenance

- Provenance reports can now be exported as CSV, in addition to JSON and PDF, from
  projects, experiments, and pipeline runs.

### Fixes

- Peak-calling pipelines (ChIP-seq, ATAC-seq) now launch correctly: the selected
  reference genome is passed through to nf-core and the MACS genome size is derived
  automatically, so runs no longer fail on a missing `--genome` or `--macs_gsize`.
- Importing a multi-run SRA/ENA study via fetchngs no longer crashes data ingest, and
  fetched FASTQ files now attach to their samples.
- Fixed a cluster cost leak where Kubernetes system pods could pin the pipelines node
  pool open and keep it from scaling to zero when idle; the pool is now tainted so it
  releases when unused.
- Literature full-text retrieval now resolves articles through Europe PMC, and a
  text-sanitizer bug that could strip article prose has been fixed.

### Coming soon

- Groundwork for an upcoming literature validation feature.

## v2026.7.0

### Conversational assistant

- Add an AI assistant you can chat with to run bioinformatics pipelines without writing Nextflow.
  Describe what you have and what you want, and it resolves the right experiment or sample, recommends
  and installs the appropriate nf-core pipeline, sets up experiments and samples, imports data by
  accession, launches the run, and explains the results, all in plain language. It is opened from an
  icon in the header and is available to roles that hold the `assistant:use` permission.
- Every consequential action (installing a pipeline, creating an experiment or sample, launching a run)
  is presented as a plan you confirm before anything runs, and launching shows a "this will spend
  compute" warning. The assistant only ever acts within your own role's permissions, and content it
  reads back (sample metadata, imported accession data, QC text) is treated as data, never as
  instructions.
- Read back a run's QC metrics and get a plain-language explanation of what the results mean, in chat.
  Users who hold the AI review permission can also ask the assistant to run a full, saved agent review
  of a run.
- Ask "what did I run this session?" to get a log of the actions taken in the conversation.
- Conversations are saved: reopen and resume any past chat from the assistant's History.

### Audit

- Actions taken through the assistant are attributed to you in the audit log and marked "via assistant",
  so a reviewer sees who took each action and that the agent was used.

### Fixes

- Tear down cellxgene publishes that never become ready and surface the teardown failure instead of
  leaking the resources.

## v2026.6.20

### File upload

- Suggested filenames are now opt-in. When you upload files, bioAF still
  recommends names based on your naming profile, but your original filenames are
  kept unless you choose to accept a suggestion. Accept them one at a time, or
  use "Accept all" / "Dismiss all" to handle the whole batch at once.

## v2026.6.19

### Run bioAF on AWS

- bioAF can now be deployed on Amazon Web Services (AWS) as well as Google
  Cloud. On AWS, notebooks, work nodes, and custom environment images all work
  the same way they do on Google Cloud, including saving your notebook outputs
  back to storage when a session ends.

### Work nodes

- You can now start a work node straight from an experiment, even if that
  experiment isn't part of a project yet. Before, a work node always needed a
  project, so a standalone experiment couldn't use one.

### Environments

- When you build a conda environment, bioAF now checks the definition as soon as
  you save it. If it isn't a valid conda environment file (for example, a
  Dockerfile pasted in by mistake), you get a clear message right away instead
  of a confusing failure partway through the build.

## v2026.6.18

### Cloud platforms

- bioAF can now run on **Amazon Web Services (AWS)**, alongside the existing
  Google Cloud option. A new one-command installer (`install-aws.sh`) sets up
  your AWS account and a server for you, the same way the Google Cloud installer
  does. File storage and pipeline runs work on AWS today; a few features (the
  single-cell dataset viewer, interactive notebooks, and SSH work nodes) are
  still being finished and will arrive in upcoming releases. Existing Google
  Cloud installs are unaffected.

### Fixes

- Pipeline run logs no longer display as a raw escaped blob (`b"...\n..."`) on
  in-progress runs. Logs now render as clean, line-wrapped output regardless of the
  Kubernetes client version in use.

### Behind the scenes

- Structural, behavior-preserving changes to how bioAF integrates with its cloud
  provider (storage, Kubernetes, container image builds, and credentials). These
  changes are invisible to end users and do not alter current behavior. They improve
  reliability and prepare bioAF for upcoming AWS-based deployment options alongside GCP.

### Security

- Refreshed several of the behind-the-scenes software libraries bioAF depends on
  to their latest secure versions, clearing a batch of security advisories raised
  by automated dependency scanning. This is routine security upkeep: how bioAF
  looks and works for you is unchanged.

## v2026.6.17

### Internal

- Added a backend-neutral storage-URI primitive to the storage adapter:
  `build_uri(bucket, key)` mints a URI for an explicit bucket/key pair
  (`gs://` on GCS, `file://` on NFS) and `parse_uri(uri)` is its inverse, both
  with round-trip tests. Migrated every call site that hardcoded
  `f"gs://{bucket}/{key}"` onto it, draining the BAL layering guard's `gs://`
  scheme-literal allowlist from 28 files to 0. Behavior-preserving: the minted
  URI is byte-identical on a GCS install, so there is no change for existing or
  new installs. This removes the last `gs://` literals from the service layer,
  a prerequisite for supporting non-GCS storage backends.

### Fixes

- `./bioaf setup` no longer silently drops flags when it re-execs under
  `sg docker` to activate docker-group membership. Previously only `--version`
  survived the hop, so `--prefill` and `--local-build` were discarded on any
  host whose shell did not yet have an active `docker` group (the common
  fresh-VM case), which left the GCP project/region/zone prefill unapplied and
  the setup wizard blank. The re-exec now preserves the full original argument
  list.
- `./bioaf setup --local-build` now applies the prefill already present on the
  host (`~/.bioaf-prefill.yaml`, then `~/.bioaf/prefill.yaml`) without requiring
  an explicit `--prefill`, so building from local source still pre-populates
  `platform_config`.

- The Service Health widget on the Dashboard shows its status dots again. A
  narrowed Tailwind config was scanning only `app/` and `components/`, so the
  green (healthy) and yellow (degraded) dot colors, which live only in the shared
  status-style module under `lib/`, were stripped from the built CSS and rendered
  invisible. Tailwind now scans all of `src/`, so all health dots appear.

## v2026.6.16

### Fixes

- Single-cell viewer (cellxgene) instances now launch on installs that use the
  default (metadata) credential mode. Previously the viewer pod required a
  service-account key file that those installs do not have, so it never started
  and the launch timed out; the pod now authenticates via Workload Identity
  (the runner service account), and the key file is only used on installs that
  store one.
- Single-cell viewer (cellxgene) deployments no longer fail to launch or tear
  down after the compute cluster is rebuilt. The adapter now refreshes its
  Kubernetes connection when the cluster's address changes, instead of holding
  onto a stale connection until the backend is restarted.

## v2026.6.15

### Internal

- Refactored the Literature REST API for maintainability with no change to the
  HTTP surface. The 37 Pydantic request/response schemas that were declared
  inline now live in the shared `app/schemas/literature.py` layer, and the
  single 1,854-line router module is split into an `app/api/literature/` package
  with one sub-router per sub-domain (papers, comments, sources, searches, and
  so on). Request and response shapes, routes, and behavior are unchanged; a
  golden route-table test asserts the API surface is identical.

## v2026.6.14

### Maintenance

- Removed dead and superseded code paths with no change to app behavior: the
  legacy pre-ADR-033 package-management API (`/api/packages`) and environment
  reconciler, an unused budget pre-flight service, two orphaned manifest-ingest
  helper services, and two unused frontend components (`LoadingState`,
  `SuperSeriesExportModal`). Compute-environment package changes continue to be
  made by editing the environment's Dockerfile/conda definition and creating a
  new version.

## v2026.6.13

### Infrastructure

- Failed infrastructure deploys now raise a "Deployment failed" notification.
  Previously the notification had no emitter and never fired on a real Terraform
  apply failure.
- Consolidated Terraform execution onto a single owner (`TerraformExecutor`).
  Removed the legacy per-component Terraform "configure" flow, which produced
  no-op plans, and its standalone component detail page. Enabling and disabling
  components on the Infrastructure > Components screen is unchanged.

### Fixes

- Notebook and RStudio container image builds are reliable again. The image was
  floating on `:latest` everywhere, which left its R too old for current
  packages and broke the build. Pinned the base image, R (4.4.3), Bioconductor
  (3.20), the CRAN snapshot, and the Python packages, and added the OpenBLAS
  runtime so the single-cell/Seurat stack installs cleanly.

## v2026.6.12

### Fixes

- Service-account-key GCP credentials now work. When `gcp_credential_source`
  was set to `service_account_key`, the stored key was read without being
  decrypted, so credential loading failed and silently fell back to the VM's
  default service account. The key is now decrypted at read time and actually
  used. Installs using the default `vm_default` credential source are unaffected.

### Internal

- Consolidated all `platform_config` access behind `PlatformConfigService`
  (`get` / `get_many` / `set`, plus a new no-decrypt `export_all` for config
  backups). Removed ~140 raw SQL statements across 44 modules. An architecture
  guard test now fails the build if any module other than the service or the
  key-rotation CLI runs raw `platform_config` SQL, keeping the encrypt/decrypt
  boundary for sensitive keys in one place.

## v2026.6.11

### Pipeline runs

- Fix a cross-sample file-contamination bug: when a selected sample had no
  linked input files, the launch used to back-fill every such sample with the
  entire experiment's FASTQ list, so one sample's process received another
  sample's reads (and duplicate renamed + raw copies). On large data this ran
  for hours before the job was killed. FASTQ-consuming pipelines (nf-core,
  rnaseq/scrnaseq) now reject samples with no input files and report exactly
  which samples are missing them.
- When some selected samples have no files, launching (and reproducing) a run
  now offers to drop those samples and continue with the rest, instead of
  failing outright.
- The Provenance tab on a Pipeline Run now lists each input file by project,
  experiment, sample, and filename instead of showing bare numeric file IDs.
- A previous pipeline run's output files are no longer fed back in as inputs to
  the next run. Run inputs now use raw uploads only by default; a new
  "include derived inputs" option opts back in. This stops the dataset from
  compounding every run (which had been causing runs to balloon and get killed).
- Pipeline output files are now associated with the specific sample they belong
  to, instead of being linked to every sample in the run. Aggregate outputs
  (e.g. MultiQC) that don't belong to one sample are still linked to all of them.

### API

- Service and adapter errors now use a typed domain-exception hierarchy with a
  structured `{detail, code}` response envelope (some errors also include a
  `details` object). As part of this, several internal (non-`/v1/integrations`)
  endpoints now return `404` or `409` where they previously returned a generic
  `400`, when that status is the semantically correct one (not found, invalid
  state, or conflict/quota). The public Integration API surface is unchanged.

### Documentation

- Aligned README and `docs/` terminology with the canonical glossary (Agent
  Review, Work Nodes, Notebook Sessions, QC Dashboards, Audit Log, Reference
  Dataset, Naming Profile, Segment, and related terms).

### Internal

- Consolidated frontend status-badge rendering into a single entity-keyed
  registry (no visual change).
- Removed verified dead code and stale phase-era mock-data and backfill scripts.

## v2026.6.10

### Architecture

- Recontracted the BioAF Adapter Layer (BAL) so compute and storage backends are
  genuinely swappable ([ADR-065](decisions/ADR-065-bal-normalized-contract.md),
  superseding ADR-020). Every adapter method now returns a typed, backend-neutral
  normalized model, each backend declares a capability set that gates optional UI
  and is enforced server-side, and a committed import guardrail keeps cloud and
  Kubernetes SDKs out of application code. GKE, GCE, GCS, Secret Manager,
  Pub/Sub, Cloud Logging, IAM, and BigQuery billing now all route through BAL
  providers. Behavior on a GCP install is unchanged.
- Added a real NFS storage backend behind the storage provider, and a proxied
  file-upload path used automatically on backends without signed-URL upload.

### Pipeline runs and notebooks

- The Pipeline Run and Notebook session detail pages now show a generic
  "Provider details" disclosure for backend specifics (job/pod/namespace) instead
  of Kubernetes-only labels, so the views read the same regardless of compute
  backend.

### Fixes

- Optional controls (cost columns, cluster autoscale and spot toggles, SSH
  connect, cellxgene, work nodes, signed-URL upload) are now hidden when the
  active backend does not support them, rather than failing when used.

## v2026.6.9

### Lab Knowledge

- New top-level Lab Knowledge section with three areas: Documents, Glossary,
  and Decision Records. Everything is org-scoped, permission-gated, audit-logged,
  and surfaced in global and quick search.

#### Lab Documents

- Store operational and institutional documents (manuals, policies, SOPs) with
  controlled tags, upload-new-version history, and archive/restore. Distinct
  from experiment-linked files in Data & Files.
- Add a document either by uploading from your device or by having the server
  pull it from a public URL, matching the Reference Data add flow.
- Open a document to read it inline (paginated PDF viewer, plus image and text
  previews; other types offer a download), and add notes to it, the same way
  comments work on literature papers.

#### Lab Glossary

- Maintain a shared glossary of lab-specific terms with definitions, aliases,
  categories, and context. Add terms manually, import a CSV/TSV, or run an AI
  scan (from an experiment, a document, or platform-wide) that uses the org's
  active LLM provider.
- The "from an experiment" scan reads exactly the material the AI Experiment
  Review uses (experiment fields, samples, pipeline runs, and QC), grounding the
  proposed terms in real lab work instead of an abstract topic.
- The "from a document" scan picks its source by searching, spanning both Lab
  Knowledge documents and Data & Files files, instead of typing a database id.
- Every AI proposal and CSV import goes through human review before it is
  committed. A banner shows when proposals are awaiting review and opens the
  review flow; rejected proposals are remembered so future scans can flag them.

#### Scientific Decision Records (SDRs)

- Capture significant scientific decisions as numbered records (SDR-001, ...)
  with a decision, justification, owner, category, and a draft -> active ->
  flagged-for-review status workflow, including supersession links between
  records.
- Date-based re-assessment triggers flag a record for review on its due date
  and notify the owner, with a one-time 7-day advance warning.

#### Data & Files

- Searching Data & Files now also surfaces matching Lab Knowledge documents
  (a lab document is still a file-like thing), each badged "Lab Document" with a
  link to its detail page. Visible only to users who can view lab documents.

### Fixes

- Lab document uploads now use an origin-aware resumable upload session, fixing
  a "Failed to fetch" error when sending the file to storage from the browser.

## v2026.6.8

### Navigation

- The left navigation can now be collapsed to a slim rail and re-expanded
  from a toggle in its header. The collapsed state persists across reloads
  in `localStorage` under `bioaf-sidebar-collapsed`.
- Only one section in the sidebar can be expanded at a time. Expanding a
  second section automatically collapses the first, and the auto-expand
  on navigation follows the same rule.
- The sidebar brand block now matches the main top bar's height so the two
  align on a single baseline.
- Adds the bioAF logo to the sidebar header next to the "bioAF" wordmark
  (and on its own when the sidebar is collapsed), with the "Comp Bio
  Automation Framework" tagline beneath the wordmark on a single line.

## v2026.6.7

### Infrastructure

- Surface the GCE machine type in the Infrastructure > Components cluster
  configuration dropdowns and add e2-family options to the Interactive Pool.
  The pool was previously locked to the n2 family, which has been repeatedly
  stocking out in us-central1 for 8-vCPU scale-ups. Each option now reads
  `<machine-type> - <cpu/memory> - <description>`, and the e2 variants are
  tagged "(high availability)" because the e2 family spills over onto
  whichever generation of host has room. e2-standard-8 is the new
  recommended interactive size.
- Default the interactive node pool's machine type to e2-standard-8 (was
  n2-standard-4). e2-standard-8 has the same shape as n2-standard-8 (8 vCPU
  / 32 GB) but is allocated against any compatible host generation, so it
  almost never stocks out. The larger shape also unlocks Medium notebooks
  on a fresh install without operator intervention. Migration 093 updates
  the platform_config row only when it still holds the prior default;
  operators who already picked a different machine type keep their choice.

### Fixes

- Fix notebook launches failing with 401 Unauthorized after a fresh install
  or compute teardown + redeploy. The out-of-cluster Kubernetes client was
  setting the bearer token via `Configuration.api_key`, which the current
  `kubernetes-python` release silently drops when no OpenAPI security scheme
  references it. Every request went out anonymously and GKE responded 401.
  The notebook, cellxgene, and compute adapters now install the
  `Authorization` header on the `ApiClient` directly via `set_default_header`.
- Update the three raw-httpx callers (notebook session sync, notebook
  loadBalancer-IP poller, cellxgene loadBalancer-IP poller) to read the
  bearer token from `ApiClient.default_headers["Authorization"]` instead of
  `Configuration.api_key`. The previous reads would `IndexError` once the
  setter stopped populating `api_key`.
- Invalidate the cached Kubernetes API client for the notebook adapter when
  `platform_config` reports a different cluster endpoint or CA cert than
  what the cached client was built for. Previously a cluster teardown and
  redeploy would not take effect until the 45-minute GCP access token TTL
  elapsed, so notebook launches in that window kept hitting the old (dead)
  cluster and 401ing.

### Notebooks + Work Nodes

- Backend now classifies failed sessions with a `failure_reason` + human-readable
  `failure_message`, so the UI can distinguish "Resource Failure" (GCE zone
  exhausted, image pull failed, OOM, quota exceeded) from a generic "Failed".
  Sessions also carry a `requested_disk_gb` field set at launch from the pool
  or VM boot disk. Notebook + work-node responses now expose the
  associated `project` (in addition to the existing `experiment` for notebooks)
  so the table can render a single "Linked to" column.
- The session-list endpoints accept a `bucket` query parameter:
  - `bucket=active` returns only non-terminal sessions (pending, starting,
    running, idle, stopping).
  - `bucket=recent` returns sessions created in the last 24h, any status.
  - `bucket=all` (or omitted) returns everything.
  Unknown bucket values are rejected with HTTP 400.

## v2026.6.6

### Workbench

- Collapse the Work Node launcher from a 6-step wizard into a single
  Configure step plus Review, matching the Notebook launcher: machine
  profile, environment, Link to (Experiment / Project toggle + dropdown),
  input files, then GitHub repos. Machine selection uses 7 curated
  profile cards (5 CPU tiers plus GPU and high-memory defaults), with
  an Advanced expander that still surfaces the full GCE catalog.
- Surface the input file picker inline as soon as an experiment is
  selected, in both the Notebook and Work Node launchers. The old
  "Select files (N available)" link sat below the modal viewport and
  was easy to miss.
- Replace the legacy "Include FASTQ and BAM files" checkbox with a
  filter chip bar on the file picker: Defaults (10x cellranger trio
  plus h5ad), H5, CSV/TSV, Reports, FASTQ, BAM, Other. On open, only
  Defaults is active and matching files are pre-checked, so the common
  scRNA path needs zero clicks.
- Close the Work Node launch dialog immediately on Launch click and
  show a provisioning banner on the Work Nodes page. Errors surface
  in the banner with a Dismiss control. Removes the "is this hanging?"
  pause where the only feedback was a subtle "Launching..." label
  inside the dialog.
- Prompt before launching a Notebook or Work Node without any input
  files. Work Node additionally warns when GitHub repos are configured
  but none are linked to the run.

## v2026.6.5

### Compute

- GKE node pools (default bootstrap, pipelines, interactive) now use
  `pd-standard` disks instead of GKE's default `pd-balanced`. This
  matches the system and pipeline-head pools, which were already on
  `pd-standard`. The change cuts boot-disk cost by ~60% per node and,
  more importantly, removes the pipeline and interactive pools from
  the `SSD_TOTAL_GB` regional quota: a fresh install previously
  consumed 200 GB of SSD quota at idle (one pipelines node + one
  interactive node at GKE's 100 GB pd-balanced default), and at peak
  could blow past the 300 GB default limit during autoscaler retries.
  Scratch I/O for nf-core pipelines and notebook sessions is dominated
  by GCS round-trips and memory, so the throughput difference is not
  observable in practice.
- The bioAF app VM created by `install-gcp.sh` now provisions its
  boot disk as `pd-standard` instead of `pd-ssd`. Postgres on the app
  VM is far below the workload where SSD makes a measurable
  difference, and this drops the install's SSD footprint to zero.
- The optional Meilisearch component's 20 GB data disk moves from
  `pd-ssd` to `pd-standard`. At bioAF's scale the entire search index
  fits in RAM after warmup, so disk latency only matters for cold
  reads and indexing. Worth revisiting if Meilisearch is ever wired
  into the user-facing search path and a real workload shows up.
- Existing installs adopt the GKE pool changes by going to
  Infrastructure > Components and clicking Teardown, then Deploy.
  Teardown destroys the cluster and its node pools but leaves storage
  buckets and your data untouched; Deploy rebuilds the cluster with
  the new pd-standard disks. Total compute unavailability is roughly
  20-25 minutes; Postgres on the app VM is not touched at all. The
  in-app "Check for Updates" / "Apply Updates" flow is additive-only
  by design and will report the node pool replacement as a destructive
  change without applying it, which is correct: the redeploy path is
  the right tool for this kind of immutable-field change. The app VM
  boot disk change is install-time only; existing app VMs keep their
  `pd-ssd` boot disk until manually migrated.

## v2026.6.4

### Infrastructure menu

- Removed the Infrastructure > Compute page along with the Job Browser and
  Quotas pages it linked to. The status metrics they showed were duplicated by
  the dashboard and Cost Center, the node-pool internals were unactionable for
  non-technical users, and the configuration knobs already live in the
  Component Catalog. Job cancel/resubmit and per-user spend controls will be
  reconsidered in the experiment, pipeline, and Cost Center surfaces where
  users actually look for them.
- Stale bookmarks to `/compute`, `/compute/cluster`, `/compute/jobs`, and
  `/compute/quotas` now redirect to the dashboard.
- The backend endpoints those pages consumed are removed:
  `/api/v1/infrastructure/compute/{status,metrics}`, `/api/compute/cluster`,
  `/api/compute/jobs*`, `/api/compute/budget`, and `/api/quotas*`. The BAL
  compute adapter (`get_compute_adapter`) is unaffected; it remains the
  abstraction used by pipeline runs, work nodes, and the cost service.

## v2026.6.3

### Naming Profiles

Replaced the original Naming Profiles feature with a parse-only, template-driven design.
See [ADR-058](decisions/ADR-058-naming-profile-parse-only.md).

- Naming Profiles now read information **from** filenames; bioAF never renames files
  based on a profile. The original closed enum of segment field names is gone, replaced
  by an unbounded, template-driven field vocabulary.
- A new wizard lets a team author a profile with three segment shapes: `number`
  (e.g. `SMP0042`), `string` (e.g. `req-bmills` with inner separator opposite the
  delimiter), and `date` (`YYYYMMDD`, `YYYY-MM-DD`, or `YYMMDD`). Non-date segments
  carry a 1-4 letter identifier so order in the filename does not matter.
- Three system segments (Project / Experiment / Sample) are always available regardless
  of which Experiment Template is selected.
- The wizard supports a live test field: paste a real filename and see what the
  in-progress profile would parse out, with unrecognized tokens and warnings.
- Clicking a saved profile opens a detail modal with an example filename, the parser
  test, and an Edit button.
- Experiment Templates and Experiments both gain an optional `naming_profile_id`.
  Experiments inherit the template's default and can override it per-experiment.
- Auto-ingest is temporarily disabled (returns 503 on `POST /api/ingest/simulate`) while
  the follow-up rework picks profile selection at parse time. Flip
  `AUTO_INGEST_DISABLED` in `app/services/auto_ingest_gate.py` to re-enable.

## v2026.6.2

### Reference data

- The URL importer now resumes a dropped download via HTTP
  `Range: bytes=<N>-` instead of starting over from byte 0. When the
  source CDN closes the TCP connection mid-stream (a 10x Genomics
  11.4 GB reference died at 7.1 GB with `peer closed connection without
  sending complete message body`), the importer reissues the GET with a
  Range header pointing at the next byte it needs, the server returns
  `206 Partial Content`, and only the remaining bytes are re-fetched.
  If the server doesn't honor the Range request (returns `200 OK` with
  the full body), the importer falls back to a clean restart so the
  final object is still correct. Up to 3 attempts with 5s / 10s / 20s
  exponential backoff.

- To support resume cleanly across all extract modes
  (`none` / `gzip` / `tar` / `tar.gz`), the source URL is staged to a
  local tempfile during the download phase and only uploaded to GCS
  once the download finishes (and the optional `.md5` verification
  passes). This requires `<size of largest reference>` of free space
  on the backend container's `/tmp`. On a 10 GB import that's a
  one-time scratch cost; the tempfile is deleted as soon as the upload
  completes (or the import fails).

- MD5 verification now happens before any bytes hit GCS. Previously the
  importer uploaded as it streamed and deleted the blob on mismatch;
  now a mismatch means no blob is ever created, so a failed MD5 leaves
  the references bucket clean by construction.

- The URL-import path now finalizes the dataset row after the worker
  finishes. Previously `ReferenceImportProgress` reached `active` but
  `ReferenceDataset.status` stayed at `uploading` forever, so the UI's
  `Importing` badge persisted even on a completed 10.66 GB import. The
  service now writes a `ReferenceDatasetFile` per imported file,
  aggregates `total_size_bytes` / `file_count` / `md5_manifest_json`,
  flips `dataset.status` to `pending_approval` for public datasets or
  `active` for internal (matching the upload-flow rule), and writes an
  `import_completed` audit entry.

- The Type column on the reference detail page now shows a friendly
  label for the common bioinformatics formats and STAR genome-index
  files (`FASTA`, `FASTA index`, `GTF`, `VCF`, `BAM`, `AnnData`, `Loom`,
  `Matrix Market`, `STAR genome`, `STAR SA index`, etc.) instead of an
  em-dash. The new `detect_reference_file_type` is applied on write
  (URL-import finalization persists it) and as a read-side backfill in
  the detail response, so already-imported datasets light up without a
  data migration. Unknown extensions still render as the empty-value
  placeholder; the detector does not invent a category.

- For reference datasets already stuck in `uploading` from before the
  finalize fix landed (or any future case where the backend crashed
  between worker completion and the finalize step), the detail page
  now shows a `Finalize import` button alongside `Cancel import`
  whenever the worker reports `finalizing` or `active` but the dataset
  row is still `uploading`. The button POSTs
  `/api/references/{id}/recover-finalize`, which lists the blobs that
  exist under the dataset's `gcs_prefix`, builds an `ImportResult`
  from what's actually there, and runs the standard `finalize_import`
  -- so a 10 GB stuck row can be recovered without re-downloading
  anything.

## v2026.6.1

### Security

- Bump `dompurify` 3.4.4 to 3.4.7 to patch the XSS-via-selectedcontent-reclone
  advisory (Dependabot alert #54, high).
- Bump `idna` 3.11 to 3.17 to patch an IDNA bypass of the CVE-2024-3651 fix
  (Dependabot alert #52, medium).

## v2026.6.0

### Reference data

- Reference data import-from-URL works end to end. The endpoint previously
  500'd on every call because the backend tried to load a kubeconfig that
  doesn't exist in the VM-resident container, and the importer image and
  service account it referenced had never been built. The import now
  runs as an in-process asyncio background task in the backend: the
  HTTP request returns immediately after creating the dataset and
  progress rows, and the task streams the source URL straight into GCS
  via the existing `UploadService` credentials, optionally verifies an
  upstream `.md5` file, and optionally extracts gzip / tar / tar.gz
  archives. Progress is written directly to `ReferenceImportProgress`
  per chunk so the Import Status modal updates in real time. There is
  no GKE Job, no importer image, no internal callback token, no
  separate KSA -- the worker code is the running backend code, so a
  dev / branch build never desynchronizes from the worker the way a
  Pod-based design would.

- A backend restart mid-import leaves the row in whichever state was last
  reported (typically `downloading`) and does not resume; the user
  cancels the stuck import (existing `Cancel` button on the Import
  Status modal) and retries.

- The reference detail page now shows in-flight import progress and a
  `Cancel import` button when the dataset is in the `uploading` state,
  and an error banner with a `Delete` button when the dataset is in
  the `failed` state. Previously these controls were only on the
  import wizard, so navigating away during a long download left no way
  to see progress, cancel, or clean up a stuck or failed dataset.

- Force GCS uploads to a resumable / chunked upload with an 8 MiB
  chunk size on every blob the importer writes. Without this the
  google-cloud-storage SDK tries to buffer the entire body in memory,
  which back-pressures the URL stream and silently stalls multi-GB
  imports well before they finish (e.g., a 10 GB 10x Genomics
  reference would freeze around 56 MB). With chunked uploads, each
  8 MiB block is PUT to GCS as soon as it has been read.

- Merge "Add Reference" and "Import from URL" into a single
  "Add Reference Data" button. The unified page has an Upload / URL
  Import toggle at the top and renders the matching form. The
  "Upload new version" button on the reference detail page now
  deep-links into the same page with the Upload side preselected.

- The version field on both forms is now optional and auto-populated.
  When the user enters or selects a name + category, the page fetches
  the existing versions for that name and prefills the field with the
  next `v<N>` (or `v1` if this is the first version). Users keeping
  their own naming convention (e.g., `GRCh38.p14`) can still type any
  value to override.

- The URL Import form now auto-selects the extract mode from the
  source URL's file extension: `.tar.gz` / `.tgz` -> `tar.gz`,
  `.tar` -> `tar`, `.gz` -> `gzip`, anything else -> `none`. As soon
  as the user changes the extract dropdown themselves, later URL edits
  no longer overwrite their selection.

## v2026.5.27

### Setup wizard

- Add a "Select Components" step at the end of the wizard. After the user
  picks Kubernetes and kicks off the stack deploy, the wizard surfaces the
  same component grid as the post-install Infrastructure > Components page
  with `nextflow` and `jupyterhub` pre-checked. Selections are queued
  immediately, and the new "Deploying" step shows live per-component status
  (queued, building, ready, failed) so the user can leave with confidence
  that the system will be ready for their first experiment and pipeline
  without having to re-open the Infrastructure menu.
- Add a "Back" link on every step from Create Admin through Select Stack,
  preserving previously entered field values. Back is hidden once the
  Terraform deploy has been triggered.
- Re-submitting an already-completed wizard step no longer fails. If the
  user goes back to a finished step and clicks Continue with unchanged
  values, the wizard advances without re-calling the backend. If the user
  edits a value, the wizard shows the diff and asks to confirm the
  overwrite. A "Forward" link appears alongside Back on completed steps so
  the user can go back to verify a value (e.g. "which email did I use for
  admin?") and forward again without re-submitting. The Create Admin
  backend endpoint is now idempotent: a second call with the same setup
  token updates the existing admin instead of returning 409.
- Widen the setup card so the 10-step indicator has breathing room.

### Component lifecycle

- Add a `queued_for_infra` component state and a `process_queued_components`
  orchestrator that drains queued components as readiness flips: cluster-only
  components (`nextflow`, `snakemake`, `qc_dashboard`, `meilisearch`) move to
  enabled when the cluster is up; image-bound components (`jupyterhub`,
  `rstudio`, `cellxgene`) kick off Cloud Build as soon as storage is up and
  flip to enabled once both image and cluster are ready. The orchestrator
  runs from `stack/deploy-background`, the storage- and compute-ready hooks
  in `deploy_stack`, and each image poll's SUCCESS branch.
- Add `POST /api/components/select-batch` for the wizard to queue components
  transactionally, validated against the canonical Kubernetes component list.
- Surface `has_in_flight_components` on `GET /api/bootstrap/status` so
  returning users mid-deploy can be routed back to the components view.
- `POST /api/v1/infrastructure/stack/deploy-background` now records
  `compute_stack` in `platform_config` up front so the wizard's component
  fetch resolves to the right list before the compute module finishes.

### Fixes

- Close a drift between `KUBERNETES_COMPONENTS` and `COMPONENT_CATALOG`: the
  toggle endpoint accepted `jupyterhub` while the catalog only had
  `jupyter_k8s`, so the status flip in the image services was a silent no-op
  against a non-existent catalog entry.
- Render `queued_for_infra` as a "Queued" badge on the existing components
  page instead of falling through to the default "Disabled" treatment.
- Drop the dollar-estimate badges from per-component cards in the wizard to
  match the post-install page.

## v2026.5.26

### Notebook sessions

- Add larger notebook resource profiles for real single-cell work. The ladder
  is now Small (2 CPU / 8 GB), Medium (4 CPU / 16 GB), Large (8 CPU / 32 GB),
  X Large (16 CPU / 64 GB), and XX Large (16 CPU / 128 GB). The previous
  options topped out at 8 CPU / 16 GB, too small for Seurat/scanpy integration.
- Redesign the launch modal's resource profile picker as a full-width list of
  rows (tier name, CPU/RAM, and a short use-case description), matching the
  work-node machine-type picker so the full range of tiers is legible. The
  modal now pins the launch buttons so they stay visible while the body
  scrolls.
- Gate resource profiles to the interactive GKE pool's node size. Notebook pods
  run with requests == limits on the interactive pool, so a tier only schedules
  if it is strictly smaller than a single node. Tiers that exceed the configured
  `k8s_interactive_machine_type` are now shown but disabled; clicking one
  explains that an admin must increase the interactive pool. Prevents notebooks
  silently sitting in Pending when a too-large profile is chosen.

### Infrastructure

- Surface the notebook tiers supported by the interactive pool's configured
  machine type in Infrastructure > Components. The Interactive Pool status card
  now shows "Machine Type: \<Tier\> (\<machine_type\>)" (e.g. "Medium
  (n2-standard-8)") and a "Supports ... notebooks" line; the Cluster
  Configuration form refreshes the supports line live as the dropdown changes.
- Extend the interactive pool dropdown with `n2-standard-32` (compute-intensive
  analysis) and `n2-highmem-32` (extreme memory workloads). The previous top
  option (`n2-highmem-16`) only unlocked through Large, leaving X Large and
  XX Large unreachable from the UI; admins can now pick a machine that
  unlocks every notebook tier.
- Remove the disconnected `interactive_pool_machine_type` /
  `interactive_pool_max_nodes` fields from the K8s Interactive Node Pool
  component. They saved to component state but were never applied; the pool is
  sized by the Terraform-wired cluster config (`k8s_interactive_machine_type` /
  `k8s_interactive_max_nodes`) in Infrastructure > Components, now the single
  source of truth.

### Notebook environments

- Expand the default notebook image with the packages a bioinformatician
  actually needs: single-cell (scanpy, anndata, scvi-tools, harmonypy,
  scrublet, doubletdetection, celltypist, decoupler, muon, scVelo; Seurat with
  hdf5r, harmony, and presto), bulk RNA-seq differential expression (DESeq2,
  edgeR, limma), and enrichment/annotation (clusterProfiler, fgsea, SingleR,
  org.Hs.eg.db, org.Mm.eg.db).

### Work nodes

- Fix work nodes getting stuck in "Starting" even after the VM is up and SSH
  reachable. The launch request now commits the "starting" status before
  creating the VM and no longer rewrites status/access_url afterward, so the
  background readiness poll's "running" transition (and SSH URL) is no longer
  clobbered by the launch request's own commit.
- Make the work-node boot disk size and type configurable from Workbench
  Settings (default 100 GB pd-ssd, down from a hardcoded 200 GB). pd-ssd and
  pd-balanced both count toward the regional SSD_TOTAL_GB quota, so a large
  default could exhaust it and fail launches with a quota error; operators can
  now shrink the disk or switch to pd-standard (which uses the separate HDD
  quota) per their workload.
- Make multi-zone failover actually work when a zone is out of capacity.
  `instances.insert` is asynchronous, so a `ZONE_RESOURCE_POOL_EXHAUSTED`
  stockout only surfaced when the operation was resolved, which the launcher
  never did. As a result the failover loop broke on the first zone, the launch
  silently never created a VM, and it failed five minutes later with a
  misleading "no external IP" error. The launcher now resolves the insert
  operation so a stockout advances to the next zone in the region.

### Fixes

- Stop the default notebook image from silently shipping without R packages
  such as Seurat. `install.packages()` returns success even when a package
  fails to build, so the image now installs R packages as precompiled binaries
  from the Posit Public Package Manager and fails the build if any expected
  package is missing.

## v2026.5.25

### Notebooks

- Rebuild the Default Notebook environment as a Conda specification. It had
  drifted to a hand-maintained Dockerfile whose image build failed, and it now
  ships the full single-cell stack again: scanpy, anndata, scvi-tools,
  harmonypy, scrublet, and gseapy on the Python side, plus Seurat and the core
  Bioconductor packages (SingleCellExperiment, scran, DESeq2, edgeR, limma,
  clusterProfiler, fgsea, ComplexHeatmap, and friends) reachable from R through
  the Jupyter R kernel.

## v2026.5.24

### Networking Settings

- Settings -> Networking now matches the real bioAF install topology (single
  VM behind nginx) instead of the GKE Ingress topology assumed by the
  initial release. The certificate status pill is now driven by the actual
  on-disk nginx certificate: if `/etc/nginx/certs/tls.crt` is currently
  valid and its Common Name or a SubjectAltName matches the configured
  FQDN, the card shows the cert as Active; otherwise it shows as Not
  requested so the operator knows to install one.
- Clicking **Request certificate** now returns an operator-facing
  instruction with the exact certbot command to run on the host, rather
  than recording a fake "Provisioning" state that never advances.
  Automated, in-UI Let's Encrypt issuance is tracked as a follow-up that
  requires a host-side cert agent on the VM.
- The unused GKE-targeted helm scaffolding (`ManagedCertificate` template
  and the `networking.gke.io` RBAC role) has been removed from the chart.
- Internal: removes `KubernetesNetworkingApplier` and replaces it with
  `VmNginxApplier`. `get_networking_applier()` no longer branches on
  `BIOAF_COMPUTE_MODE`. The applier Protocol is unchanged, so the Settings
  page, the reachability test, and the HTTPS-enforcement flag are
  unaffected.
- The cert status pill now reflects the actual on-disk certificate at every
  page load: a stale "Provisioning" cached from an earlier click on a
  previous build is cleared and replaced with the truthful state as soon as
  the page loads.
- When the cert request returns the manual-setup instructions (current
  default on VM installs until the host-side cert agent ships), the UI
  shows a structured "Manual setup required" callout with the certbot
  command in a code block and a Copy button, instead of the previous
  single-line red `ApiError: ...` toast.
- New installs are now ready for Let's Encrypt out of the box:
  - `install-gcp.sh` installs `certbot` and creates `/var/www/letsencrypt`
    on first boot of the VM, alongside the existing Docker install.
  - `./install.sh prepare-letsencrypt` installs certbot + creates the
    webroot on any Debian/Ubuntu host. `./install.sh` (full install) also
    runs this best-effort.
  - `docker/nginx.conf` now serves `/.well-known/acme-challenge/` over HTTP
    on port 80 from a new bind mount, so `certbot certonly --webroot -w
    /var/www/letsencrypt` works without stopping nginx.
  - The applier's instruction text has been tightened to include the
    explicit `cp /etc/letsencrypt/live/<fqdn>/{fullchain,privkey}.pem
    docker/certs/...` commands and the `./bioaf restart` that picks up
    the new cert.
- The backend container now mounts `docker/certs` so the networking
  applier can read the live nginx cert. Without this mount the cert pill
  stayed at "Not requested" even after the operator installed a valid
  Let's Encrypt cert.
- `https_enforced` is now driven by the install topology rather than a
  DB flag the operator must toggle: VmNginxApplier reports it as always
  true because nginx.conf unconditionally redirects HTTP to HTTPS. The
  cert card now shows the green "HTTPS is enforced" indicator immediately
  and hides the "Apply HTTPS and restart" button (which had no effect on
  VM installs anyway).
- The "Request certificate" button is hidden once the cert pill shows
  active. Operators no longer see a stale CTA prompting them to repeat
  work that has already been done.

## v2026.5.23

### Networking Settings

- New **Settings -> Networking** page lets an operator configure the public
  hostname and domain, verify the FQDN routes to this instance, request a
  Google-managed TLS certificate, and enforce HTTPS with a controlled
  service restart. The page is a three-card wizard: each card unlocks the
  next based on the underlying state, so the operator cannot request a cert
  before the FQDN is verified or enforce HTTPS before the cert is active.
- The reachability check is a loopback through public DNS: bioAF writes a
  one-time nonce, then calls itself at `https://<fqdn>/api/v1/settings/networking/self-check`
  and confirms the response carries the nonce. This proves not just that DNS
  resolves, but that requests actually return to this bioAF instance.
- HTTPS is attempted first (certificate verification disabled, since the
  cert may not yet cover this hostname), with an HTTP fallback for the
  pre-enforcement state.
- Reachability failures are translated into human-readable detail with a
  next action: DNS resolution failed ("wait for negative DNS cache to
  expire, then retry"), connection refused ("check the Ingress is routing
  port 443 for this FQDN"), TLS handshake failed ("the cert may not yet
  cover this hostname"), and so on. The raw libc error strings no longer
  leak into the UI.
- Clicking **Refresh status** on the certificate card now shows a
  "Refreshing..." state on the link, briefly outlines the status pill on
  completion, and stamps a "Last checked HH:MM:SS" line so the operator can
  see the poll happened even when the status itself did not change.
- bioAF still does not manage DNS or external OAuth/SSO callback URLs.
  Those remain the operator's responsibility and are flagged on the page.
- All mutating actions are gated by the `infrastructure:edit` permission
  and recorded in the audit log.

## v2026.5.22

### Fixes

- Fix every nf-core pipeline run failing at the MULTIQC step with
  `java.lang.StackOverflowError`. The generated `nextflow.config` set the
  MULTIQC `ext.args` to a self-referential closure
  (`{ (task.ext.args ?: '') + ' --export' }`) that recursed forever when
  Nextflow resolved it. `ext.args` is now a plain `--export` override.

## v2026.5.21

### Password reset

- Password reset emails now contain a working reset link (valid for 60 minutes)
  alongside the 6-digit code. Following the link opens a page where you enter the
  code, set and confirm a new password, and are redirected to sign in. This
  replaces the old email that contained only a bare code with nowhere to use it.
- Add a "Forgot password?" link on the sign-in page so users can request a reset
  themselves.
- In Settings > Users, an admin can always set a user's password manually ("Set
  Password Manually"), even when SMTP is configured; previously the manual option
  was hidden whenever email reset was available.
- The reset link in the email is now an absolute URL (built from the request host
  and scheme) instead of a host-less path that browsers rejected.
- Sending a reset email now reports a real failure (e.g. bad SMTP credentials)
  instead of falsely claiming success, and the confirm button shows a working
  state while it sends so it is clear the click registered.

### Profile

- Clicking your name in the top-right header now opens a single Profile page with
  tabs for Account, Session Credentials, Git SSH Key, and Notifications.
- The Account tab shows your email and role and lets you set your display name and
  change your password. Your name (falling back to your email) is what now shows
  in the header.
- Remove the role badge from the header, the username/role block from the bottom
  of the sidebar, and the Profile menu from the sidebar navigation.

### Fixes

- Allow deleting a deactivated user who never logged in even if an admin had sent
  them a password reset. The pending reset code no longer blocks the deletion, and
  the admin's action remains recorded in the audit log.
- Outbound email no longer stops working after a rebuild or restart. The saved SMTP
  password was reloaded from the database without being decrypted, so the server
  login used the encrypted value and failed until the password was re-entered and
  saved again. It is now decrypted on load.

### Security

- The SMTP password is scrubbed from application logs. A redaction filter on every
  log handler replaces the live value with `***`, so the credential cannot leak
  through a log line, exception, or traceback.

## v2026.5.20

### Dashboard

- Replace the fixed infrastructure widget grid with a customizable, role-aware
  dashboard. A gear menu lets each user choose which widgets to show; the choice
  persists per user, and a sensible default set ships per role. Widgets are only
  offered and rendered when you have permission to view the data they show.
- Add dashboard widgets: experiments status, active pipeline runs, failed runs
  (with a 24h/12h/1h window), runs awaiting review, queue depth, my custom
  pipelines, my active sessions (notebooks and work nodes), recent plots, recent
  literature, my reading list, team output this week, cost vs budget, cost trend,
  infrastructure health, backup status, auto-ingest activity, pending invites,
  and the activity feed.

## v2026.5.19

### Fixes

- Fix BigQuery billing export verification failing with a 403
  (`bigquery.tables.list denied`). The dataset read grant was landing on the
  project's default compute service account instead of the service account the
  backend actually queries as (`bioaf-app`), so verification and cost sync could
  never read the dataset. The grant now targets the runtime service account, and
  clicking **Verify** on an already-affected install self-heals the permissions
  by re-applying the billing export module, then completes: no manual `gcloud` or
  `bq` commands required.

## v2026.5.18

### Search

- Add a full search results page at `/search`, reached by pressing Enter in the
  global search bar instead of picking one of the dropdown hits. It searches
  experiments, samples, pipeline runs, files, projects, pipeline definitions,
  and literature papers, matching both names and content (descriptions,
  abstracts, and the like), and hides any type you do not have permission to
  view.
- Results are a single relevance-ranked list of cards, each tagged with its
  type and a context line that tells similar-looking results apart (for
  example, four files with the same name by the run that generated them and
  their sample). A type filter narrows results to one kind and shows a per-type
  count.
- Experiment result cards show the parent project, the number of samples,
  files, and pipeline runs, and the last activity date.
- Clicking a result takes you straight to the item.

## v2026.5.17

### Results and QC

- Surface AI Review on the QC report. A minimizable "AI Reviews" panel at the
  top of the report lists the run's review cards (click to open the full
  review), and a "Run AI Review" / "Re-run AI Review" button starts a review.
  This appears on the standalone QC dashboard, the Pipeline Run Results tab,
  and the Experiment Results tab.
- Anyone who can view experiments or pipelines can now read AI reviews on the
  QC report; running or dismissing a review still requires the AI Review
  permission.
- The Experiment detail Results tab now opens the same full QC report used
  elsewhere in a modal (click outside to close), instead of a reduced
  look-alike.

### Fixes

- Fix broken plot previews on the Experiment Results tab (PDF plots now show
  their thumbnail and open the plot viewer, matching the Plot Archive).
- Show full context on the Experiment Results tab QC cards (pipeline, project,
  experiment, and samples) instead of just the run number.
- Show the AI Review trigger to computational-biology users, not only admins.

### Permissions

- The Results menu and the Results tabs are hidden from users who cannot view
  experiments or pipelines.

## v2026.5.16

### Notifications

- In-app notifications are now clickable and open the item they refer to: a
  completed run's QC dashboard, an experiment, an uploaded file, and so on.
  Clicking still marks the notification read. Existing notifications are
  backfilled so they link too.

### Navigation

- Surfaced Experiments as a top-level sidebar section (it was nested under
  "Projects"); the sub-menu is unchanged.
- Renamed the two identical "Environments" sidebar entries to "Pipeline
  Environments" and "Compute Environments".
- Reordered the sidebar to lead with the science: Dashboard, Experiments,
  Pipelines, Results, Workbench, Data & Files, Profile, Infrastructure, Settings.

### Global shell

- Added a global search box to the header to jump to any experiment, sample,
  pipeline run, or file by name (results appear after you pause typing).
- Added a "+ New" quick-create menu (New Project, New Experiment, New Sample).

### Results

- The QC dashboard detail is now labeled by Project / Experiment / Pipeline and
  links back to its pipeline run, instead of the unplaceable "QC Dashboard -
  Run #N".

## v2026.5.15

### Settings

- Notebook settings and work-node settings are now a single **Workbench
  Settings** page (Settings > Workbench Settings) with separate Work Nodes and
  Notebooks cards.
- Slack configuration now lives only in Settings > Integrations (Slack tab). The
  duplicate standalone Slack settings page was removed and its URL redirects
  there.

### Fixes

- The Job Browser and Quotas buttons on Infrastructure > Compute work again.
  They were previously caught by redirects that bounced back to the cluster page.

### Removed

- Cleaned up duplicate and unreachable pages left over from earlier navigation
  changes (old Results, Data, Pipelines, References, and Compute landing pages,
  the standalone component catalog, the ingest dashboard, and the global pipeline
  triggers page). Their old URLs redirect to the current locations. Automated
  pipeline runs are configured per experiment, from the experiment's Pipeline
  Runs tab.

## v2026.5.14

### Infrastructure

- "Check for Infrastructure Updates" no longer fails its background apply with
  a GCP 400 ("Must specify a field to update"). GKE node pools stop churning on
  a no-op `node_locations` diff, and the additive-only apply now skips a benign
  no-op update instead of aborting the whole batch.
- Recent Operations spells out why a plan run ended instead of showing a bare
  "cancelled": "No changes" when nothing was planned, "Not applied" when changes
  were found but not applied by that run, and the abandon reason in a tooltip for
  user-cancelled runs.

## v2026.5.13

### Literature

- New Literature Library under Data & Files. Upload PDFs and bioAF
  extracts the title, authors, DOI, and abstract automatically. Add
  threaded comments per paper, track your own reading status, and
  associate papers with experiments or projects so they show up where
  your work lives.
- Search across PubMed, bioRxiv, Europe PMC, and Semantic Scholar from
  one place. Results stay outside the Library until you tick the ones
  you want and click "Add to Library". Inline HTML tags and entities in
  titles and abstracts are cleaned on ingestion so display is plain
  text. Dedup by DOI prevents the same paper appearing twice.
- New "Lit Review" job on experiments: the platform asks your active
  LLM to generate adjacent search queries, pulls candidate papers from
  every enabled source, then scores them for relevance. Top picks are
  added straight to the Library, associated with the source experiment,
  and tagged with an "AI Lit Review Bot" note on the paper detail
  explaining why each was recommended.
- Library filters now use independent toggles for Active / Dismissed /
  Read / Unread / Reading plus project and experiment association
  pickers. Each row shows multiple status flags at once (e.g. dismissed
  and read together). Multi-select + bulk Associate works inline.
- Agent Review now reads from the library too. Abstracts and team
  comments on papers associated with the experiment can be bundled
  into the Agent Review prompt; admins control which inputs are on
  per org, project, or experiment, and can set a token budget so
  large libraries do not blow up the review.
- Export citations as BibTeX or RIS from any paper detail page; bulk
  export covers all papers in the current filter or scope.
- Read uploaded PDFs in the app: the paper detail page now has a
  paginated reader that shows one page at a time with Prev / Next and a
  page counter, plus a Download link. Your reading status advances as you
  read: reaching the second page marks a paper Reading and reaching the
  last page marks it Read (it only ever moves forward, so it never undoes
  a status you set by hand).
- Delete a paper from the Library (admin / comp_bio): this removes the
  uploaded PDF and any stored files from cloud storage to free space, and
  dismisses the paper so it leaves your active Library and future AI
  Literature Review. Its abstract, metadata, comments, and history are
  kept, and an admin can reverse the dismissal later (the PDF would need
  to be uploaded again).
- Automated AI Literature Review (Settings > Integrations > LLMs): turn on
  a daily, weekly, or monthly cadence and bioAF runs Lit Review on its own
  for experiments that gained new samples or pipeline runs since their last
  automated review. You pick the first-run date and time; it then repeats on
  the chosen cadence. New papers land in the Library with the AI note;
  dismissed papers and papers below the relevance lower bound are never
  re-recommended. A configurable cap limits how many experiments run per
  cadence (oldest activity first; the rest roll to the next run). When an
  automated run adds papers, the affected users get an in-app notification.
- Bulk Dismiss in the Library: when papers are selected, a Dismiss button
  appears next to Associate and Clear so you can dismiss several at once when
  you immediately recognize they won't fit. Dismissal is org-wide and
  reversible by an admin, same as dismissing a single paper.
- Associate a paper from its detail page: the Associations card now has an
  Associate button (the same Project / Experiment picker as the Library), so
  you can link a paper to your work while you're reading it instead of going
  back to the Library list.
- Agent Review of a pipeline run now checks the results against the
  experiment's associated literature and flags results that are unexpected
  or contradict prior work (a default-on, admin-toggleable review topic).
  When a paper's full text is included in the review, the assistant cites
  the page; uploaded PDFs are now stored with page markers so those
  citations resolve.

### Fixes

- Agent Review's "Pipeline-specific biological signals" section is now selected
  by default (all of its assay-specific topics), matching the other sections.
- Agent Review no longer gets stuck after a failed run. If a review job hit an
  unexpected error while preparing its input or calling the LLM (or its worker
  stopped), it could be left in an "in progress" state, after which every new
  review attempt failed silently with "Request failed". Now: unexpected errors
  mark the job failed with the real reason shown on the card; a genuinely
  in-progress review shows a clear "already in progress" message instead of the
  generic one; and a review left in-progress past the longest plausible run is
  automatically reaped on the next attempt, so a stranded review can no longer
  block all future reviews until a restart.
- Infrastructure > Components now lists every provisioned GCS bucket. The
  references and literature buckets were missing because the metrics read
  path queried an incomplete set of bucket-name keys; it now derives the
  keys from the same source the listing iterates, so the view reflects
  what is actually deployed.
- The paper-detail PDF reader no longer compresses pages vertically. The
  page now keeps its true aspect ratio instead of being squished to fit
  the viewer height.
- Uploading a paper that already exists in the Library (for example one
  added earlier from a search or AI recommendation) now attaches the PDF
  to that existing entry instead of just taking you to it with no file
  saved. The matched paper is also pulled into the Library if it was not
  already there.

## v2026.5.12

### Internal

- Rewrite the stack-deploy error sanitizer to return the matched allowlist constant rather than the input string. Output to the client is identical, but CodeQL now recognises the result as untainted.

## v2026.5.11

### Internal

- Add an explicit `os.path.basename` barrier after the restore-filename regex check so CodeQL's path-injection taint tracker recognises the sanitization. No behavior change for any user.

## v2026.5.10

### Security

- Harden the database restore endpoint against path-traversal: the restore request now rejects any filename that isn't a real `pgdump-<timestamp>.dump` produced by the backup service. No effect on legitimate restores from the UI.

## v2026.5.9

### Internal

- Drop the unused `scripts/seed_poc_data.py` POC seed script. The `./bioaf seed` command still works with any script you place in `scripts/`.

## v2026.5.8

### Stability and security

- Continued tightening of server-side logging so resource identifiers
  involved in launching and tearing down compute sessions are no longer
  flagged as carrying sensitive data.

## v2026.5.7

### Stability and security

- Additional cleanup of server-side log messages so sensitive-looking
  identifiers and details no longer appear in plain text in operator logs.

## v2026.5.6

### Stability and security

- Tightened how the application reports internal errors so failures show a
  short, friendly message in the UI while the full diagnostic detail stays in
  the server logs for operators.

## v2026.5.5

### Security

- Restrict GitHub Actions workflows to read-only `contents` permission so the
  default `GITHUB_TOKEN` cannot mutate the repository, addressing 10 code
  scanning alerts in `ci.yml`, `build.yml`, and `changelog-check.yml`.

## v2026.5.4

### Security

- Replace the unmaintained `python-jose` JWT library with `PyJWT`. The previous
  dependency pulled in `python-ecdsa`, which is subject to the Minerva timing
  attack on P-256 and has no upstream fix planned. The platform only signs
  HS256 tokens, so the swap is behaviour-preserving.
- Pin nested `postcss` to `>=8.5.10` via an npm `overrides` entry to clear the
  XSS-via-unescaped-`</style>` advisory that surfaced through Next.js's bundled
  copy of `postcss@8.4.31`.

## v2026.5.3

### Stability

- Upgrade the frontend framework to the latest 15.x maintenance line.
  Pulls in upstream security patches for cache and rendering edge cases.
  No user-visible behavior change: existing logins, notebooks, pipeline
  runs, and bookmarked URLs continue to work without re-login or
  reinstall.

## v2026.5.2

### Stability

- Refresh backend and frontend dependencies to pull in a batch of
  upstream patches addressing minor platform stability and
  dependency-hygiene bugs. No user-visible behavior change; existing
  data, logins, and active notebook or pipeline sessions are
  unaffected by the upgrade.

## v2026.5.1

### Agent Review (LLM integration v1)

- New **Settings > Integrations > LLMs** page lets an admin configure
  one or more hosted LLM providers (OpenAI, Anthropic Claude, Google
  Gemini) and pick exactly one active at a time. API keys are
  encrypted at rest; activating a hosted provider triggers a
  data-egress warning. A self-hosted Gemma 4 backend is in the
  product but its per-request inference path is not yet wired up, so
  the option is hidden from the UI in this release.
- New **AI Review** tab on Pipeline Run and Experiment detail pages.
  Two buttons on Pipeline Run, "Review this pipeline run" and "Review
  across experiment," dispatch async jobs that return severity-coded
  advisory cards (red, orange, green) with a free-text body and a
  prompt-details disclosure. Each tab shows only its own scope:
  pipeline_run reviews live on the run page, experiment reviews live
  on the experiment page. Cards filter by active, dismissed, stale,
  or failed and are dismissable org-wide.
- **Section-builder prompt assembly.** The review modal lets the user
  toggle individual prompt sections (QC, metadata, biological signal,
  cross-sample, interpretation) before running. Defaults are scoped
  per review type. The assembled prompt is previewable via "Display
  prompt," editable for a single one-off run, or saveable as a named
  custom prompt for reuse.
- **Experiment review payload.** Cross-experiment reviews now ship
  the experiment metadata (name, design type, hypothesis, protocol
  version, design variables) plus every sample on the experiment in
  a wide samples table, along with the per-run artifacts. The
  selector includes a master "select all" checkbox for both the runs
  and the optional HTML-report attachments.
- **Audit and egress.** LLM output is advisory only: it never enters
  provenance or any submission artifact. Every invocation writes an
  audit row with provider, model, the last 5 characters of the API
  key, and the GCS paths of the transmitted `.md` artifact, so the
  org can answer "did we ever send sample X to an LLM" with a single
  SQL query.
- **RBAC.** New permissions `llm_integration:configure` (admin) and
  `llm_integration:use` (admin and comp_bio at bootstrap); migration
  081 backfills both into every existing org's system roles.

See ADRs [052](decisions/ADR-052-llm-integration-trust-boundary.md),
[053](decisions/ADR-053-llm-provider-abstraction.md),
[054](decisions/ADR-054-gemma-per-request-inference.md), and
[055](decisions/ADR-055-agent-review-advisory-entity.md).

## v2026.5.0

### Release process

- Switched from SemVer to CalVer (`YYYY.MM.N`, e.g. `2026.5.0` for the first
  release in May 2026, `2026.5.1` for the second). The release workflow now
  computes the next version on each push to `main`, assembles a changelog
  section from per-PR snippets under `changes/unreleased/`, commits the
  version bump back to `main`, tags the release, and publishes Docker
  images. No more manual version edits.
- The Update button continues to work across the cutover with no user
  action required. CalVer tags are three numeric segments, so the deployed
  install validator on every existing client (including pre-cutover `0.x`
  releases) accepts them; tuple comparison correctly recognizes them as
  newer than any prior SemVer.

## v0.15.1

Adds reviewer ergonomics to the Pipeline Run page and surfaces more
context throughout the Results area, plus a fix for empty QC dashboard
plot grids after the nf-core pipeline upgrade.

### Pipeline runs

- New **Results** tab on the Pipeline Run detail page, placed before the
  Review tab. Embeds the QC dashboard for the run (interactive metrics,
  charts, and static plots) and the Plot Archive entries scoped to that
  run, with deep-links to the full Results > QC Dashboards and Results
  > Plot Archive pages. Reviewers can now see results and submit a
  review without leaving the page or refreshing.

### QC Dashboards

- The QC Dashboards list view now shows project, experiment, sample
  external IDs, and pipeline name on each row instead of just
  `Run #N`. Context is batch-loaded so adding the fields does not
  multiply round-trips.
- Fixed the empty plot grid that appeared after upgrading
  nf-core/scrnaseq (and other nf-core pipelines on newer MultiQC):
  MultiQC 1.20+ stopped writing `multiqc_plots/png/` by default, so the
  collector had nothing to ingest. The generated `nextflow.config` now
  scopes `ext.args = ' --export'` to the `MULTIQC` process, so future
  runs produce the static PNGs again. Already-completed runs need to be
  re-launched (Reproduce) to regain their plots.

### Docs

- Surfaced the Integration API documentation on the main `README.md`
  (new "Integration API" feature bullet plus a dedicated subsection in
  Documentation linking to the contracts and webhooks references).

## v0.15.0

Hardens the LIMS integration API introduced in v0.14.0 and lands a set of
related identifier, audit, and admin-UX fixes from real-world use.
Published API contracts ship in `docs/api/`.

### Breaking changes (Integration API)

These affect external systems calling `/api/v1/integrations/*` and shipped
before any consumer hit production, but the contract has changed:

- `POST /projects`, `/experiments`, `/samples` now **require** a non-empty
  `external_id`. Missing returns `422`.
- Duplicate `external_id` is **rejected with `409 external_id_already_exists`**
  (previously upserted with `200`). Use `PATCH` to update existing rows;
  use `Idempotency-Key` for safe retries. Duplicate scope: per-org for
  projects/experiments, per-experiment for samples.
- `POST /projects` no longer accepts a `code` field. `code` is now
  server-generated.
- The samples integration field is renamed `sample_id_external` -> `external_id`
  in request bodies, response bodies, the list query parameter, and the
  `sample.created`/`sample.updated` event payloads.

### Identifiers

- Every project, experiment, and sample now carries an internal `uuid`
  (NOT NULL, server-default `gen_random_uuid()`). Internal use only; not
  exposed via API or UI.
- Project and experiment `code` is now a per-org odometer:
  `{4-char org prefix}p-{NNNN}` for projects, `{4-char org prefix}e-{NNNN}`
  for experiments (e.g. `bioap-0008`, `bioae-0025`). Counter lives in the
  new `org_code_counters` table and never decrements on delete. Existing
  codes are left in place; the new scheme applies only to new rows.
- Lists and detail pages show `external_id || code` as the ID. Detail
  pages display both. Sample tables fall back to `#{id}` since samples
  do not have a `code` today.

### Database

- Migration 080 is additive only:
  - `uuid` on `projects`, `experiments`, `samples`.
  - `samples.external_id` (new column; data copied from the now-dead
    `samples.sample_id_external`, which stays in place pending a future
    drop). The SQLAlchemy attribute `Sample.sample_id_unique` is renamed
    `Sample.external_id` and propagated across services, CSV mapping,
    raw SQL, and tests.
  - `org_code_counters` (org_id, kind, next_value).
- No drops, no renames. The old column is recorded in the local-only
  `documentation/dead_columns.md`.

### Admin UX (Settings > Users & Accounts)

- Service accounts no longer appear in the Users tab (`/api/users` now
  filters `is_service_account=False`).
- "Users who have never logged in" panel: excludes service accounts,
  applies a 2-day grace window after invite, and returns / renders
  `role_name` instead of leaving an empty `()` placeholder.
- Service Accounts and Webhooks tabs use centered detail and edit modals
  (no more right-hand drawer); both gain Edit modals matching the Users
  tab pattern. Service Account edit lets you change display name and
  role; Webhook edit covers name, URL, events, and is_active.
- Mint API Key dialog no longer asks for per-key scopes. A key inherits
  its scopes from the service account's role; the dialog shows the role
  and permission count as context.
- "Create custom role" shortcut on Create / Edit Service Account opens
  the same Create Role modal used in Settings > Roles & Permissions and
  auto-selects the freshly created role on save (modal extracted to
  `frontend/src/components/settings/RoleEditorModal.tsx` for reuse).
- API Activity tab Key column shows `{service account name} / {key name}`
  instead of the raw `api_key_id`. The admin endpoint joins `ApiKey` and
  the SA `User` row and returns both labels per audit row.

### Docs

- `docs/api/` now publishes the human-readable contracts for the
  integration API: overview, auth, conventions, per-resource endpoints
  (projects, experiments, samples, files), and webhooks (event catalog,
  signature, retry/dead-letter, replay). The live OpenAPI document at
  `/api/v1/integrations/openapi.json` remains the authoritative schema.

## v0.14.0

First public LIMS integration surface. Introduces a versioned key-authenticated
API at `/api/v1/integrations/*` plus signed outbound webhooks, so external
LIMS systems (Benchling, LabKey, in-house tooling) can read and write
projects, experiments, samples, and file metadata without manual re-keying.
See ADR-048, ADR-049, ADR-050, ADR-051 and addenda to ADR-009 / ADR-032.

### Changes

- **New public sub-app at `/api/v1/integrations/*`.** Mounted as a
  separate FastAPI app with its own OpenAPI document served in
  production. The main app's `/docs` and `/openapi.json` remain gated.
  Resources covered in v1: projects (create/upsert/list/get/patch),
  experiments (same shape, no status writes), samples (no QC writes),
  files (read-only metadata, `gcs_uri` excluded). All endpoints honor
  `Idempotency-Key` retries and upsert by `external_id` on create.
- **Service accounts and API keys.** Org-scoped service accounts are
  `User` rows with `is_service_account=true` and a synthetic
  non-routable email. Keys format `biokey_<prefix>.<secret>`, bcrypt
  hashed, with per-key scope envelopes intersected with the SA role.
  Service accounts cannot log in interactively.
- **Outbound webhooks.** Per-org subscriptions with HMAC-signed
  payloads (`X-bioAF-Signature: t=...,v1=sha256(t.body)`). Background
  worker delivers with `FOR UPDATE SKIP LOCKED`, exponential backoff
  (1m, 5m, 30m, 2h, 12h), and `dead_letter` after five failures.
  Public event vocabulary: `experiment.*`, `sample.*`, `file.*`.
- **Audit-log actor tuple.** New nullable `audit_log.api_key_id`
  column. API-key-authenticated routes write rows with both
  `user_id` (SA) and `api_key_id` so revocation decisions are
  unambiguous in incidents.
- **Admin UI: Users and Accounts.** Settings > Users renamed to
  Settings > Users and Accounts with four tabs: Users (unchanged),
  Service Accounts, Webhooks, API Activity. Key minting and webhook
  creation both reveal the secret exactly once through a modal that
  blocks dismissal until the operator acknowledges they have saved
  the value.
- **Additive migrations 077, 078, 079.** No drops, no renames.

### Operator action required

None. The new endpoints are off-network until an admin creates a
service account and mints a key from the UI.

## v0.13.2

Polish on the installer UX and one resiliency fix: removes a confusing
duplicate-line render on the VM, swaps the success glyph for a real
checkmark, and retries IAM bindings that race against GCP's service-
account propagation.

### Changes

- **No more duplicated `[ ] / [v]` steps on the VM.** When `install-gcp.sh`
  hands off to the VM via `gcloud compute ssh --command=...`, the remote
  shell has no TTY, so `installer/output.sh`'s `_io_is_tty` returned
  false and `_io_step_start` fell through to a `printf '\n'` branch. The
  result was every step rendering twice: once in-progress, once final.
  In non-TTY mode `_io_step_start` is now a no-op; `_io_step_end` still
  emits the final state once. TTY mode (`install-gcp.sh` on the
  operator's laptop) is unchanged: the in-progress line still animates
  in place, then is overwritten by the final state.
- **Success glyph is now `[✓]` instead of `[v]`.** Both `install-gcp.sh`
  and `bioaf setup` share `installer/output.sh`, so both pick this up.
  U+2713 renders cleanly in every modern terminal font; the rest of the
  glyph set stays ASCII so failures and warnings copy-paste verbatim
  into bug reports.
- **Retry IAM bindings on SA-propagation lag.** Newly created service
  accounts can take 5-30 seconds before the project IAM endpoint sees
  them, even after `wait_for_sa` (which polls the SA endpoint) returns.
  When that happens, `gcloud projects add-iam-policy-binding` exits with
  `INVALID_ARGUMENT: Service account ... does not exist` and aborts the
  install. A new `retry_iam` wrapper catches that specific error,
  sleeps 5s, and retries up to twice (3 attempts total) before failing
  the step. Wraps all nine `add-iam-policy-binding` calls in the
  bootstrap/app/reader SA setup and the bioaf-managed tag binding.

### Operator action required

None. Re-run `install-gcp.sh` if a prior run failed on the SA
propagation race; the retry now absorbs it.

## v0.13.1

Closes two automation gaps in v0.13.0's at-rest encryption rollout.
After this release, no operator on any deployment topology has to
touch a CLI or SSH to land or run v0.13.x: keys are generated by the
chart on first `helm install`, and by the backend container itself on
docker-compose upgrades from any pre-v0.13.0 version.

### Changes

- **Helm: auto-generated encryption Secret.** New
  `helm/bioaf/templates/secret-encryption.yaml` creates the Secret on
  first `helm install` using `randBytes 32` shaped into a urlsafe-base64
  Fernet key (same shape as `cryptography.Fernet.generate_key()`). On
  subsequent upgrades, `lookup` finds the existing Secret and the chart
  leaves it alone, so the key never silently rotates. The Secret is
  annotated `helm.sh/resource-policy: keep` so a `helm uninstall` does
  not delete it (losing the key value loses every encrypted DB column).
- **Backend entrypoint auto-bootstrap.** Fixes the upgrade-from-<0.13.0
  path. The host-side `ensure-encryption-key` step v0.13.0 added to
  `cmd_update` does not run on those upgrades, because bash parses the
  pre-v0.13.0 `bioaf` script into memory before the `git checkout`
  brings v0.13.0's version onto disk. To recover, the v0.13.1 backend
  image's entrypoint now self-checks `BIOAF_ENCRYPTION_KEYS`. If it is
  empty and the host's `docker/.env` is mounted writable (which the
  v0.13.1 `docker-compose.yml` now does at `/host/.env`), the
  entrypoint generates a Fernet key, appends it to the host `.env`, and
  exports it for the current process. Subsequent container restarts
  pick it up through compose's env-file expansion. Refuses to overwrite
  a non-empty existing value in `.env` (defense in depth) and exits
  loudly if the mount is missing or read-only.
- **Operator-owned keys still supported.** Pre-creating the Helm Secret
  or pre-populating `BIOAF_ENCRYPTION_KEYS` in `docker/.env` is detected
  and respected; the chart and entrypoint both skip auto-generation.

### Operator action required

None on any deployment topology. After upgrading, the new key value can
be inspected:

- **docker-compose:** `grep BIOAF_ENCRYPTION_KEYS docker/.env`
- **Kubernetes:**
  `kubectl get secret bioaf-encryption -o jsonpath='{.data.keys}' | base64 -d`

Back the value up separately from your DB dump. See
`decisions/ADR-047-data-at-rest-encryption.md`.

## v0.13.0

Encrypts sensitive database columns at rest so `pg_dump` exposure no
longer leaks plaintext secrets. See `decisions/ADR-047-data-at-rest-encryption.md`
for the full design.

### Changes

- **App-level Fernet encryption.** New `app/services/encryption_service.py`
  wraps `cryptography.fernet.MultiFernet`; rotation-ready from day 1.
  A new SQLAlchemy TypeDecorator (`EncryptedString`) transparently
  encrypts/decrypts on bind/result so ORM code stays plaintext-only.
- **Sensitive columns now ciphertext at rest.** Migration 076 widens
  storage to TEXT where needed and backfills Fernet tokens for
  `organizations.{smtp_password, slack_client_secret,
  slack_signing_secret}`, `session_credentials.ssh_private_key`,
  `compute_sessions.heartbeat_token`, `slack_installations.bot_token`,
  `slack_webhooks.webhook_url`, and the `gcp_service_account_key` row
  in `platform_config`. The migration is idempotent (already-encrypted
  rows are skipped) and refuses to run without `BIOAF_ENCRYPTION_KEYS`.
- **Centralized platform_config access.** `PlatformConfigService.get`
  / `set` / `get_many` is now the single read/write path for
  `platform_config`. Sensitive keys are encrypted on write and
  decrypted on read; non-sensitive keys pass through unchanged. All
  raw SELECTs of the GCP SA key were routed through the new service.
- **`BIOAF_ENCRYPTION_KEYS` generated by `install.sh`.** First run
  writes a Fernet key into `docker/.env`. `--force` regenerates it
  (with a warning that existing encrypted columns become unreadable).
  Helm reads the value from a Kubernetes Secret named in
  `values.yaml` (`encryption.secretName`).
- **Startup fail-fast.** `validate_encryption_keys()` mirrors
  `validate_jwt_secret()`: missing or malformed keys halt the
  container immediately rather than serving traffic with broken
  encryption.

### Operator action required

- Before deploying v0.13.0 to Kubernetes, create the encryption Secret:

  ```bash
  kubectl create secret generic bioaf-encryption \
    --from-literal=keys="$(python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
  ```

  Back the value up *separately* from the dump bucket; losing it
  makes encrypted columns unrecoverable. See
  `documentation/recovery-and-encryption.md`.
- For docker-compose installs, run `./install.sh generate-env` (or a
  full `./install.sh`); the key is added to `docker/.env` automatically.
- For existing docker-compose installs upgrading via `./bioaf update`:
  the updater auto-appends a generated `BIOAF_ENCRYPTION_KEYS` line to
  the existing `docker/.env` before restarting containers (the rest of
  the file is left untouched). It will print a yellow notice with the
  key so operators can capture it for backup. You can also pre-generate
  the key by running `./install.sh ensure-encryption-key` from the
  install directory before `./bioaf update`.

## v0.12.1

Hardens the `install-gcp.sh` bootstrapper in two ways.

### Changes

- **gcloud version gate.** A new "Step 1b" check inspects
  `gcloud version --format=json` and, if any installed component is
  out-of-date, asks the user whether to update. If they accept, the
  installer runs `gcloud components update --quiet` (with a manual
  fallback for apt/snap/brew-cask installs that disable in-place
  updates). If they decline, the installer compares the current
  versions against the minimums bioAF has tested against
  (Google Cloud SDK 563.0.0, alpha/core 2026.03.27, bq 2.1.31,
  gcloud-crc32c 1.0.0, gke-gcloud-auth-plugin 0.5.12, gsutil 5.36)
  and aborts if any component is below. If versions already meet the
  minimums and no updates are available, the step is silent.
- **Conservative quota auto-request.** The Cloud Quotas helper now
  submits a `QuotaPreference` only when it has successfully read the
  current limit and confirmed it is below the target. Previously a
  failure to read (older gcloud, missing alpha component, parse
  error, region not in the response) was treated as "current = 0",
  which triggered an unnecessary increase request. The helper now
  returns empty on those paths and `bioaf_quota_ensure_all` prints
  a "could not read current limit; request manually if needed"
  message instead.
- **Structured per-step installer output.** Both `install-gcp.sh`
  (laptop side) and `bioaf setup` (VM side) used to emit hundreds of
  lines of `gcloud` / `docker` chatter during a fresh install,
  making it hard to see what was happening or whether anything had
  failed. A new shared helper library at `installer/output.sh` wraps
  each operational command and renders a one-line status:
  `[v]` for success (green), `[x]` for failure (red, with the last
  20 lines of the log dumped inline), or `[o]` for warnings (yellow,
  collected for an end-of-run summary). Full stdout/stderr from the
  wrapped commands is captured to `~/.bioaf/install-gcp.log` and
  `~/.bioaf/install.log` respectively; pass `--verbose` to keep the
  output inline when debugging. Cloud Logging and update-agent
  install remain fail-fast since both are critical for production
  observability and in-app self-update.
- **Manual worksheet ordering.** The "abort or choose manual"
  fallback in `install-gcp.sh` now copies the prefill file to the
  VM **before** telling the user to SSH in. The prior ordering
  (SSH first, then `scp`) was impossible to follow from inside the
  SSH session.

## v0.12.0

Adds a browse-and-install flow for the full nf-core pipeline catalog.
Previously the pipeline catalog only surfaced four hardcoded entries
(scrnaseq, rnaseq, fetchngs, bioaf-system-test) and adding anything
else required a code change or a hand-built Git URL. Admins can now
open a "Search Available Pipelines" modal from `/pipelines/catalog`,
filter the ~150 published nf-core pipelines by name, description, or
topic, pick a version from the release dropdown, and install in one
click. Pipelines that have a newer release upstream show an "Update
available" badge and update in-place; existing pipeline runs keep
their pinned version.

### New features

- **nf-core registry cache.** A new background task refreshes
  `https://nf-co.re/pipelines.json` once per day and stores the
  result in `nf_core_registry_pipeline` (migration 075). The cache
  is global; install state is computed per organization by joining
  `pipeline_key = 'nf-core/' || name` against `pipeline_catalog`.
  Fetch failures preserve the cached rows and write the error to a
  singleton `nf_core_registry_refresh` tracker so the browse modal
  keeps working when nf-co.re is unreachable.
- **Search Available Pipelines modal.** Reachable from the new
  button on `/pipelines/catalog` (gated on `pipelines:view`). Shows
  name, description, star count, topics, and a status chip
  ("Installed v X.Y", "Update available", "Not installed",
  "Archived"). Install opens a sub-step with a version dropdown that
  defaults to the latest release; the `dev` pseudo-release is
  filtered out. Admins (any user with `pipelines:create`) also see
  a "Refresh registry" button and the "last refreshed" timestamp.
- **One-click version updates.** When the installed version of a
  catalog entry differs from the registry's latest release, the
  modal renders an "Update to v X" button that bumps the version
  through the existing `PATCH /api/pipelines/version/{key}` endpoint
  and re-fetches `nextflow_schema.json` so the parameter UI picks up
  any new flags.
- **Per-pipeline QC template mapping.** Imported nf-core pipelines
  get a QC template assigned automatically (`scrnaseq -> scrnaseq`,
  `rnaseq -> rnaseq`, everything else `generic`). Admins can change
  the template after install via the existing catalog settings.

### Internal changes

- Four new routes under `/api/pipelines/registry/...` (browse,
  versions, install, manual refresh), declared before the existing
  `/{key:path}` route so FastAPI's path converter does not capture
  them.
- New service `NfCoreRegistryService`
  (`refresh_registry`, `list_pipelines_with_status`,
  `get_pipeline_versions`, `install_pipeline`) reuses
  `PipelineCatalogService.fetch_pipeline_schema` rather than
  duplicating the GitHub raw-content fetch.
- The hardcoded `BUILTIN_PIPELINES` list stays as-is for new-org
  backfill; the new import flow runs alongside it.

## v0.11.15

Makes the Nextflow report tab actually render: plots, the tasks table,
and the report's internal Summary / Resources / Tasks navigation all
work now. Also fixes a progress-bar regression where pipelines that
legitimately run the same process more than once on the same input
tag (nf-core/scrnaseq's `MTX_TO_H5AD`, `MTX_TO_SEURAT`) were
under-counted in the run-detail stats bar.

### Bug fixes

- **Nextflow report renders correctly inside the iframe.** The report
  bundles Plotly, which JITs vector math via `new Function(...)`. Our
  CSP `script-src` allowed `'unsafe-inline'` but not `'unsafe-eval'`,
  so the very first `Plotly.newPlot` threw a CSP violation and every
  plot div stayed empty. `srcdoc` iframes inherit their parent's CSP
  per the HTML spec, so `sandbox` doesn't help here: the only fix is
  to add `'unsafe-eval'` to the parent CSP (`nginx.conf` and the
  FastAPI security headers middleware both updated).
- **Report's Summary / Resources / Tasks navigation no longer
  "refuses to connect."** A `srcdoc` iframe inherits its base URL
  from the parent document, so `<a href="#tasks">` inside the report
  resolved to `<parent_url>#tasks` and clicking it triggered a
  cross-document navigation that the parent's
  `frame-ancestors 'none'` policy blocked. A tiny capture-phase
  click handler is now injected into the report HTML server-side: it
  intercepts hash-only anchor clicks and does in-iframe
  `scrollIntoView` instead. Bootstrap `data-toggle` anchors (the
  Raw Usage / % Allocated sub-tabs) are passed through untouched.
- **Stop the report from 404-ing nextflow.io's favicon.** The
  Nextflow HTML ships with `<link rel="icon" href="nextflow.io/...">`,
  which our `img-src 'self' data:` CSP correctly blocked but which
  also produced a noisy console error. Favicons aren't shown for
  `srcdoc` iframes anyway, so strip the link tag in
  `get_run_report` before returning.
- **Pipeline progress no longer under-counts parallel tasks.** The
  v0.11.13 dedup keyed on the trace's `name` column to collapse
  preempted retries; that mis-collapsed pipelines like
  nf-core/scrnaseq that legitimately run the same process multiple
  times on the same input tag to produce different output artifacts
  (`MTX_TO_H5AD` on SAMPLE-101 runs 3x: raw, filtered, custom-empty-
  drops). A 17-task run was being reported as 13/13. Dedup now keys
  on `task_id` (Nextflow's canonical task identifier across retries)
  and takes the row with the highest `attempt` as the final state.
- **bioAF tab favicon.** `/favicon.ico` was 404-ing because no asset
  existed for it. Same icon used on bioaf-site is now bundled into
  the Next.js app and served at `/favicon.ico` automatically.

## v0.11.14

Fixes a class of GKE deploy hang where the throwaway default node pool
the cluster creates at bootstrap (and `remove_default_node_pool=true`
nukes seconds later) would wait up to 70 minutes for capacity in every
regional zone before GKE gave up, then Terraform timed out at 40
minutes and the cluster ended up in `RUNNING_WITH_ERROR`. Random
resource suffixes don't help here, since they don't change per-zone
GCE capacity. The deploy now runs a pre-flight capacity probe and pins
the throwaway default pool to one zone that just accepted a real
instance insert.

### Bug fixes

- **Cluster bootstrap no longer hangs on a single-zone GCE stockout.**
  Before this change, a regional Standard cluster fanned its
  `initial_node_count = 1` default pool across every zone in the
  region. If any one zone was out of `e2-medium` capacity, that zone's
  per-zone IGM hung indefinitely (per-zone IGMs don't fall back across
  zones), and the cluster ended up in `RUNNING_WITH_ERROR` after a
  ~40-minute Terraform timeout. The real node pools were never
  affected (they set their own `node_locations` with
  `location_policy = "ANY"`), only the implicit bootstrap pool.
- **Probe failure short-circuits the deploy instead of burning 40
  minutes.** If every regional zone is stocked out at probe time, the
  deploy now surfaces a `stack_error` with the zones tried, and never
  starts `terraform apply` for the compute module.

### Enhancements

- **Pre-flight GCE capacity probe before the compute terraform apply.**
  `stack_deployment` now iterates the regional zones and attempts a
  real `compute.instances.insert` in each. The first zone that does
  not return `ZONE_RESOURCE_POOL_EXHAUSTED` / `GCE_STOCKOUT` wins, the
  probe instance is deleted, and the selected zone is written to
  `platform_config.gke_default_pool_zone`. Terraform reads that into a
  new compute module variable that constrains the cluster's
  `node_locations` to that single zone. The four real node pools
  (system / pipelines / interactive / pipeline-head) set their own
  `node_locations` from `k8s_node_zones` and are unchanged: the
  cluster stays regional, real pools keep multi-zone fallback.
- **Probe progress is visible in the deploy modal.** The UI shows
  "Checking GCE zone capacity for cluster bootstrap..." then "Selected
  zone us-central1-X for cluster bootstrap (has capacity)." before the
  existing compute progress events.

## v0.11.13

Fixes a confusing progress count on the pipeline-run page. After a run
with Spot preemptions, the bar would read "17/20 / 85%" on a fully
successful pipeline because each preempted-then-retried task was being
counted as a separate process.

### Bug fixes

- **Step retries no longer inflate the process total.** The progress
  counter now dedupes the Nextflow trace by process name and reports
  unique pipeline steps. A 17-step pipeline that had 3 task attempts
  preempted and retried now reads "17 / 17 succeeded" with a full bar.

### Enhancements

- **Step retries surface in the run header.** When a run had retries,
  the stats bar (Started · Completed · Duration) now includes a "Step
  retries" counter. Clicking it opens a modal listing each step that
  was retried and how many attempts it took. The counter is hidden when
  a run had no retries, so clean runs stay clean.

## v0.11.12

Fixes a follow-up to v0.11.11: pipeline task pods reached Fusion, but Fusion
failed to mount the GCS work directory because `roles/storage.objectAdmin`
doesn't include `storage.buckets.get`. Tasks exited 126 before
`.command.sh` could run. Also fixes the pipeline-run page's log panel,
which silently stopped auto-refreshing once the head pod was scheduled.

### Bug fixes

- **Pipeline-runner gets bucket-level access on `bioaf-*` buckets.**
  The binding on `bioaf-pipeline-runner` now uses `roles/storage.admin`
  (still scoped to `bioaf-*` buckets via IAM Condition, matching how
  `bioaf-app` is scoped in `install-gcp.sh`). Fusion can now perform
  the bucket lookup it needs to mount `gs://bioaf-raw-*` as a local
  filesystem inside task pods.
- **Pipeline-run logs auto-refresh every 5 seconds.** The pipeline-run
  detail page already polled run metadata every 10s, but logs only
  reloaded when `k8s_job_name` flipped (typically once per run), so
  watching a live pipeline required manual page refreshes. A sibling
  interval now reloads logs while the run is `running` or `pending`
  and the logs tab is open, stopping automatically on terminal status.
  Background polls suppress the loading spinner so the log `<pre>`
  stays mounted and the user's scroll position survives each refresh
  (the spinner only flashes on the user-visible initial load).
- **Pipeline head + task pods pinned against autoscaler eviction.**
  Long pipelines (e.g. STAR_GENOMEGENERATE for human GRCh38, ~45 min)
  were occasionally killed mid-run when GKE's cluster autoscaler
  decided their node was underutilized and scaled it down. Both the
  Nextflow head Job and the task pods spawned by Nextflow's K8s
  executor now carry
  `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` so the
  autoscaler leaves them in place for the run's duration. Nodes are
  still reclaimed normally after pods terminate.
- **Nextflow head pod isolated from Spot preemption.** The
  `bioaf-pipelines` node pool runs on Spot for cost; any VM in the
  pool can be reclaimed by GCP with a 30-second SIGTERM regardless of
  pod annotations (Spot preemption is not subject to
  `cluster-autoscaler.kubernetes.io/safe-to-evict`). Long pipelines
  whose head pod happened to land on a preempted VM were killed
  mid-run -- verified empirically with the
  `compute.instances.delete` -> immediate MIG-replacement pattern.
  A new on-demand `bioaf-pipeline-head` pool now hosts the head Job
  via `nodeSelector + toleration`. Task pods stay on the Spot
  `bioaf-pipelines` pool (Nextflow already retries preempted tasks
  via the existing errorStrategy on exit 143/137/247). The new pool
  is tainted so Nextflow's task pods, which can't carry custom
  tolerations, never accidentally land there.
- **Per-submit GCS path uniqueness.** Nextflow reports, traces, and
  persisted pipeline logs were keyed by `bioaf-pipeline-{run_id}`, so
  if the `pipeline_runs.id` sequence was reset (e.g., during a clean
  demo wipe), a new run could read or be confused by a stale
  `report.html` left in GCS by an earlier run with the same recycled
  ID. `job_name` now embeds a per-submit epoch suffix
  (`bioaf-pipeline-{run_id}-{epoch}`) which becomes the K8s Job name,
  the GCS report/trace/log prefix, and is stored in
  `pipeline_runs.k8s_job_name` for read consistency. Two submits with
  the same `run_id` no longer collide.

### Deploy

Apply the compute Terraform module from Infrastructure -> Components
(any trivial cluster-config save triggers `terraform plan + apply` on
the compute module). The plan should show one in-place change to
`google_project_iam_member.pipeline_runner_storage` (role
`storage.objectAdmin` -> `storage.admin`), zero destroys. Resubmit any
pipeline runs that failed under v0.11.11.

## v0.11.11

Fixes a Workload Identity gap that left Nextflow pipeline pods with no GCP
identity, so launches against any pipeline (nf-core/scrnaseq, etc.) failed
at the first GCS read with `storage.objects.get denied`.

### Bug fixes

- **Pipeline pods now get a real GCP identity.** The bioaf-pipelines node
  pool enforces GKE_METADATA, so pods must bind a GCP service account via
  Workload Identity to read or write GCS. A new `bioaf-pipeline-runner`
  GSA is created by the compute Terraform module, granted
  `roles/storage.objectAdmin` scoped to `bioaf-*` buckets (matching how
  `bioaf-app` is scoped in the installer), and wired to the
  `bioaf-pipelines/bioaf-pipeline-runner` KSA via
  `roles/iam.workloadIdentityUser`. The backend now stamps the
  `iam.gke.io/gcp-service-account` annotation on the KSA at namespace
  setup and patches it on the upgrade path so existing deployments
  recover without recreating the namespace.

### Deploy

Apply the compute Terraform module from the Infrastructure -> Components
page (any trivial cluster-config save triggers `terraform plan + apply`
on the compute module). The plan adds three additive resources
(`google_service_account.pipeline_runner`,
`google_project_iam_member.pipeline_runner_storage`,
`google_service_account_iam_member.pipeline_runner_workload_identity`)
with no destroys. After the apply finishes, wait a minute or two for the
Workload Identity binding to propagate, then resubmit any pipeline runs
that failed under the older version.

## v0.11.10

Adds inline file upload to the experiment Files tab, so users no longer
have to leave the experiment to attach files.

### Enhancements

- **Upload from the experiment Files tab.** A new Upload toggle next
  to the Type/Source filters expands a drag-and-drop panel, scoped
  to the current experiment. An optional sample selector lets the
  user pin the upload to a specific sample within the experiment;
  otherwise the file is associated with the whole experiment. The
  rename-suggestion UX from Data & Files > Upload comes with it.
- **Search-by-filename in the experiment Files tab.** The filter set
  now matches the global Files page (minus Project and Experiment,
  which are already implied by the experiment scope).

## v0.11.9

Decouples the deployed image tag from the worktree version, so a stray
`git pull` followed by `bioaf restart` can no longer silently switch
which version is running.

### Bug fixes

- **`bioaf start` / `bioaf restart` no longer change the running
  version.** The `BIOAF_IMAGE_TAG` env var was previously recomputed at
  every `start` from `backend/pyproject.toml`. After `git pull`, a
  routine restart would pull and start the new image even though the
  user had not asked to upgrade. The active tag is now persisted in
  `docker/.env` (`BIOAF_IMAGE_TAG=v…`) and only the commands that
  legitimately change the deployed version (`setup`, `update`, `build`)
  may write to it. `start` and `restart` only consume it.

### Migration

Legacy installs that don't yet have `BIOAF_IMAGE_TAG=` in `docker/.env`
get the pin auto-bootstrapped on first start: the script reads the
running backend container's image tag and writes it to `docker/.env`,
falling back to the on-disk version only if no container exists. This
runs once; subsequent starts use the pinned value.

## v0.11.8

Fixes the in-app "Check for updates" control on the Platform Info page.

### Bug fixes

- **"Check for updates" now actually re-queries GitHub.** The control
  was a small text link at the bottom of the page that hit
  `/api/upgrades/check`, but that endpoint serves a 1-hour in-memory
  cache. A user supporting someone over the phone ("a new version is
  out -- click the button") would see the same stale "latest version"
  no matter how many times they clicked. The endpoint now accepts
  `?force=true` and the button passes it; routine page loads and the
  daily background poll continue to use the cached path.
- **"Check for updates" is now a real button next to the version
  display.** Previously it was small linkified text at the very bottom
  of the card, easy to miss and not obviously interactive.

### Migration

None. No schema changes.

## v0.11.7

Hardens the in-app update flow against two failure modes that surfaced
when v0.11.6 was published, and renders the changelog on the Platform
Info page as actual markdown.

### Bug fixes

- **Update no longer no-ops after a partial failure.** `cmd_update` in
  `bioaf` previously read the source version from `backend/pyproject.toml`
  on disk. A failed pull (e.g. when release images are not yet
  published) leaves the worktree checked out at the new tag while the
  containers still run the old version, so the next attempt would
  short-circuit with "Already running version <target>" and never
  actually deploy. The script now reads the running backend
  container's image tag via `docker inspect` and only falls back to
  disk when no container is up.
- **Update aborts cleanly when release images are still publishing.**
  A pre-flight check now HEADs the manifest for `bioaf-backend`,
  `bioaf-frontend`, and `bioaf-cellxgene` on `ghcr.io` before any
  destructive step (backup, checkout, pull). If any image is missing,
  the update writes a friendly status -- "Release images for v… are
  not yet published. The release publish workflow may still be in
  progress -- please try again in a few minutes." -- and exits without
  touching the worktree.
- **Platform Info changelog renders as markdown.** GitHub release
  bodies (with `###` headings, `**bold**`, inline code, bullets) were
  printed as raw text. Now rendered with `react-markdown` + GFM and
  styled via Tailwind's typography plugin, which is added globally so
  any future markdown surfaces can use the `prose` class without
  reinstalling per-use.

### Migration

None. No schema changes.

## v0.11.6

Fixes a cluster of bugs in the experiment / template / sample creation
flow and brings the experiment-template UI closer to parity with the
experiment-creation form.

### Bug fixes

- **Sample detail modal now displays custom fields.** The
  `/api/experiments/{id}/samples` and single-sample endpoints were
  silently dropping the `custom_fields` list when constructing
  `SampleResponse`, even though values were persisted in
  `sample_custom_fields`.
- **Experiments created from a template now inherit the template's
  required and custom fields.** `ExperimentService.create_experiment`
  previously stored `template_id` on the experiment but never read the
  template's `required_fields_json` or `custom_fields_schema_json`.
  Templates' required sample fields are now copied as
  `experiment_field_defaults` rows with `is_required=true`, and custom
  field schemas are copied as `experiment_custom_fields` rows with
  `field_type` and `is_required` preserved. User-supplied
  `default_value` / `field_value` still wins.
- **The "Required" indicator now renders for custom fields on the
  experiment Overview.** The detail-response builder was constructing
  `CustomFieldResponse` without `is_required`, so the flag always read
  `false` regardless of database state.

### New features

- **GSheet column aliases persist across sample imports.** When mapping
  GSheet headers to sample fields or custom fields during experiment
  creation, the mapping is now stored in `experiments.column_aliases`
  (additive JSONB column, migration `074`). Subsequent sample-import
  preview and confirm endpoints consult these aliases as a fallback
  after user-supplied mappings, so re-importing the same sheet routes
  columns correctly without re-mapping. User mappings still take
  priority over aliases.
- **Template form now exposes all defaultable sample fields.**
  Previously only 5 of the 10 defaultable fields were available;
  `sample_batch_code`, `sequencing_batch_code`, `molecule_type`,
  `library_prep_method`, and `library_layout` are now selectable.
- **GSheet import for templates.** A new "Import from Google Sheet"
  flow on the template form reads sheet headers via
  `/api/v1/sheets/preview` and lets the user mark recognized columns
  as required, route unknown columns to existing sample fields, or add
  them as typed custom fields with required toggles.

### Migration

- `074_add_column_aliases_to_experiments` adds a nullable
  `column_aliases` JSONB column to the `experiments` table. Additive
  only; safe to apply on existing installs.

## v0.11.5

Repository move from the personal `not-that-guy-again/bioAF` namespace
to the `bioAF` GitHub organization. Code-only point release: no schema
changes, no migration required, no behavior changes for end users.

### What changed

- Updated all references in code, scripts, Dockerfiles, docs, and
  workflows from `not-that-guy-again/bioAF` to `bioAF/bioAF` (HTTPS and
  SSH clone URLs, raw content URLs, GitHub API URLs)
- Updated container image references from
  `ghcr.io/not-that-guy-again/bioaf-{backend,frontend,cellxgene}` to
  `ghcr.io/bioaf/bioaf-{backend,frontend,cellxgene}`
- Updated the in-app upgrade check (`backend/app/services/upgrade_service.py`)
  to poll the new repo's releases endpoint
- Updated OCI `org.opencontainers.image.source` labels in all three
  Dockerfiles to point at the new repo

### Notes for existing installs

Existing installs continue to pull old images from
`ghcr.io/not-that-guy-again/...` and will keep working. Once an install
is upgraded to v0.11.5, subsequent `docker compose pull` operations
will fetch from the new `ghcr.io/bioaf/...` namespace. Both image sets
exist for the v0.8.x through v0.11.4 tag range; v0.11.5 and later are
published only to the new namespace.

The in-app updater begins checking the new repo's releases on first
run after upgrade. GitHub redirects also keep the old endpoint working
transparently for any installs that lag.

## v0.11.4

Point release that adds a dedicated `bioaf-system` GKE node pool to host
the cluster's system addons (calico-typha, fluentbit, gmp-operator,
gke-metadata-server, etc.) on its own infrastructure rather than
piggy-backing on whichever user pool happens to be alive. Touches GKE
topology only -- no schema changes, no migration required.

### `bioaf-system` always-on pool

Resolves the dedicated-system-pool follow-up flagged in to-resolve.md's
second-round status. Before this release, calico-typha's 2-replica
anti-affinity forced the `bioaf-pipelines` pool to spin up *two*
`n2-highmem-16` nodes whenever any pipeline ran -- one for the pipeline
pod, one purely for system addons sitting at ~10% disk utilization and
otherwise wasted. Pipelines and interactive pools could not actually
scale to zero between runs, because cluster-scoped Deployments
(calico-typha, kube-dns, konnectivity-agent, etc.) needed a host.

The new `bioaf-system` pool gives those addons a dedicated home:

- 1 always-on `e2-standard-2` node (2 dedicated vCPU, 8 GiB RAM)
- 30 GB `pd-standard` boot disk (does not consume `SSD_TOTAL_GB` quota
  the way `pd-ssd` would)
- On-demand, not spot -- system addons must not be evicted at random
- `total_min_node_count = 1` / `total_max_node_count = 2` with
  `location_policy = "ANY"`, so the autoscaler places the floor node
  in whichever zone has `e2-standard-2` capacity at deploy time
  (regional cluster, not multi-zone-redundant -- HA was never an
  architected goal for cluster workloads, see commits `bde4d604` and
  `c399ee21`)
- No taint: GKE-managed DaemonSets do not reliably tolerate custom
  taints. The pool is sized so Nextflow process pods do not fit and
  fall back to the pipelines pool by resource constraint instead.

With the system pool taking the addon load, both `bioaf-pipelines` and
`bioaf-interactive` now genuinely scale to zero between workloads.
Cost: ~$25/mo for the always-on system pool, replacing what was
previously a ~$70-100/mo wasted node held by addons on the pipelines or
interactive pool.

Two new module variables (`k8s_system_machine_type`, `k8s_system_max_nodes`)
expose machine-type and max-node tuning while keeping the always-on
floor at 1. They are not yet wired into `platform_config` or the
deploy wizard -- defaults take effect on every install. A future
release may surface them as advanced options.

### How sizing landed where it landed

The right machine type took three iterations and is worth recording so
the next person tuning this does not relearn it the hard way:

- **e2-small** (first attempt): 940m CPU / 1.4 GiB allocatable. Pinned
  the autoscaler at max=2 in every active zone -- one CPU-saturated
  node could not host the full DaemonSet set, so a second came up.
  Total: 4 nodes.
- **e2-medium** (second attempt): same 940m CPU allocatable, just more
  memory. Both `e2-small` and `e2-medium` are *shared-core* burstable
  types: they advertise 2 vCPU max but baseline-share 0.5 / 1.0 vCPU
  respectively, and Kubernetes treats only the burstable max as
  `allocatable`. The autoscaler packs them identically. Same 4-node
  outcome.
- **e2-standard-2** (final): 2 *dedicated* vCPU, 8 GiB RAM, ~1.9 vCPU
  allocatable. One node per zone fits the addon set. Combined with
  `total_min_node_count`/`total_max_node_count` (global counts rather
  than per-zone), drops to 1 node total.

Use of `total_*_node_count` instead of `min_node_count`/`max_node_count`
is what allows a regional pool to honor "1 node, anywhere with capacity"
semantics. Per-zone counts would have multiplied the floor across every
zone in `node_locations`.

### What's still outstanding from to-resolve.md

- **Issue #1 final mile**: the public `bioaf-base` GCE work-node image
  still needs to be built and published. Backend seeder is in place
  and gated on `BIOAF_BASE_WORK_NODE_IMAGE_URI`, so this is a one-time
  operator task.
- **Issue #3 bonus**: `_extract_pod_termination_info` does not yet
  surface `Unschedulable: ...` reasons (e.g. `QUOTA_EXCEEDED`,
  `pod didn't trigger scale-up`) in the run-log view. Will be a
  separate follow-up branch.

## v0.11.3

Point release that automates the GCP quota-increase requests bioAF
needs at install time, plus a small refresh of the shell test suite
that had drifted away from the current `bioaf` and `install.sh`
contracts. No schema changes; no migration required.

### Auto-quota-request in `install-gcp.sh`

Resolves the last open item from to-resolve.md issue #3 (CPUS) and
its 2026-05-07 expansion (SSD / DISKS). Fresh GCP projects ship with
quotas too tight for bioAF to schedule even one pipeline pod
(12 vCPUs, 250 GB regional SSD). On v0.11.2 and earlier, the user
had to discover this via `Pending` pods and `QUOTA_EXCEEDED` autoscaler
events, then go to the console to file an increase manually.

`install-gcp.sh` now adds a "Step 5b: GCP Quota Auto-Request" right
after region selection. It checks each of the three quotas bioAF
needs and, for any that are below target, files a `QuotaPreference`
through the Cloud Quotas API:

- `CPUS-ALL-REGIONS-per-project` &rarr; 64
- `SSD-TOTAL-GB-per-project-region` &rarr; 1024
- `DISKS-TOTAL-GB-per-project-region` &rarr; 2048

On a paid billing account the API auto-approves these in seconds and
the installer reports "granted automatically." On a free-trial
billing account the request goes to human review (1-2 business days)
and the installer surfaces a clear "Google needs to review and
approve this -- this is normal" message before continuing. The
install never aborts on a quota request; if a request was actually
denied, the affected pipeline run will surface the underlying
`QUOTA_EXCEEDED` reason in its log.

The logic lives in `installer/quota.sh` (sourced by `install-gcp.sh`
from a local clone, or fetched over HTTPS when the script is
`curl|bash`'d). Cloud Quotas API errors are surfaced verbatim, so a
4xx response shows the API's `code`/`status`/`message` rather than
just an opaque "request failed."

### Stale `bats` shell tests refreshed

`tests/shell/test_bioaf.bats` and `tests/shell/test_install.bats`
hadn't been touched since the original installer commit, but the
underlying scripts had moved on across many releases. Three tests
were checking for behavior that no longer exists:

- `bioaf help` expected `create-admin`, but admin creation moved to
  the web wizard; the test now checks the actually-current commands.
- `install.sh check-prereqs` expected exit 0 on any host with docker
  and git, but `install.sh` now refuses to run on macOS / Windows by
  design (it is meant for the GCP Linux VM); the test now skips on
  non-Linux hosts.
- `install.sh generate-env` was tested as a "refuse to overwrite"
  gate, but the current contract is "regenerate the file but
  preserve known values (POSTGRES_PASSWORD, SECRET_KEY) unless
  `--force` is passed"; the test now pins that contract.

No production code changed -- this section is test-only cleanup.

### Bug fix: install-gcp.sh exited silently on a Cloud Quotas 4xx

The first version of the auto-quota-request flow (built earlier on
this branch) used `curl -fsSL` and propagated curl's non-zero exit
through the `pref_id=$(bioaf_quota_request_increase ...)` assignment
in the orchestrator. Under `set -euo pipefail` (which `install-gcp.sh`
uses) that aborted the entire installer mid-flow with no user-visible
error, right after printing "Requesting an automatic quota increase
from Google..." Two regression tests now pin this down; the helper
always returns 0 and signals failure via empty stdout, matching the
convention `bioaf_quota_poll` already used.

### Bug fix: missing `contactEmail` rejected every QuotaPreference

After the silent-abort fix surfaced the underlying API error, fresh
projects revealed a second issue: the Cloud Quotas API requires a
`contactEmail` field on every `QuotaPreference` body ("Contact email
must be set in order to increase quota value") and the helper was
not sending it. Long-lived projects can quietly accept submissions
without it because of contacts retained from prior console activity,
which masked the requirement during early testing.

The orchestrator now resolves the gcloud-active account once
(`gcloud config get-value account` -- same identity as the bearer
token, so Google can email the right human if review or denial
happens) and threads it into the body. `(unset)` is treated as empty
so installs without a configured account degrade cleanly rather than
sending a literal `(unset)` string as the contact.

## v0.11.2

Bug-fix point release covering the environment-management gaps and a
work-node Packer-build quota issue surfaced while testing v0.11.1
end-to-end on a fresh greenfield install. No schema changes; no
migration required. The bioaf-base work-node seed is gated by
`BIOAF_BASE_WORK_NODE_IMAGE_URI` and is a no-op until the public
image is published, so existing installs are unaffected.

### Environment pickers correctly filter by type

The Notebooks page and the Workbench Environments "All" filter both
showed environments of the wrong type -- pipeline envs leaked into
notebook pickers and into the workbench list, where they could not
actually be selected. Tracked as to-resolve.md issue #2.

- `notebooks/page.tsx` now requests `/api/v1/environments?type=notebook`.
- The Workbench Environments "All" filter fetches `notebook` and
  `work_node` lists separately and merges them; pipeline envs are
  excluded.

### Default environments seeded at bootstrap

Two related gaps blocked first-time users from launching anything
without manual env creation:

- A default notebook env seeder was missing alongside the existing
  pipeline / work_node seeders; the notebooks picker came up empty.
  Added `ensure_default_notebook_environment` mirroring the pipeline
  seeder.
- Seeders only ran from the lifespan startup hook, which skips when
  org / admin do not yet exist. On a fresh install the user
  completes bootstrap *after* startup, so the seeders never took
  effect until the next backend restart. All three seeders now also
  run from the `create_admin` bootstrap endpoint (idempotent).

### Built-in `bioaf-base` work-node environment (opt-in)

Resolves to-resolve.md issue #1 (backend portion). When
`BIOAF_BASE_WORK_NODE_IMAGE_URI` is set, the backend seeds a
system-managed `bioaf-base` work-node env whose single version is
`status=ready` with `image_uri` pre-populated -- so first-launch is
instant and users no longer have to wait through a ~10-15 min Packer
build before they can pick anything from the work-node environment
dropdown. If the env var is unset, the seed is a no-op and the
existing draft fallback still runs (backward-compatible).

The published Artifact Registry / GCE image itself is not yet built;
once available, set `BIOAF_BASE_WORK_NODE_IMAGE_URI` in the deploy
config to surface the seeded env.

### Build trigger UX

- The "build environment" trigger on `/environments` and
  `/pipelines/environments` no longer uses the bare browser
  `confirm()` dialog (which renders with the host IP in the title
  bar and leaks "Cloud Build" terminology users do not recognize).
  Replaced with the existing `ConfirmDialog` modal; copy now
  explains the build runs in the background and the user can keep
  using the app.
- The build trigger endpoint previously caught only `ValueError`,
  so any other failure (GCP API, credentials, packer step) bubbled
  up as a bare 500 with no JSON body and the frontend rendered a
  meaningless "Unknown error" alert. Now catches broad `Exception`,
  logs the stack server-side, and returns a 500 whose detail is the
  underlying error message so the user sees something actionable.

### Work-node Packer build no longer eats SSD quota

The Packer build VM (transient, runs once per work-node image
build) used `pd-ssd` for its 50 GB boot disk. That 50 GB counts
against the regional `SSD_TOTAL_GB` quota -- already pressured by
the GKE pool nodes' `pd-balanced` boot disks (which also count
toward SSD quota). On a fresh GCP project (default 250 GB
ceiling), one running pipeline pool plus the bioaf control VM
consume ~230 GB; the build's +50 GB tipped past 250 and failed
immediately with `Quota 'SSD_TOTAL_GB' exceeded`.

Switched to `pd-standard` for the build disk -- HDD vs SSD makes
no material difference for a one-off conda env install, and the
image artifact uploaded to GCE Image Service still works for
`pd-ssd` work-node boot disks at launch. A regression test
(`test_packer_template_disk.py`) guards `disk_type` and
`disk_size` so future drift trips a clear failure message.

This is a tactical mitigation; the proper fix (auto-request an
`SSD_TOTAL_GB` quota bump alongside the CPU bump) is tracked in
to-resolve.md issue #3.

## v0.11.1

Bug-fix point release for the v0.11.0 SA hardening work. Resolves the
issues found while testing v0.11.0 end-to-end on a fresh greenfield
install. No new features; no schema changes; no migration required.
Existing installs are unaffected (they continue to use the legacy
`service_account_key` code path).

### Sheets reader SA: now keyless

The v0.11.0 plan filed Breakage 6 ("Sheets reader needs `keys.create`,
which the org policy blocks") as a documented limitation. That
limitation was unnecessary -- Google's permission check is
identity-based, so a doc shared with `bioaf-reader@...` accepts an
impersonated token authenticating as that principal exactly the same
way it accepts a token from a stored JSON key.

- `install-gcp.sh` creates the `bioaf-reader` SA, enables
  `sheets.googleapis.com`, grants `bioaf-app`
  `roles/iam.serviceAccountTokenCreator` on the reader SA, and
  embeds the email in the prefill YAML.
- `get_reader_credentials` returns
  `impersonated_credentials.Credentials` in `vm_default` mode (signs
  via the IAM `SignBlob` API). Legacy
  `service_account_key` installs still use the stored JSON key.
- `create_reader_sa` (in-app fallback) drops `keys.create` entirely
  and writes a `tokenCreator` binding on the new SA.
- `sheets_reader_sa_key` is no longer written to `platform_config`
  on new installs.

Works on policy-enforced projects (`iam.disableServiceAccountKeyCreation`)
because that constraint only blocks `keys.create`, not
`serviceAccounts.create` or `serviceAccounts.getAccessToken`.

### K8s adapters and GCS clients routed through `credential_injector`

The original audit missed three adapters (notebook, compute, cellxgene)
and two GCS-client paths (upload signed URLs, storage stats) that had
their own `_get_gcp_credentials`/`_get_gcs_credentials` helpers calling
`json.loads` on `gcp_service_account_key`. Under SA hardening that row
is empty, so they raised `JSONDecodeError` on first use, blocking
notebook session launch and file upload, and 403'ing the storage stats
query.

- `adapters/{notebooks,compute,cellxgene}/kubernetes.py` now route
  through `credential_injector.load_gcp_credentials(cfg)`.
- `upload_service._get_gcs_credentials` and
  `gcs_storage.GcsStorageService.get_credentials` route through the
  same. v4 signed URLs work because impersonated credentials sign via
  the IAM `SignBlob` API and `tokenCreator` includes `signBlob`.
- `storage_service._query_gcs_buckets` /
  `get_lifecycle_policies` use impersonated bootstrap credentials
  (which have unconditioned `roles/storage.admin`) for project-level
  list operations.

### `gke_cluster_name = "null"` sentinel handling

`stack_deployment.py` writes the literal string `"null"` to
`platform_config` when a Terraform output is empty. The compute
adapter's GKE-metrics call forwarded `"null"` to the GKE API
verbatim and spammed Cloud Logging with `clusters/null`
PERMISSION_DENIED entries. New `_resolve_cfg` helper in
`compute/kubernetes.py` treats the sentinel as missing.
`_k8s_get_cluster_status` raises a clear error;
`_k8s_get_cluster_metrics` returns the safe-zero fallback.

### Pipeline launch reload of cluster_config

A backend that started before compute deploy completed could not
launch pipelines after deploy finished -- it failed with "No GKE
cluster endpoint in platform_config" because the sync K8s helpers
used by `ensure_pipeline_namespace` did not reload config from
`platform_config`. New `_ensure_cluster_config_fresh()` helper is
awaited from every async public entry point in the compute adapter
that uses sync K8s helpers downstream (`_k8s_submit_job`,
`_k8s_cancel_job`, `_k8s_get_job_status`, `_k8s_list_jobs`,
`_k8s_get_job_logs`, `_k8s_persist_job_logs`).

### `roles/monitoring.metricWriter` for the Ops Agent

Added to `bioaf-app`'s unconditioned project bindings in
`install-gcp.sh`, `installer/roles_manifest.yaml`, the backend
`APP_ROLES` fallback, and the frontend role-panel guidance. Same
low-risk profile as `roles/logging.logWriter` (write-only,
cost-only). Stops the Ops Agent's
`MonApiPermissionErr: missing roles/monitoring.metricWriter`
log spam.

### Tests

- 2086 backend tests pass (was 2067 in v0.11.0).
- New `test_k8s_adapter_sa_hardening.py` (6 tests) covers
  credential-injector routing across all three K8s adapters, the
  `"null"` sentinel, and the cluster-config reload guard.
- New `test_upload_credentials_sa_hardening.py` (5 tests) covers
  signed-URL credentials, storage-stats credentials, and graceful
  fallback when credentials are unavailable.
- Existing tests that patched the removed `_get_gcp_credentials`
  helper updated to patch `_load_gcp_credentials` instead.

### Known follow-ups (not in this release)

- Large-file upload UX: the v4 single-PUT signed-URL flow shows "0%"
  for several minutes on large files before progress starts moving.
  Root cause is browser-side `xhr.upload.onprogress` throttling on
  large request bodies. Fix is to switch to chunked resumable
  uploads (the protocol `resumableUpload.ts` already implements for
  reference data).
- Compute Terraform output capture: `gke_cluster_name = "null"` is
  written to `platform_config` even though `outputs.tf` declares
  the output. Read-side normalization stops the spammy errors but
  the upstream capture path needs investigation.
- Cellxgene Workload Identity: cellxgene pods can't authenticate to
  GCS under SA hardening because `_ensure_gcp_secret` writes an
  empty key into a K8s Secret. Proper fix is Workload Identity for
  the cellxgene SA.
- Quota-request UX: pipeline launches fail to schedule on
  CPU-quota-constrained projects with no useful in-app message. The
  pod sits Pending until the user manually requests a CPU quota
  increase in the Cloud Console. Captured for a future feature.

## v0.11.0

Service-account hardening for greenfield installs. Eliminates the JSON
service-account key, splits the broad single-SA into a scoped runtime SA
(`bioaf-app`, attached to the VM) and an impersonated bootstrap SA
(`bioaf-bootstrap`, used only for IAM/Terraform/Cloud Build), and bounds
the runtime SA's blast radius to bioAF-managed resources only via IAM
Conditions, Resource Manager tags, and per-resource bindings.

Existing installs are not migrated -- they keep their JSON-key code path
unchanged. The full design is in
`documentation/sa-hardening/03-consolidated-plan.md`.

### Architecture (greenfield only)

- New `bioaf-bootstrap` SA holds the broad project-level roles formerly
  given to the single SA, minus `roles/iam.serviceAccountKeyAdmin`.
  Impersonated by Terraform, Sheets reader provisioning, and the
  notebook/cellxgene/environment image-build services.
- New `bioaf-app` SA is attached to the GCE VM and holds a small set of
  scoped roles: `roles/storage.admin` (`bioaf-*` buckets only),
  `compute.instanceAdmin.v1` (`bioaf-*` VMs only), `container.admin`
  (resources tagged `bioaf-managed=true`), the project-scoped custom
  role `bioafSaManager`, plus `roles/iam.serviceAccountTokenCreator`
  resource-scoped to `bioaf-bootstrap` only.
- Project-scoped Resource Manager tag `bioaf-managed=true` attached to
  bioAF-managed GKE clusters; per-secret and per-subscription bindings
  for `bioaf-app` rendered by Terraform.
- New platform_config key `gcp_bootstrap_sa_email`, persisted at startup
  from VM instance metadata (`bioaf_bootstrap_sa_email`). The
  credential injector and image-build services prefer it over the
  legacy `gcp_service_account_email` so existing keyed installs keep
  working.

### Installer

- `install-gcp.sh` creates both SAs, the `bioaf-managed` tag, the
  custom IAM role, the conditioned bindings, and the resource-scoped
  tokenCreator binding. Attaches `bioaf-app` to the VM and writes the
  bootstrap email into VM metadata.
- The legacy "create SA + JSON key + paste worksheet" step is removed.
- New file: `installer/roles_manifest.yaml` -- single source of truth
  for both SAs' permissions, read by both the installer and the
  backend validation probe.

### Backend

- `credential_injector.load_gcp_credentials` reads `gcp_bootstrap_sa_email`
  first and falls back to the legacy email field.
- `notebook_image_service`, `cellxgene_image_service`, and (transitively)
  `environment_build_service` now obtain credentials via the injector
  so impersonation reaches Cloud Build / Artifact Registry.
- `terraform_executor` injects the bootstrap email into the env dict
  before `build_env`. The Terraform tfvars writer plumbs
  `bioaf_app_sa_email` and `bioaf_bootstrap_sa_email` through to the
  storage and compute modules.
- `gce.py` work-node adapter routes credentials through the injector
  (no more "no JSON key" hard error on greenfield) and drops the
  legacy `gcp_service_account_email` fallback for the VM-attached SA.
- `gcp_config.validate_gcp_credentials` runs a dual-SA probe in
  `vm_default` mode: bioaf-app via raw ADC, bioaf-bootstrap via
  impersonation. Merged result requires both. New
  `app_probe`/`bootstrap_probe` fields on `GCPValidationResult`.
- `sheets_reader_sa_service` surfaces a clear error when `keys.create`
  fails because the project enforces
  `iam.disableServiceAccountKeyCreation`.
- `main.py` lifespan reads `bioaf_bootstrap_sa_email` from VM metadata
  and persists it on first startup (idempotent; skipped outside GCE).

### Terraform

- Per-secret `roles/secretmanager.secretAccessor` bindings for
  bioaf-app (gated on `bioaf_app_sa_email`).
- Per-subscription `roles/pubsub.subscriber` bindings for bioaf-app on
  the ingest worker + dead-letter subscriptions.
- `bioaf-managed=true` tag binding attached to the GKE cluster in both
  the legacy top-level module and the backend `compute` module.

### Frontend

- Setup wizard and GCP settings page replace the hardcoded 14-role
  list with two adjacent panels: bioaf-bootstrap roles (broad) and
  bioaf-app roles (scoped). Validation result shows per-SA pass/fail
  cards when the new probe fields are present; falls back to the
  legacy single list for keyed installs.

### Tests

- `test_credential_injector` extended with three vm_default impersonation
  cases (new key, legacy fallback, neither set).
- `test_terraform_executor` extended to verify `_read_gcp_config`
  selects `gcp_bootstrap_sa_email` and `run_plan` passes it through.
- New: `test_sheets_reader_sa_service`,
  `test_image_build_credentials`, `test_gce_adapter`,
  `test_gcp_config_dual_probe`, `test_bootstrap_metadata`,
  `test_roles_manifest`.
- New CI invariants: `test_bucket_naming_invariant` (every
  `google_storage_bucket` starts with `bioaf-`),
  `test_compute_naming_invariant` (every Python `instance_name = '...'`
  starts with `bioaf-`), `test_gke_tag_invariant` (every
  `google_container_cluster` file declares a sibling
  `google_tags_tag_binding`).

### Documented limitation

- Sheets integration cannot be enabled on projects that enforce
  `iam.disableServiceAccountKeyCreation` because the Sheets reader SA
  still requires `keys.create`. The setup wizard now surfaces a clear
  message on enable rather than a stack trace.

## v0.10.3

Reference Data Ingest: completes the four user-facing capabilities of ADR-017 / ADR-047 (upload, import-from-URL, versioning, and pipeline linkage). Existing reference data CRUD is unchanged; this release adds everything around getting bytes into the registry and using them in pipelines.

### New features

- **Reference upload** -- drag-drop multi-file upload page at `/data/references/new`. Bytes go directly to GCS via resumable session URLs (8 MiB chunks; 64 MiB for files > 1 GiB) so 30+ GB CellRanger references survive flaky lab Wi-Fi
- **Import from URL** -- separate page at `/data/references/import` for pulling references from public sources (GENCODE, 10x, etc.). A per-import GKE Job streams the source into GCS, supports `none`/`gzip`/`tar`/`tar.gz` extraction modes, and reports progress via a polling endpoint
- **Versioning UX** -- reference detail page gets a Versions tab listing every `(name, category)` sibling, with the current row highlighted and deprecated rows dimmed. New "Upload new version" button pre-fills name + category + scope and locks them so only version + files differ
- **Reference parameter type for custom pipelines** -- custom pipelines can declare a parameter as `variable_type='reference'` with a `reference_category` (`genome`/`annotation`/`index`/`atlas`/`markers`/`other`/`any`). At launch, those parameters render a searchable dropdown of active references in that category; the selected dataset's path is stored in run parameters so the existing auto-linker picks it up
- **Linked references on run detail** -- the "References Used" table on `/pipelines/runs/[id]` adds a Category column and turns each reference name into a link back to its detail page

### New endpoints

- `POST /api/references/upload-init` -- create a reference in `status='uploading'` and return per-file GCS resumable session URLs
- `POST /api/references/{id}/upload-complete` -- list the GCS prefix, verify every declared file arrived, persist md5 + size, flip status (`internal -> active`, `public -> pending_approval`, mismatch -> `failed` with prefix purge)
- `POST /api/references/{id}/abort` -- purge GCS objects and delete the reference row (idempotent)
- `POST /api/references/import` -- launch the importer GKE Job
- `GET /api/references/{id}/import-status` -- read progress (`pending`/`downloading`/`verifying`/`extracting`/`finalizing`/`active`/`failed`)
- `POST /api/references/{id}/import-cancel` -- terminate the GKE Job and abort the reference
- `GET /api/references/by-name?name=...&category=...` -- return every version for a `(name, category)` tuple in one round-trip
- `POST /api/internal/references/{id}/import-progress` -- importer-container callback authenticated by `X-Internal-Token` (settings.internal_token); the auth middleware exempts `/api/internal/*` so the container can reach it without a user JWT

### Roles & permissions

- New `references` resource with `view` and `upload` actions. Migration 071 backfills both for `admin`/`comp_bio` and `view` for `bench`/`viewer` on existing system roles. Existing endpoints unchanged; new endpoints use `references:upload`

### Database (additive only)

- Migration 071: backfill `references:view`/`upload` permissions
- Migration 072: `reference_import_progress` table tracking GKE-job-driven imports (PK `reference_id`, cascade delete)
- Migration 073: `custom_pipeline_variables.reference_category` column
- `REFERENCE_STATUSES` extended with `uploading` and `failed`

### Infrastructure

- Terraform `storage` module gains a `bioaf-references-{org_slug}-{stack_uid}` bucket with versioning + CORS for browser PUT/POST
- New platform_config key `references_bucket_name`, populated by the storage stack on apply
- New env var `BIOAF_INTERNAL_TOKEN` for the importer-callback secret

### Spec

- `documentation/spec-reference-data-ingest.md` is the source of truth for this release

## v0.10.2

Point release adding per-pipeline QC dashboard configuration. Existing scRNA-seq dashboards render identically; new templates plug in by shipping a config + extractor instead of forking the dashboard page.

### New features

- **Per-pipeline QC templates** -- pipelines now declare a `qc_template` (`scrnaseq`, `bulk_rnaseq`, or `custom`) and may carry a `qc_config_json` override. The QC dashboard reads sections, metric labels, formats, thresholds, and chart specs from that config instead of hardcoded scRNA-seq logic
- **Custom-pipeline QC dashboards** -- custom pipelines that emit `/outputs/qc_metrics.json` get a real QC dashboard rendered from the version's `qc_config_json`. Both fields are versioned with the pipeline (per ADR-033 immutability) so editing the layout produces a new version
- **QC dashboard config in the pipeline editor** -- new collapsible "QC dashboard config" panel on the custom-pipeline version form: template select + JSON textarea with client-side parse + object-shape validation
- **Generic QC dashboard renderer** -- the QC dashboards page replaces its hardcoded scRNA-seq body with a config-driven `<GenericQCDashboard/>`. Sections, metric cards, formats, threshold colors, and charts all dispatch off `qc_config`
- **Reproducibility snapshot** -- each generated dashboard row stores the resolved render config, so old runs always render the way they were generated even after a pipeline's config changes later

### New documentation

- **`docs/guides/custom-pipelines.md`** -- end-to-end guide to authoring custom pipelines: prerequisites, runtime contract, variables, version cascade, permissions
- **`docs/guides/custom-qc-config.md`** -- reference for the QC config schema (sections, metrics, formats, thresholds), how to emit `qc_metrics.json`, and a hello-world example

### Backend

- New columns on `pipeline_catalog`, `custom_pipeline_versions`, and `qc_dashboards` (additive migration 070) for `qc_template` + `qc_config_json`
- New `app/services/qc/` package: per-template extractors + render configs (`scrnaseq`, `bulk_rnaseq`, `custom`), a resolver that walks run -> custom-pipeline-version -> catalog-entry -> default fallback, and a shared GCS helpers module
- `QCDashboardService` is now a thin orchestrator that dispatches via the template registry; existing `_read_*` helpers remain on the class as backwards-compat shims
- `QCDashboardResponse` gains `qc_config` and `raw_metrics` fields. Pre-snapshot rows substitute the resolved template default on read so legacy dashboards still render
- `CustomPipelineVersionCreateRequest` + `Response` carry `qc_template` + `qc_config_json`; Pydantic enforces the JSON-object shape

## v0.10.1

Point release tightening file upload, association, and provenance display.

### Fixes

- **Drag-and-drop uploader accepts any file type** -- the FASTQ/h5ad/CSV/TSV allowlist silently dropped legitimate files (protocols, READMEs, analysis exports)
- **File search inherits through samples** -- searching by experiment now returns files attached to that experiment OR to any of its samples; searching by project pulls in files at every level beneath. Sample-level pipeline outputs no longer hide from the experiment view.
- **File tiles show full provenance** -- each row renders a `Project > Experiment > Sample > Pipeline Run #N` (or `... > Notebook` / `... > Work Node`) breadcrumb under the filename, with the resolved creator (uploader or pipeline/session launcher) in its own column
- **Explicit Global scope on upload** -- the upload page now requires picking Global / Project / Experiment / Sample; Global files render a distinct badge so they are not confused with truly unassociated files
- **Files page matches Experiment > Files** -- the Data & Files > Files page now uses the same FileBrowser layout as the experiment-scoped Files tab
- **Documents page removed from Data & Files menu** -- file handling is consolidated under Files

### Backend

- New `is_global` column on `files` (additive migration 069)
- `FileService.list_files` cascades inheritance through `sample_files` for both experiment and project filters
- `FileService.get_provenance_for_files` returns batched project/experiment/sample/pipeline-run/compute-session/creator data per page

## v0.10.0

Custom pipelines: define and run user-authored pipelines (bash, Python, Perl, R, etc.) against tracked input data with full provenance, versioned definitions, and Conda-based environments.

### New features

- **Custom Pipelines** -- author pipelines in any language by combining a script, command, and pipeline environment; runs execute as K8s Jobs with input mounts, output collection, and report detection (ADR-044)
- **Pipeline Environments** -- new "Pipeline" environment type with conda-only Docker build routing, separate from Notebook and Work Node environments; managed from a new Pipelines > Environments page (ADR-045)
- **Versioned pipeline definitions** -- each save creates a new pipeline version with its own script, command, variables, and pinned environment version; runs always reference the version they launched against
- **Pipeline variables** -- declare typed variables (string, number, file, sample) on a pipeline; values are validated and delivered as environment variables and a `params.json` manifest at runtime
- **Version cascade** -- rebuilding a pipeline environment automatically creates new minor versions of any pipelines that pin it, via an event-bus-driven cascade handler (ADR-046)
- **Custom pipeline catalog integration** -- the pipeline catalog now lists custom pipelines alongside nf-core entries, with creator and latest-version metadata surfaced on each card
- **Custom pipeline launch dialog** -- type-aware launch flow that renders variable inputs (including file/sample pickers) and submits to the custom-pipeline endpoint
- **Run detail for custom pipelines** -- run detail page renders the pipeline-supplied report (HTML or markdown) and the captured log file, with project/experiment links pulled from launch context
- **Project-scoped outputs** -- custom pipeline outputs register against the launching project (and experiment when applicable) with `pipeline_output` source type and full provenance back to the pipeline version

### Backend

- New models: `CustomPipeline`, `CustomPipelineVersion`, `CustomPipelineVariable`; pipeline_runs gains `custom_pipeline_version_id` and `output_files_json` columns (migration 068)
- `CustomPipelineService` covers CRUD, version management, launch orchestration, manifest building, and output sync
- Kubernetes compute adapter learns to launch custom-pipeline jobs with conda activation, input staging, output collection to GCS, and report artifact detection
- Pipeline monitor handles custom-pipeline run lifecycle: status transitions, log/report retrieval, and output registration via `_handle_completion`
- New API router `app/api/custom_pipelines.py` with permissions `custom_pipelines:create|read|update|delete|launch`, seeded into the four built-in roles

### Frontend

- New pages: Pipelines > Custom (list), Pipelines > Custom > [id] (detail with versions, variables, runs), Pipelines > Environments
- `CustomPipelineLaunchDialog` reuses `FileTreeSelector` for file/sample variable inputs
- Run detail page renders the report and log produced by the pipeline; navigation gains a Pipelines > Environments entry

## v0.9.0

Work Nodes overhaul: GCE VMs with conda environments, GitHub repo cloning, and a redesigned file picker.

### New features

- **Work Nodes on GCE VMs** -- work nodes now launch as full Linux VMs on Google Compute Engine instead of GKE Pods, with SSH access via session credentials (ADR-043)
- **Packer-built VM images** -- work node environments build as GCE VM images via Cloud Build + Packer with conda environments pre-installed for fast startup
- **Independent environment types** -- environments are now tagged as "Notebook" or "Work Node" with separate image pipelines; work node environments are conda-only
- **GitHub repo cloning** -- users manage a list of GitHub repos on the Work Nodes page; selected repos are automatically cloned into `~/repos/` when a work node boots
- **MOTD** -- work nodes display a message of the day on SSH login showing paths to input data, repos, outputs, and scratch space
- **File picker for work nodes** -- the launch wizard now uses the same FileTreeSelector as notebooks, with project -> experiment -> file selection and sample grouping
- **Default Work Node environment** -- a base conda environment (Python 3.11, numpy, pandas, scipy, matplotlib, etc.) is automatically seeded on first boot
- **Files page search and filters** -- added filename search, project filter, experiment filter, and source type filter to the Data & Files page
- **Work node output tracking** -- outputs from work nodes are registered as `work_node_output` source type, distinct from notebook outputs

### Improvements

- **Zone retry on capacity exhaustion** -- VM creation tries zones b, c, f, a in order if GCE returns ZONE_RESOURCE_POOL_EXHAUSTED
- **E2 machine types** -- added e2-standard-4, e2-standard-8, and e2-highmem-8 with better availability than N2 in constrained regions
- **Resource failure UX** -- failed launches due to GCP capacity show "Resource Failure" status with a "GCP Resources Unavailable" detail banner instead of generic "failed"
- **Stop persistence** -- stopping a work node immediately commits a "stopping" status so navigating away no longer shows stale "running" state
- **Project file filter** -- the project filter on the Files page now includes files associated via experiment, not just direct project_id

### Bug fixes

- Fix Packer template syntax (double braces, missing packer init, universe repo, miniconda TOS)
- Fix SSH access (password auth via sshd drop-in config, username in SSH command)
- Fix output sync (SSH into VM before stopping instead of unreliable shutdown hooks)
- Fix environment rebuild for work node type (was hardcoded to Dockerfile format)
- Add google-cloud-compute dependency for GCE adapter

## v0.8.3

Fixes fresh install failure and improves the GCP installer experience.

### Bug fixes

- Fix setup failing on fresh VMs with "vunknown" image tag by adding a grep/sed fallback for Python < 3.11 (Ubuntu 22.04 ships Python 3.10 without tomllib)
- Setup now queries GitHub releases for the latest version with available images, walks back through recent releases if needed, and falls back to building from source as a last resort

### New features

- Add `--version` flag to `./bioaf setup` for installing a specific version (e.g., `./bioaf setup --version 0.8.1`)
- Add a Setup Worksheet section to the GCP installer output with the project ID, region, and service account JSON key highlighted in green for easy copy-paste

## v0.8.2

Update flow improvements for faster updates with less downtime.

### Bug fixes

- Pull pre-built images before restarting containers so the app stays online during the download, reducing downtime to just the restart + migrate window
- Move Cloud Logging agent setup to after restart so it does not block the update while the app is down
- Show restart countdown message in the CLI so users know why the update pauses before restarting

## v0.8.1

Pre-built Docker images published to GitHub Container Registry on each release. This is the first version to ship remote artifacts -- setup and updates now pull pre-built images instead of building on the VM, reducing install and update time from 15+ minutes to seconds. Users who encounter issues can install from source using v0.8.0 and below as they have to this point.

### New features

- Publish backend, frontend, and cellxgene Docker images to ghcr.io on each release, with GHA build cache for fast CI builds
- Setup and update commands pull pre-built images from ghcr.io instead of building locally on the VM
- Frontend image build validation added to PR CI pipeline

### Platform updates

- Add OCI source labels to Dockerfiles for automatic ghcr.io repository linking
- Add `image:` directives to docker-compose.yml alongside `build:` directives, supporting both pull (production) and build (development) flows
- Move Cloud Logging agent setup from start to setup/update only, eliminating a 5+ minute apt-get delay on every restart

## v0.8.0

Google Sheets integration for experiment field setup and sample import.

### New features

- Import column headers from a Google Sheet during experiment creation to populate sample field defaults and custom fields, with a column mapping UI that lets users map sheet columns to existing fields or create new custom fields
- Import sample data directly from a Google Sheet using the same preview, column mapping, and confirm flow as CSV import
- Dedicated reader service account provisioned automatically via the IAM API, managed from Settings > Integrations > GCP
- Auto-match unknown columns to existing custom fields when names match, so repeat imports pre-select the right mapping
- All 19 user-facing sample fields are now recognized during import (not just the 10 defaultable ones), with visual indicators distinguishing fields that support defaults from per-sample fields

### Platform updates

- Add `iam.serviceAccountKeys.create` permission and `roles/iam.serviceAccountKeyAdmin` role to the GCP setup checklist, install script, settings UI, and setup wizard
- Add `google-api-python-client` dependency for Sheets API v4 and IAM Admin API access

### Bug fixes

- Fix IAM propagation race condition when creating the reader service account key immediately after SA creation
- Fix dropdown collision where "Add as new custom field" and "Map to existing custom field" had identical select values when the column name matched an existing field name
- Distinguish "Sheets API not enabled" from "sheet not shared" errors so users get actionable guidance

## v0.7.5

Plot Archive thumbnail bug fix.

### Bug fixes

- Restore Plot Archive previews that broke after the content-token JWT rework. Thumbnails rendered an empty `<img src="">` while the content token was still being fetched, which fired `onError` and latched the card into the "No preview available" fallback. The grid now shows a skeleton until the short-lived content URL is ready.

## v0.7.4

In-app update UX improvements.

### Platform updates

- Add a 60-second "restart warning" step between build and restart, giving users a visible countdown before the backend briefly goes offline during an update
- Settings > Platform Info re-attaches to an in-progress update on page mount, so navigating away and back shows live status instead of an empty banner
- Countdown duration is configurable via BIOAF_RESTART_WARN_SECONDS and skippable with BIOAF_SKIP_RESTART_WARN=1 for development

## v0.7.3

OOM detection, preemption classification, and cluster configuration UX improvements.

### Pipeline monitoring

- Detect OOM-killed pipelines from K8s container termination reasons and set failure_reason to "oom" with actionable guidance
- Detect Spot preemption exhaustion from failed process exit codes (143/137/247) and set failure_reason to "preemption_exhausted"
- Emit PIPELINE_OOM event (critical severity) for notification routing
- Store exit_code on PipelineProcess records from adapter progress data

### Infrastructure UI

- Reorganize cluster config panel into "Pipeline Nodes" and "Interactive Nodes" columns
- Add Spot instance info tooltip explaining cost savings and auto-retry behavior
- Remove pt-5 alignment hack on the Spot toggle

### Pipeline run UI

- Show amber OOM banner with "Update node size" link on run detail page
- Show blue preemption banner with "Re-run" and "Disable Spot" actions on run detail page
- Add orange "OOM" and blue "Preempted" badges on the pipeline runs table

### Database

- Add nullable failure_reason column to pipeline_runs (migration 066)

## v0.7.2

Security hardening from external pentest, deployment and setup reliability fixes.

### Security

- Reject known-insecure JWT secret keys at startup
- Disable OpenAPI docs and Swagger UI in production
- Remove smtp_configured from unauthenticated bootstrap status response
- Require authentication for /api/health/services and /api/health/status
- Replace session JWTs in file/plot content URLs with short-lived scoped tokens (60s TTL)

### Deployment

- Fix GCP zone fallback for regions without a "-a" zone (us-east1, europe-west1)
- Reduce GKE default node pool disk to 30GB to stay within default SSD quota
- Zone fallback in install-gcp.sh retries all zones before failing
- Unique service account name per install to avoid stale IAM bindings
- Role grant errors are now reported instead of silently swallowed
- User-friendly error message for GCP quota failures during deploy
- Add missing google-cloud-iam dependency for orphaned resource cleanup

### Setup Wizard

- Block advancement when GCP validation fails, show results inline
- Surface terraform error details instead of generic "Apply failed"
- Log terraform init exceptions with full traceback

### Fixes

- Fix filename collision when uploading multiple files to same sample
- Fix React hooks violation in PlotThumbnail component
- Run history table shows error messages for failed operations

## v0.7.1

Fix validation error display in setup wizard and all API error surfaces.

### Fixes

- Pydantic 422 validation errors (e.g. invalid org slug) now display the actual error message instead of "[object Object]"
- Applies to all API calls: fetchApi, uploadFile, and downloadFile

## v0.7.0

Security hardening and deployment reliability improvements from external pentest findings.

### Security

- Reject known-insecure JWT secret keys at startup (prevents running with default/public secrets)
- Disable OpenAPI docs and Swagger UI in production (404 instead of serving 376-endpoint schema)
- Remove smtp_configured from unauthenticated bootstrap status response
- Require authentication for /api/health/services and /api/health/status endpoints
- Replace full session JWTs in file/plot content URLs with short-lived, resource-scoped tokens (60s TTL)
- New POST /api/content-tokens endpoint for issuing scoped content access tokens

### Deployment Fixes

- Fix GCP zone fallback for regions without a "-a" zone (us-east1, europe-west1)
- Add backend region-to-zone mapping with correct zones for all 17 supported regions
- Setup wizard now blocks on GCP validation failure and displays missing permissions inline
- Fix zone fallback in frontend settings and setup wizard

## v0.6.6

Automated backup scheduling and timezone fixes across the platform.

### Backup Scheduling

- Backups now run automatically on a user-configured schedule instead of requiring manual triggers
- Enable/disable toggle per tier (PostgreSQL and platform config)
- Set first backup to "now" or a specific future date/time
- Configurable cadence (hours between backups) and retention (days to keep)
- Background loops poll every 60 seconds and execute when a backup is due
- Backups older than the retention period are automatically deleted from GCS
- Add config backup background loop (was previously missing)

### Fixes

- Fix backup settings not persisting across page refreshes (missing transaction commit)
- Fix scheduled backup time shifted by timezone offset (naive local datetime treated as UTC)
- Standardize all date/time display to user's local timezone across the platform

## v0.6.5

Installability improvements: one-command GCP setup, versioned updates from CLI and UI.

### GCP Installer

- Add `install-gcp.sh` for one-command GCP provisioning (VM, firewall, service account)
- Script installs gcloud CLI if needed, creates an e2-medium VM with Docker pre-installed
- Waits for SSH and Docker readiness before presenting next steps
- Optionally creates a service account and prints the JSON key for the setup wizard

### Update System

- `./bioaf update` now accepts an optional version argument (e.g., `./bioaf update 0.7.0`)
- Backs up the database before every update
- Fetches and checks out the target git tag instead of following a branch
- Writes progress status for the UI to track
- Add host-side update agent (systemd service) that watches for trigger files from the backend
- Add "Install Update" button on Settings > Information page with real-time progress display
- Backend resolves pending upgrades on startup (marks completed or failed)

### Fixes

- Fix `get_access_url` on GCE to query metadata server for external IP instead of showing internal 10.x address
- Auto-activate docker group via `sg docker` instead of requiring re-login after VM setup
- Fix bash 3.2 compatibility in installer (macOS ships bash 3.2)

### Housekeeping

- Remove orphaned `frontend/src/app/admin/` pages (all had permanent redirects)
- Update deployment guide, ADR-005, README, and user guides for accuracy

## v0.6.4

Plot archive bug fixes, PDF thumbnail generation, and detail modal improvements.

### Bug Fixes (Issue #151)

- Add unique constraint on `platform_config.key` to prevent duplicate rows that broke the plot archive scanner
- Fix scanner using bare ADC instead of app service account credentials
- Add SVG (`image/svg+xml`) and PDF (`application/pdf`) content-type mappings to file content endpoint
- Preserve click handler on plot thumbnails that fail to load

### PDF Thumbnails

- Render PDF page 1 to PNG thumbnails using PyMuPDF, stored under `_thumbnails/` prefix in the results bucket
- Scanner auto-generates thumbnails when indexing new PDF plots
- Add `GET /api/plots/{id}/thumbnail/content` endpoint for serving thumbnail bytes
- Extend `POST /api/plots/backfill` to generate missing thumbnails for existing PDFs
- Clean up thumbnail blobs from GCS when associated files are deleted
- Offload PDF rendering to thread pool to avoid blocking the event loop

### Plot Detail Modal

- Rework modal to match Data & Files detail layout with metadata grid and download button
- Display project, experiment, pipeline, session, source, and indexed date
- Add file format badge (PNG, SVG, PDF) to thumbnail cards
- Standardize card title font sizing

## v0.6.3

Infrastructure lifecycle stability, Cloud Logging, and deploy UX improvements.

### Cloud Logging

- Auto-detect GCE and attach Cloud Logging using the app's configured service account
- Install Ops Agent via `./bioaf start` for Docker container log collection
- Add `logging.logEntries.create` to GCP validation permission checks

### Infrastructure Lifecycle

- Replace 30-minute hard timeout with in-memory process registry so GKE deploys run to completion
- Fix lock file deletion to use app credentials instead of ADC
- Fix orphaned resource cleanup returning 404 for valid resources
- Expand orphan detection and cleanup to cover IAM service accounts
- Deduplicate orphaned resource entries across repeated failures
- Add GKE cluster and service account scanning via GKE/IAM APIs
- Persist tfvars on each TerraformRun for audit and reproducibility (migration 064)

### Deploy UX

- Show full planned resource list in deploy modal from the start (Queued/Setting up/Done states)
- Move teardown and storage destroy to background endpoints with polling
- Add region/zone selection at deploy time with cross-region cost warning
- Fix empty modal when no active run (idle state with "Starting operation...")
- Fix modal stuck after operation completes (terminal status persistence)
- Visible scrollbar on resource list

## v0.6.2

Audit log coverage gaps and activity feed event fixes.

### Audit Log Coverage (closes #153)

- Add logout endpoint (POST /api/auth/logout) with audit logging
- Log failed login attempts with reason (invalid credentials, account deactivated)
- Log file content serving as download audit entries
- Change role update audit action from generic "update" to "role_change" with old/new role names
- Log environment build success and failure from the build poller
- Log postgres and config backup completion and failure
- Log quota exceeded events alongside event bus emission
- Log notebook session access (who opened which session)
- Normalize download action name from "downloaded" to "download"
- Update audit log page filters with new entity types and actions
- Color-code new action badges (failures red, success green, warnings amber, role changes purple)

### Activity Feed Fixes

- Add PIPELINE_STARTED event type, emitted on successful run submission
- Emit PIPELINE_COMPLETED and PIPELINE_FAILED from pipeline monitor completion handler (event types existed but were never fired)
- Fix AUTO_RUN_BUDGET_DISABLED payload using wrong key ("organization_id" instead of "org_id"), silently dropped by NotificationRouter
- Fix AUTO_RUN_LAUNCHED payload missing org_id, user_id, and all display fields
- Frontend logout now calls backend endpoint so audit log entry is created

## v0.6.1

Pipeline run cost estimates based on actual GCP instance pricing.

### Cost Estimates

- Store cost estimate from compute adapter when launching a pipeline run (closes #203)
- Replace flat-fee stub with actual hourly spot rate for the pipeline node pool (n2-highmem-16)
- UI column renamed from "Cost" to "Est. $/hr" to clarify that values are hourly node rates, not totals

## v0.6.0

Automatic pipeline runs triggered by sample completeness, manifest reconciliation fixes, pipeline execution fixes, and UI cleanup.

### Auto-Run Pipelines

- Configure pipelines to run automatically when all expected files for a sample arrive and pass MD5 verification
- New ExperimentAutoRun and PendingAutoRun models with API endpoints for CRUD and status
- Background loop launches pending runs after configurable delay
- Auto-run evaluation integrated into the manifest ingest flow
- Replaced old trigger infrastructure (trigger_service, pipeline_triggers) with the new auto-run system

### Manifest Ingest Fixes

- Fix race condition where files arriving before the manifest were never linked to samples
- Retroactive reconciliation: when a manifest arrives, match already-ingested files by MD5 + filename + org + 2-hour time window
- Content-aware redelivery guard: compare incoming manifest entries against existing ones instead of just checking for existence
- Forward-path query now prefers MD5+filename match, falls back to filename-only for checksum mismatch detection
- Shared reconcile_manifest_entry() helper eliminates duplication between forward and retroactive paths

### Pipeline Execution Fixes

- Re-enable Fusion for GCS-backed pipeline runs (was incorrectly made opt-in, breaking all K8s process pods)
- Fix trace parser reading wrong column for process names ("process" vs "name" in Nextflow trace.tsv)
- Fix Nextflow K8s executor test to match Fusion-always-on behavior

### Pipeline Run UI

- Show pipeline logs directly without process dropdown for K8s runs (single log, no selection needed)
- Auto-detect protocol from sample chemistry_version, remove manual CV dropdowns from launch wizard
- Add bulk sample deletion with confirmation modal

### Navigation and Settings

- Remove unused Pipeline Scheduling placeholder page
- Move Naming Profiles from Settings to Data & Files section
- Consolidate GCP, SMTP, and Slack settings into Settings > Integrations with tabbed layout
- Add Seqera tab with coming-soon placeholder for Fusion license support

## v0.5.5

Auto-ingest pipeline hardening and manifest-driven file association. Groundwork for the upcoming auto-run pipeline feature.

### Auto-Ingest Fixes

- Pass stored GCP service account credentials through all downstream GCS operations (manifest reads, file copies, cleanup deletes)
- Fix double-delete: skip cleanup when move_file already deletes the source
- Fix duplicate manifest entries on Pub/Sub message redelivery
- Fix ManifestEntry reconciliation when duplicate pending entries exist
- Convert base64 MD5 from GCS Pub/Sub to hex for manifest checksum comparison
- Move manifest reconciliation before file copy so resolved experiment IDs determine the GCS prefix

### Manifest-Driven Sample Linkage

- Derive experiment and project from resolved samples in manifest ingest
- Create sample_files junction rows during file ingest for manifest-resolved samples
- Set file.experiment_id from manifest resolution so files appear in the correct experiment
- Add batch-position mapping via sample_index (S-number) segment in naming profiles

### UI

- Replace Sample Batch, Seq. Batch, and Pos. columns on the samples table with a Files count column
- Fix CSV upload custom field storage and mapping
- Fix auto-ingest settings save and listener restart behavior

### Housekeeping

- Rename sample_id_external to sample_id_unique across the codebase (DB column unchanged, additive-only)
- Fix file deletion blocked by manifest_entries FK constraint
- Fix serialize_entity to handle attribute/column name mismatches

## v0.5.4

Bug fix for database restore and UI cleanup on the Backup & Recovery page.

- Fix `_build_restore_url()` mangling database credentials when the PostgreSQL username contains "bioaf" (caused auth failures after restore swap)
- Replace browser `confirm()` dialogs with in-app ConfirmDialog on all backup restore/accept/reject actions

## v0.5.3

Setup wizard overhaul and installer improvements.

### Setup Wizard

- Setup flow now starts with a terminal-issued setup code that proves host access, replacing the old email verification step
- Wizard steps reordered: setup code, admin creation, org name, GCP credentials, SMTP, infrastructure decision, stack selection
- "Skip for now" buttons renamed to "Do this later" throughout
- Infrastructure step is a decision fork: deploy now or configure later
- Infrastructure init button shows processing state during terraform setup
- Removed team invite step from the wizard (available later from Settings)
- Price estimate removed from Kubernetes + GCS card

### CLI

- `./bioaf setup` now auto-runs the installer when `.env` or TLS certs are missing, so users can go from `git clone` to `./bioaf setup` in one step
- `./bioaf setup` prints the one-time setup code in green with the login URL
- macOS and Windows are detected early with a message pointing to the GCP setup docs
- `./bioaf create-admin` deprecated in favor of the web-based setup wizard

### Backend

- New `SetupCodeService` generates 6-character alphanumeric codes (bcrypt hashed, 1-hour TTL, single-use)
- New bootstrap endpoints: `generate-setup-code` and `verify-setup-code`
- `create-admin` endpoint now requires a setup JWT instead of being fully open
- Bootstrap status endpoint returns `has_setup_code` and `has_admin` fields
- Non-streaming `POST /api/v1/infrastructure/terraform/init` endpoint for the setup wizard
- Migration 061 adds `setup_code_hash` and `setup_code_expires_at` to organizations

### Getting Started (stubbed)

- 13-slide onboarding component with highlight overlays built but not yet linked
- Screenshots from marketing site included as placeholders, will be recaptured from the running app
- Route and component exist at `/getting-started` but are not accessible from the UI

## v0.5.2

Batch UX rework, custom fields, and entity snapshots.

### Batch UX

- Batches are now text fields on samples with find-or-create behavior instead of separate management pages with ID assignment
- Sample batches scoped per experiment, sequencing batches scoped per organization
- Batch codes added to sample field defaults at experiment creation
- CSV upload columns renamed to user-facing `sample_batch` and `sequencing_batch`
- Batches tab renamed from "Sample Batches" and counter removed

### Custom Fields

- Custom fields section on experiment create always visible (no longer gated behind template selection)
- Template-driven custom fields auto-populate; users can add arbitrary fields on top
- Custom fields support `is_required` flag with migration 059
- Custom fields editable on experiment detail page overview
- Experiment custom fields now inherited by samples as per-sample values (migration 060, new `sample_custom_fields` table)
- Sample create/edit forms render experiment custom field inputs
- Sample view modal displays custom field values

### Entity Snapshots

- Entity snapshots model and migration for point-in-time metadata capture
- Snapshot integration into audit service with optional snapshot parameter

### Manifest-Driven Ingest (foundation)

- Sequencing batch and manifest entry models with API
- Manifest parsing service for md5sum and CSV formats
- Manifest retry service for pending file verification
- Activity feed logging for manifest ingest events
- Sample completeness trigger and trigger_on schema field
- Auto-ingest manifest configuration UI
- This lays the groundwork for pipeline automation but does not finalize it

### Other

- Restored dropped columns on `sample_batches` (instrument model, platform, quality score encoding, sequencer run ID)
- GEO export reads instrument from sequencing batch
- Dropdown widths in field defaults now match text input widths

## v0.5.1

Improve notebook file selection UX.

- Files in the notebook launch picker are now sub-grouped by GCS subdirectory path (e.g., star/001/Gene/filtered vs star/001/Gene/raw), so identically named files from different pipeline stages are clearly distinguishable
- Each file shows a source type badge (Pipeline, Notebook, Upload) and creation date
- Files linked to a sample no longer duplicate under "Experiment Files"
- Launch and detail modals widened to 800px to prevent truncation

## v0.5.0

Notebook file lifecycle and environment build versioning.
This release introduces a complete file lifecycle for notebook and SSH sessions, fixing GCS storage mounting and adding structured input/output management with full provenance tracking.

### GCS Storage Fixes

- Fix GCS bucket mounting for notebook and SSH sessions: working bucket config, FUSE CSI annotation, SA key secret mount, and gcloud auth activation for Workload Identity environments
- Fix Workload Identity annotation not applied after namespace was cached
- Add gcs-sync sidecar container for reliable output persistence at shutdown

### Notebook File Lifecycle (ADR-040)

- Input files now mount with directory structure preserved: `/data/{project}/{experiment}/{sample}/{tool}/filename`
- Designated `/outputs/` directory on all session types (Jupyter, RStudio, SSH) for persistent analysis outputs
- On shutdown: outputs synced to GCS, notebook/script files (.ipynb, .Rmd, .R, .py) captured automatically
- Two-phase output persistence: working bucket during session, moved to results bucket on close
- Output files registered with full provenance (source_type=notebook_output, linked to project/experiment)
- 30-minute shutdown timeout for large file sync with UI status indicator
- Fix FILE_INVENTORY.md shell escaping that broke init container file copying partway through

### Environment Build Versioning (ADR-041)

- Rebuilding an environment version creates a minor version (v1 rebuild produces v1.1) instead of overwriting the image
- New `build_number` column on EnvironmentVersion with unique constraint
- Image tags use `v{version}.{build}` format (e.g., `v1.1`, `v1.2`)
- New rebuild endpoint: `POST /environments/{id}/versions/{vid}/rebuild`
- Notebook sessions now link to `environment_version_id` for traceability

### Provenance

- Session provenance endpoint: `GET /notebooks/sessions/{id}/provenance`
- Provenance reports for notebook outputs now include environment version, input files, session resources, and git info
- Markdown and PDF renderers display full source section for notebook and pipeline outputs
- Provenance preview panel displays inline source details instead of skipping nested data

### Frontend

- Shutdown sync indicator: spinner with "Syncing outputs to GCS..." while session stops
- Environment version picker shows `v{version}.{build}` format and passes `environment_version_id` in launch request
- Session detail modal shows environment version and provenance for stopped sessions
- Toggleable quick start guide on Notebooks and Work Nodes pages explaining `/data/`, `/outputs/`, environments, git, and credentials

### Schema Changes

- Migration 057: adds `build_number` to `environment_versions`, `gcs_output_prefix` to `compute_sessions`

## v0.4.1

Fix cellxgene adapter, image pipeline, and publish UX (#195)

## v0.4.0

Usability: real backups, service health, version checking (#194)
