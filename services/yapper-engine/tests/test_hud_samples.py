"""Opt-in test recordings: off by default, bounded, deletable, and replayable by the evaluation script."""

import importlib.util
import io
import json
import sys
import wave
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.hud import samples as samples_module  # noqa: E402
from clients.hud import ui  # noqa: E402
from clients.hud.samples import SampleStore  # noqa: E402


def wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * 1600)
    return buffer.getvalue()


@pytest.fixture
def evaluate():
    spec = importlib.util.spec_from_file_location("eval_recordings", REPO_ROOT / "scripts" / "eval_recordings.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_hud(tmp_path, enabled):
    hud = object.__new__(ui.YapperDesktopHUD)
    hud.samples = SampleStore(tmp_path)
    hud.save_recordings = enabled
    hud.current_model, hud.current_language, hud.current_cleanup = "base.en", "en", "local_llm"
    hud.current_vocabulary, hud.use_context = "", False
    hud._run_on_ui = MagicMock()
    hud.transcriber = MagicMock(last_details={"heard": "um hello", "cleaned_by": "rules"})
    hud.transcriber.transcribe.return_value = "Hello."
    return hud


def test_nothing_is_saved_unless_turned_on(tmp_path):
    make_hud(tmp_path, enabled=False)._process_pipeline(wav(), b"pcm")
    assert list(tmp_path.iterdir()) == []


def test_recording_is_saved_with_what_was_heard_and_typed(tmp_path):
    hud = make_hud(tmp_path, enabled=True)
    hud._process_pipeline(wav(), b"pcm")
    [file] = hud.samples.list()
    saved = json.loads(file.read_text(encoding="utf-8"))
    assert (saved["heard"], saved["typed"], saved["cleaned_by"]) == ("um hello", "Hello.", "rules")
    assert (tmp_path / saved["audio"]).read_bytes() == wav()
    hud.samples.set_correct_text(file, " Hello, Ana. ")
    assert json.loads(file.read_text(encoding="utf-8"))["correct_text"] == "Hello, Ana."


def test_limit_and_delete_only_touch_own_files(tmp_path, monkeypatch):
    monkeypatch.setattr(samples_module, "MAX_SAMPLES", 1)
    store = SampleStore(tmp_path)
    (tmp_path / "mine.txt").write_text("keep")
    assert store.save(wav(), {"typed": "a"}) is True
    assert store.save(wav(), {"typed": "b"}) is False
    assert store.delete_all() == 1
    assert [f.name for f in tmp_path.iterdir()] == ["mine.txt"]


def test_word_errors_ignore_case_punctuation_and_fillers(evaluate):
    assert evaluate.word_errors("I'm testing live.", "um, i\u2019m testing live") == 0
    assert evaluate.word_errors("I'm testing live with Qwen", "I'm tasting light with in coin") == 4
    assert evaluate.word_errors("", "two words") == 2


def test_report_scores_against_the_correction(evaluate, tmp_path, monkeypatch):
    store = SampleStore(tmp_path)
    store.save(wav(), {"typed": "Hello word.", "heard": "um hello word", "cleaned_by": "rules", "language": "en"})
    store.set_correct_text(store.list()[0], "Hello world.")
    monkeypatch.setattr(
        evaluate, "transcribe_all", lambda m, s: {x["audio"]: {"text": "hello world", "seconds": 0.1} for x in s})
    assert evaluate.main(["--folder", str(tmp_path), "--models", "base.en"]) == 0
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "| base.en | 0% | 1 of 1 |" in report
    assert "| as typed at the time | 50% | 0 of 1 |" in report


def test_history_entry_and_recording_share_their_time_and_are_deleted_together(tmp_path):
    hud = make_hud(tmp_path, enabled=True)
    finished = []
    hud._run_on_ui = lambda fn: fn()
    hud._on_transcription_finished = lambda *args: finished.append(args)
    hud._refresh_history_after_dictation = hud._refresh_history_view = MagicMock()
    hud._process_pipeline(wav(), b"pcm")
    [(text, _duration, created_at_ms)] = finished
    assert hud.samples.load(created_at_ms)["typed"] == text == "Hello."
    assert hud.samples.load(created_at_ms + 1) is None

    hud._expanded_history_ids = set()
    hud.history_store = MagicMock()
    hud._delete_history_entry(7, created_at_ms)
    hud.history_store.delete.assert_called_once_with(7)
    assert list(tmp_path.iterdir()) == []


def test_correction_keeps_the_original_and_cancel_changes_nothing(tmp_path):
    hud = make_hud(tmp_path, enabled=True)
    hud._refresh_history_view = MagicMock()
    hud.samples.save(wav(), {"typed": "tasting light"}, 1_700_000_000_123)
    hud._finish_correcting(1_700_000_000_123, None)
    assert hud.samples.load(1_700_000_000_123)["correct_text"] == ""
    hud._finish_correcting(1_700_000_000_123, " testing\nlive \n")
    saved = hud.samples.load(1_700_000_000_123)
    assert (saved["typed"], saved["correct_text"]) == ("tasting light", "testing live")
