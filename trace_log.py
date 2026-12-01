"""Сквозной trace-лог плагина (файл static/galgame_trace.log, UTF-8).

Публичный интерфейс — модульные функции над thread-safe singleton-инстансом:

- ``initialize_trace_logger(path, persist, flag_key)`` — ленивая инициализация
  из плагин-потока (один раз); ``persist`` — объект с методом
  ``_read(key, default)`` (GalgameStore), где живёт флаг.
- ``trace(category, message, data=None)`` — записать строку (no-op, если флаг выключен).
- ``set_trace_logging_enabled(enabled, persist=False)`` / ``is_trace_logging_enabled()``.
- ``read_trace_log(max_chars=...)`` / ``clear_trace_log()``.

Строка лога: ``[ISO-8601 с локальным offset, напр. 18:13:45.123+05:00] [CATEGORY] message | json-data``.
Ротация при переполнении файла (макс. размер -> сдвиг в .1). Лог пишется в
``static/galgame_trace.log`` — его раздаёт штатный UI-прокси ядра
(``GET /plugin/galgame_plugin/ui/galgame_trace.log``), поэтому в кастомных
HTTP-роутах нет необходимости (ядро не даёт плагину регистрировать свои роуты).
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_MAX_LOG_BYTES = 2 * 1024 * 1024  # ротация: ~2 МБ
_ROTATION_BACKUPS = 1
_DEFAULT_READ_CHARS = 128 * 1024


class _TraceLogger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._persist: Any = None
        self._flag_key = "trace_logging_enabled"
        self._enabled = False
        self._initialized = False
        # Статистика реальных записей — основа health-check индикатора:
        # «пишется / не пишется» определяется по факту роста файла и
        # свежести последней записи, а не по положению чекбокса.
        self._last_write_wall = 0.0
        self._last_payload_write_wall = 0.0
        self._last_write_size = 0
        self._write_error = ""
        self._writes_total = 0
        self._write_failures = 0

    # -- lifecycle ---------------------------------------------------------
    def initialize(self, path: Path | str, *, persist: Any = None, flag_key: str = "") -> None:
        """Инициализация из плагин-потока. Повторные вызовы игнорируются."""
        with self._lock:
            if self._initialized:
                return
            self._path = Path(path)
            self._persist = persist
            if flag_key:
                self._flag_key = str(flag_key)
            self._enabled = self._read_flag_locked()
            self._initialized = True
            # Файл создаём сразу (даже при выключенном флаге), чтобы «открыть
            # лог» в UI работал с первого раза.
            self._ensure_parent_locked()
            if not self._path.exists():
                try:
                    self._path.touch()
                except OSError:
                    pass

    def _ensure_parent_locked(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def _read_flag_locked(self) -> bool:
        """Флаг из персистентного хранилища; при отсутствии/сбое — память."""
        if self._persist is not None:
            try:
                value = self._persist._read(self._flag_key, None)
                if isinstance(value, bool):
                    return value
            except Exception:
                pass
        return self._enabled

    # -- public API ---------------------------------------------------------
    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, value: bool, *, persist: bool = False) -> bool:
        """Переключить флаг. Значение всегда в памяти; при ``persist=True``
        дополнительно сохраняется в store (выживает после перезапуска)."""
        with self._lock:
            self._enabled = bool(value)
            if persist and self._persist is not None:
                try:
                    self._persist._write(self._flag_key, self._enabled)
                except Exception:
                    pass
            return self._enabled

    def trace(self, category: str, message: str, data: Any = None) -> None:
        with self._lock:
            if not self._initialized or not self._enabled or self._path is None:
                return
            try:
                self._ensure_parent_locked()
                self._maybe_rotate_locked()
                line = self._format_line(category, message, data)
                with open(self._path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                self._writes_total += 1
                now = time.time()
                self._last_write_wall = now
                if str(category).upper() != "HEALTH":
                    self._last_payload_write_wall = now
                try:
                    self._last_write_size = int(self._path.stat().st_size)
                except OSError:
                    self._last_write_size = self._last_write_size + len(line) + 1
                self._write_error = ""
            except Exception as exc:
                # Trace-лог никогда не роняет основной конвейер.
                self._write_failures += 1
                self._write_error = f"{type(exc).__name__}: {exc}"

    def read(self, max_chars: int = _DEFAULT_READ_CHARS) -> str:
        with self._lock:
            if self._path is None or not self._path.exists():
                return ""
            try:
                size = self._path.stat().st_size
                read_bytes = min(size, max(max_chars, 1024))
                with open(self._path, "rb") as fh:
                    if size > read_bytes:
                        fh.seek(size - read_bytes)
                    raw = fh.read(read_bytes)
                text = raw.decode("utf-8", errors="replace")
                if size > read_bytes:
                    text = "…(показан хвост; файл обрезан для просмотра)\n" + text
                return text
            except OSError:
                return ""

    def clear(self) -> str:
        """Очистить файл лога. Возвращает диагностическую строку:
        ``"ok"`` при успехе, описание сбоя при неудаче (не бросает исключений).

        Под Windows лог часто «занят» (UI-прокси раздаёт его, трейс-записи
        идут в фоном): переименование/перезапись через write_text падает
        PermissionError. Поэтому файл открывается строго по абсолютному
        пути в режиме ``"r+"`` и очищается seek(0)+truncate(0) на живом
        хэндле — это не требует эксклюзивной блокировки.
        """
        with self._lock:
            if self._path is None:
                return "not_initialized"
            path = self._path.resolve()
            if not path.exists():
                return "no_file"
            try:
                with open(path, "r+", encoding="utf-8") as fh:
                    fh.seek(0)
                    fh.truncate(0)
                # Сброс внутреннего буфера диагностики (ТЗ): счётчик «последняя
                # запись» обнуляется, иначе health-панель в UI показывает
                # устаревший возраст записи от усечённого содержимого.
                self._last_write_wall = 0.0
                self._last_write_size = 0
                return "ok"
            except PermissionError as exc:
                # Файл заблокирован эксклюзивно (например, открыт в
                # текстовом редакторе). Пробуем один раз после короткой
                # паузы; повторного переименования нет — только truncate.
                time.sleep(0.15)
                try:
                    with open(path, "r+", encoding="utf-8") as fh:
                        fh.seek(0)
                        fh.truncate(0)
                    self._last_write_wall = 0.0
                    self._last_write_size = 0
                    return "ok_after_retry"
                except OSError as retry_exc:
                    return f"permission_denied: {retry_exc} (файл занят: {path})"
            except OSError as exc:
                return f"os_error: {exc}"

    # -- health / diagnostics ----------------------------------------------
    def status(self, max_lines: int = 5) -> dict[str, Any]:
        """Фактическое состояние лога (не зависит от положения чекбокса):
        размер/время файла, возраст последней реальной записи и хвост строк."""
        with self._lock:
            path = self._path.resolve() if self._path is not None else None
            exists = bool(path is not None and path.exists())
            size = 0
            mtime = 0.0
            if exists:
                try:
                    stat = path.stat()
                    size = int(stat.st_size)
                    mtime = float(stat.st_mtime)
                except OSError:
                    exists = False
            now_wall = time.time()
            age = (
                max(0.0, now_wall - self._last_write_wall)
                if self._last_write_wall > 0.0
                else None
            )
            payload_age = (
                max(0.0, now_wall - self._last_payload_write_wall)
                if self._last_payload_write_wall > 0.0
                else None
            )
            lines = self._read_tail_lines_locked(max_lines) if exists else []
            return {
                "initialized": self._initialized,
                "enabled": self._enabled,
                "file_exists": exists,
                "file_size": size,
                "file_mtime": round(mtime, 3),
                "last_write_age_s": round(age, 2) if age is not None else None,
                "last_payload_age_s": round(payload_age, 2) if payload_age is not None else None,
                "is_stale": bool(payload_age is None or payload_age > 10.0),
                "writes_total": self._writes_total,
                "write_failures": self._write_failures,
                "write_error": self._write_error,
                "path": str(path) if path is not None else "",
                "last_lines": lines,
            }

    def probe(self) -> dict[str, Any]:
        """Активная проверка записи: пишет служебную HEALTH-строку и
        сравнивает размер файла до/после. Показывает реальную поломку
        логгера (нет прав, диск, занятый файл), а не догадку."""
        with self._lock:
            if not self._initialized:
                return {"ok": False, "reason": "not_initialized"}
            if not self._enabled:
                return {"ok": False, "reason": "disabled"}
            path = self._path
            size_before = 0
            if path is not None and path.exists():
                try:
                    size_before = int(path.stat().st_size)
                except OSError:
                    size_before = 0
        self.trace(
            "HEALTH",
            "probe: проверка записи лога",
            {"ts": round(time.time(), 3)},
        )
        with self._lock:
            size_after = 0
            if path is not None and path.exists():
                try:
                    size_after = int(path.stat().st_size)
                except OSError:
                    size_after = 0
            error = self._write_error
        ok = bool(not error and size_after != size_before)
        return {
            "ok": ok,
            "reason": "" if ok else (error or "size_unchanged"),
            "size_before": size_before,
            "size_after": size_after,
        }

    def _read_tail_lines_locked(self, max_lines: int, max_bytes: int = 8192) -> list[str]:
        if self._path is None or max_lines <= 0:
            return []
        try:
            size = self._path.stat().st_size
            read_bytes = min(size, max(1024, max_bytes))
            with open(self._path, "rb") as fh:
                if size > read_bytes:
                    fh.seek(size - read_bytes)
                raw = fh.read(read_bytes)
            text = raw.decode("utf-8", errors="replace")
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            return lines[-max_lines:]
        except OSError:
            return []

    # -- internals -----------------------------------------------------------
    @staticmethod
    def _format_line(category: str, message: str, data: Any) -> str:
        # ТЗ 01.12 (п.4): локальное время с offset (18:13:45.123+05:00),
        # не UTC-Z — в логе видно локальное «настенное» время без сверки
        # с часовым поясом. fromisoformat парсит такой штамп как offset-aware.
        now = datetime.now().astimezone()
        offset = now.strftime("%z")  # например "+0500"
        if len(offset) >= 5:
            offset = offset[:3] + ":" + offset[3:]
        stamp = (
            now.strftime("%Y-%m-%dT%H:%M:%S.")
            + f"{now.microsecond // 1000:03d}"
            + offset
        )
        line = f"[{stamp}] [{str(category or 'INFO').upper()}] {str(message or '').strip()}"
        if data is not None:
            try:
                serialized = json.dumps(data, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                serialized = json.dumps({"repr": repr(data)}, ensure_ascii=False, default=str)
            line = f"{line} | {serialized[:4000]}"
        return line

    def _maybe_rotate_locked(self) -> None:
        if self._path is None:
            return
        try:
            if self._path.stat().st_size < _MAX_LOG_BYTES:
                return
            backup = self._path.with_suffix(self._path.suffix + ".1")
            if backup.exists():
                backup.unlink()
            os.replace(self._path, backup)
        except OSError:
            pass


# Модульный singleton: точки логирования в модулях без ссылки на плагин
# (llm_gateway, agent_narrator, ocr_manager_capture) используют функции ниже.
_logger = _TraceLogger()


def initialize_trace_logger(path: Path | str, *, persist: Any = None, flag_key: str = "") -> None:
    _logger.initialize(path, persist=persist, flag_key=flag_key)


def is_trace_logging_enabled() -> bool:
    return _logger.is_enabled()


def set_trace_logging_enabled(value: bool, *, persist: bool = False) -> bool:
    return _logger.set_enabled(value, persist=persist)


def trace(category: str, message: str, data: Any = None) -> None:
    _logger.trace(category, message, data)


def trace_task_cancel(task: Any, reason: str) -> None:
    """ТЗ 02.12: лог отмены задачи в МОМЕНТ вызова .cancel() — снаружи
    отменённой задачи. Стек, снятый внутри отменённой задачи (например в
    done-callback), пуст: исключение уже размотало фреймы. Здесь же стек
    вызывающего ещё жив. Канал CANCEL: имя/repr задачи, последние 5
    фреймов стека вызывающего и причина. Ошибки логирования не роняют
    отмену."""
    import traceback

    try:
        task_name = ""
        try:
            task_name = str(task.get_name())
        except Exception:
            task_name = ""
        coro_repr = ""
        try:
            coro_repr = repr(task.get_coro())
        except Exception:
            coro_repr = ""
        trace(
            "CANCEL",
            f"Отмена задачи: {task_name or coro_repr or '?'}",
            {
                "task_name": task_name,
                "task_coro": coro_repr[:160],
                "caller_stack": traceback.format_stack()[-5:],
                "reason": str(reason or ""),
            },
        )
    except Exception:
        pass


def read_trace_log(max_chars: int = _DEFAULT_READ_CHARS) -> str:
    return _logger.read(max_chars)


def trace_log_status(max_lines: int = 5) -> dict[str, Any]:
    return _logger.status(max_lines=max_lines)


def probe_trace_log() -> dict[str, Any]:
    return _logger.probe()


def clear_trace_log() -> str:
    return _logger.clear()
