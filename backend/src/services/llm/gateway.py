"""The only module that imports LiteLLM.

Keys are passed on each call, never exported or logged. Errors carry the error
class and status only, because provider messages often echo part of the key.
"""
import base64
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import pymupdf
from pydantic import BaseModel, ValidationError

from src.utils.pdf_lock import uses_pdf

# LiteLLM reads these while it is imported: no .env loading, no fetching of its
# price list or other catalogs from the internet.
os.environ["LITELLM_MODE"] = "PRODUCTION"
os.environ["LITELLM_OFFLINE_MODE"] = "true"
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
os.environ["LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS"] = "true"

# LiteLLM's debug logs contain request bodies (statement text) and parts of
# keys, and it logs while being imported, so this comes first. The OpenAI SDK
# logs request bodies at DEBUG too.
for _name in ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy"):
    logging.getLogger(_name).disabled = True
logging.getLogger("openai._base_client").setLevel(logging.INFO)

import litellm  # noqa: E402

litellm.telemetry = False
litellm.turn_off_message_logging = True
litellm.suppress_debug_info = True

Provider = Literal["openai", "anthropic", "gemini", "custom"]
ErrorKind = Literal["auth", "not_found", "unsupported", "rate_limit", "connection", "bad_response"]

TIMEOUT_SECONDS = 300
PROBE_WORD = "marmalade"

# Always passed: left empty, LiteLLM takes the address from variables such as
# OPENAI_BASE_URL and sends the key there. Each is in the form LiteLLM expects.
OFFICIAL_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1/messages",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}

_KIND_BY_STATUS: dict[int, ErrorKind] = {
    400: "unsupported",
    401: "auth",
    402: "rate_limit",
    403: "auth",
    404: "not_found",
    413: "unsupported",
    415: "unsupported",
    422: "unsupported",
    429: "rate_limit",
}


@dataclass(frozen=True)
class Connection:
    # "landingai" only carries that key; no model call accepts it.
    provider: Provider | Literal["landingai"]
    api_key: str | None = field(repr=False)
    base_url: str | None = field(default=None, repr=False)  # "custom" only


@dataclass(frozen=True)
class Completion:
    data: BaseModel
    cost_usd: float | None
    model: str


@dataclass(frozen=True)
class Capabilities:
    answers: bool
    structured: bool
    reads_pdf: bool
    reads_images: bool
    error: str | None


class LLMError(Exception):
    def __init__(self, kind: ErrorKind, message: str, cost_usd: float | None = None):
        super().__init__(message)
        self.kind: ErrorKind = kind
        self.cost_usd = cost_usd  # set when a reply was paid for but cannot be used


def _reject_landingai(provider: str) -> None:
    if provider == "landingai":
        raise LLMError("unsupported", "LandingAI cannot be used as a language model")


def _route(connection: Connection, model: str) -> dict:
    """The LiteLLM arguments that decide where a call goes and with which key."""
    provider = connection.provider
    _reject_landingai(provider)
    # Anything left empty would be filled from the environment by LiteLLM, which
    # could send the OpenAI key to another server.
    if provider == "custom":
        if not connection.base_url:
            raise LLMError("connection", "No URL is set for the custom endpoint")
        return {
            "model": f"openai/{model}",
            "base_url": connection.base_url,
            "api_key": connection.api_key or "no-key",
        }
    if not connection.api_key:
        raise LLMError("auth", f"No API key is set for {provider}")
    return {
        "model": f"{provider}/{model.removeprefix(provider + '/')}",
        "base_url": OFFICIAL_BASE_URLS[provider],
        "api_key": connection.api_key,
    }


def _data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _content(pdf: bytes | None, text: str | None, images: list[bytes] | None) -> list[dict]:
    parts: list[dict] = []
    if pdf is not None:
        file = {"filename": "statement.pdf", "file_data": _data_url("application/pdf", pdf)}
        parts.append({"type": "file", "file": file})
    if text is not None:
        parts.append({"type": "text", "text": text})
    for image in images or []:
        mime = "image/jpeg" if image.startswith(b"\xff\xd8") else "image/png"
        parts.append({"type": "image_url", "image_url": {"url": _data_url(mime, image)}})
    return parts


def _classify(error: Exception) -> LLMError:
    status = getattr(error, "status_code", None)
    if isinstance(error, litellm.APIResponseValidationError):
        kind: ErrorKind = "bad_response"
    else:
        kind = _KIND_BY_STATUS.get(status, "connection")
    return LLMError(kind, f"Model call failed: {type(error).__name__} (status {status})")


def _parse(response, schema: type[BaseModel]) -> BaseModel:
    if not response.choices:
        raise LLMError("bad_response", "The model sent no reply")
    choice = response.choices[0]
    if choice.finish_reason == "length":
        raise LLMError("bad_response", "The model's reply was cut off")
    reply = (choice.message.content or "").strip()
    if reply.startswith("```"):
        reply = reply.removeprefix("```json").removeprefix("```").removesuffix("```")
    try:
        return schema.model_validate_json(reply)
    except ValidationError:
        pass
    # Raised outside the handler so the reply is not kept on the exception.
    raise LLMError("bad_response", "The model's reply did not match the expected structure")


def _cost(response, connection: Connection, model: str) -> float | None:
    if connection.provider == "custom":
        return None  # the price list says nothing about another server
    try:
        return litellm.completion_cost(completion_response=response, model=model)
    except Exception:
        return None


def complete_structured(
    connection: Connection,
    model: str,
    *,
    instructions: str,
    schema: type[BaseModel],
    pdf: bytes | None = None,
    text: str | None = None,
    images: list[bytes] | None = None,
) -> Completion:
    route = _route(connection, model)
    extra: dict = {}
    # A custom server is never assumed to accept a schema parameter.
    if connection.provider != "custom" and litellm.supports_response_schema(model=route["model"]):
        extra["response_format"] = schema
    else:
        instructions = (
            f"{instructions}\n\nReply with JSON only, matching this JSON schema:\n"
            f"{json.dumps(schema.model_json_schema())}"
        )
    model_id = route["model"]
    messages = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": _content(pdf, text, images)},
    ]

    failure: LLMError | None = None
    try:
        # No retries: the OpenAI client sends a failed request twice more by default, each
        # of which can be charged. The next workflow run tries again.
        response = litellm.completion(
            **route, **extra, messages=messages, timeout=TIMEOUT_SECONDS, max_retries=0
        )
    except Exception as error:
        failure = _classify(error)
    del route  # holds the key; a traceback that captures locals must not show it
    if failure:
        # Raised outside the handler so the provider's exception is not chained.
        raise failure

    cost = _cost(response, connection, model_id)
    try:
        data = _parse(response, schema)
    except LLMError as error:
        error.cost_usd = cost
        raise
    return Completion(data=data, cost_usd=cost, model=model)


class _Probe(BaseModel):
    word: str


@uses_pdf
def _probe_document() -> tuple[bytes, bytes]:
    """A one-word page, as a PDF and as a PNG."""
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=80)
        page.insert_text((20, 45), PROBE_WORD, fontsize=24)
        return document.tobytes(), page.get_pixmap().tobytes("png")


def check_capabilities(connection: Connection, model: str) -> Capabilities:
    """Make up to three small paid calls to learn what a model can do."""
    _reject_landingai(connection.provider)

    def probe(**attachment) -> str:
        instructions = "Answer with the single word written in the message or attachment."
        result = complete_structured(
            connection, model, instructions=instructions, schema=_Probe, **attachment
        )
        return result.data.word

    try:
        probe(text="ok")
    except LLMError as error:
        answered = error.kind == "bad_response"
        return Capabilities(answered, False, False, False, str(error))

    error_message = None

    def reads(**attachment) -> bool:
        nonlocal error_message
        try:
            # A model that silently drops the attachment cannot know the word.
            return PROBE_WORD in probe(**attachment).lower()
        except LLMError as error:
            if error.kind not in ("unsupported", "bad_response"):
                error_message = str(error)
            return False

    pdf, png = _probe_document()
    reads_pdf = reads(pdf=pdf)
    reads_images = reads(images=[png])
    return Capabilities(True, True, reads_pdf, reads_images, error_message)


def suggested_models(provider: Provider) -> list[str]:
    """Models in LiteLLM's bundled price list that can do extraction."""
    _reject_landingai(provider)
    if provider == "custom":
        return []
    today = date.today().isoformat()
    return sorted({
        name.removeprefix(f"{provider}/")
        for name, info in litellm.model_cost.items()
        if info.get("litellm_provider") == provider
        and info.get("mode") in ("chat", "responses")
        and info.get("supports_response_schema")
        and (info.get("supports_pdf_input") or info.get("supports_vision"))
        and info.get("deprecation_date", "9999") > today
        and not name.startswith("ft:")
    })
