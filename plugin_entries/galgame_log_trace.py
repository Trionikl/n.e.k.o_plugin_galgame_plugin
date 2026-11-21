"""Entries управления сквозным trace-логом плагина (trace_logging).

UI (тумблер в тулбаре ActionBar) вызывает эти entry через штатный
``callPlugin`` (POST /runs). Сам файл лога открывается в новой вкладке через
UI-прокси ядра: ``GET /plugin/galgame_plugin/ui/galgame_trace.log``.
"""

from __future__ import annotations

from typing import Any

from ._common import Err, Ok, SdkError, plugin_entry, tr
from ..trace_log import (
    clear_trace_log,
    is_trace_logging_enabled,
    read_trace_log,
    set_trace_logging_enabled,
    trace,
)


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
        # Флаг живёт в памяти плагина (требование ТЗ); persist=true даёт
        # опционально закрепить состояние в store — здесь не закреплён.
        set_trace_logging_enabled(value, persist=False)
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
