"""Transcription client routing audio to either Yapper Engine HTTP server or local faster-whisper."""

import asyncio
import logging
import os
import sys
import threading
from typing import Any, Optional

from .config import (
    ENGINE_HTTP_CONNECT_TIMEOUT,
    ENGINE_HTTP_TIMEOUT,
    ENGINE_HTTP_URL,
    FALLBACK_HTTP_URL,
)

logger = logging.getLogger("yapper.hud.transcriber")


class TranscriptionClient:
    """Manages audio transcription dispatching across HTTP and local in-process engines."""

    def __init__(
        self,
        engine_url: str = ENGINE_HTTP_URL,
        http_timeout: float = ENGINE_HTTP_TIMEOUT,
    ) -> None:
        self.engine_url = engine_url
        self.http_timeout = http_timeout
        self._loop_lock = threading.Lock()
        self._local_loop: Optional[asyncio.AbstractEventLoop] = None
        self._local_thread: Optional[threading.Thread] = None
        self._local_formatter: Any = None

    def _ensure_local_loop(self) -> asyncio.AbstractEventLoop:
        """Start a persistent daemon event loop so local formatter warm-up tasks survive across utterances."""
        with self._loop_lock:
            if self._local_loop is not None and not self._local_loop.is_closed():
                return self._local_loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(target=_run, name="yapper-hud-local-loop", daemon=True)
            thread.start()
            ready.wait()
            self._local_loop = loop
            self._local_thread = thread
            return loop

    def close(self) -> None:
        """Stop the background local event loop if started."""
        with self._loop_lock:
            loop = self._local_loop
            thread = self._local_thread
            self._local_loop = None
            self._local_thread = None
            self._local_formatter = None
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
            loop.close()

    def check_health(self) -> bool:
        """Check if external Yapper Engine HTTP backend is live."""
        import requests
        for base in [self.engine_url, FALLBACK_HTTP_URL]:
            try:
                res = requests.get(f"{base}/health", timeout=1.2)
                if res.status_code == 200:
                    return True
            except Exception:
                pass
        return False

    def transcribe(
        self,
        wav_bytes: bytes,
        pcm_bytes: bytes,
        language: str = "en",
        model: str = "tiny.en",
    ) -> str:
        """Route transcription to HTTP engine if available, or fall back to in-process model."""
        # 1. First priority: HTTP API
        http_result = self._transcribe_via_http(wav_bytes, language, model)
        if http_result is not None:
            return http_result

        # 2. Second priority: In-process faster-whisper engine
        return self._transcribe_via_local_engine(pcm_bytes, language, model)

    def _transcribe_via_http(self, wav_bytes: bytes, language: str, model: str) -> Optional[str]:
        import requests
        for endpoint in [f"{self.engine_url}/api/transcribe", f"{FALLBACK_HTTP_URL}/api/transcribe"]:
            try:
                res = requests.post(
                    endpoint,
                    params={"language": language, "model": model, "save_history": "false"},
                    files={"file": ("speech.wav", wav_bytes, "audio/wav")},
                    data={"language": language, "model": model},
                    timeout=(ENGINE_HTTP_CONNECT_TIMEOUT, self.http_timeout),
                )
                if res.status_code == 200:
                    text = res.json().get("text", "")
                    if text:
                        return text
            except Exception:
                pass
        return None

    def _transcribe_via_local_engine(self, pcm_bytes: bytes, language: str, model_id: str) -> str:
        try:
            engine_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "services", "yapper-engine"))
            if engine_path not in sys.path:
                sys.path.insert(0, engine_path)

            from src.engine.formatter import FlowFormatter
            from src.engine.transcription import get_transcriber

            if self._local_formatter is None:
                self._local_formatter = FlowFormatter()
            formatter = self._local_formatter

            async def run_direct():
                transcriber = get_transcriber(model_size=model_id)
                raw = await transcriber.transcribe(pcm_bytes, language=language)
                return await formatter.format_transcript(raw)

            loop = self._ensure_local_loop()
            future = asyncio.run_coroutine_threadsafe(run_direct(), loop)
            text = future.result()
            return text or ""
        except Exception as exc:
            logger.warning("Local faster-whisper fallback transcription error: %s", exc)
            return ""
