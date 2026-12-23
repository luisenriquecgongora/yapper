"""Yapper should stay light: one speech model in memory, and no memory reserved for unused threads."""

import os
import subprocess
import sys
from pathlib import Path

from src.config import settings
from src.engine import transcription

ROOT = Path(__file__).resolve().parents[3]


def test_switching_models_keeps_only_the_new_one(monkeypatch):
    monkeypatch.setattr(transcription, "_TRANSCRIBER_CACHE", {})
    transcription.get_transcriber("local", "tiny.en")
    cloud = transcription.get_transcriber("groq")
    new = transcription.get_transcriber("local", "base.en")
    transcription.release_other_local_models(keep="base.en")
    assert transcription._TRANSCRIBER_CACHE == {"local:base.en": new, "groq:default": cloud}


def test_naming_the_default_model_does_not_load_it_twice(monkeypatch):
    monkeypatch.setattr(transcription, "_TRANSCRIBER_CACHE", {})
    assert transcription.get_transcriber("local") is transcription.get_transcriber(
        "local", settings.LOCAL_WHISPER_MODEL)


def test_hud_limits_the_math_library_before_numpy_loads():
    code = (
        "import sys, os; sys.meta_path.insert(0, type('Stop', (), {'find_spec': staticmethod(lambda name, *a:"
        " (print(os.environ.get('OPENBLAS_NUM_THREADS')), os._exit(0)) if name == 'numpy' else None)}));"
        " import clients.desktop_hud"
    )
    env = {k: v for k, v in os.environ.items() if k != "OPENBLAS_NUM_THREADS"}
    result = subprocess.run([sys.executable, "-u", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert result.stdout.strip() == "1", result.stderr[-500:]
