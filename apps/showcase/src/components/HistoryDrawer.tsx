import React, { useCallback, useEffect, useState } from 'react';
import {
  deleteHistoryEntry,
  fetchHistoryPage,
  flushHistoryEntries,
  formatRelativeTimestamp,
  HistoryEntry,
  HistoryStorageMode,
} from '../lib/historyClient';

export interface HistoryDrawerProps {
  rendered: boolean;
  visible: boolean;
  refreshKey: number;
  onClose: () => void;
}

const PAGE_SIZE = 6;

export const HistoryDrawer: React.FC<HistoryDrawerProps> = ({
  rendered,
  visible,
  refreshKey,
  onClose,
}) => {
  const [items, setItems] = useState<HistoryEntry[]>([]);
  const [page, setPage] = useState<number>(1);
  const [total, setTotal] = useState<number>(0);
  const [totalPages, setTotalPages] = useState<number>(0);
  const [hasPrev, setHasPrev] = useState<boolean>(false);
  const [hasNext, setHasNext] = useState<boolean>(false);
  const [storageMode, setStorageMode] = useState<HistoryStorageMode>('local');
  const [searchInput, setSearchInput] = useState<string>('');
  const [debouncedQuery, setDebouncedQuery] = useState<string>('');
  const [loading, setLoading] = useState<boolean>(false);
  const [copiedId, setCopiedId] = useState<number | null>(null);
  const [confirmClear, setConfirmClear] = useState<boolean>(false);
  const [flushNotice, setFlushNotice] = useState<string | null>(null);

  // Debounce search input
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(searchInput.trim());
      setPage(1);
    }, 200);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  // Reset confirmation when drawer closes
  useEffect(() => {
    if (!visible) {
      setConfirmClear(false);
    }
  }, [visible]);

  const loadPage = useCallback(async () => {
    if (!rendered) return;
    setLoading(true);
    try {
      const res = await fetchHistoryPage({
        page,
        pageSize: PAGE_SIZE,
        query: debouncedQuery,
      });
      setItems(res.items);
      setPage(res.page);
      setTotal(res.total);
      setTotalPages(res.total_pages);
      setHasPrev(res.has_prev);
      setHasNext(res.has_next);
      setStorageMode(res.storageMode);
    } finally {
      setLoading(false);
    }
  }, [rendered, page, debouncedQuery]);

  useEffect(() => {
    void loadPage();
  }, [loadPage, refreshKey]);

  if (!rendered) return null;

  const handleCopy = (entry: HistoryEntry) => {
    navigator.clipboard.writeText(entry.text);
    setCopiedId(entry.id);
    window.setTimeout(() => {
      setCopiedId((curr) => (curr === entry.id ? null : curr));
    }, 1500);
  };

  const handleDelete = async (id: number) => {
    await deleteHistoryEntry(id, storageMode);
    await loadPage();
  };

  const handleClear = async () => {
    if (!confirmClear) {
      setConfirmClear(true);
      window.setTimeout(() => setConfirmClear(false), 3500);
      return;
    }
    setConfirmClear(false);
    const { cleared } = await flushHistoryEntries(storageMode);
    setPage(1);
    await loadPage();
    setFlushNotice(`Flushed ${cleared} item${cleared === 1 ? '' : 's'} ✓`);
    window.setTimeout(() => setFlushNotice(null), 2500);
  };

  return (
    <div
      className="fixed inset-0 z-50 overflow-hidden"
      role="dialog"
      aria-modal="true"
      aria-label="Dictation History"
    >
      {/* Backdrop overlay */}
      <div
        className={`fixed inset-0 bg-[#251C17]/45 backdrop-blur-xs transition-opacity duration-300 ease-out cursor-pointer ${
          visible ? 'opacity-100' : 'opacity-0'
        }`}
        onClick={onClose}
      />

      {/* Sliding Drawer Container */}
      <div className="fixed inset-y-0 right-0 max-w-full flex pl-6 sm:pl-10 pointer-events-none">
        <div
          className={`pointer-events-auto w-screen max-w-md bg-[#F7F3EA] border-l border-[#D7C3AF] shadow-[-16px_0_40px_rgba(37,28,23,0.18)] p-6 md:p-8 flex flex-col justify-between overflow-y-auto space-y-5 transition-transform duration-300 ease-[cubic-bezier(0.16,1,0.3,1)] transform ${
            visible ? 'translate-x-0' : 'translate-x-full'
          }`}
        >
          {/* Drawer Header */}
          <div className="space-y-4">
            <div className="flex items-center justify-between border-b border-[#D7C3AF]/80 pb-4">
              <div className="flex items-center gap-2.5">
                <div className="w-8 h-8 rounded-full bg-[#FAF6EE] border border-[#D7C3AF] text-[#C23B22] flex items-center justify-center shadow-xs select-none">
                  <svg
                    className="w-4 h-4"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <path d="M3 12a9 9 0 1 0 3-6.7L3 8" />
                    <path d="M3 3v5h5" />
                    <path d="M12 7v5l3 2" />
                  </svg>
                </div>
                <div>
                  <div className="flex items-center gap-2">
                    <h3 className="font-serif italic font-medium text-lg text-[#251C17] leading-tight">
                      History
                    </h3>
                    <span className="text-[10px] font-mono px-2 py-0.5 rounded-full bg-[#EFE7DC] text-[#594A42] border border-[#D7C3AF]">
                      {total}
                    </span>
                  </div>
                  <p className="text-[10px] font-mono text-[#8C776E]">
                    {storageMode === 'sqlite'
                      ? 'Local SQLite WAL · On-Device'
                      : 'Browser Local Storage · On-Device'}
                  </p>
                </div>
              </div>

              <button
                type="button"
                onClick={onClose}
                className="w-8 h-8 rounded-full border border-[#D7C3AF] flex items-center justify-center text-[#8C776E] hover:text-[#C23B22] hover:border-[#C23B22] bg-[#FAF6EE] transition-colors cursor-pointer"
                title="Close History (Esc)"
                aria-label="Close History"
              >
                ✕
              </button>
            </div>

            {/* Search bar */}
            <div className="relative">
              <input
                type="text"
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder="Search what you said..."
                className="w-full rounded-xl border border-[#D7C3AF] bg-[#FAF6EE] px-3.5 py-2 pr-8 text-xs text-[#251C17] placeholder:text-[#8C776E] focus:outline-none focus:border-[#C23B22]"
                aria-label="Search dictation history"
              />
              {searchInput && (
                <button
                  type="button"
                  onClick={() => setSearchInput('')}
                  className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-[#8C776E] hover:text-[#C23B22] cursor-pointer"
                  aria-label="Clear search"
                >
                  ✕
                </button>
              )}
            </div>

            {/* Entries List */}
            <div className="space-y-2.5 min-h-[260px]">
              {loading && items.length === 0 ? (
                <div className="py-12 text-center text-xs font-mono text-[#8C776E]">
                  Loading dictation history...
                </div>
              ) : items.length === 0 ? (
                <div className="paper-card rounded-2xl p-8 text-center space-y-1.5 border border-[#D7C3AF]/80 bg-[#FAF6EE]">
                  <p className="font-serif italic text-sm text-[#594A42]">
                    {debouncedQuery
                      ? `No matching utterances for "${debouncedQuery}"`
                      : 'No spoken history yet'}
                  </p>
                  <p className="text-[11px] text-[#8C776E]">
                    {debouncedQuery
                      ? 'Try a different keyword or clear the search filter.'
                      : 'Tap the warm seal orb and speak — every finalized utterance appears here.'}
                  </p>
                </div>
              ) : (
                items.map((entry) => (
                  <div
                    key={entry.id}
                    className="rounded-2xl border border-[#D7C3AF] bg-[#FAF6EE] hover:bg-[#EFE7DC]/60 transition-colors p-3.5 space-y-2 shadow-2xs"
                  >
                    <p className="text-xs text-[#251C17] leading-relaxed whitespace-pre-wrap break-words">
                      {entry.text}
                    </p>
                    <div className="flex items-center justify-between gap-2 pt-1 border-t border-[#D7C3AF]/50">
                      <span className="text-[10px] font-mono text-[#8C776E] truncate">
                        {formatRelativeTimestamp(entry.created_at_ms)}
                        {entry.model ? ` · ${entry.model}` : ''}
                        {entry.language ? ` · ${entry.language}` : ''}
                      </span>
                      <div className="flex items-center gap-1.5 shrink-0">
                        <button
                          type="button"
                          onClick={() => handleCopy(entry)}
                          className={`text-[10px] font-mono px-2 py-0.5 rounded-lg border transition-colors cursor-pointer ${
                            copiedId === entry.id
                              ? 'border-[#2E7D32] text-[#2E7D32] bg-[#FAF6EE]'
                              : 'border-[#D7C3AF] text-[#594A42] hover:border-[#C23B22] hover:text-[#C23B22] bg-[#FAF6EE]'
                          }`}
                        >
                          {copiedId === entry.id ? 'Copied ✓' : 'Copy'}
                        </button>
                        <button
                          type="button"
                          onClick={() => void handleDelete(entry.id)}
                          className="text-[10px] px-1.5 py-0.5 rounded-lg text-[#8C776E] hover:text-[#C23B22] transition-colors cursor-pointer"
                          title="Delete entry"
                          aria-label="Delete entry"
                        >
                          ✕
                        </button>
                      </div>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>

          {/* Pagination & Footer */}
          <div className="space-y-3 pt-3 border-t border-[#D7C3AF]/80">
            <div className="flex items-center justify-between">
              <button
                type="button"
                disabled={!hasPrev || loading}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                className="px-3 py-1.5 rounded-xl border border-[#D7C3AF] bg-[#FAF6EE] text-xs font-mono text-[#594A42] hover:border-[#C23B22] hover:text-[#C23B22] disabled:opacity-40 disabled:cursor-not-allowed transition-colors cursor-pointer"
              >
                ‹ Prev
              </button>
              <span className="text-xs font-mono text-[#736056]">
                Page {page} / {Math.max(1, totalPages)}
              </span>
              <button
                type="button"
                disabled={!hasNext || loading}
                onClick={() => setPage((p) => p + 1)}
                className="px-3 py-1.5 rounded-xl border border-[#D7C3AF] bg-[#FAF6EE] text-xs font-mono text-[#594A42] hover:border-[#C23B22] hover:text-[#C23B22] disabled:opacity-40 disabled:cursor-not-allowed transition-colors cursor-pointer"
              >
                Next ›
              </button>
            </div>

            {flushNotice && (
              <div className="rounded-xl border border-[#2E7D32]/30 bg-[#FAF6EE] px-3 py-1.5 text-[11px] font-mono text-[#2E7D32] text-center">
                {flushNotice}
              </div>
            )}

            <div className="flex items-center justify-between text-xs font-mono">
              <button
                type="button"
                disabled={total === 0}
                onClick={() => void handleClear()}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
                  confirmClear
                    ? 'border-[#C23B22] bg-[#FCEBE9] text-[#C23B22] font-semibold'
                    : 'border-[#D7C3AF] bg-[#FAF6EE] text-[#736056] hover:border-[#C23B22] hover:text-[#C23B22]'
                }`}
                title="Permanently flush all spoken dictation history"
              >
                <svg
                  className="w-3.5 h-3.5"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <path d="M3 6h18" />
                  <path d="M8 6V4h8v2" />
                  <path d="M19 6l-1 14H6L5 6" />
                </svg>
                <span>{confirmClear ? 'Confirm Flush?' : 'Flush History'}</span>
              </button>

              <button
                type="button"
                onClick={onClose}
                className="px-4 py-1.5 rounded-xl bg-[#251C17] text-[#FAF5EB] font-sans hover:bg-[#3A2D25] transition-colors cursor-pointer"
              >
                Done
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
