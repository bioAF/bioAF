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
- **New Environment images carry their Organization and Environment IDs in their names and the build
  attempt in their tags**, for example `bioaf-images/org3-env12-qa-env:v1.2-<attempt ID>` on GCP and
  `bioaf-env-org3-env12-qa-env:v1.2-<attempt ID>` on AWS. No two builds share an image: not two
  Environments with the same name, not concurrent or retried builds, and not an older Environment
  whose own name happens to look like a new one (`org3-env12-qa-env`, whose images are tagged
  `v<version>.<build>` only). A very long Environment name is shortened in the image name so the
  registry path stays within Docker's 255-character limit; the IDs keep it unique. Versions built earlier keep the image URI recorded when they were
  built, and launches and reproductions use that recorded URI.
- **Each build reads its own source archive**, uploaded to
  `builds/environments/<org>/<environment>/<version>/v<version>.<build>/<attempt>/source.tar.gz` in the
  working bucket. Archives are kept (they are small); a build already queued at upgrade time still
  reads its old `builds/<name>/v<version>/source.tar.gz`. Delete old archives only for builds that
  have finished.
- **EKS Jobs never receive a Google key**, and the pipeline compute adapter no longer reads or
  decrypts a stored one on EKS. On an EKS cluster the Job is bound only to the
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
| `Build failed to start` | Submission, or recording it | The build may or may not be running: the provider can accept it and its reply be lost, or bioAF's own save can fail afterwards. See [an uncertain build submission](#an-uncertain-build-submission). |
| Run failed, `submission_failed` | Job submission | On EKS check the log for `PipelineRunnerIdentityError`: the `pipeline_runner_role_arn` deployment output is missing, or the `bioaf-pipeline-runner` service account's `eks.amazonaws.com/role-arn` annotation could not be corrected. Re-run the compute deployment, or let the backend patch service accounts in `bioaf-pipelines`. Check for a Job labeled with the run before launching again. |
| Pod `Init:Error` on `stage-inputs` | Input copy | The command never started. Check that the runner identity can read the input File. |
| `aws: not found` or `gcloud: not found` in the pod log | Old image | Rebuild the Environment Version (above). |
| `pipeline outputs could not be copied` | Output save | Check that the runner identity can write the results bucket. Files saved before the failure stay in the run's location and are registered; the rest are lost when the pod is removed (one hour after the Job finishes), so capture the pod's `/outputs` first if you need them. |

Cancelling a run stops its pod: Kubernetes sends TERM to the Job's main process, which passes it
to every process of the pipeline command (its own process group), waits for their shutdown handling,
then saves `/outputs`. In a script of several steps the running step finishes its shutdown and the
later steps do not start; the run's status is that step's (for a pipeline, its last member's). A
program that does not exit within the pod's grace period, or that is killed (out of memory, node
loss), cannot be relied on to save. The program runs as a background job of the wrapper shell, so
its standard input is empty and SIGINT is ignored for it (Kubernetes sends TERM, not INT).

## An uncertain build submission

`Build failed to start` means bioAF could not confirm the build. Nothing about it is recorded: the
version keeps the status it had before the request (**draft** for a first build; **failed**, with the
earlier build's ID, for a retry) and can be built again. Before the submission the backend logs
`Submitting image build for environment version <id> from <archive> to <image>`:

1. Find that line for the version in the backend log.
2. Look for a build of that archive in the provider's history (Cloud Build: builds whose source is
   that object; CodeBuild: builds of the image-build project whose `CONTEXT_URI` is that URI).
3. Retrying with **Build** is safe for the images either way: every attempt has its own archive
   and image tag (`v<version>.<build>-<attempt ID>`), so a build that did run can never be taken for
   the retry's or overwrite it. It only costs a second build; cancel the orphaned one in the
   provider if it is still running. Its image is never recorded on a version.

Two requests to build the same version are admitted one at a time: a second request while the first
is starting or building is refused at once. A version found building with no recorded build ID (from
before this release) is marked failed by the poller so it can be built again. The build poller applies a provider result only while the version still records
that build, so a late result for an earlier attempt changes nothing.

## Rolling back

Select an earlier Environment Version that was verified to work in the Custom Pipeline's version
settings; its recorded image is unchanged. On AWS, only versions built after this release can save
outputs. Rolling the application back does not change images, versions or stored outputs; new
builds would then go back to name-only image tags.

## Verifying an image locally

`BIOAF_PIPELINE_IMAGE_TESTS=1 pytest backend/tests/test_pipeline_environment_image.py` builds the GCS
and S3 pipeline images for linux/amd64 and runs the real Job wrapper against local storage stand-ins
(moto for S3, fake-gcs-server for GCS). It needs Docker and takes a few minutes on first run.
