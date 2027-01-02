"""Connecting Gmail with an app password through /api/gmail. IMAP is always replaced."""
import logging
import threading

import pytest

from src.apis.routes import transaction_read_routes

from src.services.email_ingestion.credential_store import credential_store as store
from src.services.email_ingestion.errors import MailAuthError, MailError, MailUnavailable
from src.services.email_ingestion.imap_session import ImapSession
from tests.test_gmail_routes import _client, anonymous, client, gmail_env  # noqa: F401  (fixtures)

EMAIL, PASSWORD = "someone@example.com", "abcdefghijklmnop"
URL = "/api/gmail/connections/primary/app-password"
REJECTED = (
    "Gmail did not accept this app password. It needs 2-Step Verification; accounts with "
    "Advanced Protection, or whose admin has blocked app passwords or IMAP, have to use "
    "Google sign-in below."
)


@pytest.fixture
def imap(monkeypatch):
    """Sign-ins succeed unless ``error`` is set; ``seen`` records what was tried."""
    state = type("Imap", (), {"error": None, "seen": []})()

    def check(session):
        state.seen.append((session._email, session._password))
        if state.error:
            raise state.error

    monkeypatch.setattr(ImapSession, "check", check)
    return state


async def _save(client, email=EMAIL, password=PASSWORD, url=URL):
    return await client.put(url, json={"email": email, "app_password": password})


async def _primary(client):
    return (await client.get("/api/gmail/status")).json()["connections"][0]


@pytest.mark.parametrize("typed", ["abcd efgh ijkl mnop", "abcd\xa0efgh\xa0ijkl\xa0mnop", f" {PASSWORD}\n"])
async def test_saves_after_a_successful_sign_in(client, imap, typed):
    response = await _save(client, f" {EMAIL} ", typed)

    assert response.status_code == 204, response.text
    assert imap.seen == [(EMAIL, PASSWORD)]
    assert store.get_app_password("primary").password == PASSWORD


@pytest.mark.parametrize("error,status,detail", [
    (MailAuthError("no"), 400, REJECTED),
    (MailUnavailable("down"), 503, "Could not reach Gmail. Try again."),
    (MailError("All Mail is hidden from IMAP."), 400, "All Mail is hidden from IMAP."),
])
async def test_failed_sign_in_saves_nothing(client, imap, error, status, detail):
    await store.save_connection("primary", "rt-old", "old@example.com")
    imap.error = error

    response = await _save(client)

    assert (response.status_code, response.json()["detail"]) == (status, detail)
    info = store.get_connection("primary")
    assert (info.method, info.email) == ("oauth", "old@example.com")


@pytest.mark.parametrize("email,password", [
    ("no-at-sign", PASSWORD), (EMAIL, ""), (EMAIL, "   "), (EMAIL, "pässwörd"), ("sömeone@example.com", PASSWORD),
])
async def test_bad_input(client, imap, email, password):
    response = await _save(client, email, password)

    assert response.status_code == 422
    assert imap.seen == []
    if password.strip():
        assert password not in response.text


async def test_unknown_slot(client, imap):
    assert (await _save(client, url="/api/gmail/connections/third/app-password")).status_code == 422


async def test_password_is_never_returned_or_logged(client, imap, caplog):
    caplog.set_level(logging.DEBUG)
    responses = [await _save(client), await _save(client, "bad")]
    responses.append(await client.get("/api/gmail/status"))
    imap.error = MailAuthError("no")
    responses.append(await _save(client))

    for text in [r.text for r in responses] + [caplog.text]:
        assert PASSWORD not in text and "enc:v1:" not in text


async def test_requires_sign_in(anonymous, imap):
    assert (await _save(anonymous)).status_code == 401
    assert imap.seen == []


async def test_status_reports_the_method_and_checks_the_password(client, imap):
    await _save(client)

    assert await _primary(client) == {
        "slot": "primary", "connected": True, "email": EMAIL, "source": "app",
        "status": "connected", "error": None, "method": "app_password",
    }

    imap.error = MailAuthError("Gmail did not accept the app password")  # revoked
    assert (await _primary(client))["status"] == "needs_reconnect"


@pytest.mark.parametrize("path", ["/api/transactions/t1/emails/search", "/api/transactions/t1/emails/abc"])
async def test_reading_mail_for_a_transaction_does_not_block_the_app(client, monkeypatch, path):
    threads = []

    class Mail:
        def search_emails_for_transaction(self, **kwargs):
            threads.append(threading.current_thread())
            return []

        def get_email_content(self, message_id):
            threads.append(threading.current_thread())
            return {"id": message_id}

    async def transaction(*args, **kwargs):
        return {"transaction_date": "2025-12-01", "amount": 10}

    def open_client(slot):
        threads.append(threading.current_thread())  # signing in is network too
        return Mail()

    monkeypatch.setattr(transaction_read_routes, "handle_database_operation", transaction)
    monkeypatch.setattr(transaction_read_routes, "open_mail_client", open_client)

    assert (await client.get(path)).status_code == 200
    assert threads and threading.main_thread() not in threads
