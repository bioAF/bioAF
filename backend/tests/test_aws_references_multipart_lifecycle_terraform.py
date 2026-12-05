"""The AWS references bucket removes multipart uploads left incomplete for 7 days.

bioAF records every multipart upload it starts (browser parts and URL-import outputs) and settlement
aborts what is abandoned; this rule is the fallback for an upload whose abort never succeeded. Seven
days is longer than a reference browser session lives (6 days), so it never removes a live upload.
Text checks of the module (the repository's Terraform test style); CI runs fmt and validate.
"""

from tests.test_aws_storage_cors_terraform import _block, _main


def test_incomplete_multipart_uploads_in_the_references_bucket_are_aborted_after_seven_days():
    block = _block(_main(), 'resource "aws_s3_bucket_lifecycle_configuration" "references"')
    assert 'aws_s3_bucket.store["references"].id' in block
    abort = _block(block, "abort_incomplete_multipart_upload")
    assert "days_after_initiation = 7" in abort
    assert "expiration" not in block.replace("abort_incomplete_multipart_upload", "")  # nothing else expires


def test_the_rule_outlives_a_reference_browser_upload_session():
    from app.services.reference_uploads import RESUMABLE_SESSION_TTL

    assert RESUMABLE_SESSION_TTL.days < 7
