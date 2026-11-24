"""GET-точка входа: чтение текущего системного промпта спутницы (ТЗ 5.2).

Эквивалент ``GET /api/galgame/settings/prompt``: ядро N.E.K.O не даёт
плагину регистрировать свои HTTP-роуты, поэтому операция доступна
штатным RPC ``galgame_get_agent_prompt``. Возвращает MessagePack-safe
структуру ``{"prompt": str, "is_default": bool}``.
"""
from __future__ import annotations

from ._common import (
    Err,
    Ok,
    SdkError,
    plugin_entry,
    tr,
)
from ..agent_prompt_config import get_agent_prompt_config


class _GalgameGetAgentPromptMixin:
    @plugin_entry(
        id="galgame_get_agent_prompt",
        name=tr("entries.galgame_get_agent_prompt.name", default="Получить системный промпт спутницы"),
        description=tr(
            "entries.galgame_get_agent_prompt.description",
            default=(
                "Возвращает текущий системный промпт спутницы (Режим Agent) "
                "и флаг заводского значения."
            ),
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["summary"],
    )
    async def galgame_get_agent_prompt(self, **_):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        config = get_agent_prompt_config()
        prompt = str(config.get() or "")
        is_default = bool(config.is_default())
        return Ok(
            {
                "prompt": prompt,
                "is_default": is_default,
                "summary": (
                    "agent prompt loaded: "
                    f"chars={len(prompt)}, is_default={is_default}"
                ),
            }
        )
