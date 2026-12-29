"""Request and response bodies for /api/gmail. No response carries a secret."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

Slot = Literal["primary", "secondary"]


class GmailConnectionOut(BaseModel):
    slot: Slot
    connected: bool
    email: Optional[str] = None
    source: Optional[Literal["app", "env"]] = None
    status: Optional[str] = None
    error: Optional[str] = None
    method: Optional[Literal["oauth", "app_password"]] = None


class GmailStatusOut(BaseModel):
    client_configured: bool
    redirect_uri: str
    connections: list[GmailConnectionOut]


class GmailClientIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    client_id: str = Field(min_length=1)
    client_secret: SecretStr = Field(min_length=1)


class GmailAppPasswordIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: str
    app_password: SecretStr

    @field_validator("email")
    @classmethod
    def _address(cls, value: str) -> str:
        # IMAP sign-in takes ASCII only.
        if not value.isascii() or "@" not in value:
            raise ValueError("Enter the Gmail address")
        return value

    @field_validator("app_password")
    @classmethod
    def _password(cls, value: SecretStr) -> SecretStr:
        # Google shows it in four groups, sometimes with non-breaking spaces.
        password = "".join(value.get_secret_value().split())
        if not password or not password.isascii():
            raise ValueError("Enter the app password")
        return SecretStr(password)


class GmailConnectIn(BaseModel):
    slot: Slot


class GmailConnectOut(BaseModel):
    auth_url: str


class GmailExchangeIn(BaseModel):
    redirect_url: SecretStr  # carries the authorization code


class GmailExchangeOut(BaseModel):
    email: str
