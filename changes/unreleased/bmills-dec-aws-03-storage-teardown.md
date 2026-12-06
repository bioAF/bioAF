### Infrastructure

- **Destroy Storage checks that each bucket is still this installation's before deleting from it.** Bucket
  names are global, so a bucket can be deleted and its name reused, by another AWS account or within the
  same one, while bioAF is emptying it. Each S3 listing and deletion names this installation's AWS
  account, so a bucket another account has taken over is refused. Objects and delete markers written
  before versioning was turned on are deleted last, one at a time, each right after bioAF rechecks the
  bucket and confirms the entry is still what it listed; anything else is kept and the destroy stops.
  S3 cannot tie a deletion to one bucket within the same account, so an administrator of this AWS account
  who deletes and recreates a bioAF bucket at that moment could still lose an entry at the same key. Do not
  replace bioAF's buckets while Destroy Storage runs.
- **Destroy Storage on Google Cloud says how long deleted data stays recoverable.** Google Cloud keeps
  deleted objects recoverable (and billed) under each bucket's soft-delete policy, 7 days unless changed.
  The completion message now gives the period that applied to that run's deletions and notes that data
  deleted earlier can stay recoverable longer. If bioAF cannot read the policy, it says so.
- **A rerun of Destroy Storage reports every deletion it confirmed**, including those made before an
  interruption, and says a bucket that is already gone "was already removed" instead of claiming it was
  removed outside bioAF.
- **A running Reference Dataset URL import that holds Destroy Storage is listed as "Importing reference
  data"**, with bioAF's other background work, instead of as a user upload.
- **AWS:** the activity feed says storage was deployed or destroyed as "S3 buckets" instead of "GCS
  buckets, Pub/Sub".
- **AWS: a fresh installation's first deployment no longer fails at the image build step.** AWS can
  briefly refuse to use the image build role Terraform just created; the deployment now waits and tries
  that step again (up to four times) instead of failing.
- **AWS: the notebook image builds again.** The R package installs in the JupyterHub image failed on AWS
  CodeBuild ("Cannot mkdir: Function not implemented") because the base image's tar needs a newer kernel
  than CodeBuild runs; R now unpacks packages itself.
- Destroy Storage limits how long one storage request can take: at most three attempts of about 40
  seconds each for an S3 listing or deletion batch (previously up to about ten minutes), and about 90
  seconds for a Google Cloud listing page. Uploads are not affected.

### Removed

- **NFS storage and the SLURM compute option are removed.** Neither was available in setup or ever
  provisioned by bioAF. Setup and Infrastructure > Components no longer show the "SLURM + NFS" card, the
  `BIOAF_NFS_PRODUCER_UIDS` setting is gone, the compute deploy API accepts only `kubernetes`, and
  pipeline runs no longer carry a `slurm_job_id` field. An
  installation whose configuration was hand-edited to use NFS storage or the SLURM stack now refuses to
  start instead of running on an unsupported backend. `BIOAF_COMPUTE_MODE` no longer accepts the legacy
  `slurm` value; a host that sets it must change it to `kubernetes`.
