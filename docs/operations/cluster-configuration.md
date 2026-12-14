# Cluster configuration (pipeline and interactive pools)

**Infrastructure > Components > Cluster Status > Configure** sets seven values: the pipeline pool's
machine, maximum nodes, Spot use, node disk size and node disk type, and the interactive pool's
machine and maximum nodes. **Apply and redeploy** saves them, plans the compute stack and applies the
plan in one operation. This page covers how each cloud represents the settings, what an AWS
upgrade does with values saved before this release, how the AWS pipeline disk is migrated, the
permissions involved, and rollback limits.

## What each cloud offers

| Setting | GCP | AWS |
| --- | --- | --- |
| Machines | GCE machine types (the listed choices, or any custom name GCE accepts) | EC2 instance types of the standard m, r and c families. GPU, Graviton (ARM) and burstable types are refused. |
| Disk size | 50-1000 GB | 50-1000 GiB (EBS sizes are GiB) |
| Disk type | `pd-standard`, `pd-balanced`, `pd-ssd` | `gp3` (default for new node groups), `gp2` |

Each cloud refuses the other's values (for example `pd-ssd` on AWS) with an error before anything
is saved or planned. On AWS a historical GCE name with an exact CPU-shape equivalent (for example
`n2-highmem-16`, saved as `r5.4xlarge`) is accepted and saved as its EC2 type.

The disk is each node's boot and ephemeral storage (container images, task work directories). It is
not the scratch volume or the durable output storage.

## AWS: what an upgrade does with earlier saved values

Before this release the AWS compute stack ignored all seven values: every AWS cluster runs the
compute module's defaults (`r5.4xlarge`, 20 nodes, Spot, 100 GiB, `m5.2xlarge`, 5 nodes),
whatever the form showed. Database migrations also stored GCE names on every installation.

After the upgrade:

- Nothing changes by itself. Every compute plan (an upgrade, **Check for Infrastructure Updates**,
  a redeploy) reads the cluster's node groups from the remote compute state and passes those exact
  values back for any setting that has not been configured since the upgrade.
- A setting becomes configured when an **Apply and redeploy** includes it. Only the settings an edit
  includes change; the others keep what the cluster runs.
- The configuration form shows what the cluster runs, not the earlier saved values. The disk type
  of an existing node group shows as "not read yet" until the first compute plan reads it from the
  group's launch template.

## AWS: the pipeline node disk

Existing pipeline node groups use EKS's own launch template, with the disk size set on the group.
bioAF's own launch template (root volume only) is needed to set the disk type. Attaching it to an
existing group replaces the group, so it happens only when an operator changes the disk:

| Change | What happens to the pipeline node group |
| --- | --- |
| First change of disk size or type on an existing group | The group is replaced under the same name (`bioaf-pipelines`), with the same labels, taints and autoscaler discovery. Work running on it stops. |
| Later disk changes | A new template version. EKS replaces the group's nodes with new ones; work running on them stops. |
| Machine type or Spot | The group is replaced (EKS cannot change these in place). |
| Maximum nodes | Updated in place. Lowering it below the running count can remove nodes. |
| Upgrade, unrelated edits, Check for Infrastructure Updates | Nothing. |

A size-only change keeps the node group's current type (a `gp2` group stays `gp2`); a type-only
change keeps the size. Explicit encryption and KMS settings of the root volume, and the nodes'
instance metadata settings (IMDSv2 required, hop limit 1), are carried into the new template. The
template sets only the root volume and those metadata settings: EKS keeps choosing the AMI and
bootstrap and attaches the cluster security group, as it did before. The metadata settings are
explicit because EKS raises the hop limit to 2 for a group whose template leaves them unset, which
would let ordinary pods reach the node's instance credentials.

The plan stops with nothing changed when:

- the current root volume cannot be read (check the app's `ec2:Describe*` and `autoscaling:Describe*`
  access and retry), or
- a size-only change is requested on a group whose current type bioAF does not offer (for example
  `io1`): include `gp3` or `gp2` in the change.

A pipeline group that uses a launch template attached outside bioAF keeps that template on every
plan; bioAF refuses to change its disk (change it in that template instead).

New AWS installations create the pipeline group with bioAF's template at 100 GiB `gp3`. The
interactive, system and pipeline-head groups keep their existing disks (100, 30 and 30 GiB).

## Permissions

This release adds one statement to the installer's `bioaf-app-access-core` policy:
`Ec2LaunchViaOwnedTemplate`. When a managed node group uses a launch template, EKS checks it by
authorizing `ec2:RunInstances` as bioAF's app role, without tags, through that template. The
statement allows `ec2:RunInstances` on instances, volumes, network interfaces, security groups and
images only when the call names a launch template (`ec2:LaunchTemplate`); the template itself must
carry this installation's `bioaf:installation` tag (the existing `Ec2ChangeOwned` statement), so only
bioAF's own templates qualify. The existing statements already cover creating the tagged template,
its versions and deletion, and the `ec2:Describe*` / `autoscaling:Describe*` reads.

**Existing AWS installations:** reconcile the app policy with operator credentials before the first
pipeline disk change, following [AWS permission reconciliation](aws-permissions-reconcile.md). The
application cannot grant this itself. Without it, the first disk change fails at node group creation
with `You are not authorized to launch instances with this launch template`; because the old group
is removed first, the pipeline pool then has no node group until the change is applied again after
the reconciliation (the next apply recreates it with the requested disk). New installations get the
statement from the installer.

## The quota check before applying

The Configure form, `GET /api/v1/infrastructure/cluster/config` and the preflight check whether the
pipeline pool's maximum fits the region's quota, and **Apply** refuses a pool that cannot build a
single node (`block`) before anything is saved or planned. `warn` (fewer nodes than the maximum fit)
and `unverified` (some required quota could not be checked) never block. The check is a steady-state
estimate: it does not reserve capacity, predict stock, or cover temporary extra nodes during a
replacement.

| | GCP | AWS |
| --- | --- | --- |
| Quotas | Region quotas: the machine family and aggregate CPU quota, Spot fallback to `CPUS`, `SSD_TOTAL_GB` or `DISKS_TOTAL_GB` | Service Quotas applied values: `L-1216C47A` (Standard On-Demand vCPU) or `L-34B43A08` (Standard Spot vCPU), and `L-7A658B76` (gp3) or `L-D18FCD1D` (gp2) storage in GiB |
| Usage | The region's reported usage | vCPU: EC2's CloudWatch usage metric for the quota's class (at most 15 minutes old), else a complete count of the region: running On-Demand instances outside a capacity reservation plus the full size of each reservation the account owns that counts toward the quota (active, scheduled, pending, assessing or delayed; a reservation shared from another account counts toward that account), running Spot instances and open Spot requests (a fulfilled request once). Storage: every gp2/gp3 volume, attached or not |
| The pool's own nodes | Live node count x current shape | The pipeline node group's actual instances and volumes, by their real type and class, only after the cluster's identity (recorded ARN and creation time, or name, account, region, endpoint and CA) matches. Nodes in a capacity reservation and volumes kept on termination are not credited: they stay charged after a replacement. A volume is credited only while it is still attached to the node that names it and deleted with it |

On AWS a dimension that cannot be measured completely (no applied value, a denied or throttled read,
a stale metric, an incomplete listing, an unverified cluster, a pool resource that two reads describe
differently, a Spot instance still starting) is reported as not checked rather than as free. Each
dimension stands alone: a lookup only one quota needs (capacity reservations for On-Demand, Spot
requests for Spot, volumes for storage) leaves only that quota unchecked, so the others can still
block. A resource listed twice is counted once, and repeats that disagree, or a record without an ID, leave only its quota unchecked. Node group membership a response omits is not checked, never treated as an empty pool. While pool nodes are starting, stopping or were
launched near the metric's sample (including nodes of a group that was deleted), the dimension is
counted from the region's inventory instead. A pipeline group from before this release whose disk
type is not recorded yet is priced at the type its launch configuration reads, when that is
unambiguous; nothing is written.

**Permissions (AWS):** the reads need `servicequotas:GetServiceQuota` on exactly those four quota ARNs
in this account and region, and `cloudwatch:GetMetricData` in this region only (`aws:RequestedRegion`;
CloudWatch has no metric-level resource or namespace condition for it). Both are in the installer's
`bioaf-app-access-services` policy; the existing `ec2:Describe*`, `autoscaling:Describe*`,
`eks:Describe*` and `sts:GetCallerIdentity` grants cover the rest. No quota-increase or write action is
granted. **Existing AWS installations** keep `unverified` until an operator reconciles the app policy
([AWS permission reconciliation](aws-permissions-reconcile.md)); configuration stays usable meanwhile.
The backend logs `AWS quota <code> left unchecked (<reason> at <operation>)` once per quota that ends up unchecked, naming the AWS operation that failed and the next step.
GCP needs no new permission.

Reverting the application removes the AWS check (it returns `unverified` again); it changes no saved
setting or resource. Leaving the two grants in place after a rollback is harmless.

## Recovery and rollback

- A failed or interrupted apply keeps the saved values and any accepted disk change. Fix the cause
  and apply again; the next plan retries the same change. A pool replaced only part way is completed
  by that apply.
- To undo a change, apply the previous values as a new change. Reverting the application does not
  undo a template adoption or replacement.
- Do not roll the application back below this release on AWS once any of these settings has been
  applied or a disk change adopted the template. Earlier releases ignore the settings: their next
  compute plan would return the groups to the module defaults and, after a template adoption, remove
  the template and replace the pipeline group. If a rollback is unavoidable, review that release's
  compute plan before applying anything.
- GCP is unchanged: its settings have always been applied as saved.
