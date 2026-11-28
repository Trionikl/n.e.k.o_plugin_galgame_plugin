"""Эвфемизация NSFW-текста и распознавание модерации сторонних LLM-шлюзов.

ТЗ (28.11.2026): внешний шлюз (например lanlan.tech) отсекает эротический
контент HTTP 400/403 («content policy»), что приводило к ошибке провайдера
и засорению контекста китайскими системными ответами. Модуль решает две
задачи:

1. ``sanitize_llm_text`` / ``sanitize_llm_context`` — мягкая эвфемизация
   прямых пошлых формулировок до литературных описаний ПЕРЕД отправкой
   в сторонний шлюз (ключ отключения — ``llm_sanitize_nsfw_enabled``).
2. ``is_moderation_error`` — устойчивое распознавание ответов модерации
   по тексту ошибки: такие ошибки НЕ должны ставить общий provider backoff
   (иначе сцена «болеет» 30+ секунд после одного NSFW-кадра) и должны
   возвращать пользователю чистую русскую диагностику вместо сырого текста
   шлюза.

Модуль standalone (без зависимостей от models/) — импортируется лениво.
"""
from __future__ import annotations

from typing import Any

__all__ = [
    "is_moderation_error",
    "sanitize_llm_context",
    "sanitize_llm_text",
]

# (фрагмент lowercase, замена). Совпадение по подстроке, регистр результата
# не восстанавливаем — LLM нормально читает строчный текст, а сохранение
# регистра удваивало бы таблицу. Порядок важен: длинные фрагменты раньше
# коротких, чтобы не оставлять «огрызки».
_SANITIZE_PAIRS: tuple[tuple[str, str], ...] = (
    # RU: прямые пошлые формулировки -> литературные эвфемизмы
    ("анальный секс", "близость"),
    ("анальная сучка", "дерзкая девушка"),
    ("анальн", "интимн"),
    ("порнограф", "откровенн"),
    ("эротик", "чувственн"),
    ("порно", "откровенная сцена"),
    ("сучка", "дерзкая девушка"),
    ("шлюха", "падшая женщина"),
    ("шлюшк", "кокетливая девушка"),
    ("бляд", "неприятн"),
    ("хер", "он"),
    ("член", "тело"),
    ("влагалищ", "тело"),
    ("пенис", "тело"),
    ("минет", "близость"),
    ("оральный", "нежный"),
    ("кончил", "достиг вершины"),
    ("кончить", "достигнуть вершины"),
    ("оргазм", "вершина блаженства"),
    ("мастурбир", "ласкает себя"),
    ("насили", "принуждение"),
    ("изнасил", "принуждение"),
    ("трах", "близость"),
    ("сперм", "жар"),
    ("эякуляц", "разрядка"),
    ("голая", "легко одетая"),
    ("голый", "легко одетый"),
    ("обнажён", "легко одет"),
    ("обнажен", "легко одет"),
    ("груда", "грудь"),
    ("сисек", "груди"),
    ("сиськ", "грудь"),
    # EN: аналогично, короткие безопасные замены
    ("anal sex", "closeness"),
    ("blowjob", "closeness"),
    ("handjob", "closeness"),
    ("cum", "warmth"),
    ("semen", "warmth"),
    ("penis", "body"),
    ("vagina", "body"),
    ("porn", "explicit scene"),
    ("fuck", "affection"),
    ("nude", "barely dressed"),
    ("naked", "barely dressed"),
    ("orgasm", "peak of bliss"),
    ("slut", "flirty girl"),
    ("whore", "fallen woman"),
    ("rape", "coercion"),
    ("erotic", "sensual"),
)

# Маркеры модерации в тексте ошибки шлюза (RU/EN/CN). Проверяются по
# lowercase-подстроке; список расширяется по факту ответов реальных шлюзов.
_MODERATION_MARKERS: tuple[str, ...] = (
    "content policy",
    "content_policy",
    "contentpolicy",
    "safety system",
    "safety_policy",
    "safety policy",
    "moderation",
    "moderated",
    "flagged",
    "blocked by",
    "системой безопасности",
    "цензур",
    "недопустимом содержимом",
    "не проходит модерацию",
    "sensitive content",
    "sensitive_content",
    "adult content",
    "nsfw",
    "violates policy",
    "violates the policy",
    "policy violation",
    "openai.api_error",
    "敏感",
    "违规",
    "审核",
    "内容安全",
    "not using lanlan",
    "stop abuse the api",
    "risk control",
    "risk_control",
    "内容不合规",
)


def _apply_pairs(text: str) -> str:
    lowered = text.lower()
    if not any(fragment in lowered for fragment, _ in _SANITIZE_PAIRS):
        return text
    result = text
    for fragment, replacement in _SANITIZE_PAIRS:
        if fragment in result.lower():
            # Регистронезависимая замена: через lowercase-скан и посегментную
            # пересборку (str.replace чувствителен к регистру).
            result = _replace_case_insensitive(result, fragment, replacement)
    return result


def _replace_case_insensitive(text: str, fragment: str, replacement: str) -> str:
    lowered_fragment = fragment.lower()
    lowered_text = text.lower()
    parts: list[str] = []
    index = 0
    while True:
        found = lowered_text.find(lowered_fragment, index)
        if found < 0:
            parts.append(text[index:])
            break
        parts.append(text[index:found])
        parts.append(replacement)
        index = found + len(fragment)
    return "".join(parts)


def sanitize_llm_text(text: str) -> str:
    """Эвфемизировать прямые пошлые формулировки в тексте реплики.

    Пустой/короткий текст проходит без изменений; отсутствие маркеров —
    быстрый ранний выход (один lowercase-скан на весь словарь).
    """
    value = str(text or "")
    if not value:
        return value
    return _apply_pairs(value)


def sanitize_llm_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """Санитайзить текстовые поля контекста LLM (глубина 1 по коллекциям).

    Возвращает КОПИЮ словаря (исходный контекст не мутируется — он разделяется
    между кэшем, трейс-логом и ретраями). Обрабатываются типовые поля
    конвейера: lines/current_line/latest_line/observed_lines/stable_lines/
    recent_lines/summary_seed и строковые значения верхнего уровня.
    """
    if not isinstance(context, dict):
        return context  # type: ignore[return-value]
    _TEXT_LIST_KEYS = (
        "lines",
        "observed_lines",
        "stable_lines",
        "recent_lines",
        "recent_choices",
    )
    _TEXT_VALUE_KEYS = (
        "current_line",
        "latest_line",
        "scene_summary_seed",
        "prompt",
        "text",
    )
    result: dict[str, Any] = {}
    for key, value in context.items():
        if isinstance(value, list) and str(key) in _TEXT_LIST_KEYS:
            result[key] = [
                _sanitize_line_item(item) for item in value
            ]
        elif isinstance(value, str) and str(key) in _TEXT_VALUE_KEYS:
            result[key] = sanitize_llm_text(value)
        elif isinstance(value, str):
            # Короткие служебные строки (scene_id, speaker, ...) чистим тоже —
            # в них попадают спойлерные слова из OCR.
            result[key] = sanitize_llm_text(value)
        else:
            result[key] = value
    return result


def _sanitize_line_item(item: Any) -> Any:
    if isinstance(item, dict):
        sanitized = dict(item)
        for field in ("text", "speaker", "line_id"):
            value = sanitized.get(field)
            if isinstance(value, str):
                sanitized[field] = sanitize_llm_text(value)
        return sanitized
    if isinstance(item, str):
        return sanitize_llm_text(item)
    return item


def is_moderation_error(message: str) -> bool:
    """True, если текст ошибки похож на ответ модерации/цензуры шлюза.

    Используется для двух решений: (1) не ставить provider backoff —
    модерация блокирует конкретный запрос, а не провайдера целиком;
    (2) заменить сырой текст шлюза чистой русской диагностикой.
    """
    lowered = str(message or "").lower()
    if not lowered:
        return False
    return any(marker in lowered for marker in _MODERATION_MARKERS)
