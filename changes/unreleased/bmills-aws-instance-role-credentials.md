### AWS installations

- AWS installations stay on AWS on every restart, even when instance metadata is unavailable. The backend now reads
  the stored cloud before anything talks to a cloud service; previously the direct log sink could pick Google Cloud
  on an AWS installation.
- The backend authenticates as the EC2 instance profile through refreshing credentials, so each credential rotation
  is picked up without a restart. It uses IMDSv2 only, and getting credentials is time-limited.
- AWS credential validation now reports a fixed cause and next step (credentials unavailable, rejected or expired,
  permission denied, timed out, unreachable) instead of the raw AWS error text, and no longer blocks the server
  while it waits for AWS.
- Google Sheets import, Cloud Build, GKE, BigQuery billing and Google Cloud validation always use Google
  credentials. On an AWS installation, Google Sheets now answers exactly as it does on Google Cloud.
- `./bioaf setup --prefill` records the installation's cloud, AWS account and region in `docker/.env` before the
  first startup. These settings are optional, and existing installations need no change. See
  [Cloud identity and credentials](docs/operations/cloud-identity-and-credentials.md).
