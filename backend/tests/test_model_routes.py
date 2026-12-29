"""The /api/models routes. No model is ever called."""
import threading

import httpx
import pytest

from main import app
from src.services.llm import gateway
from src.utils.auth_deps import get_current_user
from tests.test_model_settings import APP_KEY, ENV_KEY, _set_env, llm_env  # noqa: F401

URL = "http://localhost:11434/v1"


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def client(scratch_db, llm_env, monkeypatch):  # noqa: F811
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: "tester")
    async with _client() as http:
        yield http


async def _put(client, path, body, status=204):
    response = await client.put(f"/api/models{path}", json=body)
    assert response.status_code == status, response.text
    assert APP_KEY not in response.text
    return response


async def _get(client):
    response = await client.get("/api/models")
    assert response.status_code == 200, response.text
    for secret in (APP_KEY, ENV_KEY, "enc:v1:"):
        assert secret not in response.text
    return response.json()


async def test_requires_auth(scratch_db, llm_env, monkeypatch):  # noqa: F811
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    async with _client() as http:
        assert (await http.get("/api/models")).status_code == 401


async def test_get_never_returns_key(client, llm_env):  # noqa: F811
    _set_env(llm_env, "GEMINI_API_KEY", ENV_KEY)
    await _put(client, "/connections/openai", {"api_key": APP_KEY})
    body = await _get(client)
    assert body["connections"]["openai"] == {"set": True, "last4": "1234", "source": "app"}
    assert body["connections"]["gemini"] == {"set": True, "last4": "9999", "source": "env"}
    assert body["connections"]["anthropic"] == {"set": False, "last4": None, "source": None}
    assert body["connections"]["custom"] == {
        "set": False, "last4": None, "source": None,
        "key_set": False, "base_url": None, "model": None,
    }
    assert body["default"] is None
    assert body["tasks"] == {"statement_extraction": None}
    assert body["resolved"]["statement_extraction"]["configured"] is False
    assert body["resolved"]["statement_extraction"]["error"]


async def test_choices_show_in_get(client):
    await _put(client, "/connections/custom", {"base_url": URL, "model": "local-model"})
    await _put(client, "/default", {"provider": "custom"})
    await _put(client, "/connections/landingai", {"api_key": APP_KEY})
    await _put(client, "/tasks/statement_extraction", {"provider": "landingai"})
    body = await _get(client)
    assert body["connections"]["custom"] == {
        "set": True, "last4": None, "source": "app",
        "key_set": False, "base_url": URL, "model": "local-model",
    }
    assert body["default"] == {"provider": "custom", "model": "local-model"}
    assert body["tasks"]["statement_extraction"] == {"provider": "landingai", "model": None}
    assert body["resolved"]["statement_extraction"] == {
        "configured": True, "provider": "landingai", "model": None, "error": None,
    }


async def test_removing_connection_in_use_returns_409(client):
    await _put(client, "/connections/openai", {"api_key": APP_KEY})
    await _put(client, "/default", {"provider": "openai", "model": "model-a"})
    assert (await client.delete("/api/models/connections/openai")).status_code == 409

    await _put(client, "/default", {"provider": None})
    await _put(client, "/tasks/statement_extraction", {"provider": "openai", "model": "model-a"})
    assert (await client.delete("/api/models/connections/openai")).status_code == 409

    await _put(client, "/tasks/statement_extraction", {"provider": None})
    assert (await client.delete("/api/models/connections/openai")).status_code == 204
    assert (await _get(client))["connections"]["openai"]["set"] is False


async def test_saved_key_in_use_can_be_removed_when_env_has_one(client, llm_env):  # noqa: F811
    _set_env(llm_env, "OPENAI_API_KEY", ENV_KEY)
    await _put(client, "/connections/openai", {"api_key": APP_KEY})
    await _put(client, "/default", {"provider": "openai", "model": "model-a"})
    assert (await client.delete("/api/models/connections/openai")).status_code == 204
    assert (await _get(client))["connections"]["openai"]["source"] == "env"


async def test_landingai_cannot_be_default(client):
    await _put(client, "/connections/landingai", {"api_key": APP_KEY})
    await _put(client, "/default", {"provider": "landingai"}, status=422)
    assert (await _get(client))["default"] is None


@pytest.mark.parametrize("body", [
    {"model": "m"},
    {"base_url": URL},
    {"base_url": "ftp://host/v1", "model": "m"},
    {"base_url": "localhost:11434", "model": "m"},
    {"base_url": "http://", "model": "m"},
    {"base_url": "http://[bad", "model": "m"},
    {"base_url": "http://host:port/v1", "model": "m"},
    {"base_url": "http://user:hunter2@host/v1", "model": "m"},
    {"base_url": "http://hunter2@host/v1", "model": "m"},
    {"base_url": "http://host/v1?key=hunter2", "model": "m"},
])
async def test_custom_requires_http_url_and_model(client, body):
    response = await _put(client, "/connections/custom", body, status=400)
    assert "hunter2" not in response.text
    assert (await _get(client))["connections"]["custom"]["set"] is False


@pytest.mark.parametrize("path, body", [
    ("/connections/openai", {}),
    ("/connections/openai", {"api_key": "   "}),
    ("/connections/openai", {"api_key": APP_KEY, "base_url": URL}),
    ("/default", {"provider": "anthropic", "model": "m"}),  # not connected
    ("/tasks/statement_extraction", {"provider": "openai"}),  # no model
])
async def test_bad_requests(client, path, body):
    await _put(client, "/connections/openai", {"api_key": APP_KEY})
    await _put(client, path, body, status=400)


@pytest.mark.parametrize("body", [
    {"api_key": {"nested": APP_KEY}},
    [APP_KEY],
    {"api_key": APP_KEY, "model": 5},
])
async def test_validation_errors_do_not_echo_the_body(client, body):
    await _put(client, "/connections/openai", body, status=422)


@pytest.fixture
def probe(monkeypatch):
    calls = []

    def check(connection, model):
        calls.append((connection, model, threading.current_thread()))
        return gateway.Capabilities(True, True, True, False, None)

    monkeypatch.setattr(gateway, "check_capabilities", check)
    return calls


async def test_connection_test_runs_off_the_event_loop(client, probe):
    await _put(client, "/connections/openai", {"api_key": APP_KEY})
    response = await client.post("/api/models/connections/openai/test", json={"model": "model-a"})
    assert response.json() == {
        "provider": "openai", "model": "model-a", "checked": True, "answers": True,
        "structured": True, "reads_pdf": True, "reads_images": False, "error": None,
    }
    assert APP_KEY not in response.text
    [(connection, model, thread)] = probe
    assert (connection.api_key, model) == (APP_KEY, "model-a")
    assert thread is not threading.current_thread()


async def test_connection_test_picks_the_saved_model(client, probe):
    await _put(client, "/connections/custom", {"base_url": URL, "model": "local-model"})
    response = await client.post("/api/models/connections/custom/test")
    assert response.json()["model"] == "local-model"

    await _put(client, "/connections/openai", {"api_key": APP_KEY})
    assert (await client.post("/api/models/connections/openai/test")).status_code == 400
    await _put(client, "/default", {"provider": "openai", "model": "model-a"})
    response = await client.post("/api/models/connections/openai/test")
    assert response.json()["model"] == "model-a"


async def test_connection_test_without_a_connection_or_for_landingai(client, probe):
    response = await client.post("/api/models/connections/openai/test", json={"model": "m"})
    assert response.status_code == 400
    await _put(client, "/connections/landingai", {"api_key": APP_KEY})
    response = await client.post("/api/models/connections/landingai/test")
    assert response.status_code == 200
    assert response.json()["checked"] is False
    assert response.json()["answers"] is None
    assert probe == []


async def test_suggestions(client, monkeypatch):
    monkeypatch.setattr(gateway, "suggested_models", lambda provider: [f"{provider}-model"])
    response = await client.get("/api/models/suggestions/openai")
    assert response.json() == {"provider": "openai", "models": ["openai-model"]}
    response = await client.get("/api/models/suggestions/landingai")
    assert response.json() == {"provider": "landingai", "models": []}
    assert (await client.get("/api/models/suggestions/nope")).status_code == 422
