"""Tests for the TrustedRouter router: requests, model list, settings and setup."""

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import config, router_dispatch, runtime_settings
from backend.api.routes import models as models_route

CHAT_URL = "https://api.trustedrouter.com/v1/chat/completions"
MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture
def requests_sent(monkeypatch, tmp_path):
    """Set both cloud keys and answer every request locally."""
    monkeypatch.setattr(runtime_settings, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setattr(config, "TRUSTEDROUTER_API_KEY", "trustedrouter-key")
    sent = []

    async def post(self, url, **kwargs):
        sent.append({"url": url, **kwargs})
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return sent


async def _ask_every_way(router_type):
    """Call each dispatch entry point once with one model."""
    models = ["openai/gpt-6-sol"]
    single = await router_dispatch.query_model(router_type, model=models[0], messages=MESSAGES)
    parallel = await router_dispatch.query_models_parallel(router_type, models, MESSAGES)
    streamed = [item async for item in router_dispatch.query_models_streaming(router_type, models, MESSAGES)]
    staged = await router_dispatch.query_models_with_stage_timeout(router_type, models, MESSAGES, min_results=1)
    return [single, parallel[models[0]], streamed[0][1], staged[models[0]]]


@pytest.mark.asyncio
async def test_every_entry_point_uses_the_routers_own_address_key_and_header(requests_sent):
    answers = await _ask_every_way("trustedrouter")

    assert [answer["content"] for answer in answers] == ["done"] * 4
    assert len(requests_sent) == 4
    for request in requests_sent:
        assert request["url"] == CHAT_URL
        assert request["headers"]["Authorization"] == "Bearer trustedrouter-key"
        assert request["headers"]["X-Title"] == "LLM Council Plus"
        assert request["json"]["model"] == "openai/gpt-6-sol"

    requests_sent.clear()
    await _ask_every_way("openrouter")

    assert len(requests_sent) == 4
    for request in requests_sent:
        assert request["url"] == config.OPENROUTER_API_URL
        assert request["headers"]["Authorization"] == "Bearer openrouter-key"
        assert "X-Title" not in request["headers"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limits,expected", [
    ({"reasoning_effort": "low"}, {"reasoning_effort": "low"}),
    ({"reasoning_max_tokens": 2048}, {"reasoning": {"max_tokens": 2048}}),
    ({}, {"temperature": 0.2}),
])
async def test_reasoning_is_sent_without_openrouter_routing(requests_sent, limits, expected):
    runtime_settings.save_runtime_settings(runtime_settings.RuntimeSettings(
        generation_limits={"stage1": {"max_tokens": 4096, **limits}}))

    await router_dispatch.query_model(
        "trustedrouter", model="m", messages=[], stage="STAGE1", temperature=0.2)

    assert requests_sent[0]["json"] == {"model": "m", "messages": [], "max_tokens": 4096, **expected}


@pytest.mark.asyncio
async def test_missing_key_is_reported_and_nothing_is_sent(requests_sent, monkeypatch):
    monkeypatch.setattr(config, "TRUSTEDROUTER_API_KEY", "")

    with pytest.raises(ValueError, match="TRUSTEDROUTER_API_KEY is required"):
        await router_dispatch.query_model("trustedrouter", model="m", messages=[])

    assert requests_sent == []


@pytest.mark.asyncio
async def test_connection_error_names_the_router(requests_sent, monkeypatch):
    async def refuse(self, url, **kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", refuse)
    result = await router_dispatch.query_model("trustedrouter", model="m", messages=[])

    assert result["error_message"] == "Cannot connect to TrustedRouter API"


def test_images_are_accepted():
    content = router_dispatch.build_message_content(
        "trustedrouter", "look", [{"content": "data:image/png;base64,AAA", "filename": "x.png"}])

    assert content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}


def _model_list(monkeypatch, rows):
    """GET /api/models for TrustedRouter with `rows` as the upstream list."""
    from ..main import app

    sent = []

    async def get(self, url, **kwargs):
        sent.append({"url": url, **kwargs})
        return httpx.Response(200, request=httpx.Request("GET", url), json={"data": rows})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(models_route, "_models_cache", {})
    return TestClient(app).get("/api/models?router_type=trustedrouter"), sent


def test_model_list_is_read_without_the_key(monkeypatch):
    monkeypatch.setattr(config, "TRUSTEDROUTER_API_KEY", "trustedrouter-key")
    response, sent = _model_list(monkeypatch, [
        {"id": "openai/gpt-6-sol", "name": "GPT-6 Sol", "description": "text",
         "context_length": 400000, "pricing": {"prompt": "0.000002", "completion": "0.000012"},
         "architecture": {"modality": "text+image->text", "input_modalities": ["text", "image"]},
         "top_provider": {"context_length": 400000}},
        {"id": "vendor/unknown", "name": None, "description": None, "context_length": None,
         "pricing": None, "architecture": None, "top_provider": None},
        {"id": "vendor/fetch-tool", "name": "Fetch", "pricing": {"request": "0.0008"}},
    ])

    assert response.status_code == 200
    payload = response.json()
    assert payload["router_type"] == "trustedrouter"
    rows = {row["id"]: row for row in payload["models"]}
    assert set(rows) == {"openai/gpt-6-sol", "vendor/unknown"}
    assert rows["openai/gpt-6-sol"]["contextLength"] == 400000
    assert rows["openai/gpt-6-sol"]["outputPrice"] == "$12/M"
    assert rows["openai/gpt-6-sol"]["supportsImages"] is True
    assert rows["vendor/unknown"]["contextLength"] == 0

    (request,) = sent
    assert request["url"].startswith("https://api.trustedrouter.com/v1/models?")
    assert "Authorization" not in (request.get("headers") or {})


def test_model_list_needs_a_configured_key(monkeypatch):
    monkeypatch.setattr(config, "TRUSTEDROUTER_API_KEY", None)
    response, sent = _model_list(monkeypatch, [])

    assert response.status_code == 503
    assert "TRUSTEDROUTER_API_KEY" in response.json()["detail"]
    assert sent == []


def test_a_conversation_keeps_the_router(monkeypatch):
    from ..api.routes.conversations import CreateConversationRequest

    assert CreateConversationRequest(router_type="trustedrouter").router_type == "trustedrouter"


def test_reload_reads_the_key_and_address(monkeypatch):
    monkeypatch.setattr("backend.config.load_dotenv", lambda **_kw: None)
    with monkeypatch.context() as env:
        env.setenv("ROUTER_TYPE", "trustedrouter")
        env.setenv("TRUSTEDROUTER_API_KEY", "new-key")
        env.setenv("TRUSTEDROUTER_API_URL", "http://127.0.0.1:9/v1/chat/completions")
        config.reload_config()
        loaded = (config.ROUTER_TYPE, config.TRUSTEDROUTER_API_KEY, config.TRUSTEDROUTER_API_URL)
    config.reload_config()

    assert loaded == ("trustedrouter", "new-key", "http://127.0.0.1:9/v1/chat/completions")
    assert config.TRUSTEDROUTER_API_URL == CHAT_URL


@pytest.mark.parametrize("key,required", [("", True), ("trustedrouter-key", False)])
def test_setup_status_follows_the_selected_routers_key(monkeypatch, key, required):
    from ..main import app

    monkeypatch.setattr(config, "ROUTER_TYPE", "trustedrouter")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setattr(config, "TRUSTEDROUTER_API_KEY", key)

    status = TestClient(app).get("/api/setup/status").json()

    assert status["setup_required"] is required
    assert status["has_api_key"] is not required
    assert status["message"] == ("TrustedRouter API key required" if required else "Configuration OK")
