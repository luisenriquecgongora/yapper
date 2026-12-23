"""SyntheticBrain owns the model list and the active model; Yapper only asks and requests a switch."""

import json
import time

import httpx
import pytest

from src.engine import local_llm, shared_models
from src.engine.shared_models import (
    SharedModelsError,
    activate_shared_model,
    download_progress,
    download_shared_model,
    list_shared_models,
    release_if_unused,
)


@pytest.fixture
def gateway(monkeypatch):
    state = {"active": "good:3b", "up": True, "requests": [], "runs": [], "events": [], "pulls": {}, "loaded": ["good:3b"]}

    def handle(request):
        if not state["up"]:
            raise httpx.ConnectError("refused")
        assert request.headers["authorization"] == "Bearer test-token"
        state["requests"].append(request.url.path)
        if request.url.path == "/api/models/activate":
            state["active"] = json.loads(request.content)["model"]
            return httpx.Response(200, json={"active": state["active"]})
        if request.url.path == "/api/models/pull/start":
            state["pulls"][json.loads(request.content)["name"]] = {"status": "starting", "percent": 0}
            return httpx.Response(200, json={"pulls": state["pulls"]})
        if request.url.path == "/api/models/pulls":
            return httpx.Response(200, json={"pulls": state["pulls"]})
        if request.url.path == "/api/history":
            return httpx.Response(200, json={"items": state["runs"]})
        if request.url.path == "/api/events/recent":
            return httpx.Response(200, json={"events": state["events"]})
        if request.url.path == "/ollama/api/ps":
            return httpx.Response(200, json={"models": [{"name": n} for n in state["loaded"]]})
        if request.url.path == "/api/models/unload":
            state["loaded"].remove(json.loads(request.content)["name"])
            return httpx.Response(200, json={})
        names = ["research:3b", "good:3b", "nomic-embed-text", "other:1b"]
        return httpx.Response(200, json={"active": state["active"], "installed": [{"name": n} for n in names]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        shared_models.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )

    async def allowed(url, model, headers=None):
        return not model.startswith("research")

    monkeypatch.setattr(local_llm, "model_allowed", allowed)
    monkeypatch.setattr(local_llm, "brainito_token", lambda: "test-token")
    return state


@pytest.mark.asyncio
async def test_lists_usable_chat_models_and_names_blocked_ones(gateway):
    models = await list_shared_models()
    assert (models.active, models.usable, models.blocked) == ("good:3b", ["good:3b", "other:1b"], ["research:3b"])


@pytest.mark.asyncio
async def test_choice_is_made_in_the_gateway_and_used_for_the_next_cleanup(gateway):
    local_llm._brainito_cache["http://127.0.0.1:11436"] = (1e12, "good:3b")
    assert await activate_shared_model("other:1b") == "other:1b"
    assert (await list_shared_models()).active == "other:1b"
    assert local_llm._brainito_cache == {}


@pytest.mark.asyncio
async def test_blocked_model_is_never_activated(gateway):
    with pytest.raises(SharedModelsError, match="commercially"):
        await activate_shared_model("research:3b")
    assert gateway["requests"] == []


@pytest.mark.asyncio
async def test_stopped_gateway_gives_a_readable_message(gateway):
    gateway["up"] = False
    with pytest.raises(SharedModelsError, match="not running"):
        await list_shared_models()


def run(origin, age=10, model="good:3b", request_id="r1"):
    return {"origin": origin, "created_at": time.time() - age, "resolved_model": model, "request_id": request_id}


def event(kind, age=5, **data):
    return {"type": kind, "ts": time.time() - age, "data": data}


@pytest.mark.asyncio
async def test_closing_frees_the_model_only_yapper_used(gateway):
    gateway["runs"] = [run("yapper"), run("emiliano", age=3000), run("emiliano", model="other:1b")]
    gateway["events"] = [
        event("model_activated", model="good:3b"),
        event("request_started", request_id="r1", origin="yapper", resolved_model="good:3b"),
        event("token_delta", request_id="r1", resolved_model="good:3b"),
    ]
    assert await release_if_unused() == "good:3b"
    assert gateway["loaded"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("runs, events", [
    ([], []),  # Yapper never used it
    ([run("yapper", age=5000)], []),
    ([run("yapper"), run("emiliano", age=60)], []),
    ([run("yapper")], [event("token_delta", request_id="other", resolved_model="good:3b")]),  # still answering
    ([run("yapper")], [event("model_loaded", model="good:3b")]),  # loaded by hand
])
async def test_closing_leaves_a_model_others_may_need(gateway, runs, events):
    gateway["runs"], gateway["events"] = runs, events
    assert await release_if_unused() == ""
    assert gateway["loaded"] == ["good:3b"]


def test_yapper_names_itself_to_the_gateway():
    from src.engine.formatter import FlowFormatter

    client = FlowFormatter(mode="local_llm")._local_client(
        local_llm.LocalLLMTarget("brainito", "http://127.0.0.1:1/v1", "t", "m"))
    assert client.default_headers["Referer"] == "yapper"


@pytest.mark.asyncio
async def test_download_runs_in_the_gateway_and_reports_progress_and_errors(gateway):
    assert (await download_progress("new:1b")).active is False
    assert (await download_shared_model("new:1b")).active is True
    gateway["pulls"]["new:1b"] = {"status": "downloading", "percent": 42}
    assert (await download_progress("new:1b")).percent == 42
    gateway["pulls"]["new:1b"] = {"status": "error", "error": "disk full"}
    state = await download_progress("new:1b")
    assert (state.active, state.error) == (False, "disk full")


def test_suggests_only_models_that_suit_cleanup_on_this_computer():
    def entry(name, **changes):
        return {"name": name, "size_gb": 2.0, "license": "MIT", "category": "fast", "fit": "fits_gpu",
                "thinking": False, **changes}

    data = {
        "catalog": [
            entry("good:3b", size_gb=2.5), entry("llama3.2:3b"), entry("qwen2.5:1.5b"),
            entry("big:12b", fit="slow"), entry("thinks:4b", thinking=True), entry("code:3b", category="code"),
            entry("paper:3b", license="Research License, non-commercial"),
        ],
        "installed": [
            {"name": "mine:1b", "size": 1.2e9, "fit": "fits_gpu"},
            {"name": "some-coder:3b", "size": 1.9e9, "fit": "fits_gpu"},
            {"name": "blocked:1b", "size": 1e9, "fit": "fits_gpu"},
            {"name": "nomic-embed-text", "size": 3e8, "fit": "fits_gpu"},
        ],
    }
    found = shared_models._suggest(data, blocked=["blocked:1b"])
    assert [(s.name, s.tested) for s in found] == [
        ("qwen2.5:1.5b", True), ("mine:1b", False), ("llama3.2:3b", True), ("good:3b", False),
    ]


def test_memory_is_read_from_loaded_models_and_estimated_for_others():
    def parts(weights, cache):
        return {"weights_gb": weights, "kv_cache_gb": cache, "headroom_gb": 0.85, "total_gb": weights + cache + 0.85}

    memory = shared_models._model_memory({
        "catalog": [{"name": "small:1b", "fit": "fits_gpu", "memory": parts(1.0, 0.25)}],
        "installed": [{"name": "big:7b", "fit": "slow", "memory": parts(4.5, 0.5)},
                      {"name": "loaded:3b", "fit": "fits_gpu", "memory": parts(2.0, 0.25)}],
        "loaded": [{"name": "loaded:3b", "size": 2.9e9, "vram_bytes": 2.5e9}],
    })
    assert memory["small:1b"] == shared_models.ModelMemory(1.25, 1.25)
    assert memory["big:7b"] == shared_models.ModelMemory(5.0, 0.0)
    assert memory["loaded:3b"] == shared_models.ModelMemory(2.9, 2.5)
    assert memory["qwen2.5:1.5b"] == shared_models.ModelMemory(1.4, 1.4)
