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
