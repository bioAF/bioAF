### Infrastructure security

- The backend now runs Terraform 1.17.2 (built with Go 1.26.10) instead of 1.10.5 (Go 1.23.3). This clears the
  critical `golang.org/x/crypto` and gRPC findings and most other findings embedded in the old binary. Three
  advisories remain in this Terraform release (GO-2026-6859, GO-2026-6974, GO-2026-6975). They are shipped as a
  recorded, scoped exception (bioAF never runs the code paths they affect), not as fixed, and the pin stays interim
  until a 1.17.x release built with their fixes is inspected and adopted (follow-up due 2026-12-31).
- Before Terraform first uses a module's remote state, the backend saves a byte-for-byte backup of that state
  in the installation's own state bucket, under `terraform-upgrades/`, with a verified receipt. If the backup
  cannot be made or verified, if the state cannot be read, or if state that existed is missing, the operation
  stops before Terraform runs and says what to fix. See `docs/operations/terraform-version-upgrades.md`.
- Rolling the application back keeps the current Terraform state; the backups are for controlled, manual recovery
  only and are never restored automatically. This was checked on GCP: Terraform 1.10.5 read, planned and applied
  on state written by 1.17.2 for the storage and compute modules.
- An apply now refuses to run if the module's state changed after its plan was reviewed, or if the backend's
  Terraform binary changed since then. Plans reviewed before this release are refused as well. Plan again in
  each case.
- Every apply now runs a saved plan file made from the reviewed state, and refuses it if it would make any
  change the review did not show. Terraform then refuses that file if another writer changes the state
  before the apply starts. Destroy also runs a saved plan file checked against the backed-up state.
- Every Terraform module ships a provider lock file (google 5.45.2, aws 5.100.0, tls 4.4.2), so each run uses
  the reviewed provider releases instead of whatever is newest.
- Work-node image builds use Packer 1.16.3 and pin the googlecompute (1.2.9) and amazon (1.8.4) plugins
  exactly. The GCP build step is digest-pinned, and both clouds check the installed plugin's hash before
  building.
- The image build checks the packaged Terraform against its recorded evidence (file hash, Go release and every
  linked module), and the weekly dependency review now reports newer Terraform, Packer and plugin releases.

### Fixes

- Stopping a Work Node works again on installations running the non-root backend: the service identity now has a
  user name, which the SSH connection used to save the node's work requires. Before, Stop kept the node and
  reported an unknown state.
