"""Tests for transcript post-processing: rule cleanup, POSTPROCESS_MODE and the LLM output guard."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config import settings
from src.engine import local_llm
from src.engine.formatter import FlowFormatter, _accept_llm_output, _apply_self_correction, _finish_sentence
from src.engine.local_llm import LocalLLMTarget, choose_shared_model, license_allows_commercial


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


@pytest.mark.parametrize(
    "text, expected",
    [
        ("what time is the meeting tomorrow", "What time is the meeting tomorrow?"),
        ("can you send me the report", "Can you send me the report?"),
        ("we are shipping at 8 PM", "We are shipping at 8 PM."),
        ("Done!", "Done!"),
        ("", ""),
    ],
)
def test_finish_sentence(text, expected):
    assert _finish_sentence(text) == expected


@pytest.mark.asyncio
async def test_unfinished_llm_sentence_is_finished():
    formatter, _ = _formatter_with_reply("we are shipping at 8 PM")
    assert await formatter.format_transcript("we gonna ship at eight pm") == "We are shipping at 8 PM."


@pytest.mark.asyncio
async def test_rules_cleanup_keeps_words_before_actually():
    cleaned = await FlowFormatter(api_key=None).format_transcript("I actually like it")
    assert cleaned == "I actually like it."


# --- POSTPROCESS_MODE and the local LLM -------------------------------------------------------

QWEN_RESEARCH = "Qwen RESEARCH LICENSE AGREEMENT ... use the Materials for Non-Commercial purposes only"
APACHE = "Apache License Version 2.0, January 2004"


@pytest.fixture(autouse=True)
def no_local_servers(monkeypatch, tmp_path):
    """No test reaches a real Ollama or Brainito; tests that need one stub it themselves."""

    async def no_models(*_args, **_kwargs):
        return []

    async def no_license(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(local_llm, "_ollama_models", no_models)
    async def not_running(*_args, **_kwargs):
        return False

    monkeypatch.setattr(local_llm, "_model_license", no_license)
    monkeypatch.setattr(local_llm, "_brainito_running", not_running)
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "")
    monkeypatch.setattr(settings, "BRAINITO_TOKEN_FILE", str(tmp_path / "missing_token"))
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_PROVIDER", "auto")
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_MODEL", "qwen2.5:1.5b")
    local_llm._license_cache.clear()
    local_llm._brainito_cache.clear()


def _formatter_with_reply(reply: str, mode: str = "local_llm") -> tuple[FlowFormatter, AsyncMock]:
    """A formatter whose LLM client is a stub returning ``reply``."""
    formatter = FlowFormatter(mode=mode)
    create = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])
    )
    stub = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    formatter._local_client = lambda target: stub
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


@pytest.mark.asyncio
async def test_local_llm_without_brainito_targets_ollama_with_short_timeout(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_URL", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_TIMEOUT", 3.0)
    target = await local_llm.resolve_local_target()
    assert target == LocalLLMTarget("ollama", "http://localhost:11434/v1", "local", "qwen2.5:1.5b")
    client = FlowFormatter(mode="local_llm")._local_client(target)
    assert str(client.base_url).startswith("http://localhost:11434/v1")
    assert client.timeout == 3.0
    assert client.max_retries == 0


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
    assert await formatter.format_transcript("what time is it") == "What time is it?"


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
        # Seen live with llama3.2:3b: half the words reused, but an invented answer.
        ("what time is the meeting tomorrow", "the meeting is scheduled for 2 PM tomorrow", False),
        ("what time is the meeting tomorrow", "What time is the meeting tomorrow?", True),
        ("i seen it yesterday", "I saw it yesterday.", True),
        ("we gonna ship at eight pm", "We are going to ship at 8 PM.", True),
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
        return [CODER_7B] if path == "/api/ps" else [LLAMA_3B]

    monkeypatch.setattr(local_llm, "_ollama_models", fake_models)
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_URL", "http://localhost:11434/v1")
    formatter, create = _formatter_with_reply("Hello world.")
    await formatter.format_transcript("hello world")
    assert create.call_args.kwargs["model"] == "qwen2.5-coder:7b"
    assert paths == [("http://localhost:11434", "/api/ps")]


@pytest.mark.asyncio
async def test_sharing_can_be_switched_off(monkeypatch):
    async def fail(*_args, **_kwargs):
        raise AssertionError("Ollama should not be asked when sharing is off")

    monkeypatch.setattr(local_llm, "_ollama_models", fail)
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_SHARE_LOADED", False)
    formatter, create = _formatter_with_reply("Hello world.")
    await formatter.format_transcript("hello world")
    assert create.call_args.kwargs["model"] == "qwen2.5:1.5b"


# --- Licenses ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, allowed",
    [
        (QWEN_RESEARCH, False),
        ("Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0)", False),
        (APACHE, True),
        ("LLAMA 3.2 COMMUNITY LICENSE AGREEMENT", True),
        ("", True),
    ],
)
def test_license_allows_commercial(text, allowed):
    assert license_allows_commercial(text) is allowed


def _fake_licenses(monkeypatch, licenses):
    async def fake_license(native_url, model, timeout, headers=None):
        return licenses.get(model, "")

    monkeypatch.setattr(local_llm, "_model_license", fake_license)


@pytest.mark.asyncio
async def test_picker_skips_loaded_research_only_model(monkeypatch):
    async def fake_models(native_base_url, path, timeout):
        return [CODER_3B] if path == "/api/ps" else [CODER_3B, LLAMA_3B]

    monkeypatch.setattr(local_llm, "_ollama_models", fake_models)
    _fake_licenses(monkeypatch, {"qwen2.5-coder:3b": QWEN_RESEARCH, "llama3.2:3b": "LLAMA 3.2 COMMUNITY LICENSE"})
    assert await local_llm.pick_local_model("qwen2.5:1.5b") == "llama3.2:3b"


@pytest.mark.asyncio
async def test_research_only_configured_model_falls_back_to_rules(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_MODEL", "qwen2.5-coder:3b")
    _fake_licenses(monkeypatch, {"qwen2.5-coder:3b": QWEN_RESEARCH})
    formatter, create = _formatter_with_reply("Hello world.")
    assert await formatter.format_transcript("uh hello world") == "Hello world."
    create.assert_not_called()


@pytest.mark.asyncio
async def test_license_check_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_COMMERCIAL_ONLY", False)
    _fake_licenses(monkeypatch, {"qwen2.5-coder:3b": QWEN_RESEARCH})
    assert await local_llm.pick_local_model("qwen2.5-coder:3b") == "qwen2.5-coder:3b"


# --- Brainito, the shared model manager --------------------------------------------------------


def _fake_brainito(monkeypatch, model, calls=None, running=True):
    async def fake_active_model(base_url, token):
        if calls is not None:
            calls.append((base_url, token))
        return model

    async def fake_running(base_url):
        return running

    monkeypatch.setattr(local_llm, "_brainito_active_model", fake_active_model)
    monkeypatch.setattr(local_llm, "_brainito_running", fake_running)


def test_brainito_token_is_read_from_its_token_file(monkeypatch, tmp_path):
    token_file = tmp_path / "api_token"
    token_file.write_text("test-token\n", encoding="utf-8")
    monkeypatch.setattr(settings, "BRAINITO_TOKEN_FILE", str(token_file))
    assert local_llm.brainito_token() == "test-token"
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "explicit")
    assert local_llm.brainito_token() == "explicit"


@pytest.mark.asyncio
async def test_brainito_running_gets_the_request_with_its_active_model(monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "test-token")
    monkeypatch.setattr(settings, "BRAINITO_URL", "http://127.0.0.1:11436/")
    _fake_brainito(monkeypatch, "llama3.2:3b", calls)
    target = await local_llm.resolve_local_target()
    assert target == LocalLLMTarget("brainito", "http://127.0.0.1:11436/v1", "test-token", "llama3.2:3b")
    assert calls == [("http://127.0.0.1:11436", "test-token")]


@pytest.mark.asyncio
async def test_brainito_license_check_goes_through_its_gateway(monkeypatch):
    seen = []

    async def fake_license(native_url, model, timeout, headers=None):
        seen.append((native_url, model, headers))
        return QWEN_RESEARCH

    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "test-token")
    _fake_brainito(monkeypatch, "qwen2.5-coder:3b")
    monkeypatch.setattr(local_llm, "_model_license", fake_license)
    assert await local_llm.resolve_local_target() is None
    assert seen == [("http://127.0.0.1:11436/ollama", "qwen2.5-coder:3b", {"Authorization": "Bearer test-token"})]


@pytest.mark.asyncio
async def test_without_brainito_auto_falls_back_to_ollama(monkeypatch):
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "test-token")
    _fake_brainito(monkeypatch, None, running=False)
    target = await local_llm.resolve_local_target()
    assert target.provider == "ollama"


@pytest.mark.asyncio
async def test_running_brainito_is_never_bypassed(monkeypatch):
    """Brainito up but its status slow or the token missing: rules, not a second model via Ollama."""
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "test-token")
    _fake_brainito(monkeypatch, None, running=True)
    assert await local_llm.resolve_local_target() is None
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "")
    _fake_brainito(monkeypatch, "llama3.2:3b", running=True)
    assert await local_llm.resolve_local_target() is None


@pytest.mark.asyncio
async def test_timeout_falls_back_and_warms_the_model_up(monkeypatch):
    import asyncio

    formatter, create = _formatter_with_reply("unused")
    warm_up = AsyncMock()
    slow = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    slow.with_options = lambda **_kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=warm_up))
    )
    formatter._local_client = lambda target: slow
    create.side_effect = TimeoutError("Request timed out.")
    assert await formatter.format_transcript("uh hello world") == "Hello world."
    await asyncio.wait_for(formatter._warming, timeout=1)
    assert warm_up.call_args.kwargs["max_tokens"] == 1
    assert warm_up.call_args.kwargs["model"] == "qwen2.5:1.5b"


@pytest.mark.asyncio
async def test_brainito_only_provider_never_uses_ollama_directly(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_PROVIDER", "brainito")
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "test-token")
    _fake_brainito(monkeypatch, None)
    assert await local_llm.resolve_local_target() is None


@pytest.mark.asyncio
async def test_ollama_only_provider_never_asks_brainito(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "BRAINITO_TOKEN", "test-token")
    calls = []
    _fake_brainito(monkeypatch, "llama3.2:3b", calls)
    target = await local_llm.resolve_local_target()
    assert target.provider == "ollama" and calls == []
