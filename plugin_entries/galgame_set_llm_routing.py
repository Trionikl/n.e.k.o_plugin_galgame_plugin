from __future__ import annotations

from ._common import (
    Err,
    Ok,
    SdkError,
    _coerce_bool,
    _log_plugin_noncritical,
    _trace_log_write,
    plugin_entry,
    tr,
)


def _norm_str(value: str | None, *, default: str) -> str:
    if value is None:
        return default
    return str(value).strip()


class _GalgameSetLlmRoutingMixin:
    @plugin_entry(
        id="galgame_set_llm_routing",
        name=tr(
            "entries.galgame_set_llm_routing.name",
            default="LLM-роутинг (слот 1 / слот 2)",
        ),
        description=tr(
            "entries.galgame_set_llm_routing.description",
            default=(
                "Настроить два слота LLM-моделей (основной и резервный) и "
                "автоматический фоллбек на резервный слот при 429/timeout."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "slot1_provider": {"type": "string"},
                "slot1_model": {"type": "string"},
                "slot1_api_key_env": {"type": "string"},
                "slot2_provider": {"type": "string"},
                "slot2_model": {"type": "string"},
                "slot2_api_key_env": {"type": "string"},
                "auto_fallback_on_429": {"type": "boolean"},
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_llm_routing(
        self,
        slot1_provider: str | None = None,
        slot1_model: str | None = None,
        slot1_api_key_env: str | None = None,
        slot2_provider: str | None = None,
        slot2_model: str | None = None,
        slot2_api_key_env: str | None = None,
        auto_fallback_on_429: bool | None = None,
        **_,
    ):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))

        routing_cfg = self._cfg.llm_routing
        changed: dict[str, str] = {}
        field_map = {
            "slot1_provider": "llm_slot1_provider",
            "slot1_model": "llm_slot1_model",
            "slot1_api_key_env": "llm_slot1_api_key_env",
            "slot2_provider": "llm_slot2_provider",
            "slot2_model": "llm_slot2_model",
            "slot2_api_key_env": "llm_slot2_api_key_env",
        }
        for param, attr in field_map.items():
            raw = locals()[param]
            if raw is None:
                continue
            new_value = _norm_str(raw, default="")
            if new_value != str(getattr(routing_cfg, attr) or ""):
                changed[attr] = new_value

        if auto_fallback_on_429 is not None:
            new_flag = _coerce_bool(auto_fallback_on_429, default=True)
            if bool(new_flag) != bool(
                getattr(routing_cfg, "llm_auto_fallback_on_429", True)
            ):
                changed["llm_auto_fallback_on_429"] = str(bool(new_flag))

        if not changed:
            return Ok(
                {
                    "llm_routing": self._llm_routing_payload(),
                    "summary": "no changes (values already applied)",
                    "skipped": True,
                    "skip_reason": "already_applied",
                }
            )

        # Живая мутация.
        for attr, value in changed.items():
            if attr == "llm_auto_fallback_on_429":
                setattr(routing_cfg, attr, value == "True")
            else:
                setattr(routing_cfg, attr, value)

        # Обновить роутинг-резолвер агента (горячая замена слотов).
        self._apply_llm_routing_resolver()

        # Персист (принимает именованные ключи в имени слотов).
        persist_kwargs = {
            "slot1_provider": changed.get("llm_slot1_provider"),
            "slot1_model": changed.get("llm_slot1_model"),
            "slot1_api_key_env": changed.get("llm_slot1_api_key_env"),
            "slot2_provider": changed.get("llm_slot2_provider"),
            "slot2_model": changed.get("llm_slot2_model"),
            "slot2_api_key_env": changed.get("llm_slot2_api_key_env"),
            "auto_fallback_on_429": (
                routing_cfg.llm_auto_fallback_on_429
                if "llm_auto_fallback_on_429" in changed
                else None
            ),
        }
        try:
            self._config_service.persist_llm_routing(**persist_kwargs)
        except Exception as exc:
            return Err(SdkError(f"persist llm_routing failed: {exc}"))

        try:
            _trace_log_write(
                "UI",
                "Изменён LLM-роутинг",
                {"changed": changed},
            )
        except Exception:
            pass
        return Ok(
            {
                "llm_routing": self._llm_routing_payload(),
                "summary": "llm_routing: " + ", ".join(sorted(changed)),
            }
        )

    def _llm_routing_payload(self) -> dict:
        """MessagePack-safe payload: конфиг слотов + live-состояние фоллбека."""
        cfg = self._cfg.llm_routing
        base = {
            "slot1": {
                "provider": str(cfg.llm_slot1_provider or ""),
                "model": str(cfg.llm_slot1_model or ""),
                "api_key_env": str(cfg.llm_slot1_api_key_env or ""),
            },
            "slot2": {
                "provider": str(cfg.llm_slot2_provider or ""),
                "model": str(cfg.llm_slot2_model or ""),
                "api_key_env": str(cfg.llm_slot2_api_key_env or ""),
            },
            "auto_fallback_on_429": bool(
                getattr(cfg, "llm_auto_fallback_on_429", True)
            ),
        }
        resolver = self._agent_llm_routing()
        if resolver is not None:
            try:
                live = resolver.to_payload()
                # live: {slot1, slot2, auto_fallback} — добавляем live-состояние.
                fallback = live.get("auto_fallback") or {}
                base["active_slot"] = int(fallback.get("active_slot") or 1)
                base["fallback_active"] = bool(fallback.get("fallback_active"))
                base["fallback_count"] = int(fallback.get("fallback_count") or 0)
                base["fallback_reason"] = str(fallback.get("fallback_reason") or "")
            except Exception:
                pass
        return base

    def _agent_llm_routing(self):
        agent = getattr(self, "_game_agent", None)
        if agent is None:
            return None
        return getattr(agent, "_llm_routing", None)

    def _apply_llm_routing_resolver(self) -> None:
        """Пересобрать LLMRoutingResolver из живого конфига (горячая замена)."""
        agent = getattr(self, "_game_agent", None)
        if agent is None:
            return
        old_resolver = getattr(agent, "_llm_routing", None)
        try:
            from ..llm_routing import LLMRoutingResolver

            new_resolver = LLMRoutingResolver.from_config(self._cfg.llm_routing)
            # Сохраняем текущее состояние фоллбека, чтобы смена моделей не
            # сбрасывала активный слот внезапно.
            if old_resolver is not None:
                try:
                    old_state = old_resolver.state
                    new_state = new_resolver.state
                    new_state.active_slot = old_state.active_slot
                    new_state.fallback_reason = old_state.fallback_reason
                    new_state.fallback_since = old_state.fallback_since
                    new_state.fallback_count = old_state.fallback_count
                except Exception:
                    pass
            agent._llm_routing = new_resolver
        except Exception as exc:
            _log_plugin_noncritical(
                self.logger,
                "warning",
                "galgame llm_routing resolver rebuild failed: {}",
                exc,
            )
