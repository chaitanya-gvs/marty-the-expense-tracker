"""
Model provider connections and which model each task uses.

A key saved in the app (``llm_connections``) wins over the one in ``.env``. The
custom endpoint exists only in the app: its URL and key are in its row, and its
model name is the ``llm.custom.model`` setting. Choices are JSON
``{"provider", "model"}`` under ``llm.default`` and ``llm.task.<task>``.

Keys are decrypted only to be handed to the caller, and no error raised here
repeats anything the user typed.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Literal, Optional, get_args
from urllib.parse import urlsplit

from sqlalchemy import select

from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.models.app_setting import AppSetting
from src.services.database_manager.models.llm_connection import LlmConnection
from src.services.email_ingestion.credential_store import encrypted_samples
from src.services.llm.gateway import Connection, Provider
from src.utils.secret_box import PREFIX, decrypt, encrypt, ensure_key
from src.utils.settings import get_settings

TASKS = ("statement_extraction",)

ConnectionProvider = Literal["openai", "anthropic", "gemini", "custom", "landingai"]
PROVIDERS: tuple[str, ...] = get_args(ConnectionProvider)

ENV_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "landingai": "VISION_AGENT_API_KEY",
}

DEFAULT_KEY = "llm.default"
CUSTOM_MODEL_KEY = "llm.custom.model"


class NoModelConfigured(Exception):
    """There is no usable provider and model for a task."""


class InvalidModelSetting(ValueError):
    """A connection or choice that cannot be saved."""


class ConnectionInUse(Exception):
    """The connection is still chosen as the default or for a task."""


@dataclass(frozen=True)
class Resolved:
    provider: Provider | Literal["landingai"]
    model: str | None
    connection: Connection | None


@dataclass(frozen=True)
class Choice:
    provider: str
    model: str | None


@dataclass(frozen=True)
class ConnectionInfo:
    api_key: str | None = field(repr=False)
    source: Literal["app", "env"]
    base_url: str | None = None
    model: str | None = None  # "custom" only


@dataclass
class Snapshot:
    """Everything configured, read at one time."""

    connections: dict[str, ConnectionInfo]  # only the providers that can be used
    default: Choice | None
    tasks: dict[str, Choice | None]

    def saved_choice(self, task: str) -> Choice | None:
        return self.tasks[task] or self.default

    def resolve(
        self, task: str, *, provider: str | None = None, model: str | None = None
    ) -> Resolved:
        if task not in TASKS:
            raise ValueError("Unknown task")
        saved = self.saved_choice(task)
        if provider is None:
            if saved is not None:
                provider = saved.provider
            elif "landingai" in self.connections and model is None:
                provider = "landingai"
            else:
                raise NoModelConfigured("No model is set up for statement extraction")
        elif provider not in PROVIDERS:
            raise ValueError("Unknown provider")

        # A chosen provider that cannot be used is an error, never skipped.
        info = self.connections.get(provider)
        if info is None:
            raise NoModelConfigured(f"{provider} is not connected")
        if provider == "landingai":
            if model is not None:
                raise NoModelConfigured("LandingAI has no model to choose; choose a provider too")
        else:
            if model is None:
                # The task's own choice may name another provider than the default does.
                choices = (self.tasks[task], self.default)
                model = next((c.model for c in choices if c and c.provider == provider), None)
            model = model or info.model
            if not model:
                raise NoModelConfigured(f"No model is chosen for {provider}")
        return Resolved(provider, model, Connection(provider, info.api_key, info.base_url))


def _task_key(task: str) -> str:
    if task not in TASKS:
        raise ValueError("Unknown task")
    return f"llm.task.{task}"


def _env_key(provider: str) -> str | None:
    name = ENV_KEYS.get(provider)
    value = getattr(get_settings(), name) if name else None
    return (value or "").strip() or None


def _choice(value: str | None) -> Choice | None:
    return Choice(**json.loads(value)) if value else None


async def snapshot() -> Snapshot:
    async with get_session_factory()() as session:
        rows = {row.provider: row for row in await session.scalars(select(LlmConnection))}
        keys = [DEFAULT_KEY, CUSTOM_MODEL_KEY, *map(_task_key, TASKS)]
        settings = {
            row.key: row.value
            for row in await session.scalars(select(AppSetting).where(AppSetting.key.in_(keys)))
        }

    connections = {}
    for provider in PROVIDERS:
        row = rows.get(provider)
        if provider == "custom":
            if row is not None and row.base_url:
                connections[provider] = ConnectionInfo(
                    decrypt(row.api_key) if row.api_key else None,
                    "app", row.base_url, settings.get(CUSTOM_MODEL_KEY),
                )
        elif row is not None and row.api_key:
            connections[provider] = ConnectionInfo(decrypt(row.api_key), "app")
        elif key := _env_key(provider):
            connections[provider] = ConnectionInfo(key, "env")
    return Snapshot(
        connections,
        _choice(settings.get(DEFAULT_KEY)),
        {task: _choice(settings.get(_task_key(task))) for task in TASKS},
    )


async def resolve(task: str, *, provider: str | None = None, model: str | None = None) -> Resolved:
    """
    The provider, model and connection for a task: the task's own choice, then
    the default, then LandingAI if it has a key. ``provider`` and ``model``
    override the saved choice. Raises NoModelConfigured.
    """
    return (await snapshot()).resolve(task, provider=provider, model=model)


def _check_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018  (raises on a malformed port)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid or any(c.isspace() or not c.isprintable() for c in url):
        raise InvalidModelSetting("The URL must be a full http:// or https:// address")
    # The URL is stored in plain text and shown again, so it must hold no secret.
    if "@" in parts.netloc or "?" in url or "#" in url:
        raise InvalidModelSetting(
            "The URL must not contain a user name, password, query or fragment; "
            "put the key in the API key field"
        )


async def _encrypt_key(api_key: str) -> str:
    """Never encrypt under a new key while something is encrypted under a lost one."""
    samples = await encrypted_samples()
    ensure_key(has_ciphertext=bool(samples))
    for sample in samples:
        decrypt(sample)
    return encrypt(api_key)


async def save_connection(
    provider: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    keep_key: bool = False,
) -> None:
    """
    Save a connection, replacing what was saved before. ``keep_key`` keeps the
    custom endpoint's stored key, but only while its URL stays the same.
    """
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider")
    api_key = (api_key or "").strip() or None
    base_url = (base_url or "").strip() or None
    model = (model or "").strip() or None
    if api_key and any(c.isspace() or not c.isprintable() for c in api_key):
        raise InvalidModelSetting("The API key must not contain spaces or line breaks")
    if provider == "custom":
        if not base_url or not model:
            raise InvalidModelSetting("A custom endpoint needs a URL and a model name")
        # Stored in app_settings, where the prefix marks an encrypted value.
        if model.startswith(PREFIX) or not model.isprintable():
            raise InvalidModelSetting("The model name is not valid")
        _check_url(base_url)
    elif base_url or model:
        raise InvalidModelSetting("Only a custom endpoint takes a URL or a model name")
    elif not api_key:
        raise InvalidModelSetting("Enter an API key")

    stored = await _encrypt_key(api_key) if api_key else None
    async with get_session_factory()() as session:
        row = await session.get(LlmConnection, provider)
        if row is None:
            row = LlmConnection(provider=provider)
            session.add(row)
        elif stored is None and keep_key and row.base_url == base_url:
            stored = row.api_key
        row.api_key, row.base_url = stored, base_url
        if provider == "custom":
            previous = await session.get(AppSetting, CUSTOM_MODEL_KEY)
            if previous is not None and previous.value != model:
                # Choices that named the endpoint's model follow it.
                old = Choice("custom", previous.value)
                for key in (DEFAULT_KEY, *map(_task_key, TASKS)):
                    setting = await session.get(AppSetting, key)
                    if setting is not None and _choice(setting.value) == old:
                        setting.value = json.dumps({"provider": "custom", "model": model})
            await session.merge(AppSetting(key=CUSTOM_MODEL_KEY, value=model))
        await session.commit()


async def delete_connection(provider: str) -> None:
    """
    Forget the saved connection. A chosen provider can only be removed if a key
    in .env takes over; otherwise raises ConnectionInUse.
    """
    current = await snapshot()
    chosen = [current.default, *current.tasks.values()]
    if not _env_key(provider) and any(c and c.provider == provider for c in chosen):
        raise ConnectionInUse(
            f"{provider} is in use; choose another provider for those tasks first"
        )
    async with get_session_factory()() as session:
        row = await session.get(LlmConnection, provider)
        if row is not None:
            await session.delete(row)
        if provider == "custom":
            setting = await session.get(AppSetting, CUSTOM_MODEL_KEY)
            if setting is not None:
                await session.delete(setting)
        await session.commit()


async def _save_choice(key: str, provider: str | None, model: str | None) -> None:
    value = None
    if provider is not None:
        info = (await snapshot()).connections.get(provider)
        if info is None:
            raise InvalidModelSetting(f"Connect {provider} first")
        model = (model or "").strip() or info.model
        if provider == "landingai":
            if model:
                raise InvalidModelSetting("LandingAI has no model to choose")
        elif not model:
            raise InvalidModelSetting("Choose a model")
        value = json.dumps({"provider": provider, "model": model})
    async with get_session_factory()() as session:
        if value is not None:
            await session.merge(AppSetting(key=key, value=value))
        elif setting := await session.get(AppSetting, key):
            await session.delete(setting)
        await session.commit()


async def set_default(provider: Optional[str], model: Optional[str] = None) -> None:
    """Choose the default model; ``None`` clears it."""
    if provider == "landingai":
        raise InvalidModelSetting("LandingAI only extracts statements and cannot be the default")
    await _save_choice(DEFAULT_KEY, provider, model)


async def set_task(task: str, provider: Optional[str], model: Optional[str] = None) -> None:
    """Choose a task's own model; ``None`` returns it to the default."""
    await _save_choice(_task_key(task), provider, model)
