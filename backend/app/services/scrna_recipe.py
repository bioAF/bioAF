"""The built-in scientific (scRNA) image's Dockerfile, rendered from the shared notebook runtime contract.

No settings, database or secrets: notebook_image_service uploads it for cloud builds, and
app/cli/render_scrna_image.py renders it for scripts/build-scrna-image.sh. ``__STORAGE_PIP_PACKAGES__`` is filled
with the storage target's client packages by the caller.
"""

from __future__ import annotations

from app.services import notebook_runtime

# Dockerfile is embedded so it can be built from the running backend
# container without needing the source repo on disk.
DOCKERFILE_CONTENT = """\
# Pinned for reproducibility (postmortem of build 28b547ac: floating :latest left
# R 4.1.2 too old for current packages). Bump these ARGs deliberately; never float
# to :latest. After changing a pin, validate with a Cloud Build, then lock results.
FROM __NOTEBOOK_BASE_IMAGE__

USER root

# ---- Version pins (single source of truth) ----
ARG R_VERSION=4.6.2
# SHA-256 of r-${R_VERSION}_1_amd64.deb (ubuntu-2604), computed from the HTTPS download on 2026-11-28 (Posit publishes
# no checksum for it); checked before the package is installed. Move it with R_VERSION.
ARG R_SHA256=a32545ed879b04c86474b9de0dc33202933cd51dc19a9520b0dbff7c478118d9
ARG BIOC_VERSION=3.24
ARG CRAN_SNAPSHOT=2026-11-20
ARG PRESTO_REF=a24772a135c7895a8183b007376050556c60a05b

# System libraries. Several of these are the reason R/Python packages fail to
# build or load if absent: libglpk (igraph), libopenblas (igraph.so links
# libopenblas.so.0 at runtime; without it igraph fails to load and cascades to
# Seurat/scran/batchelor/clusterProfiler), libgsl, libgeos (spatial), cairo/xt/
# harfbuzz/fribidi (tidyverse graphics via ragg and textshaping), and HDF5 for
# .h5 / .h5ad I/O. The base image is Ubuntu 26.04 (resolute).
RUN apt-get update && apt-get install -y --no-install-recommends \\
    libhdf5-dev libcurl4-openssl-dev libssl-dev libxml2-dev \\
    libglpk-dev libopenblas-dev libgsl-dev libgeos-dev libfftw3-dev cmake \\
    libcairo2-dev libxt-dev libfontconfig1-dev \\
    libharfbuzz-dev libfribidi-dev \\
    libpng-dev libtiff-dev libjpeg-dev \\
    build-essential gfortran \\
    gdebi-core wget \\
    git openssh-client \\
    && rm -rf /var/lib/apt/lists/*

# Pinned R from Posit r-builds (exact, reproducible) instead of the distribution's
# r-base, which follows Ubuntu's release rather than CRAN/Bioconductor (jammy's R 4.1.2
# left yulab.utils/ggfun/Matrix 'not available'). r-builds keeps every version on its
# CDN, so R_VERSION is durably pinnable; Bioconductor 3.24 is the release for R 4.6.
RUN wget -q https://cdn.posit.co/r/ubuntu-2604/pkgs/r-${R_VERSION}_1_amd64.deb \\
    && echo "${R_SHA256}  r-${R_VERSION}_1_amd64.deb" | sha256sum -c - \\
    && apt-get update \\
    && gdebi -n r-${R_VERSION}_1_amd64.deb \\
    && rm r-${R_VERSION}_1_amd64.deb \\
    && rm -rf /var/lib/apt/lists/* \\
    && ln -sf /opt/R/${R_VERSION}/bin/R /usr/local/bin/R \\
    && ln -sf /opt/R/${R_VERSION}/bin/Rscript /usr/local/bin/Rscript

# Python: single-cell, bulk RNA-seq, and general bioinformatics
RUN pip install --no-cache-dir \\
    scanpy==1.13.0 anndata==0.13.4 muon==0.2.1 scvi-tools==1.5.2 \\
    leidenalg==0.12.0 python-igraph==1.0.0 harmonypy==2.1.0 scanorama==1.7.4 bbknn==1.6.0 \\
    scrublet==0.2.3 doubletdetection==4.3.0.post1 celltypist==1.7.1 decoupler==2.3.1 gseapy==1.3.2 \\
    scikit-misc==0.5.3 statsmodels==0.15.0 scvelo==0.3.4 \\
    pandas==3.1.1 numpy==2.5.5 scipy==1.18.1 seaborn==0.13.2 plotly==7.2.0 \\
    umap-learn==0.6.0 pybiomart==0.2.0 biopython==1.88 pysam==0.24.1 anndata2ri==3.0.0 \\
    __STORAGE_PIP_PACKAGES__

# R extracts every archive (GitHub, CRAN, Bioconductor) with its internal tar. GNU tar in this base
# cannot create directories or files on the 4.14 kernel AWS CodeBuild runs ("Cannot mkdir: Function not
# implemented"). Build ARGs reach each RUN below but are not kept in the image users run.
ARG TAR=internal
ARG R_INSTALL_TAR=internal

# Install R packages as precompiled binaries from a DATED Posit P3M snapshot, so
# every CRAN version is frozen to that date (reproducible) and builds are fast
# (no source compilation, which is also what avoided the igraph/openblas link).
# Combined with the verification step below, silent package failures are caught.
RUN echo "options(repos = c(P3M = 'https://packagemanager.posit.co/cran/__linux__/resolute/${CRAN_SNAPSHOT}'))" >> /opt/R/${R_VERSION}/lib/R/etc/Rprofile.site
RUN echo 'options(HTTPUserAgent = sprintf("R/%s R (%s)", getRversion(), paste(getRversion(), R.version$platform, R.version$arch, R.version$os)))' >> /opt/R/${R_VERSION}/lib/R/etc/Rprofile.site

# R / CRAN: Seurat stack, single-cell helpers, plotting, dev tooling. IRkernel is the R
# Jupyter kernel; headless notebook execution (lit_validation Level-3, `jupyter nbconvert
# --execute` on the R DE/DA templates) needs it registered as a kernelspec named "ir".
RUN R -e "install.packages(c('Seurat','SeuratObject','Matrix','harmony','future','tidyverse','data.table','patchwork','cowplot','ggplot2','pheatmap','RColorBrewer','viridis','devtools','remotes','R.utils','BiocManager','IRkernel'))"

# Register the R kernel system-wide (as root) so nbconvert finds "ir" when it runs a
# headless R notebook as the jovyan user.
RUN R -e "IRkernel::installspec(user = FALSE)"

# hdf5r built from source links whatever HDF5 its configure finds first, which in
# this base image is conda's (libhdf5_hl.so.310) -- not on the runtime linker path,
# so the package fails to load. Force it against the system HDF5 from libhdf5-dev
# (libhdf5_hl.so.*, on the standard path) via the system h5cc wrapper.
RUN R -e "install.packages('hdf5r', configure.args='--with-hdf5=/usr/bin/h5cc')"

# presto (fast Wilcoxon for Seurat FindMarkers) ships only from GitHub; pinned to a commit
RUN R -e "remotes::install_github('immunogenomics/presto', ref='${PRESTO_REF}', upgrade='never', build=FALSE)"

# BASILISK_USE_SYSTEM_DIR puts basilisk environments in the R library rather than a per-user cache, so
# the jovyan user finds the one built here instead of building its own. It must be set BEFORE
# zellkonverter is installed: in this mode basilisk builds a client's environment only at the client's
# install and refuses to build it later, so setting it afterwards failed the prewarm below.
ENV BASILISK_USE_SYSTEM_DIR=1

__BASILISK_PYTHONS__
# Bioconductor 3.24's basilisk builds those environments as virtualenvs on the interpreters above, and
# reticulate otherwise keeps its Python state under $HOME. The notebook pod mounts its home volume over
# /home/jovyan, so anything installed there is hidden at runtime (readH5AD failed in every session when
# pyenv's Pythons lived there). HOME is a fixed image path for this install only.
#
# R / Bioconductor: pinned release, single-cell, bulk DE, enrichment, annotation
RUN HOME=/opt/bioaf-basilisk-python R -e "BiocManager::install(version='${BIOC_VERSION}', update=FALSE, ask=FALSE); BiocManager::install(c('SingleCellExperiment','scater','scran','scuttle','glmGamPoi','batchelor','DropletUtils','SingleR','celldex','zellkonverter','DESeq2','edgeR','limma','clusterProfiler','fgsea','ComplexHeatmap','EnhancedVolcano','org.Hs.eg.db','org.Mm.eg.db','AnnotationDbi'), update=FALSE, ask=FALSE)"

# Fail the build if any expected package is missing. install.packages() and
# BiocManager::install() exit 0 even when a package fails to install, which is
# how images previously shipped without Seurat. This is the guardrail.
RUN R -e "req <- c('Seurat','SeuratObject','hdf5r','harmony','presto','SingleCellExperiment','scater','scran','glmGamPoi','batchelor','DropletUtils','SingleR','zellkonverter','DESeq2','edgeR','limma','clusterProfiler','fgsea','ComplexHeatmap','org.Hs.eg.db','IRkernel'); missing <- req[!req %in% rownames(installed.packages())]; if (length(missing) > 0) stop(paste('Missing R packages:', paste(missing, collapse=', '))); cat('R package check passed')"

# Build zellkonverter's basilisk environment HERE, not in the pod at runtime.
#
# `readH5AD` is how every Level-3 scRNA reproduction reads its input, and its default reader is a
# PYTHON one: basilisk stands up a private conda environment the first time it is called. Nothing
# called it during the build, so the guard above only proved the package was INSTALLED, and every
# run paid a full conda solve inside its own pod -- uncached, and an undeclared hard dependency on
# conda-forge being reachable from the cluster.
#
# The environment itself is built when zellkonverter installs (BASILISK_USE_SYSTEM_DIR, above).
#
# Reading a real file is also the only thing that proves the reader WORKS, which package presence
# never did. The h5ad written here mirrors what `mtx_to_h5ad_star.py` emits (obs["sample"], a
# `count` layer, symbols in var["gene_symbol"], Ensembl ids as the index) so a shape change upstream
# fails the build rather than a study.
RUN python -c "\
import anndata as ad, numpy as np; \
from scipy.sparse import csr_matrix; \
a = ad.AnnData(X=csr_matrix(np.ones((4, 3), dtype='float32'))); \
a.obs['sample'] = 'PREWARM'; \
a.layers['count'] = a.X.copy(); \
a.var['gene_symbol'] = ['A', 'B', 'C']; \
a.var['gene_ids'] = ['ENSG1.1', 'ENSG2.1', 'ENSG3.1']; \
a.var.index = ['ENSG1', 'ENSG2', 'ENSG3']; \
a.write_h5ad('/tmp/prewarm.h5ad')"
RUN R -e "sce <- zellkonverter::readH5AD('/tmp/prewarm.h5ad', use_hdf5 = FALSE); \
stopifnot('sample' %in% colnames(SummarizedExperiment::colData(sce))); \
stopifnot('gene_symbol' %in% colnames(SummarizedExperiment::rowData(sce))); \
cat('zellkonverter readH5AD ok; assays:', paste(SummarizedExperiment::assayNames(sce), collapse=','), '\\n')" \
    && rm -f /tmp/prewarm.h5ad

# The prewarm above runs with the build's /home/jovyan in place; the pod mounts a volume over it. Fail if any
# basilisk environment still depends on a path under /home (an interpreter symlink or a venv home).
RUN B=/opt/R/${R_VERSION}/lib/R/library/zellkonverter/basilisk; \\
    if find "$B" -lname '/home/*' | grep -q . || grep -ls '^home = /home/' "$B"/*/pyvenv.cfg | grep -q .; then \\
      echo 'ERROR: a basilisk environment depends on /home, which the notebook pod replaces' && exit 1; fi

# Verify the R Jupyter kernel is registered (headless nbconvert needs the "ir" kernelspec).
RUN jupyter kernelspec list | grep -qi '\\bir\\b' || (echo 'ERROR: IRkernel spec not registered' && exit 1)

# Verify the key Python imports resolve too
RUN python -c "import scanpy, anndata, scvi, muon, harmonypy, scanorama, scrublet, celltypist, decoupler, gseapy, scvelo; print('Python deps ok')"

"""

# The exact Pythons zellkonverter 1.24 (Bioconductor 3.24) asks basilisk for. Without them basilisk has pyenv
# compile each from source with LTO, ~45-60 minutes of the build. Move these with BIOC_VERSION.
BASILISK_PYTHONS = ("3.9.23", "3.11.13", "3.12.11", "3.13.3", "3.14.10")
# uv's python-build-standalone index carries every version above (0.13.5, the backend's pin, lacks 3.14.10).
UV_IMAGE = "ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85"
BASILISK_PYTHON_DIR = "/opt/bioaf-basilisk-python"


def _basilisk_pythons() -> str:
    env = " \\\n    ".join(
        f"BASILISK_CUSTOM_PYTHON_{v.replace('.', '_')}="
        f"{BASILISK_PYTHON_DIR}/cpython-{v}-linux-x86_64-gnu/bin/python{'.'.join(v.split('.')[:2])}"
        for v in BASILISK_PYTHONS
    )
    return (
        "# Prebuilt interpreters for basilisk, installed by uv (which checks each download against its recorded\n"
        "# SHA-256) instead of compiled by pyenv. BASILISK_NO_PYENV makes a version missing here fail the\n"
        "# zellkonverter install, which the package check below then reports, rather than compile silently.\n"
        f"COPY --from={UV_IMAGE} /uv /usr/local/bin/uv\n"
        f"RUN UV_PYTHON_INSTALL_DIR={BASILISK_PYTHON_DIR} uv python install --no-bin --no-cache "
        f"{' '.join(BASILISK_PYTHONS)}\n"
        f"ENV BASILISK_NO_PYENV=1 \\\n    {env}\n"
    )


DOCKERFILE_CONTENT = DOCKERFILE_CONTENT.replace("__BASILISK_PYTHONS__", _basilisk_pythons())

# RStudio Server, the notebook user and the capability check come from the shared runtime contract
# (plan 03.5B), so this image and notebook EnvironmentVersions are held to the same proof.
DOCKERFILE_CONTENT = DOCKERFILE_CONTENT.replace("__NOTEBOOK_BASE_IMAGE__", notebook_runtime.NOTEBOOK_BASE_IMAGE)
DOCKERFILE_CONTENT += notebook_runtime.runtime_layer(r_home=None) + notebook_runtime.check_step(require_rstudio=True)
