"""
Gmail credentials, per slot ("primary", "secondary").

An account connected from the app (``gmail_connections``) wins over the
``GOOGLE_*`` settings. A refresh token only works with the OAuth client that
issued it, so the two sources never mix: app tokens use ``client_config()``,
``.env`` tokens use the ``.env`` or client-secret-file client.

Reads are served from memory so that sync code can use them; ``load()`` fills
the cache and every save refreshes it.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Optional

from sqlalchemy import select, update

from src.services.database_manager.connection import get_session_factory
from src.services.database_manager.models.app_setting import AppSetting
from src.services.database_manager.models.gmail_connection import GmailConnection
from src.services.database_manager.models.llm_connection import LlmConnection
from src.utils.logger import get_logger
from src.utils.secret_box import PREFIX, decrypt, encrypt, ensure_key
from src.utils.settings import get_settings

logger = get_logger(__name__)

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"

CLIENT_ID_KEY = "gmail_client_id"
CLIENT_SECRET_KEY = "gmail_client_secret"

CONNECTED = "connected"
NEEDS_RECONNECT = "needs_reconnect"

Source = Literal["app", "env"]
Method = Literal["oauth", "app_password"]
OAUTH: Method = "oauth"
APP_PASSWORD: Method = "app_password"


@dataclass
class GmailCredentials:
    slot: str
    client_id: str
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    source: Source


@dataclass
class AppPasswordCredentials:
    slot: str
    email: str
    password: str = field(repr=False)


@dataclass
class ConnectionInfo:
    """What may be shown about a slot; holds no secrets."""

    slot: str
    source: Source
    email: Optional[str]
    status: str
    last_error: Optional[str]
    method: Method = OAUTH


@dataclass
class _AppConnection:
    email: Optional[str]
    method: Method
    secret: str = field(repr=False)  # refresh token or app password
    stored_secret: str = field(repr=False)  # as encrypted in the database
    status: str
    last_error: Optional[str]


def _env_settings(slot: str) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """(client_id, client_secret, client_secret_file, refresh_token) from settings."""
    settings = get_settings()
    suffix = "_2" if slot == "secondary" else ""
    return tuple(
        getattr(settings, f"GOOGLE_{name}{suffix}")
        for name in ("CLIENT_ID", "CLIENT_SECRET", "CLIENT_SECRET_FILE", "REFRESH_TOKEN")
    )


async def encrypted_samples() -> list[str]:
    """
    One encrypted value from each column that has one: Gmail secrets and model
    provider keys.
    """
    samples = []
    async with get_session_factory()() as session:
        for column in (
            GmailConnection.refresh_token, GmailConnection.app_password,
            AppSetting.value, LlmConnection.api_key,
        ):
            sample = await session.scalar(
                select(column).where(column.startswith(PREFIX)).limit(1)
            )
            if sample is not None:
                samples.append(sample)
    return samples


class CredentialStore:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Forget everything read from the database."""
        self._client: Optional[tuple[str, str]] = None  # saved from the app
        self._connections: dict[str, _AppConnection] = {}
        self._env_errors: dict[str, str] = {}
        self._pending: set[asyncio.Task] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None  # for worker threads
        self._status_lock: Optional[asyncio.Lock] = None

    async def load(self) -> None:
        """Read the saved client and connections. Raises SecretKeyError on a wrong key."""
        async with get_session_factory()() as session:
            saved = {row.key: row.value for row in await session.scalars(select(AppSetting))}
            rows = (await session.scalars(select(GmailConnection))).all()

        client = None
        if saved.get(CLIENT_ID_KEY) and saved.get(CLIENT_SECRET_KEY):
            client = (saved[CLIENT_ID_KEY], decrypt(saved[CLIENT_SECRET_KEY]))
        connections = {}
        for row in rows:
            stored = row.app_password if row.method == APP_PASSWORD else row.refresh_token
            connections[row.slot] = _AppConnection(
                email=row.email,
                method=row.method,
                secret=decrypt(stored),
                stored_secret=stored,
                status=row.status,
                last_error=row.last_error,
            )
        self._client, self._connections = client, connections
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._status_lock = loop, asyncio.Lock()

    # -- reading ---------------------------------------------------------

    def env_client(self, slot: str) -> Optional[tuple[str, str]]:
        """
        The OAuth client configured outside the app, as (id, secret).

        The variables come before the JSON file: access tokens have always
        been refreshed with the variables.
        """
        client_id, client_secret, secret_file, _ = _env_settings(slot)
        if client_id and client_secret:
            return client_id, client_secret
        if not secret_file or not Path(secret_file).exists():
            return None
        try:
            data = json.loads(Path(secret_file).read_text())
            client = data.get("web") or data.get("installed") or {}
            if client.get("client_id") and client.get("client_secret"):
                return client["client_id"], client["client_secret"]
        except Exception as error:
            # The type only: a parse error can quote the file.
            logger.warning("Could not read %s: %s", secret_file, type(error).__name__)
        return None

    def client_config(self) -> Optional[dict]:
        """The OAuth client for connecting from the app, in google-auth-oauthlib's shape."""
        client = self._client or self.env_client("primary")
        if client is None:
            return None
        return {"web": {
            "client_id": client[0],
            "client_secret": client[1],
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
        }}

    def get(self, slot: str) -> Optional[GmailCredentials]:
        connection = self._connections.get(slot)
        if connection is not None:
            if connection.method != OAUTH:
                return None  # and no .env fallback: the app's choice wins
            config = self.client_config()
            if config is None:
                return None
            return GmailCredentials(
                slot, config["web"]["client_id"], config["web"]["client_secret"],
                connection.secret, "app",
            )
        refresh_token = _env_settings(slot)[3]
        client = self.env_client(slot)
        if not refresh_token or client is None:
            return None
        return GmailCredentials(slot, client[0], client[1], refresh_token, "env")

    def is_connected(self, slot: str) -> bool:
        """Whether there are credentials to try; they may still need reconnecting."""
        return self.get_app_password(slot) is not None or self.get(slot) is not None

    def get_app_password(self, slot: str) -> Optional[AppPasswordCredentials]:
        connection = self._connections.get(slot)
        if connection is None or connection.method != APP_PASSWORD:
            return None
        return AppPasswordCredentials(slot, connection.email, connection.secret)

    def get_connection(self, slot: str) -> Optional[ConnectionInfo]:
        connection = self._connections.get(slot)
        if connection is not None:
            return ConnectionInfo(
                slot, "app", connection.email, connection.status, connection.last_error,
                connection.method,
            )
        if self.get(slot) is None:
            return None
        error = self._env_errors.get(slot)
        return ConnectionInfo(slot, "env", None, NEEDS_RECONNECT if error else CONNECTED, error)

    # -- writing ---------------------------------------------------------

    async def save_client(self, client_id: str, client_secret: str) -> None:
        """Save the OAuth client. A different client id strands the app's tokens."""
        await self._check_key()
        async with get_session_factory()() as session:
            previous = await session.get(AppSetting, CLIENT_ID_KEY)
            fallback = self.env_client("primary")
            previous_id = previous.value if previous else (fallback[0] if fallback else None)

            await session.merge(AppSetting(key=CLIENT_ID_KEY, value=client_id))
            await session.merge(AppSetting(key=CLIENT_SECRET_KEY, value=encrypt(client_secret)))
            if previous_id != client_id:
                await session.execute(update(GmailConnection).where(
                    GmailConnection.method == OAUTH
                ).values(
                    status=NEEDS_RECONNECT,
                    last_error="The OAuth client changed; connect this account again.",
                ))
            await session.commit()
        await self.load()
        self._drop_cached_tokens("primary", "secondary")

    async def save_connection(self, slot: str, refresh_token: str, email: str) -> None:
        """Connect the slot by Google sign-in, replacing an app password."""
        await self._save(slot, OAUTH, refresh_token, email)

    async def save_app_password(self, slot: str, email: str, password: str) -> None:
        """Connect the slot by app password, replacing a Google sign-in."""
        await self._save(slot, APP_PASSWORD, password, email)

    async def _save(self, slot: str, method: Method, secret: str, email: str) -> None:
        await self._check_key()
        async with get_session_factory()() as session:
            stored = encrypt(secret)
            await session.merge(GmailConnection(
                slot=slot,
                email=email,
                method=method,
                refresh_token=stored if method == OAUTH else None,
                app_password=stored if method == APP_PASSWORD else None,
                status=CONNECTED,
                last_error=None,
            ))
            await session.commit()
        await self.load()
        self._env_errors.pop(slot, None)
        self._drop_cached_tokens(slot)

    async def disconnect(self, slot: str) -> None:
        """Forget the app's connection; .env credentials, if any, apply again."""
        async with get_session_factory()() as session:
            row = await session.get(GmailConnection, slot)
            if row is not None:
                await session.delete(row)
                await session.commit()
        await self.load()
        self._env_errors.pop(slot, None)
        self._drop_cached_tokens(slot)

    def mark_needs_reconnect(
        self, slot: str, error: str, expected: Optional[tuple[str, str]] = None
    ) -> None:
        """
        Record a rejected refresh token or app password. Callable from sync code.

        ``expected`` is the (refresh token, client id) or (app password, email)
        that failed; a slot that has moved on to other credentials is left alone.
        """
        self._on_loop(self._set_status, slot, NEEDS_RECONNECT, str(error)[:500], expected)

    def mark_connected(self, slot: str, expected: Optional[tuple[str, str]] = None) -> None:
        """Record that the slot's credentials work. Callable from sync code."""
        self._on_loop(self._set_status, slot, CONNECTED, None, expected)

    async def flush(self) -> None:
        """Wait for statuses still being saved."""
        await asyncio.gather(*self._pending)

    def _on_loop(self, function, *args) -> None:
        """
        Run on the event loop, where connections are replaced, so that a worker
        thread cannot check the credentials and then write over newer ones.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self._loop is not None and self._loop.is_running():
                # A closure, because asyncio prints a callback's arguments when
                # it reports one, and these hold the refresh token.
                self._loop.call_soon_threadsafe(lambda: function(*args))
                return
        function(*args)

    def _set_status(
        self, slot: str, status: str, error: Optional[str], expected: Optional[tuple[str, str]]
    ) -> None:
        if expected is not None and self._identity(slot) != expected:
            return
        connection = self._connections.get(slot)
        if connection is None:
            # .env tokens have no row; remembered until a refresh works or a restart.
            if error is None:
                self._env_errors.pop(slot, None)
            else:
                self._env_errors[slot] = error
            return
        if (connection.status, connection.last_error) == (status, error):
            return
        self._connections[slot] = replace(connection, status=status, last_error=error)
        try:
            self._start_persist(slot)
        except RuntimeError:
            logger.warning("No event loop: Gmail %s status not saved", slot)

    def _identity(self, slot: str) -> Optional[tuple[str, str]]:
        """What the slot signs in with now, in the shape of ``expected``."""
        password = self.get_app_password(slot)
        if password is not None:
            return password.password, password.email
        current = self.get(slot)
        return None if current is None else (current.refresh_token, current.client_id)

    def _start_persist(self, slot: str) -> None:
        loop = asyncio.get_running_loop()  # raises before the coroutine is created
        task = loop.create_task(self._persist_status(slot))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _persist_status(self, slot: str) -> None:
        try:
            # One at a time, each writing what is current: the last write is right.
            async with self._status_lock:
                connection = self._connections.get(slot)
                if connection is None:
                    return
                async with get_session_factory()() as session:
                    # Matching the token leaves a newer connection alone.
                    column = (
                        GmailConnection.app_password
                        if connection.method == APP_PASSWORD
                        else GmailConnection.refresh_token
                    )
                    await session.execute(
                        update(GmailConnection)
                        .where(
                            GmailConnection.slot == slot,
                            column == connection.stored_secret,
                        )
                        .values(status=connection.status, last_error=connection.last_error)
                    )
                    await session.commit()
        except Exception:
            logger.error("Could not save the Gmail %s status", slot, exc_info=True)

    async def _check_key(self) -> None:
        """Never encrypt under a new key while something is encrypted under a lost one."""
        samples = await encrypted_samples()
        ensure_key(has_ciphertext=bool(samples))
        for sample in samples:
            decrypt(sample)

    @staticmethod
    def _drop_cached_tokens(*slots: str) -> None:
        # Imported here: the client reads its credentials from this module.
        from src.services.email_ingestion.client import EmailClient

        for slot in slots:
            EmailClient._credentials_cache.pop(slot, None)


credential_store = CredentialStore()


async def load_on_startup() -> None:
    await credential_store.load()
