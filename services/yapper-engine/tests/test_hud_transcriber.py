"""Tests for Desktop HUD TranscriptionClient HTTP timeout and persistent local formatter loop."""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.hud.config import ENGINE_HTTP_CONNECT_TIMEOUT, ENGINE_HTTP_TIMEOUT  # noqa: E402
from clients.hud.transcriber import TranscriptionClient  # noqa: E402
from src.config import settings  # noqa: E402
import src.engine.formatter as formatter_mod  # noqa: E402
import src.engine.transcription as transcription_mod  # noqa: E402


def test_http_transcribe_uses_connect_and_postprocess_safe_read_timeout(monkeypatch):
    """HUD HTTP read timeout must leave headroom above POSTPROCESS_LLM_TIMEOUT while connecting fast."""
    import requests

    assert ENGINE_HTTP_TIMEOUT > settings.POSTPROCESS_LLM_TIMEOUT
    captured = []

    def fake_post(url, **kwargs):
        captured.append((url, kwargs["timeout"]))
        if "8000" in url:
            raise requests.ConnectionError("primary down")
        return SimpleNamespace(status_code=200, json=lambda: {"text": "Hello world."})

    monkeypatch.setattr(requests, "post", fake_post)
    client = TranscriptionClient(engine_url="http://localhost:8000")
    assert client._transcribe_via_http(b"wav", "en", "tiny.en") == "Hello world."
    assert len(captured) == 2
    assert captured[0][1] == (ENGINE_HTTP_CONNECT_TIMEOUT, ENGINE_HTTP_TIMEOUT)
    assert captured[1][1] == (ENGINE_HTTP_CONNECT_TIMEOUT, ENGINE_HTTP_TIMEOUT)


def test_local_engine_reuses_formatter_and_keeps_warmup_loop_alive(monkeypatch):
    """Local fallback reuses one FlowFormatter and lets background warm-up tasks finish after return."""
    created_formatters = []
    warmup_done = threading.Event()

    class StubTranscriber:
        async def transcribe(self, pcm_bytes, language="en"):
            return "hello world"

    class StubFormatter:
        def __init__(self):
            created_formatters.append(self)

        async def format_transcript(self, raw):
            async def background_warmup():
                await asyncio.sleep(0.02)
                warmup_done.set()

            asyncio.get_running_loop().create_task(background_warmup())
            return raw.capitalize() + "."

    monkeypatch.setattr(transcription_mod, "get_transcriber", lambda model_size="tiny.en": StubTranscriber())
    monkeypatch.setattr(formatter_mod, "FlowFormatter", StubFormatter)

    client = TranscriptionClient()
    try:
        assert client._transcribe_via_local_engine(b"pcm", "en", "tiny.en") == "Hello world."
        assert client._transcribe_via_local_engine(b"pcm", "en", "tiny.en") == "Hello world."
        assert len(created_formatters) == 1
        assert warmup_done.wait(timeout=2.0), "Background warm-up task was cancelled when utterance returned"
    finally:
        client.close()
