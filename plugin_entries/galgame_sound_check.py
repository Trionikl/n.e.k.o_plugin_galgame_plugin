from __future__ import annotations

from typing import Any

from ._common import Err, Ok, SdkError, _trace_log_write, plugin_entry, tr


class _GalgameSoundCheckMixin:
    """Ручная проверка звука (ТЗ 01.12, уточнение D1 от 27.11.2026).

    Саунд-чек выполняется по явному действию пользователя: кнопка
    «Проверить звук» на вкладке «Озвучка» расширенных настроек, а также
    автоматически при явном включении Рассказчика/Сопровождения через пульт
    (galgame_set_playback_mode — ТЗ 01.12, п.6). При восстановлении режима
    из store при старте плагина саунд-чек НЕ запускается.
    """

    @plugin_entry(
        id="galgame_sound_check",
        name=tr("entries.galgame_sound_check.name", default="Проверка звука"),
        description=tr(
            "entries.galgame_sound_check.description",
            default=(
                "Произнести короткую тестовую фразу в TTS для оценки громкости. "
                "Только по явному действию пользователя."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "phrase": {
                    "type": "string",
                    "description": "Необязательная своя фраза (по умолчанию — служебная)",
                },
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_sound_check(self, phrase: str | None = None, **_) -> Any:
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        # ТЗ 28.11.2026: при выключенном канале озвучки честная ошибка вместо
        # «queued»-тишины (раньше бэкенд молча пропускал фразу под видом Ok).
        pipeline = str(
            getattr(self._cfg, "tts_output_pipeline", "agent") or "agent"
        ).strip().lower()
        if pipeline == "off":
            return Err(
                SdkError(
                    "проверка звука недоступна: канал озвучки выключен "
                    "(режим «Выкл» в шапке пульта)"
                )
            )
        agent = getattr(self, "_game_agent", None)
        play_sound_check = getattr(agent, "play_sound_check_phrase", None)
        if not callable(play_sound_check):
            return Err(SdkError("агент озвучки недоступен"))
        text = str(phrase or "").strip() or "Проверка звука: голос активен"
        try:
            play_sound_check(text)
        except Exception as exc:
            return Err(SdkError(f"sound_check failed: {type(exc).__name__}: {exc}"))
        try:
            _trace_log_write(
                "NARRATOR",
                "sound_check: запущен пользователем (явное действие)",
                {"chars": len(text)},
            )
        except Exception:
            pass
        return Ok(
            {
                "status": "queued",
                "chars": len(text),
                "summary": "Проверка звука поставлена в очередь TTS",
            }
        )
