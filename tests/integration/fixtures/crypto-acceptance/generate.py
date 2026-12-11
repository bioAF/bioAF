"""Generate the fixed S1-S7 acceptance inputs and expected outputs (dec-sec step 05).

    python3 -I tests/integration/fixtures/crypto-acceptance/generate.py --out <dir>

Writes transfer-1mib.bin and transfer-16mib.bin (SHAKE-256 streams of fixed seeds: non-sensitive, incompressible,
byte-for-byte reproducible), s2-output.txt ("42") and s3-output.txt ("21"). Their SHA-256 values are committed in
expected.json. Standard library only; nothing is downloaded.
"""

from __future__ import annotations

import argparse
import hashlib
import os

FILES = {
    "transfer-1mib.bin": ("bioaf-dec-sec-05-transfer-1mib", 1 << 20),
    "transfer-16mib.bin": ("bioaf-dec-sec-05-transfer-16mib", 16 << 20),
}
TEXT = {"s2-output.txt": "42\n", "s3-output.txt": "21\n"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    for name, (seed, size) in FILES.items():
        with open(os.path.join(args.out, name), "wb") as f:
            f.write(hashlib.shake_256(seed.encode()).digest(size))
    for name, text in TEXT.items():
        with open(os.path.join(args.out, name), "w", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
