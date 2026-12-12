# Cloud identity and credentials

How a bioAF installation knows which cloud it runs on, how the backend authenticates to that cloud, and what an
administrator checks when either goes wrong. Applies to Google Cloud and AWS installations.

## Which cloud the installation is

An installation runs on exactly one cloud. The backend decides it in this order:

1. **The stored `cloud_provider` setting** (in the database's `platform_config`). Once the database is available,
   this always wins.
2. **`BIOAF_CLOUD_PROVIDER`** in `docker/.env`, when no cloud is stored yet (first startup).
3. **Instance metadata** on first startup: the `bioaf_cloud_provider` attribute on Google Cloud, or detection of
   Google Compute Engine or EC2 (IMDSv2).
4. **Google Cloud**, when none of the above is known. Existing Google Cloud installations have no stored cloud and
   keep working this way.

Startup reads the stored cloud right after the database schema check and before anything that talks to a cloud
service. An AWS installation therefore stays AWS on every restart, even when instance metadata is unavailable and
`docker/.env` has no `BIOAF_CLOUD_PROVIDER`. The backend logs one line at startup:

```text
Installation cloud: aws (source=persisted)
```

`source` is `persisted` (stored setting), `bootstrap` (`BIOAF_CLOUD_PROVIDER`, nothing stored yet) or `default`
(nothing known; Google Cloud).

### Optional host settings

| `docker/.env` | Stored setting | When unset |
| --- | --- | --- |
| `BIOAF_CLOUD_PROVIDER` (`gcp` or `aws`) | `cloud_provider` | The stored cloud, else detection, else Google Cloud |
| `BIOAF_AWS_ACCOUNT_ID` (12 digits) | `aws_account_id` | Existing account detection and validation |
| `BIOAF_AWS_REGION` (for example `us-east-1`) | `aws_region` | Each feature's existing region handling |
| `GCP_PROJECT_ID` (as before) | `gcp_project_id` | Unchanged |

All of these are optional, and none is required for an upgrade. `./bioaf setup --prefill` writes the AWS
installer's `cloud_provider`, `aws_account_id` and `aws_region` into `docker/.env` before the backend first starts.
On first startup the backend stores any of these that are not stored yet, and never overwrites a stored value.
Afterwards, the stored settings are what the application uses. Changing `aws_account_id` or `aws_region` in AWS
settings works as before; the `docker/.env` values do not override it.

An invalid value (for example `BIOAF_CLOUD_PROVIDER=azure`) stops the backend with a configuration error that names
the setting and not the value. `./bioaf update` checks settings before restarting anything and reports the same
error.

### When the host setting and the stored cloud differ

If `docker/.env` says one cloud and the stored setting says another, the stored cloud is used and the backend
logs:

```text
BIOAF_CLOUD_PROVIDER=aws differs from the stored cloud_provider=gcp; using the stored value.
```

Correct or remove `BIOAF_CLOUD_PROVIDER` in `docker/.env` so they agree. Nothing is changed automatically.

Re-running `./bioaf setup --prefill` with a prefill still writes every value it holds into the stored settings,
`cloud_provider` included, exactly as before. Changing an installation's cloud this way is **not** a supported
migration: storage, clusters, Terraform state and credentials all belong to the original cloud. Moving clouds is a
new installation. The stored cloud is otherwise never changed by the application, and metadata discovery never
overwrites it.

## How the backend authenticates

### Google Cloud

Unchanged: the VM's attached service account through Application Default Credentials, impersonating the bootstrap
service account where configured, or a legacy stored service account key. Google Sheets, Cloud Build, GKE,
BigQuery billing and Google Cloud validation always use Google credentials, on either cloud. Google Sheets on an
AWS installation behaves as on Google Cloud: with no reader configured, it answers
`Google Sheets reader service account is not configured. Set it up in Settings > Integrations > GCP.`

### AWS

The backend's identity is the EC2 instance profile the installer attaches (`bioaf-app`), resolved by the AWS SDK's
standard credential chain. The backend uses no stored keys, assumes no roles, and accepts no role ARN or
credential endpoint from the API. `aws_app_role_arn` stays a reference for provisioning and diagnostics; it is not
checked against the live identity.

- **Rotation.** Instance profile credentials rotate on their own. The backend uses refreshable SDK credentials, so
  it picks up each rotation without a restart, and it never keeps key snapshots between operations.
- **IMDSv2 only.** The VM is launched with `HttpTokens=required`. The backend also refuses the SDK's IMDSv1
  fallback.
- **Limits.** Each instance-metadata request has a 2-second timeout and one attempt, and getting credentials has an
  8-second limit overall. AWS credential validation has a 2-second connect timeout, a 5-second read timeout, at
  most 2 attempts, and finishes within 20 seconds.
- **Work past a limit.** A limit stops the backend waiting, but the credential lookup itself runs to completion
  as tracked background work. While one is still running, another request for the same region (or the same
  account and region, for validation) waits on it rather than starting a second. At shutdown, any lookup that has
  not finished is listed in the shutdown log.
- **SDK logs.** Warnings from the AWS SDK (botocore, boto3, s3transfer, urllib3) are written as `bioaf.sdk` lines
  naming the SDK logger, code location and error type only. A failed credential refresh no longer prints the
  provider's error text or a traceback.
- **Terraform.** The backend gives Terraform its region (`AWS_REGION`, `AWS_DEFAULT_REGION`) and nothing else.
  Terraform resolves the same instance profile itself and keeps refreshing it for as long as it runs. Terraform's
  environment is an allowlist, so stray `AWS_*` keys or profiles in the backend's environment never reach it.
- **Other AWS identities are unchanged.** Pods use their IRSA service accounts, CodeBuild uses its own service
  role, S3 signed downloads use the exact credentials that sign them (refusing links that would outlive a
  rotation), and EKS tokens are minted per cluster.

Instance metadata probes (cloud detection and the Google Cloud attribute reads) go only to the fixed metadata
endpoint. They ignore any proxy, follow no redirects, read at most 4 KiB, and require Google Cloud's
`Metadata-Flavor: Google` header or a valid EC2 token before trusting an answer. Detection as a whole finishes
within 8 seconds.

## When AWS validation fails

On the **AWS Settings** page, **Save & Validate** or **Re-validate** reports one failed `credentials` check, with a
cause and a next step:

| Message says | Meaning | Next step |
| --- | --- | --- |
| no credentials were available from the instance profile | The SDK found no credentials. The instance profile may be detached, or instance metadata unreachable (this can be temporary) | Check the instance profile is `bioaf-app` and IMDSv2 is reachable from the VM (hop limit 2 for containers); validate again |
| AWS rejected the credentials or they have expired | Credentials were presented and refused | Check the instance profile; validate again |
| AWS denied sts:GetCallerIdentity | The role authenticated but lacks the permission | Check the `bioaf-app` role's policies and permission boundary |
| the request to AWS STS timed out | No answer within the limits above | Check the VM's outbound access; validate again |
| could not reach AWS STS | Connection or DNS failure | Check outbound access and DNS; validate again |
| an unexpected error type | Anything else | The backend log names the category and error type |

The account mismatch and missing region checks are unchanged. No message, stored validation status or log line
contains the provider's error text.

## Permissions

This change adds no IAM permissions on either cloud and needs no re-run of an installer or permission
reconciliation. The backend still needs `sts:GetCallerIdentity`, which every IAM principal has by default.

## Upgrade and rollback

- **Upgrade.** No action is needed. An AWS installation keeps its stored `cloud_provider=aws`. A Google Cloud
  installation with no stored cloud stays Google Cloud. New installations and `./bioaf setup --prefill` runs add the
  optional `BIOAF_` lines to `docker/.env`.
- **Rollback.** Earlier releases ignore the new `docker/.env` lines and read the same stored settings, so rolling
  back the application changes no cloud, credential, storage, state or lock. Earlier releases then return to their
  previous behavior, including AWS validation messages that contain provider text.
