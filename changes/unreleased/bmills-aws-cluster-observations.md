### Infrastructure

- On AWS, the Configure form's quota check now reads the account's applied
  Service Quotas limits, their current usage and what the pipeline node group
  already holds, so it reports the same verdicts as on GCP, including refusing a
  pool that could not build a single node. Existing AWS installations keep the
  "not verified" result until an operator reconciles the app policy
  (`./install-aws.sh --reconcile-permissions`), which adds two read-only
  permissions.
- On AWS, a denied cluster read is reported on the Cluster Status card as a
  permission problem, as on GCP, and the cost estimate keeps today's compute
  figures instead of reading unavailable AWS prices as zero.
