"""Shared pytest fixtures."""
import pytest
from sqlalchemy import create_mock_engine

from src.utils.settings import get_settings


SCRATCH_DB_PORT = 55432
SCRATCH_DB_NAME = "marty_test"


def _reset_script(metadata) -> str:
    """Drop everything and recreate every table, as one script: one round trip."""
    statements = ["DROP SCHEMA public CASCADE", "CREATE SCHEMA public"]

    def collect(ddl, *args, **kwargs):
        statements.append(str(ddl.compile(dialect=mock.dialect)))

    mock = create_mock_engine("postgresql+asyncpg://", collect)
    metadata.create_all(mock, checkfirst=False)
    return ";\n".join(statements)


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

    script = _reset_script(Base.metadata)

    async def reset_schema():
        async with get_engine().connect() as conn:
            raw = await conn.get_raw_connection()
            # asyncpg runs a multi-statement script in one implicit transaction
            await raw.driver_connection.execute(script)

    # An engine cached by an earlier test may point elsewhere or belong to a closed loop.
    await close_engine()
    await reset_schema()
    try:
        yield
    finally:
        await reset_schema()
        await close_engine()
        get_settings.cache_clear()


@pytest.fixture(scope="session", autouse=True)
def _no_credential_access_on_app_startup():
    """
    Tests that start the app (``with TestClient(app)``) must not rewrite
    passwords in whatever database the settings point at: run without the
    DB_* overrides, that is the real one, and the key would be a local one the
    real backend does not have. Nor should they read its Gmail credentials.
    """
    from src.services.accounts import passwords
    from src.services.email_ingestion import credential_store

    async def skip():
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(passwords, "prepare_statement_passwords", skip)
        patch.setattr(credential_store, "load_on_startup", skip)
        yield
