"""Write the S6 synthetic AnnData (50 cells x 20 genes) with a fixed seed (dec-sec step 05).

    python3 make_h5ad.py --out anndata-50x20.h5ad

Needs numpy and anndata (run it in a bioAF notebook or Work Node environment). Counts come from numpy's PCG64 with
seed 20261210, so the matrix is reproducible; the .h5ad bytes depend on the anndata/h5py versions, so record the
written file's SHA-256 and those versions in the run manifest rather than expecting a committed digest.
"""

import argparse
import hashlib
from importlib.metadata import version

import anndata
import numpy as np

SEED = 20261210

parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("--out", required=True)
args = parser.parse_args()
rng = np.random.Generator(np.random.PCG64(SEED))
counts = rng.poisson(2.0, size=(50, 20)).astype(np.float32)
adata = anndata.AnnData(counts)
adata.obs_names = [f"cell-{i:02d}" for i in range(50)]
adata.var_names = [f"gene-{j:02d}" for j in range(20)]
adata.write_h5ad(args.out)
print("sha256", hashlib.sha256(open(args.out, "rb").read()).hexdigest(), "anndata", version("anndata"))
