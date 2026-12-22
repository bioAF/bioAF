### Upgrading

- **Work Node versions built before this release are launched only after their image is verified.**
  A stored image name must resolve to exactly one image in this installation's project or account;
  otherwise the launch is refused and rebuilding the version fixes it. Nothing is rebuilt or rewritten
  automatically.

- **AWS installations: run the installer's IAM reconciliation.** It stops the application and the roles it
  creates from changing or removing a Work Node's identity tags after launch, or deleting all tags at once.

### Work Nodes

- Give every Work Node image build its own image and its own build archive. A retry or rebuild never
  replaces, deregisters or deletes an earlier image, so earlier ready builds and running nodes keep
  theirs. Earlier images keep accruing storage charges until an operator retires them
  ([Work Node images](docs/operations/work-node-images.md)).
- Mark a Work Node version ready only when its build produced exactly one private image owned by this
  installation, and launch that exact image. A launch never picks the newest image that shares a name,
  and never boots an image ID it cannot verify as this installation's build.
- Offer and launch exactly the machine a Work Node choice advertises. On AWS the 16-CPU V100 choice
  would launch an 8-vCPU `p3.2xlarge`, so it is shown as unavailable and refused instead of shrunk;
  choices that are the same EC2 machine are listed once (older clients can still send either name).
  Each new node records the native machine it was requested as (`allocation` in the API).
- Publish every deployed AWS public subnet as a Work Node placement candidate (`work_node_subnets`,
  a new compute output that changes no resources). Until the compute deployment is refreshed, the one
  existing subnet stays the only candidate.
- Start AWS Work Nodes with many input files: the startup script is sent compressed, and a launch that still
  cannot fit is refused with a clear message before anything is created.
- Publish each AWS Work Node's host key fingerprint in a tag fixed at launch, and require instance metadata
  session tokens. An operator can verify a node's SSH host with bioAF down
  ([runbook](docs/operations/work-node-host-verification.md)).
- Try the next zone only when the cloud confirms the previous one has no capacity; on AWS this now uses
  every deployed zone. An unanswered request is never retried elsewhere: it is reconciled, and a VM that
  appears later is recorded for the operator instead of being started.
- Show a newly launched Work Node as awaiting its first report until the node actually reports, instead of
  as reporting from the moment it was created.
- Save a Work Node's `/outputs` file by file before deleting it: every regular file must be stored with the
  same size and contents (large files in checked parts), links are never followed, and the VM is deleted
  only after the provider confirms it is gone. A long save continues from its checked progress on the next
  attempt; a copy that outlives its connection is recovered without trusting its destination.
- Register a stopped node's outputs from what was proven saved, and keep registration and relocation owed
  (retried in the background) if they fail, instead of finishing the Stop without them.
- Keep a Work Node's reported SSH policy and launch record when they arrive while the node is still
  launching.
