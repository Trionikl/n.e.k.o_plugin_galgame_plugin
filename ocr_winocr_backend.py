from __future__ import annotations

import logging
import re
import sys
import threading
import time
from typing import Any

from .trace_log import trace
from .ocr_runtime_types import OcrTextBox

__all__ = ["WinOcrBackend"]

# Loguru-style ({}) логгер рантайма N.E.K.O; fallback на стандартный logging,
# если бэкенд создан без логгера (тестовые сценарии).
_MODULE_LOGGER = logging.getLogger("galgame_plugin.winocr")

# Скриптовые детекторы для автопереключения языка (ru/en).
_CYRILLIC_CHAR_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")

# Минимальное число букв скрипта, необходимое для уверенного переключения.
_LANG_DETECT_MIN_EVIDENCE = 3

# Сколько разных реплик с латиницей и полным отсутствием кириллицы подряд
# нужно, чтобы auto-режим переключился с "ru" на "en". Латинские имена
# спикеров ("Akiyama Sora М-может быть...") или шум распознавания не должны
# уводить бэкенд с кириллицы: латиница в русской реплике почти всегда имя
# собственное, а после переключения на "en" Windows OCR начинает
# транслитерировать кириллицу (T-Tbl cKQ3an) — и обратно уже не вернуться.
_LANG_SWITCH_TO_EN_STREAK = 3


def _to_bgr_array(image: Any) -> Any:
    """Нормализует входное изображение в BGR-massiv OpenCV.

    Capture-бэкенды возвращают уже вырезанную ROI-область диалога (PIL RGB).
    Вызов ``winocr.recognize_cv2_sync`` требует cv2, которого в зависимостях
    плагина нет, поэтому конверсия в RGBA делается здесь чистым numpy:
    BGR -> RGBA (дописывается непрозрачный альфа-канал), чтобы WinOCR не
    зависел от opencv: портативные сборки без cv2 оставались без Windows OCR
    и падали в RapidOCR (ValueError: character must not be None).
    """
    import numpy as np

    from PIL import Image

    if isinstance(image, Image.Image):
        rgb = np.asarray(image.convert("RGB"))
        # RGB -> BGR: обращение последней оси (чистый numpy; view без копии
        # до передачи дальше; np.ascontiguousarray гарантирует совместимый
        # layout для WinRT-интеропа).
        return np.ascontiguousarray(rgb[:, :, ::-1])
    if isinstance(image, np.ndarray):
        if image.ndim == 3 and image.shape[2] >= 3:
            # Считаем вход RGB (capture-путь плагина) и переводим в BGR.
            return np.ascontiguousarray(image[:, :, :3][:, :, ::-1])
        # Считаем вход уже BGR; не трогаем порядок каналов.
        return image
    return np.asarray(image)


def _bgr_to_rgba_bytes(bgr: Any) -> tuple[bytes, int, int]:
    """Конвертирует BGR-массив в RGBA-байты (эквивалент cv2.cvtColor BGR2RGBA).

    Возвращает (rgba_bytes, width, height) для ``winocr.recognize_bytes``.
    """
    import numpy as np

    height = int(bgr.shape[0])
    width = int(bgr.shape[1])
    alpha = np.full((height, width, 1), 255, dtype=np.uint8)
    rgba = np.ascontiguousarray(np.concatenate([bgr, alpha], axis=2))
    return rgba.tobytes(), width, height


def _picklify(value: Any) -> Any:
    """Рекурсивно превращает WinRT-объекты в plain dict/list (как в winocr)."""
    if hasattr(value, "size") and not isinstance(value, (bytes, bytearray, str)):
        return [_picklify(item) for item in value]
    if hasattr(value, "__module__") and not isinstance(value, (str, bytes, bytearray)):
        return {
            name: _picklify(getattr(value, name))
            for name in dir(value)
            if not name.startswith("_")
        }
    return value


def _recognize_bytes_sync(winocr_module: Any, rgba: bytes, width: int, height: int, lang: str) -> dict[str, Any]:
    """Синхронная обёртка над ``winocr.recognize_bytes`` (без cv2).

    WinRT возвращает ``_IAsyncOperation``, который нельзя передать напрямую в
    ``asyncio.run`` — только через обёртку ``winocr.to_coroutine``.

    ``winocr.recognize_bytes`` внутри на каждый вызов делает
    ``OcrEngine.try_create_from_language`` — дорогую WinRT-инициализацию
    (на практике 0.3–1.5 c вместо обычных ~30 мс распознавания). Поэтому
    движок кэшируется по языку: инстанс OcrEngine потокобезопасен для
    последовательных ``recognize_async`` из одного потока захвата.
    """
    import asyncio

    engine = _get_ocr_engine(winocr_module, lang)
    operation = engine.recognize_async(
        _software_bitmap_from_rgba(winocr_module, rgba, width, height)
    )
    result = asyncio.run(winocr_module.to_coroutine(operation))
    return _picklify(result)


# Кэш WinRT OcrEngine по языковому тегу: пересоздание движка на каждый кадр
# давало скачки winocr_ms 30 -> 1800 мс (инициализация вместо распознавания).
_OCR_ENGINE_CACHE: dict[str, Any] = {}
_OCR_ENGINE_CACHE_LOCK = threading.Lock()

# Языки, для которых строка [DEVICE] уже записана (дедуп без спама).
_OCR_DEVICE_LOGGED_LANGS: set[str] = set()


def _get_ocr_engine(winocr_module: Any, lang: str) -> Any:
    """Возвращает закешированный OcrEngine для языка, создавая при необходимости."""
    with _OCR_ENGINE_CACHE_LOCK:
        engine = _OCR_ENGINE_CACHE.get(lang)
        if engine is not None:
            return engine
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        language = Language(lang)
        if not OcrEngine.is_language_supported(language):
            # Фолбэк на пользовательский язык OCR: поведение как у
            # winocr.recognize_bytes (assert на неподдерживаемый язык).
            raise RuntimeError(
                f"winocr language not supported: {lang} "
                "(установите языковой пакет Windows OCR, например "
                f"'Add-WindowsCapability -Online -Name \"Language.OCR~~~{lang}-US~0.0.1.0\"')"
            )
        engine = OcrEngine.try_create_from_language(language)
        if engine is None:
            engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            raise RuntimeError("winocr: OcrEngine could not be created")
        _OCR_ENGINE_CACHE[lang] = engine
        if lang not in _OCR_DEVICE_LOGGED_LANGS:
            _OCR_DEVICE_LOGGED_LANGS.add(lang)
            try:
                trace(
                    "DEVICE",
                    "OCR: Windows Media OCR | Device: CPU (AVX2)",
                    {"lang": lang},
                )
            except Exception:
                pass
        return engine


def _software_bitmap_from_rgba(winocr_module: Any, rgba: bytes, width: int, height: int) -> Any:
    """Собирает SoftwareBitmap RGBA8 из байтов (копия логики winocr.recognize_bytes)."""
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter

    writer = DataWriter()
    writer.write_bytes(rgba)
    return SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(),
        BitmapPixelFormat.RGBA8,
        width,
        height,
    )


class WinOcrBackend:
    """OCR-провайдер на системном Windows Media OCR (``winocr``).

    Использует WinRT OCR-движок ОС (языковые пакеты ru-RU / en-US), что снимает
    нагрузку с CPU по сравнению с RapidOCR ONNX. На вход подаётся строго
    вырезанная область диалогового окна (Crop ROI по профилю калибровки).
    """

    _VALID_EXPLICIT_LANGS = {"ru", "en"}

    def __init__(self, *, lang: str = "auto", logger: Any | None = None) -> None:
        self._lang_mode = self._normalize_lang(str(lang or "auto"))
        self._auto_lang = "ru"
        self._auto_detect_streak = 0
        # Последний латинский кандидат при стрике на переключение ru -> en:
        # нужен, чтобы счётчик набирали разные реплики, а не один статичный
        # кадр с одним и тем же текстом.
        self._last_en_candidate_text = ""
        self._logger = logger
        self._lang_lock = threading.Lock()
        self._closed = False

    @staticmethod
    def _normalize_lang(raw: str) -> str:
        value = str(raw or "auto").strip().lower()
        if value in {"ru", "ru-ru", "russian"}:
            return "ru"
        if value in {"en", "en-us", "en-gb", "english"}:
            return "en"
        return "auto"

    def is_available(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import winocr  # noqa: F401
            import numpy  # noqa: F401
        except Exception:
            return False
        return True

    def set_language(self, lang: str) -> None:
        """Явное переключение языка из конфигурации (ru / en / auto)."""
        normalized = self._normalize_lang(lang)
        with self._lang_lock:
            self._lang_mode = normalized
            self._auto_detect_streak = 0
            self._last_en_candidate_text = ""

    def _resolve_lang(self) -> str:
        if self._lang_mode in self._VALID_EXPLICIT_LANGS:
            return self._lang_mode
        return self._auto_lang

    def _log_timing(self, message: str, *args: Any) -> None:
        logger = self._logger if self._logger is not None else _MODULE_LOGGER
        if logger is None:
            return
        try:
            logger.info(message, *args)
        except Exception:
            # Несоответствие формата логгера не должно ронять OCR-пайплайн.
            try:
                logger.info(str(message.format(*args) if args else message))
            except Exception:
                pass

    def _recognize(self, image: Any) -> dict[str, Any]:
        import winocr

        bgr = _to_bgr_array(image)
        lang = self._resolve_lang()
        start = time.perf_counter()
        try:
            rgba, width, height = _bgr_to_rgba_bytes(bgr)
            result = _recognize_bytes_sync(winocr, rgba, width, height, lang)
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            self._log_timing("[winocr] Failed in {:.1f}ms: {}", elapsed_ms, exc)
            raise
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        self._log_timing("[winocr] Completed in {:.1f}ms", elapsed_ms)
        return result if isinstance(result, dict) else {}

    def _auto_update_lang(self, text: str) -> None:
        if self._lang_mode != "auto":
            return
        cleaned = str(text or "").strip()
        if not cleaned:
            return
        cyr = len(_CYRILLIC_CHAR_RE.findall(cleaned))
        lat = len(_LATIN_CHAR_RE.findall(cleaned))
        candidate = self._auto_lang
        if cyr >= _LANG_DETECT_MIN_EVIDENCE and cyr > lat:
            candidate = "ru"
        elif (
            lat >= _LANG_DETECT_MIN_EVIDENCE
            and lat > cyr
            # Асимметрия переключения: на "en" уходим только при ПОЛНОМ
            # отсутствии кириллицы и после нескольких разных реплик подряд.
            # Одна латинская реплика (имя спикера "Akiyama Sora ...") или
            # смешанная строка "Akiyama Sora М-может быть..." не должны
            # переводить бэкенд с "ru" на "en": английский Windows OCR
            # транслитерирует кириллицу, и детект уже не восстановится.
            and cyr == 0
        ):
            candidate = "en"
        with self._lang_lock:
            if candidate == self._auto_lang:
                self._auto_detect_streak = 0
                return
            # Переключение с "ru" на "en" требует длинного стрика: реплики
            # должны быть РАЗНЫМИ (текст меняется между распознаваниями),
            # иначе одна и та же латинская строка на статичном кадре сама
            # себе наберёт счётчик.
            if self._auto_lang == "ru" and candidate == "en":
                if cleaned == self._last_en_candidate_text:
                    return
                self._last_en_candidate_text = cleaned
                self._auto_detect_streak += 1
                if self._auto_detect_streak < _LANG_SWITCH_TO_EN_STREAK:
                    return
            elif self._auto_lang == "en" and candidate == "ru":
                # Возврат на "ru" — немедленный при сильном свидетельстве
                # (3+ кириллических букв): английский Windows OCR
                # транслитерирует кириллицу, поэтому настоящая кириллица в
                # выводе означает, что язык распознавания неверен.
                pass
            else:
                self._auto_detect_streak += 1
                if self._auto_detect_streak < 2:
                    return
            self._auto_lang = candidate
            self._auto_detect_streak = 0

    @staticmethod
    def _words_from_result(result: dict[str, Any]) -> list[dict[str, Any]]:
        words: list[dict[str, Any]] = []
        for line in result.get("lines") or []:
            if not isinstance(line, dict):
                continue
            for word in line.get("words") or []:
                if isinstance(word, dict):
                    words.append(word)
        return words

    @classmethod
    def _box_from_word(cls, word: dict[str, Any]) -> OcrTextBox | None:
        text = str(word.get("text") or "").strip()
        rect = word.get("bounding_rect") or {}
        if not isinstance(rect, dict):
            rect = {}
        try:
            x = float(rect.get("x") or 0.0)
            y = float(rect.get("y") or 0.0)
            width = float(rect.get("width") or 0.0)
            height = float(rect.get("height") or 0.0)
        except (TypeError, ValueError):
            return None
        if not text:
            return None
        return OcrTextBox(
            text=text,
            left=x,
            top=y,
            right=x + max(0.0, width),
            bottom=y + max(0.0, height),
            score=0.99,
        )

    def extract_text(self, image: Any) -> str:
        if self._closed:
            raise RuntimeError("WinOcr backend is closed")
        result = self._recognize(image)
        text = str(result.get("text") or "").strip()
        self._auto_update_lang(text)
        return text

    def extract_text_with_boxes(self, image: Any) -> tuple[str, list[OcrTextBox]]:
        if self._closed:
            raise RuntimeError("WinOcr backend is closed")
        result = self._recognize(image)
        text = str(result.get("text") or "").strip()
        boxes: list[OcrTextBox] = []
        for word in self._words_from_result(result):
            box = self._box_from_word(word)
            if box is not None:
                boxes.append(box)
        if not text and boxes:
            text = " ".join(box.text for box in boxes)
        self._auto_update_lang(text)
        return text, boxes

    def close(self) -> None:
        self._closed = True
