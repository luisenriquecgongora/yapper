# Speech Dictation History — State-of-the-Art Research & Architecture Proposal

> **Ticket:** `JEF-8225A5EB`
> **Scope:** Yapper Desktop HUD (`clients/hud`), Yapper Engine (`services/yapper-engine`), and Showcase Web UI (`apps/showcase`)

## 1. Executive Summary

Yapper needs an icon-only **History** button right next to the **Settings** (`⚙`) button that opens a **paginated list of everything the user dictated**.

A natural first instinct is to spin up a small standalone backend service with SQLite. After researching how state-of-the-art local-first dictation apps solve this problem — and examining Yapper's dual-runtime architecture (standalone Desktop HUD `Yapper.exe` + optional FastAPI `yapper-engine` + browser Showcase) — the optimal design is a **Hybrid Local-First SQLite Architecture** with **zero separate backend daemon**:

1. **Single Shared Embedded SQLite Database (`~/.cache/yapper/history.db`)** using Python's built-in `sqlite3` (zero new dependencies), configured in **WAL mode** (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) for safe concurrent multi-process reads and writes.
2. **External-Content FTS5 Search + Composite Pagination Index** (`(created_at_ms DESC, id DESC)`) supporting both classic page/size navigation (`Page 1 of N`) and O(log N) keyset cursor pagination (`before_id`).
3. **Zero-Daemon Standalone Desktop HUD** — `clients/hud/history.py` reads and writes the local SQLite database directly on a background thread so `Yapper.exe` works 100% offline even when `yapper-engine` is not running.
4. **REST API on Existing `yapper-engine` (`/api/history`)** — exposes the exact same SQLite WAL database over FastAPI (`GET /api/history`, `POST /api/history`, `DELETE /api/history/{id}`, `DELETE /api/history`) for the Showcase web UI, CLI tools, or Raycast/IDE extensions.
5. **Graceful Browser Fallback** — when `apps/showcase` runs without a local `yapper-engine` (e.g., hosted on Vercel/Netlify), its `historyClient` seamlessly falls back to browser `localStorage` with identical pagination, search, copy, and delete controls.

---

## 2. State-of-the-Art Benchmark (2025–2026)

How leading local-first voice dictation tools store, index, and paginate dictation history:

| Product | Storage Engine | Location & Topology | Audio Blobs | Pagination & Search | Key Takeaway for Yapper |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Wispr Flow** | Embedded SQLite (`flow.sqlite`) | Local App Support dir; single `History` table queried directly by UI & Raycast plugins | Decoupled / optional | Indexed chronological queries + lazy/infinite load | Direct local SQLite enables instant UI + third-party local integrations without a separate DB server |
| **Superwhisper** | Local folder bundle + metadata index | `~/Documents/superwhisper` (local-first, zero cloud required) | Separate files per recording | Chronological slices + mode filtering | Keep large media out of the metadata store to prevent bloat |
| **OpenWhispr / Handy** | Embedded SQLite (`transcriptions.db`) | User app data dir; models isolated in `~/.cache/` | Decoupled from DB | Indexed limit/offset + FTS search | Strict separation between heavy model cache and tiny transcript DB |
| **MacWhisper** | Local SQLite / CoreData | On-device macOS sandbox | Optional external audio refs | Instant search + one-click copy/delete | Text-only history stays < 2 MB even after 5,000+ dictations |
| **Yapper (Proposed)** | **Embedded SQLite 3 (WAL + FTS5)** + **FastAPI `/api/history`** | `~/.cache/yapper/history.db` shared safely across HUD & Engine | **Never stored** (text + metadata only) | **Composite index + page/cursor pagination + FTS5 search** | Works 100% offline in `Yapper.exe` AND serves HTTP clients when Engine is active |

### Why NOT a Separate Backend Microservice?

| Option | Pros | Cons | Verdict |
| :--- | :--- | :--- | :--- |
| **A. New standalone backend service + SQLite** | Decoupled HTTP API | Breaks standalone `Yapper.exe` offline UX; extra process lifecycle, port conflict management, firewall prompts, startup latency | ❌ Over-engineered for desktop utility |
| **B. JSON flat-file log (`history.json`)** | Trivial to write | Full-file rewrite on every utterance; O(N) memory/parse cost; corruption risk on concurrent writes; no indexed search | ❌ Fails at scale & concurrency |
| **C. Hybrid Embedded SQLite (WAL) + Engine `/api/history`** | Zero extra daemon; works offline in `Yapper.exe`; concurrent multi-process safe via WAL; sub-ms FTS5 search & pagination; REST API built into existing FastAPI engine | Requires deduplicating saves when HUD calls `/api/transcribe` (solved cleanly via `save_history=false`) | ✅ **State-of-the-art winner** |

---

## 3. System Architecture & Data Flow

Color palette follows `docs/ARCHITECTURE.md`:
- 🟦 Blue: Yapper code
- 🟪 Purple: User input / configuration
- 🟨 Yellow: Checks & routing decisions
- 🟩 Green: Outputs & UI state
- 🟥 Red: Personal data (audio & transcripts, strictly on-device)

```mermaid
flowchart TB
    user["🟪 User speaks or clicks History icon"] --> hud["🟦 Desktop HUD<br/>clients/hud/ui.py"]
    user --> web["🟦 Showcase Web App<br/>apps/showcase/src/App.tsx"]

    hud -->|"1. Transcribe (save_history=false)"| route{"🟨 Engine live?"}
    route -->|yes| eng_tx["🟦 POST /api/transcribe<br/>services/yapper-engine"]
    route -->|no| local_tx["🟦 In-process Faster-Whisper"]
    eng_tx --> hud_save["🟦 Background thread write"]
    local_tx --> hud_save
    hud_save --> hud_store["🟦 clients/hud/history.py<br/>HistoryStore"]

    hud -->|"2. Browse / Search / Paginate"| hud_store
    hud_store --> db[("🟥 Local SQLite (WAL + FTS5)<br/>~/.cache/yapper/history.db")]

    eng_tx -->|"save_history=true (non-HUD callers)"| eng_store["🟦 services/yapper-engine<br/>src/storage/history_store.py"]
    web -->|"Engine probe"| web_route{"🟨 Local engine reachable?"}
    web_route -->|yes| api["🟦 GET/POST/DELETE /api/history<br/>FastAPI router"]
    api --> eng_store
    eng_store --> db
    web_route -->|no| ls[("🟥 Browser localStorage<br/>fallback cache")]

    db --> ui_out["🟩 Paginated History Drawer<br/>Copy · Search · Delete · Clear"]
    ls --> ui_out

    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef input fill:#f3e8ff,stroke:#9333ea,color:#581c87
    classDef gate fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef risk fill:#fee2e2,stroke:#dc2626,color:#7f1d1d
    class hud,web,eng_tx,local_tx,hud_save,hud_store,eng_store,api ours
    class user input
    class route,web_route gate
    class ui_out output
    class db,ls risk
```

---

## 4. SQLite Schema, Indexing & Pagination Design

### Pragmas (Concurrency & Durability)
Every connection configures:
```sql
PRAGMA journal_mode = WAL;      -- Concurrent readers + writer across HUD & Engine
PRAGMA synchronous = NORMAL;    -- Crash-safe in WAL mode with minimal fsync overhead
PRAGMA busy_timeout = 5000;     -- Wait up to 5s on write contention instead of SQLITE_BUSY
PRAGMA foreign_keys = ON;
```

### Core Table & Composite Index
```sql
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
```

### External-Content FTS5 Search Index
To avoid duplicating text storage while providing sub-millisecond full-text search:
```sql
CREATE VIRTUAL TABLE IF NOT EXISTS transcript_history_fts USING fts5(
    text,
    raw_text,
    content='transcript_history',
    content_rowid='id',
    tokenize='unicode61'
);
```
Synchronized automatically via `AFTER INSERT`, `AFTER DELETE`, and `AFTER UPDATE` triggers. If a Python runtime ever ships without the FTS5 extension compiled in, `HistoryStore` transparently falls back to indexed `LIKE` filtering.

### Pagination Strategy (Page + Keyset Cursor)
- **Classic Page Navigation (`page`, `page_size`)** for intuitive `‹ Prev · Page 2 / 8 · Next ›` controls in the HUD and Web Drawer:
  - Returns `{ items, total, page, page_size, total_pages, has_prev, has_next, next_cursor }`.
  - Pages are clamped cleanly (e.g., if deleting the last item on page 3 reduces `total_pages` to 2, the UI steps back cleanly).
- **Keyset Cursor (`before_id`)** for O(log N) deep-scroll API consumers:
  ```sql
  SELECT * FROM transcript_history
  WHERE id < ?
  ORDER BY created_at_ms DESC, id DESC
  LIMIT ?;
  ```
- **Bounded Retention (`max_items`, default 5,000):** After inserting a new record, oldest rows beyond `max_items` are pruned automatically so disk footprint remains tiny (< 2 MB).

---

## 5. HTTP API Contract (`services/yapper-engine`)

| Method & Path | Query / Body Parameters | Response |
| :--- | :--- | :--- |
| `GET /api/history` | `page` (default `1`), `page_size` (`1..100`, default `10`), `before_id` (optional int cursor), `q` (optional search string) | `200 OK` `{ items, total, page, page_size, total_pages, has_prev, has_next, next_cursor }` |
| `POST /api/history` | JSON `{ text, raw_text?, language?, model?, backend?, duration_ms? }` | `201 Created` `{ item }` |
| `DELETE /api/history/{item_id}` | Path `item_id: int` | `200 OK` `{ deleted: true, id }` or `404 Not Found` |
| `DELETE /api/history` | Optional `older_than_days` (int) | `200 OK` `{ flushed: true, cleared: <count> }` (runs `VACUUM` + WAL truncate on full flush) |
| `POST /api/history/flush` | Optional `older_than_days` query/JSON | `200 OK` `{ flushed: true, cleared: <count> }` (explicit flush endpoint) |
| `POST /api/transcribe` | Existing params + `save_history` (bool, default `true`) | Unchanged response; saves utterance to SQLite when `HISTORY_ENABLED && save_history` |

Origin security inherits `services/yapper-engine`'s existing localhost-only + `CORS_ORIGINS` middleware.

---

## 6. UI / UX Specification

### Desktop HUD (`clients/hud/ui.py`)
```
┌──────────────────────────────────────────────┐
│  (●)  Yapper                      [↺] [⚙] [✕]│  <- History icon-only button directly next to ⚙
│       Ctrl+Shift+Space to record             │
├──────────────────────────────────────────────┤
│  DICTATION HISTORY (14)               ▲ Hide │
│  ┌────────────────────────────────────────┐  │
│  │ 🔍 Search what you said...             │  │
│  └────────────────────────────────────────┘  │
│  ┌────────────────────────────────────────┐  │
│  │ "Ship the pagination PR after lunch."  │  │
│  │ 2m ago · tiny.en · en          [⧉] [✕] │  │
│  └────────────────────────────────────────┘  │
│  ... (5 items per page) ...                  │
│          [‹ Prev]  Page 1 / 3  [Next ›]      │
│  🔒 Local SQLite · On-Device   Clear  [Done] │
└──────────────────────────────────────────────┘
```

- **Icon-Only Button:** Crisp 18×18 vector clock-counterclockwise canvas icon right beside the Settings (`⚙`) button — zero text label, hover highlight, active red accent when drawer is open.
- **Mutually Exclusive Drawers:** Opening History closes Settings (and vice versa); pressing `Esc` or starting recording closes the active drawer.
- **One-Click Copy:** Clicking an entry or its copy icon copies the full transcript to the system clipboard and displays transient `Copied ✓` feedback.
- **Safe Clear All:** Two-step inline confirmation (`Clear` → `Confirm?`) prevents accidental history erasure.

### Showcase Web App (`apps/showcase`)
- Matching circular **History icon-only button** placed immediately to the left of the top-right **Gear Settings** button on the Living Wax Seal card.
- Opens a matching warm-paper slide-over **History Drawer** with search, pagination (`Prev` / `Page X of Y` / `Next`), one-click copy, per-item delete, clear all, and a live storage badge (`Local SQLite Engine` vs `Browser Local Storage`).

---

## 7. Privacy & Security Guarantees

1. **100% On-Device Persistence:** Transcript history never leaves the machine; audio waveforms are **never** stored in SQLite.
2. **File Permissions:** Database directory and file are created in the user's home cache (`~/.cache/yapper/history.db`, `0600` on POSIX) and overridable via `YAPPER_HISTORY_DB`.
3. **Opt-Out Switch:** `HISTORY_ENABLED=false` disables engine persistence immediately.
4. **Full User Control & Secure Flush:** Every item has a 1-click delete button (`PRAGMA secure_delete = ON` zeroes deleted SQLite pages immediately), both the History and Settings drawers include a two-step **Flush History** control that runs `DELETE` + `VACUUM` + `PRAGMA wal_checkpoint(TRUNCATE)` so purged text cannot linger in freelist or WAL pages, and power users can flush from the terminal via `python -m clients.hud.history --flush`.
