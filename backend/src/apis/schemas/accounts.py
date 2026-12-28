"""
API schemas for account endpoints.
"""

from datetime import date
from typing import Annotated, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field, SecretStr, StringConstraints, model_validator

AccountType = Literal["credit_card", "savings", "current"]


def _blank_to_none(value):
    if isinstance(value, str) and not value.strip():
        return None
    return value


RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalText = Annotated[
    Optional[Annotated[str, StringConstraints(strip_whitespace=True)]],
    BeforeValidator(_blank_to_none),
]
# A comma-separated list with at least one address.
Senders = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"[^,\s]")]
Password = Annotated[SecretStr, Field(min_length=1)]
Day = Annotated[int, Field(ge=1, le=31)]


class AccountCreate(BaseModel):
    """Schema for creating an account"""
    nickname: RequiredText
    bank_name: RequiredText
    account_type: AccountType
    account_number: RequiredText
    statement_sender: Senders
    statement_password: Password
    alert_sender: OptionalText = None
    statement_match: OptionalText = None
    parser_key: OptionalText = None
    billing_cycle_start: Optional[Day] = None


class AccountUpdate(BaseModel):
    """
    Schema for updating an account: only the fields sent are changed.

    Optional fields are cleared with null; required ones cannot be.
    """
    nickname: Optional[RequiredText] = None
    bank_name: Optional[RequiredText] = None
    account_type: Optional[AccountType] = None
    account_number: Optional[RequiredText] = None
    statement_sender: Optional[Senders] = None
    statement_password: Optional[Password] = None
    alert_sender: OptionalText = None
    statement_match: OptionalText = None
    parser_key: OptionalText = None
    billing_cycle_start: Optional[Day] = None
    is_active: Optional[bool] = None

    @model_validator(mode="after")
    def required_fields_are_not_null(self):
        optional = {"alert_sender", "statement_match", "parser_key", "billing_cycle_start"}
        for name in self.model_fields_set - optional:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class AccountOut(BaseModel):
    """An account as returned by the API. The statement password is never included."""
    id: UUID
    slug: str
    nickname: Optional[str]
    bank_name: str
    account_type: str
    account_number: str
    statement_sender: str
    alert_sender: Optional[str]
    statement_match: Optional[str]
    parser_key: Optional[str]
    billing_cycle_start: Optional[int]
    is_active: bool
    has_password: bool
    last_statement_date: Optional[date]


class ParserKeyOut(BaseModel):
    key: str
    has_alert_parser: bool
