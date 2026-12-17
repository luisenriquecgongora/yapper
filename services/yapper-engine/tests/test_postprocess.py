"""Tests for transcript post-processing: rule cleanup, POSTPROCESS_MODE and the LLM output guard."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config import settings
from src.engine import local_llm
from src.engine.formatter import FlowFormatter, _accept_llm_output, _apply_self_correction
from src.engine.local_llm import choose_shared_model


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("book table four actually table five please", "book table five please"),
        ("meet at 7, actually 8 PM", "8 PM"),
        ("I actually like it", "I actually like it"),
        ("no correction here", "no correction here"),
    ],
)
def test_self_correction_keeps_uncorrected_words(raw, expected):
    assert _apply_self_correction(raw) == expected


@pytest.mark.asyncio
async def test_rules_cleanup_keeps_words_before_actually():
    cleaned = await FlowFormatter(api_key=None).format_transcript("I actually like it")
    assert cleaned == "I actually like it."


# --- POSTPROCESS_MODE and the local LLM -------------------------------------------------------

def _formatter_with_reply(reply: str, mode: str = "local_llm") -> tuple[FlowFormatter, AsyncMock]:
    """A formatter whose LLM client is a stub returning ``reply``."""
    formatter = FlowFormatter(mode=mode)
    create = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])
    )
    formatter._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    formatter._resolved_model = "stub-model"
    return formatter, create


def test_default_mode_is_auto():
    assert settings.POSTPROCESS_MODE == "auto"
    assert FlowFormatter()._mode == "auto"


@pytest.mark.asyncio
async def test_off_mode_returns_raw_text_untouched():
    formatter = FlowFormatter(mode="off")
    assert await formatter.format_transcript("  um so i actually like it  ") == "um so i actually like it"
    assert formatter._get_client() is None


@pytest.mark.asyncio
async def test_rules_mode_never_builds_an_llm_client(monkeypatch):
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk_test")
    monkeypatch.setattr(settings, "INFERENCE_BACKEND", "groq")
    formatter = FlowFormatter(mode="rules")
    assert formatter._get_client() is None
    assert await formatter.format_transcript("uh hello world") == "Hello world."


def test_local_llm_mode_targets_local_server_with_short_timeout(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_URL", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_MODEL", "qwen2.5:1.5b")
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_TIMEOUT", 3.0)
    formatter = FlowFormatter(mode="local_llm")
    client = formatter._get_client()
    assert str(client.base_url).startswith("http://localhost:11434/v1")
    assert client.timeout == 3.0
    assert client.max_retries == 0
    assert formatter._resolved_model == "qwen2.5:1.5b"


@pytest.mark.asyncio
async def test_local_llm_cleanup_is_used_and_transcript_is_fenced():
    formatter, create = _formatter_with_reply("So I think we should ship it on Friday.")
    cleaned = await formatter.format_transcript("um so i think we should uh ship it on friday")
    assert cleaned == "So I think we should ship it on Friday."
    user_message = create.call_args.kwargs["messages"][1]["content"]
    assert user_message == "<transcript>um so i think we should uh ship it on friday</transcript>"


@pytest.mark.asyncio
async def test_local_llm_answer_is_rejected_for_rules():
    formatter, _ = _formatter_with_reply("I don't have access to the current time, sorry.")
    assert await formatter.format_transcript("what time is it") == "What time is it."


@pytest.mark.asyncio
async def test_local_llm_echoed_tags_are_stripped():
    formatter, _ = _formatter_with_reply("<transcript>Hello world.</transcript>")
    assert await formatter.format_transcript("hello world") == "Hello world."


@pytest.mark.asyncio
async def test_local_llm_unreachable_falls_back_to_rules():
    formatter, create = _formatter_with_reply("unused")
    create.side_effect = ConnectionError("connection refused")
    assert await formatter.format_transcript("uh hello world") == "Hello world."


@pytest.mark.parametrize(
    "raw, cleaned, accepted",
    [
        ("um book table four actually table five", "Book table five.", True),
        ("hello world", "Hello, world.", True),
        ("hello world", "", False),
        ("what time is it", "I don't have access to the current time.", False),
        ("write a poem", "Roses are red, violets are blue, sugar is sweet and so are you.", False),
    ],
)
def test_guard(raw, cleaned, accepted):
    assert _accept_llm_output(raw, cleaned) is accepted


# --- Sharing a model another app already loaded ------------------------------------------------

CODER_3B = {"name": "qwen2.5-coder:3b", "size": 1_929_912_626, "details": {"family": "qwen2"}}
CODER_7B = {"name": "qwen2.5-coder:7b", "size": 4_683_087_561, "details": {"family": "qwen2"}}
LLAMA_3B = {"name": "llama3.2:3b", "size": 2_019_393_189, "details": {"family": "llama"}}
EMBED = {"name": "nomic-embed-text:latest", "size": 274_302_450, "details": {"family": "nomic-bert"}}


@pytest.mark.parametrize(
    "configured, loaded, installed, expected",
    [
        # Another app (e.g. Emiliano) has a model in memory: reuse it, no second model.
        ("qwen2.5:1.5b", [CODER_3B], [], "qwen2.5-coder:3b"),
        # The configured model is among the loaded ones: keep it.
        ("llama3.2:3b", [CODER_3B, LLAMA_3B], [], "llama3.2:3b"),
        # Several loaded: the smallest chat model; embedding models never.
        ("qwen2.5:1.5b", [CODER_7B, EMBED, CODER_3B], [], "qwen2.5-coder:3b"),
        # Nothing loaded: the configured model if downloaded, else the smallest downloaded.
        ("llama3.2:3b", [], [CODER_7B, LLAMA_3B, CODER_3B], "llama3.2:3b"),
        ("qwen2.5:1.5b", [], [CODER_7B, LLAMA_3B, CODER_3B], "qwen2.5-coder:3b"),
        # Not Ollama, or the model drive is unplugged: the configured name.
        ("qwen2.5:1.5b", [], [], "qwen2.5:1.5b"),
    ],
)
def test_choose_shared_model(configured, loaded, installed, expected):
    assert choose_shared_model(configured, loaded, installed) == expected


@pytest.mark.asyncio
async def test_local_llm_request_uses_model_already_in_memory(monkeypatch):
    paths = []

    async def fake_models(native_base_url, path, timeout):
        paths.append((native_base_url, path))
        return [CODER_3B] if path == "/api/ps" else [LLAMA_3B]

    monkeypatch.setattr(local_llm, "_ollama_models", fake_models)
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_COMMERCIAL_ONLY", False)
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_URL", "http://localhost:11434/v1")
    formatter, create = _formatter_with_reply("Hello world.")
    await formatter.format_transcript("hello world")
    assert create.call_args.kwargs["model"] == "qwen2.5-coder:3b"
    assert paths == [("http://localhost:11434", "/api/ps")]


@pytest.mark.asyncio
async def test_sharing_can_be_switched_off(monkeypatch):
    async def fail(*_args, **_kwargs):
        raise AssertionError("Ollama should not be asked when sharing is off")

    monkeypatch.setattr(local_llm, "_ollama_models", fail)
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_COMMERCIAL_ONLY", False)
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_SHARE_LOADED", False)
    formatter, create = _formatter_with_reply("Hello world.")
    await formatter.format_transcript("hello world")
    assert create.call_args.kwargs["model"] == "stub-model"
