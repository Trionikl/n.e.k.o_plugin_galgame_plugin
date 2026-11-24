"""RESET-точка входа: возврат заводского системного промпта (ТЗ 5.2).

Эквивалент ``POST /api/galgame/settings/prompt/reset``. Возвращает
``DEFAULT_AGENT_PROMPT``, перезаписывает файл данных и сбрасывает флаг
кастомизации. Возврат — MessagePack-safe
``{"prompt", "is_default": True, "summary"}``.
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
    DEFAULT_AGENT_PROMPT,
    get_agent_prompt_config,
)


class _GalgameResetAgentPromptMixin:
    @plugin_entry(
        id="galgame_reset_agent_prompt",
        name=tr("entries.galgame_reset_agent_prompt.name", default="Сбросить системный промпт спутницы"),
        description=tr(
            "entries.galgame_reset_agent_prompt.description",
            default=(
                "Возвращает заводской системный промпт спутницы (Режим Agent) "
                "«Незримая спутница» и применяет его без перезапуска."
            ),
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["summary"],
    )
    async def galgame_reset_agent_prompt(self, **_):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        config = get_agent_prompt_config()
        try:
            factory = config.reset()
        except RuntimeError as exc:
            _log_plugin_noncritical(
                self.logger,
                "warning",
                "galgame agent prompt reset persist failed: {}",
                exc,
            )
            return Err(SdkError(f"failed to persist default agent prompt: {exc}"))
        try:
            _trace_log_write(
                "UI",
                "Системный промпт спутницы сброшен к заводскому значению",
                {"chars": len(factory)},
            )
        except Exception:
            pass
        return Ok(
            {
                "prompt": str(factory or DEFAULT_AGENT_PROMPT),
                "is_default": True,
                "summary": "agent prompt reset to factory default",
            }
        )
