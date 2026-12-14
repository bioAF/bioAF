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
