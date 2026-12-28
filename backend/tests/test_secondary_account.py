"""A workflow run must not fail because the secondary Gmail account is not connected."""
from unittest.mock import AsyncMock, patch

import pytest

from src.services.orchestrator import statement_workflow
from src.services.orchestrator.statement_workflow import StatementWorkflow


def _workflow(connected, **kwargs):
    with patch.multiple(
        statement_workflow,
        EmailClient=lambda account_id: account_id,
        GoogleCloudStorageService=lambda: None,
        DocumentExtractor=lambda: None,
        SplitwiseService=lambda: None,
    ), patch.object(
        statement_workflow.credential_store, "is_connected", lambda slot: slot in connected
    ):
        return StatementWorkflow(**kwargs)


@pytest.mark.parametrize("env,requested,connected,accounts,skipped", [
    (None, None, {"primary"}, ["primary"], False),
    (None, None, {"primary", "secondary"}, ["primary", "secondary"], False),
    ("", None, {"primary", "secondary"}, ["primary", "secondary"], False),
    ("true", None, {"primary"}, ["primary"], True),
    (None, True, {"primary"}, ["primary"], True),
    ("false", None, {"primary", "secondary"}, ["primary"], False),
    ("true", False, {"primary", "secondary"}, ["primary"], False),
])
async def test_secondary_account_selection(monkeypatch, env, requested, connected, accounts, skipped):
    if env is None:
        monkeypatch.delenv("ENABLE_SECONDARY_ACCOUNT", raising=False)
    else:
        monkeypatch.setenv("ENABLE_SECONDARY_ACCOUNT", env)
    events = []
    workflow = _workflow(
        connected, enable_secondary_account=requested, event_callback=events.append
    )
    assert workflow.account_ids == accounts
    assert list(workflow.email_clients) == accounts

    # Nothing else is included, so the run only announces itself.
    with patch.object(workflow, "_refresh_all_tokens", AsyncMock()):
        await workflow.run_complete_workflow(
            include_email_ingestion=False, include_statement=False, include_splitwise=False,
        )
    warnings = [e for e in events if e["event"] == "token_refresh_skipped"]
    assert [(e["account"], e["level"]) for e in warnings] == (
        [("secondary", "warning")] if skipped else []
    )
