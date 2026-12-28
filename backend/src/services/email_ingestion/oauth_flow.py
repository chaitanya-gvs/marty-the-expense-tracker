"""
Connecting a Gmail account from the app (OAuth web flow with PKCE).

Pending flows live in memory, so this needs a single worker process. The
authorization code, the client secret and the tokens are never logged or put
in error messages.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from src.services.email_ingestion.credential_store import GMAIL_SCOPES, credential_store
from src.utils.logger import get_logger
from src.utils.settings import get_settings

logger = get_logger(__name__)

# At DEBUG these log whole token requests and responses.
for _name in ("oauthlib", "requests_oauthlib"):
    logging.getLogger(_name).setLevel(logging.INFO)

STATE_TTL_SECONDS = 600
NOT_GRANTED = "Google access was not granted"


class OAuthFlowError(Exception):
    """A connect attempt failed; the message is safe to show."""


@dataclass
class _PendingFlow:
    slot: str
    code_verifier: str = field(repr=False)
    expires_at: float


_pending: dict[str, _PendingFlow] = {}


def _flow(**kwargs) -> Flow:
    config = credential_store.client_config()
    if config is None:
        raise OAuthFlowError("Add the Google OAuth client ID and secret first.")
    return Flow.from_client_config(
        config, scopes=GMAIL_SCOPES, redirect_uri=get_settings().GMAIL_REDIRECT_URI, **kwargs
    )


def start_flow(slot: str) -> str:
    """The Google consent URL that connects ``slot``."""
    flow = _flow()
    # offline + consent: Google returns a refresh token every time.
    auth_url, state = flow.authorization_url(access_type="offline", prompt="consent")
    now = time.monotonic()
    for old in [s for s, pending in _pending.items() if pending.expires_at <= now]:
        del _pending[old]
    _pending[state] = _PendingFlow(slot, flow.code_verifier, now + STATE_TTL_SECONDS)
    return auth_url


def discard_flow(state: str) -> None:
    _pending.pop(state, None)


async def finish_flow(state: str, code: str) -> str:
    """Trade the code for a refresh token, save it, and return the account's address."""
    pending = _pending.pop(state, None)
    if pending is None or pending.expires_at <= time.monotonic():
        raise OAuthFlowError("This connection attempt has expired. Start connecting again.")
    flow = _flow(code_verifier=pending.code_verifier, autogenerate_code_verifier=False)

    try:
        await asyncio.to_thread(flow.fetch_token, code=code, timeout=30)
        credentials = flow.credentials
    except Warning as error:
        # oauthlib raises this when the granted scopes differ from the requested ones.
        logger.warning("Gmail token exchange: %s", type(error).__name__)
        raise OAuthFlowError(NOT_GRANTED) from None
    except Exception as error:
        # The type only: the message can quote the request.
        logger.warning("Gmail token exchange failed: %s", type(error).__name__)
        raise OAuthFlowError("Google rejected the sign-in. Start connecting again.") from None
    if not credentials.refresh_token:
        raise OAuthFlowError(
            "Google did not return a refresh token. Remove the app's access in your "
            "Google account, then connect again."
        )

    try:
        email = await asyncio.to_thread(_email_address, credentials)
    except Exception as error:
        logger.warning("Gmail profile lookup failed: %s", type(error).__name__)
        raise OAuthFlowError(
            "Could not read the Gmail address. Check that the Gmail API is enabled."
        ) from None

    await credential_store.save_connection(pending.slot, credentials.refresh_token, email)
    logger.info("Gmail %s account connected", pending.slot)
    return email


def _email_address(credentials) -> str:
    service = build("gmail", "v1", credentials=credentials, cache_discovery=False)
    return service.users().getProfile(userId="me").execute()["emailAddress"]
