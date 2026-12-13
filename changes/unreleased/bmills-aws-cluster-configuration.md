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
