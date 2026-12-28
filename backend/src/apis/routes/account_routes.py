"""
FastAPI routes for account management.
"""

from __future__ import annotations

from typing import Callable
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from src.apis.schemas.accounts import AccountCreate, AccountOut, AccountUpdate, ParserKeyOut
from src.services.accounts.keys import ALERT_PARSER_KEYS, PARSER_KEYS
from src.services.database_manager.operations import AccountOperations
from src.services.database_manager.operations.account_operations import AccountError
from src.utils.logger import get_logger

logger = get_logger(__name__)


class _NoEchoRoute(APIRoute):
    """
    Keeps the request body out of validation errors.

    FastAPI's 422 response repeats the offending input, which for a missing
    field is the whole body, statement password included.
    """

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def without_input(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as error:
                raise RequestValidationError(
                    [{k: e[k] for k in ("type", "loc", "msg") if k in e} for e in error.errors()]
                ) from None

        return without_input


router = APIRouter(prefix="/accounts", tags=["accounts"], route_class=_NoEchoRoute)


def _to_out(row: dict) -> AccountOut:
    return AccountOut.model_validate({
        **row,
        "is_active": bool(row["is_active"]),
        "has_password": bool(row["statement_password"]),
    })


def _fields(payload: AccountCreate | AccountUpdate) -> dict:
    fields = payload.model_dump(exclude_unset=True)
    if fields.get("statement_password") is not None:
        fields["statement_password"] = fields["statement_password"].get_secret_value()
    return fields


@router.get("", response_model=list[AccountOut])
async def list_accounts(include_inactive: bool = False):
    return [_to_out(row) for row in await AccountOperations.list_accounts(include_inactive)]


@router.get("/parser-keys", response_model=list[ParserKeyOut])
async def list_parser_keys():
    return [
        ParserKeyOut(key=key, has_alert_parser=key in ALERT_PARSER_KEYS)
        for key in sorted(PARSER_KEYS)
    ]


@router.post("", response_model=AccountOut, status_code=201)
async def create_account(payload: AccountCreate):
    try:
        return _to_out(await AccountOperations.create_account(_fields(payload)))
    except AccountError as error:
        raise HTTPException(error.status_code, str(error)) from None


@router.patch("/{account_id}", response_model=AccountOut)
async def update_account(account_id: UUID, payload: AccountUpdate):
    try:
        return _to_out(await AccountOperations.update_account(account_id, _fields(payload)))
    except AccountError as error:
        raise HTTPException(error.status_code, str(error)) from None


@router.delete("/{account_id}", status_code=204)
async def deactivate_account(account_id: UUID):
    if not await AccountOperations.deactivate_account(account_id):
        raise HTTPException(404, "Account not found")
