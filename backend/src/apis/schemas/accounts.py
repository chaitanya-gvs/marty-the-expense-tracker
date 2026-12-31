"""
API schemas for account endpoints.
"""

import re
from datetime import date
from typing import Annotated, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field, SecretStr, StringConstraints, model_validator

AccountType = Literal["credit_card", "savings", "current", "cash"]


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
    """
    Schema for creating an account.

    A cash account has no bank and no statements: only its nickname and type are
    needed, and the rest is filled in. Every other type needs the statement
    sender and password.
    """
    nickname: RequiredText
    bank_name: RequiredText
    account_type: AccountType
    account_number: RequiredText
    # Checked in statement_details_for_banks: cash accounts leave them empty.
    statement_sender: Annotated[str, StringConstraints(strip_whitespace=True)]
    statement_password: SecretStr
    alert_sender: OptionalText = None
    statement_match: OptionalText = None
    parser_key: OptionalText = None
    billing_cycle_start: Optional[Day] = None

    @model_validator(mode="before")
    @classmethod
    def cash_needs_no_bank(cls, data):
        if isinstance(data, dict) and data.get("account_type") == "cash":
            nickname = data.get("nickname")
            data = {
                "bank_name": nickname.strip() if isinstance(nickname, str) and nickname.strip() else "Cash",
                "account_number": "cash",
                "statement_sender": "",
                "statement_password": "",
                **data,
            }
        return data

    @model_validator(mode="after")
    def statement_details_for_banks(self):
        if self.account_type == "cash":
            return self
        if not re.search(r"[^,\s]", self.statement_sender):
            raise ValueError("statement_sender needs at least one address")
        if not self.statement_password.get_secret_value():
            raise ValueError("statement_password cannot be empty")
        return self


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
