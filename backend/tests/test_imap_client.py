"""The IMAP mail client gives the same results as the Gmail API one."""
from email.parser import BytesParser
from src.services.email_ingestion.mime_payload import mime_to_payload
import base64
from email.message import EmailMessage
from unittest.mock import MagicMock

import pytest

from src.services.email_ingestion.client import EmailClient
from src.services.email_ingestion.credential_store import credential_store as store
from src.services.email_ingestion.errors import MailAuthError, MailUnavailable
from src.services.email_ingestion.factory import open_mail_client
from src.services.email_ingestion.imap_client import ImapEmailClient
from src.services.email_ingestion.imap_session import ImapSession
from tests.fake_imap import FakeImap, Message
from tests.test_credential_store import env_gmail, gmail_env  # noqa: F401  (fixtures)

EMAIL, PASSWORD = "someone@example.com", "abcdefghijklmnop"
PDF = b"%PDF-1.4\n\x00\x01\x02 binary"
MSGID = 1700000000000000001
ID = format(MSGID, "x")


def _data(text):
    raw = text.encode() if isinstance(text, str) else text
    return {"data": base64.urlsafe_b64encode(raw).decode(), "size": len(raw)}


def _mail(subject="Your statement"):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = "Bank <alerts@example.com>"
    message["Date"] = "Mon, 01 Dec 2025 10:00:00 +0530"
    return message


def _headers(subject="Your statement"):
    return [
        {"name": "Subject", "value": subject},
        {"name": "From", "value": "Bank <alerts@example.com>"},
        {"name": "Date", "value": "Mon, 01 Dec 2025 10:00:00 +0530"},
    ]


def _leaf(mime_type, body, filename=""):
    return {"mimeType": mime_type, "filename": filename, "headers": [], "body": body}


def _multi(mime_type, *parts):
    return {"mimeType": mime_type, "filename": "", "headers": [], "body": {"size": 0}, "parts": list(parts)}


PDF_PART = _leaf("application/pdf", {"attachmentId": "x", "size": len(PDF)}, "s.pdf")
HTML = "<html><body><p>Spent Rs 10 at Shop</p></body></html>\n"


def _plain():
    message = _mail()
    message.set_content("Spent ₹10 at Shop\n")
    return message, _leaf("text/plain", _data("Spent ₹10 at Shop\n"))


def _html():
    message = _mail()
    message.set_content(HTML, subtype="html")
    return message, _leaf("text/html", _data(HTML))


def _alternative():
    message = _mail()
    message.set_content("plain words\n")
    message.add_alternative(HTML, subtype="html")
    return message, _multi(
        "multipart/alternative",
        _leaf("text/plain", _data("plain words\n")), _leaf("text/html", _data(HTML)),
    )


def _mixed():
    message = _mail()
    message.set_content("see attached\n")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="s.pdf")
    return message, _multi("multipart/mixed", _leaf("text/plain", _data("see attached\n")), PDF_PART)


def _nested():
    message = _mail()
    message.set_content("plain words\n")
    message.add_alternative(HTML, subtype="html")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="s.pdf")
    return message, _multi(
        "multipart/mixed",
        _multi("multipart/alternative",
               _leaf("text/plain", _data("plain words\n")), _leaf("text/html", _data(HTML))),
        PDF_PART,
    )


@pytest.fixture
def mailbox():
    servers = []

    def serve(*raws):
        server = FakeImap([Message(MSGID + i, MSGID, raw) for i, raw in enumerate(raws)])
        servers.append(server)
        return server, ImapEmailClient("primary", ImapSession(EMAIL, PASSWORD, connect=server.connect))

    yield serve
    for server in servers:
        server.stop()


def _api(payload):
    client = EmailClient.__new__(EmailClient)
    client.account_id = "primary"
    client.ensure_ready = lambda: True
    client._get_message = lambda message_id, format="full": {"id": message_id, "payload": payload}
    return client


def _comparable(content):
    return {
        **{k: content[k] for k in ("id", "subject", "sender", "date", "body")},
        "attachments": [(a["filename"], a["mime_type"], a["size"]) for a in content["attachments"]],
    }


@pytest.mark.parametrize("sample", [_plain, _html, _alternative, _mixed, _nested])
def test_same_content_as_the_api_reader(mailbox, gmail_env, sample):
    message, payload = sample()
    payload = {**payload, "headers": _headers()}
    _, client = mailbox(message.as_bytes(policy=message.policy.clone(linesep="\n")))

    assert _comparable(client.get_email_content(ID)) == _comparable(_api(payload).get_email_content(ID))


def test_charsets_and_encoded_names(mailbox, gmail_env):
    latin = _mail()
    latin.set_content("Café déjà\n", charset="iso-8859-1")
    windows = _mail()
    windows.set_content("Price €5\n", charset="windows-1252")
    unknown = (b"Subject: =?utf-8?b?4oK5IHNwZW50?=\r\nFrom: a@example.com\r\n"
               b"Content-Type: text/plain; charset=no-such-set\r\n\r\nstill readable\r\n")
    raw_utf8 = "Subject: ₹ unencoded\r\nContent-Type: text/plain\r\n\r\nok\r\n".encode()
    named = _mail()
    named.set_content("x\n")
    named.add_attachment(PDF, maintype="application", subtype="pdf", filename="विवरण.pdf")
    _, client = mailbox(latin.as_bytes(), windows.as_bytes(), unknown, raw_utf8, named.as_bytes())
    content = [client.get_email_content(format(MSGID + i, "x")) for i in range(5)]

    assert content[0]["body"].strip() == "Café déjà"
    assert content[1]["body"].strip() == "Price €5"
    assert (content[2]["subject"], content[2]["body"].strip()) == ("₹ spent", "still readable")
    assert content[3]["subject"] == "₹ unencoded"
    assert content[4]["attachments"][0]["filename"] == "विवरण.pdf"


def test_attachment_bytes_match(mailbox, gmail_env):
    message, _ = _nested()
    server, client = mailbox(message.as_bytes())
    attachment = client.get_email_content(ID)["attachments"][0]

    assert client.download_attachment(ID, attachment["attachment_id"]) == PDF
    assert sum("BODY.PEEK[]" in c for c in server.commands) == 1  # fetched once


def test_listing_thread_and_transaction_search(mailbox, gmail_env):
    message, _ = _nested()
    server, client = mailbox(message.as_bytes(), message.as_bytes())
    second = format(MSGID + 1, "x")

    assert client.list_recent_alert_emails(alert_senders=["alerts@example.com"]) == [
        {"id": second, "threadId": ID}, {"id": ID, "threadId": ID},
    ]
    assert server.queries == ["(from:alerts@example.com)"]
    assert [m["id"] for m in client.get_email_thread(ID)["messages"]] == [ID, second]
    found = client.search_emails_for_transaction("2025-12-01", 10.0)
    assert (found[0]["subject"], found[0]["snippet"]) == ("Your statement", "plain words")


def test_factory_picks_by_method(env_gmail, monkeypatch):
    monkeypatch.setattr("src.services.email_ingestion.client.build", MagicMock())
    assert type(open_mail_client("primary")) is EmailClient
    with pytest.raises(ValueError):
        open_mail_client("secondary")


async def test_factory_uses_imap_for_an_app_password(scratch_db, env_gmail):
    await store.save_app_password("primary", EMAIL, PASSWORD)

    assert type(open_mail_client("primary")) is ImapEmailClient


async def test_rejection_flags_the_slot_and_success_clears_it(scratch_db, gmail_env, mailbox):
    await store.save_app_password("primary", EMAIL, PASSWORD)
    server, client = mailbox(b"Subject: hi\r\n\r\n")

    server.login_reply = "NO [AUTHENTICATIONFAILED] Invalid credentials"
    assert client.ensure_ready() is False
    assert store.get_connection("primary").status == "needs_reconnect"
    with pytest.raises(MailUnavailable):  # so the last-processed time stays put
        client.get_email_content(ID)

    server.login_reply = "OK done"
    assert client.ensure_ready() is True
    assert store.get_connection("primary").status == "connected"

    server.login_reply = "NO [UNAVAILABLE] later"
    client.session.close()
    assert client.ensure_ready() is False
    assert store.get_connection("primary").status == "connected"
    await store.flush()


async def test_statement_workflow_prepares_an_app_password_slot(mailbox, gmail_env):
    from src.services.orchestrator.statement_workflow import StatementWorkflow

    _, client = mailbox()
    workflow = StatementWorkflow.__new__(StatementWorkflow)
    workflow.account_ids, workflow._refreshed_accounts = ["primary"], set()
    workflow.email_clients = {"primary": client}
    workflow.job_id, workflow.event_callback = None, None

    assert await workflow._refresh_all_tokens() is True
    assert workflow._refreshed_accounts == {"primary"}


async def test_rejection_while_reconnecting_flags_the_slot(scratch_db, gmail_env, mailbox):
    await store.save_app_password("primary", EMAIL, PASSWORD)
    server, client = mailbox(b"Subject: hi\r\n\r\n")
    assert client.ensure_ready() is True

    server.drops = 1
    server.login_reply = "NO [AUTHENTICATIONFAILED] Invalid credentials"
    with pytest.raises(MailAuthError):
        client.get_email_content(ID)

    assert store.get_connection("primary").status == "needs_reconnect"
    await store.flush()


def test_search_results_do_not_download_whole_messages(mailbox, gmail_env):
    message = _mail()
    message.set_content("plain words\n")
    message.add_attachment(b"%PDF" + b"0" * 500_000, maintype="application", subtype="pdf", filename="big.pdf")
    server, client = mailbox(message.as_bytes())

    found = client.search_emails_for_transaction("2025-12-01", 10.0)

    assert (found[0]["subject"], found[0]["snippet"]) == ("Your statement", "plain words")
    bodies = [c for c in server.commands if "BODY" in c]
    assert bodies and all("BODY.PEEK[]<0.65536>" in c for c in bodies)
    # The start of a message is not mistaken for the whole of it afterwards.
    assert client.get_email_content(ID)["attachments"][0]["size"] == 500_004


def test_a_flag_change_during_a_listing_is_ignored(mailbox, gmail_env):
    server, client = mailbox(b"Subject: hi\r\n\r\n")
    server.flag_updates = True

    assert client.list_recent_alert_emails(alert_senders=["a@example.com"]) == [{"id": ID, "threadId": ID}]


def test_file_names_written_as_raw_utf8(mailbox, gmail_env):
    raw = (
        'Subject: s\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n--b\r\n'
        'Content-Type: application/pdf; name="विवरण.pdf"\r\n'
        'Content-Disposition: attachment; filename="विवरण.pdf"\r\n\r\n%PDF\r\n--b--\r\n'
    ).encode()
    _, client = mailbox(raw)

    attachment = client.get_email_content(ID)["attachments"][0]

    assert attachment["filename"] == "विवरण.pdf"
    assert client.download_attachment(ID, attachment["attachment_id"]) == b"%PDF"


@pytest.mark.parametrize("charset", ['; charset="utf-8"', '; charset="us-ascii"', ""])
def test_windows_bytes_in_a_mislabelled_body_are_kept(charset):
    """The Gmail API reads such a byte as a character, not as unreadable."""
    raw = (
        f"Content-Type: text/plain{charset}\r\nContent-Transfer-Encoding: 8bit\r\n\r\n".encode()
        + b"INR\xa0500 \xc2\xa0 \xe2\x82\xb9 \x96"
    )
    data = mime_to_payload(BytesParser().parsebytes(raw))["body"]["data"]

    assert base64.urlsafe_b64decode(data).decode() == "INR\u00a0500 \u00a0 \u20b9 \u2013"
