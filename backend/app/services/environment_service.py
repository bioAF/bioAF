import logging

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.services.audit_service import log_action

logger = logging.getLogger("bioaf.environment")

# Default conda environment.yml for work nodes.  Provides a practical
# starting point that scientists can extend with their own packages.
DEFAULT_WORK_NODE_CONDA_YML = """\
name: bioaf
channels:
  - conda-forge
  - bioconda
dependencies:
  - python=3.11
  - numpy
  - pandas
  - scipy
  - matplotlib
  - seaborn
  - jupyter
  - ipython
  - scikit-learn
  - pip
"""

VALID_VISIBILITIES = ("team", "organization")
VALID_DEFINITION_FORMATS = ("dockerfile", "conda")
VALID_ENVIRONMENT_TYPES = ("notebook", "work_node", "pipeline")

# Keys that mark a YAML document as a conda environment.yml.
_CONDA_ENV_KEYS = frozenset({"dependencies", "name", "channels"})


def _validate_conda_definition(content: str) -> None:
    """Reject a conda definition that is not a real environment.yml.

    A common mix-up is pasting a Dockerfile into a conda environment (work-node
    and pipeline envs are conda-only). The Dockerfile then fails much later with a
    cryptic YAML parser error at build time (work nodes ``conda env create`` from
    it via Packer). Catch it at creation with an actionable message instead.
    """
    import yaml

    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        first_line = str(exc).splitlines()[0] if str(exc) else "invalid YAML"
        raise ValidationError(
            "Conda environment definition must be a valid conda environment.yml, "
            f"not a Dockerfile or other content. YAML parse error: {first_line}"
        ) from exc
    if not isinstance(data, dict) or not (_CONDA_ENV_KEYS & set(data)):
        raise ValidationError(
            "Conda environment definition must be a conda environment.yml with at "
            "least a 'dependencies' (or 'name'/'channels') key. This does not look "
            "like a conda environment file."
        )


# Default conda environment.yml for pipeline environments.  Provides a
# practical starting point for Nextflow/nf-core wrapper code.
DEFAULT_PIPELINE_CONDA_YML = """\
name: bioaf-pipeline
channels:
  - conda-forge
  - bioconda
dependencies:
  - python=3.11
  - numpy
  - pandas
  - scipy
  - matplotlib
  - scikit-learn
  - pip
"""

# Default conda environment.yml for notebook environments. Ships the full
# single-cell stack so a brand new Default Notebook session boots with
# scanpy/scvi-tools, Seurat, and the Bioconductor packages users expect.
# Conda channel priority is conda-forge > bioconda; both are required.
# r-base is left unpinned so the solver picks whatever R version the
# bioconductor-* packages were built against (currently 4.3 / 4.4 on
# bioconda); conda-forge's r-base is well past the R 4.1 line that
# produced the GlobalOptions findMatches failure in the prior Dockerfile.
# Explicit provenance of the system Default Notebook definition (plan 03.5B). Bump the revision when
# DEFAULT_NOTEBOOK_CONDA_YML changes; versions keep the revision they were made from.
DEFAULT_NOTEBOOK_TEMPLATE = "default-notebook"
DEFAULT_NOTEBOOK_TEMPLATE_REVISION = 1

DEFAULT_NOTEBOOK_CONDA_YML = """\
name: bioaf-notebook
channels:
  - conda-forge
  - bioconda
dependencies:
  # Python runtime and Jupyter
  - python=3.11
  - pip
  - jupyterlab
  - ipykernel
  - ipywidgets

  # Numeric and plotting baseline
  - numpy
  - pandas
  - scipy
  - matplotlib
  - seaborn
  - plotly
  - scikit-learn
  - scikit-misc
  - statsmodels
  - umap-learn

  # Single-cell Python stack
  - scanpy
  - anndata
  - scvi-tools
  - leidenalg
  - python-igraph
  - harmonypy
  - bbknn
  - scrublet
  - celltypist
  - gseapy
  - scvelo
  - anndata2ri

  # Bioinformatics utilities
  - biopython
  - pysam
  - pybiomart

  # R runtime and Jupyter kernel (RStudio Server is not a conda package;
  # notebook sessions get R through Jupyter + IRkernel instead).
  - r-base
  - r-irkernel

  # Seurat stack
  - r-seurat
  - r-harmony
  - r-hdf5r
  - r-matrix
  - r-tidyverse
  - r-data.table
  - r-patchwork
  - r-cowplot
  - r-pheatmap
  - r-rcolorbrewer
  - r-viridis
  - r-devtools
  - r-remotes
  - r-r.utils
  - r-biocmanager
  - r-future

  # Bioconductor: single-cell, bulk DE, enrichment, annotation
  - bioconductor-singlecellexperiment
  - bioconductor-scater
  - bioconductor-scran
  - bioconductor-scuttle
  - bioconductor-glmgampoi
  - bioconductor-batchelor
  - bioconductor-dropletutils
  - bioconductor-singler
  - bioconductor-celldex
  - bioconductor-zellkonverter
  - bioconductor-deseq2
  - bioconductor-edger
  - bioconductor-limma
  - bioconductor-clusterprofiler
  - bioconductor-fgsea
  - bioconductor-complexheatmap
  - bioconductor-enhancedvolcano
  - bioconductor-org.hs.eg.db
  - bioconductor-org.mm.eg.db
  - bioconductor-annotationdbi
"""


async def _refuse_if_in_use(session: AsyncSession, version_ids: list[int], subject: str) -> None:
    """Refuse (409) deleting Environment Versions that any other record still points at.

    The referencing tables come from the schema itself (every foreign key to
    ``environment_versions.id``): Custom Pipeline versions, including those of a deleted pipeline,
    which is only disabled, and the compute sessions that ran in a version, today. Deleting through
    one of them used to fail on the foreign key with a bare 500. The message names no referencing
    record, so it discloses nothing the caller may not be permitted to see.
    """
    from sqlalchemy import exists

    from app.database import Base

    if not version_ids:
        return
    target = EnvironmentVersion.__table__.c.id
    for table in Base.metadata.sorted_tables:
        for fk in table.foreign_keys:
            if fk.column is not target or table is EnvironmentVersion.__table__:
                continue
            if await session.scalar(select(exists().where(fk.parent.in_(version_ids)))):
                raise ConflictError(
                    f"{subject} cannot be deleted because it is still in use by pipelines or sessions that ran in it."
                )


class EnvironmentService:
    @staticmethod
    async def list_environments(
        session: AsyncSession,
        org_id: int,
        environment_type: str | None = None,
    ) -> list[Environment]:
        """List environments within an organization, optionally filtered by type."""
        query = select(Environment).where(Environment.organization_id == org_id)
        if environment_type:
            query = query.where(Environment.environment_type == environment_type)
        query = query.order_by(Environment.created_at.desc())
        result = await session.execute(query)
        return list(result.scalars().all())

    @staticmethod
    async def get_environment(session: AsyncSession, org_id: int, environment_id: int) -> Environment | None:
        result = await session.execute(
            select(Environment).where(
                Environment.id == environment_id,
                Environment.organization_id == org_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def create_environment(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        name: str,
        description: str | None = None,
        visibility: str = "team",
        environment_type: str = "notebook",
    ) -> Environment:
        if visibility not in VALID_VISIBILITIES:
            raise ValidationError(f"Invalid visibility: {visibility}")
        if environment_type not in VALID_ENVIRONMENT_TYPES:
            raise ValidationError(f"Invalid environment_type: {environment_type}")

        # Check for duplicate name within org
        existing = await session.execute(
            select(Environment).where(
                Environment.organization_id == org_id,
                Environment.name == name,
            )
        )
        if existing.scalar_one_or_none():
            raise ConflictError(f"Environment '{name}' already exists")

        env = Environment(
            name=name,
            description=description,
            organization_id=org_id,
            created_by_user_id=user_id,
            visibility=visibility,
            environment_type=environment_type,
        )
        session.add(env)
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="environment",
            entity_id=env.id,
            action="create",
            details={"name": name, "visibility": visibility},
        )
        return env

    @staticmethod
    async def update_environment(
        session: AsyncSession,
        org_id: int,
        environment_id: int,
        name: str | None = None,
        description: str | None = None,
        visibility: str | None = None,
    ) -> Environment:
        env = await EnvironmentService.get_environment(session, org_id, environment_id)
        if not env:
            raise NotFoundError("Environment not found")

        if visibility and visibility not in VALID_VISIBILITIES:
            raise ValidationError(f"Invalid visibility: {visibility}")

        if name is not None:
            existing = await session.execute(
                select(Environment).where(
                    Environment.organization_id == org_id,
                    Environment.name == name,
                    Environment.id != environment_id,
                )
            )
            if existing.scalar_one_or_none():
                raise ConflictError(f"Environment '{name}' already exists")
            env.name = name

        if description is not None:
            env.description = description
        if visibility is not None:
            env.visibility = visibility

        await session.flush()
        return env

    @staticmethod
    async def delete_environment(session: AsyncSession, org_id: int, user_id: int, environment_id: int) -> None:
        env = await EnvironmentService.get_environment(session, org_id, environment_id)
        if not env:
            raise NotFoundError("Environment not found")

        versions = (
            (
                await session.execute(
                    select(EnvironmentVersion.id).where(EnvironmentVersion.environment_id == environment_id)
                )
            )
            .scalars()
            .all()
        )
        await _refuse_if_in_use(session, list(versions), "This environment")

        await log_action(
            session,
            user_id=user_id,
            entity_type="environment",
            entity_id=env.id,
            action="delete",
            details={"name": env.name},
        )

        # Delete versions first
        versions_result = await session.execute(
            select(EnvironmentVersion).where(EnvironmentVersion.environment_id == environment_id)
        )
        for v in versions_result.scalars().all():
            await session.delete(v)

        await session.delete(env)
        await session.flush()

    # --- Version methods ---

    @staticmethod
    async def create_version(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        environment_id: int,
        definition_format: str,
        definition_content: str,
    ) -> EnvironmentVersion:
        env = await EnvironmentService.get_environment(session, org_id, environment_id)
        if not env:
            raise NotFoundError("Environment not found")

        if definition_format not in VALID_DEFINITION_FORMATS:
            raise ValidationError(f"Invalid definition_format: {definition_format}")

        # Work node environments only support conda (ADR-043)
        if env.environment_type == "work_node" and definition_format != "conda":
            raise ValidationError("Work node environments only support conda definition format")

        # Pipeline environments only support conda (ADR-045)
        if env.environment_type == "pipeline" and definition_format != "conda":
            raise ValidationError("Pipeline environments only support conda definition format")

        # A conda definition must be a real environment.yml: work-node images are
        # built from it via Packer (conda env create) and pipeline/notebook conda
        # envs are wrapped into a Dockerfile, so a Dockerfile pasted into a conda
        # env (a common mix-up) only fails later with a cryptic YAML parser error.
        # Reject it up front with an actionable message.
        if definition_format == "conda":
            _validate_conda_definition(definition_content)

        # Auto-increment version number
        result = await session.execute(
            select(func.coalesce(func.max(EnvironmentVersion.version_number), 0)).where(
                EnvironmentVersion.environment_id == environment_id
            )
        )
        max_version = result.scalar() or 0
        next_version = max_version + 1

        version = EnvironmentVersion(
            environment_id=environment_id,
            version_number=next_version,
            status="draft",
            definition_format=definition_format,
            definition_content=definition_content,
            created_by_user_id=user_id,
            template_revision=_template_revision_of(env, definition_format, definition_content),
        )
        session.add(version)
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="environment_version",
            entity_id=version.id,
            action="create",
            details={
                "environment_id": environment_id,
                "version_number": next_version,
                "definition_format": definition_format,
            },
        )
        return version

    @staticmethod
    async def get_version(
        session: AsyncSession, org_id: int, environment_id: int, version_id: int
    ) -> EnvironmentVersion | None:
        env = await EnvironmentService.get_environment(session, org_id, environment_id)
        if not env:
            return None

        result = await session.execute(
            select(EnvironmentVersion).where(
                EnvironmentVersion.id == version_id,
                EnvironmentVersion.environment_id == environment_id,
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_versions(session: AsyncSession, environment_id: int) -> list[EnvironmentVersion]:
        result = await session.execute(
            select(EnvironmentVersion)
            .where(EnvironmentVersion.environment_id == environment_id)
            .order_by(EnvironmentVersion.version_number.desc())
        )
        return list(result.scalars().all())

    @staticmethod
    async def delete_version(session: AsyncSession, org_id: int, environment_id: int, version_id: int) -> None:
        """Delete a single environment version."""
        version = await EnvironmentService.get_version(session, org_id, environment_id, version_id)
        if not version:
            raise NotFoundError("Version not found")
        await _refuse_if_in_use(session, [version.id], "This environment version")

        await session.delete(version)
        await session.flush()

    @staticmethod
    async def rebuild_version(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        environment_id: int,
        version_id: int,
    ) -> EnvironmentVersion:
        """Create a new build of an existing version (v1.1 -> v1.2)."""
        env = await EnvironmentService.get_environment(session, org_id, environment_id)
        if not env:
            raise NotFoundError("Environment not found")

        original = await EnvironmentService.get_version(session, org_id, environment_id, version_id)
        if not original:
            raise NotFoundError("Version not found")

        # Find the max build_number for this version_number
        result = await session.execute(
            select(func.coalesce(func.max(EnvironmentVersion.build_number), 0)).where(
                EnvironmentVersion.environment_id == environment_id,
                EnvironmentVersion.version_number == original.version_number,
            )
        )
        max_build = result.scalar() or 0
        next_build = max_build + 1

        rebuild = EnvironmentVersion(
            environment_id=environment_id,
            version_number=original.version_number,
            build_number=next_build,
            status="draft",
            definition_format=original.definition_format,
            definition_content=original.definition_content,
            created_by_user_id=user_id,
            template_revision=original.template_revision,
        )
        session.add(rebuild)
        await session.flush()

        await log_action(
            session,
            user_id=user_id,
            entity_type="environment_version",
            entity_id=rebuild.id,
            action="rebuild",
            details={
                "environment_id": environment_id,
                "version_number": original.version_number,
                "build_number": next_build,
                "original_version_id": version_id,
            },
        )
        return rebuild

    @staticmethod
    async def get_in_progress_builds(session: AsyncSession) -> list[EnvironmentVersion]:
        """Get all versions currently in 'building' status."""
        result = await session.execute(select(EnvironmentVersion).where(EnvironmentVersion.status == "building"))
        return list(result.scalars().all())


def _template_revision_of(env, definition_format: str, definition_content: str) -> int | None:
    """The template revision a new version's definition is, when it is that template unmodified."""
    if (
        env.template_key == DEFAULT_NOTEBOOK_TEMPLATE
        and definition_format == "conda"
        and definition_content == DEFAULT_NOTEBOOK_CONDA_YML
    ):
        return DEFAULT_NOTEBOOK_TEMPLATE_REVISION
    return None


async def ensure_default_work_node_environment(session: AsyncSession) -> None:
    """Create a default work node environment if none exists yet.

    Called at startup so users always have a base conda environment to
    build on for work nodes.  The version is created in 'draft' status --
    the user must trigger a build before it can be used.
    """
    # Get the org (single-tenant)
    row = (await session.execute(text("SELECT id FROM organizations LIMIT 1"))).fetchone()
    if not row:
        return
    org_id = row[0]

    # Skip if a work_node environment already exists
    existing = (
        await session.execute(
            text(
                "SELECT id FROM environments WHERE organization_id = :org_id AND environment_type = 'work_node' LIMIT 1"
            ).bindparams(org_id=org_id)
        )
    ).fetchone()
    if existing:
        return

    # Get the first admin user to attribute creation to
    admin_row = (
        await session.execute(
            text(
                "SELECT u.id FROM users u "
                "JOIN roles r ON u.role_id = r.id "
                "WHERE u.organization_id = :org_id AND r.name = 'admin' "
                "ORDER BY u.id LIMIT 1"
            ).bindparams(org_id=org_id)
        )
    ).fetchone()
    if not admin_row:
        return
    user_id = admin_row[0]

    env = Environment(
        name="Default Work Node",
        description="Base Python environment for work nodes. Build this environment, then customize with your own packages.",
        organization_id=org_id,
        created_by_user_id=user_id,
        visibility="organization",
        environment_type="work_node",
    )
    session.add(env)
    await session.flush()

    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        status="draft",
        definition_format="conda",
        definition_content=DEFAULT_WORK_NODE_CONDA_YML,
        created_by_user_id=user_id,
    )
    session.add(version)
    await session.flush()

    logger.info("Created default work node environment '%s' (id=%d)", env.name, env.id)


async def ensure_default_pipeline_environment(session: AsyncSession) -> None:
    """Create a default pipeline environment if none exists yet.

    Called at startup so users always have a base conda environment to
    build on for custom pipelines.  The version is created in 'draft'
    status -- the user must trigger a build before it can be used.
    """
    # Get the org (single-tenant)
    row = (await session.execute(text("SELECT id FROM organizations LIMIT 1"))).fetchone()
    if not row:
        return
    org_id = row[0]

    # Skip if a pipeline environment already exists
    existing = (
        await session.execute(
            text(
                "SELECT id FROM environments WHERE organization_id = :org_id AND environment_type = 'pipeline' LIMIT 1"
            ).bindparams(org_id=org_id)
        )
    ).fetchone()
    if existing:
        return

    # Get the first admin user to attribute creation to
    admin_row = (
        await session.execute(
            text(
                "SELECT u.id FROM users u "
                "JOIN roles r ON u.role_id = r.id "
                "WHERE u.organization_id = :org_id AND r.name = 'admin' "
                "ORDER BY u.id LIMIT 1"
            ).bindparams(org_id=org_id)
        )
    ).fetchone()
    if not admin_row:
        return
    user_id = admin_row[0]

    env = Environment(
        name="Base Pipeline Environment",
        description="Base Python environment for custom pipelines. Build this environment, then customize with your own packages.",
        organization_id=org_id,
        created_by_user_id=user_id,
        visibility="organization",
        environment_type="pipeline",
    )
    session.add(env)
    await session.flush()

    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        build_number=1,
        status="draft",
        definition_format="conda",
        definition_content=DEFAULT_PIPELINE_CONDA_YML,
        created_by_user_id=user_id,
    )
    session.add(version)
    await session.flush()

    logger.info("Created default pipeline environment '%s' (id=%d)", env.name, env.id)


async def ensure_default_notebook_environment(session: AsyncSession) -> None:
    """Create a default notebook environment if none exists yet.

    Mirrors the work_node and pipeline seeders so notebook users land
    on a pre-populated template instead of an empty picker.  The
    version is created in 'draft' status -- the user must trigger a
    build before it can be used.
    """
    row = (await session.execute(text("SELECT id FROM organizations LIMIT 1"))).fetchone()
    if not row:
        return
    org_id = row[0]

    existing = (
        await session.execute(
            text(
                "SELECT id FROM environments WHERE organization_id = :org_id AND environment_type = 'notebook' LIMIT 1"
            ).bindparams(org_id=org_id)
        )
    ).fetchone()
    if existing:
        return

    admin_row = (
        await session.execute(
            text(
                "SELECT u.id FROM users u "
                "JOIN roles r ON u.role_id = r.id "
                "WHERE u.organization_id = :org_id AND r.name = 'admin' "
                "ORDER BY u.id LIMIT 1"
            ).bindparams(org_id=org_id)
        )
    ).fetchone()
    if not admin_row:
        return
    user_id = admin_row[0]

    env = Environment(
        name="Default Notebook",
        description=(
            "Base Python environment for notebook sessions. Build this "
            "environment, then customize with your own packages."
        ),
        organization_id=org_id,
        created_by_user_id=user_id,
        visibility="organization",
        environment_type="notebook",
        template_key=DEFAULT_NOTEBOOK_TEMPLATE,
        template_revision=DEFAULT_NOTEBOOK_TEMPLATE_REVISION,
    )
    session.add(env)
    await session.flush()

    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        build_number=1,
        status="draft",
        definition_format="conda",
        definition_content=DEFAULT_NOTEBOOK_CONDA_YML,
        created_by_user_id=user_id,
        template_revision=DEFAULT_NOTEBOOK_TEMPLATE_REVISION,
    )
    session.add(version)
    await session.flush()

    logger.info("Created default notebook environment '%s' (id=%d)", env.name, env.id)
