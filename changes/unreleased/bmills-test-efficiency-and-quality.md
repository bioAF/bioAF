### Internal

- 187 more backend test files now run on the shared migration-built schemas (reset or rolled back after each test) instead of building a fresh schema per test. They were checked in parallel, shuffled, serial and two concurrent runs. Every database test file must now have a recorded route decision.
- The upgrade tests no longer spend about 90 seconds per case working out each release's migration head from Git. That lookup now runs once per migration tree and once per test process. Schema-upgrade cases are cloned from one prior-release template database per worker.
- Weak tests were replaced with stronger ones, and every removal was checked against a planted fault:
  - Migration seed tests read the migrated database instead of inserting the seeds themselves.
  - Google Sheets errors are classified directly, then checked once per route.
  - Paging is proven on populated, ordered results.
  - Failed-read handling is proven on mounted pages instead of by source regexes.
  - The primary/danger button ratchet is enforced per file by a lint rule.
  - Finished refactor checkpoints were retired.
- Repeated tooling work runs once per process: the repository test inventory, the BAL layering scans, the typed-module mypy probes (one run per module) and the OpenAPI export cases.
- Local runs no longer hang a worker, or open a macOS crash dialog, when a workstation's disk is below the backup and restore free-space floor.
