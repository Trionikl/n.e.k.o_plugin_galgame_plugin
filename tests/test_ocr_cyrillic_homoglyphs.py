from __future__ import annotations

from market_plugins.galgame_plugin.ocr_text_normalize import _restore_cyrillic_homoglyphs

# Обратная таблица восстановления: кириллица -> латинский гомоглиф.
# Значения — ровно ключи боевой таблицы, поэтому раунд-трип гарантирован.
LATIN_OF_CYRILLIC = {
    "А": "A", "В": "B", "С": "C", "Е": "E", "Н": "H", "К": "K", "М": "M",
    "О": "O", "Р": "P", "Т": "T", "Х": "X",
    "а": "a", "с": "c", "е": "e", "о": "o", "р": "p", "х": "x", "у": "y",
}


def _homogenize(text: str, *, digits: bool = False) -> str:
    """«Заразить» чистую кириллицу латинскими двойниками, как это делает OCR."""
    out: list[str] = []
    for ch in text:
        if digits:
            if ch == "З":
                out.append("3")
                continue
            if ch == "О":
                out.append("0")
                continue
        out.append(LATIN_OF_CYRILLIC.get(ch, ch))
    return "".join(out)


def test_restores_full_russian_sentence() -> None:
    clean = "Он на мгновение замолкает, а потом продолжает говорить"
    dirty = _homogenize(clean)
    assert dirty != clean  # заражение действительно состоялось
    assert _restore_cyrillic_homoglyphs(dirty) == clean


def test_restores_sentence_with_caps_and_digits() -> None:
    clean = "Замолкать Осталось Немного"
    dirty = _homogenize(clean, digits=True)
    assert dirty != clean
    assert _restore_cyrillic_homoglyphs(dirty) == clean


def test_keeps_pure_english_untouched() -> None:
    text = "Hello world, how are you?"
    assert _restore_cyrillic_homoglyphs(text) == text


def test_keeps_pure_cyrillic_untouched() -> None:
    text = "Привет, мир! Сегодня хорошая погода"
    assert _restore_cyrillic_homoglyphs(text) == text


def test_keeps_english_words_inside_russian_sentence() -> None:
    text = "Это B2B и OK, договорились"
    assert _restore_cyrillic_homoglyphs(text) == text


def test_keeps_rare_cyrillic_share_untouched() -> None:
    # Доля кириллицы < 0.3 — строка считается не-русской.
    text = "Hello from a game, my friend я"
    assert _restore_cyrillic_homoglyphs(text) == text


def test_keeps_pure_cjk_untouched() -> None:
    text = "これはゲームのセリフです"
    assert _restore_cyrillic_homoglyphs(text) == text


def test_empty_and_whitespace_untouched() -> None:
    assert _restore_cyrillic_homoglyphs("") == ""
    assert _restore_cyrillic_homoglyphs("   ") == "   "


def test_single_lone_homoglyph_becomes_cyrillic() -> None:
    # Одиночный латинский гомоглиф между русскими словами -> кириллица.
    assert _restore_cyrillic_homoglyphs("он Hа мгновение") == "он На мгновение"
