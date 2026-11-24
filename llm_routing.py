"""LLM-роутинг: два слота моделей с авто-фоллбеком при 429/timeout.

Архитектура N.E.K.O делегирует фактический вызов модели рантайму
(``llm_target_entry_ref`` → config_manager хоста). Плагин со своей стороны:
- хранит описание двух слотов (Slot 1 — основная, Slot 2 — резервная);
- отслеживает, активен ли сейчас фоллбек (слот 2);
- предоставляет «активный слот» для UI и для логов.

Авто-фоллбек на слот 2 срабатывает при 429 (rate limit) или timeout на слоте 1.
Флаг ``llm_auto_fallback_on_429=False`` отключает смену слота.

Модуль чистый (без IO/сети) — его легко тестировать в изоляции.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class LLMModelSlot:
    """Описание одного слота LLM-модели."""

    slot_index: int = 1
    provider: str = "gemini"
    model: str = ""
    api_key_env: str = ""

    def is_configured(self) -> bool:
        return bool(self.model.strip())

    def to_payload(self) -> dict[str, Any]:
        return {
            "slot": self.slot_index,
            "provider": self.provider,
            "model": self.model,
            "api_key_env": self.api_key_env,
        }


@dataclass(slots=True)
class LLMAutoFallbackState:
    """Состояние авто-фоллбека (для статуса/логики UI)."""

    enabled: bool = True
    active_slot: int = 1
    fallback_reason: str = ""
    fallback_since: float = 0.0
    fallback_count: int = 0

    @property
    def is_fallback_active(self) -> bool:
        return self.active_slot == 2

    def to_payload(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "active_slot": self.active_slot,
            "fallback_active": self.is_fallback_active,
            "fallback_reason": self.fallback_reason,
            "fallback_count": self.fallback_count,
        }


class LLMRoutingResolver:
    """Разрешает активный слот LLM и отслеживает авто-фоллбек.

    Использование::

        resolver = LLMRoutingResolver.from_config(config.llm_routing)
        resolver.notify_error(429)   # при 429 на слоте 1
        active = resolver.active_slot()   # → LLMModelSlot (слот 2)
    """

    def __init__(
        self,
        *,
        slot1: LLMModelSlot | None = None,
        slot2: LLMModelSlot | None = None,
        auto_fallback_on_429: bool = True,
        time_fn: Any = None,
    ) -> None:
        self._slot1 = slot1 or LLMModelSlot(1, "gemini", "", "")
        self._slot2 = slot2 or LLMModelSlot(2, "gemini", "", "")
        self._time_fn = time_fn or time.monotonic
        self._state = LLMAutoFallbackState(enabled=bool(auto_fallback_on_429))

    @classmethod
    def from_config(cls, cfg: Any) -> "LLMRoutingResolver":
        """Собрать резолвер из ``GalgameLLMRoutingConfig``."""
        def _slot(index: int) -> LLMModelSlot:
            provider = str(getattr(cfg, f"llm_slot{index}_provider", "gemini") or "gemini").strip()
            model = str(getattr(cfg, f"llm_slot{index}_model", "") or "").strip()
            api_key_env = str(getattr(cfg, f"llm_slot{index}_api_key_env", "") or "").strip()
            return LLMModelSlot(index, provider, model, api_key_env)

        return cls(
            slot1=_slot(1),
            slot2=_slot(2),
            auto_fallback_on_429=bool(getattr(cfg, "llm_auto_fallback_on_429", True)),
        )

    @property
    def slot1(self) -> LLMModelSlot:
        return self._slot1

    @property
    def slot2(self) -> LLMModelSlot:
        return self._slot2

    @property
    def state(self) -> LLMAutoFallbackState:
        return self._state

    def active_slot(self) -> LLMModelSlot:
        """Вернуть текущий активный слот (1 или 2)."""
        return self._slot2 if self._state.active_slot == 2 else self._slot1

    def notify_error(self, error: Any, *, message: str = "") -> LLMModelSlot:
        """Уведомить об ошибке запроса. При 429/timeout на слоте 1 — фоллбек на слот 2.

        :param error: объект ошибки (ищет ``status_code``/``code``).
        :param message: строка ошибки (ищет «429»/«rate limit»/«timeout»).
        :return: активный слот после обработки.
        """
        category = self._classify(error, message)
        if category == "ok":
            # Успешный запрос на слоте 2 не сбрасывает фоллбек автоматически:
            # слот 1 остаётся «подозрительным», пока не пройдёт cooldown
            # (см. maybe_revert). Здесь просто возвращаем текущий.
            return self.active_slot()

        if not self._state.enabled:
            return self.active_slot()

        # Фоллбек только если сейчас активен слот 1 и есть сконфигурированный
        # слот 2, и ошибка — это 429/timeout (те категории, что в ТЗ).
        if (
            self._state.active_slot == 1
            and category in {"busy", "timeout"}
            and self._slot2.is_configured()
        ):
            self._state.active_slot = 2
            self._state.fallback_reason = category
            self._state.fallback_since = self._time_fn()
            self._state.fallback_count += 1
        return self.active_slot()

    def notify_success(self) -> LLMModelSlot:
        """Успешный запрос: если фоллбек активен давно — пробуем вернуться
        на слот 1 (см. :meth:`maybe_revert` по cooldown)."""
        self.maybe_revert()
        return self.active_slot()

    def maybe_revert(self, *, cooldown_seconds: float = 60.0) -> LLMModelSlot:
        """Вернуться на слот 1, если фоллбек был давно (cooldown истёк).

        Повторное возвращение позволяет снова проверить слот 1 — если он
        снова вернёт 429, :meth:`notify_error` переключит обратно.
        """
        if self._state.active_slot != 2:
            return self.active_slot()
        since = float(self._state.fallback_since or 0.0)
        if since <= 0.0:
            return self.active_slot()
        if self._time_fn() - since >= cooldown_seconds:
            self._state.active_slot = 1
            self._state.fallback_reason = ""
            self._state.fallback_since = 0.0
        return self.active_slot()

    def to_payload(self) -> dict[str, Any]:
        """MessagePack-совместимый payload для UI/статуса."""
        return {
            "slot1": self._slot1.to_payload(),
            "slot2": self._slot2.to_payload(),
            "auto_fallback": self._state.to_payload(),
        }

    @staticmethod
    def _classify(error: Any, message: str) -> str:
        """Классифицировать ошибку: 'ok' | 'busy' | 'timeout' | 'other'."""
        status = ""
        if isinstance(error, dict):
            for key in ("status_code", "status", "code"):
                value = error.get(key)
                if value is not None:
                    status = str(value).strip()
                    break
        else:
            for attr in ("status_code", "status", "code"):
                value = getattr(error, attr, None)
                if value is not None:
                    status = str(value).strip()
                    break
        if status == "429":
            return "busy"
        if status in {"408", "504"}:
            return "timeout"
        lowered = str(message or "").lower()
        if "429" in lowered or "rate limit" in lowered or "too many requests" in lowered:
            return "busy"
        if "timeout" in lowered or "timed out" in lowered:
            return "timeout"
        if lowered and lowered != "ok":
            return "other"
        return "ok"
