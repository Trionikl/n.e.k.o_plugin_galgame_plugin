"""Entries управления сквозным trace-логом плагина (trace_logging).

UI (тумблер в тулбаре ActionBar) вызывает эти entry через штатный
``callPlugin`` (POST /runs). Сам файл лога открывается в новой вкладке через
UI-прокси ядра: ``GET /plugin/galgame_plugin/ui/galgame_trace.log``, а кнопка
«Открыть лог в редакторе» — через entry ``galgame_log_open_file``
(``os.startfile`` на Windows).
"""

from __future__ import annotations

import os
from typing import Any

from ..trace_log import (
    clear_trace_log,
    is_trace_logging_enabled,
    probe_trace_log,
    read_trace_log,
    set_trace_logging_enabled,
    trace,
    trace_log_status,
)
from ._common import Err, Ok, SdkError, plugin_entry, tr


def _trace_health_summary(status: dict[str, Any]) -> str:
    if not status.get("enabled"):
        return "Трассировка выключена — лог не пишется"
    size = int(status.get("file_size") or 0)
    age = status.get("last_write_age_s")
    if age is None:
        age_text = "записей ещё не было"
    else:
        age_text = f"последняя запись {float(age):.1f} с назад"
    error = str(status.get("write_error") or "")
    if error:
        return f"Trace-лог: ошибка записи ({error})"
    return f"Trace-лог: включён, {size} байт, {age_text}"


class _GalgameLogTraceMixin:
    @plugin_entry(
        id="galgame_log_toggle",
        name=tr("entries.galgame_log_toggle.name", default="Трассировка"),
        description=tr(
            "entries.galgame_log_toggle.description",
            default="Включить или выключить сквозной trace-лог (сеть, латенси, события UI, сбои захвата).",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_log_toggle(self, enabled: Any = None, **_):
        value = bool(enabled)
        # persist=True: включённая трассировка переживает перезапуск плагина
        # (флаг хранится в store как STORE_TRACE_LOGGING_ENABLED и читается
        # при инициализации trace_log через _read_flag_locked). Раньше флаг
        # жил только в памяти — после рестарта плагина лог «молча» переставал
        # писаться, хотя пользователь включал его в UI.
        set_trace_logging_enabled(value, persist=True)
        trace(
            "UI",
            "Трассировка включена" if value else "Трассировка выключена",
            {"enabled": value},
        )
        return Ok(
            {
                "trace_logging_enabled": is_trace_logging_enabled(),
                "summary": (
                    "Сквозной trace-лог включён: события пишутся в galgame_trace.log"
                    if value
                    else "Сквозной trace-лог выключен"
                ),
            }
        )

    @plugin_entry(
        id="galgame_log_clear",
        name=tr("entries.galgame_log_clear.name", default="Очистить лог"),
        description=tr(
            "entries.galgame_log_clear.description",
            default="Очистить файл trace-лога (galgame_trace.log).",
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["summary"],
    )
    async def galgame_log_clear(self, **_):
        status = clear_trace_log()
        cleared = status.startswith("ok")
        # Строка лога пишется ДО очистки, если флаг трассировки включён,
        # поэтому при успехе она уходит в .1-ротацию или не видна — это штатно.
        trace("UI", "Trace-лог очищен по кнопке UI", {"status": status})
        return Ok(
            {
                "cleared": cleared,
                "detail": status,
                "summary": (
                    "Trace-лог очищен"
                    if cleared
                    else f"Не удалось очистить лог ({status}): закрой редактор, в котором открыт galgame_trace.log"
                ),
            }
        )

    @plugin_entry(
        id="galgame_log_status",
        name=tr("entries.galgame_log_status.name", default="Статус трассировки"),
        description=tr(
            "entries.galgame_log_status.description",
            default="Проверяет, реально ли пишется trace-лог (размер, возраст последней записи, активная проба) и отдаёт последние строки.",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "probe": {"type": "boolean"},
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_log_status(self, probe: Any = None, **_):
        probe_result: dict[str, Any] = {}
        if bool(probe):
            probe_result = probe_trace_log()
        status = trace_log_status(max_lines=5)
        return Ok(
            {
                "trace_logging_enabled": is_trace_logging_enabled(),
                "enabled": bool(status.get("enabled")),
                "file_exists": bool(status.get("file_exists")),
                "file_size": int(status.get("file_size") or 0),
                "file_mtime": float(status.get("file_mtime") or 0.0),
                "last_write_age_s": status.get("last_write_age_s"),
                "writes_total": int(status.get("writes_total") or 0),
                "write_failures": int(status.get("write_failures") or 0),
                "write_error": str(status.get("write_error") or ""),
                "last_lines": [str(item) for item in status.get("last_lines") or []],
                "probe": probe_result,
                "summary": _trace_health_summary(status),
            }
        )

    @plugin_entry(
        id="galgame_log_view",
        name=tr("entries.galgame_log_view.name", default="Показать лог"),
        description=tr(
            "entries.galgame_log_view.description",
            default="Возвращает содержимое trace-лога (хвост) для просмотра.",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "max_chars": {"type": "integer", "minimum": 1024, "maximum": 1048576},
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_log_view(self, max_chars: Any = None, **_):
        limit = 128 * 1024
        if isinstance(max_chars, (int, float)) and not isinstance(max_chars, bool):
            limit = int(min(max(1024, int(max_chars)), 1024 * 1024))
        content = read_trace_log(limit)
        return Ok(
            {
                "trace_logging_enabled": is_trace_logging_enabled(),
                "size_chars": len(content),
                "content": content,
                "summary": (
                    f"Trace-лог: {len(content)} символов"
                    if content
                    else "Trace-лог пуст (включите трассировку, чтобы собрать события)"
                ),
            }
        )

    @plugin_entry(
        id="galgame_log_open_file",
        name=tr("entries.galgame_log_open_file.name", default="Открыть лог в редакторе"),
        description=tr(
            "entries.galgame_log_open_file.description",
            default="Открывает активный файл trace-лога (galgame_trace.log) в системном текстовом редакторе ОС (Windows).",
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["summary"],
    )
    async def galgame_log_open_file(self, **_):
        status = trace_log_status(max_lines=0)
        path = str(status.get("path") or "")
        if not path:
            return Err(SdkError("trace_log_not_initialized"))
        if os.name != "nt":
            return Err(SdkError("os_startfile_windows_only"))
        try:
            # Штатное открытие файла ассоциированным текстовым редактором
            # ОС. Путь строго из trace_log_status — не пользовательский ввод.
            os.startfile(path)  # noqa: S606
        except OSError as exc:
            return Err(SdkError(f"startfile_failed: {exc}"))
        return Ok(
            {
                "opened": True,
                "path": path,
                "summary": f"Лог открыт в системном редакторе: {path}",
            }
        )
