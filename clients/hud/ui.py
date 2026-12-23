"""Tkinter Floating HUD UI component: Always-on-top pill widget and settings drawer."""

import ctypes
import json
import logging
import math
import os
import queue
import sys
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog
from typing import Any, Callable, Dict, Optional

from .apps import find_brainito, open_path
from .audio import AudioRecorder
from .config import (
    AVAILABLE_LANGUAGES,
    COMPACT_GRIP_WIDTH,
    COMPACT_TOGGLE_DEBOUNCE_MS,
    DEFAULT_HOTKEY,
    DEFAULT_HOTKEY_LABEL,
    EXPANDED_HEIGHT,
    HISTORY_PAGE_SIZE,
    INK_HOLD_STEPS,
    INK_STROKE_STEPS,
    INK_TICK_MS,
    IS_WINDOWS,
    ORB_INK_HEIGHT,
    ORB_SIZE,
    PILL_HEIGHT,
    PILL_WIDTH,
    SETTINGS_DIR,
    SETTINGS_FILE,
    THEME,
    VERSION,
    WINDOWS_APP_USER_MODEL_ID,
    get_asset_path,
)
from .hardware import get_system_specs, own_memory_mb
from .history import HistoryEntry, HistoryStore, format_relative_time
from .input import HotkeyListener, TextInjector
from .models import AVAILABLE_MODELS, check_is_cached, get_model_compatibility, models_dir, use_models_dir
from .samples import MAX_SAMPLES, SampleStore, play, stop_playing
from .transcriber import TranscriptionClient
from .handsfree import HandsFreeListener
from .window import minimize_window, show_in_taskbar

logger = logging.getLogger("yapper.hud.ui")

HISTORY_SEARCH_PLACEHOLDER = "Search what you said..."
HISTORY_PREVIEW_LIMIT = 96
CLEANUP_MODES = {
    "Automatic": "auto",
    "Off": "off",
    "Offline rules": "rules",
    "Local (SyntheticBrain / Ollama)": "local_llm",
}
CLEANUP_HINTS = {
    "auto": "The engine decides: a cloud model if you set one up, otherwise the offline rules.",
    "off": "Types exactly what was heard.",
    "rules": "Removes filler words and fixes capitals and punctuation. Nothing leaves this computer.",
    "local_llm": "An AI model on this computer rewrites the text into clean sentences.",
}
SETTINGS_TABS = ("Speech", "Cleanup", "Words", "Hands-free", "Tests")
SETTINGS_HEIGHT = EXPANDED_HEIGHT + 130
# Ollama frees an unused model after five minutes; say so slightly early rather than promise a fast answer.
AI_READY_SECONDS = 290


def ink_stroke_points(steps_done: int) -> list[float]:
    """Flat x, y list of the handwriting stroke drawn under the orb, written up to ``steps_done``.

    The stroke is a small cursive-like wave across the orb's width, below the circle.
    """
    steps_done = max(0, min(steps_done, INK_STROKE_STEPS))
    left, right, baseline = 3.0, ORB_SIZE - 3.0, ORB_SIZE + 6.0
    points: list[float] = []
    for i in range(steps_done + 1):
        x = left + (right - left) * i / INK_STROKE_STEPS
        points += [x, baseline + 2.2 * math.sin((x - left) * 0.9)]
    return points


def bind_hover(widget: tk.Widget, normal_bg: str, hover_bg: str, normal_fg: Optional[str] = None, hover_fg: Optional[str] = None) -> None:
    """Helper to bind DRY hover styling across UI elements."""
    def _enter(e):
        cfg = {"bg": hover_bg}
        if hover_fg:
            cfg["fg"] = hover_fg
        try:
            widget.config(**cfg)
        except Exception:
            pass

    def _leave(e):
        cfg = {"bg": normal_bg}
        if normal_fg:
            cfg["fg"] = normal_fg
        try:
            widget.config(**cfg)
        except Exception:
            pass

    widget.bind("<Enter>", _enter)
    widget.bind("<Leave>", _leave)


class YapperDesktopHUD:
    """Floating Desktop Voice Widget with expandable Settings Drawer & Model Picker."""

    def __init__(self) -> None:
        if IS_WINDOWS:
            try:
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_USER_MODEL_ID)
            except Exception:
                pass

        self.root = tk.Tk()
        self.root.title("Yapper Voice HUD")
        self._app_icon_photo: Optional[tk.PhotoImage] = None
        self._apply_window_icon()

        # Window styling: Borderless, always-on-top floating pill
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        # Borderless windows have no taskbar button on Windows unless we ask for one.
        self.root.after(0, self._show_in_taskbar)

        # Core subsystems
        self.recorder = AudioRecorder()
        self.injector = TextInjector()
        self.transcriber = TranscriptionClient()
        self.history_store = HistoryStore()
        self.system_specs = get_system_specs()

        # Load persisted preferences
        saved = self._load_settings()
        self.current_model = saved.get("model", "tiny.en")
        self.current_language = saved.get("language", "en")
        self.current_cleanup = saved.get("cleanup", "auto")
        if self.current_cleanup not in CLEANUP_MODES.values():
            self.current_cleanup = "auto"
        self._cleanup_probe_generation = 0
        self.current_vocabulary = str(saved.get("vocabulary", ""))[:512]
        self.use_context = bool(saved.get("use_context", False))
        self.handsfree: Optional[HandsFreeListener] = None
        self.brainito_app = str(saved.get("brainito_app") or "")
        self.save_recordings = saved.get("save_recordings") is True
        self.samples = SampleStore()
        self._correcting_ms: Optional[int] = None  # history entry whose text is being corrected
        self._playing_ms: Optional[int] = None
        self.ai_state = ""  # cleanup model: "loading", "ready", "asleep", "unavailable" or "" when not used
        self._ai_loading_since = 0.0
        self._ai_ready_generation = 0
        self._stop_pending = False  # stop was pressed; the end of the last word is still arriving
        self._idle_notice = ""
        self._samples_delete_confirm = False
        self.models_folder = str(saved.get("models_dir") or "")
        if self.models_folder:
            try:
                use_models_dir(self.models_folder)
            except OSError as exc:  # e.g. an unplugged drive: keep the choice, use the default for now
                logger.warning("Models folder is not available, using the default: %s", exc)
        self.is_settings_open = False
        self.is_history_open = False
        self.is_compact = False
        self._is_inking = False
        self._ink_step = 0
        self._ink_after_id: Optional[str] = None
        self._compact_packed: list[tuple[tk.Widget, dict]] = []
        self._compact_toggled_at: Optional[int] = None
        self.history_page = 1
        self.history_query = ""
        self._history_total = 0
        self._history_has_prev = False
        self._history_has_next = False
        self._history_search_after_id: Optional[str] = None
        self._history_search_placeholder_active = False
        self._expanded_history_ids: set[int] = set()
        self._history_clear_confirm = False
        self._history_clear_reset_id: Optional[str] = None
        self._settings_flush_confirm = False
        self._settings_flush_reset_id: Optional[str] = None
        self.is_model_ready = False
        self._pulse_state = False
        self.downloading_models: Dict[str, str] = {}
        self.card_widgets: Dict[str, Dict[str, Any]] = {}

        # Screen positioning: Start in top-right corner of primary monitor
        screen_w = self.root.winfo_screenwidth()
        pos_x = screen_w - PILL_WIDTH - 30
        pos_y = 50
        self.root.geometry(f"{PILL_WIDTH}x{PILL_HEIGHT}+{pos_x}+{pos_y}")

        # Dragging coordinates state
        self._drag_start_x = 0
        self._drag_start_y = 0

        # Thread-safe GUI queue
        self._gui_queue: queue.Queue = queue.Queue()
        self._poll_gui_queue()

        # Visual layout construction
        self._build_ui()
        self._bind_drag_events()

        # Bind keyboard shortcuts on the widget
        self.root.bind("<Escape>", self._on_escape_pressed)

        # Global hotkey listener
        self.hotkey_listener = HotkeyListener(
            hotkey_str=DEFAULT_HOTKEY,
            on_triggered=lambda: self.root.after(0, self.toggle_recording),
        )
        self.hotkey_listener.start()

        # Asynchronous model verification & pre-warming
        threading.Thread(target=self._prewarm_model_pipeline, daemon=True).start()

    # -------------------------------------------------------------------------
    # Application Icon Setup
    # -------------------------------------------------------------------------
    def _apply_window_icon(self) -> None:
        """Apply Yapper's pixel mouth application icon to the Tk window and dialogs."""
        if IS_WINDOWS:
            ico_path = get_asset_path("yapper.ico")
            if ico_path.is_file():
                try:
                    self.root.iconbitmap(default=str(ico_path))
                except Exception as e:
                    logger.debug("Could not apply Windows .ico bitmap: %s", e)

        png_path = get_asset_path("yapper.png")
        if png_path.is_file():
            try:
                self._app_icon_photo = tk.PhotoImage(file=str(png_path))
                self.root.iconphoto(True, self._app_icon_photo)
            except Exception as e:
                logger.debug("Could not apply .png window icon: %s", e)

    # -------------------------------------------------------------------------
    # Thread-Safe UI Queue Dispatcher
    # -------------------------------------------------------------------------
    def _run_on_ui(self, callback: Callable[[], None]) -> None:
        """Thread-safe dispatch to the Tkinter GUI main thread via queue."""
        self._gui_queue.put(callback)

    def _poll_gui_queue(self) -> None:
        """Drain GUI callbacks on the main thread every 30ms."""
        while not self._gui_queue.empty():
            try:
                fn = self._gui_queue.get_nowait()
                fn()
            except Exception as e:
                logger.error("GUI queue execution error: %s", e)
        if self.root and self.root.winfo_exists():
            try:
                self.root.after(30, self._poll_gui_queue)
            except Exception:
                pass

    # -------------------------------------------------------------------------
    # Settings Persistence
    # -------------------------------------------------------------------------
    def _load_settings(self) -> dict:
        try:
            if SETTINGS_FILE.exists():
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception as e:
            logger.warning("Could not read HUD settings: %s", e)
        return {"model": "tiny.en", "language": "en"}

    def _save_settings(self) -> None:
        try:
            SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "model": self.current_model,
                    "language": self.current_language,
                    "cleanup": self.current_cleanup,
                    "vocabulary": self.current_vocabulary,
                    "use_context": self.use_context,
                    "save_recordings": self.save_recordings,
                    "models_dir": self.models_folder,
                    "brainito_app": self.brainito_app,
                }, f, indent=2)
        except Exception as e:
            logger.warning("Could not save HUD settings: %s", e)

    # -------------------------------------------------------------------------
    # UI Layout Construction
    # -------------------------------------------------------------------------
    def _build_ui(self) -> None:
        """Construct the tactile warm paper pill widget."""
        # Main outer container with subtle border
        self.container = tk.Frame(
            self.root,
            bg=THEME["bg_container"],
            padx=2,
            pady=2,
            cursor="fleur",
        )
        self.container.pack(fill="both", expand=True)

        # Left edge grip: double-click collapses the pill to just the record orb (and back)
        self.edge_grip = tk.Canvas(
            self.container,
            width=COMPACT_GRIP_WIDTH,
            bg=THEME["bg_card"],
            highlightthickness=0,
            cursor="sb_h_double_arrow",
        )
        self.edge_grip.pack(side="left", fill="y")
        self._draw_edge_grip(THEME["bg_card"])
        self.edge_grip.bind("<Configure>", lambda e: self._draw_edge_grip(self.edge_grip.cget("bg")))
        self.edge_grip.bind("<Double-Button-1>", self._on_edge_grip_double_click)
        self.edge_grip.bind("<Enter>", lambda e: self._draw_edge_grip(THEME["bg_card_hover"]))
        self.edge_grip.bind("<Leave>", lambda e: self._draw_edge_grip(THEME["bg_card"]))

        # Inner paper card
        self.card = tk.Frame(
            self.container,
            bg=THEME["bg_card"],
            padx=12,
            pady=8,
        )
        self.card.pack(fill="both", expand=True)

        # Left: Interactive Red Wax Seal Voice Orb Button & Indicator
        self.orb_btn = tk.Canvas(
            self.card,
            width=ORB_SIZE,
            height=ORB_SIZE,
            bg=THEME["bg_card"],
            highlightthickness=0,
            cursor="hand2",
        )
        self.orb_btn.pack(side="left", padx=(0, 10))
        self.orb_circle = self.orb_btn.create_oval(
            3, 3, 23, 23,
            fill=THEME["accent_amber"],
            outline=THEME["accent_amber_border"],
            width=1.5,
        )
        # Inner stop square icon (visible only while recording)
        self.orb_stop_icon = self.orb_btn.create_rectangle(
            9, 9, 17, 17,
            fill=THEME["bg_card"],
            outline="",
            state="hidden",
        )
        self.orb_btn.bind("<Button-1>", lambda e: self.toggle_recording())

        def _on_orb_enter(e):
            if self.is_model_ready and not self.recorder.is_recording:
                self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_red_hover"], outline=THEME["accent_red"])

        def _on_orb_leave(e):
            if self.is_model_ready and not self.recorder.is_recording:
                self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_red"], outline=THEME["accent_red_border"])

        self.orb_btn.bind("<Enter>", _on_orb_enter)
        self.orb_btn.bind("<Leave>", _on_orb_leave)

        # Right control buttons: Close (✕), Settings (⚙), History (↺), Cancel (hidden until recording)
        # Pack fixed-width right controls before expanding center text so icons never clip.
        self.close_btn = tk.Label(
            self.card,
            text="✕",
            font=("Segoe UI", 9),
            fg=THEME["text_subtle"],
            bg=THEME["bg_card"],
            cursor="hand2",
            padx=3,
            pady=1,
        )
        self.close_btn.pack(side="right", padx=(2, 0))
        self.close_btn.bind("<Button-1>", lambda e: self.quit_app())
        bind_hover(self.close_btn, THEME["bg_card"], THEME["bg_card"], THEME["text_subtle"], THEME["accent_red"])

        # Minimize button (—), left of Close
        self.minimize_btn = tk.Label(
            self.card,
            text="—",
            font=("Segoe UI", 9),
            fg=THEME["text_subtle"],
            bg=THEME["bg_card"],
            cursor="hand2",
            padx=3,
            pady=1,
        )
        self.minimize_btn.pack(side="right", padx=(2, 0))
        self.minimize_btn.bind("<Button-1>", lambda e: self.minimize_app())
        bind_hover(self.minimize_btn, THEME["bg_card"], THEME["bg_card_hover"], THEME["text_subtle"], THEME["text_primary"])

        # Settings button (gear icon ⚙)
        self.settings_btn = tk.Label(
            self.card,
            text="⚙",
            font=("Segoe UI", 11),
            fg=THEME["text_subtle"],
            bg=THEME["bg_card"],
            cursor="hand2",
            padx=3,
            pady=1,
        )
        self.settings_btn.pack(side="right", padx=(2, 2))
        self.settings_btn.bind("<Button-1>", lambda e: self.toggle_settings())

        def _on_settings_enter(e):
            if not self.is_settings_open:
                self.settings_btn.config(fg=THEME["text_primary"], bg=THEME["bg_card_hover"])

        def _on_settings_leave(e):
            if not self.is_settings_open:
                self.settings_btn.config(fg=THEME["text_subtle"], bg=THEME["bg_card"])

        self.settings_btn.bind("<Enter>", _on_settings_enter)
        self.settings_btn.bind("<Leave>", _on_settings_leave)

        # History icon-only button (directly next to Settings ⚙)
        self.history_btn = tk.Canvas(
            self.card,
            width=22,
            height=22,
            bg=THEME["bg_card"],
            highlightthickness=0,
            cursor="hand2",
        )
        self.history_btn.pack(side="right", padx=(2, 2))
        self._draw_history_icon(THEME["text_subtle"], THEME["bg_card"])
        self.history_btn.bind("<Button-1>", lambda e: self.toggle_history())

        def _on_history_enter(e):
            if not self.is_history_open:
                self._draw_history_icon(THEME["text_primary"], THEME["bg_card_hover"])

        def _on_history_leave(e):
            if not self.is_history_open:
                self._draw_history_icon(THEME["text_subtle"], THEME["bg_card"])

        self.history_btn.bind("<Enter>", _on_history_enter)
        self.history_btn.bind("<Leave>", _on_history_leave)

        # Cancel recording button (visible only while recording)
        self.cancel_btn = tk.Label(
            self.card,
            text="Cancel",
            font=("Segoe UI", 8),
            fg=THEME["text_muted"],
            bg=THEME["bg_card"],
            activebackground=THEME["btn_cancel_hover_bg"],
            activeforeground=THEME["accent_red"],
            cursor="hand2",
            padx=5,
            pady=1,
            relief="flat",
        )
        self.cancel_btn.bind("<Button-1>", lambda e: self.cancel_recording())
        bind_hover(self.cancel_btn, THEME["bg_card"], THEME["btn_cancel_hover_bg"], THEME["text_muted"], THEME["accent_red"])

        # Center: Status text (packed after fixed icons so it fills remaining space without squishing icons)
        self.text_frame = tk.Frame(self.card, bg=THEME["bg_card"])
        self.text_frame.pack(side="left", fill="both", expand=True)

        self.title_label = tk.Label(
            self.text_frame,
            text="Yapper",
            font=("Segoe UI", 10, "bold"),
            fg=THEME["text_primary"],
            bg=THEME["bg_card"],
            anchor="w",
        )
        self.title_label.pack(anchor="w")

        self.status_label = tk.Label(
            self.text_frame,
            text="Loading AI model...",
            font=("Segoe UI", 8),
            fg=THEME["text_muted"],
            bg=THEME["bg_card"],
            anchor="w",
        )
        self.status_label.pack(anchor="w")

        # Drawer divider & drawers (inside container, below pill)
        self.drawer_divider = tk.Frame(self.container, bg=THEME["border_subtle"], height=1)

        self.settings_drawer = tk.Frame(
            self.container,
            bg=THEME["bg_card"],
            padx=10,
            pady=8,
        )
        self._build_settings_drawer_content()

        self.history_drawer = tk.Frame(
            self.container,
            bg=THEME["bg_card"],
            padx=10,
            pady=8,
        )
        self._build_history_drawer_content()

    def _draw_history_icon(self, stroke_color: str, bg_color: str) -> None:
        """Render a crisp vector counterclockwise clock history icon (no text)."""
        self.history_btn.config(bg=bg_color)
        self.history_btn.delete("all")
        # Open circular arc (counterclockwise sweep)
        self.history_btn.create_arc(
            4, 4, 18, 18,
            start=150,
            extent=-295,
            style="arc",
            outline=stroke_color,
            width=1.6,
        )
        # Counterclockwise arrowhead at top-left
        self.history_btn.create_line(4, 5, 4, 9, fill=stroke_color, width=1.6, capstyle="round")
        self.history_btn.create_line(4, 9, 8, 9, fill=stroke_color, width=1.6, capstyle="round")
        # Clock hands
        self.history_btn.create_line(11, 7, 11, 11, fill=stroke_color, width=1.5, capstyle="round")
        self.history_btn.create_line(11, 11, 14, 13, fill=stroke_color, width=1.5, capstyle="round")

    def _build_settings_drawer_content(self) -> None:
        """Construct drawer interior: header, hardware banner, models list, language selector, footer."""
        # 1. Header Row
        header_frame = tk.Frame(self.settings_drawer, bg=THEME["bg_card"])
        header_frame.pack(fill="x", pady=(0, 4))

        hdr_lbl = tk.Label(
            header_frame,
            text=f"SETTINGS  \u00b7  v{VERSION}",
            font=("Segoe UI", 8, "bold"),
            fg=THEME["text_subtle"],
            bg=THEME["bg_card"],
        )
        hdr_lbl.pack(side="left")

        collapse_btn = tk.Label(
            header_frame,
            text="▲ Hide",
            font=("Segoe UI", 8),
            fg=THEME["text_muted"],
            bg=THEME["bg_card"],
            cursor="hand2",
            padx=4,
        )
        collapse_btn.pack(side="right")
        collapse_btn.bind("<Button-1>", lambda e: self.close_settings())
        bind_hover(collapse_btn, THEME["bg_card"], THEME["bg_card"], THEME["text_muted"], THEME["accent_red"])

        # 2. Tabs: one page per topic
        tab_bar = tk.Frame(self.settings_drawer, bg=THEME["bg_card"])
        tab_bar.pack(fill="x", pady=(0, 6))
        self.settings_pages: Dict[str, tk.Frame] = {}
        self.settings_tab_btns: Dict[str, tk.Label] = {}
        page_area = tk.Frame(self.settings_drawer, bg=THEME["bg_card"])
        for name in SETTINGS_TABS:
            tab = tk.Label(tab_bar, text=name, font=("Segoe UI", 8, "bold"), cursor="hand2", pady=3)
            tab.pack(side="left", fill="x", expand=True, padx=1)
            tab.bind("<Button-1>", lambda e, n=name: self.show_settings_tab(n))
            self.settings_tab_btns[name] = tab
            self.settings_pages[name] = tk.Frame(page_area, bg=THEME["bg_card"])
        self._build_speech_page(self.settings_pages["Speech"])
        self._build_cleanup_page(self.settings_pages["Cleanup"])
        self._build_words_page(self.settings_pages["Words"])
        self._build_handsfree_page(self.settings_pages["Hands-free"])
        self._build_tests_page(self.settings_pages["Tests"])

        # 3. Footer Row with Privacy note, Flush History & Done button (packed first: it is always visible)
        footer_frame = tk.Frame(self.settings_drawer, bg=THEME["bg_card"])
        footer_frame.pack(fill="x", side="bottom")
        page_area.pack(fill="both", expand=True, pady=(0, 6))
        self.show_settings_tab(SETTINGS_TABS[0])

        tk.Label(
            footer_frame,
            text="Local or cloud processing",
            font=("Segoe UI", 7, "italic"),
            fg=THEME["text_subtle"],
            bg=THEME["bg_card"],
        ).pack(side="left")

        done_btn = tk.Label(
            footer_frame,
            text="Done",
            font=("Segoe UI", 8, "bold"),
            fg=THEME["bg_card"],
            bg=THEME["text_primary"],
            cursor="hand2",
            padx=10,
            pady=2,
        )
        done_btn.pack(side="right")
        done_btn.bind("<Button-1>", lambda e: self.close_settings())
        bind_hover(done_btn, THEME["text_primary"], THEME["accent_red"])

        self.settings_flush_btn = tk.Label(
            footer_frame,
            text="Flush History",
            font=("Segoe UI", 7, "bold"),
            fg=THEME["text_muted"],
            bg=THEME["bg_card"],
            relief="solid",
            bd=1,
            cursor="hand2",
            padx=6,
            pady=2,
        )
        self.settings_flush_btn.pack(side="right", padx=(0, 6))
        self.settings_flush_btn.bind("<Button-1>", lambda e: self._on_settings_flush_clicked())

    def show_settings_tab(self, name: str) -> None:
        for other, page in self.settings_pages.items():
            page.pack_forget()
            self.settings_tab_btns[other].config(bg=THEME["bg_banner"], fg=THEME["text_muted"])
        self.settings_pages[name].pack(fill="both", expand=True)
        self.settings_tab_btns[name].config(bg=THEME["text_primary"], fg=THEME["bg_card"])
        if name == "Cleanup":
            self._sync_memory()
            self._refresh_shared_models()
        if name == "Tests":
            self._sync_samples()
        if name == "Hands-free":
            self._refresh_handsfree_setup()

    def _hint(self, page: tk.Frame, text: str) -> tk.Label:
        label = tk.Label(
            page, text=text, font=("Segoe UI", 8), fg=THEME["text_muted"], bg=THEME["bg_card"],
            anchor="w", justify="left", wraplength=310,
        )
        label.pack(fill="x", pady=(0, 6))
        return label

    def _small_button(self, parent: tk.Frame, text: str, command: Callable[[], None]) -> tk.Label:
        button = tk.Label(
            parent, text=text, font=("Segoe UI", 8, "bold"), fg=THEME["text_primary"], bg=THEME["btn_uninstalled_bg"],
            cursor="hand2", padx=8, pady=2,
        )
        button.bind("<Button-1>", lambda e: command())
        bind_hover(button, THEME["btn_uninstalled_bg"], THEME["btn_uninstalled_hover"])
        return button

    def _build_speech_page(self, page: tk.Frame) -> None:
        """Speech-to-text: hardware, Whisper models, where they are stored, spoken language."""
        # 2. System Hardware Specs Banner
        hw_frame = tk.Frame(page, bg=THEME["bg_banner"], bd=1, relief="solid", padx=8, pady=4)
        hw_frame.pack(fill="x", pady=(0, 6))

        ram_val = self.system_specs.get("ram_gb", 8.0)
        vram_val = self.system_specs.get("vram_gb")
        gpu_name = self.system_specs.get("gpu_name")
        is_unified = self.system_specs.get("is_unified", False)
        os_val = self.system_specs.get("os_name", "PC")

        if is_unified:
            vram_title = f"🎮 Unified VRAM: {ram_val:.1f} GB (Apple Silicon High-Bandwidth)"
            vram_color = THEME["accent_green"]
        elif vram_val and gpu_name:
            gpu_short = gpu_name.replace("GeForce ", "").replace("Graphics", "").strip()
            vram_title = f"🎮 Dedicated VRAM: {vram_val:.1f} GB ({gpu_short})"
            vram_color = THEME["accent_green"] if vram_val >= 3.0 else THEME["accent_amber_border"]
        elif vram_val:
            vram_title = f"🎮 Dedicated VRAM: {vram_val:.1f} GB"
            vram_color = THEME["accent_green"] if vram_val >= 3.0 else THEME["accent_amber_border"]
        else:
            vram_title = "🎮 GPU VRAM: Integrated / Shared (CPU Mode)"
            vram_color = THEME["text_muted"]

        tk.Label(
            hw_frame,
            text=vram_title,
            font=("Segoe UI", 8, "bold"),
            fg=vram_color,
            bg=THEME["bg_banner"],
            anchor="w",
        ).pack(fill="x")

        tk.Label(
            hw_frame,
            text=f"💻 System RAM: {ram_val:.1f} GB ({os_val}) · Local AI Ready",
            font=("Segoe UI", 7, "bold"),
            fg="#3D3028",
            bg=THEME["bg_banner"],
            anchor="w",
        ).pack(fill="x")

        tk.Label(
            hw_frame,
            text="⚡ Compatibility & GPU acceleration calculated for each model:",
            font=("Segoe UI", 7),
            fg=THEME["text_muted"],
            bg=THEME["bg_banner"],
            anchor="w",
        ).pack(fill="x")

        # 3. Scrollable Models List
        list_outer = tk.Frame(page, bg=THEME["bg_card"])
        list_outer.pack(fill="both", expand=True, pady=(0, 6))

        self.models_canvas = tk.Canvas(list_outer, bg=THEME["bg_card"], highlightthickness=0, height=170)
        self.models_scrollbar = tk.Scrollbar(list_outer, orient="vertical", command=self.models_canvas.yview)
        self.models_content = tk.Frame(self.models_canvas, bg=THEME["bg_card"])

        self.models_content.bind(
            "<Configure>",
            lambda e: self.models_canvas.configure(scrollregion=self.models_canvas.bbox("all")),
        )
        self.models_canvas.create_window((0, 0), window=self.models_content, anchor="nw", width=312)
        self.models_canvas.configure(yscrollcommand=self.models_scrollbar.set)

        self.models_canvas.pack(side="left", fill="both", expand=True)
        self.models_scrollbar.pack(side="right", fill="y")

        def _on_mousewheel(event):
            delta = -1 * int(event.delta / 120) if event.delta else (1 if event.num == 5 else -1)
            self.models_canvas.yview_scroll(delta, "units")

        self.models_canvas.bind("<MouseWheel>", _on_mousewheel)
        self.models_content.bind("<MouseWheel>", _on_mousewheel)

        self._build_model_cards(_on_mousewheel)

        # 4. Spoken Language Selector Row
        lang_frame = tk.Frame(page, bg=THEME["bg_card"])
        lang_frame.pack(fill="x", pady=(0, 6))

        tk.Label(
            lang_frame,
            text="Spoken Language:",
            font=("Segoe UI", 8),
            fg=THEME["text_secondary"],
            bg=THEME["bg_card"],
        ).pack(side="left", padx=(0, 6))

        curr_lang_label = AVAILABLE_LANGUAGES[0][0]
        for lbl, key in AVAILABLE_LANGUAGES:
            if key == self.current_language:
                curr_lang_label = lbl
                break

        self.lang_var = tk.StringVar(value=curr_lang_label)
        self.lang_menu = tk.OptionMenu(
            lang_frame,
            self.lang_var,
            *[lbl for lbl, _ in AVAILABLE_LANGUAGES],
            command=self._on_lang_menu_changed,
        )
        self.lang_menu.config(
            bg=THEME["bg_card"],
            fg=THEME["text_primary"],
            activebackground=THEME["bg_card_hover"],
            activeforeground=THEME["accent_red"],
            relief="solid",
            bd=1,
            highlightthickness=0,
            font=("Segoe UI", 8),
            anchor="w",
        )
        self.lang_menu["menu"].config(
            bg=THEME["bg_card"],
            fg=THEME["text_primary"],
            activebackground=THEME["accent_red"],
            activeforeground=THEME["bg_card"],
            font=("Segoe UI", 8),
        )
        self.lang_menu.pack(side="right", fill="x", expand=True)

        # 5. Where models are downloaded
        self.models_dir_label = tk.Label(
            page, text="", font=("Segoe UI", 7), fg=THEME["text_secondary"], bg=THEME["bg_card"],
            anchor="w", justify="left", wraplength=310,
        )
        self.models_dir_label.pack(fill="x")
        folder_row = tk.Frame(page, bg=THEME["bg_card"])
        folder_row.pack(fill="x", pady=(2, 0))
        self._small_button(folder_row, "Change folder...", self._choose_models_folder).pack(side="left")
        self._small_button(folder_row, "Open folder", self._open_models_folder).pack(side="left", padx=6)
        self._small_button(folder_row, "Use default", lambda: self._set_models_folder("")).pack(side="left")
        self._sync_models_folder_label()

    def _build_cleanup_page(self, page: tk.Frame) -> None:
        """What happens to the text after transcription, and where its AI models come from."""
        self._hint(page, "What Yapper does with your words after hearing them, before typing.")
        cleanup_frame = tk.Frame(page, bg=THEME["bg_card"])
        cleanup_frame.pack(fill="x", pady=(0, 4))
        tk.Label(
            cleanup_frame, text="Clean up text:", font=("Segoe UI", 8),
            fg=THEME["text_secondary"], bg=THEME["bg_card"],
        ).pack(side="left")
        self.cleanup_var = tk.StringVar(value=next(
            label for label, mode in CLEANUP_MODES.items() if mode == self.current_cleanup
        ))
        cleanup_menu = tk.OptionMenu(
            cleanup_frame, self.cleanup_var, *CLEANUP_MODES,
            command=self._on_cleanup_changed,
        )
        cleanup_menu.config(
            font=("Segoe UI", 8), bg=THEME["bg_card"], fg=THEME["text_primary"],
            highlightthickness=0,
        )
        cleanup_menu.pack(side="right")
        self.cleanup_status_label = tk.Label(
            page, text="", font=("Segoe UI", 7),
            fg=THEME["text_secondary"], bg=THEME["bg_card"],
            anchor="w", wraplength=310,
        )
        self.cleanup_status_label.pack(fill="x", pady=(0, 6))
        self.cleanup_hint_label = self._hint(page, CLEANUP_HINTS[self.current_cleanup])

        self.memory_label = tk.Label(
            page, text="", font=("Segoe UI", 8, "bold"), fg=THEME["text_primary"], bg=THEME["bg_card"],
            anchor="w", justify="left", wraplength=310,
        )
        self.memory_label.pack(fill="x")

        box = tk.Frame(page, bg=THEME["bg_banner"], bd=1, relief="solid", padx=8, pady=6)
        box.pack(fill="x", pady=(6, 0))
        tk.Label(
            box, text="AI models for cleanup", font=("Segoe UI", 8, "bold"),
            fg=THEME["text_primary"], bg=THEME["bg_banner"], anchor="w",
        ).pack(fill="x")
        tk.Label(
            box, text="Used when cleanup is set to Local. The list and the active model belong to SyntheticBrain: "
            "a change here changes it there, for every app that uses its active model.",
            font=("Segoe UI", 8), fg=THEME["text_muted"], bg=THEME["bg_banner"],
            anchor="w", justify="left", wraplength=290,
        ).pack(fill="x", pady=(2, 6))
        model_row = tk.Frame(box, bg=THEME["bg_banner"])
        model_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            model_row, text="Active model:", font=("Segoe UI", 8),
            fg=THEME["text_secondary"], bg=THEME["bg_banner"],
        ).pack(side="left")
        self.shared_model_var = tk.StringVar(value="...")
        self.shared_model_menu = tk.OptionMenu(model_row, self.shared_model_var, "...")
        self.shared_model_menu.config(
            font=("Segoe UI", 8), bg=THEME["bg_card"], fg=THEME["text_primary"], highlightthickness=0, state="disabled",
        )
        self.shared_model_menu.pack(side="right")
        self._build_recommended_model(box)
        self._small_button(box, "Open SyntheticBrain", self._open_brainito).pack(anchor="w")
        self.brainito_label = tk.Label(
            box, text="", font=("Segoe UI", 7), fg=THEME["text_secondary"], bg=THEME["bg_banner"],
            anchor="w", justify="left", wraplength=290,
        )
        self.brainito_label.pack(fill="x", pady=(4, 0))

    def _build_recommended_model(self, box: tk.Frame) -> None:
        from src.engine.shared_models import RECOMMENDED  # the engine path was added by the models helpers

        self.recommended = RECOMMENDED  # the suggestion shown in the row; the menu can change it
        self._last_shared_models: Any = None
        self._recommended_action: Optional[Callable[[], None]] = None
        row = tk.Frame(box, bg=THEME["bg_banner"])
        row.pack(fill="x")
        tk.Label(
            row, text="Suggested:", font=("Segoe UI", 8), fg=THEME["text_secondary"], bg=THEME["bg_banner"],
        ).pack(side="left")
        self.suggestion_var = tk.StringVar(value=RECOMMENDED.name)
        self.suggestion_menu = tk.OptionMenu(row, self.suggestion_var, self.suggestion_var.get())
        self.suggestion_menu.config(
            font=("Segoe UI", 8), bg=THEME["bg_card"], fg=THEME["text_primary"], highlightthickness=0,
        )
        self.suggestion_menu.pack(side="left", padx=(4, 0))
        self.recommended_btn = self._small_button(row, "...", self._on_recommended_clicked)
        self.recommended_btn.pack(side="right")
        self.suggestion_note = tk.Label(
            box, text="", font=("Segoe UI", 7), fg=THEME["text_muted"], bg=THEME["bg_banner"],
            anchor="w", justify="left", wraplength=290,
        )
        self.suggestion_note.pack(fill="x", pady=(2, 6))
        self._show_suggestion(RECOMMENDED)

    @staticmethod
    def _suggestion_label(suggestion: Any) -> str:
        return f"{suggestion.name} ({suggestion.size})" + ("" if suggestion.tested else " - untested")

    def _show_suggestion(self, suggestion: Any) -> None:
        self.recommended = suggestion
        self.suggestion_var.set(suggestion.name)  # short, so the button always fits
        self.suggestion_note.config(
            text=f"{suggestion.note} AI can change what you said; Offline rules are safer for important text.",
        )
        if self._last_shared_models is not None:
            self._sync_recommended(self._last_shared_models)

    def _fill_suggestions(self, models: Any) -> None:
        self._last_shared_models = models
        menu = self.suggestion_menu["menu"]
        menu.delete(0, "end")
        for suggestion in models.suggestions:
            menu.add_command(
                label=self._suggestion_label(suggestion), command=lambda s=suggestion: self._show_suggestion(s),
            )
        names = [suggestion.name for suggestion in models.suggestions]
        current = names.index(self.recommended.name) if self.recommended.name in names else 0
        self._show_suggestion(models.suggestions[current])

    def _build_words_page(self, page: tk.Frame) -> None:
        """Hints that help recognition: custom vocabulary and recent words."""
        self._hint(page, "Help Yapper spell names and terms it often gets wrong. Separate them with commas.")
        tk.Label(
            page, text="Custom vocabulary (names, terms):", font=("Segoe UI", 8),
            fg=THEME["text_secondary"], bg=THEME["bg_card"], anchor="w",
        ).pack(fill="x")
        self.vocabulary_var = tk.StringVar(value=self.current_vocabulary)
        vocabulary_entry = tk.Entry(page, textvariable=self.vocabulary_var, font=("Segoe UI", 8))
        vocabulary_entry.pack(fill="x", pady=(0, 4))
        vocabulary_entry.bind("<FocusOut>", lambda event: self._save_vocabulary())
        vocabulary_entry.bind("<Return>", lambda event: self._save_vocabulary())
        self.context_var = tk.BooleanVar(value=self.use_context)
        tk.Checkbutton(
            page, text="Remember recent words until reset", variable=self.context_var,
            command=self._on_context_changed, font=("Segoe UI", 8), bg=THEME["bg_card"],
        ).pack(anchor="w")
        tk.Button(
            page, text="Reset conversation context", command=self.transcriber.reset_context,
            font=("Segoe UI", 8), bg=THEME["bg_card"],
        ).pack(anchor="w")

    def _build_handsfree_page(self, page: tk.Frame) -> None:
        """Wake-word dictation."""
        self._hint(page, "Say the wake word instead of pressing the hotkey, then speak. Yapper types when you stop.")
        self.handsfree_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            page, text="Hands-free microphone (local wake word)", variable=self.handsfree_var,
            command=self._toggle_handsfree, font=("Segoe UI", 8), bg=THEME["bg_card"],
        ).pack(anchor="w", pady=(2, 4))
        self.handsfree_setup_label = self._hint(page, "")

    def _build_tests_page(self, page: tk.Frame) -> None:
        """Opt-in recordings of real dictations, to compare models on the user's own voice."""
        self._hint(page, "Save real dictations to find out which models work best with your voice. "
                         "Play and correct them in the history.")
        self.save_recordings_var = tk.BooleanVar(value=self.save_recordings)
        tk.Checkbutton(
            page, text="Save my recordings for testing", variable=self.save_recordings_var,
            command=self._on_save_recordings_changed, font=("Segoe UI", 8), bg=THEME["bg_card"],
        ).pack(anchor="w")
        self._hint(page, "Keeps your voice, what was heard and what was typed, in a folder on this computer only. "
                         "Do not dictate passwords or private data while this is on.")
        self.samples_label = self._hint(page, "")
        row = tk.Frame(page, bg=THEME["bg_card"])
        row.pack(fill="x", pady=(0, 10))
        self._small_button(row, "Open folder", self._open_samples_folder).pack(side="left")
        self.samples_delete_btn = self._small_button(row, "Delete all", self._delete_samples)
        self.samples_delete_btn.pack(side="left", padx=6)
        self.last_sample_label = self._hint(page, "")
        self.correct_text_var = tk.StringVar()
        correct_entry = tk.Entry(page, textvariable=self.correct_text_var, font=("Segoe UI", 8))
        correct_entry.pack(fill="x", pady=(0, 4))
        correct_entry.bind("<Return>", lambda event: self._save_correct_text())
        self._small_button(page, "Save what I really said", self._save_correct_text).pack(anchor="w")

    # -------------------------------------------------------------------------
    # Test recordings
    # -------------------------------------------------------------------------
    def _on_save_recordings_changed(self) -> None:
        self.save_recordings = bool(self.save_recordings_var.get())
        self._save_settings()
        self.status_label.config(text=self._idle_status())

    def _idle_status(self) -> str:
        """The hint under the title; it always says so while recordings are being kept."""
        if self._idle_notice:
            return self._idle_notice
        return f"{DEFAULT_HOTKEY_LABEL} to record" + (" \u00b7 saving tests" if self.save_recordings else "")

    # -------------------------------------------------------------------------
    # Is the cleanup model loaded?
    # -------------------------------------------------------------------------
    def _show_idle_title(self) -> None:
        text, color = "Yapper", THEME["text_primary"]
        if self.current_cleanup == "local_llm" and self.ai_state:
            seconds = f" {int(time.monotonic() - self._ai_loading_since)} s" if self.ai_state == "loading" else ""
            text += f" \u00b7 AI {self.ai_state}{seconds}"
            color = {"loading": THEME["accent_amber_border"], "ready": THEME["accent_green"]}.get(self.ai_state, color)
        self.title_label.config(text=text, fg=color)

    def _is_idle(self) -> bool:
        return self.is_model_ready and not self.recorder.is_recording and not self._is_inking

    def _set_ai_state(self, state: str) -> None:
        self.ai_state = state
        self._ai_ready_generation += 1
        if state == "ready":
            generation = self._ai_ready_generation
            self.root.after(AI_READY_SECONDS * 1000, lambda: self._ai_fell_asleep(generation))
        if self._is_idle():
            self._show_idle_title()

    def _ai_fell_asleep(self, generation: int) -> None:
        if generation == self._ai_ready_generation:
            self._set_ai_state("asleep")

    def _prepare_ai(self) -> None:
        """Load the cleanup model in the background; quick when it is loaded already."""
        if self.current_cleanup != "local_llm" or self.ai_state == "loading":
            return
        if self.ai_state != "ready":
            self._ai_loading_since = time.monotonic()
            self._set_ai_state("loading")
            self._ai_loading_tick()

        def worker() -> None:
            try:
                ready = self.transcriber.prepare_cleanup()
            except Exception as exc:
                logger.warning("Could not prepare the cleanup model: %s", type(exc).__name__)
                ready = False
            self._run_on_ui(lambda: self._set_ai_state("ready" if ready else "unavailable"))

        threading.Thread(target=worker, daemon=True).start()

    def _ai_loading_tick(self) -> None:
        if self.ai_state == "loading":
            if self._is_idle():
                self._show_idle_title()
            self.root.after(1000, self._ai_loading_tick)

    def _note_cleanup_result(self) -> None:
        """Say when the offline rules had to stand in for the AI model, and keep the state current."""
        if self.current_cleanup != "local_llm":
            return
        cleaned_by = self.transcriber.last_details.get("cleaned_by", "")
        if cleaned_by.startswith("rules, because") and "rejected" not in cleaned_by:
            self._idle_notice = "Offline rules used: AI not ready"
            self.root.after(8000, self._clear_idle_notice)
        elif cleaned_by and not cleaned_by.startswith(("rules", "off", "engine")):
            self._set_ai_state("ready")

    def _clear_idle_notice(self) -> None:
        self._idle_notice = ""
        if self._is_idle():
            self.status_label.config(text=self._idle_status())

    def _sync_samples(self) -> None:
        self._samples_delete_confirm = False
        self.samples_delete_btn.config(text="Delete all")
        samples = self.samples.list()
        full = " The limit is reached: delete some to save more." if len(samples) >= MAX_SAMPLES else ""
        self.samples_label.config(text=f"{len(samples)} of {MAX_SAMPLES} recordings saved.{full}")
        self.correct_text_var.set("")
        if not samples:
            self.last_sample_label.config(text="After a dictation, you can type here what you really said.")
            return
        try:
            last = json.loads(samples[-1].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = {}
        self.last_sample_label.config(text="Last recording. If the text below is wrong, correct it:")
        self.correct_text_var.set(last.get("correct_text") or last.get("typed") or "")

    def _save_correct_text(self) -> None:
        samples, text = self.samples.list(), self.correct_text_var.get().strip()
        if samples and text:
            self.samples.set_correct_text(samples[-1], text)
            self.last_sample_label.config(text="Saved. Thank you, this is what the models are scored against.")

    def _open_samples_folder(self) -> None:
        try:
            self.samples.folder.mkdir(parents=True, exist_ok=True)
            open_path(self.samples.folder)
        except OSError as exc:
            logger.warning("Cannot open the recordings folder: %s", exc)

    def _delete_samples(self) -> None:
        if not self._samples_delete_confirm:
            self._samples_delete_confirm = True
            self.samples_delete_btn.config(text="Click again to delete")
            return
        self.samples.delete_all()
        self._sync_samples()

    def _keep_sample(self, wav_bytes: bytes, typed: str, duration_ms: int, created_at_ms: int) -> None:
        """Called on the transcription thread; a full disk must not lose the dictated text."""
        try:
            self.samples.save(wav_bytes, {
                "typed": typed,
                "heard": self.transcriber.last_details.get("heard", ""),
                "cleaned_by": self.transcriber.last_details.get("cleaned_by", ""),
                "speech_model": self.current_model,
                "language": self.current_language,
                "cleanup": self.current_cleanup,
                "vocabulary": self.current_vocabulary,
                "duration_ms": duration_ms,
            }, created_at_ms)
            self._run_on_ui(self._refresh_history_after_dictation)  # show Play and Correct
        except OSError as exc:
            logger.warning("Could not save the test recording: %s", exc)

    # -------------------------------------------------------------------------
    # Models folder, SyntheticBrain and hands-free setup
    # -------------------------------------------------------------------------
    def _sync_models_folder_label(self, note: str = "") -> None:
        self.models_dir_label.config(text=note or f"Models are saved in: {models_dir()}")

    def _choose_models_folder(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self.root, title="Where should Yapper save speech models?", initialdir=str(models_dir()),
        )
        if chosen:
            self._set_models_folder(str(Path(chosen)))

    def _set_models_folder(self, folder: str) -> None:
        if self.downloading_models:
            self._sync_models_folder_label("Wait for the download to finish, then change the folder.")
            return
        try:
            use_models_dir(folder or None)
        except OSError as exc:
            logger.warning("Cannot use models folder: %s", exc)
            self._sync_models_folder_label(f"Yapper cannot write to {folder}. Choose another folder.")
            return
        self.models_folder = folder
        self._save_settings()
        self._sync_models_folder_label()
        self._refresh_all_model_cards()

    def _open_models_folder(self) -> None:
        folder = models_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            open_path(folder)
        except OSError as exc:
            logger.warning("Cannot open models folder: %s", exc)
            self._sync_models_folder_label(f"Could not open {folder}")

    def _open_brainito(self) -> None:
        app = find_brainito(self.brainito_app)
        if app is None:
            self.brainito_label.config(text="SyntheticBrain was not found. Choose its app file once and Yapper remembers it.")
            chosen = filedialog.askopenfilename(parent=self.root, title="Where is the SyntheticBrain app?")
            if not chosen:
                return
            app = Path(chosen)
            self.brainito_app = str(app)
            self._save_settings()
        try:
            open_path(app)
            self.brainito_label.config(text="Opening SyntheticBrain...")
        except OSError as exc:
            logger.warning("Cannot open SyntheticBrain: %s", exc)
            self.brainito_app = ""
            self._save_settings()
            self.brainito_label.config(text="Could not open SyntheticBrain. Try again to choose its app file.")

    def _shared_model_job(self, job: Callable[[], Any], done: Callable[[Any], None]) -> None:
        """Run a SyntheticBrain request on a worker thread; the menu stays disabled until it answers."""
        self._shared_model_generation = generation = getattr(self, "_shared_model_generation", 0) + 1
        self.shared_model_menu.config(state="disabled")

        def worker() -> None:
            try:
                result, error = job(), ""
            except Exception as exc:
                logger.warning("SyntheticBrain request failed: %s", exc)
                known = type(exc).__name__ == "SharedModelsError"
                result, error = None, str(exc) if known else "SyntheticBrain did not answer."

            def update() -> None:
                if generation != self._shared_model_generation:
                    return
                if error:
                    self.shared_model_var.set("not available")
                    self._set_recommended("...", None)
                    self.brainito_label.config(text=error)
                else:
                    done(result)

            self._run_on_ui(update)

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_shared_models(self) -> None:
        self.brainito_label.config(text="Asking SyntheticBrain for its models...")
        self._shared_model_job(self.transcriber.shared_models, self._show_shared_models)

    def _show_shared_models(self, models: Any) -> None:
        menu = self.shared_model_menu["menu"]
        menu.delete(0, "end")
        for name in models.usable:
            menu.add_command(label=name, command=lambda n=name: self._activate_shared_model(n))
        self._fill_suggestions(models)
        self.shared_model_var.set(models.active or "none")
        self.shared_model_menu.config(state="normal" if models.usable else "disabled")
        note = "" if models.usable else "No usable model is installed. Download one in SyntheticBrain."
        if models.blocked:
            note = (note + " Not offered, no commercial use allowed: " + ", ".join(models.blocked) + ".").strip()
        self.brainito_label.config(text=note)

    def _set_recommended(self, text: str, action: Optional[Callable[[], None]]) -> None:
        self._recommended_action = action
        self.recommended_btn.config(text=text, cursor="hand2" if action else "arrow")

    def _on_recommended_clicked(self) -> None:
        if self._recommended_action is not None:
            self._recommended_action()

    def _offer_recommended_use(self, active: str) -> None:
        name = self.recommended.name
        if active == name:
            self._set_recommended("In use", None)
        else:
            self._set_recommended("Use it", lambda: self._activate_shared_model(name))

    def _sync_memory(self) -> None:
        """Total memory of the current choice: Yapper itself plus the cleanup model, if one is used."""
        own = own_memory_mb() / 1024
        models = self._last_shared_models
        if self.current_cleanup != "local_llm":
            extra = " Automatic adds none unless the engine is set to use a local model."
            note = extra if self.current_cleanup == "auto" else " No AI model is loaded."
            self.memory_label.config(text=f"Memory: {own:.1f} GB RAM.{note}")
            return
        memory = models.memory.get(models.active) if models is not None else None
        if memory is None:
            self.memory_label.config(text=f"Memory: {own:.1f} GB RAM, plus the AI model.")
            return
        self.memory_label.config(
            text=f"Memory in total: about {own + memory.ram:.1f} GB RAM + {memory.vram:.1f} GB graphics memory "
            f"while {models.active} is loaded.",
        )

    def _sync_recommended(self, models: Any) -> None:
        self._sync_memory()
        memory = models.memory.get(self.recommended.name)
        if memory is not None:
            uses = f"{memory.ram:.1f} GB RAM" + (f" + {memory.vram:.1f} GB graphics memory" if memory.vram else "")
            self.suggestion_note.config(
                text=f"{self.recommended.note} Uses about {uses}. "
                "AI can change what you said; Offline rules are safer for important text.",
            )
        if self.recommended.name in models.usable:
            self._offer_recommended_use(models.active)
        elif self.recommended.name in models.blocked:
            self._set_recommended("Not allowed", None)
        else:
            self._set_recommended("Download", self._download_recommended)
            self._follow_download(self.transcriber.shared_model_download)  # it may have been started earlier

    def _download_recommended(self) -> None:
        self._set_recommended("Starting...", None)
        self._follow_download(self.transcriber.download_shared_model)

    def _follow_download(self, request: Callable[[str], Any]) -> None:
        """Show a download that runs in SyntheticBrain, asking again every two seconds until it ends."""
        self._download_generation = generation = getattr(self, "_download_generation", 0) + 1
        name = self.recommended.name

        def worker() -> None:
            try:
                state, problem = request(name), ""
            except Exception as exc:
                logger.warning("Model download status failed: %s", exc)
                state, problem = None, "Could not follow the download. Look in SyntheticBrain."

            def update() -> None:
                if generation != self._download_generation:
                    return
                was_running = self.recommended_btn.cget("text") != "Download"
                if state is not None and state.active:
                    self._set_recommended(f"{state.percent}%", None)
                    self.brainito_label.config(text="SyntheticBrain is downloading the model.")
                    if self.is_settings_open:
                        self.root.after(2000, lambda: self._follow_download(self.transcriber.shared_model_download))
                elif problem or state.error:
                    self._set_recommended("Download", self._download_recommended)
                    self.brainito_label.config(text=problem or f"The download failed: {state.error}"[:160])
                elif was_running:
                    self._refresh_shared_models()

            self._run_on_ui(update)

        threading.Thread(target=worker, daemon=True).start()

    def _activate_shared_model(self, model: str) -> None:
        self.shared_model_var.set(model)
        self.brainito_label.config(text=f"Switching SyntheticBrain to {model}...")

        def done(active: str) -> None:
            self.shared_model_var.set(active)
            self.shared_model_menu.config(state="normal")
            self.brainito_label.config(text=f"{active} is now active in SyntheticBrain.")
            if self._last_shared_models is not None:
                self._last_shared_models = replace(self._last_shared_models, active=active)
                self._sync_recommended(self._last_shared_models)
            self._refresh_cleanup_status()
            self._set_ai_state("asleep")  # the newly chosen model is not loaded yet
            self._prepare_ai()

        self._shared_model_job(lambda: self.transcriber.activate_shared_model(model), done)

    def _refresh_handsfree_setup(self) -> None:
        from src.engine.wakeword import missing_setup  # the engine path was added by the models helpers

        missing = missing_setup()
        self.handsfree_setup_label.config(
            text="Not set up yet. Missing: " + ", ".join(missing) + ". See \"Wake Word\" in the engine README."
            if missing else "Ready: the wake-word model is installed. Listening happens on this computer.",
        )

    def _build_model_cards(self, mousewheel_handler: Callable) -> None:
        """Construct individual card elements for each available Whisper model."""
        ram_gb = self.system_specs.get("ram_gb", 8.0)
        vram_gb = self.system_specs.get("vram_gb")
        is_unified = self.system_specs.get("is_unified", False)

        for m in AVAILABLE_MODELS:
            mid = m["id"]
            _compat_status, compat_text, compat_color = get_model_compatibility(
                m, ram_gb=ram_gb, vram_gb=vram_gb, is_unified=is_unified
            )

            card = tk.Frame(self.models_content, bg=THEME["bg_card"], bd=1, relief="solid", padx=8, pady=4)
            card.pack(fill="x", pady=2)

            top_row = tk.Frame(card, bg=THEME["bg_card"])
            top_row.pack(fill="x")

            name_lbl = tk.Label(
                top_row,
                text=f"{m['name']}  ·  {m['size_str']}",
                font=("Segoe UI", 8, "bold"),
                fg=THEME["text_primary"],
                bg=THEME["bg_card"],
                anchor="w",
            )
            name_lbl.pack(side="left")

            action_btn = tk.Label(top_row, text="State", font=("Segoe UI", 7, "bold"), padx=6, pady=1)
            action_btn.pack(side="right")

            bottom_row = tk.Frame(card, bg=THEME["bg_card"])
            bottom_row.pack(fill="x", pady=(2, 0))

            compat_lbl = tk.Label(
                bottom_row,
                text=compat_text,
                font=("Segoe UI", 7, "bold"),
                fg=compat_color,
                bg=THEME["bg_card"],
                anchor="w",
            )
            compat_lbl.pack(side="left")

            desc_lbl = tk.Label(
                bottom_row,
                text=m["desc"],
                font=("Segoe UI", 7),
                fg=THEME["text_muted"],
                bg=THEME["bg_card"],
                anchor="e",
            )
            desc_lbl.pack(side="right")

            self.card_widgets[mid] = {
                "card": card,
                "top": top_row,
                "bottom": bottom_row,
                "name_lbl": name_lbl,
                "action_btn": action_btn,
                "compat_lbl": compat_lbl,
                "desc_lbl": desc_lbl,
                "model": m,
            }

            for w in [card, top_row, bottom_row, name_lbl, action_btn, compat_lbl, desc_lbl]:
                w.bind("<MouseWheel>", mousewheel_handler)

        self._refresh_all_model_cards()

    def _refresh_all_model_cards(self) -> None:
        """Update visual state and action buttons for every model card in the drawer."""
        for m in AVAILABLE_MODELS:
            self._refresh_model_card(m["id"])

    def _refresh_model_card(self, model_id: str) -> None:
        """Update single model card styling and action button based on download status."""
        widgets = self.card_widgets.get(model_id)
        if not widgets:
            return

        card = widgets["card"]
        top = widgets["top"]
        bottom = widgets["bottom"]
        name_lbl = widgets["name_lbl"]
        action_btn = widgets["action_btn"]
        compat_lbl = widgets["compat_lbl"]
        desc_lbl = widgets["desc_lbl"]
        m = widgets["model"]

        is_active = (model_id == self.current_model)
        is_downloading = (model_id in self.downloading_models)
        is_cached = check_is_cached(model_id)

        action_btn.unbind("<Button-1>")
        action_btn.unbind("<Enter>")
        action_btn.unbind("<Leave>")
        card.unbind("<Button-1>")

        if is_downloading:
            prog_text = self.downloading_models[model_id]
            card_bg = THEME["bg_card_downloading"]
            name_lbl.config(
                text=f"⏳ {m['name']}  ·  {m['size_str']}",
                fg=THEME["text_primary"],
                bg=card_bg,
                font=("Segoe UI", 8, "bold"),
            )
            desc_lbl.config(text="Downloading weights...", fg=THEME["accent_amber"], bg=card_bg, font=("Segoe UI", 7, "italic"))
            action_btn.config(
                text=f"⏳ {prog_text}",
                bg=THEME["bg_card"],
                fg=THEME["accent_amber"],
                relief="solid",
                bd=1,
                cursor="wait",
            )
        elif is_active:
            card_bg = THEME["bg_card_active"]
            name_lbl.config(
                text=f"⚡ {m['name']}  ·  {m['size_str']}",
                fg=THEME["text_primary"],
                bg=card_bg,
                font=("Segoe UI", 8, "bold"),
            )
            desc_lbl.config(text="✓ In Use · Active Engine", fg=THEME["accent_green"], bg=card_bg, font=("Segoe UI", 7, "bold"))
            action_btn.config(
                text="✓ Active",
                bg=THEME["text_primary"],
                fg=THEME["bg_card"],
                relief="flat",
                bd=0,
                cursor="arrow",
            )
        elif is_cached:
            card_bg = THEME["bg_card"]
            name_lbl.config(
                text=f"💾 {m['name']}  ·  {m['size_str']}",
                fg=THEME["text_primary"],
                bg=card_bg,
                font=("Segoe UI", 8, "bold"),
            )
            desc_lbl.config(text="Local · Ready to Use", fg=THEME["accent_green"], bg=card_bg, font=("Segoe UI", 7))
            action_btn.config(
                text="Select Model",
                bg=THEME["bg_card"],
                fg=THEME["text_primary"],
                relief="solid",
                bd=1,
                cursor="hand2",
            )
            action_btn.bind("<Button-1>", lambda e, mid=model_id: self._select_model(mid))
            bind_hover(action_btn, THEME["bg_card"], THEME["text_primary"], THEME["text_primary"], THEME["bg_card"])
            card.bind("<Button-1>", lambda e, mid=model_id: self._select_model(mid))
        else:
            card_bg = THEME["bg_card_uninstalled"]
            name_lbl.config(
                text=f"☁️ {m['name']}  ·  {m['size_str']}",
                fg="#6E5B51",
                bg=card_bg,
                font=("Segoe UI", 8),
            )
            desc_lbl.config(text="☁️ Not Installed · In Cloud", fg=THEME["text_subtle"], bg=card_bg, font=("Segoe UI", 7, "italic"))
            action_btn.config(
                text="⬇ Download Model",
                bg=THEME["btn_uninstalled_bg"],
                fg=THEME["text_primary"],
                relief="solid",
                bd=1,
                cursor="hand2",
            )
            action_btn.bind("<Button-1>", lambda e, mid=model_id: self._start_model_download(mid))
            bind_hover(action_btn, THEME["btn_uninstalled_bg"], THEME["btn_uninstalled_hover"], THEME["text_primary"], "#1A130E")
            card.bind("<Button-1>", lambda e, mid=model_id: self._start_model_download(mid))

        card.config(bg=card_bg)
        top.config(bg=card_bg)
        bottom.config(bg=card_bg)
        compat_lbl.config(bg=card_bg)

    # -------------------------------------------------------------------------
    # History Drawer Construction & Pagination
    # -------------------------------------------------------------------------
    def _build_history_drawer_content(self) -> None:
        """Construct the paginated dictation history drawer interior."""
        # 1. Header Row
        header_frame = tk.Frame(self.history_drawer, bg=THEME["bg_card"])
        header_frame.pack(fill="x", pady=(0, 6))

        tk.Label(
            header_frame,
            text="DICTATION HISTORY",
            font=("Segoe UI", 8, "bold"),
            fg=THEME["text_subtle"],
            bg=THEME["bg_card"],
        ).pack(side="left")

        self.history_count_label = tk.Label(
            header_frame,
            text="0",
            font=("Segoe UI", 7, "bold"),
            fg=THEME["text_secondary"],
            bg=THEME["bg_card_hover"],
            padx=5,
            pady=0,
        )
        self.history_count_label.pack(side="left", padx=(6, 0))

        collapse_btn = tk.Label(
            header_frame,
            text="▲ Hide",
            font=("Segoe UI", 8),
            fg=THEME["text_muted"],
            bg=THEME["bg_card"],
            cursor="hand2",
            padx=4,
        )
        collapse_btn.pack(side="right")
        collapse_btn.bind("<Button-1>", lambda e: self.close_history())
        bind_hover(collapse_btn, THEME["bg_card"], THEME["bg_card"], THEME["text_muted"], THEME["accent_red"])

        # 2. Search Bar (FTS5-backed, debounced, with borderless focus & placeholder)
        search_frame = tk.Frame(
            self.history_drawer,
            bg=THEME["bg_banner"],
            bd=1,
            relief="solid",
            padx=6,
            pady=3,
            cursor="xterm",
        )
        search_frame.pack(fill="x", pady=(0, 6))

        search_icon = tk.Label(
            search_frame,
            text="🔍",
            font=("Segoe UI", 8),
            fg=THEME["text_subtle"],
            bg=THEME["bg_banner"],
            cursor="xterm",
        )
        search_icon.pack(side="left", padx=(0, 4))

        self.history_search_var = tk.StringVar(value="")
        self.history_search_entry = tk.Entry(
            search_frame,
            textvariable=self.history_search_var,
            font=("Segoe UI", 8),
            fg=THEME["text_primary"],
            bg=THEME["bg_banner"],
            insertbackground=THEME["text_primary"],
            relief="flat",
            bd=0,
            highlightthickness=0,
        )
        self.history_search_entry.pack(side="left", fill="x", expand=True)
        self.history_search_entry.bind("<Button-1>", self._on_history_search_click)
        self.history_search_entry.bind("<FocusIn>", self._on_history_search_focus_in)
        self.history_search_entry.bind("<FocusOut>", self._on_history_search_focus_out)
        self.history_search_entry.bind("<KeyRelease>", self._on_history_search_key)
        search_frame.bind("<Button-1>", self._on_history_search_click)
        search_icon.bind("<Button-1>", self._on_history_search_click)

        self.history_search_clear_btn = tk.Label(
            search_frame,
            text="✕",
            font=("Segoe UI", 8),
            fg=THEME["text_subtle"],
            bg=THEME["bg_banner"],
            cursor="hand2",
            padx=3,
        )
        self.history_search_clear_btn.bind("<Button-1>", lambda e: self._clear_history_search())
        bind_hover(self.history_search_clear_btn, THEME["bg_banner"], THEME["bg_banner"], THEME["text_subtle"], THEME["accent_red"])
        self._show_search_placeholder()

        # 5. Footer Row (packed bottom-first so footer & pager are never clipped off-screen)
        footer_frame = tk.Frame(self.history_drawer, bg=THEME["bg_card"])
        footer_frame.pack(side="bottom", fill="x")

        self.history_footer_label = tk.Label(
            footer_frame,
            text="🔒 Local SQLite · On-Device",
            font=("Segoe UI", 7, "italic"),
            fg=THEME["text_subtle"],
            bg=THEME["bg_card"],
        )
        self.history_footer_label.pack(side="left")

        done_btn = tk.Label(
            footer_frame,
            text="Done",
            font=("Segoe UI", 8, "bold"),
            fg=THEME["bg_card"],
            bg=THEME["text_primary"],
            cursor="hand2",
            padx=10,
            pady=2,
        )
        done_btn.pack(side="right")
        done_btn.bind("<Button-1>", lambda e: self.close_history())
        bind_hover(done_btn, THEME["text_primary"], THEME["accent_red"])

        self.history_clear_btn = tk.Label(
            footer_frame,
            text="Flush All",
            font=("Segoe UI", 7, "bold"),
            fg=THEME["text_muted"],
            bg=THEME["bg_card"],
            relief="solid",
            bd=1,
            cursor="hand2",
            padx=6,
            pady=2,
        )
        self.history_clear_btn.pack(side="right", padx=(0, 6))
        self.history_clear_btn.bind("<Button-1>", lambda e: self._on_history_clear_clicked())

        # 4. Pagination Controls Row (pinned directly above footer)
        pager_frame = tk.Frame(self.history_drawer, bg=THEME["bg_card"])
        pager_frame.pack(side="bottom", fill="x", pady=(6, 4))

        self.history_prev_btn = tk.Label(
            pager_frame,
            text="‹ Prev",
            font=("Segoe UI", 8, "bold"),
            fg=THEME["text_primary"],
            bg=THEME["bg_card_hover"],
            padx=8,
            pady=2,
            cursor="hand2",
        )
        self.history_prev_btn.pack(side="left")
        self.history_prev_btn.bind("<Button-1>", lambda e: self._history_prev_page())

        self.history_page_label = tk.Label(
            pager_frame,
            text="Page 1 / 1",
            font=("Segoe UI", 8),
            fg=THEME["text_muted"],
            bg=THEME["bg_card"],
        )
        self.history_page_label.pack(side="left", expand=True)

        self.history_next_btn = tk.Label(
            pager_frame,
            text="Next ›",
            font=("Segoe UI", 8, "bold"),
            fg=THEME["text_primary"],
            bg=THEME["bg_card_hover"],
            padx=8,
            pady=2,
            cursor="hand2",
        )
        self.history_next_btn.pack(side="right")
        self.history_next_btn.bind("<Button-1>", lambda e: self._history_next_page())

        # Play and Correct exist only for recorded dictations; without this line they just seem to be missing.
        self.recordings_hint = tk.Label(
            self.history_drawer, text="To play and correct dictations, turn on recordings \u203a",
            font=("Segoe UI", 8, "bold"), fg=THEME["accent_red"], bg=THEME["bg_card"], cursor="hand2", anchor="w",
        )
        self.recordings_hint.bind("<Button-1>", lambda e: self._open_tests_tab())

        # 3. Scrollable Paginated Transcript List Container
        list_outer = tk.Frame(self.history_drawer, bg=THEME["bg_card"])
        list_outer.pack(fill="both", expand=True)
        self._history_list_outer = list_outer

        self.history_canvas = tk.Canvas(list_outer, bg=THEME["bg_card"], highlightthickness=0)
        self.history_scrollbar = tk.Scrollbar(list_outer, orient="vertical", command=self.history_canvas.yview)
        self.history_list_frame = tk.Frame(self.history_canvas, bg=THEME["bg_card"])

        self.history_list_frame.bind(
            "<Configure>",
            lambda e: self.history_canvas.configure(scrollregion=self.history_canvas.bbox("all")),
        )
        self._history_canvas_window = self.history_canvas.create_window(
            (0, 0), window=self.history_list_frame, anchor="nw", width=308
        )
        self.history_canvas.bind(
            "<Configure>",
            lambda e: self.history_canvas.itemconfigure(self._history_canvas_window, width=max(1, e.width)),
        )
        self.history_canvas.configure(yscrollcommand=self.history_scrollbar.set)

        self.history_scrollbar.pack(side="right", fill="y")
        self.history_canvas.pack(side="left", fill="both", expand=True)

        self.history_canvas.bind("<MouseWheel>", self._on_history_mousewheel)
        self.history_list_frame.bind("<MouseWheel>", self._on_history_mousewheel)

    def _on_history_mousewheel(self, event) -> None:
        if not hasattr(self, "history_canvas") or not self.history_canvas.winfo_exists():
            return
        delta = -1 * int(event.delta / 120) if getattr(event, "delta", 0) else (1 if getattr(event, "num", 0) == 5 else -1)
        self.history_canvas.yview_scroll(delta, "units")

    def _show_search_placeholder(self) -> None:
        self._history_search_placeholder_active = True
        self.history_search_var.set(HISTORY_SEARCH_PLACEHOLDER)
        self.history_search_entry.config(fg=THEME["text_subtle"])
        self.history_search_clear_btn.pack_forget()

    def _clear_search_placeholder(self) -> None:
        if self._history_search_placeholder_active:
            self._history_search_placeholder_active = False
            self.history_search_var.set("")
            self.history_search_entry.config(fg=THEME["text_primary"])

    def _get_history_search_query(self) -> str:
        if self._history_search_placeholder_active:
            return ""
        return self.history_search_var.get().strip()

    def _on_history_search_click(self, event=None) -> None:
        """Force keyboard focus onto the search entry inside Windows overrideredirect windows."""
        try:
            self.root.focus_force()
        except Exception:
            pass
        self._clear_search_placeholder()
        self.history_search_entry.focus_set()

    def _on_history_search_focus_in(self, event=None) -> None:
        self._clear_search_placeholder()

    def _on_history_search_focus_out(self, event=None) -> None:
        if not self.history_search_var.get().strip():
            self._show_search_placeholder()

    def _on_history_search_key(self, event=None) -> None:
        if self._history_search_placeholder_active:
            return
        query = self._get_history_search_query()
        if query:
            self.history_search_clear_btn.pack(side="right")
        else:
            self.history_search_clear_btn.pack_forget()

        if self._history_search_after_id is not None:
            try:
                self.root.after_cancel(self._history_search_after_id)
            except Exception:
                pass
        self._history_search_after_id = self.root.after(180, self._apply_history_search)

    def _apply_history_search(self) -> None:
        self._history_search_after_id = None
        self.history_query = self._get_history_search_query()
        self._expanded_history_ids.clear()
        self.history_page = 1
        self._refresh_history_view()

    def _clear_history_search(self) -> None:
        self._history_search_placeholder_active = False
        self.history_search_var.set("")
        self.history_search_entry.config(fg=THEME["text_primary"])
        self.history_search_clear_btn.pack_forget()
        self.history_query = ""
        self._expanded_history_ids.clear()
        self.history_page = 1
        self._refresh_history_view()
        if self.root.focus_get() != self.history_search_entry:
            self._show_search_placeholder()

    def _toggle_history_entry_expand(self, entry_id: int) -> None:
        if entry_id in self._expanded_history_ids:
            self._expanded_history_ids.remove(entry_id)
        else:
            self._expanded_history_ids.add(entry_id)
        self._refresh_history_view(reset_scroll=False)

    def _history_prev_page(self) -> None:
        if self._history_has_prev and self.history_page > 1:
            self.history_page -= 1
            self._refresh_history_view()

    def _history_next_page(self) -> None:
        if self._history_has_next:
            self.history_page += 1
            self._refresh_history_view()

    def _copy_history_entry(self, text: str, copy_lbl: tk.Label) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
            copy_lbl.config(text="Copied ✓", fg=THEME["accent_green"])
            self.root.after(1200, lambda: copy_lbl.winfo_exists() and copy_lbl.config(text="Copy", fg=THEME["text_muted"]))
        except Exception as exc:
            logger.warning("Failed to copy history entry: %s", exc)

    def _delete_history_entry(self, entry_id: int, created_at_ms: Optional[int] = None) -> None:
        self._expanded_history_ids.discard(entry_id)
        try:
            self.history_store.delete(entry_id)
            if created_at_ms is not None:
                self.samples.delete(created_at_ms)
        except Exception as exc:
            logger.warning("Failed to delete history entry %s: %s", entry_id, exc)
        self._refresh_history_view()

    def _sync_history_flush_button(self) -> None:
        if not self.history_clear_btn.winfo_exists():
            return
        if self._history_clear_confirm:
            return
        if self._history_total > 0:
            self.history_clear_btn.config(
                text="Flush All",
                fg=THEME["text_muted"],
                bg=THEME["bg_card"],
                cursor="hand2",
            )
        else:
            self.history_clear_btn.config(
                text="Flush All",
                fg=THEME["border_subtle"],
                bg=THEME["bg_card"],
                cursor="arrow",
            )

    def _reset_history_clear_confirm(self) -> None:
        self._history_clear_confirm = False
        self._history_clear_reset_id = None
        self._sync_history_flush_button()

    def _on_history_clear_clicked(self) -> None:
        if self._history_total <= 0 and not self._history_clear_confirm:
            return
        if not self._history_clear_confirm:
            self._history_clear_confirm = True
            self.history_clear_btn.config(
                text="Confirm Flush?",
                fg=THEME["accent_red"],
                bg=THEME["btn_cancel_hover_bg"],
                cursor="hand2",
            )
            self._history_clear_reset_id = self.root.after(3500, self._reset_history_clear_confirm)
            return

        if self._history_clear_reset_id is not None:
            try:
                self.root.after_cancel(self._history_clear_reset_id)
            except Exception:
                pass
        self._history_clear_confirm = False
        self._history_clear_reset_id = None
        removed = 0
        try:
            removed = self.history_store.flush()
        except Exception as exc:
            logger.warning("Failed to flush history: %s", exc)
        self._expanded_history_ids.clear()
        self.history_page = 1
        self._refresh_history_view()
        self._sync_settings_flush_button()
        if self.history_footer_label.winfo_exists():
            self.history_footer_label.config(
                text=f"Flushed {removed} item{'s' if removed != 1 else ''} ✓",
                fg=THEME["accent_green"],
            )
            self.root.after(
                2200,
                lambda: self.history_footer_label.winfo_exists()
                and self.history_footer_label.config(
                    text="🔒 Local SQLite · On-Device",
                    fg=THEME["text_subtle"],
                ),
            )

    def _sync_settings_flush_button(self) -> None:
        if not hasattr(self, "settings_flush_btn") or not self.settings_flush_btn.winfo_exists():
            return
        if self._settings_flush_confirm:
            return
        try:
            total = self.history_store.count()
        except Exception:
            total = 0
        self._history_total = total
        if total > 0:
            self.settings_flush_btn.config(
                text=f"Flush History ({total})",
                fg=THEME["text_muted"],
                bg=THEME["bg_card"],
                cursor="hand2",
            )
        else:
            self.settings_flush_btn.config(
                text="History Empty",
                fg=THEME["border_subtle"],
                bg=THEME["bg_card"],
                cursor="arrow",
            )

    def _reset_settings_flush_confirm(self) -> None:
        self._settings_flush_confirm = False
        self._settings_flush_reset_id = None
        self._sync_settings_flush_button()

    def _on_settings_flush_clicked(self) -> None:
        try:
            total = self.history_store.count()
        except Exception:
            total = 0
        if total <= 0 and not self._settings_flush_confirm:
            return
        if not self._settings_flush_confirm:
            self._settings_flush_confirm = True
            self.settings_flush_btn.config(
                text="Confirm Flush?",
                fg=THEME["accent_red"],
                bg=THEME["btn_cancel_hover_bg"],
                cursor="hand2",
            )
            self._settings_flush_reset_id = self.root.after(3500, self._reset_settings_flush_confirm)
            return

        if self._settings_flush_reset_id is not None:
            try:
                self.root.after_cancel(self._settings_flush_reset_id)
            except Exception:
                pass
        self._settings_flush_confirm = False
        self._settings_flush_reset_id = None
        removed = 0
        try:
            removed = self.history_store.flush()
        except Exception as exc:
            logger.warning("Failed to flush history from settings: %s", exc)
        self._history_total = 0
        self.history_page = 1
        self.settings_flush_btn.config(
            text=f"Flushed {removed} ✓",
            fg=THEME["accent_green"],
            bg=THEME["bg_card"],
            cursor="arrow",
        )
        self.root.after(1800, self._sync_settings_flush_button)

    def _refresh_history_view(self, reset_scroll: bool = True) -> None:
        """Query the current SQLite page and render history cards and pagination state."""
        for child in self.history_list_frame.winfo_children():
            child.destroy()

        try:
            page_result = self.history_store.list_page(
                page=self.history_page,
                page_size=HISTORY_PAGE_SIZE,
                query=self.history_query,
            )
        except Exception as exc:
            logger.error("Failed to query history: %s", exc)
            tk.Label(
                self.history_list_frame,
                text="Could not read local history database.",
                font=("Segoe UI", 8),
                fg=THEME["accent_red"],
                bg=THEME["bg_card"],
                pady=20,
            ).pack(fill="both", expand=True)
            return

        self.history_page = page_result.page
        self._history_total = page_result.total
        self._history_has_prev = page_result.has_prev
        self._history_has_next = page_result.has_next
        self.history_count_label.config(text=str(page_result.total))
        self._sync_history_flush_button()

        if not page_result.items:
            empty_msg = (
                f'No matches for "{self.history_query}"'
                if self.history_query
                else f"No dictations yet.\nPress {DEFAULT_HOTKEY_LABEL} and speak!"
            )
            tk.Label(
                self.history_list_frame,
                text=empty_msg,
                font=("Segoe UI", 8, "italic"),
                fg=THEME["text_subtle"],
                bg=THEME["bg_card"],
                justify="center",
                pady=45,
            ).pack(fill="both", expand=True)
        else:
            for entry in page_result.items:
                self._render_history_card(entry)

        if reset_scroll and hasattr(self, "history_canvas") and self.history_canvas.winfo_exists():
            self.history_canvas.yview_moveto(0.0)

        total_pages_display = max(1, page_result.total_pages)
        self.history_page_label.config(text=f"Page {page_result.page} / {total_pages_display}")

        if page_result.has_prev:
            self.history_prev_btn.config(fg=THEME["text_primary"], bg=THEME["bg_card_hover"], cursor="hand2")
        else:
            self.history_prev_btn.config(fg=THEME["border_subtle"], bg=THEME["bg_card"], cursor="arrow")

        if page_result.has_next:
            self.history_next_btn.config(fg=THEME["text_primary"], bg=THEME["bg_card_hover"], cursor="hand2")
        else:
            self.history_next_btn.config(fg=THEME["border_subtle"], bg=THEME["bg_card"], cursor="arrow")

    def _render_history_card(self, entry: HistoryEntry) -> None:
        """Render a compact warm-paper card for one historical utterance."""
        card = tk.Frame(
            self.history_list_frame,
            bg=THEME["bg_banner"],
            bd=1,
            relief="solid",
            padx=7,
            pady=4,
            cursor="hand2",
        )
        card.pack(fill="x", pady=2, padx=(0, 3))

        sample = self.samples.load(entry.created_at_ms)
        corrected = (sample or {}).get("correct_text") or ""
        shown = corrected or entry.text
        is_long = len(shown) > HISTORY_PREVIEW_LIMIT
        is_expanded = entry.id in self._expanded_history_ids
        preview = shown if (not is_long or is_expanded) else f"{shown[:HISTORY_PREVIEW_LIMIT - 3].rstrip()}..."
        text_lbl = tk.Label(
            card,
            text=preview,
            font=("Segoe UI", 8),
            fg=THEME["text_primary"],
            bg=THEME["bg_banner"],
            anchor="w",
            justify="left",
            wraplength=280,
            cursor="hand2",
        )
        text_lbl.pack(fill="x")

        meta_row = tk.Frame(card, bg=THEME["bg_banner"])
        meta_row.pack(fill="x", pady=(2, 0))

        rel_time = format_relative_time(entry.created_at_ms)
        meta_parts = [rel_time]
        if entry.model:
            meta_parts.append(entry.model)
        if corrected:
            meta_parts = [rel_time, "corrected"]  # the model is in the details; the buttons need the room
        elif entry.language and sample is None:
            meta_parts.append(entry.language)

        meta_lbl = tk.Label(
            meta_row,
            text=" · ".join(meta_parts),
            font=("Segoe UI", 7),
            fg=THEME["text_subtle"],
            bg=THEME["bg_banner"],
            anchor="w",
        )
        meta_lbl.pack(side="left")

        del_btn = tk.Label(
            meta_row,
            text="✕",
            font=("Segoe UI", 7),
            fg=THEME["text_subtle"],
            bg=THEME["bg_banner"],
            cursor="hand2",
            padx=3,
        )
        del_btn.pack(side="right")
        del_btn.bind("<Button-1>", lambda e: self._delete_history_entry(entry.id, entry.created_at_ms))
        bind_hover(del_btn, THEME["bg_banner"], THEME["bg_banner"], THEME["text_subtle"], THEME["accent_red"])

        copy_btn = tk.Label(
            meta_row,
            text="Copy",
            font=("Segoe UI", 7, "bold"),
            fg=THEME["text_muted"],
            bg=THEME["bg_banner"],
            cursor="hand2",
            padx=4,
        )
        copy_btn.pack(side="right", padx=(0, 2))
        copy_btn.bind("<Button-1>", lambda e, txt=shown, lbl=copy_btn: self._copy_history_entry(txt, lbl))
        bind_hover(copy_btn, THEME["bg_banner"], THEME["bg_banner"], THEME["text_muted"], THEME["accent_red"])

        scroll_widgets = [card, text_lbl, meta_row, meta_lbl, del_btn, copy_btn]
        if sample is not None:
            correct_btn = self._card_button(meta_row, "Correct", lambda: self._start_correcting(entry.created_at_ms))
            scroll_widgets.append(correct_btn)
        if is_long or sample is not None:
            toggle_btn = tk.Label(
                meta_row,
                text="Less" if is_expanded else "More",
                font=("Segoe UI", 7, "bold"),
                fg=THEME["accent_red"] if is_expanded else THEME["text_subtle"],
                bg=THEME["bg_banner"],
                cursor="hand2",
                padx=4,
            )
            toggle_btn.pack(side="right", padx=(0, 2))
            toggle_btn.bind("<Button-1>", lambda e, eid=entry.id: self._toggle_history_entry_expand(eid))
            bind_hover(toggle_btn, THEME["bg_banner"], THEME["bg_banner"], THEME["text_subtle"], THEME["accent_red"])
            scroll_widgets.append(toggle_btn)
        if sample is not None:
            playing = self._playing_ms == entry.created_at_ms
            play_btn = self._card_button(
                meta_row, "Stop" if playing else "Play", lambda: self._toggle_playing(entry.created_at_ms))
            scroll_widgets.append(play_btn)
            if is_expanded:
                scroll_widgets += self._show_sample_details(card, entry, sample, corrected)
            if self._correcting_ms == entry.created_at_ms:
                self._build_correction_editor(card, entry.created_at_ms, shown)

        text_lbl.bind("<Button-1>", lambda e, txt=shown, lbl=copy_btn: self._copy_history_entry(txt, lbl))
        card.bind("<Button-1>", lambda e, txt=shown, lbl=copy_btn: self._copy_history_entry(txt, lbl))
        for w in scroll_widgets:
            w.bind("<MouseWheel>", self._on_history_mousewheel)

    def _card_button(self, row: tk.Frame, text: str, command: Callable[[], None]) -> tk.Label:
        button = tk.Label(
            row, text=text, font=("Segoe UI", 7, "bold"), fg=THEME["text_muted"], bg=THEME["bg_banner"],
            cursor="hand2", padx=4,
        )
        button.pack(side="right", padx=(0, 2))
        button.bind("<Button-1>", lambda e: command())
        bind_hover(button, THEME["bg_banner"], THEME["bg_banner"], THEME["text_muted"], THEME["accent_red"])
        return button

    def _show_sample_details(
        self, card: tk.Frame, entry: HistoryEntry, sample: Dict[str, Any], corrected: str
    ) -> list[tk.Widget]:
        """Under an opened card: each step from the voice to the typed text, to see where a mistake began."""
        by = f" by {sample['speech_model']}" if sample.get("speech_model") else ""
        lines = [f"Heard{by}: {sample.get('heard') or '(not recorded)'}"]
        if corrected:
            lines.append(f"Typed: {entry.text}")
        if sample.get("cleaned_by"):
            lines.append(f"Cleaned by: {sample['cleaned_by']}")
        label = tk.Label(
            card, text="\n".join(lines), font=("Segoe UI", 7), fg=THEME["text_muted"], bg=THEME["bg_banner"],
            anchor="w", justify="left", wraplength=280,
        )
        label.pack(fill="x", pady=(3, 0))
        return [label]

    def _build_correction_editor(self, card: tk.Frame, created_at_ms: int, text: str) -> None:
        editor = tk.Text(card, height=4, width=10, wrap="word", font=("Segoe UI", 8), relief="solid", bd=1, undo=True)
        editor.insert("1.0", text)
        editor.pack(fill="x", pady=(4, 2))
        row = tk.Frame(card, bg=THEME["bg_banner"])
        row.pack(fill="x")

        def save(_event=None) -> str:
            self._finish_correcting(created_at_ms, editor.get("1.0", "end"))
            return "break"

        def cancel(_event=None) -> str:
            self._finish_correcting(created_at_ms, None)
            return "break"  # Escape would otherwise close the drawer

        self._small_button(row, "Save", save).pack(side="right")
        self._small_button(row, "Cancel", cancel).pack(side="right", padx=6)
        tk.Label(
            row, text="Write what you really said", font=("Segoe UI", 7), fg=THEME["text_muted"], bg=THEME["bg_banner"],
        ).pack(side="left")
        editor.bind("<Control-Return>", save)
        editor.bind("<Escape>", cancel)
        editor.focus_force()

    def _start_correcting(self, created_at_ms: int) -> None:
        self._correcting_ms = created_at_ms
        self._refresh_history_view(reset_scroll=False)

    def _finish_correcting(self, created_at_ms: int, text: Optional[str]) -> None:
        self._correcting_ms = None
        if text is not None and text.strip():
            try:
                self.samples.set_correct_text(self.samples.path_for(created_at_ms), " ".join(text.split()))
            except (OSError, ValueError) as exc:
                logger.warning("Could not save the correction: %s", exc)
        self._refresh_history_view(reset_scroll=False)

    def _toggle_playing(self, created_at_ms: int) -> None:
        try:
            if self._playing_ms == created_at_ms:
                self._playing_ms = None
                stop_playing()
            else:
                seconds = play(self.samples.path_for(created_at_ms).with_suffix(".wav"))
                self._playing_ms = created_at_ms
                self.root.after(int(seconds * 1000) + 200, lambda: self._playing_ended(created_at_ms))
        except Exception as exc:  # no speaker, or the file is gone
            self._playing_ms = None
            logger.warning("Could not play the recording: %s", exc)
        if self._correcting_ms is None:  # redrawing would lose a half-written correction
            self._refresh_history_view(reset_scroll=False)

    def _playing_ended(self, created_at_ms: int) -> None:
        if self._playing_ms == created_at_ms:
            self._playing_ms = None
            if self.is_history_open and self._correcting_ms is None:
                self._refresh_history_view(reset_scroll=False)

    def _refresh_history_after_dictation(self) -> None:
        if self.is_history_open and self._correcting_ms is None:
            self._refresh_history_view()

    # -------------------------------------------------------------------------
    # Drag Handling
    # -------------------------------------------------------------------------
    def _bind_drag_events(self) -> None:
        """Allow dragging floating pill across the monitor."""
        drag_targets = [
            self.container,
            self.edge_grip,
            self.card,
            self.title_label,
            self.status_label,
            self.text_frame,
            self.settings_drawer,
            self.history_drawer,
        ]
        for widget in drag_targets:
            widget.bind("<ButtonPress-1>", self._on_drag_start)
            widget.bind("<B1-Motion>", self._on_drag_motion)

    def _on_drag_start(self, event) -> None:
        self._drag_start_x = event.x_root - self.root.winfo_x()
        self._drag_start_y = event.y_root - self.root.winfo_y()

    def _on_drag_motion(self, event) -> None:
        x = event.x_root - self._drag_start_x
        y = event.y_root - self._drag_start_y
        self.root.geometry(f"+{x}+{y}")

    # -------------------------------------------------------------------------
    # Compact Mode: orb-only pill toggled by double-clicking the left edge grip
    # -------------------------------------------------------------------------
    def _draw_edge_grip(self, bg_color: str) -> None:
        """Paint the left edge grip: three small dots that hint it can be double-clicked."""
        self.edge_grip.config(bg=bg_color)
        self.edge_grip.delete("all")
        mid_x = COMPACT_GRIP_WIDTH / 2
        mid_y = max(self.edge_grip.winfo_height(), PILL_HEIGHT - 4) / 2
        for offset in (-6, 0, 6):
            self.edge_grip.create_oval(
                mid_x - 1.5, mid_y + offset - 1.5, mid_x + 1.5, mid_y + offset + 1.5,
                fill=THEME["text_subtle"], outline="",
            )

    def set_compact(self, compact: bool) -> None:
        """Collapse the pill to the record orb, or restore the full pill.

        The card's packed children (except the orb) are remembered with their pack
        options and restored in the same order, so new title-bar buttons need no
        changes here.
        """
        if compact == self.is_compact:
            return
        cur_x, cur_y = self.root.winfo_x(), self.root.winfo_y()
        if compact:
            if self.is_settings_open:
                self.close_settings()
            if self.is_history_open:
                self.close_history()
            self._compact_packed = []
            for widget in self.card.pack_slaves():
                if widget is self.orb_btn:
                    continue
                if widget is not self.cancel_btn:
                    info = dict(widget.pack_info())
                    info.pop("in", None)
                    self._compact_packed.append((widget, info))
                widget.pack_forget()
            self.orb_btn.pack_configure(padx=0)
            self.is_compact = True
            self.root.update_idletasks()
            width = self.container.winfo_reqwidth()
        else:
            self.orb_btn.pack_configure(padx=(0, 10))
            for widget, info in self._compact_packed:
                widget.pack(**info)
            self._compact_packed = []
            if self.recorder.is_recording:
                self.cancel_btn.pack(side="right", before=self.text_frame, padx=(2, 4))
            self.is_compact = False
            width = PILL_WIDTH
        self._sync_ink_layout()
        self.root.geometry(f"{width}x{PILL_HEIGHT}+{cur_x}+{cur_y}")

    # -------------------------------------------------------------------------
    # Compact Mode: "writing" animation under the orb while transcribing & typing
    # -------------------------------------------------------------------------
    def _start_inking(self) -> None:
        """Show that text is being transcribed and typed; visible in compact mode, where no text is."""
        self._is_inking = True
        self._ink_step = 0
        self._sync_ink_layout()
        if self._ink_after_id is None:
            self._ink_tick()

    def _stop_inking(self) -> None:
        self._is_inking = False
        if self._ink_after_id is not None:
            self.root.after_cancel(self._ink_after_id)
            self._ink_after_id = None
        self._sync_ink_layout()

    def _sync_ink_layout(self) -> None:
        """Make room under the orb for the stroke only while inking in compact mode."""
        show = self._is_inking and self.is_compact
        self.orb_btn.config(height=ORB_INK_HEIGHT if show else ORB_SIZE)
        self.card.config(pady=3 if show else 8)
        if show:
            self._draw_ink_stroke(self._ink_step)
        else:
            self.orb_btn.delete("ink")

    def _ink_tick(self) -> None:
        self._ink_after_id = None
        if not self._is_inking:
            return
        if self.is_compact:
            self._draw_ink_stroke(self._ink_step)
        self._ink_step = (self._ink_step + 1) % (INK_STROKE_STEPS + INK_HOLD_STEPS)
        self._ink_after_id = self.root.after(INK_TICK_MS, self._ink_tick)

    def _draw_ink_stroke(self, step: int) -> None:
        """Draw the stroke written so far, with the pen nib at its tip."""
        self.orb_btn.delete("ink")
        points = ink_stroke_points(step)
        if len(points) >= 4:
            self.orb_btn.create_line(
                *points, fill=THEME["accent_amber"], width=1.6, smooth=True, capstyle="round", tags="ink",
            )
        nib_x, nib_y = points[-2], points[-1]
        self.orb_btn.create_oval(
            nib_x - 1.8, nib_y - 1.8, nib_x + 1.8, nib_y + 1.8,
            fill=THEME["accent_amber_border"], outline="", tags="ink",
        )

    def toggle_compact(self) -> None:
        self.set_compact(not self.is_compact)

    def _on_edge_grip_double_click(self, event) -> None:
        # Tk also fires <Double-Button-1> for the 3rd and 4th click of a fast burst;
        # ignore those so a triple-click does not collapse and immediately expand.
        last = self._compact_toggled_at
        if last is not None and 0 <= event.time - last < COMPACT_TOGGLE_DEBOUNCE_MS:
            return
        self._compact_toggled_at = event.time
        self.toggle_compact()

    # -------------------------------------------------------------------------
    # Settings & History Drawer Toggles
    # -------------------------------------------------------------------------
    def open_settings(self) -> None:
        if self.is_settings_open:
            return
        self.set_compact(False)
        if self.is_history_open:
            self.close_history()
        self.is_settings_open = True
        self.settings_btn.config(fg=THEME["accent_red"], bg=THEME["bg_card_hover"])
        self.card.pack_configure(fill="x", expand=False)
        self.drawer_divider.pack(fill="x", side="top")
        self.settings_drawer.pack(fill="both", expand=True, side="top")
        cur_x, cur_y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{PILL_WIDTH}x{min(SETTINGS_HEIGHT, self.root.winfo_screenheight() - 40)}+{cur_x}+{cur_y}")
        self._refresh_all_model_cards()
        self._sync_settings_flush_button()
        self._refresh_cleanup_status()

    def close_settings(self) -> None:
        if not self.is_settings_open:
            return
        self._save_vocabulary()
        self.is_settings_open = False
        self._reset_settings_flush_confirm()
        self.settings_btn.config(fg=THEME["text_subtle"], bg=THEME["bg_card"])
        self.drawer_divider.pack_forget()
        self.settings_drawer.pack_forget()
        self.card.pack_configure(fill="both", expand=True)
        cur_x, cur_y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{PILL_WIDTH}x{PILL_HEIGHT}+{cur_x}+{cur_y}")

    def toggle_settings(self) -> None:
        if self.is_settings_open:
            self.close_settings()
        else:
            self.open_settings()

    def open_history(self) -> None:
        if self.is_history_open:
            return
        self.set_compact(False)
        if self.is_settings_open:
            self.close_settings()
        self.is_history_open = True
        self._draw_history_icon(THEME["accent_red"], THEME["bg_card_hover"])
        self.card.pack_configure(fill="x", expand=False)
        self.drawer_divider.pack(fill="x", side="top")
        self.history_drawer.pack(fill="both", expand=True, side="top")
        if self.save_recordings:
            self.recordings_hint.pack_forget()
        else:
            self.recordings_hint.pack(fill="x", pady=(0, 4), before=self._history_list_outer)
        cur_x, cur_y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{PILL_WIDTH}x{EXPANDED_HEIGHT}+{cur_x}+{cur_y}")
        self._refresh_history_view()

    def _open_tests_tab(self) -> None:
        self.open_settings()
        self.show_settings_tab("Tests")

    def close_history(self) -> None:
        if not self.is_history_open:
            return
        self.is_history_open = False
        self._correcting_ms = None
        self._reset_history_clear_confirm()
        self._draw_history_icon(THEME["text_subtle"], THEME["bg_card"])
        self.drawer_divider.pack_forget()
        self.history_drawer.pack_forget()
        self.card.pack_configure(fill="both", expand=True)
        cur_x, cur_y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{PILL_WIDTH}x{PILL_HEIGHT}+{cur_x}+{cur_y}")

    def toggle_history(self) -> None:
        if self.is_history_open:
            self.close_history()
        else:
            self.open_history()

    def _on_lang_menu_changed(self, selected_label: str) -> None:
        target_lang = "en"
        for lbl, key in AVAILABLE_LANGUAGES:
            if lbl == selected_label:
                target_lang = key
                break
        self.current_language = target_lang
        self._save_settings()
        logger.info("Spoken language changed to: %s", target_lang)

    def _on_cleanup_changed(self, selected_label: str) -> None:
        self.current_cleanup = CLEANUP_MODES[selected_label]
        self.cleanup_hint_label.config(text=CLEANUP_HINTS[self.current_cleanup])
        self._sync_memory()
        self._save_settings()
        self._prepare_ai()
        self._show_idle_title()
        self._refresh_cleanup_status()

    def _save_vocabulary(self) -> None:
        value = self.vocabulary_var.get()[:512]
        self.vocabulary_var.set(value)
        if value != self.current_vocabulary:
            self.current_vocabulary = value
            self.transcriber.reset_context()
            self._save_settings()

    def _on_context_changed(self) -> None:
        self.use_context = bool(self.context_var.get())
        self.transcriber.reset_context()
        self._save_settings()

    def _toggle_handsfree(self) -> None:
        if self.handsfree is not None:
            self.handsfree.stop()
            self.handsfree = None
        if not self.handsfree_var.get():
            self._reset_ui_idle()
            return
        if self.recorder.is_recording or self._is_inking:
            self.handsfree_var.set(False)
            self.status_label.config(text="Finish the current recording first")
            return
        self._save_vocabulary()

        def state_changed(text: str) -> None:
            def update() -> None:
                if self.handsfree is listener:
                    self.status_label.config(text=text)
                    if "unavailable" in text:
                        self.handsfree_var.set(False)
                        self.handsfree = None
            self._run_on_ui(update)

        listener = HandsFreeListener(
            lambda wav, pcm: self._run_on_ui(lambda: self._on_handsfree_utterance(wav, pcm)), state_changed,
        )
        self.handsfree = listener
        self.status_label.config(text="Starting local wake-word listener...")
        listener.start()

    def _on_handsfree_utterance(self, wav: bytes, pcm: bytes) -> None:
        if self.handsfree is None or self.recorder.is_recording or self._is_inking:
            return
        self.title_label.config(text="Flow Inking...", fg=THEME["accent_amber"])
        self.status_label.config(text="Hands-free: transcribing")
        self._start_inking()
        threading.Thread(target=self._process_pipeline, args=(wav, pcm), daemon=True).start()

    def _refresh_cleanup_status(self) -> None:
        self._cleanup_probe_generation += 1
        generation = self._cleanup_probe_generation
        mode = self.current_cleanup
        self.cleanup_status_label.config(text="Checking cleanup provider...")

        def worker() -> None:
            try:
                label = self.transcriber.cleanup_status(mode)
            except Exception:
                label = "Cleanup status unavailable"

            def update() -> None:
                if generation == self._cleanup_probe_generation:
                    self.cleanup_status_label.config(text=label)

            self._run_on_ui(update)

        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------------------
    # Model Loading & Switching
    # -------------------------------------------------------------------------
    def _select_model(self, model_id: str) -> None:
        if model_id == self.current_model:
            return
        if not check_is_cached(model_id):
            self.status_label.config(text=f"Please download {model_id} first")
            self._start_model_download(model_id)
            return

        self.current_model = model_id
        self._save_settings()
        self._refresh_all_model_cards()
        self._switch_model(model_id)

    def _start_model_download(self, model_id: str) -> None:
        if model_id in self.downloading_models:
            return

        self.downloading_models[model_id] = "Connecting..."
        self._refresh_model_card(model_id)
        self.status_label.config(text=f"Downloading {model_id}...")

        def _worker():
            try:
                engine_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "services", "yapper-engine"))
                if engine_path not in sys.path:
                    sys.path.insert(0, engine_path)
                from src.engine.model_loader import ensure_model_ready

                def _prog(pct, msg):
                    pct_str = f"{int(pct * 100)}%"
                    self.downloading_models[model_id] = pct_str
                    self._run_on_ui(lambda: self._refresh_model_card(model_id))
                    self._run_on_ui(lambda: self.status_label.config(text=f"Fetching {model_id} ({pct_str})..."))

                ensure_model_ready(model_id, progress_callback=_prog)
                self.downloading_models.pop(model_id, None)

                def _on_done():
                    self._refresh_all_model_cards()
                    self.status_label.config(text=f"✓ {model_id} downloaded!")
                    self.root.after(2500, self._reset_ui_idle)

                self._run_on_ui(_on_done)
            except Exception as exc:
                logger.error("Download failed for '%s': %s", model_id, exc)
                self.downloading_models.pop(model_id, None)
                def _on_err():
                    self._refresh_model_card(model_id)
                    self.status_label.config(text=f"Error downloading {model_id}")
                    self.root.after(3000, self._reset_ui_idle)
                self._run_on_ui(_on_err)

        threading.Thread(target=_worker, daemon=True).start()

    def _switch_model(self, target_model: str) -> None:
        old_model = self.current_model
        self.current_model = target_model
        self._save_settings()

        self.is_model_ready = False
        self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_amber"], outline=THEME["accent_amber_border"])
        self.status_label.config(text=f"Loading {target_model}...")
        self._refresh_all_model_cards()

        def _worker():
            try:
                engine_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "services", "yapper-engine"))
                if engine_path not in sys.path:
                    sys.path.insert(0, engine_path)
                from src.engine.model_loader import ensure_model_ready
                from src.engine.transcription import get_transcriber, release_other_local_models

                def _prog(pct, msg):
                    self._run_on_ui(lambda: self.status_label.config(text=f"{msg}"))

                ensure_model_ready(target_model, progress_callback=_prog)
                transcriber = get_transcriber(model_size=target_model)
                if hasattr(transcriber, "_get_model"):
                    transcriber._get_model()
                release_other_local_models(keep=target_model)

                def _on_ready():
                    self._set_model_ready()
                    self._refresh_all_model_cards()
                    logger.info("Switched to model '%s' successfully.", target_model)

                self._run_on_ui(_on_ready)
            except Exception as exc:
                logger.error("Failed to load model '%s': %s", target_model, exc)
                def _on_fail():
                    self.status_label.config(text=f"Error loading {target_model}")
                    self.current_model = old_model
                    self._set_model_ready()
                    self._refresh_all_model_cards()
                self._run_on_ui(_on_fail)

        threading.Thread(target=_worker, daemon=True).start()

    def _prewarm_model_pipeline(self) -> None:
        """Pre-warm model weights on launch so speech transcription is instant."""
        try:
            if self.transcriber.check_health():
                logger.info("Connected to Yapper Engine HTTP backend.")
                self._run_on_ui(self._set_model_ready)
                return

            self._run_on_ui(lambda: self.status_label.config(text=f"Verifying {self.current_model}..."))
            engine_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "services", "yapper-engine"))
            if engine_path not in sys.path:
                sys.path.insert(0, engine_path)
            from src.engine.transcription import get_transcriber
            from src.engine.model_loader import ensure_model_ready

            def _prog(pct, msg):
                self._run_on_ui(lambda: self.status_label.config(text=f"{msg}"))

            ensure_model_ready(self.current_model, progress_callback=_prog)
            transcriber = get_transcriber(model_size=self.current_model)
            if hasattr(transcriber, "_get_model"):
                self._run_on_ui(lambda: self.status_label.config(text=f"Loading {self.current_model}..."))
                transcriber._get_model()

            self._run_on_ui(self._set_model_ready)
        except Exception as exc:
            logger.warning("Pre-warm completed with notice: %s", exc)
            self._run_on_ui(self._set_model_ready)

    def _set_model_ready(self) -> None:
        self.is_model_ready = True
        self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_red"], outline=THEME["accent_red_border"])
        self.orb_btn.itemconfigure(self.orb_stop_icon, state="hidden")
        self._show_idle_title()
        self.status_label.config(text=self._idle_status())
        if self.card_widgets:
            self._refresh_all_model_cards()
        self._prepare_ai()

    # -------------------------------------------------------------------------
    # Recording Control Lifecycle
    # -------------------------------------------------------------------------
    def toggle_recording(self) -> None:
        if not self.is_model_ready:
            self.status_label.config(text="Model warming up, please wait...")
            return

        if not self.recorder.is_recording:
            self.start_recording()
        else:
            self.stop_recording()

    def start_recording(self) -> None:
        if self.recorder.is_recording:
            return
        if self._is_inking:
            return
        if self.handsfree is not None:
            self.handsfree_var.set(False)
            self._toggle_handsfree()
        if self.is_settings_open:
            self.close_settings()
        if self.is_history_open:
            self.close_history()

        try:
            self.recorder.start()
        except Exception:
            self.status_label.config(text="Mic Error!")
            return

        self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_red_hover"], outline=THEME["accent_red_pulse"])
        self.orb_btn.itemconfigure(self.orb_stop_icon, state="normal")
        self.title_label.config(text="Listening...", fg=THEME["accent_red"])
        self.status_label.config(text=f"{DEFAULT_HOTKEY_LABEL} to stop")
        if not self.is_compact:
            self.cancel_btn.pack(side="right", before=self.text_frame, padx=(2, 4))
        self._start_recording_pulse()
        self._prepare_ai()

    def _start_recording_pulse(self) -> None:
        self._pulse_state = False
        self._pulse_tick()

    def _pulse_tick(self) -> None:
        if not self.recorder.is_recording or self._stop_pending:
            return
        self._pulse_state = not self._pulse_state
        fill_col = THEME["accent_red_hover"] if self._pulse_state else THEME["accent_red"]
        outline_col = THEME["accent_red_pulse"] if self._pulse_state else THEME["accent_red_border"]
        self.orb_btn.itemconfig(self.orb_circle, fill=fill_col, outline=outline_col)
        self.root.after(450, self._pulse_tick)

    def cancel_recording(self) -> None:
        if not self.recorder.is_recording:
            return
        self._stop_pending = False
        self.recorder.cancel()
        self.cancel_btn.pack_forget()

        self.orb_btn.itemconfigure(self.orb_stop_icon, state="hidden")
        self.orb_btn.itemconfig(self.orb_circle, fill=THEME["text_subtle"], outline="#5C4D44")
        self._show_idle_title()
        self.status_label.config(text="Cancelled")
        self.root.after(700, self._reset_ui_idle)

    def stop_recording(self) -> None:
        """Stop after a short tail: what was said just before the key press has not arrived yet."""
        if not self.recorder.is_recording or self._stop_pending:
            return
        self._stop_pending = True
        self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_amber"], outline=THEME["accent_amber_border"])
        self.title_label.config(text="Finishing...", fg=THEME["accent_amber"])
        self.root.after(self.recorder.tail_ms(), self._finish_recording)

    def _finish_recording(self) -> None:
        if not self._stop_pending:
            return
        self._stop_pending = False
        if not self.recorder.is_recording:
            return

        result = self.recorder.stop()
        self.cancel_btn.pack_forget()

        if result is None:
            self._reset_ui_idle()
            return

        wav_bytes, pcm_bytes = result
        self.orb_btn.itemconfigure(self.orb_stop_icon, state="hidden")
        self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_amber"], outline=THEME["accent_amber_border"])
        self.title_label.config(text="Flow Inking...", fg=THEME["accent_amber"])
        self.status_label.config(text="Transcribing & typing...")
        self._start_inking()

        threading.Thread(target=self._process_pipeline, args=(wav_bytes, pcm_bytes), daemon=True).start()

    def _process_pipeline(self, wav_bytes: bytes, pcm_bytes: bytes) -> None:
        try:
            t0 = time.perf_counter()
            final_text = self.transcriber.transcribe(
                wav_bytes=wav_bytes,
                pcm_bytes=pcm_bytes,
                language=self.current_language,
                model=self.current_model,
                postprocess=self.current_cleanup,
                vocabulary=self.current_vocabulary,
                use_context=self.use_context,
            )
            duration_ms = int((time.perf_counter() - t0) * 1000)
            created_at_ms = time.time_ns() // 1_000_000  # ties the history entry to its recording
            self._run_on_ui(lambda: self._on_transcription_finished(final_text, duration_ms, created_at_ms))
            if self.save_recordings:
                self._keep_sample(wav_bytes, final_text, duration_ms, created_at_ms)
        except Exception as exc:
            logger.error("Processing pipeline error: %s", exc, exc_info=True)
            self._run_on_ui(self._reset_ui_idle)

    def _record_history_async(self, text: str, duration_ms: int, created_at_ms: Optional[int] = None) -> None:
        """Persist finalized utterance into local SQLite on a background thread."""
        language = self.current_language
        model = self.current_model

        def _worker() -> None:
            try:
                self.history_store.add(
                    text=text,
                    language=language,
                    model=model,
                    backend="hud",
                    duration_ms=duration_ms,
                    created_at_ms=created_at_ms,
                )
                self._run_on_ui(self._refresh_history_after_dictation)
            except Exception as exc:
                logger.warning("Failed to record history entry: %s", exc)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_transcription_finished(
        self, final_text: str, duration_ms: int = 0, created_at_ms: Optional[int] = None
    ) -> None:
        self._note_cleanup_result()
        if final_text:
            logger.info("Transcription completed (%d characters)", len(final_text))
            self._record_history_async(final_text, duration_ms, created_at_ms)
            self.title_label.config(text="Pasting...", fg=THEME["text_primary"])
            self.injector.inject_text(final_text, root_window=self.root, on_complete=self._reset_ui_idle)
        else:
            logger.info("No speech detected or empty transcription.")
            self._reset_ui_idle()

    def _reset_ui_idle(self) -> None:
        self._stop_inking()
        self.cancel_btn.pack_forget()
        self.orb_btn.itemconfigure(self.orb_stop_icon, state="hidden")
        self.orb_btn.itemconfig(self.orb_circle, fill=THEME["accent_red"], outline=THEME["accent_red_border"])
        self._show_idle_title()
        self.status_label.config(text=self._idle_status())
        if self.handsfree is not None:
            self.handsfree.resume()
            self.status_label.config(text="Waiting for wake word")

    def _on_escape_pressed(self, event=None) -> None:
        if self.recorder.is_recording:
            self.cancel_recording()
        elif self.is_history_open:
            self.close_history()
        elif self.is_settings_open:
            self.close_settings()
        else:
            self.quit_app()

    def _show_in_taskbar(self) -> None:
        show_in_taskbar(self.root, get_asset_path("yapper.ico"))

    def minimize_app(self) -> None:
        """Minimize the HUD to the taskbar; the global hotkey keeps working."""
        minimize_window(self.root, on_restore=self._show_in_taskbar)

    def quit_app(self) -> None:
        if self.handsfree is not None:
            self.handsfree.stop()
        if self.recorder.is_recording:
            self.recorder.cancel()
        self.root.withdraw()  # the window closes at once; freeing the model may take a moment
        self.root.update_idletasks()
        self.transcriber.reset_context()
        if self.current_cleanup in ("auto", "local_llm"):
            self.transcriber.release_models()
        self.transcriber.close()
        self.hotkey_listener.stop()
        self.history_store.close()
        self.root.destroy()
        sys.exit(0)

    def run(self) -> None:
        self.root.mainloop()


def run_hud() -> None:
    """Convenience launcher for Yapper Desktop HUD."""
    from .config import IS_MAC
    os_name = "macOS" if IS_MAC else "Windows"
    print("==================================================================")
    print(f" 🎙️ YAPPER DESKTOP VOICE HUD ({os_name} · Universal Voice Dictation)")
    print("==================================================================")
    print(" • Widget will float in top-right of your screen.")
    print(" • Click anywhere in VS Code, Notion, Slack, Word, or Chrome.")
    print(f" • Press {DEFAULT_HOTKEY_LABEL} anywhere on {os_name} to speak.")
    print(f" • Press {DEFAULT_HOTKEY_LABEL} again to stop and automatically type!")
    print(" • Click 'Cancel' or press Esc while recording to abort.")
    print(" • Drag the widget anywhere on your screen.")
    print("==================================================================")
    hud = YapperDesktopHUD()
    hud.run()
