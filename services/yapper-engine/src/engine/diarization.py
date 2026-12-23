"""Anonymous utterance-level speaker clustering; state is private to one session."""

from pathlib import Path
from typing import Any

import numpy as np

from ..config import settings


class OnlineDiarizer:
    def __init__(self, extractor: Any = None, threshold: float | None = None, max_speakers: int | None = None) -> None:
        self.threshold = settings.DIARIZATION_THRESHOLD if threshold is None else threshold
        self.max_speakers = settings.DIARIZATION_MAX_SPEAKERS if max_speakers is None else max_speakers
        if not 0 < self.threshold <= 1 or not 1 <= self.max_speakers <= 32:
            raise ValueError("Invalid speaker clustering limits")
        if extractor is None:
            if not settings.DIARIZATION_MODEL_PATH or not Path(settings.DIARIZATION_MODEL_PATH).is_file():
                raise ValueError("Configure a local DIARIZATION_MODEL_PATH before requesting speaker labels")
            import sherpa_onnx

            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=settings.DIARIZATION_MODEL_PATH, num_threads=1, provider="cpu", debug=False,
            )
            if not config.validate():
                raise ValueError("Invalid speaker embedding model configuration")
            extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        self.extractor = extractor
        self._centroids: list[np.ndarray] = []
        self._counts: list[int] = []

    def identify(self, pcm: bytes) -> str | None:
        # Very short speech cannot reliably establish a voice identity.
        if len(pcm) < 32000 or len(pcm) % 2:
            return None
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        stream = self.extractor.create_stream()
        stream.accept_waveform(sample_rate=16000, waveform=audio)
        stream.input_finished()
        if not self.extractor.is_ready(stream):
            return None
        return self.assign(np.asarray(self.extractor.compute(stream), dtype=np.float32))

    def assign(self, embedding: np.ndarray) -> str | None:
        vector = np.asarray(embedding, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vector))
        if not vector.size or not np.isfinite(vector).all() or not np.isfinite(norm) or norm < 1e-8:
            return None
        vector = vector / norm
        if self._centroids and vector.shape != self._centroids[0].shape:
            return None
        similarities = [float(np.dot(vector, centroid)) for centroid in self._centroids]
        if similarities and max(similarities) >= self.threshold:
            index = int(np.argmax(similarities))
            weight = min(self._counts[index], 100)
            updated = self._centroids[index] * weight + vector
            self._centroids[index] = updated / np.linalg.norm(updated)
            self._counts[index] += 1
        elif len(self._centroids) < self.max_speakers:
            index = len(self._centroids)
            self._centroids.append(vector)
            self._counts.append(1)
        else:
            return None
        return f"SPEAKER_{index + 1:02d}"

    def reset(self) -> None:
        self._centroids.clear()
        self._counts.clear()
