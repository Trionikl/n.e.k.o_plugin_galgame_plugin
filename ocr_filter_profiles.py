"""Профили эвристик фильтрации OCR-текста под целевой процесс.

ТЗ 29.11: GalGame-эвристика (имя спикера + реплика с пунктуацией) массово
отсекала системный текст MMO (квесты, диалоги NPC, описания объектов).
Профили декларативные: добавление новой игры — одна строка в
_PROCESS_FILTER_PROFILE_RULES, без правки логики.
"""
from __future__ import annotations

FILTER_PROFILE_STRICT = "galgame_strict"
FILTER_PROFILE_MMO_RELAXED = "mmo_relaxed"

# (подстрока имени процесса в нижнем регистре, профиль). Декларативно:
# расширение под новую MMO — добавление кортежа, хардкода логики нет.
_PROCESS_FILTER_PROFILE_RULES: tuple[tuple[str, str], ...] = (
    ("gw2-64.exe", FILTER_PROFILE_MMO_RELAXED),   # Guild Wars 2
    ("gw2.exe", FILTER_PROFILE_MMO_RELAXED),
)

_PROFILE_HEURISTICS = {
    FILTER_PROFILE_STRICT: "strict_dialogue",
    FILTER_PROFILE_MMO_RELAXED: "relaxed_dialogue",
}


def resolve_filter_profile(process_name: str, window_title: str = "") -> str:
    """Определить профиль фильтрации по имени процесса целевого окна."""
    process = str(process_name or "").strip().lower()
    for needle, profile in _PROCESS_FILTER_PROFILE_RULES:
        if needle in process:
            return profile
    return FILTER_PROFILE_STRICT


def heuristics_label(profile: str) -> str:
    """Человекочитаемая метка активных эвристик для трейс-лога."""
    return _PROFILE_HEURISTICS.get(profile, "strict_dialogue")
