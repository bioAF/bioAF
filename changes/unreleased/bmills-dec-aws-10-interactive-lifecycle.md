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
- Accept a repeated input file once when starting a session.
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

### cellxgene

- Track each publication's viewer through a scheduled, restart-safe lifecycle that keeps the same
  startup time limits, and keep a viewer recorded for operators when its File is deleted.
- On AWS, remove viewer load balancers before a compute teardown destroys the cluster, so their ELBs
  and security groups no longer block VPC deletion. The removal checks only the cluster the destroy
  plan deletes, and refuses the teardown if that cluster cannot be confirmed.
- Publish a viewer's address only from the Service bioAF verified for that viewer.
- Stage a viewer's runner identity and key from the same cluster its viewer is created on.
- Reconnect to the cluster when its AWS region or Google credentials change, use a changed notebook
  runner setting on the next launch, and update the stored Google key in the notebook and viewer
  namespaces after it is rotated (never back to an older key).
- Stage the stored Google key for notebook and viewer Pods only when the deployment uses key
  credentials and bioAF can confirm the cluster it is starting on, and refuse to start one when a
  Secret under bioAF's key Secret name belongs to something else.
- Download the exact published dataset version into each viewer. **AWS installations: run the
  installer's IAM reconciliation before upgrading**, which adds `s3:GetObjectVersion` to the viewer's
  read-only policy.

### Security

- Never save or restore the Git SSH credentials written into an RStudio home, and never follow a
  symbolic link out of a notebook home or outputs folder when saving.
