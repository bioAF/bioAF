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
- Never act on a replacement cluster that reuses the old cluster's name, and on EKS start a session
  only after its runner role is confirmed (no Google key is read there).

### Headless notebook runs

- Commit a validation reproduction run before its Pod is created, save its results under its own
  session, never touch the user's interactive home, and release its Pod on every ending, including
  an idle stop and recovery after a crash.

### cellxgene

- Track each publication's viewer through a scheduled, restart-safe lifecycle that keeps the same
  startup time limits, and keep a viewer recorded for operators when its File is deleted.
- On AWS, remove viewer load balancers before a compute teardown destroys the cluster, so their ELBs
  and security groups no longer block VPC deletion. The removal checks only the cluster the destroy
  plan deletes, and refuses the teardown if that cluster cannot be confirmed.
- Publish a viewer's address only from the Service bioAF verified for that viewer.
- Download the exact published dataset version into each viewer. **AWS installations: run the
  installer's IAM reconciliation before upgrading**, which adds `s3:GetObjectVersion` to the viewer's
  read-only policy.

### Security

- Never save or restore the Git SSH credentials written into an RStudio home, and never follow a
  symbolic link out of a notebook home or outputs folder when saving.
