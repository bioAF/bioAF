"""AWS credentials validation provider (sibling of ``validation/gcp.py``).

Confirms the install's AWS credentials (the EC2 instance profile / ambient
provider chain) resolve and match the configured account, so the setup wizard
and the AWS settings panel can gate infrastructure deploy the way the GCP path
does. boto3 lives here, behind the BAL boundary (the layering guard forbids it
in the service layer).

The check set is intentionally lighter than the GCP permission probe: AWS auth
is the ambient instance profile (there is no key to validate) and the starter
IAM policy is resource-scoped, so a broad permission probe would false-negative.
We verify that the credentials resolve (STS GetCallerIdentity), that the live
account matches the configured account, and that a region is set: enough to
prove the app's ambient-credential S3 / Terraform path will authenticate before
a deploy.

The STS client comes from the AWS credentials provider, so validation and the
service calls resolve the same credential authority with the same bounded
timeouts and retries. A failure is reported with a fixed, category-specific
message and next step, never the provider's exception text (which is neither
safe to show nor safe to store in ``aws_validation_status``).
"""

from __future__ import annotations

import logging

from app.adapters.credentials.aws import AwsCredentialBudgets, AwsCredentialsProvider
from app.adapters.credentials.base import CredentialFailureCategory
from app.adapters.credentials.blocking import SingleFlightBlocking
from app.schemas.aws_config import AwsValidationCheck, AwsValidationResult

logger = logging.getLogger("bioaf.validation.aws")

# STS validation including credential acquisition (plan step 05: 20 seconds).
_VALIDATION_SECONDS = AwsCredentialBudgets().validation_seconds

# Owned, single-flight validation work (keyed by account and region).
validations = SingleFlightBlocking("aws-credential-validation")

_PREFIX = "Could not resolve AWS credentials"
_FAILURE_MESSAGES = {
    CredentialFailureCategory.UNAVAILABLE: (
        f"{_PREFIX}: no credentials were available from the instance profile. Check that the bioaf-app instance "
        "profile is attached to this VM and that the instance metadata service (IMDSv2) is reachable, then validate "
        "again."
    ),
    CredentialFailureCategory.AUTH: (
        f"{_PREFIX}: AWS rejected the credentials or they have expired. Check the bioaf-app instance profile, then "
        "validate again."
    ),
    CredentialFailureCategory.DENIED: (
        f"{_PREFIX}: AWS denied sts:GetCallerIdentity for this principal. Check the bioaf-app role's policies and "
        "permission boundary."
    ),
    CredentialFailureCategory.TIMEOUT: (
        f"{_PREFIX}: the request to AWS STS timed out. Check this VM's outbound network access, then validate again."
    ),
    CredentialFailureCategory.TRANSPORT: (
        f"{_PREFIX}: could not reach AWS STS. Check this VM's outbound network access and DNS, then validate again."
    ),
}


def _get_sts_client(region: str | None):
    """Build an STS client from the AWS credentials provider (the bounded standard chain).

    The single seam tests patch to inject a fake STS client.
    """
    return AwsCredentialsProvider().client("sts", region)


def _failure_message(exc: BaseException) -> str:
    category = AwsCredentialsProvider().failure_category(exc)
    logger.warning(
        "AWS credential validation failed: category=%s exception_type=%s",
        category.value if category else "unexpected",
        type(exc).__name__,
    )
    if category in _FAILURE_MESSAGES:
        return _FAILURE_MESSAGES[category]
    return f"{_PREFIX} (unexpected {type(exc).__name__}). Check the backend logs, then validate again."


def _failed(message: str) -> AwsValidationResult:
    return AwsValidationResult(
        passed=False, checks=[AwsValidationCheck(name="credentials", passed=False, message=message)]
    )


async def validate_aws_credentials_bounded(*, account_id: str | None, region: str | None) -> AwsValidationResult:
    """``validate_aws_credentials`` off the event loop, within the 20-second validation budget.

    The budget bounds the wait. The STS call (connect and read timeouts, two attempts) runs owned and single-flight
    (``validations``): a wait that gives up leaves tracked work, and a repeated request joins it.
    """
    try:
        return await validations.run(
            (account_id, region),
            lambda: validate_aws_credentials(account_id=account_id, region=region),
            timeout=_VALIDATION_SECONDS,
        )
    except TimeoutError:
        logger.warning("AWS credential validation failed: category=timeout exception_type=budget")
        return _failed(_FAILURE_MESSAGES[CredentialFailureCategory.TIMEOUT])


def validate_aws_credentials(*, account_id: str | None, region: str | None) -> AwsValidationResult:
    """Validate the ambient AWS credentials via STS GetCallerIdentity."""
    checks: list[AwsValidationCheck] = []

    # Check 1: credentials resolve via the ambient chain (instance profile).
    try:
        identity = _get_sts_client(region).get_caller_identity()
    except Exception as exc:  # boto3/botocore raise many types; classified, never echoed
        return _failed(_failure_message(exc))

    caller_account = identity.get("Account")
    caller_arn = identity.get("Arn", "")
    checks.append(
        AwsValidationCheck(
            name="credentials",
            passed=True,
            message=f"Credentials resolved ({caller_arn or 'unknown principal'})",
        )
    )

    # Check 2: the live account matches the configured account (when one is set).
    if account_id:
        matches = caller_account == account_id
        checks.append(
            AwsValidationCheck(
                name="account_match",
                passed=matches,
                message=(
                    f"Caller account {caller_account} matches configured {account_id}"
                    if matches
                    else f"Caller account {caller_account} does not match configured {account_id}"
                ),
            )
        )
    else:
        checks.append(
            AwsValidationCheck(
                name="account_match",
                passed=True,
                message=f"Using detected account {caller_account}",
            )
        )

    # Check 3: a region must be set for the S3 / Terraform backends to address.
    region_ok = bool(region)
    checks.append(
        AwsValidationCheck(
            name="region",
            passed=region_ok,
            message=f"Region {region}" if region_ok else "No region configured",
        )
    )

    return AwsValidationResult(
        passed=all(c.passed for c in checks),
        checks=checks,
        account_id=caller_account,
    )
