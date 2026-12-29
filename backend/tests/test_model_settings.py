"""Stored model connections and which model each task resolves to."""
import pytest
from sqlalchemy import text

from src.services.accounts.passwords import prepare_statement_passwords
from src.services.database_manager.connection import get_session_factory
from src.services.llm import settings_store as store
from src.utils.secret_box import PREFIX, SecretKeyError, encrypt
from src.utils.settings import get_settings

APP_KEY = "sk-app-very-private-1234"
ENV_KEY = "sk-env-very-private-9999"


@pytest.fixture
def llm_env(monkeypatch, tmp_path):
    """No model keys at all, whatever .env holds, and a throwaway encryption key."""
    for name in ("OPENAI", "ANTHROPIC", "GEMINI", "VISION_AGENT"):
        monkeypatch.setenv(f"{name}_API_KEY", "")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MARTY_SECRET_KEY", "")
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def _set_env(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    get_settings.cache_clear()


async def test_env_landingai_only_resolves_to_landingai(scratch_db, llm_env):
    _set_env(llm_env, "VISION_AGENT_API_KEY", ENV_KEY)
    resolved = await store.resolve("statement_extraction")
    assert (resolved.provider, resolved.model) == ("landingai", None)
    assert resolved.connection.provider == "landingai"
    assert resolved.connection.api_key == ENV_KEY
    assert ENV_KEY not in repr(resolved)


async def test_task_override_beats_default(scratch_db, llm_env):
    await store.save_connection("openai", api_key=APP_KEY)
    await store.save_connection("anthropic", api_key=APP_KEY)
    await store.set_default("openai", "model-a")
    assert (await store.resolve("statement_extraction")).model == "model-a"

    await store.set_task("statement_extraction", "anthropic", "model-b")
    resolved = await store.resolve("statement_extraction")
    assert (resolved.provider, resolved.model) == ("anthropic", "model-b")

    await store.set_task("statement_extraction", None)
    assert (await store.resolve("statement_extraction")).provider == "openai"


async def test_explicit_values_override_the_saved_choice(scratch_db, llm_env):
    await store.save_connection("openai", api_key=APP_KEY)
    await store.save_connection("anthropic", api_key=APP_KEY)
    await store.save_connection("landingai", api_key=ENV_KEY)
    await store.set_default("openai", "model-a")

    resolved = await store.resolve("statement_extraction", model="model-z")
    assert (resolved.provider, resolved.model) == ("openai", "model-z")
    resolved = await store.resolve("statement_extraction", provider="anthropic", model="model-b")
    assert (resolved.provider, resolved.model) == ("anthropic", "model-b")
    assert resolved.connection.provider == "anthropic"
    resolved = await store.resolve("statement_extraction", provider="openai")
    assert resolved.model == "model-a"
    resolved = await store.resolve("statement_extraction", provider="landingai")
    assert (resolved.provider, resolved.model) == ("landingai", None)
    # Another provider's model name is never borrowed.
    with pytest.raises(store.NoModelConfigured):
        await store.resolve("statement_extraction", provider="anthropic")


async def test_provider_override_uses_the_model_saved_for_it(scratch_db, llm_env):
    for provider in ("openai", "anthropic"):
        await store.save_connection(provider, api_key=APP_KEY)
    await store.set_default("openai", "model-a")
    await store.set_task("statement_extraction", "anthropic", "model-b")

    assert (await store.resolve("statement_extraction", provider="openai")).model == "model-a"
    assert (await store.resolve("statement_extraction", provider="anthropic")).model == "model-b"

    await store.set_task("statement_extraction", "openai", "model-c")
    assert (await store.resolve("statement_extraction", provider="openai")).model == "model-c"


@pytest.mark.parametrize("provider", [None, "landingai"])
async def test_a_model_name_is_never_dropped_for_landingai(scratch_db, llm_env, provider):
    await store.save_connection("landingai", api_key=APP_KEY)
    await store.set_task("statement_extraction", "landingai")
    with pytest.raises(store.NoModelConfigured):
        await store.resolve("statement_extraction", provider=provider, model="model-z")


@pytest.mark.parametrize("name", [f"{PREFIX}abc", f"  {PREFIX}abc", "a\x00b", "a\nb"])
async def test_custom_model_name_that_would_break_startup_is_rejected(scratch_db, llm_env, name):
    with pytest.raises(store.InvalidModelSetting):
        await store.save_connection("custom", base_url="http://localhost:11434/v1", model=name)
    assert "custom" not in (await store.snapshot()).connections
    await prepare_statement_passwords()


async def test_app_key_beats_env_key(scratch_db, llm_env):
    _set_env(llm_env, "OPENAI_API_KEY", ENV_KEY)
    await store.set_default("openai", "model-a")
    assert (await store.resolve("statement_extraction")).connection.api_key == ENV_KEY
    await store.save_connection("openai", api_key=APP_KEY)
    assert (await store.resolve("statement_extraction")).connection.api_key == APP_KEY


async def test_nothing_configured_raises(scratch_db, llm_env):
    with pytest.raises(store.NoModelConfigured):
        await store.resolve("statement_extraction")


async def test_a_chosen_provider_that_lost_its_key_is_not_skipped(scratch_db, llm_env):
    _set_env(llm_env, "OPENAI_API_KEY", ENV_KEY)
    _set_env(llm_env, "VISION_AGENT_API_KEY", ENV_KEY)
    await store.set_default("openai", "model-a")
    _set_env(llm_env, "OPENAI_API_KEY", "")
    with pytest.raises(store.NoModelConfigured):
        await store.resolve("statement_extraction")


async def _stored_key(provider):
    async with get_session_factory()() as session:
        return await session.scalar(
            text("SELECT api_key FROM llm_connections WHERE provider = :p"), {"p": provider}
        )


async def test_key_is_encrypted_at_rest(scratch_db, llm_env):
    await store.save_connection("openai", api_key=APP_KEY)
    stored = await _stored_key("openai")
    assert stored.startswith(PREFIX) and APP_KEY not in stored


async def test_custom_key_is_not_carried_to_another_address(scratch_db, llm_env):
    url = "http://localhost:11434/v1"
    await store.save_connection("custom", api_key=APP_KEY, base_url=url, model="m1")
    await store.set_default("custom")
    await store.save_connection("custom", base_url=url, model="m2", keep_key=True)
    resolved = await store.resolve("statement_extraction")
    assert (resolved.model, resolved.connection.api_key) == ("m2", APP_KEY)
    assert resolved.connection.base_url == url

    await store.save_connection("custom", base_url="http://other.test/v1", model="m2", keep_key=True)
    assert (await store.resolve("statement_extraction")).connection.api_key is None


async def test_startup_key_check_covers_llm_connections(scratch_db, llm_env, tmp_path):
    await store.save_connection("openai", api_key=APP_KEY)
    (tmp_path / "master.key").unlink()
    with pytest.raises(SecretKeyError):
        await prepare_statement_passwords()
    assert not (tmp_path / "master.key").exists()
    encrypt("x")  # a different key
    with pytest.raises(SecretKeyError):
        await prepare_statement_passwords()
    with pytest.raises(SecretKeyError):
        await store.save_connection("anthropic", api_key=APP_KEY)
