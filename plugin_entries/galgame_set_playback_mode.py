"""Композитный режим работы пульта 70/30: Сопровождение / Рассказчик / Выключить.

Сопровождение = mode companion + pipeline agent + захват ON.
Рассказчик    = mode narrator + pipeline direct + захват ON.
Выключить     = mode silent + pipeline off + захват OFF (fast loop гаснет,
LLM-гейтвей блокирует все сетевые вызовы в direct/off, новые реплики не
появляются => summarize/narrate не триггерятся. Нагрузка ~0).
Возврат в любой активный режим включает захват обратно (fast loop
перезапускается внутри galgame_set_ocr_capture_enabled(true)) — рестарт
плагина не нужен.

Отказоустойчивость: каждый шаг (mode / pipeline / capture) применяется
НЕЗАВИСИМО. Ошибка одного шага не отменяет остальные; ошибки собираются
в partial_errors и попадают в trace-лог — молчаливых падений больше нет.
Err возвращается только если не применился ни один шаг.
"""
from __future__ import annotations

from ._common import (
    Any,
    Err,
    Ok,
    SdkError,
    _playback_pipeline_tts_addr,
    _playback_state_line,
    _trace_log_write,
    plugin_entry,
    tr,
)

_PLAYBACK_MODES = {"companion", "narrator", "off"}

# playback -> (mode, tts_pipeline, capture_enabled)
_PLAYBACK_PLANS = {
    "companion": ("companion", "agent", True),
    "narrator": ("narrator", "direct", True),
    "off": ("silent", "off", False),
}


class _GalgameSetPlaybackModeMixin:
    # ─── Приватные хелперы шагов: Err-результат подвызова превращается в
    # исключение, чтобы ошибка шага была видна и логируема ───

    def _playback_result_error_text(self, result: Any) -> str:
        # Ok/Err — функции-фабрики SDK, а не классы: различаем по атрибуту
        # value (Ok-обёртка) / error (Err-обёртка).
        value = getattr(result, "value", None)
        if value is not None:
            return ""
        error = getattr(result, "error", None)
        if error is None:
            return ""
        return str(getattr(error, "message", None) or error)

    async def _playback_apply_mode(self, mode: str) -> None:
        result = await self.galgame_set_mode(mode=mode)
        error_text = self._playback_result_error_text(result)
        if error_text:
            raise RuntimeError(f"galgame_set_mode failed: {error_text}")

    async def _playback_apply_pipeline(self, pipeline: str) -> None:
        result = await self.galgame_set_tts_pipeline(pipeline=pipeline)
        error_text = self._playback_result_error_text(result)
        if error_text:
            raise RuntimeError(f"galgame_set_tts_pipeline failed: {error_text}")

    async def _playback_apply_capture(self, capture: bool) -> None:
        result = await self.galgame_set_ocr_capture_enabled(capture_enabled=capture)
        error_text = self._playback_result_error_text(result)
        if error_text:
            raise RuntimeError(
                f"galgame_set_ocr_capture_enabled failed: {error_text}"
            )

    @plugin_entry(
        id="galgame_set_playback_mode",
        name=tr(
            "entries.galgame_set_playback_mode.name",
            default="Установить режим работы",
        ),
        description=tr(
            "entries.galgame_set_playback_mode.description",
            default=(
                "Композитный переключатель пульта 70/30: companion (агент + захват), "
                "narrator (direct TTS + захват), off (полная остановка захвата и LLM)."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "playback": {
                    "type": "string",
                    "enum": sorted(_PLAYBACK_MODES),
                },
            },
            "required": ["playback"],
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_playback_mode(self, playback: str = "companion", **_):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        normalized = str(playback or "").strip().lower()
        if normalized not in _PLAYBACK_MODES:
            return Err(SdkError(f"invalid playback mode: {playback!r}"))
        mode, pipeline, capture = _PLAYBACK_PLANS[normalized]
        # Ранний trace на входе: любое обращение к пульту видно в логе,
        # даже если все шаги упали.
        try:
            _trace_log_write(
                "UI",
                f"Пульт: вход в galgame_set_playback_mode ({normalized})",
                {
                    "playback": normalized,
                    "plan": f"mode={mode}, pipeline={pipeline}, capture={capture}",
                },
            )
        except Exception:
            pass

        step_errors: list[str] = []
        for label, step_call in (
            ("mode", lambda: self._playback_apply_mode(mode)),
            ("pipeline", lambda: self._playback_apply_pipeline(pipeline)),
            ("capture", lambda: self._playback_apply_capture(capture)),
        ):
            try:
                await step_call()
            except Exception as exc:
                step_errors.append(f"{label}: {type(exc).__name__}: {exc}")
                try:
                    _trace_log_write(
                        "UI",
                        f"Пульт: шаг {label} упал при playback={normalized}: "
                        f"{type(exc).__name__}: {exc}",
                        {"playback": normalized, "step": label},
                    )
                except Exception:
                    pass

        try:
            _trace_log_write(
                "UI",
                f"Действие UI: galgame_set_playback_mode ({normalized}) "
                f"{'FAIL' if len(step_errors) == 3 else ('partial' if step_errors else 'OK')}",
                {
                    "playback": normalized,
                    "mode": mode,
                    "pipeline": pipeline,
                    "capture": capture,
                    "partial_errors": step_errors,
                },
            )
        except Exception:
            pass

        if len(step_errors) == 3:
            return Err(SdkError("; ".join(step_errors)))

        # ТЗ 01.12 (потерянные строки, п.3/п.4): ЕДИНСТВЕННАЯ итоговая строка
        # состояния после применения всех шагов пульта (промежуточные строки
        # пишут galgame_set_mode / galgame_set_tts_pipeline с пометкой).
        if not step_errors:
            try:
                _final_mode = str(getattr(self._state, "mode", "") or mode)
                _final_pipeline = str(
                    getattr(self._cfg, "tts_output_pipeline", pipeline)
                    or pipeline
                )
                _final_capture = bool(
                    getattr(self._state, "capture_enabled", capture)
                )
                _trace_log_write(
                    "UI",
                    _playback_state_line(
                        self,
                        mode=_final_mode,
                        pipeline=_final_pipeline,
                        capture=_final_capture,
                    ),
                    {
                        "playback": normalized,
                        "mode": _final_mode,
                        "tts_pipeline": _final_pipeline,
                        "tts_addr": _playback_pipeline_tts_addr(
                            self, _final_pipeline
                        ),
                        "capture_enabled": _final_capture,
                        "final": True,
                    },
                )
            except Exception:
                pass

        # ТЗ 01.12 (п.6): саунд-чек короткой фразой при ЯВНОМ включении
        # Рассказчика/Сопровождения пользователем через пульт. При
        # восстановлении из store (плагин сам вернул сохранённый режим,
        # минуя этот entry) саунд-чек НЕ запускается. Формулировка заменяет
        # D1 от ТЗ 27.11.2026; ручная кнопка galgame_sound_check остаётся.
        if not step_errors and normalized in {"narrator", "companion"}:
            agent = getattr(self, "_game_agent", None)
            sound_check = getattr(agent, "play_sound_check_phrase", None)
            if callable(sound_check):
                sound_check(
                    "Рассказчик активен" if normalized == "narrator"
                    else "Сопровождение активно"
                )
        result: dict[str, Any] = {
            "playback": normalized,
            "mode": mode,
            "tts_pipeline": pipeline,
            "capture_enabled": capture,
            "summary": (
                f"playback={normalized} "
                f"(mode={mode}, pipeline={pipeline}, capture={capture})"
            ),
        }
        if step_errors:
            # Применено частично — сообщаем, какие шаги не прошли.
            result["partial_errors"] = list(step_errors)
            result["summary"] += " | partial: " + "; ".join(step_errors)
        return Ok(result)
