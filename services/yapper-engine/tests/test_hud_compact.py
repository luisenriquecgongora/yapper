"""Tests for the Desktop HUD compact mode: double-clicking the left edge grip leaves only the record orb."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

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
        mp.setattr(hud_ui, "HistoryStore", lambda: HudHistoryStore(db_path=db_file))
        instance = hud_ui.YapperDesktopHUD()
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
