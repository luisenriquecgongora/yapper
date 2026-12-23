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
        self._cleanup_formatters: dict[str, Any] = {}
        # How the last text came about, for test recordings: "heard" and "cleaned_by".
        self.last_details: dict[str, str] = {}
        self._context_text = ""
        self._context_key: tuple[str, str, str] | None = None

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
            self._cleanup_formatters.clear()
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
        postprocess: Optional[str] = None,
        vocabulary: str = "",
        use_context: bool = False,
    ) -> str:
        """Route transcription to HTTP engine if available, or fall back to in-process model."""
        # "Automatic" leaves the choice to whoever answers: the engine's POSTPROCESS_MODE, or the
        # cloud gateway on the fallback port, which has no cleanup modes.
        if postprocess == "auto":
            postprocess = None
        vocabulary = vocabulary[:512]
        key = (language, model, vocabulary)
        if not use_context or key != self._context_key:
            self.reset_context()
        self._context_key = key
        context = self._context_text if use_context else ""
        self.last_details = {}
        # 1. First priority: HTTP API
        http_result = self._transcribe_via_http(wav_bytes, language, model, postprocess, vocabulary, context)
        if http_result is not None:
            result = http_result
        else:
            # 2. Second priority: In-process faster-whisper engine
            result = self._transcribe_via_local_engine(pcm_bytes, language, model, postprocess, vocabulary, context)
        if use_context and result:
            self._context_text = " ".join((context + " " + result).split()[-128:])[-1024:]
        return result

    def reset_context(self) -> None:
        self._context_text = ""
        self._context_key = None

    def _transcribe_via_http(
        self, wav_bytes: bytes, language: str, model: str, postprocess: Optional[str] = None,
        vocabulary: str = "", context: str = "",
    ) -> Optional[str]:
        import requests
        params = {"language": language, "model": model, "save_history": "false"}
        if postprocess is not None:
            params["postprocess"] = postprocess
        for endpoint in [f"{self.engine_url}/api/transcribe", f"{FALLBACK_HTTP_URL}/api/transcribe"]:
            try:
                if postprocess is not None:
                    health = requests.get(
                        endpoint.removesuffix("/api/transcribe") + "/health",
                        timeout=ENGINE_HTTP_CONNECT_TIMEOUT,
                    )
                    if health.status_code != 200 or postprocess not in health.json().get("cleanup_modes", []):
                        continue
                res = requests.post(
                    endpoint,
                    params=params,
                    files={"file": ("speech.wav", wav_bytes, "audio/wav")},
                    data={"language": language, "model": model, "vocabulary": vocabulary, "context": context},
                    timeout=(ENGINE_HTTP_CONNECT_TIMEOUT, self.http_timeout),
                )
                if res.status_code == 200:
                    text = res.json().get("text", "")
                    if isinstance(text, str):
                        self.last_details = {"heard": str(res.json().get("raw") or ""), "cleaned_by": "engine server"}
                        return text
            except Exception:
                pass
        return None

    def cleanup_status(self, mode: str) -> str:
        """Probe the engine first, then the local fallback, from a HUD worker thread."""
        import requests

        params = {} if mode == "auto" else {"mode": mode}
        for base in [self.engine_url, FALLBACK_HTTP_URL]:
            try:
                response = requests.get(
                    f"{base}/api/cleanup-status", params=params,
                    timeout=(ENGINE_HTTP_CONNECT_TIMEOUT, 12.0),
                )
                if response.status_code == 200:
                    return str(response.json()["label"])
                if mode == "auto" and response.status_code == 404:
                    return "Automatic: decided by the connected server"
                # Match transcription routing: skip engines without cleanup support.
                if response.status_code != 404:
                    return "Cleanup status unavailable"
            except (requests.RequestException, ValueError, KeyError):
                pass
        engine_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "services", "yapper-engine"))
        if engine_path not in sys.path:
            sys.path.insert(0, engine_path)
        from src.engine.cleanup import cleanup_status

        future = asyncio.run_coroutine_threadsafe(
            cleanup_status(None if mode == "auto" else mode), self._ensure_local_loop(),
        )
        try:
            return str(future.result(timeout=12.0)["label"])
        except Exception:
            future.cancel()
            return "Cleanup status unavailable"

    def _run_on_loop(self, coroutine: Any, timeout: float) -> Any:
        future = asyncio.run_coroutine_threadsafe(coroutine, self._ensure_local_loop())
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def shared_models(self) -> Any:
        """Cleanup models installed in SyntheticBrain; call from a worker thread. Raises SharedModelsError."""
        from src.engine.shared_models import list_shared_models

        return self._run_on_loop(list_shared_models(), timeout=75.0)

    def activate_shared_model(self, model: str) -> str:
        """Switch SyntheticBrain's active model; call from a worker thread. Raises SharedModelsError."""
        from src.engine.shared_models import activate_shared_model

        return self._run_on_loop(activate_shared_model(model), timeout=45.0)

    def download_shared_model(self, model: str) -> Any:
        """Start a download in SyntheticBrain; call from a worker thread. Raises SharedModelsError."""
        from src.engine.shared_models import download_shared_model

        return self._run_on_loop(download_shared_model(model), timeout=45.0)

    def shared_model_download(self, model: str) -> Any:
        """Progress of a download in SyntheticBrain; call from a worker thread. Raises SharedModelsError."""
        from src.engine.shared_models import download_progress

        return self._run_on_loop(download_progress(model), timeout=45.0)

    def prepare_cleanup(self) -> bool:
        """Load the local cleanup model; call from a worker thread. True when it is ready to use."""
        from src.engine.formatter import FlowFormatter

        formatter = self._cleanup_formatters.setdefault("local_llm", FlowFormatter(mode="local_llm"))
        return self._run_on_loop(formatter.prepare(), timeout=150.0)

    def release_models(self) -> None:
        """On closing: free the cleanup model unless another app uses it. Never raises or takes long."""
        try:
            from src.engine.shared_models import release_if_unused

            released = self._run_on_loop(release_if_unused(), timeout=5.0)
            if released:
                logger.info("Freed cleanup model %s", released)
        except Exception as exc:
            logger.info("Cleanup model left loaded: %s", type(exc).__name__)

    def _transcribe_via_local_engine(
        self, pcm_bytes: bytes, language: str, model_id: str, postprocess: Optional[str] = None,
        vocabulary: str = "", context: str = "",
    ) -> str:
        try:
            engine_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "services", "yapper-engine"))
            if engine_path not in sys.path:
                sys.path.insert(0, engine_path)

            from src.engine.formatter import FlowFormatter
            from src.engine.transcription import get_transcriber
            from src.engine.context import build_prompt

            async def run_direct():
                if postprocess is None:
                    if self._local_formatter is None:
                        self._local_formatter = FlowFormatter()
                    formatter = self._local_formatter
                else:
                    if postprocess not in self._cleanup_formatters:
                        self._cleanup_formatters[postprocess] = FlowFormatter(mode=postprocess)
                    formatter = self._cleanup_formatters[postprocess]
                transcriber = get_transcriber(model_size=model_id)
                prompt = build_prompt(vocabulary, context)
                raw = await transcriber.transcribe(
                    pcm_bytes, language=language, **({"prompt": prompt} if prompt else {}),
                )
                text = await formatter.format_transcript(raw, **({"vocabulary": vocabulary} if vocabulary else {}))
                self.last_details = {"heard": raw, "cleaned_by": getattr(formatter, "last_method", "")}
                return text

            loop = self._ensure_local_loop()
            future = asyncio.run_coroutine_threadsafe(run_direct(), loop)
            text = future.result()
            return text or ""
        except Exception as exc:
            logger.warning("Local faster-whisper fallback transcription error: %s", exc)
            return ""
