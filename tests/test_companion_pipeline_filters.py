"""Тесты переработки конвейера сопровождения (ТЗ 27.11.2026).

Покрывают:
- R5/D4: фильтр служебного маркера [PASS] в ``_push_agent_message``;
- R5: капсула scene_delta без LLM-инструкции «Право на молчание»;
- D4: сброс дедупа контента и однократного лога блокировки в
  ``_reset_runtime_state``;
- D3: гейт SmartReading при активном нарраторе (один владелец реплики);
- R7: entry ``galgame_set_narrator_settings`` — опциональный interval +
  dwell (строки/запятая/границы);
- R1: статистика бенчмарка (avg/median, пустой вход).
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from market_plugins.galgame_plugin.agent_scene_context import (
    SCENE_DELTA_LLM_DIRECTIVE,
)
from market_plugins.galgame_plugin.agent_sync import (
    AgentSyncMixin,
    _content_is_service_marker,
)
from market_plugins.galgame_plugin.agent_lifecycle import AgentLifecycleMixin
from market_plugins.galgame_plugin.plugin_entries.galgame_set_narrator_settings import (
    _GalgameSetNarratorSettingsMixin,
)
from market_plugins.galgame_plugin.ocr_benchmark import _stats_ms

from tests.support.plugin_runtime_stubs import install_plugin_runtime_stubs

install_plugin_runtime_stubs()


# ─── R5: helper служебного маркера ────────────────────────────────────────


@pytest.mark.parametrize(
    "content,expected",
    [
        ("[PASS]", True),
        ("[ pass ]", True),
        ("[Pass]", True),
        ("Право на молчание", True),
        ("право на молчание, верни ровно [PASS]", True),
        ("Привет, путник!", False),
        # Голое слово без скобок — легитимный игровой текст, не фильтруем.
        ("pass", False),
        ("", False),
        ("   ", False),
        (None, False),
    ],
)
def test_content_is_service_marker(content: Any, expected: bool) -> None:
    assert _content_is_service_marker(content) is expected


# ─── R5: фильтр в _push_agent_message (до доставки) ──────────────────────


class _LoggerStub:
    def warning(self, *args: Any, **kwargs: Any) -> None: ...

    def info(self, *args: Any, **kwargs: Any) -> None: ...

    def debug(self, *args: Any, **kwargs: Any) -> None: ...


class _FilterProbe(AgentSyncMixin):
    """Минимальный объект с миксином sync для проверки фильтра на входе."""

    def __init__(self) -> None:
        self.pushed: list[dict[str, Any]] = []
        self._logger = _LoggerStub()
        self._plugin = SimpleNamespace(
            plugin_id="galgame_plugin",
            push_message=self._fake_push,
        )
        self._scene_tracker = SimpleNamespace(recent_pushes=[])
        self._message_router = SimpleNamespace(
            inbound_messages=[],
            outbound_messages=[],
            last_interruption={},
            recent_push_records=lambda: [],
        )

    def _fake_push(self, **kwargs: Any) -> dict[str, Any]:
        self.pushed.append(kwargs)
        return {"submitted": True}

    def _maybe_augment_with_character_anchor(
        self, shared: dict[str, Any], content: str, *, kind: str
    ) -> str:
        return content

    def _enqueue_outbound_message(self, **kwargs: Any) -> dict[str, Any]:
        return {**kwargs, "metadata": dict(kwargs.get("metadata") or {})}

    def _mark_message(self, *args: Any, **kwargs: Any) -> None: ...

    def _record_push_history(self, *args: Any, **kwargs: Any) -> None: ...

    def _recent_push_records(self) -> list[dict[str, Any]]:
        return []


@pytest.mark.asyncio
async def test_push_agent_message_filters_pass_marker() -> None:
    probe = _FilterProbe()
    result = await probe._push_agent_message(
        {},
        kind="scene_delta",
        content="[PASS]",
        scene_id="scene-1",
        route_id="route-1",
    )
    assert result is False
    assert probe.pushed == []


@pytest.mark.asyncio
async def test_push_agent_message_filters_truncated_directive() -> None:
    probe = _FilterProbe()
    result = await probe._push_agent_message(
        {},
        kind="scene_delta",
        content="Право на молчание",
        scene_id="scene-1",
        route_id="route-1",
    )
    assert result is False
    assert probe.pushed == []


@pytest.mark.asyncio
async def test_push_agent_message_passes_normal_scene_text() -> None:
    probe = _FilterProbe()
    result = await probe._push_agent_message(
        {},
        kind="scene_delta",
        content="Галгейм: живое обновление сюжета:\nНовейшие стабильные реплики:\n- Алиса: Привет, путник!",
        scene_id="scene-1",
        route_id="route-1",
    )
    assert result is True
    assert len(probe.pushed) == 1


# ─── R5: капсула scene_delta без инструкции ──────────────────────────────


def test_scene_delta_capsule_has_no_llm_directive() -> None:
    from market_plugins.galgame_plugin.agent_core import GameLLMAgent

    capsule = GameLLMAgent._format_scene_delta_for_cat(
        new_stable_lines=[
            {"speaker": "Алиса", "text": "Привет, путник!", "stability": "stable"},
        ],
        new_choices=[],
    )
    assert capsule
    assert "Право на молчание" not in capsule
    assert "[PASS]" not in capsule
    assert "Привет, путник!" in capsule
    assert "Галгейм: живое обновление сюжета:" in capsule


def test_scene_delta_directive_constant_requests_pass_marker() -> None:
    # Sanity: директива существует и живёт в metadata (llm_directives),
    # а не в контенте капсулы.
    assert "[PASS]" in SCENE_DELTA_LLM_DIRECTIVE
    assert "Право на молчание" in SCENE_DELTA_LLM_DIRECTIVE


# ─── D4: сброс дедупа и однократного лога блокировки ─────────────────────


@pytest.mark.asyncio
async def test_reset_runtime_state_clears_dedup_and_block_flags(
    tmp_path: Any,
) -> None:
    from tests.support.entry_flow import EntryContext, GalgamePlugin
    from tests.support.memory_flow import (
        _Logger,
        _make_effective_config,
        _make_plugin_dirs,
    )
    from market_plugins.galgame_plugin.agent_core import GameLLMAgent
    from market_plugins.galgame_plugin.host_agent_adapter import HostAgentAdapter
    from market_plugins.galgame_plugin.llm_gateway import LLMGateway

    plugin_dir, bridge_root = _make_plugin_dirs(tmp_path)
    config = _make_effective_config(bridge_root)
    ctx = EntryContext(plugin_dir, config)
    plugin = GalgamePlugin(ctx)
    logger = _Logger()
    adapter = HostAgentAdapter(logger)
    gateway = LLMGateway(plugin, logger, config)
    agent = GameLLMAgent(
        plugin=plugin,
        logger=logger,
        llm_gateway=gateway,
        host_adapter=adapter,
    )

    agent._scene_delta_block_logged_mode = "push"
    agent._last_scene_delta_content_hash = "deadbeef"
    await agent._reset_runtime_state(cancel_host_task=False, clear_retry=False)
    assert agent._scene_delta_block_logged_mode == ""
    assert agent._last_scene_delta_content_hash == ""


# ─── D3: SmartReading не дублирует реплику нарратора ─────────────────────


class _GateProbe:
    def __init__(self, *, narrator_enabled: bool, pipeline: str) -> None:
        self.submitted: list[str] = []
        self._smart_reading_pipeline = SimpleNamespace(
            config=SimpleNamespace(enabled=True),
            submit=self._submit,
        )
        self._context_config = SimpleNamespace(
            narrator_enabled=narrator_enabled,
            tts_output_pipeline=pipeline,
        )
        self._logger = _LoggerStub()

    async def _submit(self, text: str, *, screen_type: str = "") -> None:
        self.submitted.append(text)


def _gate_shared() -> dict[str, Any]:
    return {"mode": "narrator"}


@pytest.mark.asyncio
async def test_smart_reading_skipped_while_narrator_active() -> None:
    probe = _GateProbe(narrator_enabled=True, pipeline="agent")
    snapshot = {"text": "Привет, путник!", "scene_id": "scene-1"}
    # Два тика подряд с той же репликой: submit не вызывается ни разу,
    # а разовый лог не дублируется (флаг текста выставляется один раз).
    await AgentLifecycleMixin._maybe_submit_smart_reading(
        probe, _gate_shared(), snapshot, 0.0
    )
    await AgentLifecycleMixin._maybe_submit_smart_reading(
        probe, _gate_shared(), snapshot, 1.0
    )
    assert probe.submitted == []


@pytest.mark.asyncio
async def test_smart_reading_runs_when_narrator_pipeline_off() -> None:
    probe = _GateProbe(narrator_enabled=True, pipeline="off")
    snapshot = {"text": "Привет, путник!", "scene_id": "scene-1"}
    await AgentLifecycleMixin._maybe_submit_smart_reading(
        probe, _gate_shared(), snapshot, 0.0
    )
    assert probe.submitted == ["Привет, путник!"]


@pytest.mark.asyncio
async def test_smart_reading_runs_when_narrator_disabled() -> None:
    probe = _GateProbe(narrator_enabled=False, pipeline="agent")
    snapshot = {"text": "Привет, путник!", "scene_id": "scene-1"}
    await AgentLifecycleMixin._maybe_submit_smart_reading(
        probe, _gate_shared(), snapshot, 0.0
    )
    assert probe.submitted == ["Привет, путник!"]


# ─── R7: entry галgame_set_narrator_settings (dwell) ─────────────────────


class _RecordingConfigService:
    def __init__(self) -> None:
        self.interval_calls: list[float] = []
        self.dwell_calls: list[float] = []
        self.attention_calls: list[bool] = []

    def persist_narrator_respond_interval(
        self, *, min_interval_seconds: float
    ) -> bool:
        self.interval_calls.append(float(min_interval_seconds))
        return True

    def persist_narrator_dwell(self, *, dwell_min_seconds: float) -> bool:
        self.dwell_calls.append(float(dwell_min_seconds))
        return True

    def persist_narrator_attention_gate(self, *, enabled: bool) -> None:
        # ТЗ 29.11: метод должен существовать и не бросать NameError —
        # регрессия отсутствия импорта STORE_NARRATOR_ATTENTION_GATE_ENABLED.
        self.attention_calls.append(bool(enabled))


class _FakeNarratorPlugin(_GalgameSetNarratorSettingsMixin):
    def __init__(self) -> None:
        self._cfg = SimpleNamespace(
            tts_output_pipeline="agent",
            narrator=SimpleNamespace(
                narrator_respond_min_interval_seconds=0.0,
                narrator_dwell_min_seconds=10.0,
                narrator_attention_gate_enabled=False,
            ),
        )
        self._config_service = _RecordingConfigService()

    def _not_configured_message(self) -> str:
        return "plugin not configured"


@pytest.mark.asyncio
async def test_narrator_settings_dwell_only_keeps_interval() -> None:
    plugin = _FakeNarratorPlugin()
    result = await plugin.galgame_set_narrator_settings(dwell_min_seconds=25)
    assert result.is_ok(), f"expected Ok, got {result!r}"
    assert plugin._cfg.narrator.narrator_dwell_min_seconds == 25.0
    assert plugin._cfg.narrator.narrator_respond_min_interval_seconds == 0.0
    assert plugin._config_service.dwell_calls == [25.0]
    assert plugin._config_service.interval_calls == []
    assert result.value["narrator_dwell_min_seconds"] == 25.0


@pytest.mark.asyncio
async def test_narrator_settings_dwell_comma_string_parsed() -> None:
    plugin = _FakeNarratorPlugin()
    result = await plugin.galgame_set_narrator_settings(dwell_min_seconds="12,5")
    assert result.is_ok(), f"expected Ok, got {result!r}"
    assert plugin._cfg.narrator.narrator_dwell_min_seconds == 12.5


@pytest.mark.asyncio
async def test_narrator_settings_dwell_non_numeric_rejected() -> None:
    plugin = _FakeNarratorPlugin()
    result = await plugin.galgame_set_narrator_settings(dwell_min_seconds="abc")
    assert result.is_err()
    assert plugin._cfg.narrator.narrator_dwell_min_seconds == 10.0


@pytest.mark.asyncio
async def test_narrator_settings_dwell_out_of_bounds_rejected() -> None:
    plugin = _FakeNarratorPlugin()
    for bad in (0, 500, "0", "121"):
        result = await plugin.galgame_set_narrator_settings(dwell_min_seconds=bad)
        assert result.is_err(), f"expected Err for {bad!r}"
    assert plugin._cfg.narrator.narrator_dwell_min_seconds == 10.0
    assert plugin._config_service.dwell_calls == []


# ─── ТЗ 29.11: тумблер алгоритма сопровождения (attention gate) ───────────


@pytest.mark.asyncio
async def test_narrator_settings_attention_gate_persists_without_name_error() -> None:
    """NameError `STORE_NARRATOR_ATTENTION_GATE_ENABLED` больше не возникает."""
    plugin = _FakeNarratorPlugin()
    result = await plugin.galgame_set_narrator_settings(attention_gate_enabled=True)
    assert result.is_ok(), f"expected Ok, got {result!r}"
    assert plugin._cfg.narrator.narrator_attention_gate_enabled is True
    assert plugin._config_service.attention_calls == [True]
    assert result.value["narrator_attention_gate_enabled"] is True
    assert "режим внимания" in result.value["summary"]


@pytest.mark.asyncio
async def test_narrator_settings_attention_gate_toggle_off() -> None:
    plugin = _FakeNarratorPlugin()
    plugin._cfg.narrator.narrator_attention_gate_enabled = True
    result = await plugin.galgame_set_narrator_settings(attention_gate_enabled=False)
    assert result.is_ok(), f"expected Ok, got {result!r}"
    assert plugin._cfg.narrator.narrator_attention_gate_enabled is False
    assert plugin._config_service.attention_calls == [False]
    assert result.value["narrator_attention_gate_enabled"] is False


@pytest.mark.asyncio
async def test_narrator_settings_attention_gate_noop_when_unchanged() -> None:
    plugin = _FakeNarratorPlugin()
    result = await plugin.galgame_set_narrator_settings(attention_gate_enabled=False)
    assert result.is_ok(), f"expected Ok, got {result!r}"
    assert plugin._config_service.attention_calls == []
    assert result.value["narrator_attention_gate_enabled"] is False


# ─── R1: статистика бенчмарка ─────────────────────────────────────────────


def test_benchmark_stats_avg_and_median() -> None:
    odd = _stats_ms([10.0, 30.0, 20.0])
    assert odd == {"frames": 3, "avg_ms": 20.0, "median_ms": 20.0}
    even = _stats_ms([10.0, 20.0, 30.0, 40.0])
    assert even["frames"] == 4
    assert even["avg_ms"] == 25.0
    assert even["median_ms"] == 25.0


def test_benchmark_stats_empty() -> None:
    assert _stats_ms([]) == {"frames": 0, "avg_ms": None, "median_ms": None}
