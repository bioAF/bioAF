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
