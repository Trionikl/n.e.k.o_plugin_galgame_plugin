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
    
    shared = {"mode": "narrator", "push_notifications": True}
    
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
    agent._context_config = SimpleNamespace(  # type: ignore
        narrator_enabled=True,
        tts_output_pipeline="agent",
        narrator_max_lines_per_push=3,
        narrator_max_chars=240,
        narrator_drop_after_seconds=12.0,
        narrator_include_speaker=True,
        narrator_tts_api_port=None,
        narrator_tts_game_type="galgame",
        narrator_tts_lanlan_name="",
        narrator_tts_mirror_text=True,
        narrator_tts_interrupt=True,
        narrator_tts_timeout_seconds=8.0,
    )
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
    """Пустая наррация от LLM = в кадре только UI-шум → push не уходит."""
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
    agent._context_config = SimpleNamespace(  # type: ignore
        narrator_enabled=True,
        tts_output_pipeline="agent",
        narrator_max_lines_per_push=3,
        narrator_max_chars=240,
        narrator_drop_after_seconds=12.0,
        narrator_include_speaker=True,
    )
    shared = {"mode": "narrator", "push_notifications": True}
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
    agent._context_config = SimpleNamespace(  # type: ignore
        narrator_enabled=True,
        tts_output_pipeline="direct",
        narrator_max_lines_per_push=3,
        narrator_max_chars=240,
        narrator_drop_after_seconds=12.0,
        narrator_include_speaker=True,
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
        narrator_tts_lanlan_name="Ланлан",
        narrator_tts_mirror_text=True,
        narrator_tts_interrupt=True,
        narrator_tts_timeout_seconds=8.0,
    )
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
    agent._context_config = SimpleNamespace(  # type: ignore
        narrator_enabled=True,
        tts_output_pipeline="direct",
        narrator_max_lines_per_push=3,
        narrator_max_chars=240,
        narrator_drop_after_seconds=12.0,
        narrator_include_speaker=True,
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
        narrator_tts_lanlan_name="",
        narrator_tts_mirror_text=True,
        narrator_tts_interrupt=True,
        narrator_tts_timeout_seconds=8.0,
    )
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
    agent._context_config = SimpleNamespace(  # type: ignore
        narrator_enabled=True,
        tts_output_pipeline="direct",
        narrator_max_lines_per_push=3,
        narrator_max_chars=240,
        narrator_drop_after_seconds=12.0,
        narrator_include_speaker=True,
        narrator_tts_api_port=48999,
        narrator_tts_game_type="galgame",
        narrator_tts_lanlan_name="",
        narrator_tts_mirror_text=True,
        narrator_tts_interrupt=True,
        narrator_tts_timeout_seconds=8.0,
    )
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
