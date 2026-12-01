"""REST API endpoints for paginated local SQLite dictation history."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..config import settings
from ..storage.history_store import HistoryStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/history", tags=["history"])

_store: Optional[HistoryStore] = None


def get_history_store() -> HistoryStore:
    """Return the lazily initialized shared HistoryStore instance."""
    global _store
    if _store is None:
        _store = HistoryStore(
            db_path=settings.HISTORY_DB_PATH or None,
            max_items=settings.HISTORY_MAX_ITEMS,
        )
    return _store


def set_history_store(store: Optional[HistoryStore]) -> None:
    """Override the shared HistoryStore (used for tests and lifecycle teardown)."""
    global _store
    if _store is not None and _store is not store:
        _store.close()
    _store = store


class CreateHistoryRequest(BaseModel):
    """Payload for manually recording a transcript entry."""

    text: str = Field(..., min_length=1, max_length=20000)
    raw_text: str = Field(default="", max_length=20000)
    language: str = Field(default="en", max_length=32)
    model: str = Field(default="", max_length=128)
    backend: str = Field(default="local", max_length=64)
    duration_ms: int = Field(default=0, ge=0)


@router.get("")
async def list_history(
    page: int = Query(default=1, ge=1, description="1-indexed page number"),
    page_size: int = Query(default=10, ge=1, le=100, description="Number of entries per page"),
    q: str = Query(default="", max_length=200, description="Optional full-text search query"),
    before_id: Optional[int] = Query(default=None, ge=1, description="Optional keyset cursor (fetch rows with id < before_id)"),
) -> Dict[str, Any]:
    """Return a paginated slice of local dictation history."""
    store = get_history_store()
    result = await asyncio.to_thread(
        store.list_page,
        page=page,
        page_size=page_size,
        query=q,
        before_id=before_id,
    )
    return result.to_dict()


@router.post("", status_code=201)
async def create_history_entry(payload: CreateHistoryRequest) -> Dict[str, Any]:
    """Record a new dictation transcript entry into local SQLite history."""
    clean_text = payload.text.strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="Transcript text must not be blank.")

    store = get_history_store()
    item = await asyncio.to_thread(
        store.add,
        text=clean_text,
        raw_text=payload.raw_text,
        language=payload.language,
        model=payload.model,
        backend=payload.backend,
        duration_ms=payload.duration_ms,
    )
    return {"item": item.to_dict()}


class FlushHistoryRequest(BaseModel):
    """Optional parameters for selective history flush."""

    older_than_days: Optional[int] = Field(default=None, ge=0, le=3650)


@router.delete("/{item_id}")
async def delete_history_entry(item_id: int) -> Dict[str, Any]:
    """Delete a single dictation history entry by ID."""
    store = get_history_store()
    deleted = await asyncio.to_thread(store.delete, item_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"History item {item_id} not found.")
    return {"deleted": True, "id": item_id}


@router.delete("")
async def clear_history(
    older_than_days: Optional[int] = Query(
        default=None,
        ge=0,
        le=3650,
        description="Optional retention cutoff; omit to flush all history and compact SQLite",
    ),
) -> Dict[str, Any]:
    """Flush all (or aged) dictation history entries and reclaim disk pages."""
    store = get_history_store()
    cleared = await asyncio.to_thread(store.flush, older_than_days=older_than_days)
    return {"flushed": True, "cleared": cleared}


@router.post("/flush")
async def flush_history(
    older_than_days: Optional[int] = Query(
        default=None,
        ge=0,
        le=3650,
        description="Optional retention cutoff; omit to flush all history and compact SQLite",
    ),
    payload: Optional[FlushHistoryRequest] = None,
) -> Dict[str, Any]:
    """Explicit POST endpoint to flush dictation history and compact SQLite."""
    cutoff = older_than_days if older_than_days is not None else (payload.older_than_days if payload else None)
    store = get_history_store()
    cleared = await asyncio.to_thread(store.flush, older_than_days=cutoff)
    return {"flushed": True, "cleared": cleared}
