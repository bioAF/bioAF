"""Per-cloud Terraform deploy seam (the BAL split applied to infrastructure).

`TerraformExecutor` orchestrates the run lifecycle (run records, plan/apply,
progress, recovery) the SAME way on every cloud. The bits that genuinely differ
per cloud - where the modules live, which tfvars a module needs, how the remote
state backend is configured, and how the provider authenticates - are this seam.

Same approach, different mechanics: GCP modules + GCS state + injected SA creds;
AWS modules + S3 state + the VM's ambient instance-profile creds. The app stays
cloud-blind; only the module/provider details change (see the project's BAL
decoupling principle).

This module is deploy-time orchestration, not a runtime BAL adapter, so it holds
no cloud SDKs and no object-URI scheme literals (Terraform itself talks to the
clouds); it only assembles CLI flags + tfvars, so it lives beside the executor.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.services.deployment_outputs import identifier_value
from app.services.terraform_lock import DEFAULT_WORKSPACE, LockTarget, LockTargetUnavailable, require_module_name
from app.platform.aws_installation import NEW_ROLE_PATH
from app.services.eks_endpoint_policy import CONFIG_KEYS as EKS_CONFIG_KEYS
from app.services.cluster_settings import SETTING_KEYS as CLUSTER_SETTING_KEYS

# Kept literal here (aws_cluster_settings imports cluster_settings, which resolves this module).
AWS_CLUSTER_CONFIG_KEYS = (
    "aws_cluster_settings_adopted",
    "aws_cluster_settings_baseline",
    "aws_pipeline_disk_edit",
    "compute_deployed",
    "gke_cluster_name",
    "aws_region",
)

# The deployed layout: GCP modules at /app/terraform/modules (the executor's
# MODULES_DIR), AWS modules at /app/terraform/aws/modules. Kept here (not imported
# from the executor) so the executor can import this module without a cycle.
TERRAFORM_BASE = Path("/app/terraform")


def aws_role_not_yet_passable(message: str) -> bool:
    """An AWS apply refused iam:PassRole, as it is right after Terraform creates the role being passed.

    A fresh install's first image_build apply creates the CodeBuild role and the project passed it in
    one apply; IAM can refuse the pass until the new role (and the installation tag the app's policy
    conditions on) propagates. Seen live on every fresh AWS install; applying again shortly after passes.
    """
    return "iam:PassRole" in message and ("AccessDenied" in message or "not authorized" in message)


class TerraformCloud(ABC):
    """The cloud-divergent operations the TerraformExecutor delegates to."""

    @abstractmethod
    def modules_dir(self) -> Path:
        """Directory holding this cloud's Terraform modules."""

    @abstractmethod
    def config_keys(self) -> list[str]:
        """platform_config keys to read for a deploy on this cloud."""

    def postprocess_config(self, config: dict) -> dict:
        """Cloud-specific normalization of the read config. Default: unchanged."""
        return config

    @abstractmethod
    def write_tfvars(self, work_dir: Path, module_name: str, config: dict) -> dict:
        """Write terraform.tfvars.json for ``module_name`` and return the dict."""

    @abstractmethod
    def backend_init_args(self, config: dict, module_name: str | None, local_backend: bool) -> list[str]:
        """The ``terraform init`` backend-config flags for this cloud's remote state."""

    @abstractmethod
    async def build_provider_env(self, config: dict) -> tuple[dict, Callable[[], Awaitable[None]]]:
        """Return (env, cleanup) giving the provider its credentials.

        GCP injects service-account creds (with a temp-file cleanup); AWS returns
        only the region and relies on the EC2 instance profile via IMDS, so its
        cleanup is a no-op.
        """

    @abstractmethod
    def is_configured(self, config: dict) -> bool:
        """Whether this cloud's deploy identity/credentials are configured.

        The bootstrap gate: GCP reads the gcp_credentials_configured flag; AWS
        checks the account identity is set (the VM's instance profile is ambient).
        """

    @abstractmethod
    def not_configured_message(self) -> str:
        """Operator-facing message raised when ``is_configured`` is False."""

    async def prepare_run(
        self,
        session,
        module_name: str,
        config: dict,
        *,
        phase: str,
        run_id: int | None,
        pull_state: Callable[[], Awaitable[dict | None]],
    ) -> dict:
        """Before a plan (``phase="plan"``) or apply, after init: check and resolve cloud-specific
        inputs, returning the config the tfvars are written from. Raise to refuse. Default: unchanged."""
        return config

    def review_plan(self, module_name: str, config: dict, raw_plan: dict) -> dict:
        """Refuse a plan (``terraform show -json``) this cloud's guardrails do not allow. Return
        extra keys to record in the run's plan_json for the apply to compare. Default: allow,
        record nothing."""
        return {}

    async def review_apply(
        self,
        module_name: str,
        config: dict,
        *,
        planned_tfvars: dict | None,
        applying_tfvars: dict,
        reviewed_plan: dict | None,
        plan_now: Callable[[], Awaitable[dict]],
    ) -> bool:
        """Before an apply, after its tfvars are written: refuse an apply that is not the reviewed
        plan. Return True to apply the plan file ``plan_now`` just wrote (and checked) instead of a
        fresh auto-approved apply. Default: no check, fresh apply."""
        return False

    async def finish_apply(self, session, module_name: str, config: dict, *, run_id: int, succeeded: bool) -> None:
        """After an apply exits. Default: nothing."""
        return None

    async def finish_destroy(self, session, module_name: str) -> None:
        """After a successful destroy. Default: nothing."""
        return None

    async def after_destroy(self, session, module_name: str, *, succeeded: bool) -> None:
        """After a destroy ends, however it ended (completed, failed, interrupted). Default: nothing."""
        return None

    async def before_destroy_apply(self, session, module_name: str, config: dict, plan: dict) -> None:
        """After a destroy plan is captured and its state verified, before Terraform is started: release
        what this cloud's controllers must remove while the cluster still exists. Raise to refuse (nothing
        is destroyed). Default: nothing (the GCP destroy sequence is unchanged)."""
        return None

    # --- cluster settings (the seven editable k8s_* pool settings) ---

    @abstractmethod
    def cluster_setting_keys(self) -> tuple[str, ...]:
        """platform_config keys, beyond the k8s_* rows, this cloud resolves active settings from."""

    @abstractmethod
    def active_cluster_settings(self, rows: dict):
        """The active ``cluster_settings.ActiveClusterSettings`` from rows already read."""

    @abstractmethod
    def normalize_cluster_edits(self, current, updates: dict) -> dict:
        """Refuse (UnprocessableError) an edit this cloud cannot represent; return it in native values."""

    @abstractmethod
    def cluster_edit_rows(self, rows: dict, current, normalized: dict, *, operation_id: int | None) -> dict:
        """The platform_config rows an accepted edit writes (its desired rows plus cloud bookkeeping)."""

    @abstractmethod
    def state_bucket(self, config: dict) -> str | None:
        """The bucket holding this installation's remote Terraform state, or None when unrecorded."""

    @abstractmethod
    def state_object_key(self, module_name: str) -> str:
        """Object key of ``module_name``'s remote state in the state bucket (the backend's own layout)."""

    @abstractmethod
    def lock_target(self, config: dict, module_name: str | None) -> LockTarget:
        """``module_name``'s remote state and lock object, exactly as ``terraform init`` configures them.

        Raises LockTargetUnavailable when the installation's identity or state bucket is not recorded,
        or the module name is not one module: nothing may then be locked or unlocked.
        """


class AwsTerraformCloud(TerraformCloud):
    """AWS column: AWS modules, S3 remote state, ambient instance-profile creds."""

    def modules_dir(self) -> Path:
        return TERRAFORM_BASE / "aws" / "modules"

    def config_keys(self) -> list[str]:
        return [
            "cloud_provider",
            "aws_region",
            "aws_account_id",
            "aws_app_role_arn",
            "org_slug",
            "deploy_suffix",
            "storage_stack_uid",
            "storage_bucket_markers",
            "compute_stack_uid",
            "terraform_initialized",
            "terraform_state_bucket",
            # The application network, recorded by the backend for private backend sync (plan 03B).
            "aws_app_vpc_id",
            "aws_app_security_group_id",
            # EKS endpoint and control-plane logging (plan 04C).
            "compute_deployed",
            "gke_cluster_name",
            *EKS_CONFIG_KEYS,
            # The seven pool settings and which of them are configured (step 06): prepare_run turns them
            # into the compute inputs, resolving unconfigured ones from the identified state.
            *CLUSTER_SETTING_KEYS,
            *AWS_CLUSTER_CONFIG_KEYS,
        ]

    def cluster_setting_keys(self) -> tuple[str, ...]:
        return AWS_CLUSTER_CONFIG_KEYS

    def active_cluster_settings(self, rows: dict):
        from app.services import aws_cluster_settings

        return aws_cluster_settings.active_settings(rows)

    def normalize_cluster_edits(self, current, updates: dict) -> dict:
        from app.services import aws_cluster_settings

        return aws_cluster_settings.normalize_edits(current, updates)

    def cluster_edit_rows(self, rows: dict, current, normalized: dict, *, operation_id: int | None) -> dict:
        from app.services import aws_cluster_settings

        return aws_cluster_settings.edit_rows(rows, current, normalized, operation_id=operation_id)

    def _state_bucket(self, config: dict) -> str:
        explicit = config.get("terraform_state_bucket")
        if explicit:
            return explicit
        account = config.get("aws_account_id") or "unknown"
        region = config.get("aws_region") or "us-east-1"
        return f"bioaf-tfstate-{account}-{region}"

    def state_bucket(self, config: dict) -> str | None:
        return self._state_bucket(config)

    def state_object_key(self, module_name: str) -> str:
        # backend_init_args sets key=<module>/terraform.tfstate.
        return f"{module_name}/terraform.tfstate"

    def lock_target(self, config: dict, module_name: str | None) -> LockTarget:
        module = require_module_name(module_name)
        account = identifier_value(config.get("aws_account_id"))
        if not account:
            # The derived bucket would name an "unknown" account: never a lock to touch.
            raise LockTargetUnavailable(
                "The AWS account is not recorded, so the Terraform state bucket cannot be identified."
            )
        bucket = identifier_value(self._state_bucket(config))
        if not bucket:
            raise LockTargetUnavailable(
                "The Terraform state bucket is not recorded, so the state lock cannot be identified."
            )
        state_key = self.state_object_key(module)
        return LockTarget(
            provider="aws",
            scope=account,
            bucket=bucket,
            module=module,
            workspace=DEFAULT_WORKSPACE,
            state_key=state_key,
            # Terraform's S3 native lock is <state key>.tflock beside the state.
            lock_key=f"{state_key}.tflock",
            payload_path=f"{bucket}/{state_key}",
        )

    def write_tfvars(self, work_dir: Path, module_name: str, config: dict) -> dict:
        region = config.get("aws_region") or "us-east-1"
        org_slug = identifier_value(config.get("org_slug")) or "bioaf"
        deploy_suffix = identifier_value(config.get("deploy_suffix"))
        storage_suffix = identifier_value(config.get("storage_stack_uid")) or deploy_suffix

        tfvars: dict = {"region": region}
        if module_name == "foundation":
            tfvars["state_bucket_name"] = self._state_bucket(config)
            tfvars["account_id"] = config.get("aws_account_id") or ""
        elif module_name == "image_build":
            # CodeBuild project + its IAM service role (the AWS analog of Cloud
            # Build, which is serverless and needs no module). Install-level/stable
            # names, so no stack_uid; account_id scopes the ECR repo ARNs.
            tfvars["account_id"] = config.get("aws_account_id") or ""
            tfvars["org_slug"] = org_slug
            if "_aws_role_paths" in config:
                tfvars["role_paths"] = config["_aws_role_paths"]
                tfvars["new_role_path"] = NEW_ROLE_PATH
        elif module_name == "storage":
            tfvars["org_slug"] = org_slug
            if storage_suffix:
                tfvars["stack_uid"] = storage_suffix
            from app.services.storage_generation import markers_for_tfvars

            markers = markers_for_tfvars(config, identifier_value(config.get("storage_stack_uid")))
            if markers:
                tfvars["bucket_markers"] = markers
        elif module_name == "compute":
            # EKS cluster + node groups + IRSA runner roles. The cluster name uses
            # the compute stack uid (its own suffix, like GKE), and the bioaf-app
            # role ARN is granted an EKS access entry so the backend can drive the
            # cluster out-of-cluster (the ClusterAuth seam).
            tfvars["org_slug"] = org_slug
            compute_suffix = identifier_value(config.get("compute_stack_uid")) or deploy_suffix
            if compute_suffix:
                tfvars["stack_uid"] = compute_suffix
            tfvars["account_id"] = config.get("aws_account_id") or ""
            app_role_arn = config.get("aws_app_role_arn")
            if app_role_arn:
                tfvars["app_role_arn"] = app_role_arn
            # Private backend sync (plan 03B): peer with the application VPC when it is recorded.
            app_vpc = identifier_value(config.get("aws_app_vpc_id"))
            app_sg = identifier_value(config.get("aws_app_security_group_id"))
            if app_vpc and app_sg:
                tfvars["app_vpc_id"] = app_vpc
                tfvars["app_security_group_id"] = app_sg
            # Explicit endpoint/logging inputs resolved by prepare_run for a plan or apply (plan 04C).
            tfvars.update(config.get("_eks_resolved") or {})
            # The pool settings prepare_run resolved from the identified state (step 06). Absent before
            # prepare_run and for destroy/output reads, which then plan the module's safe defaults.
            tfvars.update(config.get("_cluster_resolved") or {})
            if "_aws_role_paths" in config:
                tfvars["role_paths"] = config["_aws_role_paths"]
                tfvars["profile_paths"] = config.get("_aws_profile_paths") or {}
                tfvars["new_role_path"] = NEW_ROLE_PATH

        tfvars_path = work_dir / "terraform.tfvars.json"
        tfvars_path.write_text(json.dumps(tfvars, indent=2))
        return tfvars

    def backend_init_args(self, config: dict, module_name: str | None, local_backend: bool) -> list[str]:
        if local_backend:
            return ["-backend=false"]
        args = [f"-backend-config=bucket={self._state_bucket(config)}"]
        if module_name:
            # One state object per module (the S3 analog of the GCS prefix).
            args.append(f"-backend-config=key={module_name}/terraform.tfstate")
        region = config.get("aws_region") or "us-east-1"
        args.append(f"-backend-config=region={region}")
        # Terraform 1.10+ native S3 state locking (no DynamoDB table needed).
        args.append("-backend-config=use_lockfile=true")
        return args

    async def build_provider_env(self, config: dict) -> tuple[dict, Callable[[], Awaitable[None]]]:
        # The credentials seam owns the child's authentication: region only, so the child resolves the bioaf-app
        # instance profile (IMDS) itself and refreshes it for its whole lifetime.
        from app.adapters.credentials import create_credentials_provider

        return await create_credentials_provider("aws").build_subprocess_env(config)

    def is_configured(self, config: dict) -> bool:
        # The account identity gates bootstrap; the VM's instance profile supplies
        # the actual credentials ambiently (no stored key to validate).
        return bool(config.get("aws_account_id"))

    def not_configured_message(self) -> str:
        return "AWS is not configured. Set the AWS account before bootstrapping."

    async def prepare_run(self, session, module_name, config, *, phase, run_id, pull_state):
        if module_name not in ("compute", "image_build"):
            return config
        from app.exceptions import ValidationError

        pulled: list = []

        async def pull_once():
            if not pulled:
                pulled.append(await pull_state())
            return pulled[0]

        state = await pull_once()
        if state is None:
            raise ValidationError(
                f"The remote {module_name} state could not be read, so the existing roles cannot be identified. "
                "Nothing was changed; check the state bucket and retry."
            )
        paths = await _live_iam_paths(state)
        config = {**config, "_aws_role_paths": paths["roles"], "_aws_profile_paths": paths["profiles"]}
        if module_name == "image_build":
            return config
        from app.services import aws_cluster_settings, eks_endpoint

        config = await eks_endpoint.prepare_run(session, config, phase=phase, run_id=run_id, pull_state=pull_once)
        return await aws_cluster_settings.prepare_run(session, config, phase=phase, run_id=run_id, pull_state=pull_once)

    def review_plan(self, module_name, config, raw_plan):
        if module_name != "compute":
            return {}
        from app.services import eks_endpoint_policy, terraform_plan_review

        _refuse_role_arn_replacement(raw_plan)
        eks_endpoint_policy.review_plan(raw_plan, config)
        # The executor records the same digests for every module; returned here too for the compute check.
        return {terraform_plan_review.REVIEWED_CHANGES_KEY: terraform_plan_review.change_digests(raw_plan)}

    async def review_apply(self, module_name, config, *, planned_tfvars, applying_tfvars, reviewed_plan, plan_now):
        if module_name != "compute":
            return False
        from app.services import eks_endpoint

        await eks_endpoint.review_apply(
            config,
            planned_tfvars=planned_tfvars,
            applying_tfvars=applying_tfvars,
            reviewed_plan=reviewed_plan,
            plan_now=plan_now,
        )
        return True

    async def finish_apply(self, session, module_name, config, *, run_id, succeeded):
        if module_name == "compute":
            from app.services import aws_cluster_settings, eks_endpoint

            try:
                await eks_endpoint.finish_apply(session, config, run_id=run_id, succeeded=succeeded)
            finally:
                await aws_cluster_settings.finish_apply(session, config, run_id=run_id, succeeded=succeeded)

    async def before_destroy_apply(self, session, module_name, config, plan):
        # EKS: a viewer's LoadBalancer Service owns a classic ELB and security group that only the
        # in-cluster controller removes. Destroying EKS first leaves both behind and blocks VPC deletion
        # (dec-sec step 04 finding). Only when this checked plan really destroys the cluster.
        if module_name == "compute" and _plan_deletes(plan, "aws_eks_cluster"):
            from app.services.cellxgene_service import ViewerListenerCleanupIncomplete, release_viewer_listeners

            # The checked plan must destroy this installation's recorded cluster, the one the viewer
            # adapter is connected to; any other cluster in the plan is not this cleanup's to clear.
            recorded = (config or {}).get("gke_cluster_name") or ""
            names = _deleted_names(plan, "aws_eks_cluster")
            if not recorded or recorded == "null" or names != {recorded}:
                raise ViewerListenerCleanupIncomplete(
                    "The destroy plan's EKS cluster is not this installation's recorded cluster, so its viewer load "
                    "balancers were not touched and nothing was destroyed."
                )
            # The cluster instance the checked plan destroys (its endpoint and CA): every inventory and release
            # is bound to it, so a listing or delete through any other cluster authorizes nothing.
            target = _deleted_cluster_instance(plan, "aws_eks_cluster")
            if target is None:
                raise ViewerListenerCleanupIncomplete(
                    "The destroy plan does not identify its EKS cluster's endpoint and CA, so its viewer load "
                    "balancers were not touched and nothing was destroyed."
                )
            await release_viewer_listeners(target_instance=target)

    async def after_destroy(self, session, module_name, *, succeeded):
        if module_name == "compute":
            from app.services.cellxgene_service import reopen_viewer_creation

            await reopen_viewer_creation()

    async def finish_destroy(self, session, module_name):
        if module_name == "compute":
            from app.services import aws_cluster_settings, eks_endpoint

            await eks_endpoint.finish_destroy(session)
            await aws_cluster_settings.finish_destroy(session)


def _plan_deletes(plan: dict, resource_type: str) -> bool:
    """Whether a ``terraform show -json`` plan deletes any resource of ``resource_type``."""
    return any(
        change.get("type") == resource_type and "delete" in ((change.get("change") or {}).get("actions") or [])
        for change in (plan or {}).get("resource_changes") or []
    )


def _deleted_cluster_instance(plan: dict, resource_type: str) -> str | None:
    """The cluster instance (endpoint and CA fingerprint) of the one ``resource_type`` the plan deletes."""
    from app.adapters.kubernetes.connection import GkeConnection

    instances = set()
    for change in (plan or {}).get("resource_changes") or []:
        detail = change.get("change") or {}
        if change.get("type") == resource_type and "delete" in (detail.get("actions") or []):
            before = detail.get("before") or {}
            authority = before.get("certificate_authority") or [{}]
            ca = (authority[0] or {}).get("data") if isinstance(authority, list) and authority else None
            instances.add(GkeConnection.instance_of(before.get("endpoint") or "", ca or ""))
    return instances.pop() if len(instances) == 1 else None


def _deleted_names(plan: dict, resource_type: str) -> set[str]:
    """The ``name`` of each ``resource_type`` the plan deletes (from its prior state)."""
    names = set()
    for change in (plan or {}).get("resource_changes") or []:
        detail = change.get("change") or {}
        if change.get("type") == resource_type and "delete" in (detail.get("actions") or []):
            names.add(((detail.get("before") or {}).get("name")) or "")
    return names


_RESTORE = (
    "Nothing was changed. Restore the role at its recorded name and path with operator credentials, verify it, "
    "and plan again (docs/operations/aws-permissions-reconcile.md, 'A deleted cluster or node role')."
)


async def _require_role_dependencies(state: dict, paths: dict[str, dict[str, str]]) -> None:
    """Every role an EKS cluster or node group in state uses must exist at its recorded ARN.

    Driven by the dependents' recorded ARNs (role_arn, node_role_arn), not by the roles' own state
    entries or paths: if Terraform had to create the role, its ARN would be unknown until apply and
    the plan would replace the cluster or node groups even at the same path (plan 04B).
    """
    import asyncio

    from app.adapters.eks_control_plane import aws
    from app.exceptions import ValidationError

    for name, (recorded, users) in _role_dependents(state).items():
        used_by = ", ".join(users)
        try:
            live = await asyncio.to_thread(aws.role_arn, name)
        except Exception as exc:
            raise ValidationError(
                f"The backend could not read the IAM role {name}, which {used_by} use(s) ({exc}). "
                "Nothing was changed; check the app's IAM read access and retry."
            ) from exc
        if live is None:
            raise ValidationError(
                f"The IAM role {name} (recorded ARN {recorded}) no longer exists in AWS, and {used_by} use(s) that "
                f"ARN. Recreating the role would give the plan a new ARN and replace them. {_RESTORE}"
            )
        if live != recorded:
            raise ValidationError(
                f"The IAM role {name} now has the ARN {live}, but {used_by} use(s) the recorded ARN {recorded}. "
                f"Applying would replace them. {_RESTORE}"
            )
        if name not in paths["roles"]:
            raise ValidationError(
                f"The IAM role {name} (ARN {recorded}), which {used_by} use(s), is not in the compute state, so "
                "Terraform would plan a new role and replace them. Nothing was changed; the compute state needs an "
                "operator review (docs/operations/aws-permissions-reconcile.md, 'A deleted cluster or node role')."
            )


async def _live_iam_paths(state: dict) -> dict[str, dict[str, str]]:
    """Role and instance-profile paths from state, dropping legacy entries that no longer exist.

    Roles an EKS cluster or node group uses are checked first and must exist at their recorded ARN
    (``_require_role_dependencies``). Any other role or profile outside /bioaf/ keeps its path only
    while it exists: one deleted in AWS but still in the (unrefreshed) state is recreated under
    /bioaf/, the only path the app may create in. A lookup that fails for any other reason stops
    the run rather than guessing (plan 04B).
    """
    import asyncio

    from app.adapters.eks_control_plane import aws
    from app.exceptions import ValidationError
    from app.platform.aws_installation import iam_paths_from_state

    paths = iam_paths_from_state(state)
    await _require_role_dependencies(state, paths)
    dependents = _role_dependents(state)
    lookups = {"roles": ("role", aws.role_exists), "profiles": ("instance profile", aws.instance_profile_exists)}
    for kind, (label, exists) in lookups.items():
        for name, path in list(paths[kind].items()):
            if path == NEW_ROLE_PATH or (kind == "roles" and name in dependents):
                continue
            try:
                live = await asyncio.to_thread(exists, name)
            except Exception as exc:
                raise ValidationError(
                    f"The backend could not check whether the IAM {label} {name} still exists ({exc}). "
                    "Nothing was changed; check the app's IAM read access and retry."
                ) from exc
            if not live:
                del paths[kind][name]
    return paths


def _refuse_role_arn_replacement(raw_plan: dict) -> None:
    """Refuse a plan that replaces a cluster or node group because its role ARN changes or is unknown.

    The pre-plan dependency check stops the known causes; this proves it on the plan itself. A node
    group replaced for any other reason (deliberate, reviewed maintenance) is not refused here.
    """
    from app.exceptions import ValidationError

    for change in raw_plan.get("resource_changes") or []:
        spec = _ROLE_ARN_DEPENDENTS.get(change.get("type"))
        body = change.get("change") or {}
        if spec is None or not {"delete", "create"} <= set(body.get("actions") or []):
            continue
        causes = {path[0] for path in body.get("replace_paths") or [] if path}
        if spec[0] in causes:
            raise ValidationError(
                f"This compute plan would replace {change.get('address')} because its IAM role ARN ({spec[0]}) "
                f"changes or is not known until apply. {_RESTORE}"
            )


# Resources whose role ARN cannot change in place: a new ARN replaces the resource (plan 04B).
_ROLE_ARN_DEPENDENTS = {
    "aws_eks_cluster": ("role_arn", "name", "EKS cluster"),
    "aws_eks_node_group": ("node_role_arn", "node_group_name", "node group"),
}


def _role_dependents(state: dict) -> dict[str, tuple[str, list[str]]]:
    """For each role an EKS cluster or node group in state uses: its recorded ARN and the users.

    One check for both kinds; deliberate node-group replacement for other reasons is unaffected.
    """
    found: dict[str, tuple[str, list[str]]] = {}
    for resource in state.get("resources") or []:
        spec = _ROLE_ARN_DEPENDENTS.get(resource.get("type"))
        if resource.get("mode") != "managed" or spec is None:
            continue
        arn_key, name_key, label = spec
        for instance in resource.get("instances") or []:
            attributes = instance.get("attributes") or {}
            arn = attributes.get(arn_key) or ""
            if ":role/" not in arn:
                continue
            user = f"{label} {attributes.get(name_key) or resource.get('name')}"
            found.setdefault(arn.rsplit("/", 1)[-1], (arn, []))[1].append(user)
    return found


class GcpTerraformCloud(TerraformCloud):
    """GCP column: delegates to the executor's existing GCP logic (behavior-

    preserving). Holds no GCP logic of its own yet; the executor still owns the
    GCS-state/SA-cred mechanics and this wraps them so both clouds route through
    one seam. Lazy imports avoid an import cycle with the executor.
    """

    def modules_dir(self) -> Path:
        return TERRAFORM_BASE / "modules"

    def config_keys(self) -> list[str]:
        return [
            "gcp_credentials_configured",
            "gcp_credential_source",
            "gcp_project_id",
            "gcp_region",
            "gcp_zone",
            "gcp_service_account_key",
            "gcp_service_account_email",
            "gcp_bootstrap_sa_email",
            "bioaf_app_sa_email",
            "org_slug",
            "deploy_suffix",
            "storage_stack_uid",
            "storage_bucket_markers",
            "compute_stack_uid",
            "terraform_initialized",
            "terraform_state_bucket",
            "backend_service_account_email",
            "k8s_pipeline_machine_type",
            "k8s_pipeline_max_nodes",
            "k8s_pipeline_use_spot",
            "k8s_pipeline_disk_size_gb",
            "k8s_pipeline_disk_type",
            "k8s_interactive_machine_type",
            "k8s_interactive_max_nodes",
        ]

    def postprocess_config(self, config: dict) -> dict:
        if config.get("gcp_credential_source", "vm_default") == "vm_default":
            target = config.get("gcp_bootstrap_sa_email") or config.get("gcp_service_account_email")
            if target:
                config["gcp_bootstrap_sa_email"] = target
        return config

    def write_tfvars(self, work_dir: Path, module_name: str, config: dict) -> dict:
        from app.services.terraform_executor import TerraformExecutor

        return TerraformExecutor._write_tfvars(work_dir, module_name, config)

    # GCP's k8s_* rows have always reached Terraform: a stored row is the desired value, with the
    # long-standing defaults when absent.

    def cluster_setting_keys(self) -> tuple[str, ...]:
        return ()

    def active_cluster_settings(self, rows: dict):
        from app.services import cluster_settings
        from app.services.cluster_catalog import catalog_for

        catalog = catalog_for("gcp")
        return cluster_settings.ActiveClusterSettings(
            provider="gcp",
            settings=cluster_settings.settings_from_rows(rows, catalog.defaults),
            catalog=catalog,
        )

    def normalize_cluster_edits(self, current, updates: dict) -> dict:
        from app.exceptions import UnprocessableError
        from app.services import cluster_settings

        disk_type = updates.get(cluster_settings.PIPELINE_DISK_TYPE)
        if disk_type is not None and disk_type not in current.catalog.disk_type_values():
            raise UnprocessableError(f"{disk_type} is not a GCE disk type. Choose pd-standard, pd-balanced or pd-ssd.")
        return dict(updates)

    def cluster_edit_rows(self, rows: dict, current, normalized: dict, *, operation_id: int | None) -> dict:
        from app.services import cluster_settings

        return {key: cluster_settings.wire_string(value) for key, value in normalized.items()}

    def state_bucket(self, config: dict) -> str | None:
        return config.get("terraform_state_bucket") or None

    def state_object_key(self, module_name: str) -> str:
        # The GCS backend stores the default workspace at <prefix>/default.tfstate; prefix == module.
        return f"{module_name}/default.tfstate"

    def lock_target(self, config: dict, module_name: str | None) -> LockTarget:
        module = require_module_name(module_name)
        project = identifier_value(config.get("gcp_project_id"))
        bucket = identifier_value(self.state_bucket(config))
        if not project or not bucket:
            raise LockTargetUnavailable(
                "The GCP project or Terraform state bucket is not recorded, so the state lock cannot be identified."
            )
        from app.services.terraform_lock import state_store

        lock_key = f"{module}/default.tflock"
        return LockTarget(
            provider="gcp",
            scope=project,
            bucket=bucket,
            module=module,
            workspace=DEFAULT_WORKSPACE,
            state_key=self.state_object_key(module),
            lock_key=lock_key,
            # Terraform's GCS lock records the lock object's own URL: the state store's URI for it.
            payload_path=state_store().build_uri(bucket, lock_key),
        )

    def backend_init_args(self, config: dict, module_name: str | None, local_backend: bool) -> list[str]:
        if local_backend:
            return ["-backend=false"]
        args: list[str] = []
        bucket = config.get("terraform_state_bucket")
        if bucket:
            args.append(f"-backend-config=bucket={bucket}")
        if module_name:
            args.append(f"-backend-config=prefix={module_name}")
        return args

    async def build_provider_env(self, config: dict) -> tuple[dict, Callable[[], Awaitable[None]]]:
        # The credentials seam owns the child's authentication (the injector's temp key or impersonation env).
        from app.adapters.credentials import create_credentials_provider

        return await create_credentials_provider("gcp").build_subprocess_env(config)

    def is_configured(self, config: dict) -> bool:
        return config.get("gcp_credentials_configured", "false") == "true"

    def not_configured_message(self) -> str:
        return "GCP credentials are not configured. Configure GCP settings before bootstrapping."


def get_terraform_cloud(cloud_provider: str | None) -> TerraformCloud:
    """Resolve the TerraformCloud for ``cloud_provider`` (None / "gcp" -> GCP)."""
    if cloud_provider == "aws":
        return AwsTerraformCloud()
    return GcpTerraformCloud()
