from __future__ import annotations

from market_plugins.galgame_plugin.ocr_text_normalize import (
    _looks_like_ocr_dialogue_normalized_text,
)


class TestCyrillicDialogueGating:
    def test_sentence_with_ascii_period_is_dialogue(self) -> None:
        # Корневой баг: «Кошка не убегает.» (ASCII-точка) отбрасывалась
        # фильтром dialogue_evidence_rejected.
        assert _looks_like_ocr_dialogue_normalized_text("Кошка не убегает.")

    def test_text_with_three_dots_is_dialogue(self) -> None:
        # «П-привет... это» — три точки вместо CJK-эллипса.
        assert _looks_like_ocr_dialogue_normalized_text("П-привет... это")

    def test_narration_ending_with_colon_is_dialogue(self) -> None:
        assert _looks_like_ocr_dialogue_normalized_text(
            "Он замедляет шаг, осторожно приближаясь. Кошка медленно моргает на него:"
        )

    def test_sentence_with_euro_quotes_is_dialogue(self) -> None:
        assert _looks_like_ocr_dialogue_normalized_text("«Ты же обещала.»")

    def test_cyrillic_without_any_punctuation_stays_rejected(self) -> None:
        # Контракт гейта: кириллическая реплика должна содержать хотя бы
        # один знаковый символ (. ! ? …). Беззнаковая строка сохраняется
        # как до-релизный контракт (не расширяем поверхность ложных срабатываний).
        assert not _looks_like_ocr_dialogue_normalized_text("Я просто тут сижу")

    def test_cyrillic_with_exclamation_or_question_mark(self) -> None:
        assert _looks_like_ocr_dialogue_normalized_text("Ты куда это собрался?!")
        assert _looks_like_ocr_dialogue_normalized_text("Что ты здесь делаешь?")

    def test_trailing_period_only_variant(self) -> None:
        assert _looks_like_ocr_dialogue_normalized_text("Поняла тебя с полуслова.")


class TestCyrillicDialogueNegatives:
    def test_noise_digit_parenthesis_stays_rejected(self) -> None:
        # Улика из trace-лога: «(50» — мусор, не реплика.
        assert not _looks_like_ocr_dialogue_normalized_text("(50")

    def test_cyrillic_fragments_below_length_limit(self) -> None:
        assert not _looks_like_ocr_dialogue_normalized_text("ко")
        assert not _looks_like_ocr_dialogue_normalized_text("аха")

    def test_pure_latin_ui_text_stays_rejected(self) -> None:
        # Короткий UI-текст без CJK-пунктуации не должен становиться диалогом.
        assert not _looks_like_ocr_dialogue_normalized_text("Loading")
        assert not _looks_like_ocr_dialogue_normalized_text("Quick save")

    def test_empty_and_whitespace(self) -> None:
        assert not _looks_like_ocr_dialogue_normalized_text("")
        assert not _looks_like_ocr_dialogue_normalized_text("   ")

    def test_english_overlay_words_stay_rejected(self) -> None:
        # Чистые oверлей-метки не превращаются в диалог.
        assert not _looks_like_ocr_dialogue_normalized_text("backlog")
        assert not _looks_like_ocr_dialogue_normalized_text("skip")

    def test_overlay_trap_with_period_is_dialogue_by_contract(self) -> None:
        # Регрессия: русская «кнопка» с точкой после CJK-сильной пунктуации
        # проходит как диалог (допустимое упрощение гейта);
        # фиксируем текущий контракт, чтобы он не сместился.
        assert _looks_like_ocr_dialogue_normalized_text("Пропуск.")

    def test_digit_heavy_cyrillic_line(self) -> None:
        # Цифры + немного кириллицы: не является полноценной репликой.
        assert not _looks_like_ocr_dialogue_normalized_text("47 • 137")
        assert not _looks_like_ocr_dialogue_normalized_text("12345678")
