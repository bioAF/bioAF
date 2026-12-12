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
    session.add(PlatformConfig(key="probe_existing_key", value="null"))
    await session.flush()

    await set_platform_config(session, probe_existing_key="bioaf-raw-test", probe_new_key="x")
    await set_platform_config(session, probe_new_key="y")

    values = await _values(session)
    assert values["probe_existing_key"] == "bioaf-raw-test"
    assert values["probe_new_key"] == "y"
    rows = (await session.execute(select(PlatformConfig).where(PlatformConfig.key == "probe_existing_key"))).all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_no_values_change_nothing(session):
    before = await _values(session)
    await set_platform_config(session)
    assert await _values(session) == before
