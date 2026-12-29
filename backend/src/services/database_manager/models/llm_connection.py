from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from src.services.database_manager.connection import Base


class LlmConnection(Base):
    """A model provider connection saved from the app."""

    __tablename__ = "llm_connections"

    provider: Mapped[str] = mapped_column(String, primary_key=True)
    api_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # encrypted (secret_box)
    base_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # "custom" only
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
