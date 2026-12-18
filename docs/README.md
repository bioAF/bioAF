# bioAF Documentation

bioAF combines research records, analysis tools and cloud infrastructure management. GCP is the reference
deployment; AWS implementations cover several workload paths but full platform parity is incomplete.
See [architecture and support status](architecture.md) before choosing a deployment.

## Start Here

- [Quick Start](../README.md#quick-start): installation entry points.
- [Deployment Guide](deployment-guide.md): install, update, recover and remove an installation.
- [Configuration](configuration.md): settings sources, compute mode, logging and operational limits.
- [Life After bioAF](life-after-bioaf.md): preserve data and infrastructure records before teardown.
- [Installation Metrics](installation-metrics.md): the optional, opt-in reports an installation can share,
  and how to change or withdraw that choice.

## Operator Procedures

- [Foundation Bucket Guards](operations/foundation-bucket-guards.md): how an existing GCP
  installation's Terraform-state and backup buckets get public-access prevention on update.
- [EKS API Endpoint and Control-Plane Logs](operations/eks-endpoint-and-logs.md): endpoint modes,
  the reviewed cutover and its recovery, and log retention and readers on AWS installations.
- [Cluster Configuration](operations/cluster-configuration.md): pool machines, node limits, Spot and node
  disks on each cloud, what an AWS upgrade does with earlier saved values, the AWS pipeline disk migration
  and rollback limits.
- [AWS Permissions Reconciliation](operations/aws-permissions-reconcile.md): move an existing AWS
  installation to installation-scoped app permissions and the role boundary.
- [Terraform Version Upgrades](operations/terraform-version-upgrades.md): the automatic raw-state
  backups taken before a new Terraform binary uses a module's state, blocked operations, and rollback
  and restoration rules.
- [Cloud Identity and Credentials](operations/cloud-identity-and-credentials.md): how an installation knows its
  cloud, how the backend authenticates on Google Cloud and AWS, validation messages, upgrade and rollback.
- [Terraform State Lock Recovery](operations/terraform-lock-recovery.md): how bioAF holds and releases
  each module's Terraform state lock, what each recovery outcome means, and how to release a lock bioAF
  did not take.
- [Ubuntu Host Maintenance and Upgrades](operations/ubuntu-host-upgrades.md): automatic security
  updates, browser-started maintenance and in-place LTS upgrades with protected recovery points, and
  Restore.
- [Pipeline Run Diagnostics](operations/pipeline-diagnostics.md): where a run's logs, report and
  progress are kept after its pod is gone on GCP and AWS, the System Logs source order, when the log is
  saved, missing versus denied artifacts, access, and upgrade and rollback.
- [Notebook Sessions](operations/notebook-sessions.md): how a session's home, outputs and scripts are
  saved, the restore record and `home-unverified` recovery, owed saves, headless runs, upgrade and rollback.
- [cellxgene Viewers](operations/cellxgene-viewers.md): the viewer lifecycle and its private records,
  File deletion, operator inventory and removal, what a compute teardown removes first, upgrade and rollback.
- [Pipeline Environments and Custom Pipeline Outputs](operations/pipeline-environments.md): the storage CLI in
  pipeline images, how outputs are saved, rebuilding older AWS versions, image names, failures and rollback.
- [SSH Key Exchange](operations/ssh-key-exchange.md): what each SSH path negotiates, Ubuntu 26.04 Work Node
  images, and checking the backend's own SSH to a Work Node.
- [Transport Acceptance](operations/crypto-acceptance.md): what bioAF's post-quantum transport protects, the
  checks every release runs, and the targeted S1-S7 acceptance procedure.
- [Cryptography Inventory](operations/crypto-inventory.md): every connection and key with its coverage state,
  owner and next action; [diagnostics](operations/crypto-diagnostics.md) and
  [follow-on work](operations/crypto-followups.md).

## Role Guides

Built-in roles are starting points. Actual actions depend on effective permissions and enabled components.

- [Bench Scientist Guide](user-guide-bench.md)
- [Computational Biologist Guide](user-guide-compbio.md)
- [Admin Guide](user-guide-admin.md)

## Workflow Guides

| Guide | Covers |
| --- | --- |
| [Compute Stack Setup](guides/compute-stack-setup.md) | Kubernetes, cloud status, Work Nodes and simulation |
| [SSH and Exec Access](guides/ssh-access.md) | Generated connection commands, prerequisites and audit limits |
| [Custom Pipelines](guides/custom-pipelines.md) | Code, variables, environments and output contracts |
| [Custom QC Configuration](guides/custom-qc-config.md) | Metrics and dashboard sections |
| [Automated Pipelines](guides/automated-pipelines.md) | Experiment auto-run configuration and current ingest limitations |
| [Cross-Experiment Projects](guides/cross-experiment-projects.md) | Membership, scope and provenance |
| [Reference Data](guides/reference-data.md) | Upload, URL import, versions and deprecation |
| [Naming Profiles](guides/naming-profiles.md) | Parse-only filename rules |
| [Analysis Snapshots](guides/analysis-snapshots.md) | Python and R SDK examples |
| [Data Exports](guides/data-exports.md) | File archives, size limits and signed links |
| [GEO Export](guides/geo-export.md) | Metadata packages and SuperSeries |
| [Literature and AI Workflows](guides/literature-and-ai.md) | Search, reviews, provider settings and assistant approval |
| [Paper Validation](guides/paper-validation.md) | Beta reproduction studies and evidence limits |

## Architecture and Development

- [Current architecture](architecture.md), with the [SVG diagram](../assets/bioAF_Architecture.svg).
- [Development Guide](development.md): reproducible setup, tests and shared implementation contracts.
- [Contributing](../CONTRIBUTING.md) and [AI Guides](../ai_guides/README.md).
- [Architecture Decision Records](../decisions/README.md): historical decisions and their recorded statuses.
- [Backend dependencies](../backend/DEPENDENCIES.md), [frontend dependencies](../frontend/DEPENDENCIES.md),
  and [internal API contracts](../backend/contracts/README.md).

## API Reference

The public Integration API uses service accounts and scoped API keys under `/api/v1/integrations`.

- [Overview](api/README.md)
- [Authentication and Authorization](api/auth.md)
- [Conventions](api/conventions.md)
- [Projects](api/projects.md), [Experiments](api/experiments.md), [Samples](api/samples.md), [Files](api/files.md)
- [Webhooks](api/webhooks.md)

Its authoritative schema is `/api/v1/integrations/openapi.json`, and its Swagger UI is
`/api/v1/integrations/docs`. The internal application API has a separate committed OpenAPI artifact.
Internal `/docs` and `/openapi.json` are available only with `BIOAF_ENVIRONMENT=development`.
Internal experiment pagination uses `page`/`page_size`; Integration API pagination uses cursors.
