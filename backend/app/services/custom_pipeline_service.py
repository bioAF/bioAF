import copy
import json
import posixpath
import logging
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.adapters.job_specs import CustomCommandJobSpec, EnvVar, InitStep, VolumeMount
from app.adapters.registry import get_compute_adapter
from app.exceptions import ConflictError, NotFoundError, StateError, ValidationError
from app.models.custom_pipeline import CustomPipeline
from app.models.custom_pipeline_variable import CustomPipelineVariable
from app.models.custom_pipeline_version import CustomPipelineVersion
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.experiment import Experiment
from app.models.file import File
from app.models.github_repo import GitHubRepo
from app.models.pipeline_catalog_entry import PipelineCatalogEntry
from app.models.pipeline_run import PipelineRun
from app.models.pipeline_run_input_file import PipelineRunInputFile
from app.models.project import Project
from app.platform.shell_args import absolute_path, safe_relative_path, shell_word
from app.schemas.custom_pipeline import (
    CustomPipelineCreateRequest,
    CustomPipelineLaunchRequest,
    CustomPipelineUpdateRequest,
    CustomPipelineVariableValue,
    CustomPipelineVersionCreateRequest,
)
from app.services.audit_service import log_action
from app.services.custom_pipeline_resources import check_fits_head_pool
from app.services.event_types import PIPELINE_FAILED, PIPELINE_STARTED
from app.services.launch_outcome import mark_submission_failed, record_submission_accepted
from app.services.post_commit_events import defer_event
from app.services.quota_service import QuotaService
from app import runtime

logger = logging.getLogger("bioaf.custom_pipeline")


VALID_CODE_SOURCE_TYPES = ("github_repo", "code_blob", "inline")
PARAM_NAME_SANITIZER = re.compile(r"[^A-Z0-9]")
# Upper bound on ids named in one cascade diagnostic line.
_CASCADE_SKIP_LOG_LIMIT = 20


def _slugify(name: str) -> str:
    """Lowercase, replace spaces with hyphens, strip special chars, truncate to 100."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"[\s-]+", "-", slug)
    slug = slug.strip("-")
    return slug[:100]


def _check_unique_variable_names(variables: list) -> None:
    """Each variable reaches the job as one PARAM_<NAME> and one params.json key, so names must differ."""
    seen: set[str] = set()
    for var in variables:
        if var.variable_name in seen:
            raise ValidationError(
                f'Each variable needs its own name, and "{var.variable_name}" is used more than once. '
                "Rename or remove one of them."
            )
        seen.add(var.variable_name)


_ENVIRONMENT_NOT_READY: dict[str, str] = {
    "draft": (
        "This pipeline's environment has not been built yet. Build it from Pipeline Templates, then launch again."
    ),
    "building": "This pipeline's environment is still building. Launch again once its build has finished.",
    "failed": (
        "This pipeline's environment did not build, so it cannot run. Rebuild it from Pipeline Templates, "
        "then launch again."
    ),
}


class CustomPipelineService:
    @staticmethod
    async def _generate_unique_pipeline_key(session: AsyncSession, org_id: int, name: str) -> str:
        base = _slugify(name)
        if not base:
            base = "pipeline"
        candidate = base
        suffix = 2
        while True:
            pipeline_existing = await session.execute(
                select(CustomPipeline).where(
                    CustomPipeline.organization_id == org_id,
                    CustomPipeline.pipeline_key == candidate,
                )
            )
            catalog_existing = await session.execute(
                select(PipelineCatalogEntry).where(
                    PipelineCatalogEntry.organization_id == org_id,
                    PipelineCatalogEntry.pipeline_key == candidate,
                )
            )
            if pipeline_existing.scalar_one_or_none() is None and catalog_existing.scalar_one_or_none() is None:
                return candidate
            candidate = f"{base}-{suffix}"[:100]
            suffix += 1

    @staticmethod
    async def create_pipeline(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        data: CustomPipelineCreateRequest,
    ) -> CustomPipeline:
        pipeline_key = await CustomPipelineService._generate_unique_pipeline_key(session, org_id, data.name)

        pipeline = CustomPipeline(
            organization_id=org_id,
            name=data.name,
            description=data.description,
            pipeline_key=pipeline_key,
            created_by_user_id=user_id,
        )
        session.add(pipeline)
        await session.flush()

        catalog_entry = PipelineCatalogEntry(
            organization_id=org_id,
            pipeline_key=pipeline_key,
            name=data.name,
            description=data.description,
            source_type="custom",
            custom_pipeline_id=pipeline.id,
            is_builtin=False,
            enabled=True,
        )
        session.add(catalog_entry)
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="custom_pipeline",
            entity_id=pipeline.id,
            action="create",
            details={"name": data.name, "pipeline_key": pipeline_key},
        )
        return pipeline

    @staticmethod
    async def list_pipelines(session: AsyncSession, org_id: int) -> list[CustomPipeline]:
        result = await session.execute(
            select(CustomPipeline)
            .where(CustomPipeline.organization_id == org_id)
            .options(selectinload(CustomPipeline.created_by))
            .order_by(CustomPipeline.name)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_pipeline(session: AsyncSession, org_id: int, pipeline_id: int) -> CustomPipeline | None:
        result = await session.execute(
            select(CustomPipeline)
            .where(
                CustomPipeline.id == pipeline_id,
                CustomPipeline.organization_id == org_id,
            )
            .options(
                selectinload(CustomPipeline.versions).selectinload(CustomPipelineVersion.variables),
                selectinload(CustomPipeline.created_by),
            )
        )
        pipeline = result.scalar_one_or_none()
        if pipeline is not None:
            pipeline.versions.sort(key=lambda v: v.version_number, reverse=True)
        return pipeline

    @staticmethod
    async def _get_pipeline_unscoped(session: AsyncSession, org_id: int, pipeline_id: int) -> CustomPipeline | None:
        result = await session.execute(
            select(CustomPipeline).where(
                CustomPipeline.id == pipeline_id,
                CustomPipeline.organization_id == org_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def update_pipeline(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        pipeline_id: int,
        data: CustomPipelineUpdateRequest,
    ) -> CustomPipeline:
        pipeline = await CustomPipelineService._get_pipeline_unscoped(session, org_id, pipeline_id)
        if pipeline is None:
            raise NotFoundError("Custom pipeline not found")

        previous = {"name": pipeline.name, "description": pipeline.description}
        updates: dict = {}

        if data.name is not None and data.name != pipeline.name:
            pipeline.name = data.name
            updates["name"] = data.name
        if data.description is not None and data.description != pipeline.description:
            pipeline.description = data.description
            updates["description"] = data.description

        if updates:
            catalog_result = await session.execute(
                select(PipelineCatalogEntry).where(
                    PipelineCatalogEntry.organization_id == org_id,
                    PipelineCatalogEntry.custom_pipeline_id == pipeline.id,
                )
            )
            catalog_entry = catalog_result.scalar_one_or_none()
            if catalog_entry is not None:
                if "name" in updates:
                    catalog_entry.name = updates["name"]
                if "description" in updates:
                    catalog_entry.description = updates["description"]

            await session.flush()

            await log_action(
                session,
                user_id=user_id,
                entity_type="custom_pipeline",
                entity_id=pipeline.id,
                action="update",
                details=updates,
                previous_value={k: previous[k] for k in updates},
            )
        return pipeline

    @staticmethod
    async def delete_pipeline(session: AsyncSession, org_id: int, user_id: int, pipeline_id: int) -> None:
        pipeline = await CustomPipelineService._get_pipeline_unscoped(session, org_id, pipeline_id)
        if pipeline is None:
            raise NotFoundError("Custom pipeline not found")

        catalog_result = await session.execute(
            select(PipelineCatalogEntry).where(
                PipelineCatalogEntry.organization_id == org_id,
                PipelineCatalogEntry.custom_pipeline_id == pipeline.id,
            )
        )
        catalog_entry = catalog_result.scalar_one_or_none()
        if catalog_entry is not None:
            catalog_entry.enabled = False
            await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="custom_pipeline",
            entity_id=pipeline.id,
            action="delete",
            details={"pipeline_key": pipeline.pipeline_key, "name": pipeline.name},
        )

    @staticmethod
    async def create_version(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        pipeline_id: int,
        data: CustomPipelineVersionCreateRequest,
    ) -> CustomPipelineVersion:
        pipeline = await CustomPipelineService._get_pipeline_unscoped(session, org_id, pipeline_id)
        if pipeline is None:
            raise NotFoundError("Custom pipeline not found")

        if data.code_source_type not in VALID_CODE_SOURCE_TYPES:
            raise ValidationError(f"Invalid code_source_type: {data.code_source_type}")

        if not data.entrypoint_command or not data.entrypoint_command.strip():
            raise ValidationError("entrypoint_command must not be empty")

        check_fits_head_pool(data.cpu_request, data.memory_request)
        _check_unique_variable_names(data.variables)

        if data.log_file_path is not None and not data.log_file_path.startswith("/outputs/"):
            raise ValidationError("log_file_path must start with /outputs/")

        if data.code_source_type == "github_repo":
            if data.github_repo_id is None:
                raise ValidationError("github_repo_id is required when code_source_type is 'github_repo'")
            repo_result = await session.execute(
                select(GitHubRepo).where(
                    GitHubRepo.id == data.github_repo_id,
                    GitHubRepo.organization_id == org_id,
                )
            )
            if repo_result.scalar_one_or_none() is None:
                raise ValidationError("github_repo_id is not valid for this organization")
        else:
            if not data.code_content:
                raise ValidationError(f"code_content is required when code_source_type is '{data.code_source_type}'")

        # Foreign and nonexistent ids get the same answer, before any write.
        env_version_result = await session.execute(
            select(EnvironmentVersion)
            .join(Environment, EnvironmentVersion.environment_id == Environment.id)
            .where(
                EnvironmentVersion.id == data.environment_version_id,
                Environment.organization_id == pipeline.organization_id,
            )
        )
        env_version = env_version_result.scalar_one_or_none()
        if env_version is None:
            raise ValidationError("environment_version_id is not valid")
        if env_version.status != "ready":
            raise StateError(f"Environment version must have status 'ready', got '{env_version.status}'")

        max_result = await session.execute(
            select(func.coalesce(func.max(CustomPipelineVersion.version_number), 0)).where(
                CustomPipelineVersion.custom_pipeline_id == pipeline.id
            )
        )
        next_version_number = (max_result.scalar() or 0) + 1

        version = CustomPipelineVersion(
            custom_pipeline_id=pipeline.id,
            version_number=next_version_number,
            code_source_type=data.code_source_type,
            github_repo_id=data.github_repo_id if data.code_source_type == "github_repo" else None,
            code_content=data.code_content if data.code_source_type != "github_repo" else None,
            entrypoint_command=data.entrypoint_command,
            environment_version_id=data.environment_version_id,
            cpu_request=data.cpu_request,
            memory_request=data.memory_request,
            log_file_path=data.log_file_path,
            version_trigger="user",
            status="active",
            created_by_user_id=user_id,
            qc_template=data.qc_template,
            qc_config_json=data.qc_config_json,
        )
        session.add(version)
        await session.flush()

        for var in data.variables:
            session.add(
                CustomPipelineVariable(
                    custom_pipeline_version_id=version.id,
                    variable_name=var.variable_name,
                    default_value=var.default_value,
                    variable_type=var.variable_type,
                    reference_category=var.reference_category,
                    is_required=var.is_required,
                )
            )
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="custom_pipeline_version",
            entity_id=version.id,
            action="create",
            details={
                "custom_pipeline_id": pipeline.id,
                "version_number": next_version_number,
                "code_source_type": data.code_source_type,
                "environment_version_id": data.environment_version_id,
            },
        )

        # Re-load with variables for return
        result = await session.execute(
            select(CustomPipelineVersion)
            .where(CustomPipelineVersion.id == version.id)
            .options(selectinload(CustomPipelineVersion.variables))
        )
        return result.scalar_one()

    @staticmethod
    async def list_versions(session: AsyncSession, org_id: int, pipeline_id: int) -> list[CustomPipelineVersion]:
        pipeline = await CustomPipelineService._get_pipeline_unscoped(session, org_id, pipeline_id)
        if pipeline is None:
            raise NotFoundError("Custom pipeline not found")

        result = await session.execute(
            select(CustomPipelineVersion)
            .where(CustomPipelineVersion.custom_pipeline_id == pipeline.id)
            .options(selectinload(CustomPipelineVersion.variables))
            .order_by(CustomPipelineVersion.version_number.desc())
        )
        return list(result.scalars().all())

    @staticmethod
    async def handle_environment_build_completed(payload: dict[str, Any]) -> None:
        """Event subscriber: cascade new pipeline versions when a pipeline environment is rebuilt."""
        if payload.get("environment_type") != "pipeline":
            return

        environment_id = payload.get("environment_id")
        environment_version_id = payload.get("environment_version_id")
        if environment_id is None or environment_version_id is None:
            logger.warning("ENVIRONMENT_BUILD_COMPLETED missing required fields: %s", payload)
            return

        from app.database import async_session_factory

        async with async_session_factory() as session:
            await CustomPipelineService.cascade_pipeline_versions(
                session,
                environment_id=int(environment_id),
                environment_version_id=int(environment_version_id),
            )
            await session.commit()

    @staticmethod
    async def cascade_pipeline_versions(
        session: AsyncSession,
        environment_id: int,
        environment_version_id: int,
    ) -> list[CustomPipelineVersion]:
        """Create cascade versions of all pipelines whose latest active version uses this environment.

        Only pipelines in the environment's own organization cascade, and only when the
        target environment version belongs to ``environment_id``. Ownership comes from
        persisted rows, never from the event payload.

        Returns the list of newly created cascade versions.
        """
        target_result = await session.execute(
            select(EnvironmentVersion, Environment.organization_id)
            .join(Environment, EnvironmentVersion.environment_id == Environment.id)
            .where(EnvironmentVersion.id == environment_version_id)
        )
        target_row = target_result.one_or_none()
        if target_row is None:
            logger.warning(
                "Cascade skipped: reason=target_missing environment_id=%d environment_version_id=%d",
                environment_id,
                environment_version_id,
            )
            return []
        new_env_version, organization_id = target_row
        if new_env_version.environment_id != environment_id:
            logger.warning(
                "Cascade skipped: reason=target_not_in_environment environment_id=%d environment_version_id=%d",
                environment_id,
                environment_version_id,
            )
            return []

        max_active_subq = (
            select(
                CustomPipelineVersion.custom_pipeline_id.label("pipeline_id"),
                func.max(CustomPipelineVersion.version_number).label("max_v"),
            )
            .where(CustomPipelineVersion.status == "active")
            .group_by(CustomPipelineVersion.custom_pipeline_id)
            .subquery()
        )

        affected_result = await session.execute(
            select(CustomPipelineVersion, CustomPipeline.organization_id)
            .join(CustomPipeline, CustomPipelineVersion.custom_pipeline_id == CustomPipeline.id)
            .join(EnvironmentVersion, CustomPipelineVersion.environment_version_id == EnvironmentVersion.id)
            .join(
                max_active_subq,
                and_(
                    CustomPipelineVersion.custom_pipeline_id == max_active_subq.c.pipeline_id,
                    CustomPipelineVersion.version_number == max_active_subq.c.max_v,
                ),
            )
            .where(
                EnvironmentVersion.environment_id == environment_id,
                CustomPipelineVersion.status == "active",
            )
            .options(selectinload(CustomPipelineVersion.variables))
        )
        affected_versions: list[CustomPipelineVersion] = []
        foreign_version_ids: list[int] = []
        for version, pipeline_org_id in affected_result.unique().all():
            if pipeline_org_id == organization_id:
                affected_versions.append(version)
            else:
                foreign_version_ids.append(version.id)
        if foreign_version_ids:
            logger.warning(
                "Cascade skipped %d pipeline version(s): reason=organization_mismatch environment_id=%d "
                "environment_version_id=%d source_version_ids=%s",
                len(foreign_version_ids),
                environment_id,
                environment_version_id,
                sorted(foreign_version_ids)[:_CASCADE_SKIP_LOG_LIMIT],
            )

        cascade_user_id = new_env_version.created_by_user_id

        created: list[CustomPipelineVersion] = []
        for source in affected_versions:
            if source.environment_version_id == environment_version_id:
                continue

            max_v_result = await session.execute(
                select(func.coalesce(func.max(CustomPipelineVersion.version_number), 0)).where(
                    CustomPipelineVersion.custom_pipeline_id == source.custom_pipeline_id
                )
            )
            next_version_number = (max_v_result.scalar() or 0) + 1

            cascade_version = CustomPipelineVersion(
                custom_pipeline_id=source.custom_pipeline_id,
                version_number=next_version_number,
                code_source_type=source.code_source_type,
                github_repo_id=source.github_repo_id,
                code_content=source.code_content,
                entrypoint_command=source.entrypoint_command,
                environment_version_id=environment_version_id,
                cpu_request=source.cpu_request,
                memory_request=source.memory_request,
                log_file_path=source.log_file_path,
                version_trigger="environment_cascade",
                status="active",
                created_by_user_id=cascade_user_id,
                qc_template=source.qc_template,
                qc_config_json=copy.deepcopy(source.qc_config_json),
            )
            session.add(cascade_version)
            await session.flush()

            for var in source.variables:
                session.add(
                    CustomPipelineVariable(
                        custom_pipeline_version_id=cascade_version.id,
                        variable_name=var.variable_name,
                        default_value=var.default_value,
                        variable_type=var.variable_type,
                        reference_category=var.reference_category,
                        is_required=var.is_required,
                    )
                )
            await session.flush()

            await log_action(
                session,
                user_id=cascade_user_id,
                entity_type="custom_pipeline_version",
                entity_id=cascade_version.id,
                action="cascade_create",
                details={
                    "custom_pipeline_id": source.custom_pipeline_id,
                    "source_version_id": source.id,
                    "source_version_number": source.version_number,
                    "new_version_number": next_version_number,
                    "environment_version_id": environment_version_id,
                },
            )
            created.append(cascade_version)

        return created

    @staticmethod
    async def deprecate_version(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        pipeline_id: int,
        version_id: int,
    ) -> CustomPipelineVersion:
        pipeline = await CustomPipelineService._get_pipeline_unscoped(session, org_id, pipeline_id)
        if pipeline is None:
            raise NotFoundError("Custom pipeline not found")

        result = await session.execute(
            select(CustomPipelineVersion).where(
                CustomPipelineVersion.id == version_id,
                CustomPipelineVersion.custom_pipeline_id == pipeline.id,
            )
        )
        version = result.scalar_one_or_none()
        if version is None:
            raise NotFoundError("Custom pipeline version not found")

        previous_status = version.status
        version.status = "deprecated"
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="custom_pipeline_version",
            entity_id=version.id,
            action="deprecate",
            details={"version_number": version.version_number},
            previous_value={"status": previous_status},
        )
        return version

    # --- Launch orchestration ---

    @staticmethod
    async def launch_run(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        data: CustomPipelineLaunchRequest,
        *,
        pipeline_id: int | None = None,
    ) -> PipelineRun:
        """Launch a custom pipeline run. Implements spec-launch-orchestration.md.

        ``pipeline_id``, when given, is the pipeline the caller addressed (the
        launch URL's); the version must belong to it.
        """
        runtime.require_admission("pipeline launch")
        if data.experiment_id is None and data.project_id is None:
            raise ValidationError("Either experiment_id or project_id must be provided")

        # 1. Validate pipeline version
        version_result = await session.execute(
            select(CustomPipelineVersion)
            .where(CustomPipelineVersion.id == data.version_id)
            .options(
                selectinload(CustomPipelineVersion.variables),
                selectinload(CustomPipelineVersion.custom_pipeline),
                selectinload(CustomPipelineVersion.environment_version),
                selectinload(CustomPipelineVersion.github_repo),
            )
        )
        version = version_result.scalar_one_or_none()
        if version is None:
            raise ValidationError(f"Pipeline version {data.version_id} not found")

        pipeline = version.custom_pipeline
        # 2. Validate the version and its environment
        image_uri = CustomPipelineService.check_launchable(version, org_id, pipeline_id)

        # 3. Validate experiment / project / inputs
        experiment: Experiment | None = None
        if data.experiment_id is not None:
            exp_result = await session.execute(
                select(Experiment).where(
                    Experiment.id == data.experiment_id,
                    Experiment.organization_id == org_id,
                )
            )
            experiment = exp_result.scalar_one_or_none()
            if experiment is None:
                raise ValidationError(f"Experiment {data.experiment_id} not found")

        project: Project | None = None
        if data.project_id is not None:
            proj_result = await session.execute(
                select(Project).where(
                    Project.id == data.project_id,
                    Project.organization_id == org_id,
                )
            )
            project = proj_result.scalar_one_or_none()
            if project is None:
                raise ValidationError(f"Project {data.project_id} not found")

        input_files: list[File] = []
        if data.input_file_ids:
            file_result = await session.execute(select(File).where(File.id.in_(data.input_file_ids)))
            found = {f.id: f for f in file_result.scalars().all()}
            for fid in data.input_file_ids:
                f = found.get(fid)
                if not f or f.organization_id != org_id:
                    raise ValidationError(f"File {fid} not found or not accessible")
                input_files.append(f)

        # 4. Validate and resolve variables
        resolved_variables = CustomPipelineService.resolve_variables(version.variables, data.variables)

        # Build name/path context for input files (for staging + manifest)
        from app.services.notebook_service import _build_relative_path, _resolve_input_file_context

        files_by_id = {f.id: f for f in input_files}
        name_cache = (
            await _resolve_input_file_context(session, files_by_id)
            if files_by_id
            else {
                "projects": {},
                "experiments": {},
                "pipelines": {},
                "file_samples": {},
            }
        )

        file_specs: list[dict] = []
        for f in input_files:
            rel_path = _build_relative_path(f, name_cache)
            sample_id, sample_name = CustomPipelineService._lookup_sample_for_file(name_cache, f.id)
            file_specs.append(
                {
                    "file_id": f.id,
                    "filename": f.filename,
                    "relative_path": rel_path,
                    "gcs_uri": f.storage_uri,
                    "project_id": f.project_id,
                    "project_name": name_cache["projects"].get(f.project_id) if f.project_id else None,
                    "experiment_id": f.experiment_id,
                    "experiment_name": name_cache["experiments"].get(f.experiment_id) if f.experiment_id else None,
                    "sample_id": sample_id,
                    "sample_name": sample_name,
                }
            )

        # 5. Build input staging commands
        stage_commands = CustomPipelineService._build_stage_commands(file_specs)

        # 6. Generate manifest payload (pipeline_run_id is filled in after run is created)
        manifest_payload = {
            "files": [
                {
                    "file_id": fs["file_id"],
                    "filename": fs["filename"],
                    "relative_path": fs["relative_path"],
                    "project_id": fs["project_id"],
                    "project_name": fs["project_name"],
                    "experiment_id": fs["experiment_id"],
                    "experiment_name": fs["experiment_name"],
                    "sample_id": fs["sample_id"],
                    "sample_name": fs["sample_name"],
                }
                for fs in file_specs
            ],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "pipeline_run_id": None,
        }

        # 7. params.json content from resolved variables
        params_payload = dict(resolved_variables)

        # 8. Code init containers + 9. working directory + ssh key
        ssh_private_key: str | None = None
        code_init_containers: list[InitStep] = []
        has_code_dir = True

        if version.code_source_type == "github_repo":
            repo = version.github_repo
            if repo is None:
                raise ValidationError("github_repo not found for version")
            ssh_private_key = await CustomPipelineService._fetch_ssh_private_key(session, user_id)
            from app.platform.git_trust import trust_for_repositories

            git_trust = await trust_for_repositories(session, [repo.git_ssh_url])
            code_init_containers.append(
                CustomPipelineService._build_git_clone_init(repo, known_hosts=git_trust.known_hosts)
            )
            working_dir = f"/code/{repo.display_name}"
        elif version.code_source_type == "code_blob":
            content = version.code_content or ""
            code_init_containers.append(CustomPipelineService._build_write_code_init(content))
            working_dir = "/code"
        elif version.code_source_type == "inline":
            has_code_dir = False
            working_dir = "/data"
        else:
            raise ValidationError(f"Unknown code_source_type: {version.code_source_type}")

        # 11. Build PARAM_* env vars
        extra_env = tuple(
            EnvVar(name=f"PARAM_{PARAM_NAME_SANITIZER.sub('_', name.upper())}", value=str(value))
            for name, value in resolved_variables.items()
        )

        # 12. Check quota
        allowed, message = await QuotaService.check_quota(session, user_id, estimated_hours=1.0, isolate_denial=True)
        if not allowed:
            raise ConflictError(f"Quota exceeded: {message}")

        # 13. Create PipelineRun
        run = PipelineRun(
            organization_id=org_id,
            experiment_id=data.experiment_id,
            project_id=data.project_id,
            submitted_by_user_id=user_id,
            pipeline_name=pipeline.name,
            pipeline_key=pipeline.pipeline_key,
            pipeline_version=str(version.version_number),
            parameters_json=resolved_variables,
            input_files_json=[f.id for f in input_files],
            custom_pipeline_version_id=version.id,
            status="pending",
        )
        session.add(run)
        await session.flush()

        # The run's one output location, the same one the monitor collects from and registration
        # reads (nothing the caller supplied names it). A cloud install with no results store is
        # refused here, before submission: the caller does not commit, so no run is recorded.
        from app.adapters.registry import get_storage_adapter
        from app.services.run_output_location_service import RunOutputLocationService

        storage = get_storage_adapter()
        output_uri = await RunOutputLocationService.authorized_uri(session, run, storage)

        # 14. Link input files
        for f in input_files:
            session.add(PipelineRunInputFile(pipeline_run_id=run.id, file_id=f.id))
        await session.flush()

        # Now substitute run_id into manifest + entrypoint wrapper
        manifest_payload["pipeline_run_id"] = run.id
        manifest_init = CustomPipelineService._build_write_manifest_init(manifest_payload)
        params_init = CustomPipelineService._build_write_params_init(params_payload)

        wrapped_command = CustomPipelineService._build_entrypoint_wrapper(
            entrypoint_command=version.entrypoint_command,
            output_uri=output_uri,
        )

        # 15. Build job spec and submit
        job_spec = CustomCommandJobSpec(
            run_id=run.id,
            pipeline_name=pipeline.name,
            container_image=image_uri,
            command=("/bin/sh", "-c", wrapped_command),
            stage_commands=tuple(stage_commands),
            has_outputs_dir=True,
            has_code_dir=has_code_dir,
            extra_init_containers=(manifest_init, params_init, *code_init_containers),
            ssh_private_key=ssh_private_key,
            cpu_request=version.cpu_request,
            memory_request=version.memory_request,
            extra_env=extra_env,
            working_dir=working_dir,
            experiment_id=data.experiment_id,
            project_id=data.project_id,
        )

        # A provider that raises is treated as having refused the job. That is not always true:
        # an error after the API accepted it (a timeout reading the response, say) leaves a job
        # running with this run marked failed. Nothing reconciles that today; see the module notes
        # in launch_outcome.
        try:
            job_result = await get_compute_adapter().submit_job(job_spec)
        except Exception as e:
            mark_submission_failed(run, e, logger)
            await session.flush()
        else:
            record_submission_accepted(run, job_result)
            await session.flush()

        # 16. Audit, and announce the outcome once the caller commits it
        submitted = run.status == "running"
        if submitted:
            defer_event(
                session,
                PIPELINE_STARTED,
                {
                    "event_type": PIPELINE_STARTED,
                    "org_id": org_id,
                    "user_id": user_id,
                    "target_user_id": user_id,
                    "entity_type": "pipeline_run",
                    "entity_id": run.id,
                    "title": f"Custom pipeline '{pipeline.name}' started",
                    "message": f"Run {run.id} submitted",
                    "summary": f"Custom pipeline '{pipeline.name}' run {run.id} started",
                },
            )
        else:
            defer_event(
                session,
                PIPELINE_FAILED,
                {
                    "event_type": PIPELINE_FAILED,
                    "org_id": org_id,
                    "user_id": user_id,
                    "target_user_id": user_id,
                    "entity_type": "pipeline_run",
                    "entity_id": run.id,
                    "title": f"Custom pipeline '{pipeline.name}' failed to launch",
                    "message": run.error_message,
                    "severity": "critical",
                    "summary": f"Custom pipeline run {run.id} failed to launch",
                },
            )

        await log_action(
            session,
            user_id=user_id,
            entity_type="pipeline_run",
            entity_id=run.id,
            action="launch",
            details={
                "pipeline_id": pipeline.id,
                "custom_pipeline_version_id": version.id,
                "version_number": version.version_number,
                "experiment_id": data.experiment_id,
                "project_id": data.project_id,
                "input_file_count": len(input_files),
                "status": run.status,
            },
        )

        # 17. Advance experiment status, only for a run the provider accepted
        if submitted and data.experiment_id is not None and experiment is not None:
            try:
                from app.services.experiment_service import ExperimentService

                await ExperimentService.update_status(
                    session,
                    data.experiment_id,
                    org_id,
                    user_id,
                    "processing",
                )
            except Exception as e:
                logger.warning("Could not advance experiment status: %s", e)

        return run

    # --- Reproduction ---

    @staticmethod
    async def reproduce_run(session: AsyncSession, original: PipelineRun, org_id: int, user_id: int) -> PipelineRun:
        """Relaunch a custom run as it was recorded: its version, variables, inputs and context.

        ``original`` must already have passed the caller's Organization check. Everything here
        refuses before a run is created or a job submitted; the launcher's own checks (version
        active, environment ready, experiment/project/files in this Organization) run before it
        creates anything, too.
        """
        from app.services.recorded_inputs import recorded_input_ids, unavailable_inputs

        input_ids = await recorded_input_ids(session, original, links_required=True)

        variables = original.parameters_json
        if not isinstance(variables, dict) or not all(isinstance(v, str) for v in variables.values()):
            raise ValidationError("This run cannot be reproduced: its recorded variable values are unreadable.")

        missing = await unavailable_inputs(session, org_id, input_ids)
        if missing:
            raise ValidationError(
                "This run cannot be reproduced: input files it used are no longer available (file IDs: "
                f"{', '.join(map(str, missing))}). bioAF does not substitute other files."
            )

        # The launcher checks the version too, but in launch words; checked here first so the refusal
        # says it is the reproduction that cannot go ahead.
        version = (
            await session.execute(
                select(CustomPipelineVersion)
                .where(CustomPipelineVersion.id == original.custom_pipeline_version_id)
                .options(
                    selectinload(CustomPipelineVersion.custom_pipeline),
                    selectinload(CustomPipelineVersion.environment_version),
                )
            )
        ).scalar_one_or_none()
        if version is None:
            raise ValidationError("This run cannot be reproduced: the pipeline version it ran no longer exists.")
        try:
            CustomPipelineService.check_launchable(version, org_id, None)
        except (StateError, ValidationError) as refused:
            reason = str(refused)
            raise type(refused)(f"This run cannot be reproduced: {reason[:1].lower()}{reason[1:]}") from refused

        return await CustomPipelineService.launch_run(
            session,
            org_id,
            user_id,
            CustomPipelineLaunchRequest(
                version_id=original.custom_pipeline_version_id,
                experiment_id=original.experiment_id,
                project_id=original.project_id,
                input_file_ids=input_ids,
                variables=[
                    CustomPipelineVariableValue(variable_name=name, variable_value=value)
                    for name, value in variables.items()
                ],
            ),
        )

    # --- Launch helpers ---

    @staticmethod
    def check_launchable(version: CustomPipelineVersion, org_id: int, pipeline_id: int | None) -> str:
        """Whether ``version`` may be launched in ``org_id``; returns its environment's image.

        ``pipeline_id``, when given, is the pipeline the caller addressed. Refuses a version of
        another Organization or pipeline, a version that is not active, an environment that is
        missing or not built, and a resource request the pipeline-head pool cannot schedule. Each
        refusal says why in plain words; the technical state goes to the log.
        """
        pipeline = version.custom_pipeline
        if pipeline is None or pipeline.organization_id != org_id:
            raise ValidationError("Pipeline version does not belong to this organization")
        if pipeline_id is not None and pipeline.id != pipeline_id:
            raise ValidationError(f"Pipeline version {version.id} does not belong to this pipeline")
        if version.status != "active":
            logger.info("Custom version %s refused for launch: status %r", version.id, version.status)
            raise StateError(
                f"Version {version.version_number} of this pipeline is {version.status} and can no longer be "
                "launched. Choose an active version."
            )
        env_version = version.environment_version
        if env_version is None:
            logger.info("Custom version %s refused for launch: no environment version", version.id)
            raise ValidationError(
                "This pipeline version has no environment to run in. Create a new version with a pipeline template."
            )
        if env_version.status != "ready":
            logger.info(
                "Custom version %s refused for launch: environment version %s status %r",
                version.id,
                getattr(env_version, "id", None),
                env_version.status,
            )
            raise StateError(_ENVIRONMENT_NOT_READY.get(env_version.status, _ENVIRONMENT_NOT_READY["failed"]))
        check_fits_head_pool(version.cpu_request, version.memory_request)
        return env_version.image_uri or ""

    @staticmethod
    def resolve_variables(
        defined: list[CustomPipelineVariable],
        provided: list,
    ) -> dict[str, str]:
        defined_by_name = {v.variable_name: v for v in defined}
        provided_by_name: dict[str, str] = {}
        for entry in provided:
            if entry.variable_name not in defined_by_name:
                raise ValidationError(f"Unknown variable: {entry.variable_name}")
            earlier = provided_by_name.get(entry.variable_name)
            if earlier is not None and earlier != entry.variable_value:
                raise ValidationError(
                    f'Two different values were given for "{entry.variable_name}". Give it one value.'
                )
            provided_by_name[entry.variable_name] = entry.variable_value

        resolved: dict[str, str] = {}
        for name, var in defined_by_name.items():
            if name in provided_by_name:
                value = provided_by_name[name]
            elif var.default_value is not None:
                value = var.default_value
            elif var.is_required:
                raise ValidationError(f"Required variable missing: {name}")
            else:
                continue

            CustomPipelineService._validate_variable_type(name, value, var.variable_type)
            resolved[name] = value
        return resolved

    @staticmethod
    def _validate_variable_type(name: str, value: str, variable_type: str) -> None:
        if variable_type == "number":
            try:
                float(value)
            except ValueError:
                raise ValidationError(f"Variable '{name}' must be a number, got '{value}'")
        elif variable_type == "boolean":
            if value.lower() not in ("true", "false"):
                raise ValidationError(f"Variable '{name}' must be 'true' or 'false', got '{value}'")
        # "string" accepts any value

    @staticmethod
    def _lookup_sample_for_file(name_cache: dict, file_id: int) -> tuple[int | None, str | None]:
        sample_name = name_cache.get("file_samples", {}).get(file_id)
        return None, sample_name

    @staticmethod
    def _optional_auth(adapter, key_file: str) -> str:
        """The key-file activation, guarded so an absent key is a no-op instead of a fatal error.

        The compute adapter mounts ``key_file`` ONLY in ``service_account_key`` credential mode. Under
        Workload Identity (``vm_default``) and AWS IRSA it mounts nothing and the pod authenticates
        ambiently through its service account, which is what the cellxgene adapter's own comment
        describes. This service builds its shell before the adapter has decided, so it cannot ask, and
        running the activation unconditionally made the storage CLI exit 1 on the missing file: the
        stage-inputs init container died before copying a byte, and every custom-pipeline run on such
        a cluster failed. The Nextflow path guards on ``has_gcs_secret``; this one had no equivalent.

        Uses ``if``/``fi`` rather than ``[ -f x ] && cmd`` deliberately: the latter evaluates to 1 when
        the file is absent, which under the wrapper's ``set -e`` aborts the run it was meant to spare.
        """
        auth = adapter.cli_auth_command(key_file)
        if not auth:
            return ""
        # The key path is the adapter mount's fixed constant; checked absolute and plain so its
        # double quotes cannot carry data.
        if not re.fullmatch(r"/[A-Za-z0-9_./-]+", absolute_path(key_file)):
            raise ValueError(f"Unexpected key file path {key_file!r}")
        return f'if [ -f "{key_file}" ]; then {auth}; fi'

    @staticmethod
    def _build_stage_commands(file_specs: list[dict]) -> list[str]:
        # The cloud-specific staging CLI (auth + per-object copy) lives on the
        # storage adapter, selected by backend; the service names no CLI.
        commands: list[str] = []
        if not file_specs:
            return commands
        from app.adapters.registry import get_storage_adapter

        adapter = get_storage_adapter()
        auth = CustomPipelineService._optional_auth(adapter, "/secrets/gcp/key.json")
        if auth:
            commands.append(auth)
        for fs in file_specs:
            # Each URI and path is one literal argument (the adapter quotes them); a relative
            # path that would leave /data is refused before the run exists.
            rel = safe_relative_path(fs["relative_path"])
            copy = adapter.cli_copy_in(fs["gcs_uri"], f"/data/{rel}")
            dirname = posixpath.dirname(rel)
            if dirname:
                commands.append(f"mkdir -p {shell_word('/data/' + dirname)} && {copy}")
            else:
                commands.append(copy)
        return commands

    @staticmethod
    def _shell_escape_single(content: str) -> str:
        return content.replace("'", "'\\''")

    @staticmethod
    def _build_write_manifest_init(manifest_payload: dict) -> InitStep:
        manifest_json = json.dumps(manifest_payload)
        escaped = CustomPipelineService._shell_escape_single(manifest_json)
        return InitStep(
            name="write-manifest",
            image="alpine:3.19",
            command=("/bin/sh", "-c", f"printf '%s' '{escaped}' > /data/manifest.json"),
            mounts=(VolumeMount("data", "/data"),),
        )

    @staticmethod
    def _build_write_params_init(params_payload: dict) -> InitStep:
        params_json = json.dumps(params_payload)
        escaped = CustomPipelineService._shell_escape_single(params_json)
        return InitStep(
            name="write-params",
            image="alpine:3.19",
            command=("/bin/sh", "-c", f"printf '%s' '{escaped}' > /data/params.json"),
            mounts=(VolumeMount("data", "/data"),),
        )

    @staticmethod
    def _build_git_clone_init(repo: GitHubRepo, *, known_hosts: str | None = None) -> InitStep:
        """Clone over SSH verifying the server against shipped/approved keys (plan 03C), never a scan."""
        from app.platform.git_trust import GIT_CLIENT_IMAGE, STRICT_OPTIONS, github_known_hosts

        ssh_url = repo.git_ssh_url
        target = f"/code/{repo.display_name}"
        trusted = CustomPipelineService._shell_escape_single((known_hosts or github_known_hosts()).strip() + "\n")
        ssh_command = f"ssh {STRICT_OPTIONS.format(path='/root/.ssh/known_hosts')} -i /root/.ssh/id_rsa"
        clone_script = (
            "mkdir -p /root/.ssh && "
            "cp /secrets/ssh/id_rsa /root/.ssh/id_rsa && "
            "chmod 600 /root/.ssh/id_rsa && "
            f"printf '%s' '{trusted}' > /root/.ssh/known_hosts && "
            f"GIT_SSH_COMMAND='{ssh_command}' git clone '{ssh_url}' '{target}'"
        )
        return InitStep(
            name="clone-repo",
            image=GIT_CLIENT_IMAGE,
            command=("/bin/sh", "-c", clone_script),
            mounts=(VolumeMount("code", "/code"), VolumeMount("ssh-key", "/secrets/ssh", read_only=True)),
        )

    @staticmethod
    def _build_write_code_init(code_content: str) -> InitStep:
        escaped = CustomPipelineService._shell_escape_single(code_content)
        return InitStep(
            name="write-code",
            image="alpine:3.19",
            command=("/bin/sh", "-c", f"printf '%s' '{escaped}' > /code/script"),
            mounts=(VolumeMount("code", "/code"),),
        )

    @staticmethod
    def _build_entrypoint_wrapper(entrypoint_command: str, output_uri: str) -> str:
        """The entrypoint under an EXIT trap that copies ``/outputs`` to the run's output location.

        ``output_uri`` is ``RunOutputLocationService.authorized_uri`` for the run, passed through as
        is: the adapter owns auth, URI parsing and the recursive contents copy. A pipeline that failed
        keeps its own exit status; one that succeeded but whose outputs never reached storage exits
        1, so the run is not reported complete without them. There is no branch that skips the copy.
        """
        from app.adapters.registry import get_storage_adapter

        adapter = get_storage_adapter()
        auth = CustomPipelineService._optional_auth(adapter, "/secrets/gcp/key.json")
        copy_out = adapter.cli_copy_out_contents("/outputs", output_uri)
        sync_cmd = f"{auth} && {copy_out}" if auth else copy_out
        failed = shell_word(f"bioAF: pipeline outputs could not be copied to {output_uri}")
        body = (
            f'status=$?; {{ {sync_cmd}; }} || {{ echo {failed} >&2; [ "$status" -ne 0 ] || status=1; }}; exit "$status"'
        )
        # The trap body is one quoted word: the copy's own quoting cannot end it early.
        trap = f"trap {shell_word(body)} EXIT"
        # The entrypoint runs in a child shell, so an `exec` or an EXIT trap of its own cannot replace
        # the shell or trap that saves /outputs. This shell is the container's main process, which
        # Kubernetes signals to stop the pod. Where `setsid` exists (the conda pipeline base has it),
        # the child gets its own process group and TERM is forwarded to the whole group, so every
        # program of a pipeline or sequence gets it, not only the last. The child shell traps TERM to
        # stop after the step that is running finishes, with that step's status, so its shutdown
        # handling completes and no later step starts. This shell waits for the child's real status,
        # then saves. Without `setsid`, TERM goes to the child alone.
        script = "trap 'exit $?' TERM\n" + entrypoint_command + "\n"
        return (
            "#!/bin/sh\nset -e\n"
            + trap
            + "\nbioaf_child=\nbioaf_target=\n"
            + 'trap \'[ -z "$bioaf_target" ] || kill -TERM "$bioaf_target" 2>/dev/null || :\' TERM\n'
            + f"bioaf_script={shell_word(script)}\n"
            + "if command -v setsid >/dev/null 2>&1; then\n"
            + '  setsid /bin/sh -ec "$bioaf_script" &\n'
            + "  bioaf_child=$!\n"
            + '  bioaf_target="-$bioaf_child"\n'
            + "else\n"
            + '  /bin/sh -ec "$bioaf_script" &\n'
            + "  bioaf_child=$!\n"
            + '  bioaf_target="$bioaf_child"\n'
            + "fi\n"
            + "set +e\n"
            + 'wait "$bioaf_child"\n'
            + "bioaf_status=$?\n"
            # A wait interrupted by the forwarded signal returns early; keep waiting for the real status.
            + 'while kill -0 "$bioaf_child" 2>/dev/null; do wait "$bioaf_child"; bioaf_status=$?; done\n'
            + 'exit "$bioaf_status"\n'
        )

    @staticmethod
    async def _fetch_ssh_private_key(session: AsyncSession, user_id: int) -> str | None:
        from app.services.session_credential_service import SessionCredentialService

        cred = await SessionCredentialService.get_by_user_id(session, user_id)
        if cred is None or not cred.ssh_private_key:
            raise ValidationError(
                "No SSH private key found for user. Configure session credentials with an SSH key before "
                "launching a github_repo pipeline."
            )
        return cred.ssh_private_key
