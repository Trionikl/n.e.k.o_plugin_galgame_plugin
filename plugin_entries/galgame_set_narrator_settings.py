"""Настройка частоты ответов агента на реплики игры (пульт 70/30).

Минимальный интервал между LLM-ответами агента: 0 — агент отвечает на
каждую стабильную реплику (прежнее поведение), N — не чаще раза в N секунд.
Троттлинг срабатывает ДО LLM-вызова (экономия инференса и очереди), а
контекст сцены (scene_delta) обновляется всегда — агент не теряет сюжет.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Err,
    Ok,
    SdkError,
    _trace_log_write,
    plugin_entry,
    tr,
)
from .galgame_set_reading_debounce import _coerce_float
from ..models import STORE_NARRATOR_ATTENTION_GATE_ENABLED
from ..models import STORE_NARRATOR_RESPOND_MIN_INTERVAL_SECONDS


class _GalgameSetNarratorSettingsMixin:
    @plugin_entry(
        id="galgame_set_narrator_settings",
        name=tr(
            "entries.galgame_set_narrator_settings.name",
            default="Частота ответов агента",
        ),
        description=tr(
            "entries.galgame_set_narrator_settings.description",
            default=(
                "Минимальный интервал между ответами агента на реплики игры "
                "(сек). 0 — агент отвечает на каждую реплику."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "min_interval_seconds": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 3600.0,
                },
                # R7 (ТЗ 27.11.2026): «Озвучивать после N секунд стабильного
                # текста». Дефолт 10, границы 1..120; нечисловое отклоняется.
                "dwell_min_seconds": {
                    "type": "number",
                    "minimum": 1.0,
                    "maximum": 120.0,
                },
                # ТЗ 28.11.2026: алгоритм сопровождения — трёхслойное
                # вероятностное внимание (DEEP/GLANCE/IGNORE) вместо
                # периодического интервала.
                "attention_gate_enabled": {
                    "type": "boolean",
                    "description": (
                        "True — вероятностное внимание (DEEP/GLANCE/IGNORE "
                        "с усталостью), False — периодический режим "
                        "(ответ раз в N секунд)."
                    ),
                },
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_narrator_settings(
        self,
        min_interval_seconds: float | None = None,
        dwell_min_seconds: float | None = None,
        attention_gate_enabled: bool | None = None,
        **_,
    ):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))

        # min_interval_seconds опционален: None → оставить текущее значение
        # (UI может менять только dwell). Явное число — прежняя логика.
        if min_interval_seconds is None:
            parsed = float(
                getattr(
                    self._cfg.narrator,
                    "narrator_respond_min_interval_seconds",
                    0.0,
                )
                or 0.0
            )
        else:
            parsed, error = _coerce_float(min_interval_seconds, 0.0, 0.0, 3600.0)
            if error is not None:
                return Err(SdkError(f"min_interval_seconds: {error}"))
            parsed = round(parsed, 1)

        # ТЗ 29.11.2026: периодический режим без интервала бессмысленен.
        # Если UI переключает алгоритм на «периодический», а интервал ещё
        # не задан (0.0 — значение по умолчанию), подставляем безопасные
        # 30 секунд. Иначе в трейс уходило old_seconds=0.0/new_seconds=0.0
        # и режим фактически не включался.
        if (
            attention_gate_enabled is not None
            and not bool(attention_gate_enabled)
            and parsed <= 0.0
        ):
            parsed = 30.0

        # R7 (ТЗ 27.11.2026): dwell — «Озвучивать после N секунд стабильного
        # текста». Принимаются и строка, и число; запятая как разделитель
        # дробной части; границы 1..120; нечисловое — отклоняется с сообщением.
        parsed_dwell: float | None = None
        if dwell_min_seconds is not None:
            try:
                parsed_dwell = float(
                    str(dwell_min_seconds).strip().replace(",", ".")
                )
            except (TypeError, ValueError):
                return Err(
                    SdkError(
                        "dwell_min_seconds: нечисловое значение отклонено "
                        "(ожидается число секунд от 1 до 120)"
                    )
                )
            if not (1.0 <= parsed_dwell <= 120.0):
                return Err(
                    SdkError(
                        "dwell_min_seconds: значение вне границ 1..120 сек"
                    )
                )
            parsed_dwell = round(parsed_dwell, 1)

        old = float(
            getattr(
                self._cfg.narrator,
                "narrator_respond_min_interval_seconds",
                0.0,
            )
            or 0.0
        )
        old_dwell = float(
            getattr(
                self._cfg.narrator,
                "narrator_dwell_min_seconds",
                0.0,
            )
            or 0.0
        )
        if parsed != old:
            # Живая мутация: нарратор перечитывает конфиг на каждый вызов
            # _maybe_narrate_lines.
            self._cfg.narrator.narrator_respond_min_interval_seconds = parsed
            try:
                self._config_service.persist_narrator_respond_interval(
                    min_interval_seconds=parsed
                )
            except Exception as exc:
                self._cfg.narrator.narrator_respond_min_interval_seconds = old
                return Err(SdkError(f"persist narrator settings failed: {exc}"))

        if parsed_dwell is not None and parsed_dwell != old_dwell:
            self._cfg.narrator.narrator_dwell_min_seconds = parsed_dwell
            try:
                self._config_service.persist_narrator_dwell(
                    dwell_min_seconds=parsed_dwell
                )
            except Exception as exc:
                self._cfg.narrator.narrator_dwell_min_seconds = old_dwell
                return Err(SdkError(f"persist narrator dwell failed: {exc}"))

        # ТЗ 28.11.2026: переключатель алгоритма сопровождения.
        old_attention = bool(
            getattr(self._cfg.narrator, "narrator_attention_gate_enabled", False)
        )
        attention_applied: bool | None = None
        if attention_gate_enabled is not None and bool(attention_gate_enabled) != old_attention:
            self._cfg.narrator.narrator_attention_gate_enabled = bool(attention_gate_enabled)
            try:
                self._config_service.persist_narrator_attention_gate(
                    enabled=bool(attention_gate_enabled),
                )
                attention_applied = bool(attention_gate_enabled)
            except Exception as exc:
                self._cfg.narrator.narrator_attention_gate_enabled = old_attention
                return Err(SdkError(f"persist narrator attention gate failed: {exc}"))
        attention_final = (
            attention_applied
            if attention_applied is not None
            else old_attention
        )

        try:
            if attention_applied is not None:
                # ТЗ 28.11 UI3: смену алгоритма логируем отдельно от частоты.
                _trace_log_write(
                    "UI",
                    "Алгоритм сопровождения изменён: "
                    + ("внимание (DEEP/GLANCE/IGNORE)" if attention_final
                       else "периодический"),
                    {
                        "old_attention": old_attention,
                        "new_attention": attention_final,
                    },
                )
            _trace_log_write(
                "UI",
                "Изменена частота ответов агента",
                {
                    "old_seconds": old,
                    "new_seconds": parsed,
                    "dwell_min_seconds": (
                        parsed_dwell if parsed_dwell is not None else old_dwell
                    ),
                },
            )
        except Exception:
            pass
        result_payload: dict[str, Any] = {
            "narrator_respond_min_interval_seconds": parsed,
            "summary": (
                f"narrator respond min interval: "
                f"{'каждая реплика' if parsed <= 0 else f'{parsed:g} сек'}"
            ),
        }
        if parsed_dwell is not None:
            result_payload["narrator_dwell_min_seconds"] = parsed_dwell
            result_payload["summary"] += (
                f" | dwell: озвучивать после {parsed_dwell:g} сек стабильного текста"
            )
        result_payload["narrator_attention_gate_enabled"] = attention_final
        result_payload["summary"] += (
            " | сопровождение: режим внимания (DEEP/GLANCE/IGNORE)"
            if attention_final
            else " | сопровождение: периодический режим"
        )
        return Ok(result_payload)
