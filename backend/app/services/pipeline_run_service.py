import copy
import logging
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.exceptions import (
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    SamplesMissingFilesError,
    ValidationError,
)
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun, PipelineRunSample
from app.models.pipeline_run_input_file import PipelineRunInputFile
from app.models.project import Project
from app.models.sample import Sample
from app.schemas.pipeline_run import PipelineRunLaunchRequest
from app.platform.nextflow_params import refuse_unlaunchable_parameters
from app.services import cluster_settings
from app.services.audit_service import log_action
from app.services.event_types import PIPELINE_FAILED, PIPELINE_STARTED
from app.services.launch_outcome import mark_submission_failed, record_submission_accepted
from app.services.post_commit_events import defer_event
from app.services.pipeline_catalog_service import PipelineCatalogService
from app.services.quota_service import QuotaService
from app.services.sample_sheet_service import SampleSheetService
from app.services.samplesheet_declaration import parse_declaration
from app.services.samplesheet_inputs import SheetSampleInput
from app.services.samplesheet_mapping_service import SamplesheetMappingService
from app.adapters.job_specs import NextflowJobSpec
from app.adapters.registry import get_compute_adapter
from app.services.vocabulary_validator import VocabularyValidator
from app import runtime

logger = logging.getLogger("bioaf.pipeline_runs")

# MACS mappable ("effective") genome size per reference build, for peak-calling pipelines
# (chipseq/atacseq). These are the standard MACS values: human ~2.7e9, mouse ~1.87e9. Keyed by the
# controlled reference_genome vocabulary (+ common UCSC aliases). Unknown builds are left unset so
# nf-core surfaces its own "specify --read_length or --macs_gsize" guidance rather than a wrong size.
# nf-core/smrnaseq quantifies against miRBase, which is organised by 3-letter species code rather
# than by genome build. The study already declares a reference build, so it can answer this.
_MIRBASE_SPECIES_BY_GENOME: dict[str, str] = {
    "GRCh38": "hsa",
    "GRCh37": "hsa",
    "hg38": "hsa",
    "hg19": "hsa",
    "T2T-CHM13": "hsa",
    "GRCm39": "mmu",
    "GRCm38": "mmu",
    "mm10": "mmu",
    "mm39": "mmu",
    "Rnor_6.0": "rno",
    "mRatBN7.2": "rno",
    "rn6": "rno",
    "GRCz11": "dre",
    "danRer11": "dre",
    "BDGP6": "dme",
    "dm6": "dme",
    "WBcel235": "cel",
    "ce11": "cel",
}

# miRBase organises everything by species, and a paper states its organism far more reliably than
# its reference build: the heatstroke study this was found on (GSE327014) names no genome anywhere.
_MIRBASE_SPECIES_BY_ORGANISM: dict[str, str] = {
    "homo sapiens": "hsa",
    "human": "hsa",
    "mus musculus": "mmu",
    "mouse": "mmu",
    "rattus norvegicus": "rno",
    "rat": "rno",
    "danio rerio": "dre",
    "zebrafish": "dre",
    "drosophila melanogaster": "dme",
    "caenorhabditis elegans": "cel",
    "gallus gallus": "gga",
    "sus scrofa": "ssc",
    "bos taurus": "bta",
    "arabidopsis thaliana": "ath",
}

# miRBase's current release, which is what a real run must quantify against. smrnaseq 2.4.1 defaults
# these to a handful of sequences from the nf-core CI test dataset (nextflow.config lines 20-21).
# Its own usage docs claim the defaults are already these URLs; they are not. Left on the test
# reference a run does not fail, it emits a mirna.tsv that looks exactly like a real one.
_MIRBASE_MATURE_URL = "https://mirbase.org/download/mature.fa"
_MIRBASE_HAIRPIN_URL = "https://mirbase.org/download/hairpin.fa"

_MACS_GSIZE_BY_GENOME: dict[str, float] = {
    "GRCh38": 2.7e9,
    "GRCh37": 2.7e9,
    "hg38": 2.7e9,
    "hg19": 2.7e9,
    "T2T-CHM13": 3.03e9,
    "GRCm39": 1.87e9,
    "GRCm38": 1.87e9,
    "mm10": 1.87e9,
}


# The reference a run actually aligns against, keyed by the assembly a study declares.
#
# Ensembl is already the source the seeded scrnaseq defaults use, and its FTP layout is regular
# enough to key by assembly -- but only if you check, which is why every URL below was fetched
# (HTTP 206 on a range request) rather than pattern-matched from the human one. Two of the four do
# not follow it: mouse moved to GRCm39 at release 104, so GRCm38 only exists in the older releases,
# and GRCh37 lives under its own `/pub/grch37` tree with a GTF frozen at build 87. A single-release
# pattern would have produced two 404s at runtime, inside Nextflow, after the fetch was paid for.
#
# T2T-CHM13 is deliberately ABSENT. The extractor normalizes papers onto it, Ensembl's main FTP does
# not carry it in this layout, and a missing entry is what makes a pinned pipeline refuse rather
# than quietly align against whatever it was seeded with.
_ENSEMBL = "https://ftp.ensembl.org/pub"
# Ensembl Genomes is a SEPARATE site with its own release numbering. Plants, fungi, protists and
# metazoa that the main site does not carry live here; Arabidopsis is the first bioAF needs.
_ENSEMBL_PLANTS = "https://ftp.ensemblgenomes.ebi.ac.uk/pub/plants"
_ENSEMBL_REFERENCE_BY_GENOME: dict[str, tuple[str, str]] = {
    "GRCh38": (
        f"{_ENSEMBL}/release-112/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.primary_assembly.fa.gz",
        f"{_ENSEMBL}/release-112/gtf/homo_sapiens/Homo_sapiens.GRCh38.112.gtf.gz",
    ),
    "GRCm39": (
        f"{_ENSEMBL}/release-112/fasta/mus_musculus/dna/Mus_musculus.GRCm39.dna.primary_assembly.fa.gz",
        f"{_ENSEMBL}/release-112/gtf/mus_musculus/Mus_musculus.GRCm39.112.gtf.gz",
    ),
    "GRCm38": (
        f"{_ENSEMBL}/release-102/fasta/mus_musculus/dna/Mus_musculus.GRCm38.dna.primary_assembly.fa.gz",
        f"{_ENSEMBL}/release-102/gtf/mus_musculus/Mus_musculus.GRCm38.102.gtf.gz",
    ),
    "GRCh37": (
        f"{_ENSEMBL}/grch37/release-112/fasta/homo_sapiens/dna/Homo_sapiens.GRCh37.dna.primary_assembly.fa.gz",
        f"{_ENSEMBL}/grch37/release-112/gtf/homo_sapiens/Homo_sapiens.GRCh37.87.gtf.gz",
    ),
    # Past human and mouse. Every URL below was fetched (HTTP 206 on a range request) on 2026-08-30,
    # and three of the five do not follow the layout the first four do:
    #
    #   * rat, C. elegans and Drosophila publish NO `dna.primary_assembly` file. Only zebrafish and
    #     the mammals above do, so the obvious pattern 404s at runtime, inside Nextflow, after the
    #     fetch has been paid for.
    #   * Drosophila's assembly carries a point release in the filename (BDGP6.46), which the
    #     `BDGP6` token deliberately does not.
    #   * Arabidopsis is not on the main FTP site at all. It lives on Ensembl Plants, which is a
    #     different host with its own release numbering (59, not 112).
    "GRCz11": (
        f"{_ENSEMBL}/release-112/fasta/danio_rerio/dna/Danio_rerio.GRCz11.dna.primary_assembly.fa.gz",
        f"{_ENSEMBL}/release-112/gtf/danio_rerio/Danio_rerio.GRCz11.112.gtf.gz",
    ),
    "mRatBN7.2": (
        f"{_ENSEMBL}/release-112/fasta/rattus_norvegicus/dna/Rattus_norvegicus.mRatBN7.2.dna.toplevel.fa.gz",
        f"{_ENSEMBL}/release-112/gtf/rattus_norvegicus/Rattus_norvegicus.mRatBN7.2.112.gtf.gz",
    ),
    "WBcel235": (
        f"{_ENSEMBL}/release-112/fasta/caenorhabditis_elegans/dna/Caenorhabditis_elegans.WBcel235.dna.toplevel.fa.gz",
        f"{_ENSEMBL}/release-112/gtf/caenorhabditis_elegans/Caenorhabditis_elegans.WBcel235.112.gtf.gz",
    ),
    "BDGP6": (
        f"{_ENSEMBL}/release-112/fasta/drosophila_melanogaster/dna/Drosophila_melanogaster.BDGP6.46.dna.toplevel.fa.gz",
        f"{_ENSEMBL}/release-112/gtf/drosophila_melanogaster/Drosophila_melanogaster.BDGP6.46.112.gtf.gz",
    ),
    "TAIR10": (
        f"{_ENSEMBL_PLANTS}/release-59/fasta/arabidopsis_thaliana/dna/Arabidopsis_thaliana.TAIR10.dna.toplevel.fa.gz",
        f"{_ENSEMBL_PLANTS}/release-59/gtf/arabidopsis_thaliana/Arabidopsis_thaliana.TAIR10.59.gtf.gz",
    ),
}

# The assembly names bioAF recognizes as a genome BUILD, folded onto the table keys above. A
# `reference_genome` outside this set is an organization's own named reference dataset, not an
# assembly, and it is left exactly as it was: the user owns that reference and
# `_link_references_from_params` is what resolves it.
#
# Deliberately duplicated from the paper extractor's alias table rather than shared with it. That one
# reads messy prose out of a methods section and may keep widening; this one decides what a launch
# aligns against and must not move because a paper spelled something a new way.
_ASSEMBLY_ALIASES: dict[str, str] = {
    "grch38": "GRCh38",
    "hg38": "GRCh38",
    "grch37": "GRCh37",
    "hg19": "GRCh37",
    "grcm39": "GRCm39",
    "mm39": "GRCm39",
    "grcm38": "GRCm38",
    "mm10": "GRCm38",
    "t2t-chm13": "T2T-CHM13",
    "chm13": "T2T-CHM13",
    "grcz11": "GRCz11",
    "danrer11": "GRCz11",
    "mratbn7.2": "mRatBN7.2",
    "rn7": "mRatBN7.2",
    "wbcel235": "WBcel235",
    "ce11": "WBcel235",
    "bdgp6": "BDGP6",
    "dm6": "BDGP6",
    "tair10": "TAIR10",
}


# 10x Chromium chemistry as annotated on a sample, mapped to the `protocol` value STARsolo needs.
#
# This mirrors the frontend's `protocolDetection.ts`, which has derived it on the interactive launch
# page since that page was built. The LAUNCH path never did, so an experiment annotated v2 was still
# parsed as v3 -- and the lit_validation driver launches with no form at all, so for a validation
# study it always was. 10XV2 is a 16bp barcode + a 10bp UMI and 10XV3 is 16 + 12, so reading one as
# the other runs the UMI two bases past the end of the read, and STARsolo does not refuse it.
#
# Deliberately NOT shared with the frontend copy: one is a TypeScript module in the browser bundle
# and the other decides what a run submits. Keeping them in step is a test's job, not an import's.
_CHEMISTRY_TO_PROTOCOL: dict[str, str] = {
    "v1": "10XV1",
    "v2": "10XV2",
    "v3": "10XV3",
    "v3.1": "10XV3",
    "nextgem v3.1": "10XV3",
    "nextgem v3": "10XV3",
    "10x chromium 3' v1": "10XV1",
    "10x chromium 3' v2": "10XV2",
    "10x chromium 3' v3": "10XV3",
    "10x chromium 3' v3.1": "10XV3",
    "10x chromium 5' v1": "10XV1",
    "10x chromium 5' v2": "10XV2",
    "10x chromium 5' v3": "10XV3",
}


@dataclass(frozen=True)
class RecordedLaunch:
    """What a catalog run recorded about its launch, which a reproduction relaunches as it was.

    ``parameters`` are the resolved parameters the run was given, used as they are rather than
    resolved again over today's catalog defaults. ``reference_genome`` is the run's recorded label,
    which may have been inferred from a linked reference dataset rather than chosen from the
    assembly vocabulary, so it is carried onto the new run and never validated as a selection.
    """

    samplesheet: str
    parameters: dict
    reference_genome: str | None
    # The sheet with its per-row sample identity column, which shows which rows were one sample's.
    # A confirmed drop may remove only whole samples, and this is how that is checked.
    samplesheet_snapshot: str | None = None


class PipelineRunService:
    @staticmethod
    def _schema_declares(schema: object, name: str) -> bool:
        """Whether a pipeline's own nextflow_schema declares a parameter, at any nesting."""
        if not isinstance(schema, dict):
            return False
        if name in (schema.get("properties") or {}):
            return True
        for group in ((schema.get("$defs") or schema.get("definitions")) or {}).values():
            if isinstance(group, dict) and name in (group.get("properties") or {}):
                return True
        return False

    @staticmethod
    def _should_ignore_igenomes(pipeline, merged_params: dict) -> bool:
        """Whether iGenomes must be switched off because this run brings its OWN reference.

        `--genome` does not override `--fasta`/`--gtf`. It supplies every reference attribute the
        caller did NOT name, and nf-core assigns them in `main.nf`
        (`params.star_index = getGenomeAttribute('star')`). So a run given an Ensembl fasta and an
        Ensembl GTF, plus `genome: GRCh38`, silently receives iGenomes' NCBI-built STAR index for a
        different build of the same assembly name -- and the index is what the aligner actually uses.

        Confirmed on demo run 42: every STAR_ALIGN died in ~25s, no STAR_GENOMEGENERATE ever ran, and
        Nextflow's own params dump recorded
        `star_index: s3://ngi-igenomes/igenomes//Homo_sapiens/NCBI/GRCh38/Sequence/STARIndex/`.

        Asked of the pipeline's own schema, never of its name, because passing a parameter a pipeline
        does not declare is itself a launch failure. A pipeline with no stored schema falls back to
        whether it is an nf-core pipeline, since the nf-core template always carries this parameter.
        """
        if not (merged_params.get("fasta") or merged_params.get("gtf")):
            # Nothing of ours to protect: rnaseq, chipseq and atacseq rely on --genome for the whole
            # reference set, and switching iGenomes off would leave them with no reference at all.
            return False
        schema = getattr(pipeline, "schema_json", None)
        if isinstance(schema, dict) and schema:
            return PipelineRunService._schema_declares(schema, "igenomes_ignore")
        return (getattr(pipeline, "source_type", "") or "").lower() == "nf-core"

    @staticmethod
    def _apply_10x_protocol(merged_params: dict, caller_params: dict, samples: list) -> dict:
        """Parse the reads with the chemistry the samples declare, rather than with a constant.

        nf-core/scrnaseq's own default for `protocol` is 'auto', but its workflow errors with "Only
        cellranger supports `protocol = 'auto'`" for any other aligner, and bioAF runs STARsolo. So
        an explicit value has to come from somewhere, and it came from the seeded defaults: 10XV3,
        for every run, forever.

        Samples that disagree REFUSE. STARsolo takes one protocol for the whole run, so a v2 sample
        and a v3 sample cannot both be parsed correctly by it; the frontend already answers this with
        null ("no single right answer"), and the launch path answered it by silently parsing one of
        them wrongly.

        A chemistry nobody annotated leaves the seeded default alone. Fetched SRA samples carry no
        chemistry, and refusing there would switch lit_validation's scRNA route off entirely, so the
        remaining gap is real and it is plan_2 step 3.5's: the honest derivation is the R1 read
        length (26 for v2, 28 for v3), which is in the FASTQ bioAF has already downloaded.
        """
        if "protocol" in caller_params:
            return merged_params

        declared = {(getattr(s, "chemistry_version", None) or "").strip().lower() for s in samples}
        declared.discard("")
        if not declared:
            return merged_params

        mapped = {_CHEMISTRY_TO_PROTOCOL.get(c) for c in declared}
        if None in mapped:
            # An annotation bioAF does not recognise is not a disagreement, and guessing from a
            # spelling would be the very thing this method exists to stop.
            return merged_params
        if len(mapped) > 1:
            names = ", ".join(sorted(m for m in mapped if m))
            raise ValidationError(
                f"These samples were prepared with different 10x chemistries ({names}), and a single "
                "run is parsed with one protocol, so one of them would be read with the wrong barcode "
                "and UMI lengths. Launch each chemistry as its own run, or set `protocol` explicitly "
                "to state which one applies."
            )
        merged_params["protocol"] = mapped.pop()
        return merged_params

    @staticmethod
    def _apply_reference(
        pipeline_key: str,
        merged_params: dict,
        caller_params: dict,
        requested_genome: str | None,
    ) -> dict:
        """Point the run at the reference the STUDY declares, not the one the pipeline was seeded with.

        One precedence, in one place: **what the scientist stated beats the study's assembly, which
        beats the pipeline's seeded default.** It used to be the reverse of the last two, in two
        different ways, and both were silent:

        - `nf-core/rnaseq` is seeded with `genome: GRCh38`, so the old `"genome" not in merged_params`
          guard never fired and a mouse paper's `reference_genome` was captured, shown in the UI, and
          discarded.
        - `nf-core/scrnaseq` is seeded with literal human `fasta`/`gtf` URLs. Setting `genome` there
          does nothing at all, because nf-core/scrnaseq's own `main.nf` states that manually provided
          files are not overwritten by the genome attributes. So the human URLs won regardless.

        Neither failed. Both produced a completed run and a plausible, near-empty matrix, which is the
        worst outcome for a tool whose job is checking other people's numbers.

        A pipeline pinned by explicit `fasta`/`gtf` and an assembly with no entry in the table is the
        one case that REFUSES: there is no way to serve it, and launching would align against a
        different organism. Pipelines driven by `--genome` alone are passed the assembly and left to
        fail loudly in nf-core if their iGenomes has no such build -- a stated failure, not a wrong
        answer, which is the line this refusal is drawn on.
        """
        if not requested_genome:
            return merged_params

        # A stated reference is a statement, not a default. Anything the caller sent wins outright.
        if any(key in caller_params for key in ("genome", "fasta", "gtf")):
            return merged_params

        assembly = _ASSEMBLY_ALIASES.get(requested_genome.strip().lower())
        if assembly is None:
            # Not an assembly: an organization's own named reference. Untouched, and `genome` is
            # filled only when nothing else claimed it, which is what this branch always did.
            if "genome" not in merged_params:
                merged_params["genome"] = requested_genome
            return merged_params

        pair = _ENSEMBL_REFERENCE_BY_GENOME.get(assembly)
        pinned_by_files = "fasta" in merged_params or "gtf" in merged_params
        if pinned_by_files:
            if pair is None:
                pinned = str(merged_params.get("fasta") or merged_params.get("gtf") or "")
                named = next((g for g in _ENSEMBL_REFERENCE_BY_GENOME if g in pinned), "its seeded default")
                raise ValidationError(
                    f"{pipeline_key} has no reference for {assembly}, and it is pinned to "
                    f"{named} by an explicit fasta/gtf that --genome cannot override. Running it "
                    f"would align {assembly} reads against {named}. Supply fasta and gtf for "
                    f"{assembly} explicitly, or pick an assembly bioAF carries: "
                    f"{', '.join(sorted(_ENSEMBL_REFERENCE_BY_GENOME))}."
                )
            merged_params["fasta"], merged_params["gtf"] = pair

        merged_params["genome"] = assembly
        return merged_params

    @staticmethod
    def _requires_per_sample_fastq(pipeline, contract=None) -> bool:
        """Whether this pipeline consumes per-sample FASTQ input.

        The pipeline's own samplesheet contract answers this exactly, so it wins
        when we have one. The name-based heuristic below is the fallback for the
        pipelines that publish no contract, and it is wrong in a specific way:
        it returns True for EVERY nf-core pipeline, so it demands FASTQ files
        for assembly, variant and imaging pipelines that never read them.
        """
        if contract is not None and not contract.is_empty:
            return contract.is_sample_launchable

        key = (getattr(pipeline, "pipeline_key", "") or "").lower()
        if "fetchngs" in key:
            return False
        if "rnaseq" in key or "scrnaseq" in key:
            return True
        return (getattr(pipeline, "source_type", "") or "").lower() == "nf-core"

    @staticmethod
    def _samples_with_inputs(pipeline, contract, samples: list, drop: bool) -> list:
        """The samples this run may keep, or the refusal that stops it.

        A pipeline that consumes a per-sample file cannot be fed a sample that
        has none: the row bioAF emits for it carries an empty required column,
        and nf-schema rejects the whole sheet after the node has scaled up. The
        old behaviour was worse still, back-filling a file-less sample with the
        WHOLE experiment's files, which cross-contaminated one sample's run with
        another's reads.

        ``drop`` is the caller saying to leave those samples out and run with the
        rest, which is the remedy the refusal offers.

        Shared by the launch and the preflight rather than written twice, because
        the preflight's whole promise is that it runs the checks the launch runs.
        It did not run this one, so the wizard reviewed a sheet whose required
        read column was empty, reported the launch as fine, and produced the
        refusal only on the button press (issue #85).
        """
        if not PipelineRunService._requires_per_sample_fastq(pipeline, contract):
            return samples

        missing = [s for s in samples if not s.input_files]
        if not missing:
            return samples

        if not drop:
            raise SamplesMissingFilesError(
                "Some selected samples have no linked input files",
                details={"samples_without_files": [{"id": s.id, "external_id": s.external_id} for s in missing]},
            )

        kept = [s for s in samples if s.input_files]
        if not kept:
            raise ValidationError("All selected samples lack input files; nothing to run")
        return kept

    @staticmethod
    async def preflight(session, org_id: int, data) -> dict:
        """Whether this launch would succeed, and what it would submit.

        Runs the same checks ``launch_run`` runs, so the dialog can say what is
        wrong while the user can still fix it. Returns the failure instead of
        raising, because a pipeline that cannot run is an answer here, not an
        error: the caller asked a question.

        Also answers the questions the launch flow's later steps need: the sheet
        this run would hand to Nextflow, the columns an entry grid must collect,
        and what a saved design would contribute. The first two come from the
        same computation as the verdict, so the review step cannot confirm a
        sheet other than the one about to run, and the grid cannot ask for
        something different from what the block reports.

        The third is reported ALONGSIDE the sheet and never folded into it. A
        saved design is an offer: it fills the grid, the scientist confirms it,
        and it reaches the sheet because they sent it back. Applying it here
        would carry a design that fitted six samples silently onto twelve.
        """
        pipeline = await PipelineCatalogService.get_pipeline(session, org_id, data.pipeline_key)
        if not pipeline:
            raise NotFoundError(f"Pipeline {data.pipeline_key} not found")

        # Authorized before anything about the experiment is read, and refused
        # as not found: a preview of another organization's experiment is its
        # samples, their file URIs and its saved design.
        await PipelineRunService._authorize_references(session, org_id, data, NotFoundError)
        try:
            selected = await PipelineRunService._selected_samples(session, data.experiment_id, data.sample_ids)
        except ValidationError as exc:
            # A selection that is not wholly ours is a verdict, not a preview of
            # the part that is: that would look like the whole selection.
            empty_sheet = {"columns": [], "rows": [], "csv": "", "omissions": [], "identity_column": None}
            return {
                "can_launch": False,
                "code": exc.code,
                "reason": str(exc),
                "details": {},
                "samplesheet": empty_sheet,
            }
        # Resolved with the SAME rule and opt-in the launch will use. Hardcoding
        # the opt-in off previewed a sheet with empty read columns and then
        # submitted populated ones, so the scientist approved a sheet that was
        # not the one that ran, which is the single property the review step
        # exists to provide.
        samples = PipelineRunService._sheet_inputs(selected, data.include_derived_inputs, org_id)

        contract, mapping, scope = await PipelineRunService._effective_contract(
            session, pipeline, org_id, getattr(data, "experiment_id", None), getattr(data, "columns", None)
        )
        # Whether a declaration is what defines this sheet at all. True only for
        # a pipeline that publishes no contract AND has no tailored generator:
        # declaring columns for chipseq would be collecting an answer that is
        # then ignored, because its generator builds a sheet a schema cannot
        # describe.
        declarable = await PipelineRunService._is_declarable(session, pipeline)
        sample_values = getattr(data, "sample_values", None) or {}

        verdict: dict = {"can_launch": True, "code": None, "reason": None, "details": {}}

        # The launch's FIRST gate, run here in the same position it holds there.
        # A sample with no input files is not a gap a scientist can type their
        # way out of, so it is decided before the contract is consulted and it
        # wins over anything the contract would have reported: that is the order
        # the launch resolves them in, and a preflight that names a different
        # blocker than the one about to fire is a preflight nobody can act on.
        try:
            samples = PipelineRunService._samples_with_inputs(
                pipeline, contract, samples, getattr(data, "drop_samples_without_files", False)
            )
        except DomainError as exc:
            verdict = {
                "can_launch": False,
                "code": exc.code,
                "reason": str(exc),
                "details": exc.details,
            }

        # The parameters the launch would resolve, from the same samples it would
        # keep, so a catalog default reaches the preview as it reaches the run.
        # A refusal here is the launch's too, and is reported the same way.
        try:
            parameters = PipelineRunService.resolve_parameters(
                pipeline, data.parameters, data.reference_genome, samples
            )
        except DomainError as exc:
            parameters = data.parameters
            if verdict["can_launch"]:
                verdict = {"can_launch": False, "code": exc.code, "reason": str(exc), "details": exc.details}

        # Built for every pipeline, including the ones a schema does not
        # describe: design section 6 puts the review step on EVERY launch, and a
        # tailored generator's sheet needs reviewing as much as a derived one.
        # One build answers the sheet, the grid and the block, so none of them
        # can describe a different resolution of this request.
        sheet = SampleSheetService.build(
            pipeline.pipeline_key, samples, parameters, contract=contract, sample_values=sample_values
        )
        preview = sheet.preview()

        # Still derived when a sample has no files, because the grid asks about
        # the columns a scientist fills and those questions stand whatever else
        # blocks the run. Empty for a tailored generator, which no schema judges.
        inputs = sheet.per_sample_inputs
        if verdict["can_launch"] and sheet.refusal is not None:
            verdict = {
                "can_launch": False,
                "code": sheet.refusal.code,
                "reason": str(sheet.refusal),
                "details": sheet.refusal.details,
            }

        carried = SamplesheetMappingService.flatten(mapping)
        prefill = {
            "scope": scope,
            "values": carried,
            "bindings": SamplesheetMappingService.flatten_bindings(mapping),
            # The declared columns travel with the design, so the editor opens
            # on what is in force rather than on an empty sheet.
            "columns": SamplesheetMappingService.declared_columns(mapping),
            # Selected samples the saved design does not name. Adding samples and
            # re-running is normal, and a grouping that was right for six may be
            # wrong for twelve, so these are reported rather than left to look
            # answered.
            "samples_without_values": [s.id for s in samples if str(s.id) not in carried],
        }

        return {
            **verdict,
            "samplesheet": preview,
            "per_sample_inputs": inputs,
            "prefill": prefill,
            # What the column editor needs: whether this pipeline is one whose
            # sheet a scientist declares, and the vocabulary to bind against.
            # Offered from what these samples actually carry, because a file
            # type typed from memory binds to nothing and the column then blocks
            # the launch with no hint as to why.
            "declaration": {
                "declarable": declarable,
                "file_types": sorted(
                    {(f.file_type or "").strip() for s in samples for f in s.input_files if f.file_type}
                ),
                "custom_fields": sorted(
                    {
                        (field.field_name or "").strip()
                        for s in samples
                        for field in (getattr(s, "custom_fields", None) or [])
                        if field.field_name
                    }
                ),
            },
        }

    @staticmethod
    async def _is_declarable(session, pipeline) -> bool:
        """Whether this pipeline's samplesheet is one a scientist declares.

        Only when it publishes no contract of its own and no tailored generator
        owns it. Both halves matter: a published contract already says what the
        columns are, and a tailored generator builds a sheet the schema cannot
        describe, so a declaration for either would be an answer bioAF collects
        and then ignores.
        """
        if SampleSheetService.has_handwritten_generator(pipeline.pipeline_key):
            return False
        published = await PipelineRunService._resolve_contract(session, pipeline)
        return published.is_empty

    @staticmethod
    async def samplesheet_contract(session, org_id: int, pipeline_key: str, experiment_id: int | None = None):
        """The contract a launch of ``pipeline_key`` would be judged against, resolved without launching.

        For callers that must fill a samplesheet column BEFORE building the launch request, which the
        launch grid does by asking the scientist and the lit_validation driver cannot, since it
        launches with no form at all.

        A pipeline this org's catalog does not hold yields an empty contract rather than an error:
        resolving a contract must never become a second way for a launch to fail, and refusing to run
        an uninstalled pipeline is ``launch_run``'s own job, with its own message.
        """
        from app.services.samplesheet_schema import parse_contract

        pipeline = await PipelineCatalogService.get_pipeline(session, org_id, pipeline_key)
        if pipeline is None:
            return parse_contract(None)
        contract, _mapping, _scope = await PipelineRunService._effective_contract(
            session, pipeline, org_id, experiment_id
        )
        return contract

    @staticmethod
    async def _effective_contract(
        session, pipeline, org_id: int, experiment_id: int | None, declared: list[dict] | None = None
    ):
        """The contract this launch is judged against, and the design it carries.

        A pipeline's own ``schema_input.json`` when it publishes one. When it
        does not, the columns a scientist DECLARED, which is the only statement
        about the sheet that exists for the seventeen pipelines that publish
        nothing.

        Resolved once and used for the preflight and the launch alike. Two
        resolutions would let the review step confirm a sheet other than the one
        that runs, which is the single property that step exists to provide.

        ``declared`` is the declaration ON SCREEN, and it outranks what is saved
        for exactly that reason: a scientist editing a saved sheet and launching
        without re-saving would otherwise review one sheet and run another. It is
        NOT saved by being used, so nothing is promoted by launching. ``None``
        means the caller said nothing about columns and the saved design stands;
        an empty list means the editor was cleared, which is a statement and
        means the generic sheet.
        """
        contract = await PipelineRunService._resolve_contract(session, pipeline)
        mapping, scope = await SamplesheetMappingService.resolve(session, org_id, pipeline.pipeline_key, experiment_id)
        if contract.is_empty and not SampleSheetService.has_handwritten_generator(pipeline.pipeline_key):
            declared = SamplesheetMappingService.declared_columns(mapping) if declared is None else declared
            if declared:
                # Refused at save time, so this cannot normally raise. If a
                # stored declaration is somehow unparseable, fall back to
                # today's generic sheet rather than failing the launch: an
                # unlaunchable pipeline is worse than an un-customised one.
                try:
                    contract = parse_declaration({"fields": declared})
                except ValueError:
                    logger.warning("Ignoring an unparseable samplesheet declaration for %s", pipeline.pipeline_key)
        return contract, mapping, scope

    @staticmethod
    async def _resolve_contract(session, pipeline):
        """The pipeline's samplesheet contract, kept in step with the version installed.

        Entries installed before the contract existed carry NULL, so the first
        launch resolves and persists it. A fetch failure records nothing and
        returns an empty contract, which every caller treats as "we do not
        know" and falls back on.

        The contract is also re-fetched when the pipeline's VERSION MOVES. Until
        it was, a contract fetched at install stayed pinned to the tag current
        then, so an upgraded pipeline was validated against its old rules: still
        requiring a column that had been dropped, still blind to one that had
        been added. Re-fetching per launch was rejected (a network call on the
        launch path, and runs that fail when GitHub is unreachable), as were a
        background schedule (drift found late) and a manual button (an upgraded
        pipeline stays wrong until somebody remembers).

        A version we have no record for is assumed current and simply stamped.
        Treating it as a mismatch would re-fetch the whole catalog on its next
        launch to correct a drift that may not exist.
        """
        from app.services.samplesheet_schema import is_absent_marker, parse_contract

        stored = getattr(pipeline, "input_schema_json", None)
        version = getattr(pipeline, "version", None)
        fetched_for = getattr(pipeline, "input_schema_version", None)
        is_nf_core = (getattr(pipeline, "source_type", "") or "").lower() == "nf-core"

        if stored is None and is_nf_core:
            fetched = await PipelineCatalogService.fetch_input_schema(getattr(pipeline, "source_url", None), version)
            if fetched is not None:
                pipeline.input_schema_json = fetched
                pipeline.input_schema_version = version
                await session.flush()
                stored = fetched
        elif stored is not None and fetched_for is None:
            pipeline.input_schema_version = version
            await session.flush()
        elif stored is not None and is_nf_core and fetched_for != version:
            fetched = await PipelineCatalogService.fetch_input_schema(getattr(pipeline, "source_url", None), version)
            # A failed fetch leaves both the contract and the recorded version
            # alone. Advancing the version here would record a refresh that did
            # not happen, and the pipeline would stay wrong until it moved again.
            if fetched is not None:
                pipeline.input_schema_json = fetched
                pipeline.input_schema_version = version
                await session.flush()
                stored = fetched

        if stored is None or is_absent_marker(stored):
            return parse_contract(None)
        return parse_contract(stored)

    # File source types that are pipeline/notebook DERIVATIVES, not raw inputs.
    # By default these are excluded from a run's inputs so a previous run's
    # outputs are never fed back in as inputs (which compounds every run).
    DERIVED_SOURCE_TYPES: frozenset[str] = frozenset({"pipeline_output", "notebook_output"})

    @staticmethod
    def _in_requested_order(samples: list, sample_ids: list[int] | None) -> list:
        """The samples in the order they were asked for, or by id when none were named.

        A sheet's rows follow this order, so it must never be the order the database happens to
        return them in: rewriting a row moves it in the table, and a reproduction compares the
        sheet it would submit with the recorded one exactly.
        """
        if not sample_ids:
            return sorted(samples, key=lambda s: s.id)
        position = {sample_id: i for i, sample_id in enumerate(sample_ids)}
        return sorted(samples, key=lambda s: (position.get(s.id, len(position)), s.id))

    @staticmethod
    async def _authorize_references(session, org_id: int, data, refuse: type[DomainError]) -> Experiment:
        """The request's experiment, having checked every reference it names belongs to ``org_id``.

        One rule for the preflight and the launch, which differ only in how they
        refuse: ``refuse`` is ``NotFoundError`` for the preflight and the launch's
        long-standing ``ValidationError``. A missing id and another
        organization's id read the same, so the answer reveals nothing. ``None``
        is absent; any id supplied, zero included, is looked up.
        """
        experiment = await session.scalar(
            select(Experiment).where(Experiment.id == data.experiment_id, Experiment.organization_id == org_id)
        )
        if experiment is None:
            raise refuse(f"Experiment {data.experiment_id} not found")
        if data.project_id is not None:
            project = await session.scalar(
                select(Project.id).where(Project.id == data.project_id, Project.organization_id == org_id)
            )
            if project is None:
                raise refuse(f"Project {data.project_id} not found")
        if data.resume_from_run_id is not None:
            parent = await session.scalar(
                select(PipelineRun.id).where(
                    PipelineRun.id == data.resume_from_run_id, PipelineRun.organization_id == org_id
                )
            )
            if parent is None:
                raise refuse(f"Pipeline run {data.resume_from_run_id} not found")
        return experiment

    @staticmethod
    async def _selected_samples(session, experiment_id: int, sample_ids: list[int] | None) -> list:
        """The selected samples of an authorized experiment, in the order they were asked for.

        No selection means every sample in the experiment. A selection naming
        any sample outside it, or one that does not exist, is refused whole:
        running the part that resolved would run something nobody selected.
        """
        query = (
            select(Sample)
            .where(Sample.experiment_id == experiment_id)
            .options(selectinload(Sample.files), selectinload(Sample.custom_fields))
        )
        if sample_ids:
            query = query.where(Sample.id.in_(sample_ids))
        samples = list((await session.execute(query)).scalars().all())
        if sample_ids and len(samples) != len(sample_ids):
            raise ValidationError("Some sample IDs do not belong to this experiment")
        return PipelineRunService._in_requested_order(samples, sample_ids)

    @staticmethod
    def _sheet_inputs(
        samples: list, include_derived: bool, org_id: int, only: Collection[int] | None = None
    ) -> list[SheetSampleInput]:
        """Typed snapshots of authorized, loaded samples, each with its eligible files decided here.

        ``only`` narrows the eligible files to that set of file IDs; it never widens them.
        """
        allowed = None if only is None else set(only)
        return [
            SheetSampleInput.from_sample(
                s,
                [
                    f
                    for f in PipelineRunService._launchable_files(s.files, include_derived, org_id)
                    if allowed is None or f.id in allowed
                ],
            )
            for s in samples
        ]

    @staticmethod
    def _launchable_files(files: list, include_derived: bool, org_id: int) -> list:
        """A sample's linked files that may feed a run of ``org_id``.

        Only this organization's files, whatever the sample is linked to: a
        stale link to another organization's file must not put its URI in a
        sheet or its id in provenance. Ownership is decided first, so
        ``include_derived`` can never widen it.
        """
        owned = [f for f in (files or []) if getattr(f, "organization_id", None) == org_id]
        return PipelineRunService._input_eligible_files(owned, include_derived)

    @staticmethod
    def _input_eligible_files(files: list, include_derived: bool) -> list:
        """Filter a sample's files to those eligible as pipeline inputs.

        Raw uploads are always eligible. Derived files (a prior pipeline or
        notebook run's outputs) are excluded unless the caller opts in via
        ``include_derived_inputs`` on the launch request.
        """
        # A deleted file is never an input, whatever else it qualifies as. The
        # row survives so its identity keeps resolving and no provenance record
        # dangles, but feeding a run a file its scientist believes is gone is a
        # scientific error rather than a tidiness one.
        files = [f for f in (files or []) if getattr(f, "deleted_at", None) is None]
        if include_derived:
            return list(files)
        return [
            f
            for f in files
            if (getattr(f, "source_type", "") or "upload") not in PipelineRunService.DERIVED_SOURCE_TYPES
        ]

    @staticmethod
    def resolve_parameters(pipeline, caller_params: dict, reference_genome: str | None, samples: list) -> dict:
        """The parameters a catalog run is given: the launch's parameter policy, with no effects.

        Reads the catalog entry's key, defaults and schema and the samples' fields, and returns a
        new dict; nothing passed in is changed. What the caller stated always wins.
        """
        merged_params = dict(pipeline.default_params_json or {})
        merged_params.update(caller_params)

        # reference_genome is the first-class control for the reference a run aligns against. See
        # `_apply_reference`: the study's assembly beats the pipeline's seeded default, and anything
        # the caller stated beats both.
        merged_params = PipelineRunService._apply_reference(
            pipeline.pipeline_key, merged_params, caller_params, reference_genome
        )

        # Peak-calling pipelines (chipseq/atacseq) need the mappable genome size for MACS; nf-core
        # fails ("specify --read_length or --macs_gsize") when neither is set and iGenomes doesn't
        # supply it. Derive macs_gsize from the genome so these runs work out of the box; an explicit
        # macs_gsize/read_length wins.
        if any(k in pipeline.pipeline_key for k in ("chipseq", "atacseq")):
            if "macs_gsize" not in merged_params and "read_length" not in merged_params:
                gsize = _MACS_GSIZE_BY_GENOME.get(merged_params.get("genome"))
                if gsize is not None:
                    merged_params["macs_gsize"] = gsize

        # A reference we supplied must not be half-replaced by iGenomes. Deliberately AFTER
        # _apply_reference, so it sees the fasta/gtf that call may have just set, and gated on the
        # caller never having stated it themselves.
        if "igenomes_ignore" not in caller_params and PipelineRunService._should_ignore_igenomes(
            pipeline, merged_params
        ):
            merged_params["igenomes_ignore"] = True

        # nf-core/scrnaseq's `protocol` decides how STARsolo splits the barcode read. Matched on the
        # full key, not a substring: `scrnaseq` contains `rnaseq`.
        if pipeline.pipeline_key.split("/")[-1] == "scrnaseq":
            merged_params = PipelineRunService._apply_10x_protocol(merged_params, caller_params, samples)

        # nf-core/smrnaseq needs three things nothing else supplies, and each fails differently.
        # Matched on the full key, not a substring: `smrnaseq` contains `rnaseq`.
        #
        #  - `mature`/`hairpin` default to the nf-core CI TEST dataset, so a run left on them
        #    quantifies against a toy reference and still emits a plausible mirna.tsv.
        #  - `mirtrace_species` is null, and it also selects the per-species miRBase GFF3, so
        #    without it there is no miRNA annotation at all.
        #  - without `three_prime_adapter` the pipeline refuses to start unless a profile set it,
        #    and bioAF launches with no profile. `auto-detect` is what the docs name for an unknown
        #    kit, which is always the case for somebody else's deposited data.
        #
        # All three are defaults, never policy: anything the scientist stated wins.
        if pipeline.pipeline_key.split("/")[-1] == "smrnaseq":
            merged_params.setdefault("mature", _MIRBASE_MATURE_URL)
            merged_params.setdefault("hairpin", _MIRBASE_HAIRPIN_URL)
            merged_params.setdefault("three_prime_adapter", "auto-detect")
            # The genome is the more specific statement and the one the reads are aligned against,
            # so it wins; the samples' organism is the fallback, and it is the one that actually
            # answers for a paper that never named a build. Neither known means the parameter stays
            # unset: a wrong species quantifies against the wrong miRBase and still produces a
            # plausible-looking table.
            species = _MIRBASE_SPECIES_BY_GENOME.get(merged_params.get("genome"))
            if species is None:
                organisms = {(s.organism or "").strip().lower() for s in samples}
                codes = {_MIRBASE_SPECIES_BY_ORGANISM[o] for o in organisms if o in _MIRBASE_SPECIES_BY_ORGANISM}
                # One unambiguous species only. A mixed-organism experiment is not a thing smrnaseq
                # can be pointed at, and picking one of two would be a guess.
                if len(codes) == 1:
                    species = codes.pop()
            if species is not None:
                merged_params.setdefault("mirtrace_species", species)

        # Every parameter becomes a Nextflow argument; a malformed name or one the
        # platform sets itself (input, outdir) is refused here, before anything exists.
        refuse_unlaunchable_parameters(merged_params)
        return merged_params

    @staticmethod
    async def launch_run(
        session: AsyncSession,
        org_id: int,
        user_id: int,
        data: PipelineRunLaunchRequest,
        *,
        via_assistant: bool = False,
        recorded: RecordedLaunch | None = None,
        input_file_ids: Collection[int] | None = None,
    ) -> PipelineRun:
        """Launch a pipeline run: the core orchestration method.

        ``input_file_ids`` (internal callers only, never the API body) narrows each selected sample's
        input files to that set, for a caller that has already decided exactly which files the run may
        consume (a validation study's verified inputs).

        ``recorded`` (reproduction) is what the original run recorded. Its parameters and reference
        label are used as recorded, and the launch is refused, before anything is created or
        submitted, unless the sheet it would submit is the recorded sheet; with
        ``drop_samples_without_files`` it may instead be that sheet less some rows.
        """
        # 1. Load pipeline from catalog
        runtime.require_admission("pipeline launch")
        pipeline = await PipelineCatalogService.get_pipeline(session, org_id, data.pipeline_key)
        if not pipeline:
            raise ValidationError(f"Pipeline '{data.pipeline_key}' not found or not enabled")

        # 2. The experiment, and any project or resume parent the request names,
        # must be this organization's. Refused here, before the run row, the
        # quota check or the submission. Launch has always answered 400.
        await PipelineRunService._authorize_references(session, org_id, data, ValidationError)

        # 3. Resolve sample_ids
        selected = await PipelineRunService._selected_samples(session, data.experiment_id, data.sample_ids)

        # 3a. Resolve each sample's INPUT-eligible files. Prior pipeline/notebook
        # outputs are excluded by default so they are never fed back in as inputs
        # (which compounded the dataset every run); include_derived_inputs opts in.
        # The sheet, the missing-file decision and the input provenance below all
        # read these typed snapshots, never the ORM samples' linked files.
        samples = PipelineRunService._sheet_inputs(selected, data.include_derived_inputs, org_id, input_file_ids)
        orm_samples = {s.id: s for s in selected}

        # 3b. The samplesheet contract, which decides both whether this pipeline
        # reads FASTQ at all and whether bioAF can fill every required column.
        # The pipeline's own when it publishes one, and the columns a scientist
        # declared for this experiment when it does not.
        contract, _mapping, _scope = await PipelineRunService._effective_contract(
            session, pipeline, org_id, data.experiment_id, getattr(data, "columns", None)
        )

        # 3c. Every selected sample needs its own input files, or is dropped on
        # request. The preflight runs this same call, so the block the wizard
        # showed is the one that fires here.
        samples = PipelineRunService._samples_with_inputs(pipeline, contract, samples, data.drop_samples_without_files)

        # 4. Check quota
        allowed, message = await QuotaService.check_quota(session, user_id, estimated_hours=2.0, isolate_denial=True)
        if not allowed:
            raise ConflictError(f"Quota exceeded: {message}")

        # 5. Validate controlled vocabulary fields
        await VocabularyValidator.validate_pipeline_run_fields(
            session,
            {
                "reference_genome": data.reference_genome,
                "alignment_algorithm": data.alignment_algorithm,
            },
        )

        # 6. Decide the run's parameters (user params override defaults). A reproduction runs the
        # parameters the original was given: resolving them again would add any default the
        # catalog has gained since, which no samplesheet check can see.
        if recorded is not None:
            merged_params = copy.deepcopy(recorded.parameters)
            refuse_unlaunchable_parameters(merged_params)
        else:
            merged_params = PipelineRunService.resolve_parameters(
                pipeline, data.parameters, data.reference_genome, samples
            )

        # 6b. Refuse a launch that cannot produce a valid samplesheet, while it
        # is still free to do so. Deliberately BEFORE the run row, the sample
        # linkage and the compute call: the failure this replaces is a run that
        # scales up a node, pulls containers, and dies inside Nextflow on a
        # schema error the user did not write. Pipelines with a hand-written
        # generator are exempt, because those build a sheet the schema alone
        # cannot describe (chipseq's control detection, fetchngs' accession list).
        # The values the scientist stated, which are what the preview showed them
        # and therefore what they approved. Checked and emitted from the same
        # set, or the run submits a sheet other than the one confirmed.
        sample_values = data.sample_values or {}

        # 6c. Build the sample sheet through the same call the review step used.
        # One computation produces the CSV, the rows (each naming the sample it
        # belongs to), the column holding the name, the blocking issues, the
        # identity snapshot and the sample-field updates, so the sheet that runs
        # and the record of what it emitted cannot disagree about any of them.
        # Pure, so it is computed before anything is created: a reproduction
        # checks it against the sheet the original recorded.
        sheet = SampleSheetService.build(
            pipeline.pipeline_key,
            samples,
            merged_params,
            contract=contract,
            sample_values=sample_values,
        )
        sheet.raise_if_blocked()
        sample_sheet_csv = sheet.csv
        if recorded is not None and not PipelineRunService._sheet_matches(
            recorded.samplesheet, sample_sheet_csv, allow_dropped_rows=data.drop_samples_without_files
        ):
            raise ValidationError(
                "This run cannot be reproduced exactly: the samplesheet it would be given now differs from the "
                "one the original run used, because its samples, their files, or the declared columns have changed."
            )
        if (
            recorded is not None
            and sample_sheet_csv != recorded.samplesheet
            and not PipelineRunService._only_whole_samples_dropped(
                recorded.samplesheet_snapshot, sheet.identity_snapshot()["csv"]
            )
        ):
            raise ValidationError(
                "This run cannot be reproduced exactly: a sample would run with only part of its original "
                "input files (for example, one of its lanes is missing). Dropping samples removes whole "
                "samples only; restore the missing files or start a new analysis."
            )

        # 7. Create pipeline_runs record
        run = PipelineRun(
            organization_id=org_id,
            experiment_id=data.experiment_id,
            project_id=data.project_id,
            submitted_by_user_id=user_id,
            pipeline_name=pipeline.name,
            pipeline_key=pipeline.pipeline_key,
            pipeline_version=pipeline.version,
            parameters_json=merged_params,
            reference_genome=recorded.reference_genome if recorded is not None else data.reference_genome,
            alignment_algorithm=data.alignment_algorithm,
            status="pending",
            work_dir="/data/working/nextflow/run-{id}",
        )
        if data.resume_from_run_id is not None:
            run.resume_from_run_id = data.resume_from_run_id
        session.add(run)
        await session.flush()

        # Update work_dir with actual ID
        run.work_dir = f"/data/working/nextflow/run-{run.id}"

        # 7. Create pipeline_run_samples linkage
        for sample in samples:
            link = PipelineRunSample(pipeline_run_id=run.id, sample_id=sample.id)
            session.add(link)
        await session.flush()

        # 7b. Record input files in junction table (ADR-038). Use the
        # input-eligible set so the recorded provenance matches what actually
        # fed the run (raw inputs, not re-ingested prior outputs).
        seen_file_ids: set[int] = set()
        for sample in samples:
            for f in sample.input_files:
                if f.id not in seen_file_ids:
                    session.add(PipelineRunInputFile(pipeline_run_id=run.id, file_id=f.id))
                    seen_file_ids.add(f.id)
        # The launcher's copy of the same list, written even when empty: "recorded no inputs" must
        # stay distinguishable from a run whose inputs are unknown (reproduction refuses those).
        run.input_files_json = sorted(seen_file_ids)
        await session.flush()

        # 8b. Keep what this run was actually given. Re-deriving the sheet later
        # reads today's samples, today's files and today's mapping, none of which
        # are what the run received, so defending a result means holding the
        # sheet itself. The design is snapshotted alongside it, with the stamps
        # that say who set each value, because whoever fills the design grid is
        # often not whoever launches.
        run.samplesheet_csv = sample_sheet_csv
        # What this run put in the identity column, and which asset each of those
        # names stood for. This is what lets a later output be matched against
        # the name THIS RUN EMITTED rather than the name its sample happens to
        # carry by then, which is the divergence that used to attribute a file to
        # nobody. The annotated CSV is the same fact for a person to read; the
        # UID column is in that copy alone and never in the sheet submitted,
        # because an undeclared column fails nf-schema for the whole sheet.
        identity = sheet.identity_snapshot()
        run.samplesheet_snapshot_csv = identity["csv"]
        run.samplesheet_emitted_json = identity["emitted"]
        run.samplesheet_mapping_json = SamplesheetMappingService.snapshot(sample_values, None, user_id)

        # 8c. A value the scientist stated about the SAMPLE belongs on the
        # sample. Which ones those are is decided by the sheet service, which
        # owns the column-to-field map: a column the pipeline constrains is an
        # accommodation and stays on the run, and a field that already holds a
        # value is never overwritten.
        # Decided on the snapshots, applied to the loaded records by sample id:
        # the sheet computation never changes a sample.
        field_updates = sheet.sample_field_updates()
        from app.services.sample_service import SampleService

        await SampleService.apply_field_updates(session, orm_samples, field_updates)

        # 9. Submit job via the compute adapter (BAL). A provider that raises is treated as
        # having refused the job; see launch_outcome for the case where it had in fact accepted it.
        job_spec = NextflowJobSpec(
            run_id=run.id,
            pipeline_key=pipeline.pipeline_key,
            pipeline_source=pipeline.source_url,
            pipeline_version=pipeline.version,
            parameters=merged_params,
            sample_sheet=sample_sheet_csv,
            experiment_id=data.experiment_id,
            work_dir=run.work_dir,
            resume_from_run_id=data.resume_from_run_id,
            input_files=tuple(s.external_id or str(s.id) for s in samples),
            # Task limits and disk requests sized for this provider's configured pipelines pool.
            pipeline_pool=await cluster_settings.pipeline_job_capacity(session),
        )
        try:
            job_result = await get_compute_adapter().submit_job(job_spec)
        except Exception as e:
            mark_submission_failed(run, e, logger)
        else:
            record_submission_accepted(run, job_result)

        submitted = run.status == "running"
        # Announced once the caller commits the run; dropped if it never does.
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
                    "title": f"Pipeline '{pipeline.name}' started",
                    "message": f"Run {run.id} submitted for experiment {data.experiment_id}",
                    "summary": f"Pipeline '{pipeline.name}' run {run.id} started",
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
                    "title": f"Pipeline '{pipeline.name}' failed to launch",
                    "message": run.error_message,
                    "severity": "critical",
                    "summary": f"Pipeline run {run.id} failed to launch",
                },
            )

        await session.flush()

        # 11. Advance the experiment to "processing", only for a run the provider accepted
        if submitted:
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
                # Status transition may not be valid from current state: that's OK
                logger.warning("Could not update experiment status: %s", e)

        # 12. Write audit log
        launch_details: dict[str, object] = {
            "pipeline_key": data.pipeline_key,
            "experiment_id": data.experiment_id,
            "sample_count": len(samples),
            "status": run.status,
        }
        if via_assistant:
            launch_details["via_assistant"] = True
        await log_action(
            session,
            user_id=user_id,
            entity_type="pipeline_run",
            entity_id=run.id,
            action="launch",
            details=launch_details,
        )

        # 13. Best-effort reference linkage from parameter paths
        linked_ref_ids: list[int] = []
        try:
            linked_ref_ids = await PipelineRunService._link_references_from_params(
                session, run.id, org_id, merged_params
            )
        except Exception as e:
            logger.warning("Reference linkage failed for run %d: %s", run.id, e)

        # 14. Auto-populate reference_genome if not explicitly set. A reproduction keeps the
        # original's label, even an empty one, rather than deriving it from today's datasets.
        if recorded is None and not run.reference_genome:
            run.reference_genome = await PipelineRunService._resolve_reference_genome(
                session, linked_ref_ids, merged_params
            )
            if run.reference_genome:
                await session.flush()

        return run

    @staticmethod
    async def _resolve_reference_genome(
        session: AsyncSession,
        linked_ref_ids: list[int],
        params: dict,
    ) -> str | None:
        """Resolve reference_genome from linked reference datasets or parameter keys.

        Priority:
        1. First linked reference dataset (name + version)
        2. params["genome"] or params["reference_genome"] fallback
        """
        if linked_ref_ids:
            from app.models.reference_dataset import ReferenceDataset

            result = await session.execute(select(ReferenceDataset).where(ReferenceDataset.id == linked_ref_ids[0]))
            ref = result.scalar_one_or_none()
            if ref:
                return f"{ref.name} {ref.version}"

        # Fallback to parameter keys (reference_genome is more explicit, check first)
        for key in ("reference_genome", "genome"):
            val = params.get(key)
            if val and isinstance(val, str):
                return val

        return None

    @staticmethod
    async def _link_references_from_params(
        session: AsyncSession,
        run_id: int,
        org_id: int,
        params: dict,
    ) -> list[int]:
        """Inspect parameter values for reference data paths and create linkages.

        Best-effort: logs warnings for unresolvable paths, never raises.
        Returns list of linked reference dataset IDs.
        """
        from app.models.reference_dataset import ReferenceDataset, pipeline_run_references

        MOUNT_PREFIX = "/data/references/"
        candidate_paths: list[str] = []

        def _extract_paths(obj: object, depth: int = 0) -> None:
            if depth > 10:
                return
            if isinstance(obj, str) and MOUNT_PREFIX in obj:
                candidate_paths.append(obj)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _extract_paths(v, depth + 1)
            elif isinstance(obj, list):
                for v in obj:
                    _extract_paths(v, depth + 1)

        _extract_paths(params)

        if not candidate_paths:
            return []

        # Load all active references for this org
        result = await session.execute(
            select(ReferenceDataset).where(
                ReferenceDataset.organization_id == org_id,
            )
        )
        all_refs = list(result.scalars().all())

        linked_ids: list[int] = []
        warnings: list[str] = []

        for path in candidate_paths:
            # Strip mount prefix to get relative path
            idx = path.find(MOUNT_PREFIX)
            relative = path[idx + len(MOUNT_PREFIX) :]

            # Match against gcs_prefix using prefix matching
            matched = None
            for ref in all_refs:
                prefix = ref.gcs_prefix.rstrip("/") + "/"
                if relative.startswith(prefix) or relative.rstrip("/") + "/" == prefix:
                    matched = ref
                    break

            if matched:
                if matched.id not in linked_ids:
                    linked_ids.append(matched.id)
                    await session.execute(
                        pipeline_run_references.insert().values(
                            pipeline_run_id=run_id,
                            reference_dataset_id=matched.id,
                        )
                    )
                    if matched.status == "deprecated":
                        logger.warning(
                            "Run %d uses deprecated reference: %s %s",
                            run_id,
                            matched.name,
                            matched.version,
                        )
            else:
                warnings.append(f"Unresolvable reference path: {path}")

        for w in warnings:
            logger.warning("Run %d: %s", run_id, w)

        return linked_ids

    @staticmethod
    async def cancel_run(session: AsyncSession, run_id: int, user_id: int) -> PipelineRun:
        run = await PipelineRunService.get_run_model(session, run_id)
        if not run:
            raise NotFoundError("Run not found")

        old_status = run.status

        # The cancellation is claimed first, atomically, against the monitor: a run that has already
        # finished (or that the monitor finishes concurrently) is left exactly as it is, with no
        # cluster call and no audit entry (owner decision, 2026-12-14).
        from app.services.run_transitions import claim_terminal

        if not await claim_terminal(session, run, "cancelled"):
            return run

        from app.services import pipeline_task_cleanup
        from app.services.pipeline_log_capture import capture_run_log
        from app.services.pipeline_run_artifacts import recorded_job

        # The cancellation, its audit entry and the cleanup its task pods need are committed before
        # any cluster action. An interruption after the Job is deleted then leaves a cancelled run
        # whose task pods the monitor still removes, and nothing terminal is done twice.
        job_id = run.compute_job_ref or run.slurm_job_id
        job = recorded_job(run) if job_id else None
        cleanup_pending = bool(job_id) and await pipeline_task_cleanup.request(session, run, stop_job=True)
        await log_action(
            session,
            user_id=user_id,
            entity_type="pipeline_run",
            entity_id=run.id,
            action="cancel",
            details={"status": "cancelled"},
            previous_value={"status": old_status},
        )
        await session.commit()

        # Save the head pod's log before the Job is deleted (once deleted it is gone). A snapshot
        # may lack shutdown output. The cancel is attempted whatever the capture did.
        #
        # The Job is cancelled under the run's recorded identity, so only this launch's Job is ever
        # deleted. A run whose recorded Job fields disagree is cancelled in bioAF, but no Job is
        # deleted: which one is this run's cannot be told.
        if job_id and job is None:
            logger.warning(
                "Run %d was cancelled but its Job was not deleted: its recorded Job is ambiguous. "
                "Delete it by hand after checking its bioaf.io/pipeline-run label.",
                run_id,
            )
        elif job is not None:
            compute_adapter = get_compute_adapter()
            await capture_run_log(run, compute_adapter)
            try:
                await compute_adapter.cancel_job(job.job, **job.adapter_identity())
            except Exception as e:
                logger.warning("Failed to cancel run %d (error_type=%s)", run_id, type(e).__name__)
            # Deleting the Job leaves the task pods Nextflow created: a first pass now, bounded; the
            # monitor finishes it until the Job is proven ended and none are left.
            if cleanup_pending:
                await pipeline_task_cleanup.attempt(
                    session, run.id, compute_adapter, deadline_seconds=pipeline_task_cleanup.ATTEMPT_DEADLINE_SECONDS
                )
        return run

    @staticmethod
    async def get_run_model(session: AsyncSession, run_id: int) -> PipelineRun | None:
        result = await session.execute(
            select(PipelineRun)
            .options(
                selectinload(PipelineRun.experiment),
                selectinload(PipelineRun.submitted_by),
                selectinload(PipelineRun.processes),
                selectinload(PipelineRun.samples),
            )
            .where(PipelineRun.id == run_id)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_run(session: AsyncSession, run_id: int, org_id: int) -> PipelineRun | None:
        result = await session.execute(
            select(PipelineRun)
            .options(
                selectinload(PipelineRun.experiment),
                selectinload(PipelineRun.submitted_by),
                selectinload(PipelineRun.processes),
                selectinload(PipelineRun.samples),
            )
            .where(PipelineRun.id == run_id, PipelineRun.organization_id == org_id)
        )
        return result.scalar_one_or_none()

    # Sortable columns, by the name the API exposes.
    #
    # An allowlist rather than a getattr: a sort field arrives as user input and
    # ends up as a column in ORDER BY, so anything not named here must not be
    # reachable. Restricted to what a user can already see in the list, which is
    # also exactly what the table offers as a sortable header.
    SORTABLE = {
        "id": PipelineRun.id,
        "status": PipelineRun.status,
        "pipeline_name": PipelineRun.pipeline_name,
        "created_at": PipelineRun.created_at,
        "started_at": PipelineRun.started_at,
        "completed_at": PipelineRun.completed_at,
    }

    @staticmethod
    async def list_runs(
        session: AsyncSession,
        org_id: int,
        page: int = 1,
        page_size: int = 25,
        experiment_id: int | None = None,
        pipeline_key: str | None = None,
        status: str | None = None,
        submitted_by_user_id: int | None = None,
        sort_by: str | None = None,
        sort_dir: str = "desc",
    ) -> tuple[list[PipelineRun], int]:
        query = (
            select(PipelineRun)
            .options(selectinload(PipelineRun.experiment), selectinload(PipelineRun.submitted_by))
            .where(PipelineRun.organization_id == org_id)
        )
        count_query = select(func.count(PipelineRun.id)).where(PipelineRun.organization_id == org_id)

        if experiment_id:
            query = query.where(PipelineRun.experiment_id == experiment_id)
            count_query = count_query.where(PipelineRun.experiment_id == experiment_id)
        if pipeline_key:
            # The stored key, or, for a run stored before keys were kept, its name.
            matches_key = or_(
                PipelineRun.pipeline_key == pipeline_key,
                and_(PipelineRun.pipeline_key.is_(None), PipelineRun.pipeline_name == pipeline_key),
            )
            query = query.where(matches_key)
            count_query = count_query.where(matches_key)
        if status:
            query = query.where(PipelineRun.status == status)
            count_query = count_query.where(PipelineRun.status == status)
        if submitted_by_user_id:
            query = query.where(PipelineRun.submitted_by_user_id == submitted_by_user_id)
            count_query = count_query.where(PipelineRun.submitted_by_user_id == submitted_by_user_id)

        # The ORDER BY goes before the LIMIT, which is the whole point: sorting
        # the rows a page already holds answers a different question from the
        # one the user asked. `id` is the tiebreaker so paging is stable across
        # requests when the sort column has duplicates (status, especially).
        column = PipelineRunService.SORTABLE.get(sort_by) if sort_by else None
        if column is None:
            column = PipelineRun.created_at
        direction = column.asc() if sort_dir == "asc" else column.desc()
        query = query.order_by(direction, PipelineRun.id.desc())
        query = query.offset((page - 1) * page_size).limit(page_size)

        result = await session.execute(query)
        runs = list(result.scalars().all())

        count_result = await session.execute(count_query)
        total = count_result.scalar() or 0

        return runs, total

    @staticmethod
    async def compare_runs(session: AsyncSession, run_ids: list[int], org_id: int) -> dict:
        """Compare parameters across the caller's Organization's runs.

        A run of another Organization is treated as missing before any diff is built.
        """
        result = await session.execute(
            select(PipelineRun)
            .options(selectinload(PipelineRun.experiment), selectinload(PipelineRun.submitted_by))
            .where(PipelineRun.id.in_(run_ids), PipelineRun.organization_id == org_id)
        )
        runs = list(result.scalars().all())

        # Compute parameter diffs
        all_keys: set[str] = set()
        for run in runs:
            if run.parameters_json:
                all_keys.update(run.parameters_json.keys())

        diffs = {}
        for key in sorted(all_keys):
            values = []
            for run in runs:
                val = (run.parameters_json or {}).get(key)
                values.append(val)
            if len(set(str(v) for v in values)) > 1:
                diffs[key] = {str(run.id): (run.parameters_json or {}).get(key) for run in runs}

        return {"runs": runs, "parameter_diffs": diffs}

    @staticmethod
    async def reproduce_run(
        session: AsyncSession,
        original_run_id: int,
        org_id: int,
        user_id: int,
        drop_samples_without_files: bool = False,
        *,
        allow_custom: bool = False,
    ) -> PipelineRun:
        """Re-launch with identical parameters.

        Reproduce replays the original's samples through ``launch_run``, so it is
        subject to the same per-sample file requirement: a sample that has since
        lost its files raises SamplesMissingFilesError unless the caller opts to
        drop the offending samples.

        ``org_id`` is the caller's Organization, and the only one this launches
        in. The original is looked up inside it, so a run in another Organization
        is not found, before anything is reconstructed or launched; the original
        row's own Organization never authorizes anything.

        A custom pipeline run goes back through the custom launcher, decided by the run's custom
        version and never by its name. ``allow_custom`` is whether the caller may launch custom
        pipelines (role grant and API-key scope); reproducing must not be a way around that.
        """
        original = await PipelineRunService.get_run(session, original_run_id, org_id)
        if not original:
            raise NotFoundError("Original run not found")

        if original.custom_pipeline_version_id is not None:
            if not allow_custom:
                raise PermissionDeniedError(
                    "Reproducing a custom pipeline run requires permission to launch custom pipelines."
                )
            from app.services.custom_pipeline_service import CustomPipelineService

            new_run = await CustomPipelineService.reproduce_run(session, original, org_id, user_id)
            await PipelineRunService._audit_reproduction(session, new_run, original_run_id, user_id)
            return new_run

        pipeline_key = await PipelineRunService._reproducible_catalog_key(session, original, org_id)

        # Reconstruct the launch from what the original recorded: its resolved parameters and
        # reference label are used as they are, and the result is held to the sheet the original
        # was given. A run that did not record its sheet or its stated design cannot be
        # checked, so it is refused rather than rebuilt from today's configuration.
        if (
            original.samplesheet_csv is None
            or original.samplesheet_mapping_json is None
            or original.parameters_json is None
        ):
            raise ValidationError(
                "This run cannot be reproduced exactly: it was recorded before bioAF kept the samplesheet, "
                "per-sample values and parameters a run was given."
            )
        sample_ids = PipelineRunService._recorded_sample_order(original)

        # The original analysis's inputs, and only them: files linked since are not used, and a recorded
        # input that is gone is refused by ID rather than replaced. With the explicit, confirmed drop of
        # samples without files, every sample that lost any recorded input is dropped whole (a sample
        # never runs on part of its original reads, such as one lane of two); the launcher's sheet
        # check then confirms only whole samples are missing.
        from app.services.recorded_inputs import unavailable_inputs

        input_file_ids = await PipelineRunService._recorded_input_file_ids(session, original)
        missing = await unavailable_inputs(session, org_id, input_file_ids)
        if missing:
            affected, removed = await PipelineRunService._samples_losing_inputs(
                session, original, sample_ids, input_file_ids, missing
            )
            if not drop_samples_without_files:
                # The run page answers this code by offering to drop exactly these samples.
                raise SamplesMissingFilesError(
                    "This run cannot be reproduced exactly: input files these samples used are no longer "
                    f"available (file IDs: {', '.join(map(str, missing))}). bioAF does not substitute other files.",
                    details={
                        "samples_without_files": await PipelineRunService._sample_refs(session, affected),
                        "unavailable_file_ids": missing,
                    },
                )
            if affected >= set(sample_ids or []):
                # An empty selection would mean "every sample" to the launcher; refuse instead.
                raise ValidationError(
                    "This run cannot be reproduced: no sample has all of its original input files available "
                    f"(missing file IDs: {', '.join(map(str, missing))})."
                )
            sample_ids = [s for s in sample_ids or [] if s not in affected]
            input_file_ids = [f for f in input_file_ids if f not in removed]

        data = PipelineRunLaunchRequest(
            pipeline_key=pipeline_key,
            experiment_id=original.experiment_id,
            project_id=original.project_id,
            sample_ids=sample_ids,
            parameters=original.parameters_json,
            sample_values=PipelineRunService._stated_sample_values(original.samplesheet_mapping_json),
            alignment_algorithm=original.alignment_algorithm,
            include_derived_inputs=await PipelineRunService._used_derived_inputs(session, original.id),
            resume_from_run_id=original_run_id,
            drop_samples_without_files=drop_samples_without_files,
        )

        new_run = await PipelineRunService.launch_run(
            session,
            org_id,
            user_id,
            data,
            recorded=RecordedLaunch(
                samplesheet=original.samplesheet_csv,
                parameters=original.parameters_json,
                reference_genome=original.reference_genome,
                samplesheet_snapshot=original.samplesheet_snapshot_csv,
            ),
            input_file_ids=input_file_ids,
        )
        await PipelineRunService._audit_reproduction(session, new_run, original_run_id, user_id)
        return new_run

    @staticmethod
    async def _samples_losing_inputs(
        session: AsyncSession,
        original: PipelineRun,
        sample_ids: list[int] | None,
        input_file_ids: list[int],
        missing: list[int],
    ) -> tuple[set[int], set[int]]:
        """The run's samples that lost any recorded input, and every recorded input of those samples.

        Which sample a recorded input fed comes first from the original run's own record: its
        identity snapshot names each sheet row's sample, and the row holds the file's URI. Deleting a
        file removes its sample links, so current links are only a fallback (a run recorded before
        the snapshot was kept). An input attributable to none of the run's samples is refused: bioAF
        cannot tell which sample to drop, and must not keep a sample that may have lost reads.
        """
        from app.models.sample import sample_files

        run_samples = list(sample_ids or [])
        links = (
            (
                await session.execute(
                    select(sample_files.c.sample_id, sample_files.c.file_id).where(
                        sample_files.c.file_id.in_(input_file_ids), sample_files.c.sample_id.in_(run_samples)
                    )
                )
            ).all()
            if run_samples
            else []
        )
        owners: dict[int, set[int]] = {}
        files_of: dict[int, set[int]] = {}
        recorded = await PipelineRunService._recorded_row_owners(session, original, run_samples, input_file_ids)
        for sample_id, file_id in [*links, *recorded]:
            owners.setdefault(file_id, set()).add(sample_id)
            files_of.setdefault(sample_id, set()).add(file_id)
        orphaned = [f for f in missing if not owners.get(f)]
        if orphaned:
            raise ValidationError(
                "This run cannot be reproduced exactly: input files it used are no longer available and are no "
                f"longer linked to any of its samples (file IDs: {', '.join(map(str, orphaned))}), so bioAF "
                "can’t tell which samples to leave out."
            )
        affected = set().union(*(owners[f] for f in missing))
        removed = set().union(*(files_of[s] for s in affected)) | set(missing)
        return affected, removed

    @staticmethod
    async def _recorded_row_owners(
        session: AsyncSession, original: PipelineRun, run_samples: list[int], input_file_ids: list[int]
    ) -> list[tuple[int, int]]:
        """(sample_id, file_id) pairs read from the original run's identity snapshot.

        Each snapshot row ends with the uuid of the sample it was emitted for; a recorded input
        belongs to a row when one of its URIs (current, original source, legacy) is a cell of it.
        """
        import csv
        import io

        from app.models.file import File

        if not original.samplesheet_snapshot_csv or not run_samples or not input_file_ids:
            return []
        uuid_to_sample = {
            str(u): i
            for i, u in (await session.execute(select(Sample.id, Sample.uuid).where(Sample.id.in_(run_samples)))).all()
            if u is not None
        }
        uris_of: dict[str, set[int]] = {}
        for file_id, *uris in (
            await session.execute(
                select(File.id, File.storage_uri, File.gcs_uri, File.source_storage_uri).where(
                    File.id.in_(input_file_ids)
                )
            )
        ).all():
            for uri in uris:
                if uri:
                    uris_of.setdefault(uri, set()).add(file_id)
        pairs: list[tuple[int, int]] = []
        rows = list(csv.reader(io.StringIO(original.samplesheet_snapshot_csv)))
        for row in rows[1:]:
            if not row:
                continue
            sample_id = uuid_to_sample.get(row[-1])
            if sample_id is None:
                continue
            for cell in row[:-1]:
                for file_id in uris_of.get(cell, ()):
                    pairs.append((sample_id, file_id))
        return pairs

    @staticmethod
    async def _sample_refs(session: AsyncSession, sample_ids: set[int]) -> list[dict]:
        rows = (await session.execute(select(Sample.id, Sample.external_id).where(Sample.id.in_(sample_ids)))).all()
        return [{"id": i, "external_id": e} for i, e in sorted(rows)]

    @staticmethod
    def _recorded_sample_order(original: PipelineRun) -> list[int] | None:
        """The original's samples in the order its sheet listed them.

        Read from the rows the run recorded emitting, each naming its sample. A run recorded before
        those were kept has its samples taken by id; if that is not the order its sheet used, the
        sheet check refuses the reproduction rather than relaunching it reordered.
        """
        linked = {s.id for s in original.samples or []}
        if not linked:
            return None
        ordered: list[int] = []
        for row in original.samplesheet_emitted_json or []:
            sample_id = row.get("sample_id") if isinstance(row, dict) else None
            if sample_id in linked and sample_id not in ordered:
                ordered.append(sample_id)
        return ordered + sorted(linked - set(ordered))

    @staticmethod
    def _stated_sample_values(snapshot: dict) -> dict[str, dict[str, str]]:
        """The per-sample values a run's frozen design recorded, without their authorship stamps."""
        values: dict[str, dict[str, str]] = {}
        for sample_id, columns in (snapshot.get("values") or {}).items():
            if not isinstance(columns, dict):
                continue
            stated = {
                str(column): str(entry.get("value", "")) if isinstance(entry, dict) else str(entry)
                for column, entry in columns.items()
            }
            if stated:
                values[str(sample_id)] = stated
        return values

    @staticmethod
    async def _recorded_input_file_ids(session: AsyncSession, run: PipelineRun) -> list[int]:
        """The input files a catalog run recorded consuming ([] when it recorded none); refuses when
        the selection cannot be established (see app/services/recorded_inputs.py)."""
        from app.services.recorded_inputs import recorded_input_ids

        return await recorded_input_ids(session, run, links_required=False)

    @staticmethod
    async def _used_derived_inputs(session: AsyncSession, run_id: int) -> bool:
        """Whether a run's recorded inputs include derived files, which a launch only uses on request."""
        from app.models.file import File

        derived = await session.execute(
            select(func.count())
            .select_from(PipelineRunInputFile)
            .join(File, File.id == PipelineRunInputFile.file_id)
            .where(
                PipelineRunInputFile.pipeline_run_id == run_id,
                File.source_type.in_(PipelineRunService.DERIVED_SOURCE_TYPES),
            )
        )
        return bool(derived.scalar())

    @staticmethod
    def _only_whole_samples_dropped(expected_snapshot: str | None, actual_snapshot: str) -> bool:
        """Whether every sample left in ``actual_snapshot`` keeps all of its rows from the original.

        Both are identity snapshots: the sheet plus a last column naming each row's sample. A row the
        original could not attribute to a sample, or a run that kept no snapshot, cannot show that a
        drop removed whole samples, so it is refused.
        """
        import csv
        import io

        def by_sample(text: str) -> dict[str, Counter] | None:
            rows = list(csv.reader(io.StringIO(text)))
            if not rows:
                return None
            grouped: dict[str, Counter] = {}
            for row in rows[1:]:
                if not row:
                    continue
                uid = row[-1]
                if not uid:
                    return None
                grouped.setdefault(uid, Counter())[tuple(row[:-1])] += 1
            return grouped

        if not expected_snapshot:
            return False
        expected, actual = by_sample(expected_snapshot), by_sample(actual_snapshot)
        if expected is None or actual is None:
            return False
        return all(uid in expected and rows == expected[uid] for uid, rows in actual.items())

    @staticmethod
    def _sheet_matches(expected: str, actual: str, *, allow_dropped_rows: bool) -> bool:
        """Whether ``actual`` is the recorded sheet, or (on a confirmed drop) that sheet less some rows."""
        if actual == expected:
            return True
        if not allow_dropped_rows:
            return False
        expected_lines, actual_lines = expected.splitlines(), actual.splitlines()
        if not expected_lines or not actual_lines or expected_lines[0] != actual_lines[0]:
            return False
        return Counter(actual_lines[1:]) <= Counter(expected_lines[1:])

    @staticmethod
    async def _audit_reproduction(session: AsyncSession, new_run: PipelineRun, original_run_id: int, user_id: int):
        await log_action(
            session,
            user_id=user_id,
            entity_type="pipeline_run",
            entity_id=new_run.id,
            action="reproduce",
            details={"original_run_id": original_run_id},
        )

    @staticmethod
    async def _reproducible_catalog_key(session: AsyncSession, original: PipelineRun, org_id: int) -> str:
        """The catalog key to relaunch ``original`` with, or a refusal before anything is created.

        The stored key when there is one, and never a fallback from it. A row recorded before the
        key was stored names its pipeline only by ``pipeline_name``, which is the display name; it
        is accepted only when that is exactly a catalog key in this Organization (every nf-core
        entry, whose name and key are the same), never matched as a display name. The launch path
        runs the catalog's current version, so a run made on another version is refused rather than
        silently relaunched on different code.
        """
        if original.pipeline_key:
            key = original.pipeline_key
            pipeline = await PipelineCatalogService.get_pipeline(session, org_id, key)
            if pipeline is None:
                raise ValidationError(
                    f"This run cannot be reproduced: the pipeline it used ({key}) is no longer installed."
                )
        else:
            key = original.pipeline_name
            pipeline = await PipelineCatalogService.get_pipeline(session, org_id, key)
            if pipeline is None:
                raise ValidationError(
                    f"This run cannot be reproduced automatically: it was recorded before bioAF stored "
                    f"which catalog pipeline a run used, and '{original.pipeline_name}' does not name one. "
                    "Launch it again from the pipeline catalog."
                )

        # A missing version on either side is not a match, even against another missing one: neither
        # says which code the run used. Checked before the comparison, so None == None cannot pass.
        recorded, installed = (original.pipeline_version or "").strip(), (pipeline.version or "").strip()
        if not recorded:
            raise ValidationError(
                f"This run cannot be reproduced exactly: it did not record which version of {key} it used."
            )
        if not installed:
            raise ValidationError(
                f"This run cannot be reproduced exactly: the installed {key} has no version to compare with "
                f"the {recorded} the run used."
            )
        if original.pipeline_version != pipeline.version:
            raise ValidationError(
                f"This run cannot be reproduced exactly: it used {key} version "
                f"{original.pipeline_version}, and version {pipeline.version} is installed now."
            )
        return key

    @staticmethod
    async def _resolve_input_files(session: AsyncSession, run) -> list[dict]:
        """Resolve a run's input files to human-readable provenance records.

        The provenance tab previously showed bare file IDs, which are
        meaningless to a user. Resolve each input file to its project,
        experiment, sample, and filename. Prefers the pipeline_run_input_files
        junction (ADR-038); falls back to the legacy input_files_json id list.
        """
        file_ids = [
            row[0]
            for row in (
                await session.execute(
                    text("SELECT file_id FROM pipeline_run_input_files WHERE pipeline_run_id = :rid"),
                    {"rid": run.id},
                )
            ).fetchall()
        ]
        if not file_ids:
            file_ids = list(run.input_files_json or [])
        if not file_ids:
            return []

        rows = (
            (
                await session.execute(
                    text(
                        "SELECT f.id AS file_id, f.filename, "
                        "       e.id AS experiment_id, e.name AS experiment_name, "
                        "       p.id AS project_id, p.name AS project_name, "
                        "       s.id AS sample_id, s.external_id AS sample_external_id "
                        "FROM files f "
                        "LEFT JOIN experiments e ON e.id = f.experiment_id "
                        "LEFT JOIN projects p ON p.id = COALESCE(f.project_id, e.project_id) "
                        "LEFT JOIN sample_files sf ON sf.file_id = f.id "
                        "LEFT JOIN samples s ON s.id = sf.sample_id "
                        "WHERE f.id = ANY(:ids)"
                    ).bindparams(ids=file_ids)
                )
            )
            .mappings()
            .all()
        )

        # One record per file; a file may link to several samples.
        by_file: dict[int, dict] = {}
        for r in rows:
            rec = by_file.get(r["file_id"])
            if rec is None:
                rec = {
                    "file_id": r["file_id"],
                    "filename": r["filename"],
                    "project": {"id": r["project_id"], "name": r["project_name"]} if r["project_id"] else None,
                    "experiment": {"id": r["experiment_id"], "name": r["experiment_name"]}
                    if r["experiment_id"]
                    else None,
                    "samples": [],
                }
                by_file[r["file_id"]] = rec
            if r["sample_id"] and not any(s["id"] == r["sample_id"] for s in rec["samples"]):
                rec["samples"].append({"id": r["sample_id"], "external_id": r["sample_external_id"]})

        # Preserve the input id ordering; include any ids that resolved to no row.
        ordered = [by_file[fid] for fid in file_ids if fid in by_file]
        return ordered

    @staticmethod
    async def export_provenance(session: AsyncSession, run_id: int, org_id: int) -> dict:
        """Export complete provenance for a run of the caller's Organization."""
        run = await PipelineRunService.get_run(session, run_id, org_id)
        if not run:
            raise NotFoundError("Run not found")

        return {
            "run_id": run.id,
            "pipeline_name": run.pipeline_name,
            "pipeline_version": run.pipeline_version,
            "parameters": run.parameters_json,
            "input_files": await PipelineRunService._resolve_input_files(session, run),
            "output_files": run.output_files_json,
            "container_versions": run.container_versions_json,
            "experiment": {
                "id": run.experiment.id,
                "name": run.experiment.name,
            }
            if run.experiment
            else None,
            "samples": [
                {"id": s.id, "external_id": s.external_id, "organism": s.organism} for s in (run.samples or [])
            ],
            "submitted_by": {
                "id": run.submitted_by.id,
                "name": run.submitted_by.name,
                "email": run.submitted_by.email,
            }
            if run.submitted_by
            else None,
            "status": run.status,
            "work_dir": run.work_dir,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "created_at": run.created_at.isoformat() if run.created_at else None,
        }
