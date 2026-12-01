/**
 * Dual-mode dictation history client for the Yapper Showcase app.
 *
 * Uses the local Yapper Engine SQLite API (GET/POST/DELETE /api/history) when
 * reachable on localhost, and transparently falls back to browser localStorage
 * when running purely client-side without a local Python engine.
 */

export type HistoryStorageMode = 'sqlite' | 'local';

export interface HistoryEntry {
  id: number;
  text: string;
  raw_text: string;
  language: string;
  model: string;
  backend: string;
  duration_ms: number;
  word_count: number;
  created_at_ms: number;
  created_at: string;
}

export interface HistoryPageResponse {
  items: HistoryEntry[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  has_prev: boolean;
  has_next: boolean;
  next_cursor: number | null;
  storageMode: HistoryStorageMode;
}

export interface CreateHistoryInput {
  text: string;
  raw_text?: string;
  language?: string;
  model?: string;
  backend?: string;
  duration_ms?: number;
}

const LOCAL_STORAGE_KEY = 'yapper_speech_history_v1';
const LOCAL_MAX_ITEMS = 500;
const DEFAULT_ENGINE_URL = 'http://localhost:8000';
const ENGINE_TIMEOUT_MS = 1200;

function getEngineBaseUrl(): string {
  const envUrl = (import.meta as unknown as { env?: Record<string, string | undefined> }).env?.VITE_YAPPER_ENGINE_URL;
  return (envUrl || DEFAULT_ENGINE_URL).replace(/\/+$/, '');
}

async function fetchWithTimeout(url: string, init: RequestInit = {}): Promise<Response> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), ENGINE_TIMEOUT_MS);
  try {
    return await fetch(url, { ...init, signal: controller.signal });
  } finally {
    window.clearTimeout(timer);
  }
}

function readLocalEntries(): HistoryEntry[] {
  try {
    const raw = window.localStorage.getItem(LOCAL_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? (parsed as HistoryEntry[]) : [];
  } catch {
    return [];
  }
}

function writeLocalEntries(entries: HistoryEntry[]): void {
  try {
    window.localStorage.setItem(LOCAL_STORAGE_KEY, JSON.stringify(entries.slice(0, LOCAL_MAX_ITEMS)));
  } catch {
    // Ignore storage quota errors in restricted browsing modes
  }
}

export function formatRelativeTimestamp(createdAtMs: number): string {
  const deltaSec = Math.max(0, Math.floor((Date.now() - createdAtMs) / 1000));
  if (deltaSec < 45) return 'Just now';
  if (deltaSec < 3600) return `${Math.max(1, Math.floor(deltaSec / 60))}m ago`;
  if (deltaSec < 86400) return `${Math.floor(deltaSec / 3600)}h ago`;
  if (deltaSec < 172800) return 'Yesterday';
  return new Date(createdAtMs).toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export async function fetchHistoryPage(params: {
  page: number;
  pageSize: number;
  query?: string;
}): Promise<HistoryPageResponse> {
  const safePage = Math.max(1, Math.floor(params.page));
  const safeSize = Math.max(1, Math.min(100, Math.floor(params.pageSize)));
  const trimmedQuery = (params.query || '').trim();

  // 1. Prefer local Yapper Engine SQLite API when reachable
  try {
    const qs = new URLSearchParams({
      page: String(safePage),
      page_size: String(safeSize),
    });
    if (trimmedQuery) {
      qs.set('q', trimmedQuery);
    }
    const res = await fetchWithTimeout(`${getEngineBaseUrl()}/api/history?${qs.toString()}`);
    if (res.ok) {
      const data = (await res.json()) as Omit<HistoryPageResponse, 'storageMode'>;
      return { ...data, storageMode: 'sqlite' };
    }
  } catch {
    // Engine offline or unreachable -> fall back cleanly to browser localStorage
  }

  // 2. Browser localStorage fallback
  const allEntries = readLocalEntries();
  const filtered = trimmedQuery
    ? allEntries.filter((entry) => {
        const q = trimmedQuery.toLowerCase();
        return entry.text.toLowerCase().includes(q) || entry.raw_text.toLowerCase().includes(q);
      })
    : allEntries;

  const total = filtered.length;
  const totalPages = total > 0 ? Math.ceil(total / safeSize) : 0;
  const effectivePage = totalPages > 0 ? Math.min(safePage, totalPages) : 1;
  const startIdx = (effectivePage - 1) * safeSize;
  const items = filtered.slice(startIdx, startIdx + safeSize);
  const hasPrev = effectivePage > 1;
  const hasNext = effectivePage < totalPages;

  return {
    items,
    total,
    page: effectivePage,
    page_size: safeSize,
    total_pages: totalPages,
    has_prev: hasPrev,
    has_next: hasNext,
    next_cursor: hasNext && items.length > 0 ? items[items.length - 1].id : null,
    storageMode: 'local',
  };
}

export async function addHistoryEntry(input: CreateHistoryInput): Promise<HistoryEntry | null> {
  const cleanText = input.text.trim();
  if (!cleanText) return null;

  const nowMs = Date.now();
  const payload = {
    text: cleanText,
    raw_text: (input.raw_text || '').trim(),
    language: input.language || 'en',
    model: input.model || '',
    backend: input.backend || 'browser',
    duration_ms: Math.max(0, Math.round(input.duration_ms || 0)),
  };

  try {
    const res = await fetchWithTimeout(`${getEngineBaseUrl()}/api/history`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      const data = (await res.json()) as { item: HistoryEntry };
      return data.item;
    }
  } catch {
    // Fall back to localStorage
  }

  const existing = readLocalEntries();
  const nextId = existing.reduce((maxId, item) => Math.max(maxId, item.id), 0) + 1;
  const entry: HistoryEntry = {
    id: nextId,
    text: cleanText,
    raw_text: payload.raw_text,
    language: payload.language,
    model: payload.model,
    backend: payload.backend,
    duration_ms: payload.duration_ms,
    word_count: cleanText.split(/\s+/).filter(Boolean).length,
    created_at_ms: nowMs,
    created_at: new Date(nowMs).toISOString(),
  };
  writeLocalEntries([entry, ...existing]);
  return entry;
}

export async function deleteHistoryEntry(id: number, mode: HistoryStorageMode): Promise<void> {
  if (mode === 'sqlite') {
    try {
      const res = await fetchWithTimeout(`${getEngineBaseUrl()}/api/history/${id}`, {
        method: 'DELETE',
      });
      if (res.ok) return;
    } catch {
      // Fall through to local cleanup if engine disconnected
    }
  }
  const remaining = readLocalEntries().filter((entry) => entry.id !== id);
  writeLocalEntries(remaining);
}

export async function flushHistoryEntries(
  mode?: HistoryStorageMode,
  olderThanDays?: number
): Promise<{ cleared: number }> {
  let engineCleared = 0;

  // Flush local SQLite engine when active (or when mode is unspecified and engine is reachable)
  if (mode === 'sqlite' || mode === undefined) {
    const qs = olderThanDays !== undefined ? `?older_than_days=${Math.max(0, Math.floor(olderThanDays))}` : '';
    try {
      const res = await fetchWithTimeout(`${getEngineBaseUrl()}/api/history/flush${qs}`, {
        method: 'POST',
      });
      if (res.ok) {
        const data = (await res.json()) as { cleared?: number };
        engineCleared = Number(data.cleared || 0);
      }
    } catch {
      try {
        const res = await fetchWithTimeout(`${getEngineBaseUrl()}/api/history${qs}`, {
          method: 'DELETE',
        });
        if (res.ok) {
          const data = (await res.json()) as { cleared?: number };
          engineCleared = Number(data.cleared || 0);
        }
      } catch {
        // Engine offline; continue to local cleanup
      }
    }
  }

  // Always clear matching browser localStorage entries so nothing lingers offline
  const existing = readLocalEntries();
  let localCleared = 0;
  if (olderThanDays !== undefined) {
    const cutoffMs = Date.now() - Math.max(0, Math.floor(olderThanDays)) * 86_400_000;
    const kept = existing.filter((entry) => entry.created_at_ms >= cutoffMs);
    localCleared = existing.length - kept.length;
    writeLocalEntries(kept);
  } else {
    localCleared = existing.length;
    writeLocalEntries([]);
  }

  return { cleared: mode === 'sqlite' ? engineCleared : Math.max(engineCleared, localCleared) };
}

export async function clearHistoryEntries(mode: HistoryStorageMode): Promise<void> {
  await flushHistoryEntries(mode);
}
