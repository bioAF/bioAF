"""The test helper that sets platform_config values works whether or not migrations seeded the key."""

import pytest
from sqlalchemy import select

from app.models.component import PlatformConfig
from tests.support.platform_config import set_platform_config


async def _values(session) -> dict[str, str | None]:
    rows = (await session.execute(select(PlatformConfig.key, PlatformConfig.value))).all()
    return dict(rows)


@pytest.mark.asyncio
async def test_a_new_key_is_inserted_and_an_existing_one_is_replaced(session):
    session.add(PlatformConfig(key="raw_bucket_name", value="null"))
    await session.flush()

    await set_platform_config(session, raw_bucket_name="bioaf-raw-test", probe_only_key="x")
    await set_platform_config(session, probe_only_key="y")

    values = await _values(session)
    assert values["raw_bucket_name"] == "bioaf-raw-test"
    assert values["probe_only_key"] == "y"
    rows = (await session.execute(select(PlatformConfig).where(PlatformConfig.key == "raw_bucket_name"))).all()
    assert len(rows) == 1
