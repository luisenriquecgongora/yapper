"""Unit tests for Desktop HUD embedded SQLite HistoryStore and cross-process WAL sharing."""

from __future__ import annotations

import sys
from pathlib import Path

from src.storage.history_store import HistoryStore as EngineHistoryStore

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.hud.history import HistoryStore as HudHistoryStore, format_relative_time  # noqa: E402


def test_hud_history_store_pagination_and_search(tmp_path: Path):
    """Verify standalone Desktop HUD SQLite store pagination, FTS5 search, delete, and clear."""
    db_file = tmp_path / "hud_history.db"
    store = HudHistoryStore(db_path=db_file, max_items=20)
    try:
        for i in range(1, 9):
            store.add(
                text=f"Meeting summary item {i}",
                language="en",
                model="tiny.en",
                duration_ms=90 + i,
                created_at_ms=1_750_000_000_000 + i * 1000,
            )

        p1 = store.list_page(page=1, page_size=5)
        assert p1.total == 8
        assert p1.total_pages == 2
        assert len(p1.items) == 5
        assert p1.items[0].text == "Meeting summary item 8"
        assert p1.has_prev is False
        assert p1.has_next is True

        p2 = store.list_page(page=2, page_size=5)
        assert len(p2.items) == 3
        assert p2.items[-1].text == "Meeting summary item 1"
        assert p2.has_prev is True
        assert p2.has_next is False

        search = store.list_page(page=1, page_size=5, query="item 4")
        assert search.total == 1
        assert search.items[0].text == "Meeting summary item 4"

        assert store.delete(search.items[0].id) is True
        assert store.count() == 7
        assert store.clear() == 7
        assert store.count() == 0
    finally:
        store.close()


def test_hud_and_engine_share_same_wal_database(tmp_path: Path):
    """Verify HUD and Engine concurrently read/write the same SQLite WAL database seamlessly."""
    shared_db = tmp_path / "shared_history.db"
    hud_store = HudHistoryStore(db_path=shared_db)
    engine_store = EngineHistoryStore(db_path=shared_db)
    try:
        hud_store.add("Spoken from desktop HUD", language="en", model="tiny.en", created_at_ms=1000)
        engine_store.add("Spoken from web showcase", language="en", model="base.en", created_at_ms=2000)

        hud_page = hud_store.list_page(page=1, page_size=10)
        engine_page = engine_store.list_page(page=1, page_size=10)

        assert hud_page.total == 2
        assert engine_page.total == 2
        assert [i.text for i in hud_page.items] == [
            "Spoken from web showcase",
            "Spoken from desktop HUD",
        ]
        assert [i.text for i in engine_page.items] == [
            "Spoken from web showcase",
            "Spoken from desktop HUD",
        ]
    finally:
        hud_store.close()
        engine_store.close()


def test_hud_history_secure_flush_and_cutoff(tmp_path: Path):
    """Verify HUD HistoryStore enables secure_delete, supports cutoff flush, and full VACUUM flush."""
    import time

    db_file = tmp_path / "hud_flush.db"
    store = HudHistoryStore(db_path=db_file)
    try:
        assert int(store._conn.execute("PRAGMA secure_delete;").fetchone()[0]) == 1

        now_ms = int(time.time() * 1000)
        store.add("Ancient utterance", created_at_ms=now_ms - 15 * 86400 * 1000)
        store.add("Fresh utterance", created_at_ms=now_ms - 60 * 1000)

        removed_old = store.flush(older_than_days=7)
        assert removed_old == 1
        assert store.count() == 1

        removed_all = store.flush()
        assert removed_all == 1
        assert store.count() == 0
    finally:
        store.close()


def test_format_relative_time():
    """Verify human-friendly relative timestamp formatting."""
    now = 1_750_000_000_000
    assert format_relative_time(now - 10_000, now_ms=now) == "Just now"
    assert format_relative_time(now - 5 * 60_000, now_ms=now) == "5m ago"
    assert format_relative_time(now - 3 * 3_600_000, now_ms=now) == "3h ago"
    assert format_relative_time(now - 30 * 3_600_000, now_ms=now) == "Yesterday"


def test_hud_ui_and_release_builder_wire_history_and_icon():
    """Verify dictation history and pixel mouth icon remain wired together across HUD, Showcase, and builds."""
    ui_source = (REPO_ROOT / "clients" / "hud" / "ui.py").read_text(encoding="utf-8")
    assert "HISTORY_SEARCH_PLACEHOLDER" in ui_source
    assert "self.history_canvas" in ui_source
    assert "self.root.focus_force()" in ui_source
    assert "_toggle_history_entry_expand" in ui_source
    assert "_apply_window_icon" in ui_source

    win_builder = (REPO_ROOT / "scripts" / "build_windows_release.py").read_text(encoding="utf-8")
    assert '"sqlite3"' in win_builder
    assert '"--icon"' in win_builder
    assert '"--add-data"' in win_builder

    showcase_app = (REPO_ROOT / "apps" / "showcase" / "src" / "App.tsx").read_text(encoding="utf-8")
    assert "HistoryDrawer" in showcase_app
    assert "/favicon.svg" in showcase_app


def test_hud_history_drawer_search_preview_and_scroll(tmp_path: Path, monkeypatch):
    """Verify HUD history drawer search placeholder, FTS5 filtering, and full-text preview toggle."""
    import tkinter as tk
    from unittest.mock import MagicMock

    import pytest

    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.destroy()
    except tk.TclError:
        pytest.skip("Tkinter display unavailable in headless environment")

    db_file = tmp_path / "hud_ui_history.db"
    import clients.hud.ui as hud_ui

    monkeypatch.setattr(hud_ui, "HotkeyListener", lambda **kwargs: MagicMock())
    monkeypatch.setattr(hud_ui.YapperDesktopHUD, "_prewarm_model_pipeline", lambda self: None)
    monkeypatch.setattr(hud_ui, "HistoryStore", lambda: HudHistoryStore(db_path=db_file))

    hud = hud_ui.YapperDesktopHUD()
    try:
        hud.root.withdraw()
        long_text = (
            "This is a deliberately long dictated sentence about rendering the full message "
            "preview inside the Yapper desktop history drawer so users can search and read everything."
        )
        long_entry = hud.history_store.add(long_text, language="en", model="tiny.en", created_at_ms=2000)
        hud.history_store.add("Short calibration note", language="en", model="tiny.en", created_at_ms=1000)

        hud.open_history()
        hud.root.update_idletasks()

        # Placeholder is shown initially without filtering results
        assert hud._history_search_placeholder_active is True
        assert hud.history_search_var.get() == hud_ui.HISTORY_SEARCH_PLACEHOLDER
        assert hud._get_history_search_query() == ""
        assert hud._history_total == 2
        assert hud.history_canvas.winfo_exists()

        # Long message renders truncated initially and expands inline on toggle
        first_card = hud.history_list_frame.winfo_children()[0]
        first_label = first_card.winfo_children()[0]
        assert first_label.cget("text").endswith("...")

        hud._toggle_history_entry_expand(long_entry.id)
        expanded_card = hud.history_list_frame.winfo_children()[0]
        expanded_label = expanded_card.winfo_children()[0]
        assert expanded_label.cget("text") == long_text

        # Search click clears placeholder and filters via FTS5
        hud._on_history_search_click()
        assert hud._history_search_placeholder_active is False
        hud.history_search_var.set("calibration")
        hud._apply_history_search()
        assert hud._history_total == 1
        assert hud.history_list_frame.winfo_children()[0].winfo_children()[0].cget("text") == "Short calibration note"

        hud._clear_history_search()
        assert hud._history_total == 2
    finally:
        hud.history_store.close()
        hud.root.destroy()
