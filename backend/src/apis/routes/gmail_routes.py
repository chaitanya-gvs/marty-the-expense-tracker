"""
FastAPI routes for connecting Gmail accounts.

``callback_router`` is public: Google redirects the browser to it, and the
single-use ``state`` of a flow started by a signed-in user is what protects it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional, get_args
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse

from src.apis.no_echo import NoEchoRoute
from src.apis.schemas.gmail import (
    GmailAppPasswordIn,
    GmailClientIn,
    GmailConnectIn,
    GmailConnectionOut,
    GmailConnectOut,
    GmailExchangeIn,
    GmailExchangeOut,
    GmailStatusOut,
    Slot,
)
from src.services.email_ingestion import oauth_flow
from src.services.email_ingestion.credential_store import credential_store
from src.services.email_ingestion.errors import MailAuthError, MailError, MailUnavailable
from src.services.email_ingestion.imap_client import ImapEmailClient
from src.services.email_ingestion.imap_session import ImapSession
from src.services.email_ingestion.token_manager import TokenManager
from src.utils.logger import get_logger
from src.utils.settings import get_settings

logger = get_logger(__name__)

APP_PASSWORD_REJECTED = (
    "Gmail did not accept this app password. It needs 2-Step Verification; accounts with "
    "Advanced Protection, or whose admin has blocked app passwords or IMAP, have to use "
    "Google sign-in below."
)

router = APIRouter(prefix="/gmail", tags=["gmail"], route_class=NoEchoRoute)
callback_router = APIRouter(prefix="/gmail", tags=["gmail"])


class _DropCallbackQuery(logging.Filter):
    """Keeps the authorization code, in the callback's query, out of the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn's arguments: client, method, path with query, HTTP version, status.
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and "/gmail/callback" in str(args[2]):
            record.args = (*args[:2], str(args[2]).split("?", 1)[0], *args[3:])
        return True


# uvicorn configures its loggers before it imports the app.
logging.getLogger("uvicorn.access").addFilter(_DropCallbackQuery())


def _try_sign_in(slot: str) -> None:
    """Records a rejected credential, and clears the flag on success."""
    if credential_store.get_app_password(slot) is None:
        TokenManager(slot).validate_token_health()
        return
    client = ImapEmailClient(slot)
    try:
        client.ensure_ready()
    finally:
        client.session.close()


async def _connection_status(slot: str) -> GmailConnectionOut:
    if credential_store.is_connected(slot):
        await asyncio.to_thread(_try_sign_in, slot)
        await credential_store.flush()
    info = credential_store.get_connection(slot)
    if info is None:
        return GmailConnectionOut(slot=slot, connected=False)
    return GmailConnectionOut(
        slot=slot,
        connected=credential_store.is_connected(slot),
        email=info.email,
        source=info.source,
        status=info.status,
        error=info.last_error,
        method=info.method,
    )


@router.get("/status", response_model=GmailStatusOut)
async def gmail_status():
    return GmailStatusOut(
        client_configured=credential_store.client_config() is not None,
        redirect_uri=get_settings().GMAIL_REDIRECT_URI,
        connections=await asyncio.gather(*map(_connection_status, get_args(Slot))),
    )


@router.put("/client", status_code=204)
async def save_client(payload: GmailClientIn):
    await credential_store.save_client(payload.client_id, payload.client_secret.get_secret_value())


@router.post("/connect", response_model=GmailConnectOut)
async def connect(payload: GmailConnectIn):
    try:
        return GmailConnectOut(auth_url=oauth_flow.start_flow(payload.slot))
    except oauth_flow.OAuthFlowError as error:
        raise HTTPException(400, str(error)) from None


@router.post("/exchange", response_model=GmailExchangeOut)
async def exchange(payload: GmailExchangeIn):
    """For when the browser cannot reach the callback: the user pastes its address."""
    try:
        query = parse_qs(urlsplit(payload.redirect_url.get_secret_value().strip()).query)
    except ValueError:
        query = {}
    state, code = query.get("state", [None])[0], query.get("code", [None])[0]
    if "error" in query:
        if state:
            oauth_flow.discard_flow(state)
        raise HTTPException(400, oauth_flow.NOT_GRANTED)
    if not state or not code:
        raise HTTPException(400, "Paste the whole address of the page Google sent you to.")
    try:
        return GmailExchangeOut(email=await oauth_flow.finish_flow(state, code))
    except oauth_flow.OAuthFlowError as error:
        raise HTTPException(400, str(error)) from None


@router.put("/connections/{slot}/app-password", status_code=204)
async def save_app_password(slot: Slot, payload: GmailAppPasswordIn):
    """Sign in once to test the password, then save it."""
    password = payload.app_password.get_secret_value()
    session = ImapSession(payload.email, password)
    try:
        await asyncio.to_thread(session.check)
    except MailAuthError:
        raise HTTPException(400, APP_PASSWORD_REJECTED) from None
    except MailUnavailable:
        raise HTTPException(503, "Could not reach Gmail. Try again.") from None
    except MailError as error:
        raise HTTPException(400, str(error)) from None
    finally:
        await asyncio.to_thread(session.close)
    await credential_store.save_app_password(slot, payload.email, password)
    logger.info("Gmail %s account connected with an app password", slot)


@router.delete("/connections/{slot}", status_code=204)
async def disconnect(slot: Slot):
    await credential_store.disconnect(slot)


@callback_router.get("/callback")
async def callback(
    state: Optional[str] = None, code: Optional[str] = None, error: Optional[str] = None
):
    result = "error"
    if error and state:
        oauth_flow.discard_flow(state)
    elif state and code:
        try:
            await oauth_flow.finish_flow(state, code)
            result = "connected"
        except oauth_flow.OAuthFlowError as failure:
            logger.warning("Gmail connect failed: %s", failure)
        except Exception as failure:
            logger.error("Gmail connect failed: %s", type(failure).__name__)
    frontend = get_settings().FRONTEND_URL.rstrip("/")
    return RedirectResponse(f"{frontend}/settings?tab=gmail&result={result}", status_code=303)
