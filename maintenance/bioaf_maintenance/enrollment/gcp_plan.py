"""The GCP maintenance enrollment plan (dec-sec step 00): every Google API call, in order.

Executed by the bioAF enrollment service with the signed-in cloud administrator's short-lived token, after
the administrator has seen this plan. Each create carries an ``exists_url`` so a retry after a partial
enrollment reuses what is already there.

Isolation: the recovery project holds the coordinator, the maintenance identity, the portal, recovery
snapshots, bundles and keys. ``bioaf-app`` can impersonate ``bioaf-bootstrap`` (project-wide compute and
IAM administration in the application project), so neither may reach the recovery project: no role is
granted to them there and an IAM deny policy blocks them. The maintenance identity's grants in the
application project are conditioned to the bioAF VM, its disks and zone operations.
"""

from __future__ import annotations

import pathlib
import urllib.parse
from dataclasses import dataclass, field

RM = "https://cloudresourcemanager.googleapis.com/v3"
IAM = "https://iam.googleapis.com/v1"
KMS = "https://cloudkms.googleapis.com/v1"
RUN = "https://run.googleapis.com/v2"
WORKFLOW_SOURCE = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "gcp" / "coordinator-workflow.yaml"
MAINTENANCE_SA = "bioaf-maintenance"
CLEANUP_SA = "bioaf-maintenance-cleanup"
APIS = (
    "run",
    "workflows",
    "workflowexecutions",
    "cloudkms",
    "secretmanager",
    "iam",
    # Bundle upload URLs are V4-signed through IAM Credentials signBlob as the maintenance identity.
    "iamcredentials",
    "iap",
    "storage",
    "compute",
    "cloudbilling",
    "cloudscheduler",
)
DENIED_SERVICES = ("iam", "storage", "cloudkms", "secretmanager", "compute", "run", "workflows", "cloudresourcemanager")


@dataclass
class Params:
    installation_id: str
    app_project: str
    zone: str
    instance_name: str
    instance_id: str
    recovery_project: str
    create_recovery_project: bool
    billing_account: str | None
    parent: str | None
    region: str
    portal_image: str
    recovery_admins: list[str]
    iap_audience_external: bool


@dataclass
class Action:
    kind: str
    method: str
    url: str
    body: dict = field(default_factory=dict)
    project: str | None = None
    exists_url: str | None = None
    description: str = ""


def _sa(p: Params) -> str:
    return f"{MAINTENANCE_SA}@{p.recovery_project}.iam.gserviceaccount.com"


def plan(p: Params) -> list[Action]:
    rec, app, sa = p.recovery_project, p.app_project, _sa(p)
    member = f"serviceAccount:{sa}"
    out: list[Action] = []
    if p.create_recovery_project:
        body = {"projectId": rec, "displayName": "bioAF recovery", "labels": {"bioaf-recovery": "true"}}
        if p.parent:
            body["parent"] = p.parent
        out.append(
            Action("create", "POST", f"{RM}/projects", body, rec, f"{RM}/projects/{rec}", "Create the recovery project")
        )
    if p.billing_account:
        out.append(
            Action(
                "update",
                "PUT",
                f"https://cloudbilling.googleapis.com/v1/projects/{rec}/billingInfo",
                {"billingAccountName": p.billing_account},
                rec,
                None,
                "Link billing",
            )
        )
    out.append(
        Action(
            # Each service's state is checked (a lookup also answers for disabled services); the ones not
            # enabled are enabled together and the run waits for that operation before going on.
            "enable_services",
            "POST",
            f"https://serviceusage.googleapis.com/v1/projects/{rec}/services:batchEnable",
            {"serviceIds": [f"{a}.googleapis.com" for a in APIS]},
            rec,
            None,
            "Enable the services the portal and coordinator use",
        )
    )
    attachment = urllib.parse.quote(f"cloudresourcemanager.googleapis.com/projects/{rec}", safe="")
    out.append(
        Action(
            "deny",
            "POST",
            f"https://iam.googleapis.com/v2/policies/{attachment}/denypolicies?policyId=bioaf-recovery-isolation",
            {
                "displayName": "bioAF recovery isolation",
                "rules": [
                    {
                        "denyRule": {
                            "deniedPrincipals": [
                                f"principal://iam.googleapis.com/projects/-/serviceAccounts/bioaf-app@{app}.iam.gserviceaccount.com",
                                f"principal://iam.googleapis.com/projects/-/serviceAccounts/bioaf-bootstrap@{app}.iam.gserviceaccount.com",
                            ],
                            "deniedPermissions": [f"{s}.googleapis.com/*" for s in DENIED_SERVICES],
                        }
                    }
                ],
            },
            rec,
            f"https://iam.googleapis.com/v2/policies/{attachment}/denypolicies/bioaf-recovery-isolation",
            "Deny the bioAF app and bootstrap identities everything in the recovery project",
        )
    )
    out.append(
        Action(
            "create",
            "POST",
            f"{IAM}/projects/{rec}/serviceAccounts",
            {"accountId": MAINTENANCE_SA, "serviceAccount": {"displayName": "bioAF host maintenance"}},
            rec,
            f"{IAM}/projects/{rec}/serviceAccounts/{sa}",
            "Create the maintenance identity",
        )
    )
    out.append(
        Action(
            "create",
            "POST",
            f"{IAM}/projects/{app}/roles",
            {
                "roleId": "bioafHostMaintenance",
                "role": {
                    "title": "bioAF host maintenance",
                    "includedPermissions": [
                        "compute.instances.get",
                        "compute.instances.stop",
                        "compute.instances.start",
                        "compute.instances.attachDisk",
                        "compute.instances.detachDisk",
                        "compute.disks.get",
                        "compute.disks.create",
                        "compute.disks.setLabels",
                        "compute.disks.use",
                        "compute.disks.createSnapshot",
                        "compute.zoneOperations.get",
                        # Reserve the VM's ephemeral address in place before a stop would release it.
                        "compute.addresses.create",
                        "compute.addresses.get",
                        "compute.subnetworks.useExternalIp",
                    ],
                },
            },
            app,
            f"{IAM}/projects/{app}/roles/bioafHostMaintenance",
            "A narrow role for the bioAF VM and its disks",
        )
    )
    vm_region = p.zone.rsplit("-", 1)[0]
    scope = (
        f'resource.name.startsWith("projects/{app}/zones/{p.zone}/instances/{p.instance_name}") || '
        f'resource.name.startsWith("projects/{app}/zones/{p.zone}/disks/bioaf") || '
        f'resource.name.startsWith("projects/{app}/zones/{p.zone}/operations/") || '
        f'resource.name.startsWith("projects/{app}/regions/{vm_region}/addresses/bioaf-ip") || '
        f'resource.name.startsWith("projects/{app}/regions/{vm_region}/subnetworks/")'
    )
    out.append(
        Action(
            "iam_binding",
            "POST",
            f"{RM}/projects/{app}:setIamPolicy",
            {
                "member": member,
                "role": f"projects/{app}/roles/bioafHostMaintenance",
                "condition": {"title": "bioaf-vm-and-disks", "expression": scope},
            },
            app,
            None,
            "Let the maintenance identity act only on the bioAF VM and its disks",
        )
    )
    # Listing addresses is checked against the project, so it cannot be scoped by name; it reads only.
    out.append(
        Action(
            "create",
            "POST",
            f"{IAM}/projects/{app}/roles",
            {
                "roleId": "bioafHostMaintenanceRead",
                "role": {
                    "title": "bioAF host maintenance (read addresses)",
                    "includedPermissions": ["compute.addresses.list"],
                },
            },
            app,
            f"{IAM}/projects/{app}/roles/bioafHostMaintenanceRead",
            "A read-only role to find whether the VM's address is reserved",
        )
    )
    out.append(
        Action(
            "iam_binding",
            "POST",
            f"{RM}/projects/{app}:setIamPolicy",
            {"member": member, "role": f"projects/{app}/roles/bioafHostMaintenanceRead"},
            app,
            None,
            "Let the maintenance identity see whether the VM's address is reserved",
        )
    )
    # Recovery snapshots: the maintenance identity creates, reads and restores from them; only the separate
    # retention identity may delete them.
    for role_id, title, permissions in (
        (
            "bioafRecoverySnapshots",
            "bioAF recovery snapshots (no delete)",
            [
                "compute.snapshots.create",
                "compute.snapshots.get",
                "compute.snapshots.list",
                "compute.snapshots.setLabels",
                "compute.snapshots.useReadOnly",
                "compute.globalOperations.get",
            ],
        ),
        (
            "bioafRecoveryCleanup",
            "bioAF recovery retention (delete only)",
            [
                "compute.snapshots.get",
                "compute.snapshots.list",
                "compute.snapshots.delete",
                "compute.globalOperations.get",
            ],
        ),
    ):
        out.append(
            Action(
                "create",
                "POST",
                f"{IAM}/projects/{rec}/roles",
                {"roleId": role_id, "role": {"title": title, "includedPermissions": permissions}},
                rec,
                f"{IAM}/projects/{rec}/roles/{role_id}",
                title,
            )
        )
    cleanup_sa = f"{CLEANUP_SA}@{rec}.iam.gserviceaccount.com"
    cleanup_member = f"serviceAccount:{cleanup_sa}"
    out.append(
        Action(
            "create",
            "POST",
            f"{IAM}/projects/{rec}/serviceAccounts",
            {"accountId": CLEANUP_SA, "serviceAccount": {"displayName": "bioAF recovery retention"}},
            rec,
            f"{IAM}/projects/{rec}/serviceAccounts/{cleanup_sa}",
            "Create the retention identity",
        )
    )
    for who, role in (
        (member, f"projects/{rec}/roles/bioafRecoverySnapshots"),
        (cleanup_member, f"projects/{rec}/roles/bioafRecoveryCleanup"),
    ):
        out.append(
            Action(
                "iam_binding",
                "POST",
                f"{RM}/projects/{rec}:setIamPolicy",
                {"member": who, "role": role},
                rec,
                None,
                f"Recovery project: {role}",
            )
        )
    for role in (
        "roles/cloudkms.cryptoKeyDecrypter",
        "roles/cloudkms.publicKeyViewer",
        "roles/workflows.invoker",
    ):
        out.append(
            Action(
                "iam_binding",
                "POST",
                f"{RM}/projects/{rec}:setIamPolicy",
                {"member": member, "role": role},
                rec,
                None,
                f"Recovery project: {role}",
            )
        )
    # Bundle upload URLs are signed through IAM as the maintenance identity, so it may create tokens for
    # itself only. A project-level grant would let it act as the retention identity, which may delete
    # recovery snapshots.
    out.append(
        Action(
            "iam_binding",
            "POST",
            f"{IAM}/projects/{rec}/serviceAccounts/{sa}:setIamPolicy",
            {"member": member, "role": "roles/iam.serviceAccountTokenCreator"},
            rec,
            None,
            "The maintenance identity may sign only as itself",
        )
    )
    ring = f"{KMS}/projects/{rec}/locations/{p.region}/keyRings"
    out.append(
        Action(
            "create", "POST", f"{ring}?keyRingId=bioaf-maintenance", {}, rec, f"{ring}/bioaf-maintenance", "Key ring"
        )
    )
    out.append(
        Action(
            "create",
            "POST",
            f"{ring}/bioaf-maintenance/cryptoKeys?cryptoKeyId=bioaf-recovery-bundle",
            {
                "purpose": "ASYMMETRIC_DECRYPT",
                "versionTemplate": {"algorithm": "RSA_DECRYPT_OAEP_3072_SHA256", "protectionLevel": "SOFTWARE"},
            },
            rec,
            f"{ring}/bioaf-maintenance/cryptoKeys/bioaf-recovery-bundle",
            "Recovery bundle key (non-exportable)",
        )
    )
    bucket = f"bioaf-recovery-{p.installation_id}".lower()[:63]
    out.append(
        Action(
            "create",
            "POST",
            f"https://storage.googleapis.com/storage/v1/b?project={rec}",
            {
                "name": bucket,
                "location": p.region,
                "iamConfiguration": {
                    "uniformBucketLevelAccess": {"enabled": True},
                    "publicAccessPrevention": "enforced",
                },
                "versioning": {"enabled": True},
                "labels": {"bioaf-recovery": "true"},
            },
            rec,
            f"https://storage.googleapis.com/storage/v1/b/{bucket}",
            "Recovery state and bundles",
        )
    )
    out.append(
        Action(
            "iam_binding",
            "POST",
            f"https://storage.googleapis.com/storage/v1/b/{bucket}/iam",
            {"member": member, "role": "roles/storage.objectAdmin"},
            rec,
            None,
            "Bucket access",
        )
    )
    out.append(
        Action(
            "iam_binding",
            "POST",
            f"https://storage.googleapis.com/storage/v1/b/{bucket}/iam",
            {"member": cleanup_member, "role": "roles/storage.objectAdmin"},
            rec,
            None,
            "Retention identity: recovery point records",
        )
    )
    secrets_url = f"https://secretmanager.googleapis.com/v1/projects/{rec}/secrets"
    out.append(
        Action(
            "create",
            "POST",
            f"{secrets_url}?secretId=bioaf-maintenance-signing",
            {"replication": {"automatic": {}}},
            rec,
            f"{secrets_url}/bioaf-maintenance-signing",
            "Portal command-signing key (generated by the portal on first start)",
        )
    )
    for role in ("roles/secretmanager.secretAccessor", "roles/secretmanager.secretVersionAdder"):
        out.append(
            Action(
                "iam_binding",
                "POST",
                f"{secrets_url}/bioaf-maintenance-signing:setIamPolicy",
                {"member": member, "role": role},
                rec,
                None,
                "Signing key access",
            )
        )
    wf = f"https://workflows.googleapis.com/v1/projects/{rec}/locations/{p.region}/workflows"
    out.append(
        Action(
            "create",
            "POST",
            f"{wf}?workflowId=bioaf-host-maintenance",
            {
                "sourceContents": WORKFLOW_SOURCE.read_text(),
                "serviceAccount": sa,
            },
            rec,
            f"{wf}/bioaf-host-maintenance",
            "Maintenance coordinator",
        )
    )
    services = f"{RUN}/projects/{rec}/locations/{p.region}/services"
    common_env = {
        "BIOAF_INSTALLATION_ID": p.installation_id,
        "BIOAF_INSTANCE_ID": p.instance_id,
        "BIOAF_APP_PROJECT": app,
        "BIOAF_ZONE": p.zone,
        "BIOAF_INSTANCE_NAME": p.instance_name,
        "BIOAF_RECOVERY_PROJECT": rec,
        "BIOAF_RECOVERY_BUCKET": bucket,
        "BIOAF_MAINTENANCE_SA": sa,
        "BIOAF_SIGNING_SECRET": f"projects/{rec}/secrets/bioaf-maintenance-signing",
        "BIOAF_BUNDLE_KEY_VERSION": f"projects/{rec}/locations/{p.region}/keyRings/bioaf-maintenance/cryptoKeys/bioaf-recovery-bundle/cryptoKeyVersions/1",
        "BIOAF_WORKFLOW": f"projects/{rec}/locations/{p.region}/workflows/bioaf-host-maintenance",
        "BIOAF_RECOVERY_ADMINS": ",".join(p.recovery_admins),
    }
    for mode in ("agent", "admin", "coordinator", "cleanup"):
        identity = f"{CLEANUP_SA}@{rec}.iam.gserviceaccount.com" if mode == "cleanup" else sa
        body = {
            "template": {
                # Request timeouts: retention may not outlive its claim (portal.RETENTION_WORK_LIMIT); a tick may
                # wait 15 minutes on a Compute Engine operation.
                "timeout": {"cleanup": "300s", "coordinator": "1200s"}.get(mode, "60s"),
                "serviceAccount": identity,
                "containers": [
                    {
                        "image": p.portal_image,
                        "env": [{"name": k, "value": v} for k, v in {**common_env, "BIOAF_PORTAL_MODE": mode}.items()],
                    }
                ],
            },
            "ingress": "INGRESS_TRAFFIC_ALL",
            "labels": {"bioaf-recovery": "true"},
        }
        if mode == "admin":
            body["iapEnabled"] = True
        out.append(
            Action(
                "create",
                "POST",
                f"{services}?serviceId=bioaf-maintenance-{mode}",
                body,
                rec,
                f"{services}/bioaf-maintenance-{mode}",
                f"Portal service ({mode})",
            )
        )
    out.append(
        Action(
            "run_invoker",
            "POST",
            f"{services}/bioaf-maintenance-agent:setIamPolicy",
            {"service": "bioaf-maintenance-agent", "member": "allUsers"},
            rec,
            None,
            "Agents reach their endpoint; every request is signature-authenticated",
        )
    )
    out.append(
        Action(
            "run_invoker",
            "POST",
            f"{services}/bioaf-maintenance-coordinator:setIamPolicy",
            {"service": "bioaf-maintenance-coordinator", "member": member},
            rec,
            None,
            "Only the maintenance identity may tick operations",
        )
    )
    out.append(
        Action(
            "run_invoker",
            "POST",
            f"{services}/bioaf-maintenance-cleanup:setIamPolicy",
            {"service": "bioaf-maintenance-cleanup", "member": cleanup_member},
            rec,
            None,
            "Only the retention identity's schedule may run cleanup",
        )
    )
    jobs = f"https://cloudscheduler.googleapis.com/v1/projects/{rec}/locations/{p.region}/jobs"
    out.append(
        Action(
            "create",
            "POST",
            jobs,
            {
                "name": f"projects/{rec}/locations/{p.region}/jobs/bioaf-recovery-retention",
                "schedule": "17 3 * * *",
                "timeZone": "Etc/UTC",
                # The executor replaces SERVICE_URL with the cleanup service's URL once it exists.
                "httpTarget": {
                    "uri": "SERVICE_URL:bioaf-maintenance-cleanup/coordinator/cleanup",
                    "httpMethod": "POST",
                    # The service's root URL: the default audience would be the full URI, path included.
                    "oidcToken": {
                        "serviceAccountEmail": cleanup_sa,
                        "audience": "SERVICE_URL:bioaf-maintenance-cleanup",
                    },
                },
            },
            rec,
            f"{jobs}/bioaf-recovery-retention",
            "Daily recovery point retention",
        )
    )
    out.append(
        Action(
            "run_invoker",
            "POST",
            f"{services}/bioaf-maintenance-admin:setIamPolicy",
            {"service": "bioaf-maintenance-admin", "member": "iap-service-agent"},
            rec,
            None,
            "IAP forwards signed-in administrators",
        )
    )
    out.append(
        Action(
            "configure_urls",
            "PATCH",
            f"{services}/bioaf-maintenance-agent",
            {},
            rec,
            None,
            "Give each service the URLs it verifies against (agent audience, coordinator URL, IAP audience)",
        )
    )
    for admin in p.recovery_admins:
        out.append(
            Action(
                # IAP access is granted on IAP's own resource for the service, not on the Cloud Run policy.
                # The project number is filled in by the executor.
                "iap_access",
                "POST",
                f"https://iap.googleapis.com/v1/projects/PROJECT_NUMBER/iap_web/cloud_run-{p.region}"
                "/services/bioaf-maintenance-admin:setIamPolicy",
                {"member": f"user:{admin}", "role": "roles/iap.httpsResourceAccessor"},
                rec,
                None,
                f"Recovery administrator {admin}",
            )
        )
    out.append(_verify_isolation(p, bucket))
    if p.iap_audience_external or not p.parent:
        out.append(
            Action(
                "guided",
                "GET",
                f"https://console.cloud.google.com/auth/clients?project={rec}",
                {},
                rec,
                None,
                "Create an OAuth client for IAP with an external audience in the recovery project, then return here. "
                "Google's managed client only signs in users inside an organization.",
            )
        )
    return out


ISOLATION_TROUBLESHOOTER = "https://policytroubleshooter.googleapis.com/v3/iam:troubleshoot"


def _verify_isolation(p: Params, bucket: str) -> Action:
    """The last provisioning step: prove, per permission, that the bioAF app and bootstrap identities cannot
    reach recovery resources or act as either maintenance identity. Creating the deny policy and leaving
    them out of every grant is the mechanism; this is the check that the result holds (Policy Troubleshooter
    evaluates allow and deny policies for a given principal)."""
    rec, region = p.recovery_project, p.region
    maintenance = f"{MAINTENANCE_SA}@{rec}.iam.gserviceaccount.com"
    cleanup = f"{CLEANUP_SA}@{rec}.iam.gserviceaccount.com"
    resources: list[tuple[str, tuple[str, ...]]] = [
        (
            f"//cloudresourcemanager.googleapis.com/projects/{rec}",
            ("compute.snapshots.delete", "compute.snapshots.useReadOnly", "resourcemanager.projects.setIamPolicy"),
        ),
        (
            f"//storage.googleapis.com/projects/_/buckets/{bucket}",
            ("storage.objects.get", "storage.objects.create", "storage.objects.delete"),
        ),
        (
            f"//cloudkms.googleapis.com/projects/{rec}/locations/{region}/keyRings/bioaf-maintenance"
            "/cryptoKeys/bioaf-recovery-bundle",
            ("cloudkms.cryptoKeyVersions.useToDecrypt",),
        ),
        (
            f"//secretmanager.googleapis.com/projects/{rec}/secrets/bioaf-maintenance-signing",
            ("secretmanager.versions.access",),
        ),
        (
            f"//workflows.googleapis.com/projects/{rec}/locations/{region}/workflows/bioaf-host-maintenance",
            ("workflows.executions.create",),
        ),
    ]
    impersonation = (
        "iam.serviceAccounts.getAccessToken",
        "iam.serviceAccounts.actAs",
        "iam.serviceAccounts.signBlob",
        "iam.serviceAccountKeys.create",
    )
    for identity in (maintenance, cleanup):
        resources.append((f"//iam.googleapis.com/projects/{rec}/serviceAccounts/{identity}", impersonation))
    principals = (
        f"bioaf-app@{p.app_project}.iam.gserviceaccount.com",
        f"bioaf-bootstrap@{p.app_project}.iam.gserviceaccount.com",
    )
    checks = [
        {"principal": who, "resource": resource, "permission": permission}
        for who in principals
        for resource, permissions in resources
        for permission in permissions
    ]
    return Action(
        "verify_isolation",
        "POST",
        ISOLATION_TROUBLESHOOTER,
        {"checks": checks},
        rec,
        None,
        "Verify the bioAF app and bootstrap identities cannot reach recovery resources or act as maintenance",
    )
