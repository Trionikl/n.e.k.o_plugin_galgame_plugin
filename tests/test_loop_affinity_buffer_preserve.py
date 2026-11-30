"""Регрессия: смена event loop не должна уничтожать диалоговый буфер.

Трейс-лог 29.11 (reason=loop_bound_state_clear): каждый опрос статуса из UI
(peek_status на другом цикле, чем тик таймера) сбрасывал буфер реплик, и ни
одна капсула не доживала до озвучки/LLM — режимы «Сопровождение» и
«Рассказчик» молчали.

После фикса _clear_loop_bound_state():
  - незавершённая flush-таска старого цикла отменяется;
  - накопленные элементы (items/reserved_keys) сохраняются;
  - flush перепланируется на текущем цикле (flush_task — новая, pending).
"""
from __future__ import annotations

from types import SimpleNamespace

from market_plugins.galgame_plugin.agent_lifecycle import AgentLifecycleMixin


def _make_fake_agent() -> SimpleNamespace:
    """Минимальный агент с полями, которые трогает _clear_loop_bound_state."""
    agent = SimpleNamespace()
    agent._planning_task = None
    agent._planning_candidates = []
    agent._planning_choice_signature = ()
    agent._planning_started_at = 0.0
    agent._starting_actuation = False
    agent._scene_summary_inflight = {}
    agent._start_generation = 0
    agent._dialogue_buffer_store = lambda: {}
    agent._dialogue_buffer_state = lambda key: None
    agent._cancel_foreign_task = lambda task: None
    agent._dialogue_buffer_schedule_flush = lambda key: None
    agent._dialogue_buffer_trace = lambda *a, **k: None
    return agent


def _stub_affinity_mixin() -> None:
    agent = _make_fake_agent()
    AgentLifecycleMixin._clear_loop_bound_state(agent)
    return agent


def test_clear_loop_bound_state_keeps_buffer_empty():
    """Пустой стор: вызов не падает, стор остаётся пустым."""
    store: dict[str, dict] = {}
    agent = _make_fake_agent()
    agent._dialogue_buffer_store = lambda: store
    AgentLifecycleMixin._clear_loop_bound_state(agent)
    assert store == {}
    assert agent._start_generation == 1


def test_clear_loop_bound_state_cancels_and_reschedules_flush():
    """Старая flush-таска отменяется, содержимое сохраняется,
    flush перепланируется на текущем цикле."""
    store: dict[str, dict] = {}
    state = {
        "items": {"line:1": {"text": "Привет, капитан!"}},
        "reserved_keys": ["line:1"],
        "flush_task": None,
        "flush_generation": 0,
    }
    store["boundary-1"] = state
    rescheduled: list[str] = []
    agent = _make_fake_agent()
    agent._dialogue_buffer_store = lambda: store
    agent._dialogue_buffer_schedule_flush = lambda key: rescheduled.append(key)
    cancellog: list[object] = []
    agent._cancel_foreign_task = lambda task: cancellog.append(task)

    AgentLifecycleMixin._clear_loop_bound_state(agent)

    # Содержимое буфера не дропнуто.
    assert store["boundary-1"]["items"] == {"line:1": {"text": "Привет, капитан!"}}
    assert store["boundary-1"]["reserved_keys"] == ["line:1"]
    # Запланирована доставка на текущем цикле.
    assert rescheduled == ["boundary-1"]
    assert agent._start_generation == 1


def test_clear_loop_bound_state_cancels_running_flush_task():
    """Незавершённая flush-таска отменяется, новая таска ставится после."""
    store: dict[str, dict] = {}

    # Sentinel «таска» — без живого event loop (агенский код отменит её
    # через _cancel_foreign_task, а в тесте это просто маркер).
    class _FakeTask:
        def done(self) -> bool:
            return False

    old_task = _FakeTask()

    state = {
        "items": {"line:1": {"text": "текст"}},
        "reserved_keys": ["line:1"],
        "flush_task": old_task,
    }
    store["boundary-2"] = state
    rescheduled: list[str] = []
    agent = _make_fake_agent()
    agent._dialogue_buffer_store = lambda: store
    agent._dialogue_buffer_schedule_flush = lambda key: rescheduled.append(key)

    cancellog: list[object] = []
    agent._cancel_foreign_task = lambda task: cancellog.append(task)

    AgentLifecycleMixin._clear_loop_bound_state(agent)

    assert cancellog == [old_task]
    assert rescheduled == ["boundary-2"]
    assert store["boundary-2"]["items"] == {"line:1": {"text": "текст"}}
