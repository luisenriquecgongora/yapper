"""Local-first SQLite speech dictation history store.

Uses WAL mode for safe multi-process concurrency between the Desktop HUD and
the FastAPI engine, external-content FTS5 for sub-millisecond full-text search,
and composite chronological indexing for page and keyset cursor pagination.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("yapper.storage.history")

_FTS_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def default_history_db_path() -> Path:
    """Resolve the default on-device SQLite database path."""
    override = os.environ.get("YAPPER_HISTORY_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cache" / "yapper" / "history.db"


def _epoch_ms_to_iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _build_fts_match_query(query: str) -> str:
    """Convert raw user search text into a safe FTS5 prefix MATCH expression."""
    tokens = _FTS_TOKEN_RE.findall(query.strip())
    if not tokens:
        return ""
    return " ".join(f'"{tok}"*' for tok in tokens)


@dataclass(frozen=True)
class HistoryItem:
    """Single persisted dictation transcript entry."""

    id: int
    text: str
    raw_text: str
    language: str
    model: str
    backend: str
    duration_ms: int
    word_count: int
    created_at_ms: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "raw_text": self.raw_text,
            "language": self.language,
            "model": self.model,
            "backend": self.backend,
            "duration_ms": self.duration_ms,
            "word_count": self.word_count,
            "created_at_ms": self.created_at_ms,
            "created_at": _epoch_ms_to_iso(self.created_at_ms),
        }


@dataclass(frozen=True)
class HistoryPage:
    """Paginated response envelope for transcript history queries."""

    items: List[HistoryItem]
    total: int
    page: int
    page_size: int
    total_pages: int
    has_prev: bool
    has_next: bool
    next_cursor: Optional[int]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "total": self.total,
            "page": self.page,
            "page_size": self.page_size,
            "total_pages": self.total_pages,
            "has_prev": self.has_prev,
            "has_next": self.has_next,
            "next_cursor": self.next_cursor,
        }


class HistoryStore:
    """Thread-safe embedded SQLite repository for spoken dictation history."""

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
        max_items: int = 5000,
    ) -> None:
        self.db_path = Path(db_path).expanduser() if db_path else default_history_db_path()
        self.max_items = max(0, int(max_items))
        self._lock = threading.RLock()
        self._fts_enabled = False
        self._conn = self._open_connection()
        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA secure_delete = ON;")

        if os.name != "nt" and self.db_path.exists():
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS transcript_history (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    text          TEXT    NOT NULL,
                    raw_text      TEXT    NOT NULL DEFAULT '',
                    language      TEXT    NOT NULL DEFAULT 'en',
                    model         TEXT    NOT NULL DEFAULT '',
                    backend       TEXT    NOT NULL DEFAULT 'local',
                    duration_ms   INTEGER NOT NULL DEFAULT 0,
                    word_count    INTEGER NOT NULL DEFAULT 0,
                    created_at_ms INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_history_created_id
                    ON transcript_history (created_at_ms DESC, id DESC);
                """
            )
            try:
                self._conn.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS transcript_history_fts USING fts5(
                        text,
                        raw_text,
                        content='transcript_history',
                        content_rowid='id',
                        tokenize='unicode61'
                    );

                    CREATE TRIGGER IF NOT EXISTS transcript_history_ai
                    AFTER INSERT ON transcript_history BEGIN
                        INSERT INTO transcript_history_fts(rowid, text, raw_text)
                        VALUES (new.id, new.text, new.raw_text);
                    END;

                    CREATE TRIGGER IF NOT EXISTS transcript_history_ad
                    AFTER DELETE ON transcript_history BEGIN
                        INSERT INTO transcript_history_fts(transcript_history_fts, rowid, text, raw_text)
                        VALUES ('delete', old.id, old.text, old.raw_text);
                    END;

                    CREATE TRIGGER IF NOT EXISTS transcript_history_au
                    AFTER UPDATE ON transcript_history BEGIN
                        INSERT INTO transcript_history_fts(transcript_history_fts, rowid, text, raw_text)
                        VALUES ('delete', old.id, old.text, old.raw_text);
                        INSERT INTO transcript_history_fts(rowid, text, raw_text)
                        VALUES (new.id, new.text, new.raw_text);
                    END;
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError as exc:
                logger.warning("SQLite FTS5 unavailable, falling back to LIKE search: %s", exc)
                self._fts_enabled = False
            self._conn.commit()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> HistoryItem:
        return HistoryItem(
            id=int(row["id"]),
            text=str(row["text"]),
            raw_text=str(row["raw_text"]),
            language=str(row["language"]),
            model=str(row["model"]),
            backend=str(row["backend"]),
            duration_ms=int(row["duration_ms"]),
            word_count=int(row["word_count"]),
            created_at_ms=int(row["created_at_ms"]),
        )

    def add(
        self,
        text: str,
        raw_text: str = "",
        language: str = "en",
        model: str = "",
        backend: str = "local",
        duration_ms: int = 0,
        created_at_ms: Optional[int] = None,
    ) -> HistoryItem:
        """Persist a finalized transcript and enforce retention cap."""
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("Cannot store an empty transcript in history.")

        clean_raw = (raw_text or "").strip()
        word_count = len(clean_text.split())
        ts_ms = int(created_at_ms if created_at_ms is not None else time.time() * 1000)

        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO transcript_history
                    (text, raw_text, language, model, backend, duration_ms, word_count, created_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_text,
                    clean_raw,
                    (language or "en").strip(),
                    (model or "").strip(),
                    (backend or "local").strip(),
                    max(0, int(duration_ms)),
                    word_count,
                    ts_ms,
                ),
            )
            item_id = int(cur.lastrowid)
            if self.max_items > 0:
                self._prune_excess_locked()
            self._conn.commit()

        return HistoryItem(
            id=item_id,
            text=clean_text,
            raw_text=clean_raw,
            language=(language or "en").strip(),
            model=(model or "").strip(),
            backend=(backend or "local").strip(),
            duration_ms=max(0, int(duration_ms)),
            word_count=word_count,
            created_at_ms=ts_ms,
        )

    def _prune_excess_locked(self) -> None:
        self._conn.execute(
            """
            DELETE FROM transcript_history
            WHERE id NOT IN (
                SELECT id FROM transcript_history
                ORDER BY created_at_ms DESC, id DESC
                LIMIT ?
            )
            """,
            (self.max_items,),
        )

    def get(self, item_id: int) -> Optional[HistoryItem]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM transcript_history WHERE id = ?",
                (int(item_id),),
            ).fetchone()
            return self._row_to_item(row) if row else None

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM transcript_history").fetchone()
            return int(row["cnt"]) if row else 0

    def list_page(
        self,
        page: int = 1,
        page_size: int = 10,
        query: str = "",
        before_id: Optional[int] = None,
    ) -> HistoryPage:
        """Query history with page/size or keyset cursor pagination and optional search."""
        safe_size = max(1, min(100, int(page_size)))
        safe_page = max(1, int(page))
        trimmed_q = (query or "").strip()

        with self._lock:
            use_fts = bool(trimmed_q and self._fts_enabled and _build_fts_match_query(trimmed_q))

            if use_fts:
                fts_expr = _build_fts_match_query(trimmed_q)
                total_row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM transcript_history_fts fts
                    JOIN transcript_history h ON h.id = fts.rowid
                    WHERE transcript_history_fts MATCH ?
                    """,
                    (fts_expr,),
                ).fetchone()
                total = int(total_row["cnt"]) if total_row else 0
                total_pages = math.ceil(total / safe_size) if total > 0 else 0

                if before_id is not None:
                    rows = self._conn.execute(
                        """
                        SELECT h.*
                        FROM transcript_history_fts fts
                        JOIN transcript_history h ON h.id = fts.rowid
                        WHERE transcript_history_fts MATCH ? AND h.id < ?
                        ORDER BY h.created_at_ms DESC, h.id DESC
                        LIMIT ?
                        """,
                        (fts_expr, int(before_id), safe_size + 1),
                    ).fetchall()
                    has_next = len(rows) > safe_size
                    page_rows = rows[:safe_size]
                    has_prev = True
                    effective_page = safe_page
                else:
                    effective_page = min(safe_page, total_pages) if total_pages > 0 else 1
                    offset = (effective_page - 1) * safe_size
                    page_rows = self._conn.execute(
                        """
                        SELECT h.*
                        FROM transcript_history_fts fts
                        JOIN transcript_history h ON h.id = fts.rowid
                        WHERE transcript_history_fts MATCH ?
                        ORDER BY h.created_at_ms DESC, h.id DESC
                        LIMIT ? OFFSET ?
                        """,
                        (fts_expr, safe_size, offset),
                    ).fetchall()
                    has_prev = effective_page > 1
                    has_next = effective_page < total_pages
            elif trimmed_q:
                like_pattern = f"%{trimmed_q}%"
                total_row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM transcript_history
                    WHERE text LIKE ? OR raw_text LIKE ?
                    """,
                    (like_pattern, like_pattern),
                ).fetchone()
                total = int(total_row["cnt"]) if total_row else 0
                total_pages = math.ceil(total / safe_size) if total > 0 else 0

                if before_id is not None:
                    rows = self._conn.execute(
                        """
                        SELECT *
                        FROM transcript_history
                        WHERE (text LIKE ? OR raw_text LIKE ?) AND id < ?
                        ORDER BY created_at_ms DESC, id DESC
                        LIMIT ?
                        """,
                        (like_pattern, like_pattern, int(before_id), safe_size + 1),
                    ).fetchall()
                    has_next = len(rows) > safe_size
                    page_rows = rows[:safe_size]
                    has_prev = True
                    effective_page = safe_page
                else:
                    effective_page = min(safe_page, total_pages) if total_pages > 0 else 1
                    offset = (effective_page - 1) * safe_size
                    page_rows = self._conn.execute(
                        """
                        SELECT *
                        FROM transcript_history
                        WHERE text LIKE ? OR raw_text LIKE ?
                        ORDER BY created_at_ms DESC, id DESC
                        LIMIT ? OFFSET ?
                        """,
                        (like_pattern, like_pattern, safe_size, offset),
                    ).fetchall()
                    has_prev = effective_page > 1
                    has_next = effective_page < total_pages
            else:
                total_row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM transcript_history"
                ).fetchone()
                total = int(total_row["cnt"]) if total_row else 0
                total_pages = math.ceil(total / safe_size) if total > 0 else 0

                if before_id is not None:
                    rows = self._conn.execute(
                        """
                        SELECT *
                        FROM transcript_history
                        WHERE id < ?
                        ORDER BY created_at_ms DESC, id DESC
                        LIMIT ?
                        """,
                        (int(before_id), safe_size + 1),
                    ).fetchall()
                    has_next = len(rows) > safe_size
                    page_rows = rows[:safe_size]
                    has_prev = True
                    effective_page = safe_page
                else:
                    effective_page = min(safe_page, total_pages) if total_pages > 0 else 1
                    offset = (effective_page - 1) * safe_size
                    page_rows = self._conn.execute(
                        """
                        SELECT *
                        FROM transcript_history
                        ORDER BY created_at_ms DESC, id DESC
                        LIMIT ? OFFSET ?
                        """,
                        (safe_size, offset),
                    ).fetchall()
                    has_prev = effective_page > 1
                    has_next = effective_page < total_pages

            items = [self._row_to_item(r) for r in page_rows]
            next_cursor = items[-1].id if (has_next and items) else None

            return HistoryPage(
                items=items,
                total=total,
                page=effective_page,
                page_size=safe_size,
                total_pages=total_pages,
                has_prev=has_prev,
                has_next=has_next,
                next_cursor=next_cursor,
            )

    def delete(self, item_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM transcript_history WHERE id = ?",
                (int(item_id),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def flush(self, older_than_days: Optional[int] = None) -> int:
        """Securely flush history rows and reclaim SQLite + WAL disk pages.

        When ``older_than_days`` is omitted, deletes every entry, runs ``VACUUM``
        and truncates the WAL file so old spoken text does not linger on disk.
        """
        with self._lock:
            if older_than_days is not None:
                cutoff_ms = int((time.time() - max(0, int(older_than_days)) * 86400) * 1000)
                cur = self._conn.execute(
                    "DELETE FROM transcript_history WHERE created_at_ms < ?",
                    (cutoff_ms,),
                )
                deleted = int(cur.rowcount)
                self._conn.commit()
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                except sqlite3.OperationalError:
                    pass
                return deleted

            cur = self._conn.execute("DELETE FROM transcript_history")
            deleted = int(cur.rowcount)
            self._conn.commit()
            try:
                self._conn.execute("VACUUM;")
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.OperationalError as exc:
                logger.warning("SQLite vacuum/checkpoint skipped after flush: %s", exc)
            return deleted

    def clear(self) -> int:
        """Delete all stored entries and compact the local SQLite database."""
        return self.flush(older_than_days=None)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
