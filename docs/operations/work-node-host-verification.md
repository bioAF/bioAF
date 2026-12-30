# Verifying a Work Node's SSH host with bioAF down

When the application is unavailable, a scientist cannot see the host key fingerprint bioAF shows
beside the SSH command. An installation operator can verify the node independently and give the
scientist the verified address and fingerprint over an authenticated channel, to compare with what
`ssh` reports before logging in. Nothing here changes a node, a key or the backend's pinned record,
and a successful check authorizes no backend action.

You need existing read-only access: `ec2:DescribeInstances` and `cloudtrail:LookupEvents` on AWS;
`compute.instances.get` and `compute.zoneOperations.list` on GCP. Scientists need no cloud access.

## What is checked

- **The trusted record.** With PostgreSQL readable, the session's committed binding (the query
  below), which must be complete: an immutable ID, a launch attempt and a recorded host key, with its
  recorded name agreeing with the instance checked. A binding missing any of them is refused. With the database down too, the provider's own record of the original creation: the
  successful `RunInstances` event in the region's CloudTrail history (AWS), or the successful zonal
  insert operation for the VM's name (GCP), whose target ID is the VM's numeric ID.
- **The current instance** must have that immutable ID and carry this installation's, session's,
  owner's and launch's labels or tags.
- **The fingerprint.** AWS publishes only the host key's OpenSSH SHA256 fingerprint in the
  `bioaf-host-key-sha256` tag, set at creation; IAM refuses any later change or removal of it, of the
  session, owner and launch tags and of the ownership tag, and any bulk tag deletion. GCE publishes the
  public key in the `bioaf-host-public-key` metadata item; the fingerprint is derived locally.

Missing, unprotected, altered, ambiguous or unreadable evidence means the check fails: do not give
the scientist a fingerprint. That includes nodes launched before the fingerprint was published, and
creation history that has expired (CloudTrail event history keeps 90 days; GCE operations are kept
for a limited time). Retry once a trusted binding is available again. Never use user data, a startup
script, console output, a first connection or the application-host recovery link as proof.

## Application down, database readable

The binding, for one session of one owner in one Organization (the only fields it selects):

```sql
SELECT gce_instance_name AS instance_name, gce_zone AS zone, gce_project_id AS location,
       provider_instance_id, launch_attempt_id, id AS session_id, user_id, host_public_key,
       provider_metadata #>> '{allocation,native_type}' AS native_type
FROM compute_sessions
WHERE organization_id = :org AND id = :id AND user_id = :owner AND session_type = 'ssh';
```

Never dump the row or its metadata document. Then, from the backend image:

```sh
python -m app.cli.verify_work_node_host --database --organization <org> --session <id> --owner <user> \
  --provider ec2 --region <region> --instance-id <i-...> --installation <account>-<region>
python -m app.cli.verify_work_node_host --database --organization <org> --session <id> --owner <user> \
  --provider gce --project <project> --zone <zone> --name bioaf-worknode-<id>
```

## Application and database down

Leave out `--database`. The tool reads the original creation from the provider (every page of the
instance's CloudTrail history, or the zone's insert operations) and requires all of the following:

- It is the one successful creation of that instance, for that session, owner and a launch.
- It was made by `--launcher`, the identity bioAF's backend launches Work Nodes as. On AWS this is the
  IAM role ARN of the application VM's instance profile. On GCP it is the email of the service account
  the backend uses. Take it from your installation's records, not from the Work Node in question.
- Its time is the instance's own creation: the EC2 primary network interface's attachment time, or the
  GCE VM's creation timestamp, within 10 minutes.

```sh
python -m app.cli.verify_work_node_host --session <id> --owner <user> --launcher <role-arn> \
  --provider ec2 --region <region> --instance-id <i-...> --installation <account>-<region>
python -m app.cli.verify_work_node_host --session <id> --owner <user> --launcher <service-account-email> \
  --provider gce --project <project> --zone <zone> --name bioaf-worknode-<id>
```

Exit status 0 prints the verified `instance_id`, `address` and `fingerprint`. Status 2 is a refusal
with a short reason; status 1 means the check could not run.
