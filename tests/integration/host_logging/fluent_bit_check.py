"""Prepare the EC2 fixture's cases and check what the collector exported against the shared policy.

python3 fluent_bit_check.py prepare WORK INSTALLATION
python3 fluent_bit_check.py check WORK INSTALLATION    prints one JSON summary; exit 1 on any failure
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import corpus  # noqa: E402

WHILE_DOWN = "corpus-while-collector-down"
AFTER = "corpus-after-restart"


def _row(labels: dict, stream: str, line: str) -> str:
    kv = " ".join(f"{k}={v}" for k, v in labels.items())
    return f"{kv}\t{stream}\t{base64.b64encode(line.encode()).decode()}\n"


def prepare(work: Path, installation: str) -> None:
    rows = [_row(c["labels"], c["stream"], c["line"]) for c in corpus.cases(installation)]
    # Docker's own log line handling: a container that prints nothing has no record, so the blank case prints one
    # empty line, like the json-file corpus.
    (work / "cases.tsv").write_text("".join(rows))
    backend = next(c for c in corpus.cases(installation) if c["name"] == "app-record")["labels"]
    (work / "while-down.tsv").write_text(_row(backend, "stdout", corpus._app("INFO", WHILE_DOWN)))
    (work / "after-restart.tsv").write_text(_row(backend, "stdout", corpus._app("WARNING", AFTER)))


def _records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def check(work: Path, installation: str) -> int:
    first = _records(work / "first.jsonl")
    after = _records(work / "after.jsonl")
    want = sorted(
        json.dumps({k: v for k, v in r.items() if k != "name"}, sort_keys=True) for r in corpus.expected(installation)
    )
    got = sorted(json.dumps(r, sort_keys=True) for r in first)
    raw = (work / "first.jsonl").read_text() if (work / "first.jsonl").exists() else ""
    problems: dict = {}
    if corpus.SECRET in raw:
        problems["leaked"] = [g for g in got if corpus.SECRET in g][:5]
    if got != want:
        problems["missing"] = [w for w in want if w not in got]
        problems["unexpected"] = [g for g in got if g not in want]
    messages = [r.get("message") for r in after]
    if messages != [AFTER]:
        problems["after_restart"] = messages
    seconds = int((work / "while-down-seconds").read_text().strip() or 0)
    if seconds > 30:
        problems["blocked_seconds"] = seconds
    if problems:
        print(json.dumps({"result": "fail", **problems}))
        return 1
    print(
        json.dumps(
            {
                "result": "pass",
                "collector": "aws-for-fluent-bit",
                "exported": len(first),
                "cases": len(want),
                "after_restart": len(after),
                "while_down_seconds": seconds,
            }
        )
    )
    return 0


def main(argv: list[str]) -> int:
    command, work, installation = argv
    if command == "prepare":
        prepare(Path(work), installation)
        return 0
    return check(Path(work), installation)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
