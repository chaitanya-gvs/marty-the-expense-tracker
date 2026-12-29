"""Request and response bodies for /api/models. No response carries a key."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, SecretStr

from src.services.llm.gateway import Provider
from src.services.llm.settings_store import ConnectionProvider

Task = Literal["statement_extraction"]


class ConnectionOut(BaseModel):
    set: bool = False
    last4: Optional[str] = None
    source: Optional[Literal["app", "env"]] = None


class CustomConnectionOut(ConnectionOut):
    key_set: bool = False
    base_url: Optional[str] = None
    model: Optional[str] = None


class ConnectionsOut(BaseModel):
    openai: ConnectionOut
    anthropic: ConnectionOut
    gemini: ConnectionOut
    custom: CustomConnectionOut
    landingai: ConnectionOut


class ChoiceOut(BaseModel):
    provider: ConnectionProvider
    model: Optional[str] = None


class ResolvedOut(BaseModel):
    """What a task would use now; ``error`` says why there is nothing."""

    configured: bool
    provider: Optional[ConnectionProvider] = None
    model: Optional[str] = None
    error: Optional[str] = None


class ModelSettingsOut(BaseModel):
    connections: ConnectionsOut
    default: Optional[ChoiceOut]
    tasks: dict[Task, Optional[ChoiceOut]]
    resolved: dict[Task, ResolvedOut]


class ConnectionIn(BaseModel):
    """``api_key`` for a provider; ``base_url``, ``model`` and maybe a key for "custom"."""

    api_key: Optional[SecretStr] = None  # left out: the custom endpoint keeps its key
    base_url: Optional[str] = None
    model: Optional[str] = None


class DefaultIn(BaseModel):
    provider: Optional[Provider]  # null clears the choice
    model: Optional[str] = None


class TaskIn(BaseModel):
    provider: Optional[ConnectionProvider]  # null returns the task to the default
    model: Optional[str] = None


class ConnectionTestIn(BaseModel):
    model: Optional[str] = None


class ConnectionTestOut(BaseModel):
    provider: ConnectionProvider
    model: Optional[str] = None
    checked: bool  # false for LandingAI, which has nothing to check
    answers: Optional[bool] = None
    structured: Optional[bool] = None
    reads_pdf: Optional[bool] = None
    reads_images: Optional[bool] = None
    error: Optional[str] = None


class SuggestionsOut(BaseModel):
    provider: ConnectionProvider
    models: list[str]
