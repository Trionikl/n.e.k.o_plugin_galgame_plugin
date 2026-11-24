from __future__ import annotations

from ._common import (
    Err,
    Ok,
    SdkError,
    _trace_log_write,
    plugin_entry,
    tr,
)


def _coerce_float(value, default: float, minimum: float, maximum: float):
    """Валидация числа: str с запятой/точкой, число. Выдаёт (value, error)."""
    if value is None:
        return default, None
    try:
        if isinstance(value, str):
            value = value.strip().replace(",", ".")
        parsed = float(value)
    except (TypeError, ValueError):
        return None, f"invalid number: {value!r}"
    if parsed < minimum:
        parsed = minimum
    if parsed > maximum:
        parsed = maximum
    return parsed, None


class _GalgameSetReadingDebounceMixin:
    @plugin_entry(
        id="galgame_set_reading_debounce",
        name=tr(
            "entries.galgame_set_reading_debounce.name",
            default="Умное чтение: тайминги",
        ),
        description=tr(
            "entries.galgame_set_reading_debounce.description",
            default=(
                "Настроить параметры SmartReadingPipeline: дебаунс стабильности "
                "текста, интервал повторной отправки, таймаут LLM и таймаут "
                "первого аудио-чанка Edge-TTS."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "debounce_seconds": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 30.0,
                },
                "resend_interval_seconds": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 300.0,
                },
                "llm_timeout_seconds": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 300.0,
                },
                "edge_tts_first_chunk_timeout_seconds": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 120.0,
                },
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_reading_debounce(
        self,
        debounce_seconds: float | None = None,
        resend_interval_seconds: float | None = None,
        llm_timeout_seconds: float | None = None,
        edge_tts_first_chunk_timeout_seconds: float | None = None,
        **_,
    ):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))

        values = {
            "debounce_seconds": (debounce_seconds, 0.0, 30.0),
            "resend_interval_seconds": (resend_interval_seconds, 0.0, 300.0),
            "llm_timeout_seconds": (llm_timeout_seconds, 0.0, 300.0),
            "edge_tts_first_chunk_timeout_seconds": (
                edge_tts_first_chunk_timeout_seconds,
                0.0,
                120.0,
            ),
        }
        changed: dict[str, float] = {}
        for name, (raw, minimum, maximum) in values.items():
            if raw is None:
                continue
            parsed, error = _coerce_float(raw, 0.0, minimum, maximum)
            if error is not None:
                return Err(SdkError(f"{name}: {error}"))
            current = float(
                getattr(self._cfg.smart_reading, f"reading_{name}", 0.0) or 0.0
            )
            if parsed != current:
                changed[name] = parsed

        if not changed:
            return Ok(
                {
                    "smart_reading": self._smart_reading_payload(),
                    "summary": "no changes (values already applied)",
                    "skipped": True,
                    "skip_reason": "already_applied",
                }
            )

        # Живая мутация: agent-пайплайн перечитывает конфиг каждый тик.
        for name, parsed in changed.items():
            setattr(self._cfg.smart_reading, f"reading_{name}", parsed)

        # Обновить конфиг пайплайна (дебаунс-таймер), если агент запущен.
        self._apply_smart_reading_pipeline_config()

        try:
            self._config_service.persist_smart_reading(**changed)
        except Exception as exc:
            return Err(SdkError(f"persist smart_reading failed: {exc}"))

        try:
            _trace_log_write(
                "UI",
                "Изменены тайминги умного чтения",
                {"changed": changed},
            )
        except Exception:
            pass
        return Ok(
            {
                "smart_reading": self._smart_reading_payload(),
                "summary": (
                    "smart_reading: "
                    + " ".join(f"{k}={v:g}s" for k, v in changed.items())
                ),
            }
        )

    def _smart_reading_payload(self) -> dict:
        """MessagePack-safe payload настроек + live-состояния пайплайна."""
        cfg = self._cfg.smart_reading
        base = {
            "debounce_seconds": float(cfg.reading_debounce_seconds or 0.0),
            "resend_interval_seconds": float(
                cfg.reading_resend_interval_seconds or 0.0
            ),
            "llm_timeout_seconds": float(
                cfg.reading_llm_timeout_seconds or 0.0
            ),
            "edge_tts_first_chunk_timeout_seconds": float(
                cfg.reading_edge_tts_first_chunk_timeout_seconds or 0.0
            ),
        }
        pipeline = self._agent_smart_reading_pipeline()
        if pipeline is not None:
            try:
                live = pipeline.to_payload()
                base.update(live)
            except Exception:
                pass
        return base

    def _agent_smart_reading_pipeline(self):
        agent = getattr(self, "_game_agent", None)
        if agent is None:
            return None
        return getattr(agent, "_smart_reading_pipeline", None)

    def _apply_smart_reading_pipeline_config(self) -> None:
        """Пересобрать SmartReadingConfig из живого конфига и вбить в пайплайн."""
        agent = getattr(self, "_game_agent", None)
        pipeline = getattr(agent, "_smart_reading_pipeline", None) if agent else None
        if pipeline is None:
            return
        try:
            from ..smart_reading_pipeline import SmartReadingConfig

            pipeline.update_config(
                SmartReadingConfig.from_config(self._cfg.smart_reading)
            )
        except Exception:
            pass
