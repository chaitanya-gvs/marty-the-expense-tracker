"""FastAPI routes for model provider connections and task assignment."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Optional

from fastapi import APIRouter, HTTPException

from src.apis.no_echo import NoEchoRoute
from src.apis.schemas.models import (
    ChoiceOut,
    ConnectionIn,
    ConnectionOut,
    ConnectionsOut,
    ConnectionTestIn,
    ConnectionTestOut,
    CustomConnectionOut,
    DefaultIn,
    ModelSettingsOut,
    ResolvedOut,
    SuggestionsOut,
    Task,
    TaskIn,
)
from src.services.llm import gateway
from src.services.llm import settings_store as store

router = APIRouter(prefix="/models", tags=["models"], route_class=NoEchoRoute)


def _connection_out(provider: str, info: store.ConnectionInfo | None) -> ConnectionOut:
    out = CustomConnectionOut() if provider == "custom" else ConnectionOut()
    if info is None:
        return out
    out.set, out.source = True, info.source
    # The end of a very short key would be most of it.
    if info.api_key and len(info.api_key) >= 8:
        out.last4 = info.api_key[-4:]
    if isinstance(out, CustomConnectionOut):
        out.key_set = info.api_key is not None
        out.base_url, out.model = info.base_url, info.model
    return out


def _resolved_out(current: store.Snapshot, task: str) -> ResolvedOut:
    try:
        resolved = current.resolve(task)
    except store.NoModelConfigured as error:
        return ResolvedOut(configured=False, error=str(error))
    return ResolvedOut(configured=True, provider=resolved.provider, model=resolved.model)


def _choice_out(choice: store.Choice | None) -> ChoiceOut | None:
    return ChoiceOut(**asdict(choice)) if choice else None


@router.get("", response_model=ModelSettingsOut)
async def model_settings():
    current = await store.snapshot()
    return ModelSettingsOut(
        connections=ConnectionsOut(**{
            provider: _connection_out(provider, current.connections.get(provider))
            for provider in store.PROVIDERS
        }),
        default=_choice_out(current.default),
        tasks={task: _choice_out(current.tasks[task]) for task in store.TASKS},
        resolved={task: _resolved_out(current, task) for task in store.TASKS},
    )


@router.put("/connections/{provider}", status_code=204)
async def save_connection(provider: store.ConnectionProvider, payload: ConnectionIn):
    try:
        await store.save_connection(
            provider,
            api_key=payload.api_key.get_secret_value() if payload.api_key else None,
            base_url=payload.base_url,
            model=payload.model,
            keep_key="api_key" not in payload.model_fields_set,
        )
    except store.InvalidModelSetting as error:
        raise HTTPException(400, str(error)) from None


@router.delete("/connections/{provider}", status_code=204)
async def delete_connection(provider: store.ConnectionProvider):
    try:
        await store.delete_connection(provider)
    except store.ConnectionInUse as error:
        raise HTTPException(409, str(error)) from None


@router.post("/connections/{provider}/test", response_model=ConnectionTestOut)
async def test_connection(
    provider: store.ConnectionProvider, payload: Optional[ConnectionTestIn] = None
):
    """Up to three small paid calls to the model."""
    current = await store.snapshot()
    info = current.connections.get(provider)
    if info is None:
        raise HTTPException(400, f"{provider} is not connected")
    if provider == "landingai":
        return ConnectionTestOut(provider=provider, checked=False)
    model = ((payload and payload.model) or "").strip() or info.model
    if not model:
        choices = (*current.tasks.values(), current.default)
        model = next((c.model for c in choices if c and c.provider == provider), None)
    if not model:
        raise HTTPException(400, "Choose a model to test")
    connection = gateway.Connection(provider, info.api_key, info.base_url)
    result = await asyncio.to_thread(gateway.check_capabilities, connection, model)
    return ConnectionTestOut(provider=provider, model=model, checked=True, **asdict(result))


@router.put("/default", status_code=204)
async def set_default(payload: DefaultIn):
    try:
        await store.set_default(payload.provider, payload.model)
    except store.InvalidModelSetting as error:
        raise HTTPException(400, str(error)) from None


@router.put("/tasks/{task}", status_code=204)
async def set_task(task: Task, payload: TaskIn):
    try:
        await store.set_task(task, payload.provider, payload.model)
    except store.InvalidModelSetting as error:
        raise HTTPException(400, str(error)) from None


@router.get("/suggestions/{provider}", response_model=SuggestionsOut)
async def suggestions(provider: store.ConnectionProvider):
    models = []
    if provider != "landingai":
        models = await asyncio.to_thread(gateway.suggested_models, provider)
    return SuggestionsOut(provider=provider, models=models)
