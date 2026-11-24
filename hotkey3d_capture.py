"""Hotkey3dCaptureService — захват полного экрана по глобальному хоткею.

Реализует режим ``hotkey_3d``:
- При нажатии пользовательского комбо (например, ``ctrl+shift+s``)
  захватывается полный скриншот основного монитора.
- Скриншот сохраняется в thread-safe контейнере и ждёт обработки
  в следующем тике OCR-менеджера.
- OCR-менеджер извлекает скриншот, прогоняет через RapidOCR и передаёт
  результат в ``_consume_ocr_text``.

На non-Windows платформах хоткей недоступен — сервис остаётся неактивным.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class Hotkey3dScreenshot:
    """Захваченный скриншот полного экрана."""

    image: Any  # PIL Image or raw bytes
    width: int
    height: int
    timestamp: float
    combo: str


class Hotkey3dCaptureService:
    """Сервис захвата полного экрана по хоткею.

    Логика:
    1. При ``start()`` создаётся :class:`GlobalHotkeyMonitor` с заданным
       комбо. При срабатывании — вызывается ``_on_hotkey``.
    2. ``_on_hotkey`` делает скриншот (mss → pyautogui → fallback) и
       сохраняет в ``_pending``.
    3. ``pop_screenshot()`` извлекает и очищает pending-скриншот.
       Вызывается из ``OcrReaderManager.tick()`` в режиме ``hotkey_3d``.
    """

    def __init__(
        self,
        *,
        combo: str = "ctrl+shift+s",
        time_fn: Any = None,
        logger: Any = None,
    ) -> None:
        self._combo = combo
        self._time_fn = time_fn or self._default_time
        self._logger = logger
        self._monitor = None
        self._pending: Hotkey3dScreenshot | None = None
        self._lock = threading.Lock()
        self._started = False
        self._capture_fn: Any = None  # ленивая инициализация

    @staticmethod
    def _default_time() -> float:
        import time
        return time.time()

    @property
    def combo(self) -> str:
        return self._combo

    @property
    def is_active(self) -> bool:
        return self._started

    def start(self) -> bool:
        """Запустить хоткей-монитор. Возвращает True при успехе."""
        if self._started:
            return True
        try:
            from .global_hotkey import GlobalHotkeyMonitor
        except ImportError:
            if self._logger:
                self._logger.warning("Hotkey3d: global_hotkey module unavailable")
            return False

        self._monitor = GlobalHotkeyMonitor(
            combo=self._combo,
            time_fn=self._time_fn,
            on_trigger=self._on_hotkey,
            logger=self._logger,
        )
        started = self._monitor.start()
        if started:
            self._started = True
            if self._logger:
                self._logger.info("Hotkey3d capture service started (combo={})", self._combo)
        return started

    def stop(self) -> None:
        if self._monitor is not None:
            self._monitor.stop()
            self._monitor = None
        self._started = False

    def pop_screenshot(self) -> Hotkey3dScreenshot | None:
        """Извлечь pending-скриншот (атомарно). None если нет."""
        with self._lock:
            screenshot = self._pending
            self._pending = None
            return screenshot

    def _on_hotkey(self, event: Any) -> None:
        """Callback от GlobalHotkeyMonitor: сделать скриншот."""
        ts = self._time_fn()
        combo = str(getattr(event, "key_combo", self._combo))
        try:
            image, width, height = self._capture_full_screen()
        except Exception as exc:
            if self._logger:
                self._logger.warning("Hotkey3d full-screen capture failed: {}", exc)
            return

        with self._lock:
            self._pending = Hotkey3dScreenshot(
                image=image,
                width=width,
                height=height,
                timestamp=ts,
                combo=combo,
            )
        if self._logger:
            self._logger.debug(
                "Hotkey3d screenshot captured: {}x{} (combo={})",
                width, height, combo,
            )

    def _capture_full_screen(self) -> tuple[Any, int, int]:
        """Захватить полный экран. Возвращает (PIL_Image, width, height)."""
        if self._capture_fn is None:
            self._init_capture_fn()
        return self._capture_fn()

    def _init_capture_fn(self) -> None:
        """Ленивая инициализация функции захвата (mss → pyautogui)."""
        # Попытка 1: mss (быстрый, без GDI)
        try:
            import mss
            import mss.tools

            def _mss_capture():
                with mss.mss() as sct:
                    monitor = sct.monitors[1]  # primary
                    shot = sct.grab(monitor)
                    img = _mss_to_pil(shot)
                    return img, img.width, img.height

            self._capture_fn = _mss_capture
            return
        except ImportError:
            pass

        # Попытка 2: pyautogui
        try:
            import pyautogui

            def _pyautogui_capture():
                img = pyautogui.screenshot()
                return img, img.width, img.height

            self._capture_fn = _pyautogui_capture
            return
        except ImportError:
            pass

        # Fallback: raise
        def _unavailable():
            raise RuntimeError("No screen capture backend available (mss/pyautogui)")

        self._capture_fn = _unavailable


def _mss_to_pil(shot: Any) -> Any:
    """Преобразовать mss Shot в PIL Image (без сохранения на диск)."""
    from PIL import Image
    import io

    raw = shot.rgb  # bytes in RGB
    size = (shot.width, shot.height)
    return Image.frombytes("RGB", size, raw)
