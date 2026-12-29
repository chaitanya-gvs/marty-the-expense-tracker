"""EmailClient reaches the mailbox only through its transport methods."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.email_ingestion import alert_ingestion_service
from src.services.email_ingestion.client import EmailClient
from src.services.email_ingestion.errors import (
    MailAuthError,
    MailError,
    MailUnavailable,
    MessageNotFound,
)

MESSAGE = {
    "id": "abc",
    "snippet": "You spent",
    "payload": {
        "mimeType": "text/plain",
        "headers": [
            {"name": "Subject", "value": "Alert"},
            {"name": "From", "value": "alerts@example.com"},
            {"name": "Date", "value": "Mon, 1 Dec 2025 10:00:00 +0530"},
        ],
        "body": {"data": "WW91IHNwZW50"},  # "You spent"
    },
}


class FakeTransport(EmailClient):
    def __init__(self):  # no credentials and no service
        self.account_id = "primary"
        self.queries = []

    def ensure_ready(self):
        return True

    def _list_ids(self, query, max_results):
        self.queries.append(query)
        return [{"id": "abc", "threadId": "t1"}]

    def _get_message(self, message_id, format="full"):
        return MESSAGE

    def _get_attachment(self, message_id, attachment_id):
        return b"%PDF"

    def _get_thread(self, thread_id):
        return {"id": thread_id, "messages": [MESSAGE]}


def test_public_methods_use_only_the_transport():
    client = FakeTransport()
    ids = [{"id": "abc", "threadId": "t1"}]

    assert client.list_recent_transaction_emails() == ids
    assert client.list_recent_alert_emails(alert_senders=["alerts@example.com"]) == ids
    assert client.search_emails_by_date_range("2025/12/01", "2025/12/02") == ids
    assert client.get_email_content("abc")["body"] == "You spent"
    assert client.download_attachment("abc", "1") == b"%PDF"
    found = client.search_emails_for_transaction("2025-12-01", 100.0)
    assert [(m["id"], m["subject"], m["snippet"]) for m in found] == [("abc", "Alert", "You spent")]
    assert client.get_email_thread("t1")["messages"] == [MESSAGE]
    assert "from:alerts@example.com" in client.queries[1]


def test_failed_alert_listing_raises():
    client = FakeTransport()
    client._list_ids = MagicMock(side_effect=MailUnavailable("down"))

    with pytest.raises(MailUnavailable):
        client.list_recent_alert_emails(alert_senders=["alerts@example.com"])


@pytest.mark.parametrize("error,advances", [
    (MailUnavailable("down"), False),
    (MailAuthError("rejected while reconnecting"), False),
    (MailError("All Mail is hidden"), False),
    (MessageNotFound("deleted meanwhile"), True),
    (ValueError("odd"), True),
])
async def test_unreadable_mail_does_not_move_the_last_processed_time(error, advances):
    client = FakeTransport()
    client.get_email_content = MagicMock(side_effect=error)
    account = {"id": "1", "nickname": "Card", "alert_sender": "alerts@example.com", "parser_key": "x"}

    with patch.object(alert_ingestion_service, "open_mail_client", lambda account_id: client), \
         patch.object(alert_ingestion_service.parser_registry, "get_parser", lambda key: MagicMock()), \
         patch.object(alert_ingestion_service.TransactionOperations,
                      "get_transactions_by_email_message_ids", AsyncMock(return_value=set())), \
         patch.object(alert_ingestion_service.AccountOperations,
                      "update_alert_last_processed_at", AsyncMock()) as update:
        result = await alert_ingestion_service.AlertIngestionService()._run_for_account(account, None)

    assert result["errors"] == 1
    assert update.await_count == (1 if advances else 0)
