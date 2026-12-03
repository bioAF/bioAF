"""The AWS working bucket accepts the browser's Lab Document part uploads (CORS), and nothing more.

A browser sends each part of an S3 multipart document upload straight to its presigned link in the
working bucket, then reads the part's ETag to report it at completion. Without a CORS rule the
preflight fails; without ``ETag`` exposed the browser cannot read it. Origins are ``*`` like the
existing ingest/references rules and GCP's buckets (owner decision): CORS is browser policy, not
authorization, so the signed part link stays the only grant.

Text checks of the module (the repository's Terraform test style); CI runs fmt and validate.
"""

from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "terraform" / "aws" / "modules" / "storage"


def _main() -> str:
    return (MODULE / "main.tf").read_text()


def _block(text: str, header: str) -> str:
    start = text.index(header)
    depth, i = 0, text.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        i += 1
        if depth == 0:
            return text[start:i]


def _rule(store: str) -> dict[str, str]:
    block = _block(_main(), f'resource "aws_s3_bucket_cors_configuration" "{store}"')
    rule = _block(block, "cors_rule")
    fields = {}
    for line in rule.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            fields[key.strip()] = value.split("#", 1)[0].strip()
    header = block.split("cors_rule", 1)[0]
    fields["bucket"] = next(line.split("=", 1)[1].strip() for line in header.splitlines() if "=" in line)
    return fields


def test_the_working_bucket_takes_part_puts_from_the_browser_and_exposes_their_etag():
    rule = _rule("working")
    assert rule["bucket"] == 'aws_s3_bucket.store["working"].id'
    assert rule["allowed_methods"] == '["PUT"]'
    assert rule["allowed_origins"] == '["*"]'
    assert rule["expose_headers"] == '["ETag"]'


def test_the_existing_ingest_and_references_rules_are_unchanged():
    assert _rule("ingest")["allowed_methods"] == '["PUT"]'
    assert _rule("references")["allowed_methods"] == '["PUT", "POST"]'
    for store in ("ingest", "references"):
        assert _rule(store)["expose_headers"] == '["ETag"]'
        assert _rule(store)["allowed_origins"] == '["*"]'


def test_no_other_bucket_gains_browser_access():
    stores = [
        line.split('"')[3]
        for line in _main().splitlines()
        if line.startswith('resource "aws_s3_bucket_cors_configuration"')
    ]
    assert sorted(stores) == ["ingest", "references", "working"]
