"""Local wake-word gate. Audio before activation never reaches transcription."""

import importlib.util
from pathlib import Path
from typing import Any

import numpy as np

from ..config import settings


def missing_setup() -> list[str]:
    """What still has to be installed or configured before the wake word can run; empty when ready."""
    missing = []
    if importlib.util.find_spec("openwakeword") is None:
        missing.append("the packages in requirements-voice.txt")
    for name in ("WAKEWORD_MODEL_PATH", "WAKEWORD_MELSPEC_PATH", "WAKEWORD_EMBEDDING_PATH"):
        path = getattr(settings, name)
        if not path or not Path(path).is_file():
            missing.append(name)
    return missing


class WakeUtterance:
    """Decides when speech after a wake word is over.

    The end of the wake phrase itself is speech, so a pause right after it must not end the
    utterance: silence only counts once ``MIN_SPEECH_BYTES`` were spoken. If nobody speaks within
    ``START_TIMEOUT_BYTES`` the gate goes back to sleep and the audio is dropped.
    """

    MIN_SPEECH_BYTES = 32000 * 300 // 1000
    START_TIMEOUT_BYTES = 32000 * 5

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.total = 0
        self.spoken = 0

    def add(self, size: int, is_speech: bool) -> None:
        self.total += size
        if is_speech:
            self.spoken += size

    @property
    def has_command(self) -> bool:
        return self.spoken >= self.MIN_SPEECH_BYTES

    @property
    def abandoned(self) -> bool:
        return not self.has_command and self.total >= self.START_TIMEOUT_BYTES


class WakeWordGate:
    FRAME_BYTES = 1280 * 2  # OpenWakeWord consumes 80 ms at 16 kHz.

    def __init__(self, detector: Any = None, threshold: float | None = None) -> None:
        self.threshold = settings.WAKEWORD_THRESHOLD if threshold is None else threshold
        if not 0 < self.threshold <= 1:
            raise ValueError("Wake-word threshold must be between zero and one")
        if detector is None:
            paths = [settings.WAKEWORD_MODEL_PATH, settings.WAKEWORD_MELSPEC_PATH, settings.WAKEWORD_EMBEDDING_PATH]
            if not all(path and Path(path).is_file() for path in paths):
                raise ValueError("Configure the three local WAKEWORD model paths before enabling hands-free mode")
            from openwakeword.model import Model

            detector = Model(
                wakeword_models=[paths[0]], inference_framework="onnx",
                melspec_model_path=paths[1], embedding_model_path=paths[2],
            )
        self.detector = detector
        self.active = False
        self._pending = bytearray()

    def feed(self, pcm: bytes) -> bytes:
        if self.active:
            return pcm
        self._pending.extend(pcm)
        while len(self._pending) >= self.FRAME_BYTES:
            frame = bytes(self._pending[:self.FRAME_BYTES])
            del self._pending[:self.FRAME_BYTES]
            scores = self.detector.predict(np.frombuffer(frame, dtype="<i2"))
            if any(np.isfinite(score) and score >= self.threshold for score in scores.values()):
                self.active = True
                speech = frame + bytes(self._pending)
                self._pending.clear()
                return speech
        return b""

    def reset(self) -> None:
        self.active = False
        self._pending.clear()
        self.detector.reset()
