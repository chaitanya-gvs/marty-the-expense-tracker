"""Storing Gmail app passwords beside Google sign-ins."""
import pytest
from sqlalchemy import text

from src.services.database_manager.connection import get_session_factory
from src.services.email_ingestion.credential_store import credential_store as store
from src.utils.secret_box import SecretKeyError
from src.utils.settings import get_settings
from tests.test_credential_store import env_gmail, gmail_env  # noqa: F401  (fixtures)

PASSWORD = "abcdefghijklmnop"
EMAIL = "someone@example.com"


async def _row(slot="primary"):
    async with get_session_factory()() as session:
        result = await session.execute(
            text("select method, refresh_token, app_password, status from gmail_connections where slot = :s"),
            {"s": slot},
        )
        return result.one_or_none()


async def test_app_password_is_stored_encrypted(scratch_db, gmail_env):
    await store.save_app_password("primary", EMAIL, PASSWORD)

    row = await _row()
    assert row.method == "app_password"
    assert row.app_password.startswith("enc:v1:") and PASSWORD not in row.app_password
    saved = store.get_app_password("primary")
    assert (saved.email, saved.password) == (EMAIL, PASSWORD)
    assert PASSWORD not in repr(saved)
    info = store.get_connection("primary")
    assert (info.method, info.source, info.email, info.status) == ("app_password", "app", EMAIL, "connected")


async def test_app_password_slot_ignores_env_credentials(scratch_db, env_gmail):
    await store.save_app_password("primary", EMAIL, PASSWORD)

    assert store.get("primary") is None
    assert store.is_connected("primary") is True


async def test_saving_one_method_replaces_the_other(scratch_db, env_gmail):
    await store.save_connection("primary", "rt-app", EMAIL)
    await store.save_app_password("primary", EMAIL, PASSWORD)
    row = await _row()
    assert (row.method, row.refresh_token) == ("app_password", None)

    await store.save_connection("primary", "rt-again", EMAIL)
    row = await _row()
    assert (row.method, row.app_password) == ("oauth", None)
    assert store.get_app_password("primary") is None


async def test_works_without_a_google_client(scratch_db, gmail_env):
    assert store.client_config() is None

    await store.save_app_password("secondary", EMAIL, PASSWORD)

    assert store.is_connected("secondary") is True
    assert store.get_connection("secondary").method == "app_password"


async def test_disconnect_falls_back_to_env(scratch_db, env_gmail):
    await store.save_app_password("primary", EMAIL, PASSWORD)

    await store.disconnect("primary")

    assert store.get_app_password("primary") is None
    assert store.get("primary").refresh_token == "rt-env"
    assert store.get_connection("primary").method == "oauth"


async def test_saving_a_google_client_leaves_app_passwords_connected(scratch_db, gmail_env):
    await store.save_app_password("primary", EMAIL, PASSWORD)

    await store.save_client("new-id", "new-secret")

    assert (await _row()).status == "connected"
    assert store.get_connection("primary").status == "connected"


async def test_rejection_of_an_old_password_leaves_the_new_one_connected(scratch_db, gmail_env):
    await store.save_app_password("primary", EMAIL, "oldpasswordoldpa")
    await store.save_app_password("primary", EMAIL, PASSWORD)

    store.mark_needs_reconnect("primary", "rejected", expected=("oldpasswordoldpa", EMAIL))
    assert store.get_connection("primary").status == "connected"

    store.mark_needs_reconnect("primary", "rejected", expected=(PASSWORD, EMAIL))
    await store.flush()
    assert (await _row()).status == "needs_reconnect"

    store.mark_connected("primary", expected=(PASSWORD, EMAIL))
    await store.flush()
    assert (await _row()).status == "connected"


async def test_startup_refuses_a_different_key(scratch_db, gmail_env):
    await store.save_app_password("primary", EMAIL, PASSWORD)
    gmail_env.setenv("MARTY_SECRET_KEY", "a-different-key-a-different-key-000000000000=")
    get_settings.cache_clear()
    store.reset()

    with pytest.raises(SecretKeyError):
        await store.load()
