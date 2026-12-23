"""Tests for the Desktop HUD compact mode: double-clicking the left edge grip leaves only the record orb."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.engine.shared_models import RECOMMENDED, Download, ModelMemory, Recommendation, SharedModels  # noqa: E402
from clients.hud.history import HistoryStore as HudHistoryStore  # noqa: E402


@pytest.fixture(scope="module")
def _shared_hud(tmp_path_factory):
    """One HUD per module: creating many Tk interpreters in a row is flaky on Windows."""
    import tkinter as tk

    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.destroy()
    except tk.TclError:
        pytest.skip("Tkinter display unavailable in headless environment")

    import clients.hud.ui as hud_ui

    db_file = tmp_path_factory.mktemp("hud") / "hud_compact.db"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(hud_ui, "HotkeyListener", lambda **kwargs: MagicMock())
        mp.setattr(hud_ui.YapperDesktopHUD, "_prewarm_model_pipeline", lambda self: None)
        # Not the user's own settings: they may ask for the real cleanup model.
        mp.setattr(hud_ui, "SETTINGS_FILE", db_file.with_name("settings.json"))
        mp.setattr(hud_ui, "HistoryStore", lambda: HudHistoryStore(db_path=db_file))
        instance = hud_ui.YapperDesktopHUD()
        instance.transcriber.prepare_cleanup = lambda: True
        instance.transcriber.cleanup_status = lambda mode: "Offline rules"
        instance.transcriber.shared_models = lambda: SharedModels("small:1b", ["big:3b", "small:1b"], ["research:3b"])
        instance.transcriber.shared_model_download = lambda name: Download(False, 0, "")
    instance.root.update()  # map the window so generated clicks are delivered
    try:
        yield instance
    finally:
        instance.history_store.close()
        instance.root.destroy()


@pytest.fixture
def hud(_shared_hud):
    _shared_hud.recorder = MagicMock(is_recording=False)
    yield _shared_hud
    _shared_hud.recorder.is_recording = False
    _shared_hud._stop_pending = False
    _shared_hud._reset_ui_idle()
    _shared_hud.close_history()
    _shared_hud.close_settings()
    _shared_hud.set_compact(False)
    _shared_hud._compact_toggled_at = None
    _shared_hud.root.update()


def _double_click_grip(hud, at_ms: int) -> None:
    for t in (at_ms, at_ms + 100):
        hud.edge_grip.event_generate("<ButtonPress-1>", x=4, y=20, time=t)
        hud.edge_grip.event_generate("<ButtonRelease-1>", x=4, y=20, time=t + 20)
    hud.root.update()


def test_double_click_left_edge_collapses_to_orb_and_restores(hud):
    from clients.hud.config import PILL_WIDTH

    original = hud.card.pack_slaves()
    assert hud.text_frame in original

    _double_click_grip(hud, at_ms=10_000)
    assert hud.is_compact is True
    assert hud.card.pack_slaves() == [hud.orb_btn]
    assert hud.root.winfo_width() < 100

    _double_click_grip(hud, at_ms=20_000)
    assert hud.is_compact is False
    assert hud.card.pack_slaves() == original
    assert hud.root.winfo_width() == PILL_WIDTH


def test_triple_click_on_left_edge_toggles_only_once(hud):
    for t in (10_000, 10_100, 10_200):
        hud.edge_grip.event_generate("<ButtonPress-1>", x=4, y=20, time=t)
        hud.edge_grip.event_generate("<ButtonRelease-1>", x=4, y=20, time=t + 20)
    hud.root.update()
    assert hud.is_compact is True


def test_compact_closes_drawers_and_opening_one_expands(hud):
    hud.open_history()
    hud.set_compact(True)
    assert hud.is_history_open is False

    hud.open_settings()
    assert hud.is_compact is False
    assert hud.is_settings_open is True


def test_recording_while_compact_keeps_pill_collapsed(hud):
    hud.set_compact(True)
    hud.start_recording()
    assert hud.card.pack_slaves() == [hud.orb_btn]

    hud.recorder.is_recording = True
    hud.set_compact(False)
    assert hud.cancel_btn in hud.card.pack_slaves()


def test_cleanup_controls_fit_settings_drawer(hud, monkeypatch):
    monkeypatch.setattr(hud, "_save_settings", MagicMock())
    hud.open_settings()
    hud.show_settings_tab("Cleanup")
    hud._on_cleanup_changed("Local (SyntheticBrain / Ollama)")
    hud.cleanup_status_label.config(text="SyntheticBrain: test-model")
    hud.root.update_idletasks()
    label = hud.cleanup_status_label
    assert label.winfo_ismapped()
    assert label.winfo_rooty() + label.winfo_height() <= hud.root.winfo_rooty() + hud.root.winfo_height()
    bottom = hud.root.winfo_rooty() + hud.root.winfo_height()
    for name, page in hud.settings_pages.items():
        hud.show_settings_tab(name)
        hud.root.update()
        assert [n for n, p in hud.settings_pages.items() if p.winfo_ismapped()] == [name]
        for widget in [*hud.settings_drawer.winfo_children(), *page.winfo_children()]:
            assert widget.winfo_ismapped(), (name, widget)
            assert widget.winfo_height() >= min(widget.winfo_reqheight(), 40), (name, widget)
            assert widget.winfo_rooty() + widget.winfo_height() <= bottom, (name, widget)
    assert hud.current_cleanup == "local_llm"
    hud._save_settings.assert_called_once()


def _wait_for(hud, condition):
    import time

    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        hud.root.update()
        time.sleep(0.02)
    assert condition()


def test_choosing_a_cleanup_model_switches_it_in_syntheticbrain(hud, monkeypatch):
    activated = []
    monkeypatch.setattr(hud.transcriber, "activate_shared_model", lambda m: activated.append(m) or m, raising=False)
    hud.open_settings()
    hud.show_settings_tab("Cleanup")
    _wait_for(hud, lambda: hud.shared_model_menu.cget("state") == "normal")
    menu = hud.shared_model_menu["menu"]
    assert hud.shared_model_var.get() == "small:1b"
    assert [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)] == ["big:3b", "small:1b"]
    assert "research:3b" in hud.brainito_label.cget("text")

    menu.invoke(0)
    _wait_for(hud, lambda: "now active" in hud.brainito_label.cget("text"))
    assert activated == ["big:3b"]
    assert hud.shared_model_var.get() == "big:3b"


def test_recommended_model_is_downloaded_then_offered_for_use(hud, monkeypatch):
    installed = ["small:1b"]
    steps = iter([Download(True, 40, ""), Download(False, 100, "")])

    def progress(name):
        state = next(steps)
        if not state.active:
            installed.append(name)
        return state

    started = []
    monkeypatch.setattr(hud.transcriber, "shared_models", lambda: SharedModels("small:1b", list(installed), []))
    monkeypatch.setattr(
        hud.transcriber, "download_shared_model", lambda n: started.append(n) or Download(True, 0, ""), raising=False)
    monkeypatch.setattr(hud.transcriber, "activate_shared_model", lambda m: m, raising=False)
    monkeypatch.setattr(hud.root, "after", lambda ms, fn=None, *a, _after=hud.root.after: _after(min(ms, 20), fn, *a))
    hud.open_settings()
    hud.show_settings_tab("Cleanup")
    _wait_for(hud, lambda: hud.recommended_btn.cget("text") == "Download")
    _wait_for(hud, lambda: hud._gui_queue.empty())

    monkeypatch.setattr(hud.transcriber, "shared_model_download", progress)
    hud._on_recommended_clicked()
    _wait_for(hud, lambda: hud.recommended_btn.cget("text") == "Use it")
    assert started == [RECOMMENDED.name]
    hud._on_recommended_clicked()
    _wait_for(hud, lambda: hud.recommended_btn.cget("text") == "In use")
    assert hud.shared_model_var.get() == RECOMMENDED.name


def test_other_compatible_models_can_be_chosen_and_are_marked_untested(hud, monkeypatch):
    other = Recommendation("phi4-mini", "2.5 GB", "Should run well.", tested=False)
    models = SharedModels("small:1b", ["small:1b", "phi4-mini"], [], (RECOMMENDED, other))
    activated = []
    monkeypatch.setattr(hud.transcriber, "shared_models", lambda: models)
    monkeypatch.setattr(hud.transcriber, "activate_shared_model", lambda m: activated.append(m) or m, raising=False)
    hud.open_settings()
    hud.show_settings_tab("Cleanup")
    menu = hud.suggestion_menu["menu"]
    _wait_for(hud, lambda: menu.index("end") == 1)
    assert menu.entrycget(1, "label") == "phi4-mini (2.5 GB) - untested"
    menu.invoke(1)
    assert hud.recommended_btn.cget("text") == "Use it"
    hud.root.update()
    assert hud.recommended_btn.winfo_width() >= hud.recommended_btn.winfo_reqwidth()
    assert "Should run well" in hud.suggestion_note.cget("text")
    hud._on_recommended_clicked()
    _wait_for(hud, lambda: hud.recommended_btn.cget("text") == "In use")
    assert activated == ["phi4-mini"]
    menu.invoke(0)
    assert hud.recommended_btn.cget("text") == "Download"


def test_cleanup_tab_shows_total_memory_of_the_choice(hud, monkeypatch):
    import clients.hud.ui as hud_ui

    memory = {"small:1b": ModelMemory(1.4, 1.3), RECOMMENDED.name: ModelMemory(1.2, 1.1)}
    models = SharedModels("small:1b", ["small:1b"], [], (RECOMMENDED,), memory)
    monkeypatch.setattr(hud_ui, "own_memory_mb", lambda: 512.0)
    monkeypatch.setattr(hud, "_save_settings", MagicMock())
    monkeypatch.setattr(hud.transcriber, "shared_models", lambda: models)
    hud.open_settings()
    hud.show_settings_tab("Cleanup")
    _wait_for(hud, lambda: hud._last_shared_models is models)
    hud._on_cleanup_changed("Local (SyntheticBrain / Ollama)")
    assert "about 1.9 GB RAM + 1.3 GB graphics memory" in hud.memory_label.cget("text")
    assert "about 1.2 GB RAM + 1.1 GB graphics memory" in hud.suggestion_note.cget("text")
    hud._on_cleanup_changed("Offline rules")
    assert hud.memory_label.cget("text") == "Memory: 0.5 GB RAM. No AI model is loaded."


def test_own_memory_is_readable():
    from clients.hud.hardware import own_memory_mb

    assert 10 < own_memory_mb() < 20_000


def test_title_shows_whether_the_cleanup_model_is_loaded(hud, monkeypatch):
    import threading

    loaded = threading.Event()
    monkeypatch.setattr(hud, "_save_settings", MagicMock())
    monkeypatch.setattr(hud, "is_model_ready", True)
    monkeypatch.setattr(hud.transcriber, "prepare_cleanup", lambda: loaded.wait(5))
    hud.ai_state = ""
    hud._on_cleanup_changed("Local (SyntheticBrain / Ollama)")
    assert "AI loading 0 s" in hud.title_label.cget("text")
    hud.start_recording()  # recording is never blocked by the loading model
    hud.recorder.start.assert_called_once()
    assert hud.title_label.cget("text") == "Listening..."
    hud._reset_ui_idle()
    loaded.set()
    _wait_for(hud, lambda: "AI ready" in hud.title_label.cget("text"))
    hud._ai_fell_asleep(hud._ai_ready_generation)
    assert "AI asleep" in hud.title_label.cget("text")
    hud._on_cleanup_changed("Offline rules")
    assert hud.title_label.cget("text") == "Yapper"


def test_says_when_the_rules_replaced_a_model_that_was_not_ready(hud, monkeypatch):
    monkeypatch.setattr(hud, "current_cleanup", "local_llm")
    monkeypatch.setattr(hud.transcriber, "last_details", {"cleaned_by": "rules, because small:1b was too slow"})
    hud._on_transcription_finished("")
    assert hud.status_label.cget("text") == "Offline rules used: AI not ready"
    hud._clear_idle_notice()
    hud._reset_ui_idle()
    assert "to record" in hud.status_label.cget("text")


def test_history_card_with_a_recording_can_be_played_and_corrected(hud, monkeypatch, tmp_path):
    import clients.hud.ui as hud_ui
    from clients.hud.samples import SampleStore

    monkeypatch.setattr(hud, "samples", SampleStore(tmp_path))
    monkeypatch.setattr(hud_ui, "play", lambda path: 60.0)
    monkeypatch.setattr(hud_ui, "stop_playing", lambda: None)
    entry = hud.history_store.add("I am tasting light", created_at_ms=4_000_000_000_000)
    hud.history_store.add("No recording here", created_at_ms=3_999_999_999_000)
    hud.samples.save(b"wav", {"typed": entry.text, "heard": "i am tasting light"}, entry.created_at_ms)

    def texts(widget):
        found = [widget.cget("text")] if "text" in widget.keys() else []
        return found + [t for child in widget.winfo_children() for t in texts(child)]

    def find(widget, kind):
        return [w for c in widget.winfo_children() for w in ([c] if c.winfo_class() == kind else find(c, kind))]

    def card(index=0):
        return hud.history_list_frame.winfo_children()[index]

    hud.open_history()
    hud.root.update()
    row = [w.cget("text") for w in sorted(find(card(), "Label"), key=lambda w: w.winfo_rootx()) if w.winfo_ismapped()]
    assert [t for t in row if t in ("Play", "More", "Correct", "Copy")] == ["Play", "More", "Correct", "Copy"]
    assert not {"Play", "Correct"} & set(texts(card(1)))

    hud._toggle_playing(entry.created_at_ms)
    assert "Stop" in texts(card())
    hud._toggle_playing(entry.created_at_ms)

    hud._start_correcting(entry.created_at_ms)
    [editor] = find(card(), "Text")
    editor.delete("1.0", "end")
    editor.insert("1.0", "I am testing live")
    hud._refresh_history_after_dictation()  # a new dictation must not throw the correction away
    assert editor.winfo_exists()
    hud._finish_correcting(entry.created_at_ms, editor.get("1.0", "end"))
    hud._toggle_history_entry_expand(entry.id)
    shown = " ".join(texts(card()))
    assert "I am testing live" in shown and "Typed: I am tasting light" in shown and "Heard: i am" in shown


def test_history_says_how_to_get_play_and_correct(hud, monkeypatch):
    monkeypatch.setattr(hud, "save_recordings", False)
    hud.open_history()
    hud.root.update()
    assert hud.recordings_hint.winfo_ismapped()
    hud._open_tests_tab()
    hud.root.update()
    assert not hud.is_history_open and hud.settings_pages["Tests"].winfo_ismapped()
    monkeypatch.setattr(hud, "save_recordings", True)
    hud.open_history()
    hud.root.update()
    assert not hud.recordings_hint.winfo_ismapped()


def test_stop_keeps_listening_until_the_last_word_has_arrived(hud, monkeypatch):
    monkeypatch.setattr(hud, "_process_pipeline", lambda *args: None)
    hud.recorder = MagicMock(is_recording=True)
    hud.recorder.tail_ms.return_value = 150
    hud.recorder.stop.return_value = (b"wav", b"pcm")
    hud.stop_recording()
    hud.stop_recording()  # an impatient second press changes nothing
    hud.root.update()
    hud.recorder.stop.assert_not_called()
    assert hud.title_label.cget("text") == "Finishing..."
    _wait_for(hud, lambda: hud._is_inking)
    hud.recorder.stop.assert_called_once()


def test_cancel_during_the_tail_discards_the_recording(hud):
    hud.recorder = MagicMock(is_recording=True)
    hud.recorder.tail_ms.return_value = 0
    hud.recorder.cancel.side_effect = lambda: setattr(hud.recorder, "is_recording", False)
    hud.stop_recording()
    hud.cancel_recording()
    hud._finish_recording()
    hud.recorder.stop.assert_not_called()


def test_tail_covers_the_microphone_delay_and_one_block():
    from types import SimpleNamespace

    from clients.hud.audio import AudioRecorder

    recorder = AudioRecorder()
    recorder._stream = SimpleNamespace(latency=0.18)
    assert 180 + 64 < recorder.tail_ms() < 450
    recorder._stream = SimpleNamespace(latency=5.0)
    assert recorder.tail_ms() == 800


def test_ink_stroke_is_written_left_to_right_below_the_orb():
    from clients.hud.config import INK_STROKE_STEPS, ORB_INK_HEIGHT, ORB_SIZE
    from clients.hud.ui import ink_stroke_points

    assert len(ink_stroke_points(0)) == 2  # only the pen nib, at the left
    full = ink_stroke_points(INK_STROKE_STEPS)
    assert ink_stroke_points(INK_STROKE_STEPS + 5) == full
    xs, ys = full[0::2], full[1::2]
    assert len(xs) == INK_STROKE_STEPS + 1
    assert xs == sorted(xs) and 0 < xs[0] and xs[-1] < ORB_SIZE
    assert all(ORB_SIZE < y < ORB_INK_HEIGHT for y in ys)  # below the circle, inside the canvas


def test_compact_shows_writing_animation_while_transcribing(hud, monkeypatch):
    from clients.hud.config import ORB_INK_HEIGHT, ORB_SIZE

    monkeypatch.setattr(hud, "_process_pipeline", lambda *args: None)
    hud.recorder.is_recording = True
    hud.recorder.stop.return_value = (b"wav", b"pcm")

    def ink_items():
        return hud.orb_btn.find_withtag("ink")

    hud.recorder.tail_ms.return_value = 0
    hud.set_compact(True)
    hud.stop_recording()
    _wait_for(hud, lambda: hud._is_inking)
    assert int(hud.orb_btn.cget("height")) == ORB_INK_HEIGHT
    assert ink_items()

    # Full pill already says "Flow Inking...": no stroke there, and it comes back when collapsed again
    hud.set_compact(False)
    assert not ink_items()
    assert int(hud.orb_btn.cget("height")) == ORB_SIZE
    hud.set_compact(True)
    assert ink_items()

    hud._reset_ui_idle()
    hud.root.update()
    assert hud._is_inking is False
    assert hud._ink_after_id is None
    assert not ink_items()
    assert int(hud.orb_btn.cget("height")) == ORB_SIZE
    assert int(hud.card.cget("pady")) == 8
