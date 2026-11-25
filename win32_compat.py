"""Совместимость pywin32: фолбэк на ctypes.windll.user32 при ImportError.

Портативные сборки N.E.K.O Desktop комплектуются усечённым pywin32
(win32api/win32file есть, win32gui/win32process/win32ui — нет). Все
window-функции плагина дублируются здесь чистым ctypes: сигнатуры
совместимы с pywin32-эквивалентами, поэтому остальной код не меняется.

Каждая функция принимает lazy-флаг `force_ctypes` для тестов.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any, Callable

__all__ = [
    "has_pywin32",
    "import_win32gui",
    "import_win32process",
    "import_win32con",
    "import_win32ui",
    "enum_windows",
    "is_window_visible",
    "is_iconic",
    "is_window",
    "get_window_text",
    "get_window_rect",
    "get_window_thread_process_id",
    "get_foreground_window",
    "get_ancestor_root",
    "get_window_long_style",
]


def has_pywin32() -> bool:
    try:
        import win32gui  # noqa: F401
    except ImportError:
        return False
    return True


def import_win32gui(force_ctypes: bool = False) -> Any | None:
    """win32gui или None (тогда использовать функции этого модуля)."""
    if force_ctypes:
        return None
    try:
        import win32gui
        return win32gui
    except ImportError:
        return None


def import_win32process(force_ctypes: bool = False) -> Any | None:
    if force_ctypes:
        return None
    try:
        import win32process
        return win32process
    except ImportError:
        return None


def import_win32con(force_ctypes: bool = False) -> Any | None:
    if force_ctypes:
        return None
    try:
        import win32con
        return win32con
    except ImportError:
        return None


def import_win32ui(force_ctypes: bool = False) -> Any | None:
    if force_ctypes:
        return None
    try:
        import win32ui
        return win32ui
    except ImportError:
        return None


# --- ctypes-константы (win32con эквиваленты) ---
GA_ROOT = 2
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _user32() -> Any:
    user32 = ctypes.windll.user32
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    return user32


def enum_windows(callback: Callable[[int, Any], bool], lparam: Any = 0) -> None:
    """Эквивалент win32gui.EnumWindows: callback(hwnd, lparam) -> True/False."""
    user32 = _user32()
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        try:
            return bool(callback(int(hwnd), lparam))
        except Exception:
            return True  # прервать = False; продолжаем молча

    user32.EnumWindows(enum_proc(_cb), wintypes.LPARAM(int(lparam or 0)))


def is_window_visible(hwnd: int) -> bool:
    return bool(_user32().IsWindowVisible(int(hwnd)))


def is_iconic(hwnd: int) -> bool:
    return bool(_user32().IsIconic(int(hwnd)))


def is_window(hwnd: int) -> bool:
    return bool(_user32().IsWindow(int(hwnd)))


def get_window_text(hwnd: int) -> str:
    user32 = _user32()
    length = int(user32.GetWindowTextLengthW(int(hwnd)))
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(int(hwnd), buffer, length + 1)
    return str(buffer.value or "")


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = _RECT()
    if not _user32().GetWindowRect(int(hwnd), ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}")
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def get_window_thread_process_id(hwnd: int) -> tuple[int, int]:
    pid = wintypes.DWORD()
    _user32().GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
    return (0, int(pid.value or 0))


def get_foreground_window() -> int:
    return int(_user32().GetForegroundWindow() or 0)


def get_ancestor_root(hwnd: int) -> int:
    return int(_user32().GetAncestor(int(hwnd), GA_ROOT) or 0)


def get_window_long_style(hwnd: int) -> int:
    return int(_user32().GetWindowLongW(int(hwnd), GWL_STYLE))


def get_ancestor(hwnd: int, flag: int) -> int:
    """Эквивалент win32gui.GetAncestor(hwnd, flag)."""
    return int(_user32().GetAncestor(int(hwnd), int(flag)) or 0)


def get_client_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Эквивалент win32gui.GetClientRect (локальные координаты клиента)."""
    user32 = _user32()
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    rect = _RECT()
    if not user32.GetClientRect(int(hwnd), ctypes.byref(rect)):
        raise RuntimeError(f"GetClientRect failed for hwnd={hwnd}")
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def client_to_screen(hwnd: int, x: int, y: int) -> tuple[int, int]:
    """Эквивалент win32gui.ClientToScreen."""
    user32 = _user32()

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(_POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    point = _POINT(int(x), int(y))
    if not user32.ClientToScreen(int(hwnd), ctypes.byref(point)):
        raise RuntimeError(f"ClientToScreen failed for hwnd={hwnd}")
    return (int(point.x), int(point.y))
