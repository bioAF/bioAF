# Pipeline Environments and Custom Pipeline outputs (GCP and AWS installations)

A Custom Pipeline Job runs its command in the Environment Version's image and, when the command
ends, saves `/outputs` to the run's output location with the installation's storage CLI. The same
rules hold on GCP and AWS:

- **The image carries the storage CLI.** A conda pipeline Environment image installs the Google
  Cloud CLI on GCS installations and the AWS CLI on S3 installations, outside the user's conda
  environment. The input files are copied in by a separate stage-inputs container (the pinned
  `google/cloud-sdk` or `amazon/aws-cli` image), before the command starts.
- **The save always runs.** The command runs in a subshell under an EXIT trap, so an entrypoint that
  uses `exec`, or sets its own EXIT trap, can no longer skip the save.
- **A run is not complete without its outputs.** A command that succeeded but whose outputs were not
  all saved fails the run with `bioAF: pipeline outputs could not be copied to <location>`. A command
  that failed keeps its own exit status; whatever was saved before is kept and registered.
- **Symlinks in `/outputs` are skipped on both clouds** (`gcloud storage rsync` always did; the AWS
  copy now passes `--no-follow-symlinks`). Copy a file into `/outputs` rather than linking it.

## What changes on upgrade

- **Images built before this release are unchanged.** On an AWS installation a pipeline Environment
  Version built before it has only the Google CLI: every save fails (`aws: not found`) and every run
  fails. Rebuild the version (Pipeline Templates, **Rebuild**), then select the rebuilt version in
  each Custom Pipeline that uses it. Nothing is rebuilt automatically. GCP images are built from the
  same Dockerfile as before.
- **New Environment images carry their Organization and Environment IDs in their names**, for example
  `bioaf-images/org3-env12-qa-env:v1.2` on GCP and `bioaf-env-org3-env12-qa-env:v1.2` on AWS. Two
  Environments that share a name (in different Organizations, or `QA Env` and `qa_env` in one) can
  no longer build to the same image. Versions built earlier keep the image URI recorded when they
  were built, and launches and reproductions use that recorded URI.
- **Each build reads its own source archive**, uploaded to
  `builds/environments/<org>/<environment>/<version>/v<version>.<build>/<attempt>/source.tar.gz` in the
  working bucket. Archives are kept (they are small); a build already queued at upgrade time still
  reads its old `builds/<name>/v<version>/source.tar.gz`. Delete old archives only for builds that
  have finished.
- **EKS Jobs never receive a Google key.** On an EKS cluster the Job is bound only to the
  `pipeline_runner_role_arn` IRSA role. A `bioaf-gcs-sa-key` Secret left in the `bioaf-pipelines`
  namespace by an earlier configuration is no longer read or mounted, and bioAF does not delete it.
  Remove it when convenient: `kubectl -n bioaf-pipelines delete secret bioaf-gcs-sa-key`.
- **A build that fails to start shows a plain message** naming the Environment Version; the cloud
  provider's error is in the backend log (`Build trigger failed for env=... version=...`).

No new permissions, Terraform changes or schema migrations are needed.

## When a run fails

| What you see | Where it failed | What to do |
| --- | --- | --- |
| Build status **failed** | Image build (Cloud Build or CodeBuild) | Open the build logs from the version. A missing or failing `aws --version` step means the pinned AWS CLI could not run on the base; report it. |
| `Build failed to start` | Before the build was submitted | Read the backend log line for that Environment Version (registry, builder or working bucket access). |
| Run failed, `submission_failed` | Job submission | On EKS check the log for `PipelineRunnerIdentityError`: the `pipeline_runner_role_arn` deployment output is missing, or the `bioaf-pipeline-runner` service account's `eks.amazonaws.com/role-arn` annotation could not be corrected. Re-run the compute deployment, or let the backend patch service accounts in `bioaf-pipelines`. Check for a Job labeled with the run before launching again. |
| Pod `Init:Error` on `stage-inputs` | Input copy | The command never started. Check that the runner identity can read the input File. |
| `aws: not found` or `gcloud: not found` in the pod log | Old image | Rebuild the Environment Version (above). |
| `pipeline outputs could not be copied` | Output save | Check that the runner identity can write the results bucket. Files saved before the failure stay in the run's location and are registered; the rest are lost when the pod is removed (one hour after the Job finishes), so capture the pod's `/outputs` first if you need them. |

A command that is cancelled or killed (out of memory, node loss) cannot be relied on to save: the
EXIT trap does not run on a forced kill.

## Rolling back

Select an earlier Environment Version that was verified to work in the Custom Pipeline's version
settings; its recorded image is unchanged. On AWS, only versions built after this release can save
outputs. Rolling the application back does not change images, versions or stored outputs; new
builds would then go back to name-only image tags.

## Verifying an image locally

`BIOAF_PIPELINE_IMAGE_TESTS=1 pytest backend/tests/test_pipeline_environment_image.py` builds the GCS
and S3 pipeline images for linux/amd64 and runs the real Job wrapper against local storage stand-ins
(moto for S3, fake-gcs-server for GCS). It needs Docker and takes a few minutes on first run.
