"""PureMenuGate — двуязычный фильтр «чистых» системных меню.

Блокирует короткие OCR-тексты, которые по набору стоп-слов (RU/EN) являются
системным меню (Save/Load/Options/Quit/Menu/Settings и т.п.), чтобы они не
попадали в LLM-конвейер и не озвучивались.

Защита от ложных срабатываний:
- фильтр срабатывает только при ``line_count <= max_lines``;
- совпавшие стоп-слова должны составлять ``>= min_match_ratio`` от общего
  количества уникальных слов в тексте;
- текст, содержащий длинную реплику (> 60 символов), считается диалогом и
  не блокируется даже при наличии стоп-слов.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .models import (
    OCR_CAPTURE_PROFILE_STAGE_MENU,
    OCR_CAPTURE_PROFILE_STAGE_SAVE_LOAD,
)

# Порог длины строки (в символах), при превышении которого текст уже
# явно не «чистое меню», а содержательный диалог.
_LONG_LINE_THRESHOLD = 60

# Набор символов, которые считаются «словами» при подсчёте доли совпадений.
_WORD_SPLIT_RE = None  # ленивая инициализация


def _split_words(text: str) -> list[str]:
    """Разбить текст на уникальные нижние слова (мин. 2 символа)."""
    import re as _re

    tokens = _re.split(r"[^0-9a-zа-яёіії-]+", text.lower())
    seen: set[str] = set()
    words: list[str] = []
    for token in tokens:
        token = token.strip()
        if len(token) < 2:
            continue
        if token not in seen:
            seen.add(token)
            words.append(token)
    return words


@dataclass(slots=True)
class PureMenuGateDecision:
    """Результат проверки текста через PureMenuGate."""

    blocked: bool
    reason: str = ""
    matched_stopwords: list[str] = field(default_factory=list)
    match_ratio: float = 0.0
    line_count: int = 0
    long_line_present: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "reason": self.reason,
            "matched_stopwords": list(self.matched_stopwords),
            "match_ratio": round(self.match_ratio, 4),
            "line_count": self.line_count,
            "long_line_present": self.long_line_present,
        }


@dataclass(slots=True)
class PureMenuGateConfig:
    """Конфигурация PureMenuGate (зеркало ``GalgamePureMenuGateConfig``)."""

    enabled: bool = True
    stopwords_ru: list[str] = field(default_factory=list)
    stopwords_en: list[str] = field(default_factory=list)
    max_lines: int = 8
    min_match_ratio: float = 0.5


class PureMenuGate:
    """Двуязычный фильтр системных меню.

    Принимает строки OCR-текста и конфигурацию, возвращает
    :class:`PureMenuGateDecision`. Лёгкий (чистый Python, без IO),
    поэтому можно вызывать каждый тик.
    """

    def __init__(self, config: PureMenuGateConfig | None = None) -> None:
        self._config = config or PureMenuGateConfig()

    @property
    def config(self) -> PureMenuGateConfig:
        return self._config

    def update_config(
        self,
        *,
        enabled: bool | None = None,
        stopwords_ru: Sequence[str] | None = None,
        stopwords_en: Sequence[str] | None = None,
        max_lines: int | None = None,
        min_match_ratio: float | None = None,
    ) -> None:
        """Мутирует конфигурацию (без аллокаций), для горячего пересоборa."""
        if enabled is not None:
            self._config.enabled = bool(enabled)
        if stopwords_ru is not None:
            self._config.stopwords_ru = [
                str(item).strip().lower() for item in stopwords_ru if str(item or "").strip()
            ]
        if stopwords_en is not None:
            self._config.stopwords_en = [
                str(item).strip().lower() for item in stopwords_en if str(item or "").strip()
            ]
        if max_lines is not None:
            self._config.max_lines = max(1, min(50, int(max_lines)))
        if min_match_ratio is not None:
            self._config.min_match_ratio = max(0.0, min(1.0, float(min_match_ratio)))

    def check(
        self,
        lines: Iterable[str],
        *,
        screen_type: str = "",
    ) -> PureMenuGateDecision:
        """Проверить текст на «чистое меню».

        :param lines: строки OCR-текста (уже очищенные, без пустых).
        :param screen_type: текущий тип экрана (необязательный, используется
            только для уточнения причины в debug).
        :return: :class:`PureMenuGateDecision` с ``blocked=True``, если текст
            является чистым системным меню и должен быть заблокирован.
        """
        cfg = self._config
        if not cfg.enabled:
            return PureMenuGateDecision(blocked=False, reason="gate_disabled")

        lines_list = [line.strip() for line in lines if line and line.strip()]
        line_count = len(lines_list)
        if line_count == 0:
            return PureMenuGateDecision(blocked=False, reason="empty_text", line_count=0)

        # Защита: слишком длинный текст — не «чистое меню».
        if line_count > cfg.max_lines:
            return PureMenuGateDecision(
                blocked=False,
                reason="too_many_lines",
                line_count=line_count,
            )

        # Защита: наличие длинной реплики — это диалог, не меню.
        long_line_present = any(len(line) > _LONG_LINE_THRESHOLD for line in lines_list)
        if long_line_present:
            return PureMenuGateDecision(
                blocked=False,
                reason="long_line_present",
                line_count=line_count,
                long_line_present=True,
            )

        # Объединяем все строки в один текст и разбираем на слова.
        joined = " ".join(lines_list)
        words = _split_words(joined)
        if not words:
            return PureMenuGateDecision(
                blocked=False, reason="no_words", line_count=line_count
            )

        stopwords = set(cfg.stopwords_ru) | set(cfg.stopwords_en)
        if not stopwords:
            return PureMenuGateDecision(
                blocked=False, reason="no_stopwords_configured", line_count=line_count
            )

        matched = [word for word in words if word in stopwords]
        matched_unique = set(matched)
        # Доля совпадающих стоп-слов от общего числа уникальных слов.
        match_ratio = len(matched_unique) / len(words) if words else 0.0

        if match_ratio < cfg.min_match_ratio:
            return PureMenuGateDecision(
                blocked=False,
                reason="below_match_ratio",
                matched_stopwords=sorted(matched_unique),
                match_ratio=match_ratio,
                line_count=line_count,
                long_line_present=long_line_present,
            )

        # Блокируем. Уточняем причину по типу экрана.
        reason = "stopword_match"
        if screen_type == OCR_CAPTURE_PROFILE_STAGE_MENU:
            reason = "stopword_match_menu"
        elif screen_type == OCR_CAPTURE_PROFILE_STAGE_SAVE_LOAD:
            reason = "stopword_match_save_load"

        return PureMenuGateDecision(
            blocked=True,
            reason=reason,
            matched_stopwords=sorted(matched_unique),
            match_ratio=match_ratio,
            line_count=line_count,
            long_line_present=long_line_present,
        )


# ─── Утилита для быстрого доступа из пайплайна ───────────────────────────────


def is_pure_menu(
    lines: Iterable[str],
    *,
    config: PureMenuGateConfig | None = None,
    screen_type: str = "",
) -> PureMenuGateDecision:
    """Однострочная проверка: является ли текст «чистым меню».

    Создаёт одноразовый инстанс :class:`PureMenuGate`. Для высоконагруженных
    путей (каждый тик) лучше хранить один инстанс и вызывать ``.check()``.
    """
    gate = PureMenuGate(config)
    return gate.check(lines, screen_type=screen_type)
