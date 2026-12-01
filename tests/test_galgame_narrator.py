from __future__ import annotations

import asyncio
import pytest
from pathlib import Path
from types import SimpleNamespace
from market_plugins.galgame_plugin.agent_core import GameLLMAgent
from market_plugins.galgame_plugin.models import DATA_SOURCE_OCR_READER
from tests.support.plugin_runtime_stubs import install_plugin_runtime_stubs
from tests.support.entry_flow import EntryContext, GalgamePlugin
from tests.support.memory_flow import _Logger as _Logger, _make_effective_config, _make_plugin_dirs
from market_plugins.galgame_plugin.llm_gateway import LLMGateway
from market_plugins.galgame_plugin.host_agent_adapter import HostAgentAdapter

install_plugin_runtime_stubs()

@pytest.mark.asyncio
async def test_narrator_mode_behavior(tmp_path: Path) -> None:
    plugin_dir, bridge_root = _make_plugin_dirs(tmp_path)
    ctx = EntryContext(plugin_dir, _make_effective_config(bridge_root))
    plugin = GalgamePlugin(ctx)
    logger = _Logger()
    config = _make_effective_config(bridge_root)
    adapter = HostAgentAdapter(logger)
    gateway = LLMGateway(plugin, logger, config)
    agent = GameLLMAgent(
        plugin=plugin,
        logger=logger,
        llm_gateway=gateway,
        host_adapter=adapter,
    )
    
    # ТЗ 01.12 (п.2): narrator форсирует direct-конвейер (субтитры без
    # спикер-рамки), поэтому agent-пуш с «[Игра] Спикер: ...» проверяем
    # в режиме companion — живой mode плагина тоже companion.
    with plugin._state_lock:
        plugin._state.mode = "companion"
    shared = {"mode": "companion", "push_notifications": True}
    
    from market_plugins.galgame_plugin.service import (
        mode_allows_agent_actuation,
        mode_allows_scene_push,
        mode_allows_narration,
    )
    assert mode_allows_narration("narrator") is True
    assert mode_allows_agent_actuation("narrator") is False
    assert mode_allows_scene_push("narrator") is False

    pushed = []
    async def fake_push(shared_dict, **kwargs):
        pushed.append(kwargs)
        return True
    agent._push_agent_message = fake_push # type: ignore

    lines = [{"speaker": "Alice", "text": "Hello world", "ts": asyncio.get_running_loop().time()}]
    # Слои 1-2 (dwell/attention) в этом тесте проверяют только базовую
    # механику пуша: гейты отключены (отдельные кейсы ниже).
    agent._context_config = _gates_off_config()
    await agent._maybe_narrate_lines(shared, lines, scene_id="s1", route_id="r1")
    
    assert len(pushed) == 1
    assert "Alice" in pushed[0]["content"]
    assert "Hello world" in pushed[0]["content"]


# ── Тесты нового поведения: прямой TTS, агентный push, снятие фокус-гейта ──


def _narrator_agent(tmp_path: Path, **overrides):
    """Агент с фейковым LLM-гейтвеем, доступом к push и (по желанию) TTS."""
    from tests.support.agent_full_flow import _FakeLLMGateway, _FakeHostAdapter

    plugin_dir, bridge_root = _make_plugin_dirs(tmp_path)
    ctx = EntryContext(plugin_dir, _make_effective_config(bridge_root))
    plugin = GalgamePlugin(ctx)
    logger = _Logger()
    config = _make_effective_config(bridge_root)
    gateway = overrides.pop("gateway", _FakeLLMGateway())
    agent = GameLLMAgent(
        plugin=plugin,
        logger=logger,
        llm_gateway=gateway,
        host_adapter=overrides.pop("host_adapter", _FakeHostAdapter()),
        **overrides,
    )
    return agent, plugin


def _gates_off_config(**overrides):
    """Конфиг нарратора для старых тестов: dwell/attention-гейты выключены,
    чтобы проверялась только базовая механика пуша (Слои 1-2 тестируются
    отдельными кейсами ниже)."""
    base = dict(
        narrator_enabled=True,
        tts_output_pipeline="agent",
        narrator_max_lines_per_push=3,
        narrator_max_chars=240,
        narrator_drop_after_seconds=12.0,
        narrator_include_speaker=True,
        narrator_dwell_min_seconds=0.0,
        narrator_skip_gap_seconds=2.0,
        narrator_attention_gate_enabled=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _narrator_lines(ts_offset: float = 0.0) -> list[dict]:
    loop = asyncio.get_running_loop()
    ts = loop.time() - ts_offset
    return [
        {"speaker": "Taylor", "text": "Good morning.", "ts": ts},
        {"speaker": "Yukino", "text": "Доброе утро!", "ts": ts},
    ]


@pytest.mark.asyncio
async def test_agent_pipeline_pushes_game_event_with_respond(tmp_path: Path) -> None:
    """pipeline=agent: реплика уходит push-ом с ai_behavior="respond" и
    текстом-событием «[Игра] Спикер: Текст» (ядро само ответит и озвучит)."""
    from tests.support.agent_full_flow import _FakeLLMGateway

    agent, _plugin = _narrator_agent(
        tmp_path,
        gateway=_FakeLLMGateway(
            narrate_payload={"narration": "Доброе утро!", "degraded": False}
        ),
    )
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    agent._context_config = _gates_off_config()  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )

    assert len(pushed) == 1
    assert pushed[0]["kind"] == "narration"
    assert pushed[0]["ai_behavior"] == "respond"
    assert pushed[0]["metadata"]["tts_pipeline"] == "agent"
    content = str(pushed[0]["content"])
    assert content.startswith("[Игра] ")
    assert "Доброе утро!" in content
    # LLM-фильтр участвовал.
    assert len(agent._llm_gateway.narrate_calls) == 1  # type: ignore


@pytest.mark.asyncio
async def test_agent_pipeline_skips_push_when_llm_filters_everything(
    tmp_path: Path,
) -> None:
    """Пустая наррация от LLM = в кадре только UI-шум → push не уходит.

    ТЗ 01.12 (п.2): режим narrator форсирует direct-конвейер (LLM не
    участвует), поэтому контракт «agent-конвейер + LLM-фильтр» проверяем
    в режиме companion."""
    from tests.support.agent_full_flow import _FakeLLMGateway

    agent, _plugin = _narrator_agent(
        tmp_path,
        gateway=_FakeLLMGateway(narrate_payload={"narration": "", "degraded": True}),
    )
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    agent._context_config = _gates_off_config()  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    assert pushed == []


@pytest.mark.asyncio
async def test_direct_pipeline_calls_speak_endpoint(tmp_path: Path, monkeypatch) -> None:
    """pipeline=direct: HTTP-вызов POST /api/game/galgame/speak с репликой,
    пуш субтитров идёт в любом случае; сбой TTS не роняет пуш."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module

    calls: list[tuple[str, str, dict]] = []

    async def fake_speak_async(conf, line):
        calls.append((str(conf.get("tts_game_type") or ""), line, dict(conf)))
        return True, "queued (HTTP 200)"

    monkeypatch.setattr(narrator_module, "_narrator_direct_tts_speak", fake_speak_async)
    agent, _plugin = _narrator_agent(tmp_path)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    agent._context_config = _gates_off_config(
        tts_output_pipeline="direct",
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
        narrator_tts_lanlan_name="Ланлан",
        narrator_tts_mirror_text=True,
        narrator_tts_interrupt=True,
        narrator_tts_timeout_seconds=8.0,
    )  # type: ignore
    shared = {"mode": "narrator", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )

    # TTS-вызов случился (не quiet-режим).
    assert len(calls) == 1
    assert calls[0][0] == "galgame"
    assert "Доброе утро!" in calls[0][1]
    # Пуш субтитров также ушёл со статусом TTS.
    assert len(pushed) == 1
    assert pushed[0]["kind"] == "narration"
    assert pushed[0]["metadata"]["tts_pipeline"] == "direct"
    assert pushed[0]["metadata"]["tts_status"] == "sent"


@pytest.mark.asyncio
async def test_direct_pipeline_failure_still_pushes_subtitles(
    tmp_path: Path, monkeypatch
) -> None:
    """Сбой TTS (сервер недоступен) → метка failed, но пуш субтитров идёт."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module

    async def failing_speak(conf, line):
        return False, "ConnectError: no main server"

    monkeypatch.setattr(narrator_module, "_narrator_direct_tts_speak", failing_speak)
    agent, _plugin = _narrator_agent(tmp_path)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    agent._context_config = _gates_off_config(
        tts_output_pipeline="direct",
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
        narrator_tts_lanlan_name="",
        narrator_tts_mirror_text=True,
        narrator_tts_interrupt=True,
        narrator_tts_timeout_seconds=8.0,
    )  # type: ignore
    shared = {"mode": "narrator", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    assert len(pushed) == 1
    assert pushed[0]["metadata"]["tts_status"] == "failed"
    assert pushed[0]["metadata"]["tts_detail"].startswith("ConnectError")


@pytest.mark.asyncio
async def test_quiet_silent_mode_skips_tts_and_sends_read(
    tmp_path: Path, monkeypatch
) -> None:
    """Тихий режим (silent): TTS не вызывается; push-метка narration_quiet,
    ai_behavior="read" (без ответа/озвучки от ядра)."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module

    speak_calls: list[str] = []

    async def spy_speak(conf, line):
        speak_calls.append(line)
        return True, "queued"

    monkeypatch.setattr(narrator_module, "_narrator_direct_tts_speak", spy_speak)
    agent, _plugin = _narrator_agent(tmp_path)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    agent._context_config = _gates_off_config(
        tts_output_pipeline="direct",
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
        narrator_tts_lanlan_name="",
        narrator_tts_mirror_text=True,
        narrator_tts_interrupt=True,
        narrator_tts_timeout_seconds=8.0,
    )  # type: ignore
    shared = {"mode": "silent", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    # TTS не вызывался.
    assert speak_calls == []
    # Субтитры-пуш всё же ушёл, помечен quiet.
    assert len(pushed) == 1
    assert pushed[0]["metadata"]["narration_quiet"] is True
    assert pushed[0]["metadata"].get("tts_status") in (None, "skipped")


def test_focus_pause_exempt_for_narrator_and_companion(tmp_path: Path) -> None:
    """1b: оракул фокус-паузы возвращает False для narrator/companion даже
    когда окно не в фокусе (stable_line обязан идти в озвучку в фоне).
    choice_advisor остаётся под гейтом (автопродвижение требует фокуса)."""
    agent, _plugin = _narrator_agent(tmp_path)
    runtime = {
        "enabled": True,
        "status": "active",
        "ocr_context_state": "observed",
        "process_name": "TheLamentingGeese.exe",
        "window_title": "TheLamentingGeese",
        "pid": 4242,
        "target_is_foreground": False,
    }
    base = {
        "mode": "narrator",
        "push_notifications": True,
        "current_connection_state": "active",
        "active_game_id": "demo.alpha",
        "active_session_id": "sess-a",
        "last_seq": 2,
        "latest_snapshot": {
            "speaker": "Taylor",
            "text": "Good morning.",
            "scene_id": "scene-a",
            "line_id": "line-1",
            "ts": "2026-04-21T08:31:00Z",
        },
        "active_data_source": DATA_SOURCE_OCR_READER,
        "ocr_reader_runtime": dict(runtime),
    }

    def _shared(mode: str) -> dict:
        state = dict(base)
        state["mode"] = mode
        state["ocr_reader_runtime"] = dict(runtime)
        return state

    assert agent._should_pause_for_target_window_focus(_shared("narrator")) is False
    assert agent._should_pause_for_target_window_focus(_shared("companion")) is False
    # choice_advisor — автопродвижение: пауза сохранена.
    assert agent._should_pause_for_target_window_focus(_shared("choice_advisor")) is True
    # silent — пассивный режим, но без автопродвижения; гейт не нужен,
    # однако поведение оставлено консервативным (пауза), это не регрессия.
    assert agent._should_pause_for_target_window_focus(_shared("silent")) is True


def test_narrator_mode_allows_capsule_delivery(tmp_path: Path) -> None:
    """1c: в narrator режиме капсула (наррация по каждой новой стабильной
    реплике) расписывается, даже если scene_push для narrator запрещён."""
    agent, _plugin = _narrator_agent(tmp_path)
    shared_narrator = {
        "mode": "narrator",
        "push_notifications": True,
    }
    shared_companion = {
        "mode": "companion",
        "push_notifications": True,
    }
    shared_narrator_off = {
        "mode": "narrator",
        "push_notifications": False,
    }
    # scene-push для narrator запрещён (семантика не поменялась).
    assert agent._should_push_scene(shared_narrator) is False
    # Но условие доставки капсулы (как в _maybe_push_periodic_scene_summary):
    def _allow(shared):
        mode = str(shared.get("mode") or "").strip().lower()
        return agent._should_push_scene(shared) or (
            mode == "narrator" and bool(shared.get("push_notifications"))
        )

    assert _allow(shared_narrator) is True
    assert _allow(shared_companion) is True
    # push_notifications выключен — капсулы нет.
    assert _allow(shared_narrator_off) is False


# ── Слои естественного поведения: dwell / fatigue / право на молчание ──────


def _dwell_agent(tmp_path: Path, gateway=None, **config_overrides):
    """Агент с отключёнными по умолчанию гейтами (для тонкой настройки)."""
    from tests.support.agent_full_flow import _FakeLLMGateway

    agent, _plugin = _narrator_agent(
        tmp_path,
        gateway=gateway or _FakeLLMGateway(
            narrate_payload={"narration": "Реакция спутницы!", "degraded": False}
        ),
    )
    agent._context_config = _gates_off_config(**config_overrides)  # type: ignore
    return agent


@pytest.mark.asyncio
async def test_dwell_gate_delays_narration_until_line_settles(tmp_path: Path) -> None:
    """Слой 1: реплика, живущая на экране >= dwell_min_seconds, получает
    ответ после dwell-задержки; мгновенного пуша нет."""
    agent = _dwell_agent(tmp_path, narrator_dwell_min_seconds=0.05)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    # Мгновенно: пуша ещё нет (dwell-таймер ждёт).
    assert pushed == []
    task = agent._narrator_pending_dwell_task
    assert task is not None
    await task
    assert len(pushed) == 1
    assert pushed[0]["kind"] == "narration"


@pytest.mark.asyncio
async def test_dwell_gate_superseded_by_new_line(tmp_path: Path) -> None:
    """Слой 1: пришедшая новая реплика заменяет ожидающую — старый кандидат
    не наррируется (быстрая смена строк = перемотка)."""
    agent = _dwell_agent(tmp_path, narrator_dwell_min_seconds=0.05)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    first_task = agent._narrator_pending_dwell_task
    # Новая реплика (другой текст) приходит до истечения dwell.
    await agent._maybe_narrate_lines(
        shared,
        [{"speaker": "Yukino", "text": "Уже вечер...", "ts": asyncio.get_running_loop().time()}],
        scene_id="s1",
        route_id="r1",
    )
    # Старая dwell-задача отменена: ожидаем CancelledError при ожидании.
    try:
        await first_task
    except asyncio.CancelledError:
        pass
    assert first_task.cancelled()
    second_task = agent._narrator_pending_dwell_task
    assert second_task is not None
    await second_task
    # Наррирован только актуальный (второй) кандидат.
    assert len(pushed) == 1
    assert "Yukino" in str(pushed[0]["content"])


@pytest.mark.asyncio
async def test_dwell_gate_skips_fast_forward_gap(tmp_path: Path) -> None:
    """Слой 1b: гэп между двумя последними стабилизациями < skip_gap_seconds
    = перемотка Skip/Ctrl — молчание, LLM не вызывается."""
    from tests.support.agent_full_flow import _FakeLLMGateway

    gateway = _FakeLLMGateway(
        narrate_payload={"narration": "Реакция!", "degraded": False}
    )
    agent = _dwell_agent(
        tmp_path,
        gateway=gateway,
        narrator_dwell_min_seconds=0.02,
        narrator_skip_gap_seconds=2.0,
    )
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    loop = asyncio.get_running_loop()
    now = loop.time()
    shared = {"mode": "companion", "push_notifications": True}
    lines = [
        {"speaker": "A", "text": "Первая строка.", "ts": now - 0.5},
        {"speaker": "B", "text": "Вторая строка.", "ts": now - 0.2},
    ]
    await agent._maybe_narrate_lines(shared, lines, scene_id="s1", route_id="r1")
    task = agent._narrator_pending_dwell_task
    assert task is not None
    await task
    assert pushed == []
    assert gateway.narrate_calls == []


@pytest.mark.asyncio
async def test_attention_gate_ignore_consumes_line_without_llm(
    tmp_path: Path, monkeypatch
) -> None:
    """Слой 2 (IGNORE ~40%): LLM не вызывается, счётчик усталости ставится."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module
    from tests.support.agent_full_flow import _FakeLLMGateway

    gateway = _FakeLLMGateway(
        narrate_payload={"narration": "Реакция!", "degraded": False}
    )
    agent = _dwell_agent(
        tmp_path,
        gateway=gateway,
        narrator_dwell_min_seconds=0.0,
        narrator_attention_gate_enabled=True,
    )

    class _FixedRandom:
        @staticmethod
        def random() -> float:
            return 0.9  # > 0.60 → IGNORE

        @staticmethod
        def randint(low: int, high: int) -> int:
            return 3

    monkeypatch.setattr(narrator_module, "_narrator_random", _FixedRandom)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    assert pushed == []
    assert gateway.narrate_calls == []
    assert agent._streak_fatigue == 3


@pytest.mark.asyncio
async def test_attention_gate_fatigue_blocks_followup_lines(
    tmp_path: Path, monkeypatch
) -> None:
    """Слой 2: при streak_fatigue > 0 реплики съедаются без обращения к LLM,
    пока счётчик не обнулится."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module
    from tests.support.agent_full_flow import _FakeLLMGateway

    gateway = _FakeLLMGateway(
        narrate_payload={"narration": "Реакция!", "degraded": False}
    )
    agent = _dwell_agent(
        tmp_path,
        gateway=gateway,
        narrator_dwell_min_seconds=0.0,
        narrator_attention_gate_enabled=True,
    )
    agent._streak_fatigue = 2

    class _FixedRandom:
        @staticmethod
        def random() -> float:
            return 0.1  # DEEP (не понадобится — fatigue съест реплики)

        @staticmethod
        def randint(low: int, high: int) -> int:
            return 6

    monkeypatch.setattr(narrator_module, "_narrator_random", _FixedRandom)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    assert agent._streak_fatigue == 1
    assert pushed == []
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    assert agent._streak_fatigue == 0
    assert pushed == []
    assert gateway.narrate_calls == []


@pytest.mark.asyncio
async def test_attention_gate_glance_trims_narration_to_15_words(
    tmp_path: Path, monkeypatch
) -> None:
    """Слой 2 (GLANCE ~35%): короткая реплика — наррация обрезается до
    15 слов с многоточием."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module
    from tests.support.agent_full_flow import _FakeLLMGateway

    long_reply = " ".join(f"слово{i}" for i in range(1, 21))
    gateway = _FakeLLMGateway(
        narrate_payload={"narration": long_reply, "degraded": False}
    )
    agent = _dwell_agent(
        tmp_path,
        gateway=gateway,
        narrator_dwell_min_seconds=0.0,
        narrator_attention_gate_enabled=True,
    )

    class _FixedRandom:
        @staticmethod
        def random() -> float:
            return 0.3  # 0.25 <= roll < 0.60 → GLANCE

        @staticmethod
        def randint(low: int, high: int) -> int:
            return 4

    monkeypatch.setattr(narrator_module, "_narrator_random", _FixedRandom)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    assert len(pushed) == 1
    # Обрезка по словам считается по наррации (без рамки события
    # "[Игра] Taylor:" — спикер первой строки, он идёт в event-текст).
    event_text = str(pushed[0]["content"])
    narration_part = (
        event_text.split("Taylor: ", 1)[1] if "Taylor: " in event_text else event_text
    )
    words = narration_part.replace("…", "").split()
    assert len(words) == 15
    assert narration_part.endswith("…")


@pytest.mark.asyncio
async def test_right_to_silence_pass_marker_blocks_push(
    tmp_path: Path,
) -> None:
    """Слой 3: [PASS] от модели = полная тишина — ни пуша, ни TTS."""
    from tests.support.agent_full_flow import _FakeLLMGateway

    gateway = _FakeLLMGateway(
        narrate_payload={"narration": "[PASS]", "degraded": False}
    )
    agent = _dwell_agent(tmp_path, gateway=gateway, narrator_dwell_min_seconds=0.0)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )
    assert pushed == []
    assert len(gateway.narrate_calls) == 1


@pytest.mark.asyncio
async def test_smart_reading_pipeline_skips_tts_on_pass_marker() -> None:
    """Слой 3 в SmartReadingPipeline: [PASS] → TTS не вызывается."""
    from market_plugins.galgame_plugin.smart_reading_pipeline import (
        SmartReadingConfig,
        SmartReadingPipeline,
    )

    llm_calls: list[str] = []
    tts_chunks: list[bytes] = []

    async def fake_llm(text, context):
        llm_calls.append(text)
        return {"narration": "[PASS]"}

    async def fake_tts(text):
        tts_chunks.append(text.encode("utf-8"))
        yield b"audio"
        return

    pipeline = SmartReadingPipeline(
        config=SmartReadingConfig(debounce_seconds=0.0, llm_timeout_seconds=1.0),
        llm_fn=fake_llm,
        tts_fn=fake_tts,
    )
    await pipeline.submit("Рядовая бытовая реплика", screen_type="dialogue")
    # Даём фоновым задачам завершиться.
    for _ in range(20):
        if not pipeline.is_processing and llm_calls:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert llm_calls, "LLM должен был вызваться"
    assert tts_chunks == [], "[PASS] не должен доходить до TTS"


# ── ТЗ 01.12: защита TTS от отмены и подавление scene_delta усталостью ────


@pytest.mark.asyncio
async def test_direct_tts_cancelled_error_is_logged_not_silent(
    tmp_path: Path, monkeypatch
) -> None:
    """ТЗ 01.12 (A1): CancelledError в прямом TTS больше не глотается
    молча — в трейс пишется явная запись об отмене, исключение
    пробрасывается дальше (как и требует контракт asyncio)."""
    import sys

    from market_plugins.galgame_plugin import agent_narrator as narrator_module
    from market_plugins.galgame_plugin import trace_log as trace_log_module

    logged: list[tuple[str, str]] = []

    def fake_trace(channel, message, data=None):
        logged.append((channel, message))

    # В _narrator_direct_tts_speak трейс импортируется локально
    # (from .trace_log import trace) — патчим источник.
    monkeypatch.setattr(trace_log_module, "trace", fake_trace)

    class _HangingClient:
        def __init__(self, timeout=None, proxy=None, trust_env=False):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            await asyncio.sleep(10)  # зависаем — отменяем извне

    class _FakeHttpxModule:
        AsyncClient = _HangingClient

    monkeypatch.setitem(sys.modules, "httpx", _FakeHttpxModule())

    conf = {
        "tts_api_port": 48999,
        "tts_game_type": "galgame",
        "tts_timeout": 8.0,
    }
    task = asyncio.ensure_future(
        narrator_module._narrator_direct_tts_speak(conf, "Тестовая реплика")
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cancel_logs = [msg for channel, msg in logged if channel == "TTS"]
    assert any("отменён" in msg for msg in cancel_logs)


@pytest.mark.asyncio
async def test_direct_tts_survives_worker_cancellation(
    tmp_path: Path, monkeypatch
) -> None:
    """ТЗ 01.12 (B): новый кадр OCR отменяет flush-воркер, но уже идущий
    HTTP-вызов TTS доигрывает (shield), а субтитры доставляет независимая
    задача (done-callback), — пуш не теряется."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module
    from tests.support.agent_full_flow import _FakeLLMGateway

    tts_finished = asyncio.Event()

    async def slow_speak(conf, line):
        await asyncio.sleep(0.05)
        tts_finished.set()
        return True, {"tts_ms": 12.3}

    monkeypatch.setattr(narrator_module, "_narrator_direct_tts_speak", slow_speak)
    agent, _plugin = _narrator_agent(
        tmp_path,
        gateway=_FakeLLMGateway(),
    )
    agent._context_config = _gates_off_config(tts_output_pipeline="direct")  # type: ignore
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "narrator", "push_notifications": True}

    worker = asyncio.ensure_future(
        agent._narrate_lines_core(
            shared, _narrator_lines(), scene_id="s1", route_id="r1"
        )
    )
    await asyncio.sleep(0.005)  # воркер уже ждёт shielded TTS
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker

    # TTS-задача не была отменена воркером: она доиграла.
    await asyncio.wait_for(tts_finished.wait(), timeout=1.0)
    # Done-callback доставил субтитры независимо от отменённого воркера.
    for _ in range(50):
        if pushed:
            break
        await asyncio.sleep(0.01)
    assert len(pushed) == 1
    assert pushed[0]["kind"] == "narration"
    assert pushed[0]["metadata"]["tts_status"] == "sent"


@pytest.mark.asyncio
async def test_companion_fatigue_sets_suppressed_flag(tmp_path: Path) -> None:
    """ТЗ 01.12 (C): при усталости компаньона выставляется флаг подавления —
    _run_scene_capsule_task переведёт scene_delta в read."""
    agent = _dwell_agent(
        tmp_path,
        narrator_dwell_min_seconds=0.0,
        narrator_attention_gate_enabled=True,
    )
    agent._streak_fatigue = 2
    shared = {"mode": "companion", "push_notifications": True}

    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )

    assert agent._streak_fatigue == 1
    assert agent._narrator_attention_decision_suppressed is True


@pytest.mark.asyncio
async def test_scene_delta_read_mode_when_attention_suppressed(
    tmp_path: Path,
) -> None:
    """ТЗ 01.12 (C): suppressed-флаг + режим компаньона → scene_delta уходит
    с ai_behavior="read" (чат хоста не провоцируется respond-ом)."""
    agent, _plugin = _narrator_agent(tmp_path)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    # ТЗ 01.12 (C): флаг выставлен гейтом усталости на предыдущем входе
    # (_narrate_lines_core дропнул реплику). Здесь гейты выключены и
    # наррация прошла бы штатно, поэтому нарратор замокан — проверяем
    # именно ветку suppressed в _run_scene_capsule_task.
    agent._narrator_attention_decision_suppressed = True
    agent._streak_fatigue = 3

    async def fake_narrate(*args, **kwargs):
        return None

    agent._maybe_narrate_lines = fake_narrate  # type: ignore
    shared = {"mode": "companion", "push_notifications": True}
    # ТЗ 01.12 (п.3): _run_scene_capsule_task берёт ЖИВОЙ mode пульта
    # (plugin._state.mode), а не снимок shared — синхронизируем их,
    # чтобы проверялась именно ветка suppressed, а не гонка режима.
    plugin = getattr(agent, "_plugin", None)
    if plugin is not None:
        with plugin._state_lock:
            plugin._state.mode = "companion"

    # freshness_check требует order == _scene_summary_latest_observed_order,
    # observation_epoch и совпадения scene/route: имитируем штатный путь
    # планировщика (наблюдение под заказом 1).
    agent._scene_summary_schedule_order_counter = 1
    agent._scene_summary_latest_observed_order = 1
    agent._observed_scene_id = "scene-a"
    agent._observed_route_id = "route-a"

    result = await agent._run_scene_capsule_task(
        lifecycle_generation=agent._start_generation,
        capsule_generation=agent._scene_capsule_generation,
        order=1,
        observation_epoch=agent._scene_capsule_observation_epoch,
        shared=shared,
        session_id="sess-a",
        scene_id="scene-a",
        route_id="route-a",
        boundary_key="sess-a|scene-a",
        data_source="bridge_sdk",
        source_identity="src-1",
        content="Галгейм: живое обновление сюжета:\n- Юки: Привет!",
        event_keys=("k1",),
        stable_tail=("Привет!",),
        choice_group_tail=(),
        target_line_count=1,
        target_choice_count=0,
        new_stable_lines=[{"speaker": "Юки", "text": "Привет!"}],
    )

    assert result is True
    assert len(pushed) == 1
    assert pushed[0]["ai_behavior"] == "read"


# ── ТЗ 01.12: изоляция Рассказчика + форс direct-конвейера ──


@pytest.mark.asyncio
async def test_direct_subtitles_push_not_respond_or_proactive(
    tmp_path: Path, monkeypatch
) -> None:
    """narrator+direct: пуш субтитров идёт как v2 (visibility=["chat"],
    ai_behavior="blind") — без legacy message_type и без respond/proactive.
    Ядро молчит: не отвечает и не озвучивает субтитры (см. аудит ядра в
    PROJECT_STATE.md: blind → delivery_mode=silent → LLM-канал пропущен)."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module

    async def fake_speak_async(conf, line):
        return True, "queued (HTTP 200)"

    monkeypatch.setattr(narrator_module, "_narrator_direct_tts_speak", fake_speak_async)
    agent, _plugin = _narrator_agent(tmp_path)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    agent._context_config = _gates_off_config(
        tts_output_pipeline="direct",
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
    )  # type: ignore
    shared = {"mode": "narrator", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )

    assert len(pushed) == 1
    assert pushed[0]["kind"] == "narration"
    # v2-контракт: слепые субтитры только в чат.
    assert pushed[0]["ai_behavior"] == "blind"
    assert pushed[0].get("visibility") == ["chat"]
    # Legacy proactive_notification не используется.
    assert "message_type" not in pushed[0]
    assert "content_type" not in pushed[0] or pushed[0]["content_type"] != "proactive"


@pytest.mark.asyncio
async def test_narrator_mode_forces_direct_pipeline(
    tmp_path: Path, monkeypatch
) -> None:
    """ТЗ 01.12 (п.2): mode=narrator форсирует direct-конвейер независимо
    от tts_output_pipeline="agent" — LLM-фильтр не вызывается, озвучка
    идёт прямым TTS, метаданные пула фиксируют фактический pipeline=direct."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module
    from tests.support.agent_full_flow import _FakeLLMGateway

    gateway = _FakeLLMGateway(
        narrate_payload={"narration": "Доброе утро!", "degraded": False}
    )
    speak_calls: list[str] = []

    async def fake_speak_async(conf, line):
        speak_calls.append(line)
        return True, "queued (HTTP 200)"

    monkeypatch.setattr(narrator_module, "_narrator_direct_tts_speak", fake_speak_async)
    agent, _plugin = _narrator_agent(tmp_path, gateway=gateway)
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    agent._context_config = _gates_off_config(
        tts_output_pipeline="agent",
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
    )  # type: ignore
    shared = {"mode": "narrator", "push_notifications": True}
    await agent._maybe_narrate_lines(
        shared, _narrator_lines(), scene_id="s1", route_id="r1"
    )

    # LLM-фильтр НЕ вызван — конвейер форсирован в direct.
    assert gateway.narrate_calls == []
    # Прямой TTS состоялся.
    assert len(speak_calls) == 1
    # Пуш субтитров — blind, метаданные фиксируют фактический direct.
    assert len(pushed) == 1
    assert pushed[0]["ai_behavior"] == "blind"
    assert pushed[0]["metadata"]["tts_pipeline"] == "direct"


@pytest.mark.asyncio
async def test_worker_cancellation_does_not_cancel_inflight_tts(
    tmp_path: Path, monkeypatch
) -> None:
    """ТЗ 01.12 (потерянные строки, п.1): TTS-задача полностью отсоединена
    от воркера — отмена воркера буфера (новый кадр OCR) НЕ отменяет
    inflight-TTS: HTTP-вызов доигрывает, done-callback доставляет пуш
    субтитров и финальную метку tts_ok. Строка не теряется."""
    from market_plugins.galgame_plugin import agent_narrator as narrator_module
    from tests.support.agent_full_flow import _FakeLLMGateway

    tts_finished = asyncio.Event()

    async def slow_speak(conf, line):
        await asyncio.sleep(0.05)
        tts_finished.set()
        return True, {"tts_ms": 12.3}

    monkeypatch.setattr(narrator_module, "_narrator_direct_tts_speak", slow_speak)
    agent, _plugin = _narrator_agent(
        tmp_path,
        gateway=_FakeLLMGateway(),
    )
    agent._context_config = _gates_off_config(tts_output_pipeline="direct")  # type: ignore
    pushed: list[dict] = []

    async def fake_push(shared, **kwargs):
        pushed.append(kwargs)
        return True

    agent._push_agent_message = fake_push  # type: ignore
    shared = {"mode": "narrator", "push_notifications": True}

    worker = asyncio.ensure_future(
        agent._narrate_lines_core(
            shared, _narrator_lines(), scene_id="s1", route_id="r1"
        )
    )
    # Воркер уже создал detached TTS-задачу и ушёл в пуш субтитров.
    await asyncio.sleep(0.005)
    inflight = agent._narrator_tts_inflight_task
    assert inflight is not None and not inflight.done()
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker

    # Inflight-TTS НЕ отменена вместе с воркером: доигрывает до конца.
    await asyncio.wait_for(tts_finished.wait(), timeout=1.0)
    ok, detail = await asyncio.wait_for(inflight, timeout=1.0)
    assert ok is True
    # Done-callback detached-задачи доставил пуш субтитров и метку tts_ok.
    for _ in range(50):
        if pushed:
            break
        await asyncio.sleep(0.01)
    assert len(pushed) == 1
    assert pushed[0]["kind"] == "narration"
    assert pushed[0]["ai_behavior"] == "blind"
    assert pushed[0]["metadata"]["tts_status"] == "sent"


@pytest.mark.asyncio
async def test_cancel_caller_stack_logged(monkeypatch) -> None:
    """ТЗ 02.12: трейс отмены снимает стек ВЫЗЫВАЮЩЕГО в момент .cancel()
    (снаружи отменённой задачи) — caller_stack непустой. Внутри отменённой
    задачи стек пуст (фреймы размотаны исключением), поэтому хелпер
    trace_task_cancel живёт в trace_log и вызывается ДО task.cancel()."""
    from market_plugins.galgame_plugin import trace_log as trace_log_module

    logged: list[tuple[str, str, dict]] = []

    def fake_trace(channel, message, data=None):
        logged.append((str(channel), str(message), dict(data or {})))

    monkeypatch.setattr(trace_log_module, "trace", fake_trace)

    async def victim() -> None:
        await asyncio.sleep(10)

    task = asyncio.ensure_future(victim())
    await asyncio.sleep(0)  # задача стартовала
    # Вызов хелпера из реального места отмены (снаружи задачи).
    trace_log_module.trace_task_cancel(task, "тестовая отмена")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cancel_logs = [entry for entry in logged if entry[0] == "CANCEL"]
    assert cancel_logs, "трейс CANCEL должен быть записан"
    data = cancel_logs[-1][2]
    caller_stack = data.get("caller_stack") or []
    assert isinstance(caller_stack, list) and len(caller_stack) > 0, (
        "caller_stack должен быть непустым (стек вызывающего до отмены)"
    )
    assert any("test_cancel_caller_stack_logged" in frame for frame in caller_stack)
    assert data.get("reason") == "тестовая отмена"
    assert data.get("task_name")
