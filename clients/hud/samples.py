"""Opt-in test recordings: the audio of a dictation next to what was heard and typed.

Off unless the user turns it on in Settings > Tests. Everything stays in one folder on this computer.
``scripts/eval_recordings.py`` replays the recordings to judge speech and cleanup models.
"""

import json
import time
from pathlib import Path
from typing import Any, Dict, List

from .config import SETTINGS_DIR

SAMPLES_DIR = SETTINGS_DIR / "test-recordings"
# About 30 MB of ten-second recordings. A forgotten checkbox must not fill the disk.
MAX_SAMPLES = 100


class SampleStore:
    def __init__(self, folder: Path = SAMPLES_DIR) -> None:
        self.folder = folder

    def list(self) -> List[Path]:
        """The description files, oldest first."""
        return sorted(self.folder.glob("rec-*.json"))

    def save(self, wav_bytes: bytes, details: Dict[str, Any]) -> bool:
        """Store one dictation; False when the limit is reached."""
        if len(self.list()) >= MAX_SAMPLES:
            return False
        self.folder.mkdir(parents=True, exist_ok=True)
        name = time.strftime("rec-%Y%m%d-%H%M%S") + f"-{time.time_ns() // 1_000_000 % 1000:03d}"
        (self.folder / f"{name}.wav").write_bytes(wav_bytes)
        self._write(self.folder / f"{name}.json", {"audio": f"{name}.wav", **details, "correct_text": ""})
        return True

    def set_correct_text(self, sample: Path, text: str) -> None:
        self._write(sample, {**json.loads(sample.read_text(encoding="utf-8")), "correct_text": text.strip()})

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
