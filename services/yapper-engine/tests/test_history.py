"""Unit and API integration tests for SQLite dictation history storage and /api/history endpoints."""

from __future__ import annotations

import math
import struct
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.api.history import set_history_store
from src.engine.pipeline import PipelineResult
from src.storage.history_store import HistoryStore


def _make_pcm(duration_sec: float = 0.25, sample_rate: int = 16000) -> bytes:
    num_samples = int(duration_sec * sample_rate)
    samples = [int(16000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(num_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


@pytest.fixture()
def isolated_store(tmp_path: Path):
    store = HistoryStore(db_path=tmp_path / "history.db", max_items=100)
    set_history_store(store)
    yield store
    set_history_store(None)


def test_history_store_wal_and_pagination(tmp_path: Path):
    """Verify WAL mode, newest-first ordering, page/size pagination, and keyset cursor."""
    store = HistoryStore(db_path=tmp_path / "wal_test.db", max_items=50)
    try:
        mode = store._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        with pytest.raises(ValueError):
            store.add("   ")

        created_ids = []
        for idx in range(1, 13):
            item = store.add(
                text=f"Utterance number {idx}",
                raw_text=f"um utterance number {idx}",
                language="en",
                model="tiny.en",
                backend="local",
                duration_ms=100 + idx,
                created_at_ms=1_700_000_000_000 + idx * 1000,
            )
            created_ids.append(item.id)
            assert item.word_count == 3

        # Page 1 of 3 (page_size=5)
        p1 = store.list_page(page=1, page_size=5)
        assert p1.total == 12
        assert p1.total_pages == 3
        assert p1.page == 1
        assert p1.has_prev is False
        assert p1.has_next is True
        assert [i.text for i in p1.items] == [
            "Utterance number 12",
            "Utterance number 11",
            "Utterance number 10",
            "Utterance number 9",
            "Utterance number 8",
        ]
        assert p1.next_cursor == p1.items[-1].id

        # Page 2 via classic page number
        p2 = store.list_page(page=2, page_size=5)
        assert p2.has_prev is True
        assert p2.has_next is True
        assert [i.text for i in p2.items] == [
            "Utterance number 7",
            "Utterance number 6",
            "Utterance number 5",
            "Utterance number 4",
            "Utterance number 3",
        ]

        # Page 3 (final partial page)
        p3 = store.list_page(page=3, page_size=5)
        assert p3.has_prev is True
        assert p3.has_next is False
        assert p3.next_cursor is None
        assert [i.text for i in p3.items] == [
            "Utterance number 2",
            "Utterance number 1",
        ]

        # Out-of-bounds page clamps cleanly to last page
        p_overflow = store.list_page(page=99, page_size=5)
        assert p_overflow.page == 3
        assert len(p_overflow.items) == 2

        # Keyset cursor pagination matches page 2 exactly
        cursor_p2 = store.list_page(page_size=5, before_id=p1.next_cursor)
        assert [i.id for i in cursor_p2.items] == [i.id for i in p2.items]
        assert cursor_p2.has_next is True
    finally:
        store.close()


def test_history_store_fts_search_and_retention(tmp_path: Path):
    """Verify full-text prefix search, punctuation safety, and max_items retention cap."""
    store = HistoryStore(db_path=tmp_path / "search_test.db", max_items=4)
    try:
        store.add("Oldest entry to be pruned", created_at_ms=1000)
        store.add("Send quarterly budget deck to finance", created_at_ms=2000)
        store.add("Refactor the websocket latency test", created_at_ms=3000)
        store.add("Quarterly roadmap review at three", created_at_ms=4000)
        store.add("Book dinner reservation for Friday", created_at_ms=5000)

        # Retention cap pruned the oldest entry
        assert store.count() == 4

        # Prefix search finds both "quarterly" entries
        matches = store.list_page(page=1, page_size=10, query="quart")
        assert matches.total == 2
        assert all("quarterly" in item.text.lower() for item in matches.items)

        # Special punctuation characters do not break FTS5 query parser
        safe_res = store.list_page(page=1, page_size=10, query='budget: (deck) - "finance"?')
        assert safe_res.total == 1
        assert "budget" in safe_res.items[0].text.lower()

        # Delete & clear
        target_id = safe_res.items[0].id
        assert store.delete(target_id) is True
        assert store.delete(target_id) is False
        assert store.count() == 3
        assert store.clear() == 3
        assert store.count() == 0
    finally:
        store.close()


def test_history_rest_api_crud_and_pagination(client: TestClient, isolated_store: HistoryStore):
    """Verify GET/POST/DELETE /api/history endpoints."""
    # Empty initially
    r0 = client.get("/api/history?page=1&page_size=2")
    assert r0.status_code == 200
    assert r0.json()["total"] == 0
    assert r0.json()["items"] == []

    # Create 3 entries
    created_ids = []
    for text in ("First spoken note", "Second spoken roadmap", "Third spoken note"):
        res = client.post(
            "/api/history",
            json={"text": text, "language": "en", "model": "tiny.en", "backend": "local", "duration_ms": 140},
        )
        assert res.status_code == 201
        created_ids.append(res.json()["item"]["id"])

    # Paginated GET page 1
    p1 = client.get("/api/history?page=1&page_size=2")
    assert p1.status_code == 200
    body1 = p1.json()
    assert body1["total"] == 3
    assert body1["total_pages"] == 2
    assert body1["has_prev"] is False
    assert body1["has_next"] is True
    assert len(body1["items"]) == 2
    assert body1["items"][0]["text"] == "Third spoken note"

    # Paginated GET page 2
    p2 = client.get("/api/history?page=2&page_size=2")
    assert p2.status_code == 200
    body2 = p2.json()
    assert body2["has_prev"] is True
    assert body2["has_next"] is False
    assert len(body2["items"]) == 1
    assert body2["items"][0]["text"] == "First spoken note"

    # Search filter
    q_res = client.get("/api/history?q=roadmap")
    assert q_res.status_code == 200
    assert q_res.json()["total"] == 1
    assert q_res.json()["items"][0]["text"] == "Second spoken roadmap"

    # Delete single item
    del_res = client.delete(f"/api/history/{created_ids[1]}")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True

    # Deleting missing item returns 404
    missing_res = client.delete(f"/api/history/{created_ids[1]}")
    assert missing_res.status_code == 404

    # Clear remaining items
    clear_res = client.delete("/api/history")
    assert clear_res.status_code == 200
    assert clear_res.json()["flushed"] is True
    assert clear_res.json()["cleared"] == 2


def test_history_secure_flush_and_older_than_days(client: TestClient, isolated_store: HistoryStore):
    """Verify PRAGMA secure_delete, selective older_than_days flush, and POST /api/history/flush."""
    import time

    secure_del = isolated_store._conn.execute("PRAGMA secure_delete;").fetchone()[0]
    assert int(secure_del) == 1

    now_ms = int(time.time() * 1000)
    ten_days_ago = now_ms - 10 * 86400 * 1000
    one_hour_ago = now_ms - 3600 * 1000

    isolated_store.add("Old note from ten days ago", created_at_ms=ten_days_ago)
    isolated_store.add("Recent note from one hour ago", created_at_ms=one_hour_ago)
    assert isolated_store.count() == 2

    # Selective flush removes only entries older than 7 days
    partial = client.post("/api/history/flush?older_than_days=7")
    assert partial.status_code == 200
    assert partial.json() == {"flushed": True, "cleared": 1}
    assert isolated_store.count() == 1
    assert isolated_store.list_page(page=1, page_size=5).items[0].text == "Recent note from one hour ago"

    # Full flush removes everything and compacts SQLite + WAL cleanly
    full = client.post("/api/history/flush")
    assert full.status_code == 200
    assert full.json() == {"flushed": True, "cleared": 1}
    assert isolated_store.count() == 0
    assert isolated_store.list_page(page=1, page_size=5).items == []


def test_transcribe_endpoint_records_history_and_respects_opt_out(
    client: TestClient,
    isolated_store: HistoryStore,
):
    """Verify POST /api/transcribe saves transcripts by default and skips when save_history=false."""
    mock_result = PipelineResult(
        text="Deploy the history drawer today.",
        raw="um deploy the history drawer today",
        duration_ms=112,
        backend="local",
    )
    pcm = _make_pcm()

    with patch("src.api.transcribe._pipeline.process", new=AsyncMock(return_value=mock_result)):
        # Default save_history=true persists to SQLite
        res1 = client.post("/api/transcribe?language=en&model=tiny.en", content=pcm)
        assert res1.status_code == 200
        assert isolated_store.count() == 1
        saved = isolated_store.list_page(page=1, page_size=5).items[0]
        assert saved.text == "Deploy the history drawer today."
        assert saved.model == "tiny.en"

        # HUD opt-out save_history=false prevents duplicate writes
        res2 = client.post("/api/transcribe?language=en&model=tiny.en&save_history=false", content=pcm)
        assert res2.status_code == 200
        assert isolated_store.count() == 1
