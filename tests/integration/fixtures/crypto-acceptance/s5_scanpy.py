"""The S5 Work Node workflow: a small fixed-seed scanpy run on the synthetic AnnData (dec-sec step 05).

    python3 s5_scanpy.py --out s5-result.tsv

Runs in the immutable bioaf-scrna.yml environment. Builds the same 50 x 20 matrix as make_h5ad.py (seed 20261210),
normalizes, log-transforms, runs PCA (random_state fixed) and writes the first two components rounded to 6 places.
The digest depends on the environment's library versions: record it with the Environment Version and compare the
copy saved at Stop with the one written on the node.
"""

import argparse
import hashlib
from importlib.metadata import version

import anndata
import numpy as np
import scanpy as sc

SEED = 20261210

parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("--out", required=True)
args = parser.parse_args()
rng = np.random.Generator(np.random.PCG64(SEED))
adata = anndata.AnnData(rng.poisson(2.0, size=(50, 20)).astype(np.float32))
sc.pp.normalize_total(adata, target_sum=1e4)
sc.pp.log1p(adata)
sc.tl.pca(adata, n_comps=2, random_state=SEED)
with open(args.out, "w", encoding="utf-8") as f:
    for row in adata.obsm["X_pca"]:
        f.write("\t".join(f"{v:.6f}" for v in row) + "\n")
print("sha256", hashlib.sha256(open(args.out, "rb").read()).hexdigest(), "scanpy", version("scanpy"))
