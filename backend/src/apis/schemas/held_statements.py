"""Request and response bodies for /api/statements/held."""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional
from uuid import UUID

from pydantic import BaseModel

from src.services.llm.settings_store import ConnectionProvider


class HeldRowOut(BaseModel):
    """An extracted row. With a ``skip_reason`` it cannot be saved, and only ``description`` is set."""

    date: Optional[date]
    description: str
    amount: Optional[float]
    direction: Optional[str]
    skip_reason: Optional[str]


class HeldStatementOut(BaseModel):
    id: UUID
    held: bool  # False: it matched or was accepted, but its rows are not saved yet
    account: str
    month: Optional[str]
    reason: Optional[Literal["matched", "mismatch", "no_totals", "parse_failed"]] = None
    # Two-decimal amounts. None: the statement does not say, or it could not be read.
    printed_debits: Optional[str] = None
    printed_credits: Optional[str] = None
    printed_change: Optional[str] = None
    extracted_debits: Optional[str] = None
    extracted_credits: Optional[str] = None
    extracted_change: Optional[str] = None
    difference: Optional[str] = None
    provider: Optional[str]
    model: Optional[str]
    cost_usd: Optional[float]
    rows: Optional[list[HeldRowOut]]  # None: they could not be read
    saved_count: int  # how many rows accepting would save, and how many it would not
    unsaved_count: int
    can_accept: bool
    can_reextract: bool
    in_progress: Optional[Literal["accept", "reextract"]]
    last_error: Optional[str]
    updated_at: datetime


class AcceptIn(BaseModel):
    updated_at: Optional[datetime] = None  # as listed: what the user looked at


class ReextractIn(BaseModel):
    """Left out: the provider and model chosen in Settings."""

    provider: Optional[ConnectionProvider] = None
    model: Optional[str] = None
