from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from src.services.database_manager.connection import Base


class GmailConnection(Base):
    """A Gmail account connected from the app."""

    __tablename__ = "gmail_connections"

    slot: Mapped[str] = mapped_column(String, primary_key=True)  # primary, secondary
    email: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    refresh_token: Mapped[str] = mapped_column(Text, nullable=False)  # encrypted (secret_box)
    status: Mapped[str] = mapped_column(String, nullable=False)  # connected, needs_reconnect
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
