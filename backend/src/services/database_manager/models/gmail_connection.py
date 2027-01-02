from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from src.services.database_manager.connection import Base


class GmailConnection(Base):
    """A Gmail account connected from the app."""

    __tablename__ = "gmail_connections"
    __table_args__ = (
        CheckConstraint(
            "(method = 'oauth' AND refresh_token IS NOT NULL AND app_password IS NULL) OR "
            "(method = 'app_password' AND app_password IS NOT NULL AND refresh_token IS NULL)",
            name="chk_gmail_connection_secret",
        ),
    )

    slot: Mapped[str] = mapped_column(String, primary_key=True)  # primary, secondary
    email: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    method: Mapped[str] = mapped_column(String, nullable=False, server_default="oauth")  # oauth, app_password
    # Whichever the method uses; encrypted (secret_box). The other is null.
    refresh_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    app_password: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)  # connected, needs_reconnect
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
