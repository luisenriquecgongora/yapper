"""Opt-in microphone listener with bounded buffers and local wake-word gating."""

import io
import logging
import queue
import sys
import threading
import wave
from pathlib import Path
from typing import Any, Callable

import sounddevice as sd

logger = logging.getLogger("yapper.hud.handsfree")


class UtteranceCollector:
    def __init__(self, gate: Any, vad: Any, utterance: Any, silence_ms: int = 600, max_seconds: float = 30) -> None:
        self.gate = gate
        self.vad = vad
        self.utterance = utterance
        self.silence_bytes = silence_ms * 32
        self.max_bytes = int(max_seconds * 32000)
        self.reset()

    def reset(self) -> None:
        self.buffer = bytearray()
        self.silent = 0
        self.utterance.reset()
        self.gate.reset()
        self.vad.reset_state()

    def feed(self, chunk: bytes) -> bytes | None:
        accepted = self.gate.feed(chunk)
        if not accepted:
            return None
        self.buffer.extend(accepted)
        is_speech = self.vad.is_speech(accepted)
        self.utterance.add(len(accepted), is_speech)
        self.silent = 0 if is_speech else self.silent + len(accepted)
        if self.utterance.abandoned:
            self.reset()
            return None
        ended = self.utterance.has_command and self.silent >= self.silence_bytes
        if ended or len(self.buffer) >= self.max_bytes:
            result = bytes(self.buffer[:self.max_bytes]) if self.utterance.has_command else None
            self.reset()
            return result
        return None


def wav_from_pcm(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(16000)
        writer.writeframes(pcm)
    return buffer.getvalue()


class HandsFreeListener:
    def __init__(self, on_utterance: Callable[[bytes, bytes], None], on_state: Callable[[str], None]) -> None:
        self.on_utterance = on_utterance
        self.on_state = on_state
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._overflow = threading.Event()
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=32)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="yapper-wake-word", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)
        self._drain()

    def _drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def resume(self) -> None:
        self._drain()
        self._paused.clear()

    def _callback(self, indata, frames, time_info, status) -> None:
        if self._stop.is_set() or self._paused.is_set():
            return
        try:
            self._queue.put_nowait(indata.tobytes())
        except queue.Full:
            self._overflow.set()

    def _run(self) -> None:
        try:
            engine_path = str(Path(__file__).resolve().parents[2] / "services" / "yapper-engine")
            if engine_path not in sys.path:
                sys.path.insert(0, engine_path)
            from src.engine.wakeword import WakeUtterance, WakeWordGate
            from src.engine.vad import SileroVAD
            from src.config import settings

            gate = WakeWordGate()
            collector = UtteranceCollector(
                gate, SileroVAD(model_path=settings.SILERO_MODEL_PATH or None, threshold=settings.VAD_THRESHOLD),
                WakeUtterance(),
                silence_ms=settings.VAD_SILENCE_DURATION_MS, max_seconds=settings.MAX_BUFFER_SECONDS,
            )
            if self._stop.is_set():
                return
            with sd.InputStream(samplerate=16000, channels=1, dtype="int16", blocksize=1280, callback=self._callback):
                self.on_state("Waiting for wake word")
                while not self._stop.is_set():
                    if self._overflow.is_set():
                        collector.reset()
                        self._drain()
                        self._overflow.clear()
                    try:
                        chunk = self._queue.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if self._paused.is_set():
                        continue
                    was_active = gate.active
                    pcm = collector.feed(chunk)
                    if gate.active and not was_active:
                        self.on_state("Hands-free: listening")
                    if pcm:
                        self._paused.set()
                        self.on_utterance(wav_from_pcm(pcm), pcm)
                    elif was_active and not gate.active:
                        self.on_state("Waiting for wake word")
        except Exception as exc:
            logger.warning("Hands-free listener stopped: %s", exc)
            self.on_state("Hands-free unavailable: check microphone and local model setup")
        finally:
            self._stop.set()
            self._drain()
