"""The /api/gmail routes and the OAuth flow behind them. Google is always mocked."""
import asyncio
import base64
import hashlib
import logging
import time
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from sqlalchemy import text

from main import app
from src.services.database_manager.connection import get_session_factory
from src.services.email_ingestion import oauth_flow
from src.services.email_ingestion.client import EmailClient
from src.services.email_ingestion.credential_store import GMAIL_SCOPES, credential_store as store
from src.services.email_ingestion.token_manager import TokenManager
from src.utils.auth_deps import get_current_user
from src.utils.settings import get_settings

CLIENT_SECRET = "client-secret-very-private"
REFRESH_TOKEN = "rt-very-private"
ACCESS_TOKEN = "at-very-private"
CODE = "auth-code-very-private"
SECRETS = (CLIENT_SECRET, REFRESH_TOKEN, ACCESS_TOKEN, CODE, "enc:v1:")


@pytest.fixture
def gmail_env(monkeypatch, tmp_path):
    """No Gmail settings at all, whatever .env holds, and a throwaway key."""
    for name in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN", "CLIENT_SECRET_FILE"):
        monkeypatch.setenv(f"GOOGLE_{name}", "")
        monkeypatch.setenv(f"GOOGLE_{name}_2", "")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MARTY_SECRET_KEY", "")
    monkeypatch.setenv("FRONTEND_URL", "http://front.test")
    monkeypatch.setenv("GMAIL_REDIRECT_URI", "http://api.test/api/gmail/callback")
    get_settings.cache_clear()
    store.reset()
    oauth_flow._pending.clear()
    EmailClient._credentials_cache.clear()
    yield monkeypatch
    store.reset()
    oauth_flow._pending.clear()
    EmailClient._credentials_cache.clear()
    get_settings.cache_clear()


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def anonymous(scratch_db, gmail_env, monkeypatch):
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    async with _client() as http:
        yield http


@pytest.fixture
async def client(scratch_db, gmail_env, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: "tester")
    async with _client() as http:
        yield http


@pytest.fixture
async def configured(client):
    response = await client.put(
        "/api/gmail/client", json={"client_id": "ui-id", "client_secret": CLIENT_SECRET}
    )
    assert response.status_code == 204, response.text
    return client


@pytest.fixture
def google(monkeypatch):
    """The token exchange and the profile call. The rest of Flow is real."""
    google = MagicMock()
    google.refresh_token = REFRESH_TOKEN
    google.verifiers = []

    def fetch_token(flow, **kwargs):
        google.verifiers.append(flow.code_verifier)
        google.fetch(**kwargs)
        token = {
            "access_token": ACCESS_TOKEN,
            "token_type": "Bearer",
            "expires_at": time.time() + 3600,
        }
        if google.refresh_token:
            token["refresh_token"] = google.refresh_token
        flow.oauth2session.token = token

    monkeypatch.setattr(Flow, "fetch_token", fetch_token)
    google.service.users().getProfile().execute.return_value = {"emailAddress": "a@example.com"}
    monkeypatch.setattr(oauth_flow, "build", MagicMock(return_value=google.service))
    return google


async def _connect(client, slot="primary"):
    response = await client.post("/api/gmail/connect", json={"slot": slot})
    assert response.status_code == 200, response.text
    return {k: v[0] for k, v in parse_qs(urlparse(response.json()["auth_url"]).query).items()}


def _pasted(state, code=CODE):
    return f"http://localhost:8000/api/gmail/callback?state={state}&code={code}&scope=x"


async def _exchange(client, url):
    return await client.post("/api/gmail/exchange", json={"redirect_url": url})


async def _rows():
    async with get_session_factory()() as session:
        return (await session.execute(
            text("SELECT slot, email, refresh_token, status, last_error FROM gmail_connections")
        )).fetchall()


async def test_connect_without_client_is_400(client):
    response = await client.post("/api/gmail/connect", json={"slot": "primary"})
    assert response.status_code == 400


async def test_connect_asks_for_offline_readonly_access(configured):
    params = await _connect(configured)
    assert params["access_type"] == "offline"
    assert params["prompt"] == "consent"
    assert params["scope"] == GMAIL_SCOPES[0]
    assert params["redirect_uri"] == "http://api.test/api/gmail/callback"
    assert params["code_challenge_method"] == "S256"
    assert "include_granted_scopes" not in params


async def test_unknown_slot_is_rejected(configured):
    assert (await configured.post("/api/gmail/connect", json={"slot": "third"})).status_code == 422
    assert (await configured.delete("/api/gmail/connections/third")).status_code == 422


async def test_exchange_uses_the_same_code_verifier_as_connect(configured, google):
    params = await _connect(configured, "secondary")
    response = await _exchange(configured, _pasted(params["state"]))

    assert response.status_code == 200, response.text
    assert response.json() == {"email": "a@example.com"}
    [verifier] = google.verifiers
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert challenge.decode().rstrip("=") == params["code_challenge"]
    assert google.fetch.call_args.kwargs["code"] == CODE
    google.service.users().getProfile.assert_called_with(userId="me")
    [row] = await _rows()
    assert (row.slot, row.email, row.status) == ("secondary", "a@example.com", "connected")
    assert row.refresh_token.startswith("enc:v1:")
    assert store.get("secondary").refresh_token == REFRESH_TOKEN


async def test_state_is_single_use(configured, google):
    state = (await _connect(configured))["state"]
    assert (await _exchange(configured, _pasted(state))).status_code == 200
    await configured.delete("/api/gmail/connections/primary")

    assert (await _exchange(configured, _pasted(state))).status_code == 400
    assert await _rows() == []
    assert google.fetch.call_count == 1


async def test_state_expires_after_10_minutes(configured, google, monkeypatch):
    state = (await _connect(configured))["state"]
    later = time.monotonic() + 601
    monkeypatch.setattr(oauth_flow.time, "monotonic", lambda: later)

    assert (await _exchange(configured, _pasted(state))).status_code == 400
    assert await _rows() == []
    assert not google.fetch.called


async def test_pasted_url_with_access_denied(configured, google):
    state = (await _connect(configured))["state"]
    url = f"http://localhost:8000/api/gmail/callback?error=access_denied&state={state}"
    response = await _exchange(configured, url)

    assert response.status_code == 400
    assert response.json()["detail"] == "Google access was not granted"
    assert not google.fetch.called
    assert (await _exchange(configured, _pasted(state))).status_code == 400


@pytest.mark.parametrize("url", ["", "not a url", "http://localhost:8000/api/gmail/callback?code=x"])
async def test_pasted_url_without_code_and_state_is_400(configured, url):
    assert (await _exchange(configured, url)).status_code == 400


async def test_no_refresh_token_is_an_error(configured, google):
    google.refresh_token = None
    state = (await _connect(configured))["state"]
    response = await _exchange(configured, _pasted(state))

    assert response.status_code == 400
    assert "refresh token" in response.json()["detail"]
    assert await _rows() == []


@pytest.mark.parametrize("failing", ["fetch", "profile"])
async def test_google_failures_are_not_echoed_or_logged(configured, google, caplog, failing):
    caplog.set_level(logging.DEBUG)
    error = RuntimeError(f"{CODE} {CLIENT_SECRET} {ACCESS_TOKEN}")
    if failing == "fetch":
        google.fetch.side_effect = error
    else:
        google.service.users().getProfile().execute.side_effect = error
    state = (await _connect(configured))["state"]
    caplog.clear()
    response = await _exchange(configured, _pasted(state))

    assert response.status_code == 400
    assert "RuntimeError" in caplog.text
    for secret in SECRETS:
        assert secret not in response.text
        assert secret not in caplog.text
    assert await _rows() == []


@pytest.mark.parametrize("method, path, body", [
    ("PUT", "/api/gmail/client", {"client_secret": CLIENT_SECRET}),
    ("PUT", "/api/gmail/client", {"client_id": "", "client_secret": CLIENT_SECRET}),
    ("PUT", "/api/gmail/client", {"client_id": "id", "client_secret": [CLIENT_SECRET]}),
    ("POST", "/api/gmail/exchange", {"redirect_url": [CODE]}),
    ("POST", "/api/gmail/exchange", {"url": CODE}),
])
async def test_validation_errors_do_not_echo_the_input(client, method, path, body):
    response = await client.request(method, path, json=body)
    assert response.status_code == 422
    assert CLIENT_SECRET not in response.text and CODE not in response.text


async def test_callback_needs_no_cookie(anonymous, google):
    await store.save_client("ui-id", CLIENT_SECRET)
    auth_url = oauth_flow.start_flow("primary")
    state = parse_qs(urlparse(auth_url).query)["state"][0]
    response = await anonymous.get("/api/gmail/callback", params={"state": state, "code": CODE})

    assert response.status_code == 303
    assert response.headers["location"] == "http://front.test/settings?tab=gmail&result=connected"
    assert [row.slot for row in await _rows()] == ["primary"]


@pytest.mark.parametrize("params", [
    {},
    {"state": "unknown", "code": CODE},
    {"error": "access_denied", "state": "unknown"},
])
async def test_callback_failure_redirects_with_error(anonymous, params):
    response = await anonymous.get("/api/gmail/callback", params=params)
    assert response.status_code == 303
    assert response.headers["location"] == "http://front.test/settings?tab=gmail&result=error"


def test_access_log_drops_the_callback_query():
    records = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())
    access = logging.getLogger("uvicorn.access")
    access.addHandler(handler)
    level = access.level
    access.setLevel(logging.INFO)
    try:
        for path in (f"/api/gmail/callback?state=s&code={CODE}", "/api/gmail/status?x=1"):
            access.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", path, "1.1", 303)
    finally:
        access.removeHandler(handler)
        access.setLevel(level)
    assert records == [
        '1.2.3.4:5 - "GET /api/gmail/callback HTTP/1.1" 303',
        '1.2.3.4:5 - "GET /api/gmail/status?x=1 HTTP/1.1" 303',
    ]


@pytest.mark.parametrize("name", ["requests_oauthlib.oauth2_session", "oauthlib.oauth2"])
def test_oauth_libraries_do_not_log_requests_at_debug(name):
    """At DEBUG they log the code, the client secret and the tokens."""
    assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)


@pytest.mark.parametrize("method, path, body", [
    ("GET", "/api/gmail/status", None),
    ("PUT", "/api/gmail/client", {"client_id": "a", "client_secret": "b"}),
    ("POST", "/api/gmail/connect", {"slot": "primary"}),
    ("POST", "/api/gmail/exchange", {"redirect_url": "x"}),
    ("DELETE", "/api/gmail/connections/primary", None),
])
async def test_other_gmail_routes_need_auth(anonymous, method, path, body):
    assert (await anonymous.request(method, path, json=body)).status_code == 401


async def test_status_without_anything(client):
    body = (await client.get("/api/gmail/status")).json()
    empty = {"connected": False, "email": None, "source": None, "status": None, "error": None, "method": None}
    assert body == {
        "client_configured": False,
        "redirect_uri": "http://api.test/api/gmail/callback",
        "connections": [{"slot": "primary", **empty}, {"slot": "secondary", **empty}],
    }


async def test_status_never_contains_secrets(configured, monkeypatch):
    await store.save_connection("primary", REFRESH_TOKEN, "a@example.com")
    refresh = MagicMock()
    monkeypatch.setattr(Credentials, "refresh", lambda self, request: refresh(request))
    response = await configured.get("/api/gmail/status")

    assert response.status_code == 200
    assert refresh.call_count == 1
    for secret in SECRETS:
        assert secret not in response.text
    assert response.json()["client_configured"] is True
    assert response.json()["connections"][0] == {
        "slot": "primary", "connected": True, "email": "a@example.com",
        "source": "app", "status": "connected", "error": None, "method": "oauth",
    }


async def test_status_records_a_rejected_token_and_clears_it_on_success(configured, monkeypatch):
    await store.save_connection("primary", REFRESH_TOKEN, "a@example.com")
    error = RefreshError(
        "invalid_grant: Token has been expired or revoked.", {"error": "invalid_grant"}
    )
    monkeypatch.setattr(Credentials, "refresh", MagicMock(side_effect=error))
    primary = (await configured.get("/api/gmail/status")).json()["connections"][0]

    assert (primary["status"], primary["error"]) == (
        "needs_reconnect", "invalid_grant: Token has been expired or revoked."
    )
    [row] = await _rows()
    assert row.status == "needs_reconnect"

    monkeypatch.setattr(Credentials, "refresh", MagicMock())
    primary = (await configured.get("/api/gmail/status")).json()["connections"][0]
    assert (primary["status"], primary["error"]) == ("connected", None)
    [row] = await _rows()
    assert (row.status, row.last_error) == ("connected", None)


async def test_disconnect_is_204(configured):
    await store.save_connection("primary", REFRESH_TOKEN, "a@example.com")
    assert (await configured.delete("/api/gmail/connections/primary")).status_code == 204
    assert await _rows() == []


@pytest.fixture
def env_token(gmail_env):
    gmail_env.setenv("GOOGLE_CLIENT_ID", "env-id")
    gmail_env.setenv("GOOGLE_CLIENT_SECRET", "env-secret")
    gmail_env.setenv("GOOGLE_REFRESH_TOKEN", "rt-env")
    get_settings.cache_clear()


def _refresh_raises(monkeypatch, *args):
    monkeypatch.setattr(Credentials, "refresh", MagicMock(side_effect=RefreshError(*args)))


@pytest.mark.parametrize("code, status", [
    ("invalid_grant", "needs_reconnect"),
    ("invalid_client", "needs_reconnect"),
    ("invalid_scope", "needs_reconnect"),
    ("unauthorized_client", "needs_reconnect"),
    ("internal_failure", "connected"),
])
def test_only_rejected_credentials_are_flagged(env_token, monkeypatch, code, status):
    _refresh_raises(monkeypatch, f"{code}: description", {"error": code})
    assert TokenManager().get_valid_credentials() is None
    assert store.get_connection("primary").status == status


def test_a_bad_gateway_is_not_flagged(env_token, monkeypatch):
    page = "<html>502 Server Error</html>"
    _refresh_raises(monkeypatch, page, page)
    assert TokenManager().get_valid_credentials() is None
    assert store.get_connection("primary").status == "connected"


@pytest.mark.parametrize("refresh", ["get_valid_credentials", "validate_token_health"])
def test_a_successful_refresh_clears_an_env_slot(env_token, monkeypatch, refresh):
    store.mark_needs_reconnect("primary", "invalid_grant")
    monkeypatch.setattr(Credentials, "refresh", MagicMock())
    getattr(TokenManager(), refresh)()
    assert store.get_connection("primary").status == "connected"


async def test_a_refresh_in_a_worker_thread_is_saved(scratch_db, env_token, monkeypatch):
    await store.load()
    await store.save_connection("primary", REFRESH_TOKEN, "a@example.com")
    _refresh_raises(monkeypatch, "invalid_grant", {"error": "invalid_grant"})
    await asyncio.to_thread(TokenManager().get_valid_credentials)
    await store.flush()
    assert [row.status for row in await _rows()] == ["needs_reconnect"]

    monkeypatch.setattr(Credentials, "refresh", MagicMock())
    await asyncio.to_thread(TokenManager().get_valid_credentials)
    await store.flush()
    assert [row.status for row in await _rows()] == ["connected"]


@pytest.mark.parametrize("old_source", ["app", "env"])
async def test_a_reconnect_during_a_failing_refresh_is_not_flagged(
    scratch_db, env_token, monkeypatch, old_source
):
    """The new connection is saved after the failing token was found to be current."""
    await store.load()
    if old_source == "app":
        await store.save_connection("primary", "rt-old", "a@example.com")
    _refresh_raises(monkeypatch, "invalid_grant", {"error": "invalid_grant"})
    loop = asyncio.get_running_loop()
    mark = store.mark_needs_reconnect

    def reconnect_then_mark(*args, **kwargs):
        saving = store.save_connection("primary", "rt-new", "a@example.com")
        asyncio.run_coroutine_threadsafe(saving, loop).result(timeout=10)
        mark(*args, **kwargs)

    monkeypatch.setattr(store, "mark_needs_reconnect", reconnect_then_mark)
    await asyncio.to_thread(TokenManager().get_valid_credentials)
    await store.flush()

    assert store.get_connection("primary").status == "connected"
    assert [(row.status, row.last_error) for row in await _rows()] == [("connected", None)]
