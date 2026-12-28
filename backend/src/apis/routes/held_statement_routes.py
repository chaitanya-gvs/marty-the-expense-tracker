"""FastAPI routes for statements held because their rows do not add up."""
from __future__ import annotations

from typing import Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException

from src.apis.routes import workflow_routes
from src.apis.schemas.held_statements import AcceptIn, HeldStatementOut, ReextractIn
from src.services.llm.settings_store import NoModelConfigured
from src.services.statement_processor import held

router = APIRouter(prefix="/statements/held", tags=["held statements"])


async def _claim(statement_id: UUID, action: held.Action) -> str:
    key = await held.find_key(statement_id)
    # A job could extract or save the same statement. No await between this and the claim.
    if workflow_routes.is_active():
        raise held.HeldStatementError("A workflow is running. Try again when it finishes.")
    held.claim(key, action)
    return key


@router.get("", response_model=list[HeldStatementOut])
async def list_held_statements():
    return await held.list_held(workflow_active=workflow_routes.is_active())


@router.post("/{statement_id}/accept", status_code=204)
async def accept_held_statement(statement_id: UUID, payload: Optional[AcceptIn] = None):
    """Save the rows although they do not match the printed totals."""
    try:
        key = await _claim(statement_id, "accept")
        try:
            await held.accept(key, payload.updated_at if payload else None)
        finally:
            held.release(key)
    except held.HeldStatementError as error:
        raise HTTPException(error.status, str(error)) from None


@router.post("/{statement_id}/reextract", status_code=202)
async def reextract_held_statement(statement_id: UUID, payload: Optional[ReextractIn] = None):
    """
    Start a paid extraction. It can take minutes, so this returns at once: the
    list shows it as ``in_progress``, then its outcome or ``last_error``.
    """
    choice = payload or ReextractIn()
    try:
        key = await _claim(statement_id, "reextract")
        await held.start_reextract(key, choice.provider, (choice.model or "").strip() or None)
    except held.HeldStatementError as error:
        raise HTTPException(error.status, str(error)) from None
    except NoModelConfigured as error:
        raise HTTPException(400, str(error)) from None
    return {"status": "started"}
