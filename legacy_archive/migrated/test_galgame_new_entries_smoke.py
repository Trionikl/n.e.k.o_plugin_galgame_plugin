# -*- coding: utf-8 -*-
"""Смоук-тест 4 новых set-entries (этап 6) — запуск под pytest.

Проверяет: live-мутацию вложенных групп конфига (game_mode / smart_reading /
llm_routing / pure_menu_gate), валидацию (hotkey-комбо, числа с запятой),
персист-путь, skipped-ветку и расширенный payload статуса.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from tests.support.entry_flow import make_phase2_plugin, shared_state


def _run(coro):
    return asyncio.run(coro)


def _make_plugin(tmp_path: Path):
    plugin = make_phase2_plugin(tmp_path, shared=shared_state())
    # Харнес не описывает persist_config_override — добавляем stub, чтобы
    # персист-методы config_service проходили (реальный GalgameStore его имеет).
    plugin._persist = SimpleNamespace(
        persist_config_override=lambda *a, **k: None,
        load_context_snapshot=lambda **_k: {},
        persist_context_snapshot=lambda **_k: {},
    )
    return plugin


def test_stage6_game_mode(tmp_path: Path) -> None:
    plugin = _make_plugin(tmp_path)
    # Валидное комбо → hotkey_3d применяется.
    r = _run(plugin.galgame_set_game_mode(game_mode="hotkey_3d", hotkey_3d_combo="ctrl+shift+s"))
    assert r.is_ok(), f"game_mode hotkey3d failed: {r}"
    assert plugin._cfg.game_mode.mode == "hotkey_3d"
    assert plugin._cfg.game_mode.hotkey_3d_combo == "ctrl+shift+s"
    # Невалидное комбо → Err (режим не меняется).
    r2 = _run(plugin.galgame_set_game_mode(game_mode="hotkey_3d", hotkey_3d_combo="nonsense_key"))
    assert r2.is_err(), "invalid combo should be rejected"
    assert plugin._cfg.game_mode.mode == "hotkey_3d"  # не откатилось на novel
    # Невалидный режим → Err.
    r3 = _run(plugin.galgame_set_game_mode(game_mode="bogus"))
    assert r3.is_err()
    # Обратное переключение в novel.
    r4 = _run(plugin.galgame_set_game_mode(game_mode="novel"))
    assert r4.is_ok() and plugin._cfg.game_mode.mode == "novel"


def test_stage6_reading_debounce(tmp_path: Path) -> None:
    plugin = _make_plugin(tmp_path)
    r = _run(plugin.galgame_set_reading_debounce(debounce_seconds="2,5", llm_timeout_seconds=45))
    assert r.is_ok(), f"reading_debounce failed: {r}"
    assert abs(plugin._cfg.smart_reading.reading_debounce_seconds - 2.5) < 1e-6
    assert abs(plugin._cfg.smart_reading.reading_llm_timeout_seconds - 45.0) < 1e-6
    # Без параметров → skipped (значения уже применены).
    r_skip = _run(plugin.galgame_set_reading_debounce())
    assert r_skip.is_ok() and r_skip.value.get("skipped") is True
    # Не-число → Err.
    r_bad = _run(plugin.galgame_set_reading_debounce(debounce_seconds="abc"))
    assert r_bad.is_err()


def test_stage6_llm_routing(tmp_path: Path) -> None:
    plugin = _make_plugin(tmp_path)
    r = _run(
        plugin.galgame_set_llm_routing(
            slot1_model="gemini-3.5-flash-lite",
            slot2_model="gemini-3.1-flash-lite",
            auto_fallback_on_429=True,
        )
    )
    assert r.is_ok(), f"llm_routing failed: {r}"
    assert plugin._cfg.llm_routing.llm_slot1_model == "gemini-3.5-flash-lite"
    assert plugin._cfg.llm_routing.llm_slot2_model == "gemini-3.1-flash-lite"
    assert plugin._cfg.llm_routing.llm_auto_fallback_on_429 is True


def test_stage6_pure_menu_gate(tmp_path: Path) -> None:
    plugin = _make_plugin(tmp_path)
    r = _run(
        plugin.galgame_set_pure_menu_gate(
            enabled=True,
            stopwords_ru=["сохранить", "загрузить"],
            max_lines=10,
            min_match_ratio="0,6",
        )
    )
    assert r.is_ok(), f"pure_menu_gate failed: {r}"
    assert plugin._cfg.pure_menu_gate.pure_menu_gate_enabled is True
    assert plugin._cfg.pure_menu_gate.pure_menu_gate_stopwords_ru == ["сохранить", "загрузить"]
    assert plugin._cfg.pure_menu_gate.pure_menu_gate_max_lines == 10
    assert abs(plugin._cfg.pure_menu_gate.pure_menu_gate_min_match_ratio - 0.6) < 1e-6


def test_stage6_status_payload(tmp_path: Path) -> None:
    plugin = _make_plugin(tmp_path)
    _run(plugin.galgame_set_game_mode(game_mode="hotkey_3d", hotkey_3d_combo="ctrl+alt+f8"))
    status = _run(plugin._build_status_payload_async())
    for key in ["game_mode", "smart_reading", "llm_routing", "pure_menu_gate", "hotkey3d_active"]:
        assert key in status, f"status missing {key}"
    assert status["game_mode"] == "hotkey_3d"
    assert isinstance(status["smart_reading"], dict)
    assert isinstance(status["llm_routing"], dict)
    assert isinstance(status["pure_menu_gate"], dict)
