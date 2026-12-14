### Pipelines

- Custom Pipelines on AWS installations now save their outputs: conda pipeline Environment images
  carry the AWS CLI on S3 installations (the Google Cloud CLI on GCS, as before). Environment
  Versions built before this release on AWS must be rebuilt.
- A Custom Pipeline's outputs are saved even when its entrypoint uses `exec` or sets its own EXIT
  trap; before, such a run could report success with nothing saved.
- Symlinks in `/outputs` are skipped on AWS as they are on GCP.
- Cancelling a Custom Pipeline run lets the program's own shutdown handling run before outputs are saved.
- On EKS, pipeline Jobs run only as the configured IRSA runner role and never receive a Google
  service account key; a launch whose runner binding cannot be confirmed is refused.

### Environments

- New Environment images are named with their Organization and Environment IDs and tagged with
  their build attempt, so no build can overwrite another's image. Existing versions keep their image.
- Each build reads its own source archive, and a version builds one attempt at a time; a late result
  for an earlier attempt no longer marks a version ready.
- A build that fails to start shows a plain message; the cloud provider's error is in the server log.
- Deleting an Environment or Environment Version that pipelines or sessions still ran in (including
  deleted pipelines) is refused with a clear message instead of failing with a server error.
