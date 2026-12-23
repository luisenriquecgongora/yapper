"""Opt-in test recordings: the audio of a dictation next to what was heard and typed.

Off unless the user turns it on in Settings > Tests. Everything stays in one folder on this computer.
``scripts/eval_recordings.py`` replays the recordings to judge speech and cleanup models.
"""

import json
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import SETTINGS_DIR

SAMPLES_DIR = SETTINGS_DIR / "test-recordings"
# About 160 MB of ten-second recordings: days of use, but a forgotten checkbox must not fill the disk.
MAX_SAMPLES = 500


class SampleStore:
    def __init__(self, folder: Path = SAMPLES_DIR) -> None:
        self.folder = folder

    def list(self) -> List[Path]:
        """The description files, oldest first."""
        return sorted(self.folder.glob("rec-*.json"))

    def path_for(self, created_at_ms: int) -> Path:
        """The description file of the dictation made at that moment; history entries carry the same time."""
        moment = time.strftime("%Y%m%d-%H%M%S", time.localtime(created_at_ms // 1000))
        return self.folder / f"rec-{moment}-{created_at_ms % 1000:03d}.json"

    def load(self, created_at_ms: int) -> Optional[Dict[str, Any]]:
        """What was saved for a history entry, or None if it has no recording."""
        try:
            return json.loads(self.path_for(created_at_ms).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save(self, wav_bytes: bytes, details: Dict[str, Any], created_at_ms: Optional[int] = None) -> bool:
        """Store one dictation; False when the limit is reached."""
        if len(self.list()) >= MAX_SAMPLES:
            return False
        self.folder.mkdir(parents=True, exist_ok=True)
        name = self.path_for(created_at_ms or time.time_ns() // 1_000_000).stem
        (self.folder / f"{name}.wav").write_bytes(wav_bytes)
        self._write(self.folder / f"{name}.json", {"audio": f"{name}.wav", **details, "correct_text": ""})
        return True

    def set_correct_text(self, sample: Path, text: str) -> None:
        self._write(sample, {**json.loads(sample.read_text(encoding="utf-8")), "correct_text": text.strip()})

    def delete(self, created_at_ms: int) -> None:
        sample = self.path_for(created_at_ms)
        sample.with_suffix(".wav").unlink(missing_ok=True)
        sample.unlink(missing_ok=True)

    def delete_all(self) -> int:
        """Delete the files this class wrote, and nothing else in the folder."""
        samples = self.list()
        for sample in samples:
            sample.with_suffix(".wav").unlink(missing_ok=True)
            sample.unlink(missing_ok=True)
        return len(samples)

    @staticmethod
    def _write(path: Path, details: Dict[str, Any]) -> None:
        path.write_text(json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")


def play(wav_path: Path) -> float:
    """Start playing a recording and return its length in seconds; any earlier playback stops."""
    import numpy as np
    import sounddevice as sd

    with wave.open(str(wav_path), "rb") as audio:
        rate, frames = audio.getframerate(), audio.readframes(audio.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16)
    sd.play(samples, rate)
    return len(samples) / rate


def stop_playing() -> None:
    import sounddevice as sd

    sd.stop()
