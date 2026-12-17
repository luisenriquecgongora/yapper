"""Tests for transcript post-processing: rule cleanup, POSTPROCESS_MODE and the LLM output guard."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config import settings
from src.engine.formatter import FlowFormatter, _accept_llm_output, _apply_self_correction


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
