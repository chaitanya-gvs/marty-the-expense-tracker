"""Request and response bodies for /api/gmail. No response carries a secret."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, SecretStr

Slot = Literal["primary", "secondary"]


class GmailConnectionOut(BaseModel):
    slot: Slot
    connected: bool
    email: Optional[str] = None
    source: Optional[Literal["app", "env"]] = None
    status: Optional[str] = None
    error: Optional[str] = None


class GmailStatusOut(BaseModel):
    client_configured: bool
    redirect_uri: str
    connections: list[GmailConnectionOut]


class GmailClientIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    client_id: str = Field(min_length=1)
    client_secret: SecretStr = Field(min_length=1)


class GmailConnectIn(BaseModel):
    slot: Slot


class GmailConnectOut(BaseModel):
    auth_url: str


class GmailExchangeIn(BaseModel):
    redirect_url: SecretStr  # carries the authorization code


class GmailExchangeOut(BaseModel):
    email: str
