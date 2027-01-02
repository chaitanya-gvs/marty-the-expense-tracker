import imaplib
import socket

import pytest

from src.services.email_ingestion.errors import (
    MailAuthError,
    MailError,
    MailUnavailable,
    MessageNotFound,
)
from src.services.email_ingestion.imap_session import ImapSession
from tests.fake_imap import ALL_MAIL, SPAM, TRASH, FakeImap, Folder, Message

EMAIL, PASSWORD = "someone@example.com", "abcdefghijklmnop"
FIRST, SECOND = 1700000000000000001, 1700000000000000002


@pytest.fixture
def server():
    server = FakeImap([Message(FIRST, FIRST), Message(SECOND, FIRST)])
    yield server
    server.stop()


def _session(server):
    return ImapSession(EMAIL, PASSWORD, connect=server.connect)


def test_opens_all_mail_by_flag():
    name = '"[Gmail]/Tous les messages"'
    server = FakeImap(folders={name: Folder("\\All", [Message(FIRST, FIRST)])})
    try:
        _session(server).check()
        assert f"EXAMINE {name}" in server.commands
    finally:
        server.stop()


def test_hidden_all_mail_says_what_to_change():
    server = FakeImap(folders={'"INBOX"': Folder()})
    try:
        with pytest.raises(MailError, match="Show in IMAP"):
            _session(server).check()
    finally:
        server.stop()


def test_ids_are_hex_and_newest_first(server):
    session = _session(server)
    hex_ids = [format(SECOND, "x"), format(FIRST, "x")]

    assert session.search("x", 10) == [(hex_ids[0], format(FIRST, "x")), (hex_ids[1], format(FIRST, "x"))]
    assert [i for i, _ in session.search("x", 1)] == hex_ids[:1]
    assert session.thread_message_ids(format(FIRST, "x")) == hex_ids[::-1]


def test_no_matches(server):
    server.searches["nothing"] = []

    assert _session(server).search("nothing", 10) == []


def test_query_is_passed_to_gmail_unchanged(server):
    query = 'from:alerts@example.com "₹198" after:2025/12/01'

    _session(server).search(query, 10)

    assert server.queries == [query]
    assert "UID SEARCH CHARSET UTF-8 X-GM-RAW" in server.commands


def test_never_changes_the_mailbox(server):
    session = _session(server)
    session.search("x", 10)
    raw, thread_id = session.fetch(format(SECOND, "x"))
    session.close()

    assert raw == Message(SECOND, FIRST).raw and thread_id == format(FIRST, "x")
    changing = {"SELECT", "STORE", "COPY", "MOVE", "APPEND", "EXPUNGE", "DELETE", "CREATE"}
    verbs = {word for command in server.commands for word in command.upper().split()[:2]}
    assert not changing & verbs
    bodies = [c for c in server.commands if "BODY" in c]
    assert bodies and all("BODY.PEEK[]" in c for c in bodies)


@pytest.mark.parametrize("folder", [TRASH, SPAM])
def test_trashed_message_is_still_found(server, folder):
    server.folders[folder].messages.append(Message(99, 99, b"Subject: gone\r\n\r\n"))
    session = _session(server)

    assert session.fetch(format(99, "x"))[0] == b"Subject: gone\r\n\r\n"
    assert len(session.search("x", 10)) == 2  # searching still reads All Mail
    with pytest.raises(MessageNotFound):
        session.fetch(format(12345, "x"))


@pytest.mark.parametrize("message_id", ["", "not-hex", "1) OR X-GM-RAW x"])
def test_malformed_id_is_not_found(server, message_id):
    with pytest.raises(MessageNotFound):
        _session(server).fetch(message_id)


@pytest.mark.parametrize("reply", [
    "NO [AUTHENTICATIONFAILED] Invalid credentials (Failure)",
    "NO [ALERT] Application-specific password required",
    "NO [ALERT] Your account is not enabled for IMAP use.",
    "NO [ALERT] Please log in via your web browser (Failure)",
])
def test_rejected_password(server, reply):
    server.login_reply = reply

    with pytest.raises(MailAuthError) as error:
        _session(server).check()

    assert PASSWORD not in str(error.value) and error.value.__cause__ is None
    assert server.logins == 1  # not retried


@pytest.mark.parametrize("reply", [
    "NO [UNAVAILABLE] Temporary System Problem",
    "NO [ALERT] Too many simultaneous connections. (Failure)",
])
def test_server_trouble_is_not_a_rejection(server, reply):
    server.login_reply = reply

    with pytest.raises(MailUnavailable):
        _session(server).check()


@pytest.mark.parametrize("error", [ConnectionRefusedError(), socket.timeout(), imaplib.IMAP4.abort("bye")])
def test_unreachable_server(error):
    def connect():
        raise error

    with pytest.raises(MailUnavailable):
        ImapSession(EMAIL, PASSWORD, connect=connect).check()


def test_reconnects_once_after_a_drop(server):
    session = _session(server)
    session.check()

    server.drops = 1
    assert len(session.search("x", 10)) == 2
    assert server.logins == 2

    server.drops = 2
    with pytest.raises(MailUnavailable):
        session.search("x", 10)
    assert len(session.search("x", 10)) == 2  # usable again afterwards
