# Foundation bucket public-access prevention (existing GCP installations)

Fresh installations get public-access prevention on every bioAF bucket from Terraform. Existing
installations get it on all nine buckets through the normal update, with no commands to run:

- **The seven application buckets** change in place through **Infrastructure > Components >
  Check for Infrastructure Updates**.
- **The two foundation buckets** (Terraform state and persistent backups) are handled by the
  backend itself, from a background job that starts about 30 seconds after the backend does.
  Bootstrap created them with temporary local state, so Terraform has no record of them, and
  bioAF refuses a foundation plan that would create them again.

## What the background job does

The job (`foundation-bucket-guard`) runs 30 seconds after start and then every hour. It is not
part of startup, so a slow or unavailable Cloud Storage API never delays the backend. On a GCP
installation that has been initialized, each pass reads the two bucket names recorded at
bootstrap (`terraform_state_bucket`, `backups_bucket_name`) and, for each:

1. refuses the name unless it starts with `bioaf-` (the app service account's storage grant is
   limited to those buckets);
2. works out this installation's project number without asking the bucket:
   - from the VM's metadata server, used only if the VM's project id is the recorded
     `gcp_project_id`;
   - from the owner recorded for the application buckets.

   If neither is known, or the two disagree, it refuses both buckets and changes nothing;
3. reads the bucket and refuses it, changing nothing, unless its owning project number matches.
   Cloud Storage finds a bucket by name alone, whatever project asks, so this check is what stops
   the job from changing another project's bucket;
4. if public-access prevention is already `enforced`, changes nothing;
5. otherwise sets only `public_access_prevention` to `enforced`, on the condition that the bucket
   has not changed since it was read (metageneration match);
6. reads the bucket back and reports success only if the setting is `enforced`.

Every Cloud Storage request has a 10-second timeout and a 20-second retry budget, and the metadata
read has a 2-second timeout. The job changes no other setting, imports no state, and does not rerun
bootstrap. One bucket's failure does not stop the other. Nothing happens on AWS, before
initialization, or in simulated mode.

Each outcome is logged by the backend (logger `bioaf.services.foundation_bucket_guard`):

- `Foundation bucket NAME public-access prevention: enforced` (or `already_enforced`), once per
  backend start;
- `Public-access prevention not enforced on foundation bucket NAME: ...` with the reason (a
  failure, or a refusal such as another project's bucket), on every pass until it succeeds.

## Checking it

Look for the log lines above within a minute of the update. A warning that repeats every hour
means the hardening is still pending; its reason says why. Enforcement is a tightening only:
bioAF never grants `allUsers` or `allAuthenticatedUsers`, signed uploads and downloads keep
working, Terraform state reads and locking are unaffected, and backups keep writing to the backups
bucket.
