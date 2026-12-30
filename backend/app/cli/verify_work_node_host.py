"""Verify a Work Node's SSH host identity with bioAF down: ``python -m app.cli.verify_work_node_host``.

For the installation operator, with existing read-only cloud permissions (``ec2:DescribeInstances``
and ``cloudtrail:LookupEvents`` on AWS; ``compute.instances.get`` and ``compute.zoneOperations.list``
on GCP). With ``--database`` the committed binding is read with the documented projection query;
without it, the provider's record of the original creation is the trusted record. See
docs/operations/work-node-host-verification.md.

Prints one JSON object: ``verified``, ``reason``, ``fingerprint``, ``address``, ``instance_id``. Exit
status: 0 verified; 2 verification refused (show nothing to the scientist); 1 the check could not run.
Never prints metadata, user data, startup scripts or audit events.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict

EX_VERIFIED = 0
EX_ERROR = 1
EX_REFUSED = 2


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="verify_work_node_host")
    p.add_argument("--provider", choices=["ec2", "gce"], required=True)
    p.add_argument("--session", type=int, required=True, help="the Work Node session ID")
    p.add_argument("--owner", type=int, required=True, help="the owner's user ID")
    p.add_argument("--organization", type=int, help="the Organization ID (with --database)")
    p.add_argument("--database", action="store_true", help="read the committed binding from PostgreSQL")
    p.add_argument("--instance-id", help="EC2 instance ID")
    p.add_argument("--region", help="AWS region")
    p.add_argument("--installation", help="AWS ownership tag value (<account>-<region>)")
    p.add_argument("--project", help="GCP project")
    p.add_argument("--zone", help="GCE zone")
    p.add_argument("--name", help="GCE VM name")
    p.add_argument(
        "--launcher",
        help="without --database: the installation backend's identity that launches Work Nodes "
        "(its IAM role ARN on AWS, its service account email on GCP)",
    )
    return p


async def _binding(args) -> dict | None:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.config import settings
    from app.services.work_node_host_verification import binding_from_database

    engine = create_async_engine(settings.database_url)
    try:
        async with async_sessionmaker(engine, class_=AsyncSession)() as session:
            return await binding_from_database(
                session, organization_id=args.organization, session_id=args.session, owner_user_id=args.owner
            )
    finally:
        await engine.dispose()


def run(args, *, ec2=None, trail=None, instances=None, operations=None, binding=None):
    from app.services.work_node_host_verification import verify_ec2, verify_gce

    if args.provider == "ec2":
        if ec2 is None or trail is None:
            from app.adapters.work_nodes.host_verification import clients

            ec2, trail = clients("ec2", args.region)
        return verify_ec2(
            ec2,
            trail,
            instance_id=args.instance_id,
            installation=args.installation,
            binding=binding,
            session_id=args.session,
            user_id=args.owner,
            launcher=args.launcher,
        )
    if instances is None or operations is None:
        from app.adapters.work_nodes.host_verification import clients

        instances, operations = clients("gce")
    return verify_gce(
        instances,
        operations,
        project=args.project,
        zone=args.zone,
        name=args.name,
        binding=binding,
        session_id=args.session,
        user_id=args.owner,
        launcher=args.launcher,
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        binding = asyncio.run(_binding(args)) if args.database else None
        if args.database and binding is None:
            print(json.dumps({"verified": False, "reason": "identity: no such session for this owner"}))
            return EX_REFUSED
        result = run(args, binding=binding)
    except Exception as exc:
        print(json.dumps({"verified": False, "reason": f"check failed: {type(exc).__name__}"}))
        return EX_ERROR
    print(json.dumps(asdict(result)))
    return EX_VERIFIED if result.verified else EX_REFUSED


if __name__ == "__main__":
    sys.exit(main())
