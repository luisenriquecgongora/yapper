"""Native window helpers for the borderless HUD: taskbar presence and minimizing.

The HUD uses ``overrideredirect(True)`` to draw its own pill-shaped chrome. On
Windows, Tk gives such windows the ``WS_EX_TOOLWINDOW`` extended style, so the
shell leaves them out of the taskbar, and Tk refuses ``iconify()`` on them.
These helpers switch the window to ``WS_EX_APPWINDOW``, give it the app icon,
register it with the taskbar (``ITaskbarList::AddTab``), and minimize it by
briefly making it a normal window.
"""

from __future__ import annotations

import ctypes
import logging
import tkinter as tk
from pathlib import Path
from typing import Callable, Optional

from .config import IS_WINDOWS

logger = logging.getLogger("yapper.hud.window")

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
SM_CXICON = 11
SM_CXSMICON = 49
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1

# Icon handles must outlive the window that shows them.
_icon_handles: list = []


def taskbar_exstyle(exstyle: int) -> int:
    """Return the extended window style that makes a window appear in the taskbar."""
    return (exstyle & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW


def _user32():
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    return user32


def _frame_hwnd(root: tk.Misc) -> int:
    """Return the HWND of the Tk wrapper window that the shell sees."""
    root.update_idletasks()
    return _user32().GetParent(root.winfo_id()) or root.winfo_id()


def _set_frame_icon(user32, hwnd: int, ico_path: Path) -> None:
    """Send the .ico to the frame window; Tk does not do this for borderless windows."""
    for which, metric in ((ICON_BIG, SM_CXICON), (ICON_SMALL, SM_CXSMICON)):
        size = user32.GetSystemMetrics(metric)
        hicon = user32.LoadImageW(None, str(ico_path), IMAGE_ICON, size, size, LR_LOADFROMFILE)
        if hicon:
            _icon_handles.append(hicon)
            user32.SendMessageW(hwnd, WM_SETICON, which, hicon)


def _add_taskbar_tab(hwnd: int) -> None:
    """Ask the shell for a taskbar button through ``ITaskbarList::AddTab``.

    The shell decides whether a window gets a button when the window is first
    shown; Tk shows its borderless frame as a tool window, so changing the style
    afterwards is not enough on its own.
    """
    from ctypes import wintypes

    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)  # S_FALSE if already initialised
    clsid = _guid("{56FDF344-FD6D-11d0-958A-006097C9A090}")  # CLSID_TaskbarList
    iid = _guid("{56FDF342-FD6D-11d0-958A-006097C9A090}")  # IID_ITaskbarList
    taskbar = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(clsid), None, CLSCTX_INPROC_SERVER, ctypes.byref(iid), ctypes.byref(taskbar)
    )
    if hr != 0 or not taskbar:
        raise OSError(f"CoCreateInstance(TaskbarList) failed: {hr:#x}")
    vtable = ctypes.cast(taskbar, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents

    def method(index: int, *argtypes):
        return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[index])

    try:
        method(3)(taskbar)  # HrInit
        method(4, wintypes.HWND)(taskbar, hwnd)  # AddTab
    finally:
        method(2)(taskbar)  # Release


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> _GUID:
    guid = _GUID()
    if ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(guid)) != 0:
        raise ValueError(text)
    return guid


def show_in_taskbar(root: tk.Tk, ico_path: Optional[Path] = None) -> bool:
    """Give a borderless Tk window a taskbar button (with ``ico_path`` as its icon) on Windows.

    Returns True when applied.
    """
    if not IS_WINDOWS:
        return False
    try:
        user32 = _user32()
        hwnd = _frame_hwnd(root)
        exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, taskbar_exstyle(exstyle))
        if ico_path is not None and ico_path.is_file():
            _set_frame_icon(user32, hwnd, ico_path)
        _add_taskbar_tab(hwnd)
        return True
    except Exception as e:
        logger.debug("Could not add HUD to the taskbar: %s", e)
        return False


def minimize_window(root: tk.Tk, on_restore: Optional[Callable[[], None]] = None) -> None:
    """Minimize a borderless Tk window to the taskbar or dock.

    Tk cannot iconify an override-redirect window, and the Windows shell drops
    the taskbar button of one that is minimized through Win32. So the window
    becomes a normal one while minimized and turns borderless again as soon as
    it is shown; ``on_restore`` runs then (Tk rebuilds the native frame when the
    flag changes, so taskbar styling must be applied again).
    """
    root.overrideredirect(False)
    root.iconify()

    def _on_map(event: tk.Event) -> None:
        if event.widget is not root or root.state() == "iconic":
            return
        root.unbind("<Map>", bind_id)
        # Changing the flag rebuilds the native window, so wait until the
        # restore has finished instead of doing it inside the Map event.
        root.after(50, _make_borderless)

    def _make_borderless() -> None:
        root.overrideredirect(True)
        if on_restore is not None:
            on_restore()

    bind_id = root.bind("<Map>", _on_map, add="+")
