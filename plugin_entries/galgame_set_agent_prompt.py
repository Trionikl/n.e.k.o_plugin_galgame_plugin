"""POST-точка входа: сохранение системного промпта спутницы (ТЗ 5.2).

Эквивалент ``POST /api/galgame/settings/prompt``. Валидация: непустой
текст, не длиннее MAX_AGENT_PROMPT_CHARS. При успехе промпт атомарно
записывается в data-dir и применяется на лету (хот-релоад, без
перезапуска); при ошибке записи на диск память не меняется и возвращается
Err. Возврат — MessagePack-safe ``{"prompt", "is_default", "summary"}``.
"""
from __future__ import annotations

from ._common import (
    Err,
    Ok,
    SdkError,
    _log_plugin_noncritical,
    _trace_log_write,
    plugin_entry,
    tr,
)
from ..agent_prompt_config import (
    MAX_AGENT_PROMPT_CHARS,
    get_agent_prompt_config,
)


class _GalgameSetAgentPromptMixin:
    @plugin_entry(
        id="galgame_set_agent_prompt",
        name=tr("entries.galgame_set_agent_prompt.name", default="Сохранить системный промпт спутницы"),
        description=tr(
            "entries.galgame_set_agent_prompt.description",
            default=(
                "Сохраняет кастомный системный промпт спутницы (Режим Agent) "
                "и применяет его к следующему LLM-циклу без перезапуска."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1, "maxLength": MAX_AGENT_PROMPT_CHARS},
            },
            "required": ["prompt"],
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_agent_prompt(self, prompt: str = "", **_):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        text = str(prompt or "").strip()
        if not text:
            return Err(SdkError("prompt must not be empty"))
        if len(text) > MAX_AGENT_PROMPT_CHARS:
            return Err(
                SdkError(
                    f"prompt too long: {len(text)} > {MAX_AGENT_PROMPT_CHARS} chars"
                )
            )
        config = get_agent_prompt_config()
        old_chars = len(str(config.get() or ""))
        try:
            # set() пишет файл атомарно И ТОЛЬКО ПОТОМ меняет память: при
            # ошибке записи диск остаётся прежним, а память — тоже прежней
            # (автоматический откат).
            saved = config.set(text)
        except ValueError as exc:
            return Err(SdkError(str(exc)))
        except RuntimeError as exc:
            _log_plugin_noncritical(
                self.logger,
                "warning",
                "galgame agent prompt persist failed (in-memory rolled back): {}",
                exc,
            )
            return Err(SdkError(f"failed to persist agent prompt: {exc}"))
        try:
            _trace_log_write(
                "UI",
                "Системный промпт спутницы обновлен (Режим Agent)",
                {
                    "chars": len(saved),
                    "old_chars": old_chars,
                    "is_default": bool(config.is_default()),
                },
            )
        except Exception:
            pass
        return Ok(
            {
                "prompt": str(config.get() or ""),
                "is_default": bool(config.is_default()),
                "summary": f"agent prompt saved: chars={len(saved)}",
            }
        )
