"""EmailClient for a slot connected with an app password: the same methods over IMAP."""
from __future__ import annotations

from email.message import Message
from email.parser import BytesParser
from typing import Any, Callable, List, Optional, TypeVar

from src.services.email_ingestion.client import EmailClient
from src.services.email_ingestion.credential_store import credential_store
from src.services.email_ingestion.errors import MailAuthError, MailError
from src.services.email_ingestion.imap_session import ImapSession
from src.services.email_ingestion.mime_payload import attachment_bytes, mime_to_payload
from src.utils.logger import get_logger
from src.utils.settings import get_settings

logger = get_logger(__name__)

SNIPPET_LENGTH = 200
# Enough for the headers and the start of the text, which come before attachments.
PREVIEW_BYTES = 64 * 1024

T = TypeVar("T")


class ImapEmailClient(EmailClient):
    def __init__(self, account_id: str = "primary", session: Optional[ImapSession] = None):
        self.settings = get_settings()
        self.account_id = account_id
        self._password: Optional[tuple[str, str]] = None  # what the session signs in with
        if session is None:
            saved = credential_store.get_app_password(account_id)
            if saved is None:
                raise ValueError(f"No Gmail app password for {account_id} account")
            session = ImapSession(saved.email, saved.password)
            self._password = (saved.password, saved.email)
        else:
            saved = credential_store.get_app_password(account_id)
            if saved is not None:
                self._password = (saved.password, saved.email)
        self.session = session
        # Reading a message and then its attachment should download it once.
        self._last: Optional[tuple[str, Message, str]] = None

    def ensure_ready(self) -> bool:
        try:
            self.session.check()
        except MailAuthError as error:
            if self._password:
                credential_store.mark_needs_reconnect(
                    self.account_id, str(error), expected=self._password
                )
            logger.error("Gmail rejected the app password for %s", self.account_id)
            return False
        except MailError as error:
            logger.error("Could not read Gmail for %s: %s", self.account_id, error)
            return False
        if self._password:
            credential_store.mark_connected(self.account_id, expected=self._password)
        return True

    def _read(self, action: Callable[[], T]) -> T:
        """A password rejected while reconnecting flags the slot too."""
        try:
            return action()
        except MailAuthError as error:
            if self._password:
                credential_store.mark_needs_reconnect(
                    self.account_id, str(error), expected=self._password
                )
            raise

    def _fetch(self, message_id: str, preview: bool = False) -> tuple[Message, str]:
        if self._last is not None and self._last[0] == message_id:
            return self._last[1], self._last[2]
        limit = PREVIEW_BYTES if preview else None
        raw, thread_id = self._read(lambda: self.session.fetch(message_id, limit))
        message = BytesParser().parsebytes(raw)
        if not preview:  # a preview is not the whole message
            self._last = (message_id, message, thread_id)
        return message, thread_id

    def _list_ids(self, query: str, max_results: int) -> List[dict[str, Any]]:
        found = self._read(lambda: self.session.search(query or "newer_than:100y", max_results))
        return [{"id": message_id, "threadId": thread_id} for message_id, thread_id in found]

    def _get_message(self, message_id: str, format: str = "full") -> dict[str, Any]:
        message, thread_id = self._fetch(message_id, preview=format == "metadata")
        payload = mime_to_payload(message)
        resource = {"id": message_id, "threadId": thread_id, "payload": payload}
        if format == "metadata":
            resource["snippet"] = " ".join(self._first_text(payload).split())[:SNIPPET_LENGTH]
        return resource

    def _first_text(self, payload: dict) -> str:
        if "parts" not in payload:
            text = self._extract_email_body(payload)
            return self._html_to_text(text) if payload.get("mimeType") == "text/html" else text
        parts = sorted(payload["parts"], key=lambda part: part.get("mimeType") == "text/html")
        return next(filter(None, map(self._first_text, parts)), "")

    def _get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        return attachment_bytes(self._fetch(message_id)[0], attachment_id)

    def _get_thread(self, thread_id: str) -> dict[str, Any]:
        ids = self._read(lambda: self.session.thread_message_ids(thread_id))
        return {"id": thread_id, "messages": [self._get_message(i) for i in ids]}
