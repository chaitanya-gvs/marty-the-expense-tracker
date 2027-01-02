"""The mail client for a Gmail slot, by how that slot is connected."""
from __future__ import annotations

from src.services.email_ingestion.client import EmailClient
from src.services.email_ingestion.credential_store import credential_store
from src.services.email_ingestion.imap_client import ImapEmailClient


def open_mail_client(account_id: str = "primary") -> EmailClient:
    if credential_store.get_app_password(account_id) is not None:
        return ImapEmailClient(account_id)
    return EmailClient(account_id=account_id)  # raises ValueError if not connected
