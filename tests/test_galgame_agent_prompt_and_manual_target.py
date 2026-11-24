"""ТЗ 2.1/2.3/3.1/4.1/5: ручное окно без фолбэка, троттлинг паузы захвата,
стоп-слова меню сохранения и управляемый системный промпт спутницы.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from market_plugins.galgame_plugin import agent_prompt_config as galgame_agent_prompt_config
# ВАЖНО: фасад ocr_reader импортируется ПЕРВЫМ — модули-миксины
# (ocr_manager_capture / ocr_manager_text) циклически тянут его внутри,
# и только полностью инициализированный фасад разрешает цикл корректно.
from market_plugins.galgame_plugin.ocr_reader import (
    DetectedGameWindow,
    OcrReaderManager,
    OcrWindowTarget,
)
from market_plugins.galgame_plugin import ocr_manager_capture as galgame_ocr_manager_capture
from market_plugins.galgame_plugin import ocr_manager_text as galgame_ocr_manager_text
from market_plugins.galgame_plugin.llm_backend import GalgameLLMBackend
from market_plugins.galgame_plugin.llm_prompts import build_prompt_messages_with_metadata
from market_plugins.galgame_plugin.models import OCR_CAPTURE_PROFILE_STAGE_SAVE_LOAD
from market_plugins.galgame_plugin.screen_classifier import classify_screen_from_ocr

pytestmark = pytest.mark.plugin_unit


# ---------------------------------------------------------------------------
# 5.1: singleton управляемого системного промпта
# ---------------------------------------------------------------------------
def test_agent_prompt_singleton_default_set_file_reset(tmp_path: Path) -> None:
    cfg = galgame_agent_prompt_config.AgentPromptConfig()
    # Заводское значение по умолчанию.
    assert cfg.get() == galgame_agent_prompt_config.DEFAULT_AGENT_PROMPT
    assert cfg.is_default() is True

    custom = "Мой кастомный промпт: коротко и по делу (maria-test)."
    cfg.initialize(tmp_path / "agent_prompt.txt")
    # Файла ещё нет -> остаётся заводской.
    assert cfg.get() == galgame_agent_prompt_config.DEFAULT_AGENT_PROMPT

    saved = cfg.set("   " + custom + "   ")
    assert saved == custom
    assert cfg.is_default() is False
    file_text = (tmp_path / "agent_prompt.txt").read_text(encoding="utf-8")
    assert file_text == custom

    # Новый инстанс поднимает промпт из файла.
    cfg2 = galgame_agent_prompt_config.AgentPromptConfig()
    cfg2.initialize(tmp_path / "agent_prompt.txt")
    assert cfg2.get() == custom
    assert cfg2.is_default() is False

    # Сброс возвращает заводской и перезаписывает файл.
    factory = cfg2.reset()
    assert factory == galgame_agent_prompt_config.DEFAULT_AGENT_PROMPT
    assert cfg2.is_default() is True
    assert (tmp_path / "agent_prompt.txt").read_text(encoding="utf-8") == (
        galgame_agent_prompt_config.DEFAULT_AGENT_PROMPT
    )


def test_agent_prompt_singleton_rejects_empty_and_overlong() -> None:
    cfg = galgame_agent_prompt_config.AgentPromptConfig()
    with pytest.raises(ValueError):
        cfg.set("   ")
    with pytest.raises(ValueError):
        cfg.set("x" * (galgame_agent_prompt_config.MAX_AGENT_PROMPT_CHARS + 1))
    # Память не изменилась после ошибок валидации.
    assert cfg.is_default() is True


# ---------------------------------------------------------------------------
# 5: хот-релоад — промпт читается на каждом LLM-вызове
# ---------------------------------------------------------------------------
def _set_global_agent_prompt(text: str | None) -> None:
    galgame_agent_prompt_config._reset_singleton_for_tests()
    if text is not None:
        galgame_agent_prompt_config.get_agent_prompt_config().set(text)


def test_agent_reply_prompt_uses_custom_override() -> None:
    try:
        _set_global_agent_prompt("Маркер-кастом-промпт-ALPHA для тестирования.")
        result = build_prompt_messages_with_metadata("agent_reply", {})
        system_prompt = result.messages[0]["content"]
        assert "Маркер-кастом-промпт-ALPHA" in system_prompt
        assert "Role directive:" in system_prompt
    finally:
        _set_global_agent_prompt(None)


def test_agent_reply_prompt_falls_back_to_factory_default() -> None:
    _set_global_agent_prompt(None)
    try:
        result = build_prompt_messages_with_metadata("agent_reply", {})
        system_prompt = result.messages[0]["content"]
        assert "Role directive:" not in system_prompt
        assert "galgame Game LLM assistance system" in system_prompt
    finally:
        _set_global_agent_prompt(None)


def test_narrate_line_prompt_custom_replaces_narrator() -> None:
    try:
        _set_global_agent_prompt("Маркер-нарратор-БЕТА: шепчи короткие фразы.")
        system_prompt = GalgameLLMBackend._narrate_line_system_prompt(None)
        assert "Маркер-нарратор-БЕТА" in system_prompt
        # JSON-контракт парсера сохранён суффиксом.
        assert 'key "narration"' in system_prompt
        # Встроенная TTS-инструкция заменена.
        assert "TTS narrator" not in system_prompt
    finally:
        _set_global_agent_prompt(None)


def test_narrate_line_prompt_factory_keeps_narrator() -> None:
    _set_global_agent_prompt(None)
    try:
        system_prompt = GalgameLLMBackend._narrate_line_system_prompt(None)
        assert "TTS narrator" in system_prompt
        assert 'key "narration"' in system_prompt
    finally:
        _set_global_agent_prompt(None)


# ---------------------------------------------------------------------------
# 2.1: ручной таргет без фолбэка на авто
# ---------------------------------------------------------------------------
def _bare_selection_manager(target: OcrWindowTarget) -> OcrReaderManager:
    manager = object.__new__(OcrReaderManager)
    manager._manual_target = target
    return manager


def test_manual_selection_no_window_returns_unavailable() -> None:
    target = OcrWindowTarget(
        mode="manual",
        window_key="gone-window",
        process_name="Game.exe",
        normalized_title="game",
        pid=4242,
        last_known_hwnd=999,
    )
    manager = _bare_selection_manager(target)
    result = manager._select_target_window([], memory_reader_runtime={})
    assert result.target is None
    assert result.selection_mode == "manual"
    assert result.selection_detail == "manual_target_unavailable"
    # Ручная блокировка не сбросилась.
    assert manager._manual_target.is_manual() is True


def test_manual_selection_exact_match_wins_over_memory_reader() -> None:
    manual_window = DetectedGameWindow(
        hwnd=777,
        title="Lamenting Geese",
        process_name="TheLamentingGeese.exe",
        pid=19224,
        is_foreground=False,
    )
    memory_window = DetectedGameWindow(
        hwnd=888,
        title="Other Game",
        process_name="OtherGame.exe",
        pid=34284,
        is_foreground=True,
    )
    target = OcrWindowTarget.from_dict(
        {
            "mode": "manual",
            "window_key": manual_window.window_key,
            "process_name": manual_window.process_name,
            "normalized_title": manual_window.normalized_title,
            "pid": manual_window.pid,
            "last_known_hwnd": manual_window.hwnd,
        }
    )
    manager = _bare_selection_manager(target)
    result = manager._select_target_window(
        [memory_window, manual_window],
        memory_reader_runtime={
            "status": "active",
            "pid": memory_window.pid,
            "process_name": memory_window.process_name,
        },
    )
    # ТЗ 2.1: Memory Reader не имеет права переопределить ручное окно.
    assert result.target is not None
    assert result.target.hwnd == manual_window.hwnd
    assert result.selection_detail == "manual_target_exact"
    assert result.selected_by_manual is True
    assert manager._manual_target.is_manual() is True


def test_manual_selection_rebinds_by_signature_when_hwnd_changes() -> None:
    original = DetectedGameWindow(
        hwnd=777,
        title="Lamenting Geese",
        process_name="TheLamentingGeese.exe",
        pid=19224,
    )
    relaunch = DetectedGameWindow(
        hwnd=901,  # новый hwnd после перезапуска игры
        title="Lamenting Geese",
        process_name="TheLamentingGeese.exe",
        pid=4242,
        is_foreground=True,
    )
    target = OcrWindowTarget.from_dict(
        {
            "mode": "manual",
            "window_key": original.window_key,
            "process_name": original.process_name,
            "normalized_title": original.normalized_title,
            "pid": original.pid,
            "last_known_hwnd": original.hwnd,
        }
    )
    manager = _bare_selection_manager(target)
    result = manager._select_target_window([relaunch], memory_reader_runtime=None)
    assert result.target is not None
    assert result.target.hwnd == relaunch.hwnd
    assert result.selection_detail == "manual_target_rebound"
    # Таргет обновлён до нового окна (персистентность на будущее).
    assert manager._manual_target.last_known_hwnd == relaunch.hwnd
    assert manager._manual_target.pid == relaunch.pid


# ---------------------------------------------------------------------------
# 3.1: троттлинг — одна строка «приостановлен» / «возобновлен»
# ---------------------------------------------------------------------------
def test_capture_pause_single_trace_line(monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[tuple[str, str]] = []

    def fake_trace(category: str, message: str, data=None) -> None:
        writes.append((category, message))

    monkeypatch.setattr(
        galgame_ocr_manager_capture,
        "_trace_log_write",
        fake_trace,
    )
    manager = object.__new__(OcrReaderManager)
    manager._last_capture_attempt_at = ""
    manager._last_capture_error = ""
    manager._capture_paused_reason = ""

    error = RuntimeError("target_not_foreground_for_screen_capture: lost focus")
    # Несколько повторов в «паузе» -> одна-единственная строка лога.
    for _ in range(3):
        manager._record_capture_error(now=100.0, error=error)

    pause_lines = [m for c, m in writes if c == "CAPTURE" and "приостановлен" in m.lower()]
    assert len(pause_lines) == 1
    assert manager._capture_paused_reason == "target_not_foreground"

    # Успешный кадр -> пауза снята, одна строка «возобновлен».
    manager._record_capture_success()
    assert manager._capture_paused_reason == ""
    resume_lines = [m for c, m in writes if c == "CAPTURE" and "возобновлен" in m.lower()]
    assert len(resume_lines) == 1

    # Повторный успех без паузы -> новых строк нет.
    manager._record_capture_success()
    resume_lines = [m for c, m in writes if c == "CAPTURE" and "возобновлен" in m.lower()]
    assert len(resume_lines) == 1


# ---------------------------------------------------------------------------
# 4.1: экран сохранения на русском классифицируется как save_load
# ---------------------------------------------------------------------------
def test_russian_save_screen_classified_as_save_load() -> None:
    text = "\n".join(
        [
            "Сохранение",
            "Слот 1: 12 января 2026",
            "Слот 2: Вторник 12:30",
            "Загрузить",
            "Синхронизация",
            "Назад",
        ]
    )
    classification = classify_screen_from_ocr(text)
    assert classification.screen_type == OCR_CAPTURE_PROFILE_STAGE_SAVE_LOAD


def test_russian_dialogue_mentioning_save_not_save_load() -> None:
    # Живой диалог со спикерами (save_hits <= 2) не должен стать меню сохранения.
    text = "\n".join(
        [
            "Сора: Я хотела сохранить этот день в памяти.",
            "Кентаро: Просто запомни его в сердце, без слотов.",
        ]
    )
    classification = classify_screen_from_ocr(text)
    assert classification.screen_type != OCR_CAPTURE_PROFILE_STAGE_SAVE_LOAD


def test_menu_with_save_markers_detected_for_skip() -> None:
    # Точечное правило: menu-экран с >=2 маркерами сохранения блокируется.
    menu_text = "Сохранение\nСлот 1\nЗагрузить\nСинхронизация"
    assert galgame_ocr_manager_text._menu_has_save_load_markers(menu_text) is True
    # Обычное choice-меню без маркеров не блокируется.
    choice_text = "1. Save her.\n2. Leave."
    assert galgame_ocr_manager_text._menu_has_save_load_markers(choice_text) is False
