### Pipelines

- Custom Pipelines on AWS installations now save their outputs: conda pipeline Environment images
  carry the AWS CLI on S3 installations (the Google Cloud CLI on GCS, as before). Environment
  Versions built before this release on AWS must be rebuilt.
- A Custom Pipeline's outputs are saved even when its entrypoint uses `exec` or sets its own EXIT
  trap; before, such a run could report success with nothing saved.
- Symlinks in `/outputs` are skipped on AWS as they are on GCP.
- On EKS, pipeline Jobs run only as the configured IRSA runner role and never receive a Google
  service account key; a launch whose runner binding cannot be confirmed is refused.

### Environments

- New Environment images are named with their Organization and Environment IDs, so Environments
  with the same or similar names can no longer overwrite each other's images. Existing versions
  keep their image.
- Each build reads its own source archive, so concurrent builds, rebuilds and retries cannot pick
  up another build's definition.
- A build that fails to start shows a plain message; the cloud provider's error is in the server log.
