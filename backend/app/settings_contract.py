"""The compute-mode contract and safe settings errors, shared by settings, adapters, and the checker.

Kept apart from ``app.config`` so a caller can catch :class:`SettingsError` from a failed
``import app.config`` (``app.cli.check_settings`` does), and so the parser stays a pure function.

``BIOAF_COMPUTE_MODE`` decides only whether the mode-aware adapters simulate their work (``local``) or
contact their real backends. It does not choose the compute stack (``platform_config.compute_stack``)
or the cloud (``platform_config.cloud_provider``).
"""

import re
from enum import StrEnum
from typing import Literal

from pydantic import ValidationError

COMPUTE_MODE_SETTING = "BIOAF_COMPUTE_MODE"


class ComputeMode(StrEnum):
    LOCAL = "local"
    KUBERNETES = "kubernetes"


# Accepted spellings that are not canonical values. ``k8s`` is what production Compose supplied until
# 2026.11 and what existing installs may still set.
COMPUTE_MODE_ALIASES = {"k8s": ComputeMode.KUBERNETES}

ACCEPTED_COMPUTE_MODES = "local, kubernetes (alias k8s)"

COMPUTE_MODE_ADVICE = (
    f"{COMPUTE_MODE_SETTING} must be one of: {ACCEPTED_COMPUTE_MODES}. "
    "Set local for development (simulated compute) or kubernetes for real backends."
)


def parse_compute_mode(value: object) -> ComputeMode:
    """The canonical mode for ``value``: surrounding whitespace and case are ignored; nothing else is.

    Raises ValueError naming the setting and the accepted values, never echoing the rejected input.
    """
    if isinstance(value, ComputeMode):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{COMPUTE_MODE_SETTING} is invalid. {COMPUTE_MODE_ADVICE}")
    normalized = value.strip().lower()
    if normalized in COMPUTE_MODE_ALIASES:
        return COMPUTE_MODE_ALIASES[normalized]
    try:
        return ComputeMode(normalized)
    except ValueError:
        problem = "is empty" if not normalized else "is not a recognized value"
        raise ValueError(f"{COMPUTE_MODE_SETTING} {problem}. {COMPUTE_MODE_ADVICE}") from None


LOG_DELIVERY_SETTING = "BIOAF_LOG_DELIVERY"
LogDelivery = Literal["stdout", "direct"]
LOG_DELIVERY_ADVICE = (
    f"{LOG_DELIVERY_SETTING} must be stdout (the host's collector ships container output; the default) "
    "or direct (the application ships to the cloud log sink itself; only where nothing collects stdout)."
)


def parse_log_delivery(value: object) -> LogDelivery:
    """``stdout`` or ``direct``, ignoring surrounding whitespace and case. Never echoes rejected input.

    The rule itself is ``app.log_delivery_rule``, which ``./bioaf`` runs on the host too.
    """
    from app.log_delivery_rule import normalize

    normalized = normalize(value)
    if normalized == "stdout":
        return "stdout"
    if normalized == "direct":
        return "direct"
    raise ValueError(f"{LOG_DELIVERY_SETTING} is not a recognized value. {LOG_DELIVERY_ADVICE}")


# Optional bootstrap identity (step 05). Unset or empty leaves an installation as it was; the stored
# platform_config values stay authoritative once the database is available. Kept here (not in
# app.platform.cloud_provider) so the parsers stay pure and importable before the database layer.
CLOUD_PROVIDER_SETTING = "BIOAF_CLOUD_PROVIDER"
AWS_ACCOUNT_ID_SETTING = "BIOAF_AWS_ACCOUNT_ID"
AWS_REGION_SETTING = "BIOAF_AWS_REGION"
ACCEPTED_CLOUD_PROVIDERS = ("gcp", "aws")
_AWS_ACCOUNT_ID = re.compile(r"\d{12}")
_AWS_REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-\d{1,2}")


def _normalized(value: object, setting: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{setting} is invalid.")
    return value.strip()


def parse_cloud_provider(value: object) -> str:
    """``gcp``, ``aws``, or ``""`` (absent), ignoring surrounding whitespace and case. Never echoes rejected input."""
    normalized = _normalized(value, CLOUD_PROVIDER_SETTING).lower()
    if not normalized or normalized in ACCEPTED_CLOUD_PROVIDERS:
        return normalized
    raise ValueError(
        f"{CLOUD_PROVIDER_SETTING} is not a recognized value. Leave it unset or set one of: "
        f"{', '.join(ACCEPTED_CLOUD_PROVIDERS)}."
    )


def parse_aws_account_id(value: object) -> str:
    """A 12-digit AWS account id, or ``""``. Never echoes rejected input."""
    normalized = _normalized(value, AWS_ACCOUNT_ID_SETTING)
    if not normalized or _AWS_ACCOUNT_ID.fullmatch(normalized):
        return normalized
    raise ValueError(f"{AWS_ACCOUNT_ID_SETTING} must be empty or a 12-digit AWS account id.")


def parse_aws_region(value: object) -> str:
    """An AWS region name such as ``us-east-1``, or ``""``. Never echoes rejected input."""
    normalized = _normalized(value, AWS_REGION_SETTING)
    if not normalized or _AWS_REGION.fullmatch(normalized):
        return normalized
    raise ValueError(f"{AWS_REGION_SETTING} must be empty or an AWS region name such as us-east-1.")


def is_simulated(mode: str) -> bool:
    """True when adapters built for ``mode`` simulate their work instead of contacting real backends."""
    return mode == ComputeMode.LOCAL


class SettingsError(Exception):
    """Application settings were rejected. The message is safe to print: it carries no input values."""


def describe_settings_error(exc: ValidationError, env_prefix: str = "BIOAF_") -> str:
    """One line per rejected setting, built from field locations and messages only (never inputs)."""
    lines = ["Application settings are invalid:"]
    for error in exc.errors(include_url=False, include_input=False, include_context=False):
        field = ".".join(str(part) for part in error["loc"])
        name = f"{env_prefix}{field}".upper()
        if name == COMPUTE_MODE_SETTING:
            problem = "is not set" if error["type"] == "missing" else "is invalid"
            lines.append(f"  {COMPUTE_MODE_SETTING} {problem}. {COMPUTE_MODE_ADVICE}")
        else:
            lines.append(f"  {name}: {error['msg']}")
    return "\n".join(lines)
