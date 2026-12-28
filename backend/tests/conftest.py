"""Shared pytest fixtures."""
import pytest

from src.utils.settings import get_settings


SCRATCH_DB_PORT = 55432
SCRATCH_DB_NAME = "marty_test"


@pytest.fixture
async def scratch_db():
    """
    A fresh, empty schema on the throwaway Postgres, dropped afterwards.

    Skips unless the settings point at the scratch database, so it can never
    drop tables in a real one. An empty schema is recreated after the drop
    because other tests expect the tables to exist.
    """
    get_settings.cache_clear()
    settings = get_settings()
    if settings.DB_PORT != SCRATCH_DB_PORT or settings.DB_NAME != SCRATCH_DB_NAME:
        get_settings.cache_clear()
        pytest.skip(f"needs the scratch database: DB_PORT={SCRATCH_DB_PORT} DB_NAME={SCRATCH_DB_NAME}")

    from src.services.database_manager import models  # noqa: F401  (registers every table)
    from src.services.database_manager.connection import Base, close_engine, get_engine

    async def reset_schema():
        async with get_engine().begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

    # An engine cached by an earlier test may point elsewhere or belong to a closed loop.
    await close_engine()
    await reset_schema()
    try:
        yield
    finally:
        await reset_schema()
        await close_engine()
        get_settings.cache_clear()
