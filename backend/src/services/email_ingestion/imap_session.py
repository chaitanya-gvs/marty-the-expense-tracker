"""
One IMAP connection to a Gmail mailbox, using Gmail's IMAP extensions.

Read-only: folders are opened with EXAMINE and bodies fetched with BODY.PEEK.
Message and thread ids are Gmail's, in hex, as the Gmail API writes them.
"""
from __future__ import annotations

import imaplib
import re
import ssl
import threading
import weakref
from typing import Callable, Optional, TypeVar

from src.services.email_ingestion.errors import (
    MailAuthError,
    MailError,
    MailUnavailable,
    MessageNotFound,
)

T = TypeVar("T")

# Parts of Gmail's sign-in replies that mean "this will not work until the user
# changes something". Anything else is worth trying again later.
REJECTIONS = (
    "AUTHENTICATIONFAILED", "INVALID CREDENTIALS", "APPLICATION-SPECIFIC PASSWORD",
    "WEB BROWSER", "WEBALERT", "NOT ENABLED FOR IMAP", "IMAP ACCESS IS DISABLED",
)
FOLDER_LINE = re.compile(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)')


def _connect_gmail() -> imaplib.IMAP4:
    return imaplib.IMAP4_SSL(
        "imap.gmail.com", 993, ssl_context=ssl.create_default_context(), timeout=30
    )


def _logout(connection: imaplib.IMAP4) -> None:
    try:
        connection.logout()
    except Exception:
        pass  # the connection is being thrown away


def _number(value: str) -> int:
    """A Gmail id as IMAP wants it. Anything else names no message."""
    if not re.fullmatch(r"[0-9a-fA-F]{1,16}", value or ""):
        raise MessageNotFound("No such message")
    return int(value, 16)


def _attribute(name: str, text: bytes) -> Optional[str]:
    found = re.search(rb"\b%s (\d+)" % name.encode(), text)
    return found[1].decode() if found else None


def _hex(value: str) -> str:
    return format(int(value), "x")


class ImapSession:
    def __init__(
        self, email: str, password: str,
        connect: Callable[[], imaplib.IMAP4] = _connect_gmail,
    ):
        self._email = email
        self._password = password
        self._connect = connect
        self._lock = threading.RLock()  # imaplib is not thread safe
        self._connection: Optional[imaplib.IMAP4] = None
        self._finalizer: Optional[weakref.finalize] = None
        self._folders: dict[str, str] = {}  # "\\all" etc. -> name
        self._open: Optional[str] = None

    # -- what callers use -------------------------------------------------

    def check(self) -> None:
        """Sign in and open All Mail."""
        self._run(lambda: self._examine("\\all"))

    def search(self, query: str, limit: int) -> list[tuple[str, str]]:
        """(message id, thread id) matching a Gmail search, newest first."""
        def action():
            self._examine("\\all")
            # A literal carries any characters, quotes included.
            self._connection.literal = query.encode()
            uids = self._uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")[0].split()
            return self._ids(uids[::-1][:limit])
        return self._run(action)

    def fetch(self, message_id: str, limit: Optional[int] = None) -> tuple[bytes, str]:
        """
        (RFC 822 bytes, thread id), looking in Trash and Spam too.

        ``limit`` asks for only that many bytes from the start of the message.
        """
        number = _number(message_id)
        body = "BODY.PEEK[]" if limit is None else f"BODY.PEEK[]<0.{limit}>"

        def action():
            for flag in ("\\all", "\\trash", "\\junk"):
                if flag != "\\all" and flag not in self._folders:
                    continue
                self._examine(flag)
                uids = self._uid("SEARCH", "X-GM-MSGID", str(number))[0].split()
                if not uids:
                    continue
                data = self._uid("FETCH", uids[0].decode(), f"(X-GM-THRID {body})")
                raw, text = None, b""
                for item in data:
                    if isinstance(item, tuple):
                        text, raw = text + item[0], item[1]
                    elif item:
                        text += b" " + item
                if raw is None:
                    continue
                return raw, _hex(_attribute("X-GM-THRID", text) or "0")
            raise MessageNotFound("No such message")
        return self._run(action)

    def thread_message_ids(self, thread_id: str) -> list[str]:
        """The thread's messages, oldest first."""
        number = _number(thread_id)

        def action():
            self._examine("\\all")
            uids = self._uid("SEARCH", "X-GM-THRID", str(number))[0].split()
            return [message_id for message_id, _ in self._ids(uids)]
        return self._run(action)

    def close(self) -> None:
        with self._lock:
            self._drop()

    # -- the connection ----------------------------------------------------

    def _run(self, action: Callable[[], T]) -> T:
        """Run ``action``, signing in again once if the connection has gone."""
        with self._lock:
            for attempt in (1, 2):
                try:
                    if self._connection is None:
                        self._sign_in()
                    return action()
                except (imaplib.IMAP4.abort, OSError) as error:
                    self._drop()
                    if attempt == 2:
                        raise MailUnavailable(
                            f"Could not reach Gmail ({type(error).__name__})"
                        ) from None
                except imaplib.IMAP4.error as error:
                    self._drop()
                    raise MailUnavailable(f"Gmail refused a request ({type(error).__name__})") from None
                except MessageNotFound:
                    raise
                except MailError:
                    self._drop()
                    raise

    def _sign_in(self) -> None:
        connection = self._connect()
        self._connection = connection
        self._finalizer = weakref.finalize(self, _logout, connection)
        try:
            connection.login(self._email, self._password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as error:
            reply = str(error).upper()
            if any(rejection in reply for rejection in REJECTIONS):
                raise MailAuthError("Gmail did not accept the app password") from None
            raise MailUnavailable("Gmail could not sign in just now") from None

        status, lines = connection.list()
        if status != "OK":
            raise MailUnavailable("Gmail did not list the folders")
        self._folders = {}
        for line in lines:
            found = isinstance(line, bytes) and FOLDER_LINE.match(line.decode("utf-8", "replace"))
            if found:
                for flag in found["flags"].lower().split():
                    self._folders[flag] = found["name"]
        if "\\all" not in self._folders:
            raise MailError(
                "All Mail is hidden from IMAP. In Gmail, open Settings, Labels, "
                'and turn on "Show in IMAP" for All Mail.'
            )

    def _drop(self) -> None:
        self._connection = self._open = None
        if self._finalizer is not None:
            self._finalizer()  # logs out, once
            self._finalizer = None

    def _examine(self, flag: str) -> None:
        name = self._folders[flag]
        if self._open != name:
            status, _ = self._connection.select(name, readonly=True)  # EXAMINE
            if status != "OK":
                raise MailUnavailable("Gmail did not open a folder")
            self._open = name

    def _uid(self, *args: str) -> list:
        status, data = self._connection.uid(*args)
        if status != "OK":
            raise MailUnavailable("Gmail refused a request")
        return data

    def _ids(self, uids: list[bytes]) -> list[tuple[str, str]]:
        """(message id, thread id) for each UID, in the order given."""
        if not uids:
            return []
        data = self._uid("FETCH", b",".join(uids).decode(), "(X-GM-MSGID X-GM-THRID)")
        found = {}
        for item in data:
            text = item[0] if isinstance(item, tuple) else item
            if not text:
                continue
            # Gmail may slip in a line about flags, with a UID and no ids.
            uid, message_id, thread_id = (
                _attribute(name, text) for name in ("UID", "X-GM-MSGID", "X-GM-THRID")
            )
            if uid and message_id and thread_id:
                found[uid.encode()] = (_hex(message_id), _hex(thread_id))
        return [found[uid] for uid in uids if uid in found]
