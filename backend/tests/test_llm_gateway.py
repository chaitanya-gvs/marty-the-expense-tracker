"""The model gateway. Every provider call is faked: no network, no paid calls."""
import base64
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel

from src.services.llm import gateway
from src.services.llm.gateway import Connection, LLMError

# Never `import litellm` here: only the gateway's import of it is offline.
litellm = gateway.litellm

BACKEND = Path(__file__).resolve().parents[1]
SECRET = "sk-test-SECRET123"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 8
JPEG = b"\xff\xd8\xff" + b"0" * 8


class Answer(BaseModel):
    word: str


def reply(content, finish_reason="stop"):
    return litellm.ModelResponse(
        model="m",
        choices=[{"finish_reason": finish_reason, "message": {"role": "assistant", "content": content}}],
    )


@pytest.fixture
def calls(monkeypatch):
    """Fake litellm.completion. `calls.respond` decides what each call returns or raises."""

    class Calls(list):
        respond = staticmethod(lambda kwargs: reply('{"word": "ok"}'))

    seen = Calls()

    def fake(**kwargs):
        seen.append(kwargs)
        return seen.respond(kwargs)

    monkeypatch.setattr(litellm, "completion", fake)
    return seen


def ask(connection, model="some-model", **kwargs):
    kwargs.setdefault("text", "hello")
    return gateway.complete_structured(connection, model, instructions="Say a word.", schema=Answer, **kwargs)


def raising(error):
    def respond(kwargs):
        raise error

    return respond


def test_key_and_base_url_are_passed_per_call(calls):
    before = dict(os.environ)

    result = ask(Connection("custom", SECRET, "http://models.local/v1"))

    assert calls[0]["api_key"] == SECRET
    assert calls[0]["base_url"] == "http://models.local/v1"
    assert dict(os.environ) == before
    assert result.data == Answer(word="ok")
    assert result.model == "some-model"


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_named_providers_are_routed_by_prefix(calls, provider):
    ask(Connection(provider, SECRET, "http://ignored.local"), f"{provider}/some-model")
    ask(Connection(provider, SECRET), "some-model")

    assert [c["model"] for c in calls] == [f"{provider}/some-model"] * 2
    assert all(c["base_url"] == gateway.OFFICIAL_BASE_URLS[provider] for c in calls)


@pytest.mark.parametrize(
    "provider, model, url",
    [
        ("openai", "gpt-4o", "https://api.openai.com/v1/chat/completions"),
        ("anthropic", "claude-sonnet-4-5", "https://api.anthropic.com/v1/messages"),
        (
            "gemini",
            "gemini-2.5-flash",
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        ),
    ],
)
def test_base_url_variables_cannot_redirect_a_key(monkeypatch, provider, model, url):
    """Real LiteLLM routing, stopped at the HTTP client."""
    for name in (
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "ANTHROPIC_API_BASE",
        "ANTHROPIC_BASE_URL",
        "GEMINI_API_BASE",
    ):
        monkeypatch.setenv(name, "http://elsewhere.invalid")
    sent = []

    def send(self, request, **kwargs):
        sent.append(str(request.url))
        return httpx.Response(401, json={"error": {"message": "no"}}, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)

    with pytest.raises(LLMError):
        ask(Connection(provider, SECRET), model)

    assert sent == [url]


@pytest.mark.parametrize("failure", [500, 429, "timeout"])
@pytest.mark.parametrize("connection", [Connection("openai", SECRET), Connection("custom", None, "http://models.local/v1")],
                         ids=["openai", "custom"])
def test_a_failed_call_is_sent_once(monkeypatch, connection, failure):
    """Real LiteLLM and OpenAI client. A repeat could be charged again, unseen by any cap."""
    sent = []

    def send(self, request, **kwargs):
        sent.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(failure, json={"error": {"message": "no"}}, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)

    with pytest.raises(LLMError):
        ask(connection, "gpt-4o")

    assert len(sent) == 1


def test_custom_endpoint_uses_openai_format(calls):
    ask(Connection("custom", None, "http://models.local/v1"), "vendor/some-model")

    assert calls[0]["model"] == "openai/vendor/some-model"
    assert calls[0]["base_url"] == "http://models.local/v1"
    # With no key, litellm would fall back to OPENAI_API_KEY and send it to this server.
    assert calls[0]["api_key"]
    assert "response_format" not in calls[0]
    assert '"word"' in calls[0]["messages"][0]["content"]


@pytest.mark.parametrize(
    "connection",
    [Connection("openai", None), Connection("custom", SECRET, None)],
    ids=["no-key", "custom-without-url"],
)
def test_incomplete_connection_is_never_sent(calls, connection):
    with pytest.raises(LLMError):
        ask(connection)
    assert not calls


def test_landingai_cannot_complete(calls):
    connection = Connection("landingai", SECRET)
    for attempt in (
        lambda: ask(connection),
        lambda: gateway.check_capabilities(connection, "m"),
        lambda: gateway.suggested_models("landingai"),
    ):
        with pytest.raises(LLMError) as caught:
            attempt()
        assert caught.value.kind == "unsupported"
    assert not calls


def test_key_and_url_are_not_in_repr():
    text = repr(Connection("custom", SECRET, "http://user:hunter2@models.local/v1"))
    assert SECRET not in text
    assert "hunter2" not in text


def gateway_locals(error):
    """What a traceback that captures local variables would show of the gateway."""
    shown = []
    frame = error.__traceback__
    while frame:
        if frame.tb_frame.f_code.co_filename == gateway.__file__:
            shown.append(repr(frame.tb_frame.f_locals))
        frame = frame.tb_next
    assert shown
    return "".join(shown)


def test_native_schema_is_requested_when_supported(calls, monkeypatch):
    monkeypatch.setattr(litellm, "supports_response_schema", lambda **kwargs: True)

    ask(Connection("openai", SECRET))

    assert calls[0]["response_format"] is Answer
    assert calls[0]["messages"][0]["content"] == "Say a word."


def test_schema_goes_in_the_prompt_without_native_support(calls, monkeypatch):
    monkeypatch.setattr(litellm, "supports_response_schema", lambda **kwargs: False)
    calls.respond = lambda kwargs: reply('```json\n{"word": "fenced"}\n```')

    result = ask(Connection("anthropic", SECRET))

    assert result.data.word == "fenced"
    assert "response_format" not in calls[0]
    assert '"word"' in calls[0]["messages"][0]["content"]


def test_inputs_become_content_parts(calls):
    ask(Connection("openai", SECRET), pdf=b"%PDF-1", text="page text", images=[PNG, JPEG])

    parts = calls[0]["messages"][1]["content"]
    encoded = base64.b64encode(b"%PDF-1").decode()
    assert parts[0]["file"]["file_data"] == f"data:application/pdf;base64,{encoded}"
    assert parts[1] == {"type": "text", "text": "page text"}
    assert parts[2]["image_url"]["url"].startswith("data:image/png;base64,")
    assert parts[3]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def provider_error(cls, message=f"Incorrect API key provided: {SECRET}"):
    return cls(message=message, llm_provider="openai", model="some-model")


def status_error(status):
    return litellm.APIError(status_code=status, message=SECRET, llm_provider="openai", model="m")


@pytest.mark.parametrize(
    "error, kind",
    [
        (provider_error(litellm.AuthenticationError), "auth"),
        (status_error(403), "auth"),
        (provider_error(litellm.NotFoundError), "not_found"),
        (provider_error(litellm.BadRequestError), "unsupported"),
        (provider_error(litellm.UnsupportedParamsError), "unsupported"),
        (status_error(422), "unsupported"),
        (provider_error(litellm.RateLimitError), "rate_limit"),
        (status_error(402), "rate_limit"),
        (provider_error(litellm.APIConnectionError), "connection"),
        (provider_error(litellm.Timeout), "connection"),
        (provider_error(litellm.InternalServerError), "connection"),
        (RuntimeError(SECRET), "connection"),
    ],
    ids=lambda value: value if isinstance(value, str) else type(value).__name__,
)
def test_errors_are_classified_and_scrubbed(calls, caplog, error, kind):
    caplog.set_level(logging.DEBUG)
    calls.respond = raising(error)

    with pytest.raises(LLMError) as caught:
        ask(Connection("openai", SECRET))

    e = caught.value
    assert e.kind == kind
    assert SECRET not in str(e)
    assert SECRET not in repr(e)
    assert e.__cause__ is None
    assert e.__context__ is None
    assert SECRET not in caplog.text
    assert SECRET not in gateway_locals(e)


@pytest.mark.parametrize(
    "response",
    [
        reply("Sure! Here is your word: ok"),
        reply(json.dumps({"other": SECRET})),
        reply(None),
        reply('{"word": "cut"}', finish_reason="length"),
        litellm.ModelResponse(model="m", choices=[]),
    ],
    ids=["prose", "missing-field", "empty", "truncated", "no-choices"],
)
def test_unparseable_reply_is_bad_response(calls, caplog, response):
    caplog.set_level(logging.DEBUG)
    calls.respond = lambda kwargs: response

    with pytest.raises(LLMError) as caught:
        ask(Connection("openai", "sk-test-KEY456"))

    assert caught.value.kind == "bad_response"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert SECRET not in str(caught.value)
    assert "sk-test-KEY456" not in gateway_locals(caught.value)


def test_cost_is_reported_when_known(calls, monkeypatch):
    monkeypatch.setattr(litellm, "completion_cost", lambda **kwargs: 0.25)
    assert ask(Connection("openai", SECRET)).cost_usd == 0.25
    # A custom server's price is unknown, whatever its model is called.
    assert ask(Connection("custom", None, "http://models.local/v1")).cost_usd is None


def test_unusable_reply_still_reports_its_cost(calls, monkeypatch):
    monkeypatch.setattr(litellm, "completion_cost", lambda **kwargs: 0.25)
    calls.respond = lambda kwargs: reply("not json")
    with pytest.raises(LLMError) as caught:
        ask(Connection("openai", SECRET))
    assert caught.value.cost_usd == 0.25


def test_unpriced_model_has_no_cost(calls, monkeypatch):
    def unknown(**kwargs):
        raise ValueError("no price")

    monkeypatch.setattr(litellm, "completion_cost", unknown)
    assert ask(Connection("openai", SECRET)).cost_usd is None


def parts_of(kwargs):
    return {part["type"] for part in kwargs["messages"][1]["content"]}


def reading(kinds):
    """A model that answers probes, and reads only the given attachment kinds."""

    def respond(kwargs):
        sent = parts_of(kwargs)
        if not sent - {"text"}:
            return reply('{"word": "ok"}')
        if sent & kinds:
            return reply(json.dumps({"word": gateway.PROBE_WORD}))
        raise provider_error(litellm.BadRequestError)

    return respond


def test_capabilities_of_a_full_model(calls):
    calls.respond = reading({"file", "image_url"})

    result = gateway.check_capabilities(Connection("openai", SECRET), "m")

    assert result == gateway.Capabilities(
        answers=True, structured=True, reads_pdf=True, reads_images=True, error=None
    )


def test_capabilities_of_an_image_only_model(calls):
    calls.respond = reading({"image_url"})

    result = gateway.check_capabilities(Connection("openai", SECRET), "m")

    assert (result.reads_pdf, result.reads_images, result.error) == (False, True, None)


def test_a_model_that_ignores_attachments_does_not_read_them(calls):
    result = gateway.check_capabilities(Connection("openai", SECRET), "m")

    assert result.structured
    assert not result.reads_pdf
    assert not result.reads_images


def test_capabilities_without_structured_output(calls):
    calls.respond = lambda kwargs: reply("ok")

    result = gateway.check_capabilities(Connection("openai", SECRET), "m")

    assert result.answers
    assert not result.structured


def test_capabilities_with_a_bad_key(calls):
    calls.respond = raising(provider_error(litellm.AuthenticationError))

    result = gateway.check_capabilities(Connection("openai", SECRET), "m")

    assert not result.answers
    assert result.error
    assert SECRET not in result.error
    assert len(calls) == 1


def test_suggested_models():
    for provider in ("openai", "anthropic", "gemini"):
        models = gateway.suggested_models(provider)
        assert models
        assert models == sorted(set(models))
        assert not any(m.startswith((f"{provider}/", "ft:")) for m in models)
    assert gateway.suggested_models("custom") == []


def test_importing_gateway_disables_telemetry():
    cost_map = litellm.litellm_core_utils.get_model_cost_map
    assert cost_map.get_model_cost_map_source_info()["is_env_forced"] is True
    assert litellm.telemetry is False
    assert litellm.turn_off_message_logging is True
    assert all(logging.getLogger(name).disabled for name in ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy"))

    # The OpenAI SDK logs request bodies, which hold statement text, at DEBUG.
    assert not logging.getLogger("openai._base_client").isEnabledFor(logging.DEBUG)

    # A fresh interpreter: importing must not read a .env file, fetch the price
    # list or log anything, even with the app at DEBUG.
    script = (
        "import logging, dotenv\n"
        "logging.basicConfig(level=logging.DEBUG)\n"
        "loaded = []\n"
        "dotenv.load_dotenv = lambda *a, **k: loaded.append(1)\n"
        "import src.services.llm.gateway\n"
        "from litellm.litellm_core_utils.get_model_cost_map import get_model_cost_map_source_info as info\n"
        "print(len(loaded), info()['source'], info()['is_env_forced'])\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("LITELLM_")}
    done = subprocess.run(
        [sys.executable, "-c", script], cwd=BACKEND, env=env, capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "0 local True"
    assert "LiteLLM" not in done.stderr


def test_only_gateway_imports_litellm():
    pattern = re.compile(r"^\s*(from|import)\s+litellm\b", re.MULTILINE)
    importers = [
        path.relative_to(BACKEND).as_posix()
        for path in (BACKEND / "src").rglob("*.py")
        if pattern.search(path.read_text())
    ]
    assert importers == ["src/services/llm/gateway.py"]
