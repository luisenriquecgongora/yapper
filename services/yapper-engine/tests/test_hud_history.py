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
