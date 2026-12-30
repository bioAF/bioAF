# Work Node images

Each build of a Work Node Environment Version produces its own machine image: a GCE image on GCP,
an AMI and its EBS snapshot on AWS. This page is for operators who need to find those images, tell
which ones are in use and decide whether to retire any.

## What a build records

A build submission records, on the Environment Version (`environment_versions.vm_image`):

| Field | Meaning |
| --- | --- |
| `attempt_id` | The submission. A retry of a failed build keeps the version and build numbers and gets a new attempt. |
| `image_name` | `bioaf-worknode-<environment>-v<version>-<build>-<attempt prefix>`. Unique to the submission. |
| `build_id` | The Cloud Build or CodeBuild build. |
| `state` | `submitted`, then `verified` or `rejected`. |
| `image_id` | Set only when `verified`: the GCE image's numeric ID or the AMI ID. |
| `reason` | Set when `rejected`: `image_missing`, `image_ambiguous`, `image_not_owned`, `image_public`, `image_unverifiable`. |

A version becomes ready only when the provider reports exactly one image under the submitted name,
in this installation's project or account, private and available. Every launch boots the recorded
image by ID (AMI) or rechecks the recorded ID before booting by name (GCE). A version built before
this record existed is launched only if its stored name resolves to exactly one owned image;
otherwise the launch is refused and the fix is a rebuild.

Each submission's build archive (template and `environment.yml`) is written once, create-only, at
`builds/environments/<organization>/<environment>/<version row>/v<version>.<build>/<attempt>/work_node_image.tar.gz`
in the working bucket. It is the durable record of a submission whose reply was lost.

## Finding images

Use sanitized identifiers in any report.

- Recorded builds, with the state of each:

  ```sql
  SELECT ev.id, e.organization_id, e.id AS environment_id, ev.version_number, ev.build_number,
         ev.status, ev.vm_image ->> 'state' AS image_state, ev.vm_image ->> 'image_name' AS image_name,
         ev.vm_image ->> 'image_id' AS image_id, ev.vm_image ->> 'attempt_id' AS attempt_id
  FROM environment_versions ev JOIN environments e ON e.id = ev.environment_id
  WHERE e.environment_type = 'work_node'
  ORDER BY e.id, ev.version_number, ev.build_number;
  ```

- Every image in the cloud, including failed, cancelled and lost submissions:
  - GCP: `gcloud compute images list --project <project> --filter='labels.bioaf-managed=true'`
  - AWS: `aws ec2 describe-images --owners self --filters Name=tag:bioaf-managed,Values=true --region <region>`

An image whose name is not recorded on any version came from a submission that failed, was
cancelled, was superseded or lost its reply. Match its attempt prefix against the build archives.

## Charges

Images and snapshots accrue storage charges for as long as they exist
([GCE image pricing](https://cloud.google.com/compute/disks-image-pricing),
[AMI snapshot storage](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/deregister-ami.html)).
bioAF does not delete images on rebuild, retry or version deletion.

## Retiring an image

Retirement is a separate, deliberate decision; there is no automatic expiry and the orphan
recovery work does not retire builds. Before removing an image, prove all of the following and keep
the evidence:

1. It is this installation's: in its project or account, with the `bioaf-managed` label or tag, and
   its name or attempt matches a build of this installation.
2. Nothing refers to it: no Environment Version records its `image_id` or `image_name`, no Work Node
   session (any status) launched from it, it is not a rollback target, and no other image was
   created from it.
3. On AWS, the snapshot behind it is not used by another AMI.

Retain anything uncertain or shared. Removal uses the operator's own cloud authority; the
application never deregisters or deletes images.
