### Notebook Sessions

- Save a session's work through one checked path on Stop, both idle stops and manual sync: idle stops
  now save `/outputs` and scripts and register them, every copy and the output listing are checked,
  and a save that cannot be confirmed keeps the session's Pod for a retry instead of looking saved.
- Record whether a session's saved home was restored. When it was not confirmed, save that session's
  home beside the user's home (`sessions/<id>/home-unverified/`) instead of over it.
- Register outputs that share a file name in different folders, and move each one to the results
  bucket so its working copy is removed only after the new reference is saved.
- Act on a notebook session or headless run only through the cluster and objects recorded for it, so a
  replacement cluster's same-named resources are never touched. **After upgrading, run the notebook
  identity step once** (`python -m app.cli.bind_notebook_identity`, then with
  `--confirm-cluster-not-replaced`): sessions started before this release are not stopped or cleaned up
  until it records their identity. Until then, their browser access and terminal instructions are
  refused as well.
- Save a session that is stopped during a manual sync once the sync finishes, instead of releasing
  it unsaved, and never save a stopped session twice when only its release needs retrying.
- Keep a session's Pod when its launch fails after the Pod was created: bioAF records the Pod and its
  cleanup saves any owed work before releasing it, instead of the launch deleting it.
- Record a session's home destination when it is reserved, so a session whose launch reply was lost
  still saves its home; link its input files once its launch (or its later recovery) confirms it, so a
  launch that created nothing lists no inputs.
- Show a session as stopped as soon as Stop (or an idle stop) is accepted, and save it if it was running
  at that moment; its save and release follow, and are finished by the periodic cleanup if the server
  restarts meanwhile. A second Stop of a stopping session adds nothing. An idle stop leaves alone a
  session that failed or was left for an operator meanwhile, and announces nothing then.
- Accept a repeated input file once when starting a session, and retry recording a session's input
  files on later cleanup passes when the first attempt fails, without letting sessions that keep
  failing hold up the rest.
- Leave a session that another cleanup completed or left for an operator as it is when a slower
  cleanup arrives afterwards. Stop retries a session that was already left for an operator when Stop
  was pressed, never one that is left for an operator afterwards.
- Keep the recovered-home location and any lost-work note on a session through every later cleanup.
- Run one save or cleanup of a session at a time. After a crash, a session's cleanup waits for the
  dead worker's claim to expire (45 minutes) before it releases the Pod.
- Skip a manual sync (reported as not attempted) until bioAF has confirmed the session's Pod, and once
  the session is stopping or its cluster changed.
- Leave for an operator, never delete, an object that carries a session's labels but appears after its
  launch window closed; one that appears inside the window is confirmed and released on a later pass.
- Refuse terminal instructions and browser access for a Pod whose Organization label, owner or state
  no longer matches the session, checked on every request.
- Never act on a replacement cluster that reuses the old cluster's name, and on EKS start a session
  only after its runner role is confirmed (no Google key is read there).

### Headless notebook runs

- Commit a validation reproduction run before its Pod is created, save its results under its own
  session, never touch the user's interactive home, and release its Pod on every ending, including
  an idle stop and recovery after a crash.
- Keep a run's completed or stopped result when a delayed launch error or a slower worker arrives
  afterwards, never save a run twice once its results were saved, and finish runs whose save was
  interrupted by a crash once the interrupted worker's claim expires.
- Never add a failed run's files to the File list, even when it fails while its results are being
  saved; its saved files stay recorded on the run.
- Remove a run's copy of the Google key when its launch fails before its Pod exists.

### cellxgene

- Track each publication's viewer through a scheduled, restart-safe lifecycle that keeps the same
  startup time limits, and keep a viewer recorded for operators when its File is deleted.
- On AWS, remove viewer load balancers before a compute teardown destroys the cluster, so their ELBs
  and security groups no longer block VPC deletion. The removal checks only the cluster the destroy
  plan deletes, and refuses the teardown if that cluster cannot be confirmed.
- Publish a viewer's address only from the Service bioAF verified for that viewer.
- Stage a viewer's runner identity and key from the same cluster its viewer is created on.
- Reconnect to the cluster when its AWS region or Google credentials change, and use a changed
  notebook runner setting on the next launch.
- Give each notebook session and each viewer its own copy of the stored Google key, taken when it
  starts and removed with it. A rotated key reaches only sessions and viewers started after the
  rotation; running ones keep the key they started with until they stop.
- Stage the stored Google key only when the deployment uses key credentials and bioAF can confirm
  the cluster it is starting on, and refuse to start a session or viewer when a Secret under its key
  name belongs to something else.
- Publish a viewer only when bioAF can confirm which cluster it is created on, and never count a
  viewer as removed from a cluster other than that one. A viewer whose creation result was lost stays
  under cleanup for an hour, also when the server stopped during its creation, so an object the
  cluster creates late is still removed; on AWS, a compute teardown waits until then.
- Unpublish a viewer published before this release once bioAF has confirmed on the current cluster
  that it is that publication's viewer; one whose ownership is unclear is left for an operator, and a
  check that could not finish is retried.
- Remove a viewer's Deployment, Service and key Secret only under the identity bioAF recorded for each
  one, so an object that later takes a viewer's name is never removed, and keep removing the viewer's
  own resources (retrying any that fail) when another object under its name belongs to something else.
- Keep a viewer serving when its File is deleted while bioAF is checking it, and start a failed
  viewer's cleanup only when its publication actually failed.
- Remember what a viewer or notebook launch created even when a later step fails, and remove exactly
  those objects, never another one that later takes the same name.
- Remove a notebook session's access and key Secrets only under the identity its launch recorded, so a
  Secret that later takes the name is never removed; a Secret whose owner could not be attached is still
  removed.
- Keep removing a viewer's public Service when its Deployment belongs to something else, including a
  Service that appears late or could not be checked at first, and remove a pre-release viewer's Service
  even when its Deployment cannot be read yet.
- Never let a compute teardown, or a later Unpublish, remove a viewer Service that was replaced while the
  teardown was checking it.
- Never fail or deadlock when two operations (Unpublish, File deletion, compute teardown) reach a
  pre-release viewer at the same time.
- Never let a retried compute teardown, or a later Unpublish, remove a viewer Service that took the name
  after an earlier teardown listed another one but could not confirm it, including viewers the earlier
  teardown never reached.
- Save and remove a background notebook run's Pod when its launch answers only after the run was already
  settled, waiting for the notebook to start first, instead of leaving it running or removing it unsaved.
- Never save or remove a background notebook run's Pod on a status that could not be read; wait instead,
  without using up its save attempts.
- Ignore a late launch answer that names another Pod, cluster or workload than the one recorded, keeping it
  for an operator.
- Never let an Unpublish running during a compute teardown remove a viewer Service that replaced the one the
  teardown listed, and never deadlock a compute teardown against a File deletion.
- Keep a background notebook run's count of failed saves when its Pod cannot be checked, and count only real
  save failures.
- Record a notebook's input files only from a launch answer that matches the session, including a late
  partial answer.
- Never use up a notebook's save attempts while bioAF cannot reach or confirm the session's cluster; within the
  run deadline the save runs once the cluster is reachable again, and only saves that actually ran and failed
  count.
- Keep a background notebook run's count of failed saves when it is stopped for being idle, failed, deferred or
  left for an operator, so it is never retried more than five times.
- Never record a notebook's input files for a launch answer when another worker changed the session while that
  answer was being applied.
- Report and audit a background notebook run's real state when its launch answer is ignored, so a validation
  study falls back to Level 2 at once when the run had already failed.
- Stop a notebook cleanup that started before a late launch reported one of the session's Secrets, so a
  Secret that replaced the session's is never deleted.
- Record the Secrets a notebook or headless launch created even when a later launch step fails, or when
  the session was failed or stopped before the launch answered.
- Run no command in a notebook Pod (saves, output listing, manual sync) unless the session's cluster and
  Pod are the ones recorded for it.
- Download the exact published dataset version into each viewer. **AWS installations: run the
  installer's IAM reconciliation before upgrading**, which adds `s3:GetObjectVersion` to the viewer's
  read-only policy.

### Security

- Never save or restore the Git SSH credentials written into an RStudio home, and never follow a
  symbolic link out of a notebook home or outputs folder when saving.
