"""Tests for the Desktop HUD taskbar presence and minimize button."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.hud import window as hud_window  # noqa: E402
from clients.hud.history import HistoryStore as HudHistoryStore  # noqa: E402


def test_taskbar_exstyle_swaps_toolwindow_for_appwindow():
    """A tool window becomes an app window; unrelated style bits are kept."""
    other_bits = 0x00000008  # WS_EX_TOPMOST
    style = hud_window.taskbar_exstyle(hud_window.WS_EX_TOOLWINDOW | other_bits)
    assert style & hud_window.WS_EX_APPWINDOW
    assert not style & hud_window.WS_EX_TOOLWINDOW
    assert style & other_bits


def test_minimize_drops_and_restores_override_redirect():
    """Minimizing makes the window a normal one and turns it borderless again once shown."""
    root = MagicMock()
    root.bind.return_value = "bind-id"
    root.state.return_value = "normal"
    on_restore = MagicMock()

    hud_window.minimize_window(root, on_restore=on_restore)

    root.overrideredirect.assert_called_once_with(False)
    root.iconify.assert_called_once()
    on_map = root.bind.call_args.args[1]

    on_map(MagicMock(widget=object()))  # a child widget mapping is ignored
    root.unbind.assert_not_called()

    on_map(MagicMock(widget=root))
    root.unbind.assert_called_once_with("<Map>", "bind-id")
    delay, make_borderless = root.after.call_args.args
    assert delay > 0
    make_borderless()
    root.overrideredirect.assert_called_with(True)
    on_restore.assert_called_once()


def test_show_in_taskbar_is_noop_off_windows(monkeypatch):
    monkeypatch.setattr(hud_window, "IS_WINDOWS", False)
    assert hud_window.show_in_taskbar(MagicMock()) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 taskbar styles only exist on Windows")
def test_hud_window_has_taskbar_button_and_minimizes(tmp_path: Path, monkeypatch):
    """The live HUD gets a taskbar style, and its minimize button iconifies and restores it."""
    import time
    import tkinter as tk

    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.destroy()
    except tk.TclError:
        pytest.skip("Tkinter display unavailable in headless environment")

    import clients.hud.ui as hud_ui

    monkeypatch.setattr(hud_ui, "HotkeyListener", lambda **kwargs: MagicMock())
    monkeypatch.setattr(hud_ui.YapperDesktopHUD, "_prewarm_model_pipeline", lambda self: None)
    monkeypatch.setattr(hud_ui, "HistoryStore", lambda: HudHistoryStore(db_path=tmp_path / "h.db"))

    hud = hud_ui.YapperDesktopHUD()
    try:
        # The HUD applies the taskbar style at startup, then re-shows itself.
        user32 = hud_window._user32()
        hwnd = hud_window._frame_hwnd(hud.root)

        def _exstyle() -> int:
            return user32.GetWindowLongW(hwnd, hud_window.GWL_EXSTYLE)

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not (
            _exstyle() & hud_window.WS_EX_APPWINDOW and user32.IsWindowVisible(hwnd)
        ):
            hud.root.update()
            time.sleep(0.02)
        assert hud.root.state() == "normal"

        exstyle = _exstyle()
        assert exstyle & hud_window.WS_EX_APPWINDOW
        assert not exstyle & hud_window.WS_EX_TOOLWINDOW

        assert hud.minimize_btn.winfo_manager() == "pack"
        hud.minimize_btn.event_generate("<Button-1>")
        hud.root.update()
        assert hud.root.state() == "iconic"
        assert not hud.root.overrideredirect()

        # Restoring (as a taskbar click does) brings back the borderless pill with its taskbar style.
        hud.root.deiconify()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not hud.root.overrideredirect():
            hud.root.update()
            time.sleep(0.02)
        hud.root.update()
        assert hud.root.overrideredirect()
        restored = user32.GetWindowLongW(hud_window._frame_hwnd(hud.root), hud_window.GWL_EXSTYLE)
        assert restored & hud_window.WS_EX_APPWINDOW
        assert not restored & hud_window.WS_EX_TOOLWINDOW
    finally:
        hud.history_store.close()
        hud.root.destroy()
