from __future__ import annotations

from typing import Any

from .models import (
    GAME_MODES,
    STORE_GAME_MODE,
    STORE_HOTKEY_3D_COMBO,
    STORE_LLM_AUTO_FALLBACK_ON_429,
    STORE_LLM_SLOT1_API_KEY_ENV,
    STORE_LLM_SLOT1_MODEL,
    STORE_LLM_SLOT1_PROVIDER,
    STORE_LLM_SLOT2_API_KEY_ENV,
    STORE_LLM_SLOT2_MODEL,
    STORE_LLM_SLOT2_PROVIDER,
    STORE_LLM_VISION_ENABLED,
    STORE_LLM_VISION_MAX_IMAGE_PX,
    STORE_OCR_BACKEND_SELECTION,
    STORE_OCR_CAPTURE_BACKEND,
    STORE_OCR_FAST_LOOP_ENABLED,
    STORE_OCR_FULL_FRAME_ENABLED,
    STORE_OCR_POLL_INTERVAL_SECONDS,
    STORE_OCR_SCREEN_TEMPLATES,
    STORE_OCR_TRIGGER_MODE,
    STORE_PURE_MENU_GATE_ENABLED,
    STORE_PURE_MENU_GATE_MAX_LINES,
    STORE_PURE_MENU_GATE_MIN_MATCH_RATIO,
    STORE_PURE_MENU_GATE_STOPWORDS_EN,
    STORE_PURE_MENU_GATE_STOPWORDS_RU,
    STORE_RAPIDOCR_AUTO_DETECT_LANG,
    STORE_RAPIDOCR_AUTO_DETECT_LAST_LANG,
    STORE_RAPIDOCR_LANG_TYPE,
    STORE_RAPIDOCR_OCR_VERSION,
    STORE_READING_DEBOUNCE_SECONDS,
    STORE_READING_EDGE_TTS_FIRST_CHUNK_TIMEOUT_SECONDS,
    STORE_READING_LLM_TIMEOUT_SECONDS,
    STORE_READING_RESEND_INTERVAL_SECONDS,
    STORE_READER_MODE,
    STORE_NARRATOR_ATTENTION_GATE_ENABLED,
    STORE_NARRATOR_DWELL_MIN_SECONDS,
    STORE_NARRATOR_RESPOND_MIN_INTERVAL_SECONDS,
    STORE_TTS_OUTPUT_PIPELINE,
    STORE_WINOCR_LANG,
    json_copy,
)
from .plugin_util_helpers import _migrate_legacy_capture_backend


class GalgamePluginConfigService:
    def __init__(self, plugin: Any) -> None:
        self._plugin = plugin

    def persist_preferences(
        self,
        *,
        bound_game_id: str,
        mode: str,
        push_notifications: bool,
        advance_speed: str,
    ) -> None:
        self._plugin._persist.persist_preferences(
            bound_game_id=bound_game_id,
            mode=mode,
            push_notifications=push_notifications,
            advance_speed=advance_speed,
        )

    def persist_ocr_backend_selection(
        self,
        *,
        backend_selection: str | None,
        capture_backend: str | None,
    ) -> None:
        if backend_selection is not None:
            self._plugin._persist.persist_config_override(
                STORE_OCR_BACKEND_SELECTION,
                backend_selection,
            )
        if capture_backend is not None:
            normalized_capture_backend = _migrate_legacy_capture_backend(capture_backend)
            self._plugin._persist.persist_config_override(
                STORE_OCR_CAPTURE_BACKEND,
                normalized_capture_backend,
            )

    def persist_full_frame(self, *, enabled: bool) -> None:
        self._plugin._persist.persist_config_override(
            STORE_OCR_FULL_FRAME_ENABLED,
            bool(enabled),
        )

    def persist_rapidocr_lang(
        self,
        *,
        lang_type: str | None,
        ocr_version: str | None = None,
        auto_detect_lang: bool | None = None,
        auto_detect_last_lang: str | None = None,
    ) -> None:
        if lang_type is not None:
            self._plugin._persist.persist_config_override(
                STORE_RAPIDOCR_LANG_TYPE,
                lang_type,
            )
        if ocr_version is not None:
            self._plugin._persist.persist_config_override(
                STORE_RAPIDOCR_OCR_VERSION,
                ocr_version,
            )
        if auto_detect_lang is not None:
            self._plugin._persist.persist_config_override(
                STORE_RAPIDOCR_AUTO_DETECT_LANG,
                bool(auto_detect_lang),
            )
        if auto_detect_last_lang is not None:
            self._plugin._persist.persist_config_override(
                STORE_RAPIDOCR_AUTO_DETECT_LAST_LANG,
                auto_detect_last_lang,
            )

    def persist_winocr_lang(self, *, lang: str) -> None:
        self._plugin._persist.persist_config_override(STORE_WINOCR_LANG, str(lang))

    def persist_reader_mode(self, *, reader_mode: str) -> None:
        self._plugin._persist.persist_config_override(STORE_READER_MODE, reader_mode)

    def persist_ocr_timing(
        self,
        *,
        poll_interval_seconds: float,
        trigger_mode: str,
        fast_loop_enabled: bool | None = None,
    ) -> None:
        self._plugin._persist.persist_config_override(
            STORE_OCR_POLL_INTERVAL_SECONDS,
            poll_interval_seconds,
        )
        self._plugin._persist.persist_config_override(
            STORE_OCR_TRIGGER_MODE,
            trigger_mode,
        )
        if fast_loop_enabled is not None:
            self._plugin._persist.persist_config_override(
                STORE_OCR_FAST_LOOP_ENABLED,
                bool(fast_loop_enabled),
            )

    def persist_llm_vision(
        self,
        *,
        vision_enabled: bool,
        vision_max_image_px: int,
    ) -> None:
        self._plugin._persist.persist_config_override(
            STORE_LLM_VISION_ENABLED,
            bool(vision_enabled),
        )
        self._plugin._persist.persist_config_override(
            STORE_LLM_VISION_MAX_IMAGE_PX,
            int(vision_max_image_px),
        )

    def persist_ocr_screen_templates(self, templates: list[dict[str, Any]]) -> None:
        self._plugin._persist.persist_config_override(
            STORE_OCR_SCREEN_TEMPLATES,
            json_copy(templates),
        )

    def persist_tts_output_pipeline(self, *, pipeline: str) -> None:
        self._plugin._persist.persist_config_override(STORE_TTS_OUTPUT_PIPELINE, pipeline)

    def persist_game_mode(
        self,
        *,
        game_mode: str,
        hotkey_3d_combo: str | None = None,
    ) -> None:
        if game_mode not in GAME_MODES:
            raise ValueError(f"invalid game_mode: {game_mode!r}")
        self._plugin._persist.persist_config_override(STORE_GAME_MODE, game_mode)
        if hotkey_3d_combo is not None:
            self._plugin._persist.persist_config_override(
                STORE_HOTKEY_3D_COMBO, hotkey_3d_combo
            )

    def persist_smart_reading(
        self,
        *,
        debounce_seconds: float | None = None,
        resend_interval_seconds: float | None = None,
        llm_timeout_seconds: float | None = None,
        edge_tts_first_chunk_timeout_seconds: float | None = None,
    ) -> None:
        if debounce_seconds is not None:
            self._plugin._persist.persist_config_override(
                STORE_READING_DEBOUNCE_SECONDS, max(0.0, float(debounce_seconds))
            )
        if resend_interval_seconds is not None:
            self._plugin._persist.persist_config_override(
                STORE_READING_RESEND_INTERVAL_SECONDS,
                max(0.0, float(resend_interval_seconds)),
            )
        if llm_timeout_seconds is not None:
            self._plugin._persist.persist_config_override(
                STORE_READING_LLM_TIMEOUT_SECONDS, max(0.0, float(llm_timeout_seconds))
            )
        if edge_tts_first_chunk_timeout_seconds is not None:
            self._plugin._persist.persist_config_override(
                STORE_READING_EDGE_TTS_FIRST_CHUNK_TIMEOUT_SECONDS,
                max(0.0, float(edge_tts_first_chunk_timeout_seconds)),
            )

    def persist_narrator_respond_interval(
        self,
        *,
        min_interval_seconds: float,
    ) -> None:
        self._plugin._persist.persist_config_override(
            STORE_NARRATOR_RESPOND_MIN_INTERVAL_SECONDS,
            max(0.0, float(min_interval_seconds)),
        )

    def persist_narrator_dwell(
        self,
        *,
        dwell_min_seconds: float,
    ) -> None:
        """R7 (ТЗ 27.11.2026): «Озвучивать после N секунд стабильного текста».

        Границы 1..120 сек; невалидное значение не проходит валидацию на
        уровне entry, здесь дополнительный кламп для защиты хранилища.
        """
        self._plugin._persist.persist_config_override(
            STORE_NARRATOR_DWELL_MIN_SECONDS,
            min(120.0, max(1.0, float(dwell_min_seconds))),
        )

    def persist_narrator_attention_gate(self, *, enabled: bool) -> None:
        """ТЗ 28.11.2026: переключатель алгоритма сопровождения.

        True — трёхслойное вероятностное внимание (DEEP/GLANCE/IGNORE с
        усталостью), False — периодический режим (ответ раз в N секунд).
        """
        self._plugin._persist.persist_config_override(
            STORE_NARRATOR_ATTENTION_GATE_ENABLED,
            bool(enabled),
        )

    def persist_llm_routing(
        self,
        *,
        slot1_provider: str | None = None,
        slot1_model: str | None = None,
        slot1_api_key_env: str | None = None,
        slot2_provider: str | None = None,
        slot2_model: str | None = None,
        slot2_api_key_env: str | None = None,
        auto_fallback_on_429: bool | None = None,
    ) -> None:
        if slot1_provider is not None:
            self._plugin._persist.persist_config_override(
                STORE_LLM_SLOT1_PROVIDER, slot1_provider.strip()
            )
        if slot1_model is not None:
            self._plugin._persist.persist_config_override(
                STORE_LLM_SLOT1_MODEL, slot1_model.strip()
            )
        if slot1_api_key_env is not None:
            self._plugin._persist.persist_config_override(
                STORE_LLM_SLOT1_API_KEY_ENV, slot1_api_key_env.strip()
            )
        if slot2_provider is not None:
            self._plugin._persist.persist_config_override(
                STORE_LLM_SLOT2_PROVIDER, slot2_provider.strip()
            )
        if slot2_model is not None:
            self._plugin._persist.persist_config_override(
                STORE_LLM_SLOT2_MODEL, slot2_model.strip()
            )
        if slot2_api_key_env is not None:
            self._plugin._persist.persist_config_override(
                STORE_LLM_SLOT2_API_KEY_ENV, slot2_api_key_env.strip()
            )
        if auto_fallback_on_429 is not None:
            self._plugin._persist.persist_config_override(
                STORE_LLM_AUTO_FALLBACK_ON_429, bool(auto_fallback_on_429)
            )

    def persist_pure_menu_gate(
        self,
        *,
        enabled: bool | None = None,
        stopwords_ru: list[str] | None = None,
        stopwords_en: list[str] | None = None,
        max_lines: int | None = None,
        min_match_ratio: float | None = None,
    ) -> None:
        if enabled is not None:
            self._plugin._persist.persist_config_override(
                STORE_PURE_MENU_GATE_ENABLED, bool(enabled)
            )
        if stopwords_ru is not None:
            cleaned = [
                str(item).strip().lower() for item in stopwords_ru if str(item or "").strip()
            ]
            self._plugin._persist.persist_config_override(
                STORE_PURE_MENU_GATE_STOPWORDS_RU, cleaned
            )
        if stopwords_en is not None:
            cleaned = [
                str(item).strip().lower() for item in stopwords_en if str(item or "").strip()
            ]
            self._plugin._persist.persist_config_override(
                STORE_PURE_MENU_GATE_STOPWORDS_EN, cleaned
            )
        if max_lines is not None:
            self._plugin._persist.persist_config_override(
                STORE_PURE_MENU_GATE_MAX_LINES, max(1, min(50, int(max_lines)))
            )
        if min_match_ratio is not None:
            self._plugin._persist.persist_config_override(
                STORE_PURE_MENU_GATE_MIN_MATCH_RATIO,
                max(0.0, min(1.0, float(min_match_ratio))),
            )

    def persist_runtime_state(self, payload: dict[str, Any]) -> None:
        def _payload_int(key: str) -> int:
            try:
                return int(payload.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        dedupe_window = payload.get("dedupe_window")
        last_error = payload.get("last_error")
        self._plugin._persist.persist_runtime(
            session_id=str(payload.get("active_session_id") or ""),
            events_byte_offset=_payload_int("events_byte_offset"),
            events_file_size=_payload_int("events_file_size"),
            last_seq=_payload_int("last_seq"),
            dedupe_window=list(dedupe_window) if isinstance(dedupe_window, list) else [],
            last_error=dict(last_error) if isinstance(last_error, dict) else {},
        )
