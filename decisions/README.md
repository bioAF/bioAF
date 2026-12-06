# Architecture Decision Records

This index preserves each decision's recorded status. Accepted or proposed historical text is not a
guarantee that every described workflow is implemented today. Read [Current Architecture](../docs/architecture.md)
and the [documentation hub](../docs/README.md) for current behavior and support limits.

| ADR | Title | Status | Date |
| ----- | ------- | -------- | ------ |
| [ADR-001](ADR-001-gcp-only.md) | GCP as Sole Supported Cloud Provider | Accepted | 2026-03-05 |
| [ADR-002](ADR-002-mandatory-optional-split.md) | Mandatory Foundation with Optional Components | Accepted | 2026-03-05 |
| [ADR-003](ADR-003-email-based-auth.md) | Email-Based Authentication as Primary Auth Method | Accepted | 2026-03-05 |
| [ADR-004](ADR-004-tiered-backup-strategy.md) | Tiered Backup Strategy with Mandatory Database Backups | Accepted; partially superseded by [ADR-072](ADR-072-safe-database-upgrades-recoverable-restores.md) | 2026-03-05 |
| [ADR-005](ADR-005-github-based-upgrades.md) | GitHub-Based Versioning and Upgrade System | Accepted; partially superseded by [ADR-072](ADR-072-safe-database-upgrades-recoverable-restores.md) | 2026-03-05 |
| [ADR-006](ADR-006-experiment-tracking-as-foundation.md) | Experiment Tracking as Architectural Foundation | Accepted | 2026-03-05 |
| [ADR-007](ADR-007-ui-driven-terraform.md) | UI-Driven Terraform Execution for Infrastructure Management | Accepted; implementation superseded by [ADR-066](ADR-066-terraform-single-execution-owner.md) | 2026-03-05 |
| [ADR-008](ADR-008-secret-manager.md) | Google Secret Manager for All Secrets | Accepted | 2026-03-05 |
| [ADR-009](ADR-009-immutable-audit-log.md) | Immutable Audit Log via Database-Level Enforcement | Accepted | 2026-03-05 |
| [ADR-010](ADR-010-notification-system.md) | Built-in Notification System with Email and Slack Connectors | Accepted | 2026-03-05 |
| [ADR-011](ADR-011-scrna-seq-initial-scope.md) | Single-Cell RNA-seq as Initial Workflow Scope | Accepted | 2026-03-05 |
| [ADR-012](ADR-012-data-portability.md) | Customer Owns All Data and Infrastructure State | Accepted | 2026-03-05 |
| [ADR-013](ADR-013-minseqe-compliant-metadata.md) | MINSEQE-Compliant Structured Metadata Schema | Accepted | 2026-03-06 |
| [ADR-014](ADR-014-geo-export-service.md) | GEO Export Service for Publication-Ready Data Submission | Accepted | 2026-03-06 |
| [ADR-015](ADR-015-analysis-snapshot-sdk.md) | Analysis Snapshot SDK for Iterative Analysis Provenance | Accepted | 2026-03-06 |
| [ADR-016](ADR-016-snapshot-comparison-ui.md) | Snapshot Comparison UI | Accepted | 2026-03-06 |
| [ADR-017](ADR-017-reference-data-management.md) | Managed Reference Data Layer | Accepted | 2026-03-06 |
| [ADR-018](ADR-018-cross-experiment-projects.md) | Cross-Experiment Analysis Projects | Accepted | 2026-03-06 |
| [ADR-019](ADR-019-pipeline-review-handoff.md) | Pipeline Run Review and Data Handoff Protocol | Accepted | 2026-03-06 |
| [ADR-020](ADR-020-bioaf-adapter-layer.md) | BioAF Adapter Layer (BAL) | Superseded by ADR-065 | 2026-03-10 |
| [ADR-021](ADR-021-kubernetes-compute-backend.md) | Kubernetes as Recommended Compute Backend | Accepted; control-plane assumption superseded by [ADR-071](ADR-071-single-serving-process-owned-background-work.md) | 2026-03-10 |
| [ADR-022](ADR-022-gcs-storage-backend.md) | GCS as Recommended Storage Backend | Accepted | 2026-03-10 |
| [ADR-023](ADR-023-cro-naming-profiles.md) | Configurable CRO Naming Profiles | Superseded by ADR-058 | 2026-03-10 |
| [ADR-024](ADR-024-gcs-auto-ingest.md) | GCS Event-Driven Auto-Ingest | Accepted | 2026-03-10 |
| [ADR-025](ADR-025-automated-pipeline-triggering.md) | Automated Pipeline Triggering | Accepted | 2026-03-10 |
| [ADR-026](ADR-026-ssh-access.md) | SSH Access to Running Containers | Accepted | 2026-03-10 |
| [ADR-027](ADR-027-navigation-restructure.md) | Navigation Restructure | Accepted | 2026-03-10 |
| [ADR-028](ADR-028-bigquery-billing-export.md) | BigQuery Billing Export for Accurate Cost Data | Accepted | 2026-03-17 |
| [ADR-029](ADR-029-signed-url-direct-upload.md) | Signed URL Direct Upload for File Ingestion | Accepted | 2026-03-15 |
| [ADR-030](ADR-030-session-credentials-pam-auth.md) | Per-User Session Credentials with PAM Authentication | Accepted | 2026-03-22 |
| [ADR-031](ADR-031-notebook-image-build-pipeline.md) | Cloud Build Pipeline for Notebook Container Images | Accepted | 2026-03-22 |
| [ADR-032](ADR-032-custom-rbac.md) | Custom RBAC with Permission-Based Access Control | Accepted | 2026-03-22 |
| [ADR-033](ADR-033-versioned-compute-environments.md) | Versioned Compute Environments | Accepted | 2026-03-22 |
| [ADR-034](ADR-034-custom-work-nodes.md) | Custom Ephemeral Work Nodes | Accepted | 2026-03-22 |
| [ADR-035](ADR-035-bioaf-cli.md) | bioaf CLI for In-Session Provenance and Heartbeat | Accepted | 2026-03-22 |
| [ADR-036](ADR-036-data-export-download.md) | Data Export and Download System | Superseded by [ADR-074](ADR-074-bounded-data-export-architecture.md) | 2026-03-24 |
| [ADR-037](ADR-037-provenance-reporting.md) | Provenance Reporting System | Accepted | 2026-03-24 |
| [ADR-038](ADR-038-pipeline-io-lineage-junction.md) | Pipeline Input File Lineage as a Junction Table | Accepted | 2026-03-25 |
| [ADR-039](ADR-039-notebook-output-provenance.md) | Notebook Output Provenance | Accepted | 2026-03-25 |
| [ADR-040](ADR-040-notebook-file-lifecycle.md) | Notebook Session File Lifecycle | Accepted | 2026-04-04 |
| [ADR-041](ADR-041-environment-build-versioning.md) | Environment Build Versioning | Accepted | 2026-04-04 |
| [ADR-042](ADR-042-spot-preemption-retry-strategy.md) | Spot Preemption-Aware Retry Strategy for Pipeline Execution | Accepted | 2026-04-14 |
| [ADR-043](ADR-043-work-nodes-gce-migration.md) | Work Nodes Migration from GKE to GCE VMs | Accepted | 2026-04-19 |
| [ADR-044](ADR-044-custom-pipelines.md) | Custom Pipelines | Accepted | 2026-04-26 |
| [ADR-045](ADR-045-pipeline-environments.md) | Pipeline Environments | Accepted | 2026-04-26 |
| [ADR-046](ADR-046-pipeline-version-cascade.md) | Pipeline Version Cascade via Event Bus | Accepted | 2026-04-26 |
| [ADR-047](ADR-047-data-at-rest-encryption.md) | Data-at-Rest Encryption via App-Level Fernet | Accepted | 2026-05-12 |
| [ADR-048](ADR-048-public-integration-api-surface.md) | Public Integration API Surface | Accepted | 2026-05-13 |
| [ADR-049](ADR-049-service-accounts-and-api-keys.md) | Service Accounts and API Key Authentication | Accepted | 2026-05-13 |
| [ADR-050](ADR-050-external-ids-and-idempotent-writes.md) | External IDs and Idempotent Writes | Accepted | 2026-05-13 |
| [ADR-051](ADR-051-outbound-webhook-delivery.md) | Outbound Webhook Delivery | Accepted | 2026-05-13 |
| [ADR-052](ADR-052-llm-integration-trust-boundary.md) | LLM Integration Trust Boundary and Advisory Output Model | Accepted | 2026-05-15 |
| [ADR-053](ADR-053-llm-provider-abstraction.md) | LLM Provider Abstraction and Single-Active Configuration | Accepted | 2026-05-15 |
| [ADR-054](ADR-054-gemma-per-request-inference.md) | Self-hosted Gemma 4 as a Per-Request GCE Inference Pipeline | Accepted | 2026-05-15 |
| [ADR-055](ADR-055-agent-review-advisory-entity.md) | Agent Review as an Advisory Entity | Accepted | 2026-05-15 |
| [ADR-056](ADR-056-literature-library-domain-model.md) | Literature Library Domain Model | Accepted | 2026-05-18 |
| [ADR-057](ADR-057-literature-as-input-to-agent-review.md) | Literature as Input to Agent Review | Accepted | 2026-05-18 |
| [ADR-058](ADR-058-naming-profile-parse-only.md) | Naming Profiles are Parse-Only with Template-Driven Vocabulary | Accepted | 2026-06-02 |
| [ADR-059](ADR-059-lab-knowledge-institutional-memory.md) | Lab Knowledge as Institutional Memory Layer | Proposed | 2026-06-05 |
| [ADR-060](ADR-060-lab-document-tag-organization.md) | Tag-Based Document Organization for Lab Knowledge | Proposed | 2026-06-05 |
| [ADR-061](ADR-061-lab-document-versioning.md) | Upload-New-Version Versioning Model for Lab Documents | Proposed | 2026-06-05 |
| [ADR-062](ADR-062-glossary-ai-population-human-review.md) | AI-Assisted Glossary Population with Mandatory Human Review | Proposed | 2026-06-05 |
| [ADR-063](ADR-063-sdr-status-machine.md) | Scientific Decision Records (SDR) Status Machine | Proposed | 2026-06-05 |
| [ADR-064](ADR-064-sdr-reassessment-triggers.md) | Date-Based SDR Re-Assessment Triggers | Proposed | 2026-06-05 |
| [ADR-065](ADR-065-bal-normalized-contract.md) | BAL Normalized Contract, Capabilities, and the Category/Backend Rule | Accepted | 2026-06-08 |
| [ADR-066](ADR-066-terraform-single-execution-owner.md) | TerraformExecutor is the single Terraform execution owner | Accepted | 2026-06-09 |
| [ADR-067](ADR-067-conversational-assistant.md) | Conversational Assistant (action-taking agent over a tool layer) | Proposed | 2026-06-24 |
| [ADR-068](ADR-068-literature-validation-reproduction-triage.md) | Literature Validation as a Reproduction-Triage Screen | Accepted | 2026-07-15 |
| [ADR-069](ADR-069-level3-finding-concordance.md) | Level-3 Finding Concordance for Literature Validation | Proposed | 2026-07-22 |
| [ADR-070](ADR-070-organization-ownership-authorization-boundary.md) | Organization Ownership as an Authorization Boundary | Proposed | 2026-11-14 |
| [ADR-071](ADR-071-single-serving-process-owned-background-work.md) | Single Serving Process with Owned Background Work | Proposed | 2026-11-14 |
| [ADR-072](ADR-072-safe-database-upgrades-recoverable-restores.md) | Safe Database Upgrades and Recoverable Restores | Proposed | 2026-11-14 |
| [ADR-073](ADR-073-run-owned-storage-parameters-as-data.md) | Run-Owned Storage and Pipeline Parameters as Data | Proposed | 2026-11-14 |
| [ADR-074](ADR-074-bounded-data-export-architecture.md) | Bounded Data-Export Architecture | Proposed | 2026-11-14 |
| [ADR-075](ADR-075-opt-in-installation-metrics.md) | Opt-in Installation Metrics | Proposed | 2026-11-15 |
| [ADR-076](ADR-076-remove-nfs-storage-and-slurm-stack.md) | Remove NFS Storage and the SLURM Compute Stack | Accepted | 2026-12-05 |

## Historical Status and Current Behavior

Recorded status is not a feature-availability flag. ADR-059 through ADR-064, ADR-067 and ADR-069 still
say Proposed in their source records even where related code exists; this index does not silently approve
those proposals. Current guides describe the inspected code and its limits.

ADR-001's GCP-only decision and ADR-008's all-Secret-Manager decision remain historical Accepted records.
They do not describe today's partial AWS implementations or host/encrypted-database secret storage.
ADR-007's UI-driven principle remains, while its execution implementation is superseded by ADR-066.
ADR-004 and ADR-005 stand except for the database backup, migration, rollback and versioning portions
named in ADR-072. ADR-021's Kubernetes compute decision stands; its control-plane-on-GKE assumption is
superseded by ADR-071.
Read [Current Architecture](../docs/architecture.md) and [Configuration](../docs/configuration.md) for the
current system. Changes to decision status require an explicit decision, not inference from feature code.

## How to Use This Directory

- **New decisions** should be added as `ADR-NNN-short-title.md` and registered in this index.
- **Superseded decisions** should have their status changed to "Superseded by ADR-NNN" rather than being deleted.
- **Proposed decisions** that haven't been accepted yet should use status "Proposed".

## Template

```markdown
# ADR-NNN: Title

**Status:** Proposed | Accepted | Superseded by ADR-NNN
**Date:** YYYY-MM-DD
**Deciders:** Names

## Context
What is the issue that we're seeing that is motivating this decision?

## Decision
What is the change that we're proposing and/or doing?

## Rationale
Why is this the best choice among the alternatives considered?

## Consequences
What becomes easier or more difficult to do because of this change?
```
