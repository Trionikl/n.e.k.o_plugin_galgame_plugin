"""Глобальный хоткей для режима hotkey_3d.

Лёгкий low-level keyboard hook (Windows) для детекции пользовательского
комбо (например, ``ctrl+shift+s``). При нажатии вызывает callback с
полным скриншотом.

На non-Windows платформах (macOS/Linux) хоткей недоступен — модуль
возвращает ``False`` при ``start()``.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

# ─── Парсинг комбо ────────────────────────────────────────────────────────────

_MODIFIER_NAMES: dict[str, int] = {
    "ctrl": 0x11,   # VK_CONTROL
    "shift": 0x10,  # VK_SHIFT
    "alt": 0x12,    # VK_MENU
    "win": 0x5B,    # VK_LWIN
    "meta": 0x5B,   # alias
    "command": 0x5B,
}

# ASCII letters + digits: VK = ord()
# Numpad 0-9: 0x60-0x69
# F1-F24: 0x70-0x87


def parse_hotkey_combo(combo: str) -> tuple[list[int], int] | None:
    """Разобрать строку комбо на список VK-кодов модификаторов + основной VK.

    :param combo: строка вида ``"ctrl+shift+s"``.
    :return: кортеж ``(mod_vks, main_vk)`` или ``None`` при невалидном вводе.
    """
    normalized = combo.strip().lower()
    if not normalized:
        return None
    parts = [p.strip() for p in normalized.split("+") if p.strip()]
    if len(parts) < 1:
        return None

    mods: list[int] = []
    main_vk = 0
    for part in parts:
        vk = _resolve_vk(part)
        if vk is None:
            return None
        if vk in _MODIFIER_NAMES.values():
            mods.append(vk)
        else:
            if main_vk != 0:
                return None  # только один основной ключ
            main_vk = vk
    if main_vk == 0:
        return None
    return mods, main_vk


def _resolve_vk(token: str) -> int | None:
    """Преобразовать токен в VK-код."""
    token = token.strip().lower()
    if token in _MODIFIER_NAMES:
        return _MODIFIER_NAMES[token]
    if len(token) == 1:
        return ord(token.upper())
    # F1-F24
    m = re.fullmatch(r"f(\d{1,2})", token)
    if m:
        num = int(m.group(1))
        if 1 <= num <= 24:
            return 0x6F + num
    # numpad 0-9
    m = re.fullmatch(r"num_?(\d)", token)
    if m:
        return 0x60 + int(m.group(1))
    return None


# ─── Монитор ──────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class HotkeyTriggerEvent:
    """Событие срабатывания хоткея."""

    timestamp: float
    key_combo: str


class GlobalHotkeyMonitor:
    """Глобальный хоткей-монитор (Windows low-level keyboard hook).

    Вызывает ``on_trigger`` callback в главном потоке при совпадении
    пользовательского комбо. Не блокирует ввод (CallNextHookEx).

    Использование::

        monitor = GlobalHotkeyMonitor(
            combo="ctrl+shift+s",
            time_fn=time.time,
            on_trigger=lambda ev: handle_screenshot(ev),
        )
        monitor.start()
        ...
        monitor.stop()
    """

    def __init__(
        self,
        *,
        combo: str,
        time_fn: Callable[[], float] | None = None,
        on_trigger: Callable[[HotkeyTriggerEvent], None] | None = None,
        logger: Any | None = None,
    ) -> None:
        self._combo = combo
        self._mods, self._main_vk = (
            parse_hotkey_combo(combo) or ([], 0)
        )
        self._time_fn = time_fn or time.time
        self._on_trigger = on_trigger
        self._logger = logger
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._hook_handle = 0
        self._thread_id = 0
        self._callback = None
        self._active_mods: set[int] = set()
        self._lock = threading.Lock()

    @property
    def combo(self) -> str:
        return self._combo

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """Запустить хоткей-монитор (только Windows)."""
        if os.name != "nt":
            if self._logger:
                self._logger.debug("GlobalHotkeyMonitor: non-Windows, skip")
            return False
        if self.is_running:
            return True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="galgame-global-hotkey",
            daemon=True,
        )
        self._thread.start()
        # Дать потоку время инициализироваться
        time.sleep(0.1)
        return self.is_running

    def stop(self, *, join_timeout: float = 1.0) -> None:
        self._stop.set()
        thread = self._thread
        if os.name == "nt" and self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(
                    int(self._thread_id), 0x0012, 0, 0
                )
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)
        if thread is not None and not thread.is_alive() and self._thread is thread:
            self._thread = None

    def _run(self) -> None:
        try:
            from ctypes import wintypes

            low_level_proc = getattr(ctypes, "WINFUNCTYPE", None)
            if low_level_proc is None:
                return
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self._thread_id = int(kernel32.GetCurrentThreadId())

            class KBDLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [
                    ("vkCode", wintypes.DWORD),
                    ("scanCode", wintypes.DWORD),
                    ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.c_void_p),
                ]

            proc_type = low_level_proc(
                ctypes.c_longlong,
                ctypes.c_int,
                wintypes.WPARAM,
                wintypes.LPARAM,
            )
            hhook_type = getattr(wintypes, "HHOOK", wintypes.HANDLE)
            hinstance_type = getattr(wintypes, "HINSTANCE", wintypes.HANDLE)
            user32.CallNextHookEx.restype = ctypes.c_longlong
            user32.CallNextHookEx.argtypes = [
                hhook_type,
                ctypes.c_int,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]

            VK_MENU = 0x12
            VK_SHIFT = 0x10
            VK_CONTROL = 0x11
            VK_LWIN = 0x5B
            VK_RWIN = 0x5C

            def keyboard_callback(n_code: int, w_param: int, l_param: int):
                message = int(w_param)
                if n_code >= 0 and message in (0x0100, 0x0104, 0x0101, 0x0105):
                    # WM_KEYDOWN=0x0100, WM_SYSKEYDOWN=0x0104,
                    # WM_KEYUP=0x0101, WM_SYSKEYUP=0x0105
                    try:
                        payload = ctypes.cast(
                            l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)
                        ).contents
                        vk = int(payload.vkCode or 0)
                        with self._lock:
                            if message in (0x0100, 0x0104):  # key down
                                if vk in (VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN):
                                    self._active_mods.add(vk)
                                elif vk == self._main_vk:
                                    # Проверяем совпадение модификаторов
                                    required_mods = set(self._mods)
                                    # VK_RWIN эквивалентен VK_LWIN
                                    active_win = (
                                        VK_LWIN if VK_LWIN in self._active_mods or VK_RWIN in self._active_mods
                                        else None
                                    )
                                    active_normalized = set()
                                    for m in self._active_mods:
                                        if m == VK_RWIN:
                                            active_normalized.add(VK_LWIN)
                                        else:
                                            active_normalized.add(m)
                                    if active_normalized == required_mods:
                                        self._trigger()
                            else:  # key up
                                self._active_mods.discard(vk)
                    except Exception as exc:
                        if self._logger:
                            self._logger.debug("hotkey callback error: {}", exc)
                return user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            self._callback = proc_type(keyboard_callback)
            user32.SetWindowsHookExW.restype = hhook_type
            user32.SetWindowsHookExW.argtypes = [
                ctypes.c_int,
                proc_type,
                hinstance_type,
                wintypes.DWORD,
            ]
            self._hook_handle = int(
                user32.SetWindowsHookExW(0x0013, self._callback, 0, 0)  # WH_KEYBOARD_LL
            )
            if not self._hook_handle:
                if self._logger:
                    self._logger.warning("GlobalHotkeyMonitor: hook failed to install")
                return

            msg = wintypes.MSG()
            while not self._stop.is_set():
                result = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
                if result <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hook_handle:
                try:
                    ctypes.windll.user32.UnhookWindowsHookEx(self._hook_handle)
                except Exception:
                    pass
            self._hook_handle = 0
            self._thread_id = 0

    def _trigger(self) -> None:
        """Вызвать callback в безопасном контексте (из hook-потока)."""
        event = HotkeyTriggerEvent(
            timestamp=self._time_fn(),
            key_combo=self._combo,
        )
        callback = self._on_trigger
        if callback is None:
            return
        try:
            callback(event)
        except Exception as exc:
            if self._logger:
                self._logger.warning("hotkey on_trigger callback failed: {}", exc)
