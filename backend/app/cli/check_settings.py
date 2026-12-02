"""Validate the backend's settings without starting it: ``python -m app.cli.check_settings [--recovery|--signing-key]``.

The entrypoint runs it before the server; backend-init runs it before mounts and schema work; ``./bioaf update``
and ``./bioaf migrate`` run it in a one-off container. It imports the one settings boundary (``app.config``) and
the credential admission core, and nothing that opens a database or provider connection.

Checks: the settings parse, Secret Manager is not enabled outside development, and credential admission
(app/credential_admission.py) accepts the signing key and every keyring entry. ``--recovery`` is the offline keyring
recovery's check: published readers may stay under an unpublished primary and the signing key is not checked.
``--signing-key`` checks only the signing key (``BIOAF_JWT_SECRET_KEY`` under ``BIOAF_ENVIRONMENT``), reading the
environment directly and never ``app.config``: the keyring recovery runs it before anything is projected or changed,
so a published signing key stops recovery before any ciphertext is rewritten.

Exit status: 0 valid, 78 (EX_CONFIG) settings rejected, 64 an unknown argument, 1 the check itself could not run.
Messages carry setting names and accepted values, never input values. Recovery steps belong to the caller.
"""

import importlib
import sys

EX_CONFIG = 78
EX_USAGE = 64


def main() -> int:
    args = sys.argv[1:]
    if args not in ([], ["--recovery"], ["--signing-key"]):
        print("usage: python -m app.cli.check_settings [--recovery|--signing-key]", file=sys.stderr)
        return EX_USAGE
    if args == ["--signing-key"]:
        return _check_signing_key()
    recovery = args == ["--recovery"]
    from app.settings_contract import SettingsError, is_simulated

    try:
        config = importlib.import_module("app.config")
        from app.credential_admission import admit

        admit(config.settings, recovery=recovery)
    except SettingsError as exc:
        print(f"bioAF configuration error. {exc}", file=sys.stderr)
        print(
            "Correct the launcher configuration (the Compose env file or the container environment).",
            file=sys.stderr,
        )
        return EX_CONFIG
    except Exception as exc:
        print(f"bioAF could not check its settings ({type(exc).__name__}).", file=sys.stderr)
        return 1
    if recovery:
        print("bioAF settings are valid for keyring recovery (published readers allowed under a new primary).")
        return 0
    mode = config.settings.compute_mode
    simulation = "enabled" if is_simulated(mode) else "disabled"
    print(f"bioAF settings are valid: compute mode {mode.value} (simulation {simulation}).")
    return 0


def _check_signing_key() -> int:
    import os

    from app.settings_contract import SettingsError

    try:
        from app.credential_admission import check_jwt_secret

        check_jwt_secret(
            os.environ.get("BIOAF_JWT_SECRET_KEY", ""),
            environment=os.environ.get("BIOAF_ENVIRONMENT", "production"),
        )
    except SettingsError as exc:
        print(f"bioAF configuration error. {exc}", file=sys.stderr)
        return EX_CONFIG
    except Exception as exc:
        print(f"bioAF could not check its signing key ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print("bioAF signing key is acceptable.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
