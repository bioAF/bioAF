"""Set platform_config values in a test, on any fixture route.

Migration-built schemas already hold the keys migrations seed (bucket names as the string
``'null'``, for example); a create_all schema holds none. ``set_platform_config`` inserts a key or
replaces its value, so a fixture states the configuration it needs without assuming which.
"""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert

from app.models.component import PlatformConfig


async def set_platform_config(session, **values: str | None) -> None:
    if not values:
        return
    statement = insert(PlatformConfig).values([{"key": key, "value": value} for key, value in values.items()])
    statement = statement.on_conflict_do_update(index_elements=["key"], set_={"value": statement.excluded.value})
    await session.execute(statement)
