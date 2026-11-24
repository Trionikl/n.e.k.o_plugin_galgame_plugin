from __future__ import annotations

from ._common import (
    Err,
    Ok,
    SdkError,
    _coerce_bool,
    _trace_log_write,
    plugin_entry,
    tr,
)


def _coerce_stopwords(value: object) -> list[str] | None:
    """Принять список стоп-слов (list/str). Выдаёт список или None."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        items = [str(x).strip().lower() for x in value if str(x or "").strip()]
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        # Разделители: запятая или перенос строки.
        parts = [p for p in raw.replace(",", "\n").splitlines() if p.strip()]
        items = [p.strip().lower() for p in parts]
    else:
        return None
    # Дедупликация с сохранением порядка.
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _coerce_ratio(value: object, *, default: float):
    if value is None:
        return None, None
    try:
        if isinstance(value, str):
            value = value.strip().replace(",", ".")
        parsed = float(value)
    except (TypeError, ValueError):
        return None, f"invalid ratio: {value!r}"
    parsed = max(0.0, min(1.0, parsed))
    return parsed, None


class _GalgameSetPureMenuGateMixin:
    @plugin_entry(
        id="galgame_set_pure_menu_gate",
        name=tr(
            "entries.galgame_set_pure_menu_gate.name",
            default="Фильтр системных меню (RU/EN)",
        ),
        description=tr(
            "entries.galgame_set_pure_menu_gate.description",
            default=(
                "Включить/выключить фильтр «чистых» системных меню и настроить "
                "стоп-слова (RU/EN), максимальное число строк и минимальную "
                "долю совпадений."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "stopwords_ru": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "stopwords_en": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "max_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                },
                "min_match_ratio": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                },
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_pure_menu_gate(
        self,
        enabled: bool | None = None,
        stopwords_ru: object = None,
        stopwords_en: object = None,
        max_lines: int | None = None,
        min_match_ratio: float | None = None,
        **_,
    ):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))

        pmg = self._cfg.pure_menu_gate
        persist_kwargs: dict[str, object] = {}
        changed: list[str] = []

        if enabled is not None:
            new_flag = _coerce_bool(enabled, default=True)
            if bool(new_flag) != bool(pmg.pure_menu_gate_enabled):
                pmg.pure_menu_gate_enabled = bool(new_flag)
                persist_kwargs["enabled"] = bool(new_flag)
                changed.append("enabled")

        for param, attr in (
            ("stopwords_ru", "pure_menu_gate_stopwords_ru"),
            ("stopwords_en", "pure_menu_gate_stopwords_en"),
        ):
            raw = locals()[param]
            if raw is None:
                continue
            cleaned = _coerce_stopwords(raw)
            if cleaned is None:
                return Err(SdkError(f"{param} must be a list of strings"))
            if cleaned != list(getattr(pmg, attr) or []):
                setattr(pmg, attr, cleaned)
                persist_kwargs[
                    "stopwords_ru" if param == "stopwords_ru" else "stopwords_en"
                ] = cleaned
                changed.append(param)

        if max_lines is not None:
            try:
                parsed_lines = max(1, min(50, int(max_lines)))
            except (TypeError, ValueError):
                return Err(SdkError(f"invalid max_lines: {max_lines!r}"))
            if parsed_lines != int(pmg.pure_menu_gate_max_lines):
                pmg.pure_menu_gate_max_lines = parsed_lines
                persist_kwargs["max_lines"] = parsed_lines
                changed.append("max_lines")

        if min_match_ratio is not None:
            parsed_ratio, error = _coerce_ratio(
                min_match_ratio, default=0.5
            )
            if error is not None:
                return Err(SdkError(f"min_match_ratio: {error}"))
            if parsed_ratio is not None and parsed_ratio != float(
                pmg.pure_menu_gate_min_match_ratio
            ):
                pmg.pure_menu_gate_min_match_ratio = parsed_ratio
                persist_kwargs["min_match_ratio"] = parsed_ratio
                changed.append("min_match_ratio")

        if not changed:
            return Ok(
                {
                    "pure_menu_gate": self._pure_menu_gate_payload(),
                    "summary": "no changes (values already applied)",
                    "skipped": True,
                    "skip_reason": "already_applied",
                }
            )

        # Hot-reload: OCR-менеджер перечитывает конфиг гейта каждый тик.
        if self._ocr_reader_manager is not None:
            try:
                self._ocr_reader_manager.update_config(self._cfg)
            except Exception:
                pass

        try:
            self._config_service.persist_pure_menu_gate(**persist_kwargs)
        except Exception as exc:
            return Err(SdkError(f"persist pure_menu_gate failed: {exc}"))

        try:
            _trace_log_write(
                "UI",
                "Изменён фильтр системных меню",
                {"changed": changed},
            )
        except Exception:
            pass
        return Ok(
            {
                "pure_menu_gate": self._pure_menu_gate_payload(),
                "summary": "pure_menu_gate: " + ", ".join(changed),
            }
        )

    def _pure_menu_gate_payload(self) -> dict:
        pmg = self._cfg.pure_menu_gate
        return {
            "enabled": bool(pmg.pure_menu_gate_enabled),
            "stopwords_ru": list(pmg.pure_menu_gate_stopwords_ru),
            "stopwords_en": list(pmg.pure_menu_gate_stopwords_en),
            "max_lines": int(pmg.pure_menu_gate_max_lines),
            "min_match_ratio": float(pmg.pure_menu_gate_min_match_ratio),
        }
