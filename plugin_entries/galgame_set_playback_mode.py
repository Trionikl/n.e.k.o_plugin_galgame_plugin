"""Композитный режим работы пульта 70/30: Сопровождение / Рассказчик / Выключить.

Сопровождение = mode companion + pipeline agent + захват ON.
Рассказчик    = mode narrator + pipeline direct + захват ON.
Выключить     = mode silent + pipeline off + захват OFF (fast loop гаснет,
LLM-гейтвей блокирует все сетевые вызовы в direct/off, новые реплики не
появляются => summarize/narrate не триггерятся. Нагрузка ~0).
Возврат в любой активный режим включает захват обратно (fast loop
перезапускается внутри galgame_set_ocr_capture_enabled(true)) — рестарт
плагина не нужен.
"""
from __future__ import annotations

from ._common import (
    Any,
    Err,
    Ok,
    SdkError,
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
        results = []
        results.append(await self.galgame_set_mode(mode=mode))
        results.append(await self.galgame_set_tts_pipeline(pipeline=pipeline))
        results.append(
            await self.galgame_set_ocr_capture_enabled(capture_enabled=capture)
        )
        # Ok/Err здесь — функции-фабрики SDK, а не классы: различаем по
        # атрибуту value (Ok-обёртка) / error (Err-обёртка).
        def _is_error(result: Any) -> bool:
            value = getattr(result, "value", None)
            if value is not None:
                return False
            return getattr(result, "error", None) is not None

        errors = [r for r in results if _is_error(r)]
        try:
            _trace_log_write(
                "UI",
                f"Действие UI: galgame_set_playback_mode ({normalized})",
                {
                    "playback": normalized,
                    "mode": mode,
                    "pipeline": pipeline,
                    "capture": capture,
                },
            )
        except Exception:
            pass
        if errors:
            return errors[0]
        return Ok(
            {
                "playback": normalized,
                "mode": mode,
                "tts_pipeline": pipeline,
                "capture_enabled": capture,
                "summary": (
                    f"playback={normalized} "
                    f"(mode={mode}, pipeline={pipeline}, capture={capture})"
                ),
            }
        )
