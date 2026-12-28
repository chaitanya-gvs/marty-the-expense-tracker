"""Gmail credentials: database first, .env as fallback."""
import json
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from sqlalchemy import text

from src.services.accounts import passwords
from src.services.database_manager.connection import get_session_factory
from src.services.email_ingestion.client import EmailClient
from src.services.email_ingestion.credential_store import GMAIL_SCOPES, credential_store as store
from src.services.email_ingestion.token_manager import TokenManager
from src.utils.secret_box import SecretKeyError, encrypt
from src.utils.settings import get_settings


# Bound before conftest's autouse stub replaces the module attribute.
prepare_statement_passwords = passwords.prepare_statement_passwords


@pytest.fixture
def gmail_env(monkeypatch, tmp_path):
    """No Gmail settings at all, whatever .env holds, and a throwaway key."""
    for name in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN", "CLIENT_SECRET_FILE"):
        monkeypatch.setenv(f"GOOGLE_{name}", "")
        monkeypatch.setenv(f"GOOGLE_{name}_2", "")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MARTY_SECRET_KEY", "")
    get_settings.cache_clear()
    store.reset()
    EmailClient._credentials_cache.clear()
    yield monkeypatch
    store.reset()
    EmailClient._credentials_cache.clear()
    get_settings.cache_clear()


@pytest.fixture
def env_gmail(gmail_env):
    gmail_env.setenv("GOOGLE_CLIENT_ID", "env-id")
    gmail_env.setenv("GOOGLE_CLIENT_SECRET", "env-secret")
    gmail_env.setenv("GOOGLE_REFRESH_TOKEN", "rt-env")
    get_settings.cache_clear()
    return gmail_env


async def _scalar(query):
    async with get_session_factory()() as session:
        return (await session.execute(text(query))).scalar_one_or_none()


async def test_env_token_works_with_nothing_in_db(scratch_db, env_gmail):
    await store.load()
    creds = store.get("primary")
    assert (creds.source, creds.client_id, creds.refresh_token) == ("env", "env-id", "rt-env")
    assert store.is_connected("primary")
    assert not store.is_connected("secondary")
    assert store.client_config()["web"]["client_id"] == "env-id"


async def test_env_token_keeps_env_client_after_ui_client_saved(scratch_db, env_gmail):
    await store.save_client("ui-id", "ui-secret")
    assert store.get("primary").client_id == "env-id"
    assert store.client_config()["web"]["client_id"] == "ui-id"


def test_client_secret_file_is_used_without_env_client(gmail_env, tmp_path):
    path = tmp_path / "client_secret.json"
    path.write_text(json.dumps({"web": {"client_id": "file-id", "client_secret": "file-secret"}}))
    gmail_env.setenv("GOOGLE_CLIENT_SECRET_FILE", str(path))
    gmail_env.setenv("GOOGLE_REFRESH_TOKEN", "rt-env")
    get_settings.cache_clear()
    assert store.get("primary").client_id == "file-id"


def test_env_client_variables_win_over_the_file(env_gmail, tmp_path):
    """The token was always refreshed with the env variables, so keep doing that."""
    path = tmp_path / "client_secret.json"
    path.write_text(json.dumps({"web": {"client_id": "file-id", "client_secret": "file-secret"}}))
    env_gmail.setenv("GOOGLE_CLIENT_SECRET_FILE", str(path))
    get_settings.cache_clear()
    assert store.get("primary").client_id == "env-id"


async def test_app_connection_wins_and_is_stored_encrypted(scratch_db, env_gmail):
    await store.save_client("ui-id", "ui-secret")
    await store.save_connection("primary", "rt-app", "a@example.com")
    creds = store.get("primary")
    assert (creds.source, creds.refresh_token, creds.client_id) == ("app", "rt-app", "ui-id")
    assert (await _scalar("SELECT refresh_token FROM gmail_connections")).startswith("enc:v1:")
    stored_secret = await _scalar("SELECT value FROM app_settings WHERE key = 'gmail_client_secret'")
    assert stored_secret.startswith("enc:v1:")

    store.reset()
    await store.load()
    assert store.get("primary").refresh_token == "rt-app"
    assert store.get_connection("primary").email == "a@example.com"


async def test_disconnect_falls_back_to_env(scratch_db, env_gmail):
    await store.save_connection("primary", "rt-app", "a@example.com")
    EmailClient._credentials_cache["primary"] = object()
    await store.disconnect("primary")
    assert store.get("primary").source == "env"
    assert "primary" not in EmailClient._credentials_cache


async def test_changing_client_flags_app_connections(scratch_db, gmail_env):
    await store.save_client("ui-id", "ui-secret")
    await store.save_connection("primary", "rt-app", "a@example.com")
    await store.save_client("ui-id", "rotated-secret")
    assert store.get_connection("primary").status == "connected"

    EmailClient._credentials_cache["primary"] = object()
    await store.save_client("other-id", "other-secret")
    assert store.get_connection("primary").status == "needs_reconnect"
    assert await _scalar("SELECT status FROM gmail_connections") == "needs_reconnect"
    assert EmailClient._credentials_cache == {}


async def test_mark_needs_reconnect_is_persisted(scratch_db, gmail_env):
    await store.save_client("ui-id", "ui-secret")
    await store.save_connection("primary", "rt-app", "a@example.com")
    store.mark_needs_reconnect("primary", "invalid_grant")
    assert store.get_connection("primary").status == "needs_reconnect"
    await store.flush()
    assert await _scalar("SELECT status FROM gmail_connections") == "needs_reconnect"
    assert await _scalar("SELECT last_error FROM gmail_connections") == "invalid_grant"


def test_token_manager_requests_readonly_only(env_gmail):
    assert GMAIL_SCOPES == ["https://www.googleapis.com/auth/gmail.readonly"]
    assert TokenManager()._create_credentials().scopes == GMAIL_SCOPES


@pytest.mark.parametrize("retryable, status", [(False, "needs_reconnect"), (True, "connected")])
def test_refresh_error_marks_the_connection(env_gmail, monkeypatch, retryable, status):
    """Fresh credentials have no access token, so they must be refreshed up front."""
    refresh = MagicMock(side_effect=RefreshError("invalid_grant", retryable=retryable))
    monkeypatch.setattr(Credentials, "refresh", refresh)
    assert TokenManager().get_valid_credentials() is None
    assert refresh.called
    assert store.get_connection("primary").status == status


@pytest.mark.parametrize("insert", [
    "INSERT INTO gmail_connections (slot, email, refresh_token, status) VALUES ('primary', 'a', :v, 'connected')",
    "INSERT INTO app_settings (key, value) VALUES ('gmail_client_secret', :v)",
])
async def test_startup_refuses_a_missing_or_different_key(scratch_db, gmail_env, tmp_path, insert):
    value = encrypt("secret")
    async with get_session_factory()() as session:
        await session.execute(text(insert), {"v": value})
        await session.commit()

    (tmp_path / "master.key").unlink()
    with pytest.raises(SecretKeyError):
        await prepare_statement_passwords()
    assert not (tmp_path / "master.key").exists()

    encrypt("x")  # a different key
    with pytest.raises(SecretKeyError):
        await prepare_statement_passwords()


async def test_saving_never_replaces_a_lost_key(scratch_db, gmail_env, tmp_path):
    await store.save_client("ui-id", "ui-secret")
    (tmp_path / "master.key").unlink()
    with pytest.raises(SecretKeyError):
        await store.save_connection("primary", "rt-app", "a@example.com")
    assert not (tmp_path / "master.key").exists()


def test_status_update_from_a_thread_hides_the_token_from_asyncio():
    scheduled = []
    loop = MagicMock()
    loop.is_running.return_value = True
    loop.call_soon_threadsafe.side_effect = lambda *args: scheduled.append(args)
    store.reset()
    store._loop = loop
    try:
        store.mark_connected("primary", expected=("rt-secret", "client-id"))
        # asyncio prints a callback's arguments; only the closure may be passed.
        (callback,), = scheduled
        assert callable(callback) and "rt-secret" not in repr(callback)
    finally:
        store.reset()
