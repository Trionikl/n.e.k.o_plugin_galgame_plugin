from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from .constants import (
    DEFAULT_OCR_CAPTURE_BOTTOM_INSET_RATIO,
    DEFAULT_OCR_CAPTURE_LEFT_INSET_RATIO,
    DEFAULT_OCR_CAPTURE_RIGHT_INSET_RATIO,
    DEFAULT_OCR_CAPTURE_TOP_RATIO,
    DEFAULT_VISION_CLASSIFIER_MODEL_DIR,
    GAME_MODE_NOVEL,
    MODE_NARRATOR,
    OCR_TRIGGER_MODE_INTERVAL,
    PURE_MENU_GATE_DEFAULT_ENABLED,
    PURE_MENU_GATE_DEFAULT_STOPWORDS_EN,
    PURE_MENU_GATE_DEFAULT_STOPWORDS_RU,
    PURE_MENU_GATE_MAX_LINES,
    PURE_MENU_GATE_MIN_MATCH_RATIO,
    READER_MODE_AUTO,
    TTS_PIPELINE_AGENT,
)


class _ConfigFieldProxy:
    def __init__(self, group_name: str, field_name: str) -> None:
        self._group_name = group_name
        self._field_name = field_name

    def __get__(self, instance: Any, owner: type[Any] | None = None) -> Any:
        if instance is None:
            return self
        return getattr(getattr(instance, self._group_name), self._field_name)

    def __set__(self, instance: Any, value: Any) -> None:
        setattr(getattr(instance, self._group_name), self._field_name, value)


@dataclass(slots=True)
class GalgameBridgeConfig:
    bridge_root: Path = Path()
    active_poll_interval_seconds: float = 1.0
    idle_poll_interval_seconds: float = 3.0
    stale_after_seconds: float = 15.0
    default_mode: str = MODE_NARRATOR
    push_notifications: bool = True
    scene_change_cooldown_seconds: float = 15.0
    scene_summary_repeat_guard_enabled: bool = True
    scene_push_half_threshold: int = 4
    scene_push_time_fallback_seconds: float = 120.0
    scene_merge_total_threshold: int = 12
    auto_open_ui: bool = False
    tts_output_pipeline: str = TTS_PIPELINE_AGENT
    # Пауза фонового (PrintWindow) захвата после неинформативного кадра
    # (low_information_frame/blank_frame), сек. 0 — без паузы (каждый тик
    # пробует кадр заново, дёшево, но шумнее); >0 — пауза с экспоненциальным
    # повтором: 1.0 → 2.0 → 4.0 → 8.0 → 10.0 (потолок).
    background_capture_pause_seconds: float = 1.0
    # Разрешить молчаливый рерут пиксельных бэкендов (dxcam/mss/pyautogui)
    # в PrintWindow, когда окно игры ушло из фокуса. False (по умолчанию):
    # для выбранного dxcam потеря фокуса — тихая пауза захвата без подмены
    # источника (PrintWindow на DirectX-рендере часто даёт чёрные кадры).
    # True: прежнее поведение — PrintWindow читает фоновое окно через DC.
    # Smart-режим и явный выбор printwindow не зависят от этого флага.
    capture_printwindow_background_fallback: bool = False


@dataclass(slots=True)
class GalgameHistoryConfig:
    history_events_limit: int = 500
    history_lines_limit: int = 200
    history_choices_limit: int = 50
    dedupe_window_limit: int = 64
    warmup_replay_bytes_limit: int = 65536
    warmup_replay_events_limit: int = 50


@dataclass(slots=True)
class GalgameLLMConfig:
    llm_call_timeout_seconds: float = 15.0
    llm_max_in_flight: int = 2
    llm_request_cache_ttl_seconds: float = 2.0
    llm_explain_cache_ttl_seconds: float = 8.0
    llm_scene_summary_cache_ttl_seconds: float = 10.0
    llm_choice_cache_ttl_seconds: float = 4.0
    llm_near_match_cache_enabled: bool = False
    llm_near_match_cache_ttl_seconds: float = 15.0
    llm_target_entry_ref: str = ""
    llm_vision_enabled: bool = False
    llm_vision_max_image_px: int = 768
    llm_max_tokens_agent_reply: int = 900
    llm_max_tokens_default: int = 1200
    context_max_tokens: int = 6000
    context_metrics_enabled: bool = False
    context_counting_mode: str = "token"
    context_semantic_compression: bool = False
    context_explain_min_lines: int = 4
    context_explain_max_lines: int = 16
    context_window_target_tokens: int = 800
    context_scene_summary_mode: str = "rolling"
    context_cumulative_llm_trigger_lines: int = 30
    context_line_importance_enabled: bool = False
    context_persist_enabled: bool = False
    context_persist_max_age_seconds: float = 3600.0
    context_persist_require_game_id: bool = True
    llm_repeat_detection_enabled: bool = False
    llm_repeat_similarity_threshold: float = 0.85
    # ТЗ 28.11.2026: эвфемизация эротического текста перед сторонними
    # LLM-шлюзами (lanlan.tech и др.), отсекающими NSFW HTTP 400/403.
    # True по умолчанию: санитайзер дешёвый (один lowercase-скан) и не
    # меняет сюжетный контент, только формулировки.
    llm_sanitize_nsfw_enabled: bool = True


@dataclass(slots=True)
class GalgameReaderConfig:
    reader_mode: str = READER_MODE_AUTO


@dataclass(slots=True)
class GalgameNarratorConfig:
    narrator_enabled: bool = True
    narrator_max_lines_per_push: int = 3
    narrator_max_chars: int = 240
    narrator_drop_after_seconds: float = 12.0
    narrator_dedupe_window: int = 128
    narrator_include_speaker: bool = True
    narrator_direct_audio_enabled: bool = False
    narrator_tts_model: str = "gemini-2.5-flash-preview-tts"
    narrator_tts_voice: str = "Leda"
    narrator_tts_api_key_env: str = "GOOGLE_API_KEY"
    # Прямой TTS через ядро N.E.K.O (pipeline == "direct"):
    # POST /api/game/{tts_game_type}/speak на main-сервере. Порт по умолчанию
    # None — тогда берётся env NEKO_MAIN_SERVER_PORT (деф. 48911).
    narrator_tts_api_port: int | None = None
    narrator_tts_game_type: str = "galgame"
    narrator_tts_lanlan_name: str = ""
    narrator_tts_mirror_text: bool = True
    narrator_tts_interrupt: bool = True
    narrator_tts_timeout_seconds: float = 8.0
    # Минимальный интервал между ответами агента на реплики игры (сек).
    # 0 — агент отвечает на каждую реплику (прежнее поведение).
    narrator_respond_min_interval_seconds: float = 0.0
    # Слой 1 (физика времени чтения): ответ на реплику готовится только
    # если она прожила на экране >= dwell_min_seconds после стабилизации.
    # Замена стабильной строки быстрее skip_gap_seconds = режим перемотки
    # (Skip/Ctrl) — компаньон молчит, LLM не вызывается. Дефолты кода —
    # OFF (детерминизм тестов/легких окружений); прод-включение задаёт
    # секция [narrator] в plugin.toml (dwell_min_seconds/attention_gate_enabled).
    narrator_dwell_min_seconds: float = 0.0
    narrator_skip_gap_seconds: float = 2.0
    # Слой 2 (вероятностное внимание): взвешенный бросок DEEP/GLANCE/
    # IGNORE до обращения к LLM; между «внимательными» ответами держится
    # пауза усталости в несколько реплик (streak_fatigue).
    narrator_attention_gate_enabled: bool = False
    # Изоляция рассказчика (ТЗ): в режиме narrator push scene_delta агенту
    # полностью блокируется — рассказчик выполняет только прямой TTS-дубляж.
    narrator_scene_delta_enabled: bool = False


@dataclass(slots=True)
class GalgameMemoryReaderConfig:
    memory_reader_enabled: bool = False
    memory_reader_textractor_path: str = ""
    memory_reader_textractor_proxy: str = ""
    memory_reader_install_release_api_url: str = ""
    memory_reader_install_target_dir: str = ""
    memory_reader_install_timeout_seconds: float = 600.0
    memory_reader_auto_detect: bool = True
    memory_reader_hook_codes: list[str] = field(default_factory=list)
    memory_reader_engine_hook_codes: dict[str, list[str]] = field(default_factory=dict)
    memory_reader_poll_interval_seconds: float = 1.0


@dataclass(slots=True)
class GalgameOcrReaderConfig:
    ocr_reader_enabled: bool = False
    ocr_reader_enabled_explicit: bool = False
    ocr_reader_backend_selection: str = "auto"
    ocr_reader_backend_selection_explicit: bool = False
    ocr_reader_capture_backend: str = "dxcam"
    ocr_reader_capture_backend_explicit: bool = False
    # Строгий режим DXcam: при ocr_reader_capture_backend="dxcam" цепочка
    # захвата содержит ТОЛЬКО dxcam — никакого фолбэка на mss/pyautogui.
    # Сбой или потеря фокуса = тихая пауза/ошибка захвата, возобновление —
    # на том же dxcam (с чистым рестартом камеры после минимизации).
    # True по умолчанию: эксплуатационное требование «захват строго через
    # DXCam, никакого MSS».
    ocr_reader_strict_dxcam: bool = True
    # Processor backend DXcam: "auto" (cv2, если opencv доступен в среде,
    # иначе numpy), "cv2" (дефолт библиотеки; требует opencv-python) или
    # "numpy" (Cython-кернели внутри пакета dxcam, cv2 не нужен — работает
    # в средах без opencv, например браузерная N.E.K.O на uv-venv).
    ocr_reader_dxcam_processor_backend: str = "auto"
    ocr_reader_install_manifest_url: str = ""
    ocr_reader_install_target_dir: str = ""
    ocr_reader_install_timeout_seconds: float = 300.0
    ocr_reader_poll_interval_seconds: float = 0.5
    ocr_reader_background_poll_interval_seconds: float = 2.5
    ocr_reader_trigger_mode: str = OCR_TRIGGER_MODE_INTERVAL
    ocr_reader_fast_loop_enabled: bool = True
    ocr_reader_no_text_takeover_after_seconds: float = 30.0
    ocr_reader_background_scene_change_distance: int = 28
    ocr_reader_languages: str = "chi_sim+jpn+eng"
    # Язык системного Windows Media OCR (winocr): "auto" | "ru" | "en".
    ocr_reader_winocr_lang: str = "auto"
    ocr_reader_left_inset_ratio: float = DEFAULT_OCR_CAPTURE_LEFT_INSET_RATIO
    ocr_reader_right_inset_ratio: float = DEFAULT_OCR_CAPTURE_RIGHT_INSET_RATIO
    ocr_reader_top_ratio: float = DEFAULT_OCR_CAPTURE_TOP_RATIO
    ocr_reader_bottom_inset_ratio: float = DEFAULT_OCR_CAPTURE_BOTTOM_INSET_RATIO
    ocr_reader_screen_awareness_full_frame_ocr: bool = False
    ocr_reader_screen_awareness_multi_region_ocr: bool = False
    ocr_reader_screen_awareness_visual_rules: bool = False
    ocr_reader_screen_awareness_latency_mode: str = "balanced"
    ocr_reader_screen_awareness_min_interval_seconds: float = 2.0
    ocr_reader_screen_awareness_sample_collection_enabled: bool = False
    ocr_reader_screen_awareness_sample_dir: str = ""
    ocr_reader_screen_awareness_model_enabled: bool = False
    ocr_reader_screen_awareness_model_path: str = ""
    ocr_reader_screen_awareness_model_min_confidence: float = 0.55
    ocr_reader_screen_templates: list[dict[str, Any]] = field(default_factory=list)
    ocr_reader_screen_type_transition_emit: bool = True
    ocr_reader_known_screen_timeout_seconds: float = 5.0
    ocr_reader_max_unobserved_advances_before_hold: int = 3
    ocr_reader_unobserved_advance_hold_duration_seconds: float = 0.0
    # Кэш последнего кадра OCR на случай, если захват вернул пусто.
    ocr_reader_frame_cache_enabled: bool = True
    # Полноэкранный захват (Dynamic Region): OCR-профиль обнуляется, детектор
    # сканирует весь кадр, а не только нижнюю область диалога — для 3D-игр
    # (Guild Wars 2 и т.п.) с парящими облачками реплик в любой части экрана.
    ocr_reader_full_frame_enabled: bool = False
    # Zero-Click калибровка: при смене/выборе окна или изменении его
    # геометрии автоматически рассчитать профиль области диалога
    # (нижние 25–28% высоты, центральные 90% ширины). Пользовательские
    # сохранённые профили (match_source != config_default) не перезаписываются.
    ocr_reader_zero_click_calibration_enabled: bool = True
    ocr_reader_zero_click_top_ratio: float = 0.73
    ocr_reader_zero_click_inset_ratio: float = 0.05
    ocr_reader_zero_click_bottom_inset_ratio: float = 0.02


@dataclass(slots=True)
class GalgameGameModeConfig:
    # Режим игры: "novel" (классический OCR-режим визуальных новелл) или
    # "hotkey_3d" (захват полного экрана по глобальному хоткею, скриншот
    # передаётся в SmartReadingPipeline).
    mode: str = GAME_MODE_NOVEL
    # Глобальный хоткей для режима hotkey_3d (формат: "ctrl+shift+s").
    hotkey_3d_combo: str = "ctrl+shift+s"


@dataclass(slots=True)
class GalgameSmartReadingConfig:
    # Дебаунс SmartReadingPipeline, сек. 0 — дебаунс отключён.
    # 0.4 (ТЗ): окно 350–450 мс, чтобы допечаталась «пишущая машинка»
    # или зафиксировалось облачко реплики, до передачи строки в пайплайн.
    reading_debounce_seconds: float = 0.4
    # Максимальный интервал повторной отправки стабильного текста, сек.
    # 0 — повторная отправка отключена.
    reading_resend_interval_seconds: float = 10.0
    # Таймаут ожидания ответа от LLM, сек. 0 — без таймаута.
    reading_llm_timeout_seconds: float = 30.0
    # Максимальное время ожидания первого audio-chunk от Edge-TTS, сек.
    # При превышении текст передаётся как fallback.
    reading_edge_tts_first_chunk_timeout_seconds: float = 8.0


@dataclass(slots=True)
class GalgameLLMRoutingConfig:
    # Слот 1: основная модель (например, Gemini 3.5 Flash Lite).
    llm_slot1_provider: str = "gemini"
    llm_slot1_model: str = "gemini-3.5-flash-lite"
    llm_slot1_api_key_env: str = "GOOGLE_API_KEY"
    # Слот 2: резервная модель (например, Gemini 3.1 Flash Lite).
    # При 429/timeout на слоте 1 автоматически подставляется.
    llm_slot2_provider: str = "gemini"
    llm_slot2_model: str = "gemini-3.1-flash-lite"
    llm_slot2_api_key_env: str = "GOOGLE_API_KEY"
    # Авто-фоллбек на слот 2 при 429 (Rate Limit) или timeout на слоте 1.
    llm_auto_fallback_on_429: bool = True


@dataclass(slots=True)
class GalgamePureMenuGateConfig:
    # Включить фильтр «чистого меню»: блокировка OCR-текстов, похожих
    # на системные меню (Save/Load/Options/Quit и т.д.).
    pure_menu_gate_enabled: bool = PURE_MENU_GATE_DEFAULT_ENABLED
    # Чёрный список стоп-слов (RU/EN). Текст считается «меню», если
    # доля совпадающих стоп-слов >= min_match_ratio.
    pure_menu_gate_stopwords_ru: list[str] = field(
        default_factory=lambda: list(PURE_MENU_GATE_DEFAULT_STOPWORDS_RU)
    )
    pure_menu_gate_stopwords_en: list[str] = field(
        default_factory=lambda: list(PURE_MENU_GATE_DEFAULT_STOPWORDS_EN)
    )
    # Максимальное количество строк в тексте, при котором срабатывает
    # фильтр (больше — это уже не «чистое меню»).
    pure_menu_gate_max_lines: int = PURE_MENU_GATE_MAX_LINES
    # Минимальная доля совпадающих стоп-слов (0.0–1.0).
    pure_menu_gate_min_match_ratio: float = PURE_MENU_GATE_MIN_MATCH_RATIO


@dataclass(slots=True)
class GalgameVisionConfig:
    vision_classifier_enabled: bool = False
    vision_classifier_model_dir: str = DEFAULT_VISION_CLASSIFIER_MODEL_DIR
    vision_classifier_model_name: str = "v1_galgame"
    vision_classifier_threshold: float = 0.75
    vision_classifier_tick_interval: int = 1
    vision_classifier_inference_timeout_ms: float = 200.0
    vision_classifier_input_size: list[int] = field(default_factory=lambda: [224, 224])
    vision_classifier_input_size_low: list[int] = field(default_factory=lambda: [160, 160])


@dataclass(slots=True)
class GalgameRapidOcrConfig:
    rapidocr_enabled: bool = False
    rapidocr_enabled_explicit: bool = False
    rapidocr_install_target_dir: str = ""
    rapidocr_engine_type: str = "onnxruntime"
    rapidocr_lang_type: str = "ch"
    rapidocr_model_type: str = "mobile"
    rapidocr_ocr_version: str = "PP-OCRv4"
    rapidocr_auto_detect_lang: bool = True
    rapidocr_auto_detect_last_lang: str = ""
    rapidocr_use_cls: bool = False


@dataclass(slots=True, init=False)
class GalgameConfig:
    bridge: GalgameBridgeConfig
    history: GalgameHistoryConfig
    llm: GalgameLLMConfig
    reader: GalgameReaderConfig
    narrator: GalgameNarratorConfig
    memory_reader: GalgameMemoryReaderConfig
    ocr_reader: GalgameOcrReaderConfig
    vision: GalgameVisionConfig
    rapidocr: GalgameRapidOcrConfig
    game_mode: GalgameGameModeConfig
    smart_reading: GalgameSmartReadingConfig
    llm_routing: GalgameLLMRoutingConfig
    pure_menu_gate: GalgamePureMenuGateConfig

    _FIELD_MAP: ClassVar[dict[str, tuple[str, str]]] = {
        "bridge_root": ("bridge", "bridge_root"),
        "active_poll_interval_seconds": ("bridge", "active_poll_interval_seconds"),
        "idle_poll_interval_seconds": ("bridge", "idle_poll_interval_seconds"),
        "stale_after_seconds": ("bridge", "stale_after_seconds"),
        "default_mode": ("bridge", "default_mode"),
        "push_notifications": ("bridge", "push_notifications"),
        "scene_change_cooldown_seconds": ("bridge", "scene_change_cooldown_seconds"),
        "scene_summary_repeat_guard_enabled": ("bridge", "scene_summary_repeat_guard_enabled"),
        "scene_push_half_threshold": ("bridge", "scene_push_half_threshold"),
        "scene_push_time_fallback_seconds": ("bridge", "scene_push_time_fallback_seconds"),
        "scene_merge_total_threshold": ("bridge", "scene_merge_total_threshold"),
        "auto_open_ui": ("bridge", "auto_open_ui"),
        "tts_output_pipeline": ("bridge", "tts_output_pipeline"),
        "background_capture_pause_seconds": ("bridge", "background_capture_pause_seconds"),
        "history_events_limit": ("history", "history_events_limit"),
        "history_lines_limit": ("history", "history_lines_limit"),
        "history_choices_limit": ("history", "history_choices_limit"),
        "dedupe_window_limit": ("history", "dedupe_window_limit"),
        "warmup_replay_bytes_limit": ("history", "warmup_replay_bytes_limit"),
        "warmup_replay_events_limit": ("history", "warmup_replay_events_limit"),
        "llm_call_timeout_seconds": ("llm", "llm_call_timeout_seconds"),
        "llm_max_in_flight": ("llm", "llm_max_in_flight"),
        "llm_request_cache_ttl_seconds": ("llm", "llm_request_cache_ttl_seconds"),
        "llm_explain_cache_ttl_seconds": ("llm", "llm_explain_cache_ttl_seconds"),
        "llm_scene_summary_cache_ttl_seconds": ("llm", "llm_scene_summary_cache_ttl_seconds"),
        "llm_choice_cache_ttl_seconds": ("llm", "llm_choice_cache_ttl_seconds"),
        "llm_near_match_cache_enabled": ("llm", "llm_near_match_cache_enabled"),
        "llm_near_match_cache_ttl_seconds": ("llm", "llm_near_match_cache_ttl_seconds"),
        "llm_target_entry_ref": ("llm", "llm_target_entry_ref"),
        "llm_vision_enabled": ("llm", "llm_vision_enabled"),
        "llm_vision_max_image_px": ("llm", "llm_vision_max_image_px"),
        "llm_max_tokens_agent_reply": ("llm", "llm_max_tokens_agent_reply"),
        "llm_max_tokens_default": ("llm", "llm_max_tokens_default"),
        "context_max_tokens": ("llm", "context_max_tokens"),
        "context_metrics_enabled": ("llm", "context_metrics_enabled"),
        "context_counting_mode": ("llm", "context_counting_mode"),
        "context_semantic_compression": ("llm", "context_semantic_compression"),
        "context_explain_min_lines": ("llm", "context_explain_min_lines"),
        "context_explain_max_lines": ("llm", "context_explain_max_lines"),
        "context_window_target_tokens": ("llm", "context_window_target_tokens"),
        "context_scene_summary_mode": ("llm", "context_scene_summary_mode"),
        "context_cumulative_llm_trigger_lines": ("llm", "context_cumulative_llm_trigger_lines"),
        "context_line_importance_enabled": ("llm", "context_line_importance_enabled"),
        "context_persist_enabled": ("llm", "context_persist_enabled"),
        "context_persist_max_age_seconds": ("llm", "context_persist_max_age_seconds"),
        "context_persist_require_game_id": ("llm", "context_persist_require_game_id"),
        "llm_repeat_detection_enabled": ("llm", "llm_repeat_detection_enabled"),
        "llm_repeat_similarity_threshold": ("llm", "llm_repeat_similarity_threshold"),
        "reader_mode": ("reader", "reader_mode"),
        "narrator_enabled": ("narrator", "narrator_enabled"),
        "narrator_max_lines_per_push": ("narrator", "narrator_max_lines_per_push"),
        "narrator_max_chars": ("narrator", "narrator_max_chars"),
        "narrator_drop_after_seconds": ("narrator", "narrator_drop_after_seconds"),
        "narrator_dedupe_window": ("narrator", "narrator_dedupe_window"),
        "narrator_include_speaker": ("narrator", "narrator_include_speaker"),
        "narrator_direct_audio_enabled": ("narrator", "narrator_direct_audio_enabled"),
        "narrator_tts_model": ("narrator", "narrator_tts_model"),
        "narrator_tts_voice": ("narrator", "narrator_tts_voice"),
        "narrator_tts_api_key_env": ("narrator", "narrator_tts_api_key_env"),
        "narrator_tts_api_port": ("narrator", "narrator_tts_api_port"),
        "narrator_tts_game_type": ("narrator", "narrator_tts_game_type"),
        "narrator_tts_lanlan_name": ("narrator", "narrator_tts_lanlan_name"),
        "narrator_tts_mirror_text": ("narrator", "narrator_tts_mirror_text"),
        "narrator_tts_interrupt": ("narrator", "narrator_tts_interrupt"),
        "narrator_tts_timeout_seconds": ("narrator", "narrator_tts_timeout_seconds"),
        "narrator_respond_min_interval_seconds": (
            "narrator",
            "narrator_respond_min_interval_seconds",
        ),
        "narrator_dwell_min_seconds": (
            "narrator",
            "narrator_dwell_min_seconds",
        ),
        "narrator_skip_gap_seconds": (
            "narrator",
            "narrator_skip_gap_seconds",
        ),
        "narrator_attention_gate_enabled": (
            "narrator",
            "narrator_attention_gate_enabled",
        ),
        "narrator_scene_delta_enabled": (
            "narrator",
            "narrator_scene_delta_enabled",
        ),
        "memory_reader_enabled": ("memory_reader", "memory_reader_enabled"),
        "memory_reader_textractor_path": ("memory_reader", "memory_reader_textractor_path"),
        "memory_reader_textractor_proxy": ("memory_reader", "memory_reader_textractor_proxy"),
        "memory_reader_install_release_api_url": ("memory_reader", "memory_reader_install_release_api_url"),
        "memory_reader_install_target_dir": ("memory_reader", "memory_reader_install_target_dir"),
        "memory_reader_install_timeout_seconds": ("memory_reader", "memory_reader_install_timeout_seconds"),
        "memory_reader_auto_detect": ("memory_reader", "memory_reader_auto_detect"),
        "memory_reader_hook_codes": ("memory_reader", "memory_reader_hook_codes"),
        "memory_reader_engine_hook_codes": ("memory_reader", "memory_reader_engine_hook_codes"),
        "memory_reader_poll_interval_seconds": ("memory_reader", "memory_reader_poll_interval_seconds"),
        "ocr_reader_enabled": ("ocr_reader", "ocr_reader_enabled"),
        "ocr_reader_enabled_explicit": ("ocr_reader", "ocr_reader_enabled_explicit"),
        "ocr_reader_backend_selection": ("ocr_reader", "ocr_reader_backend_selection"),
        "ocr_reader_backend_selection_explicit": ("ocr_reader", "ocr_reader_backend_selection_explicit"),
        "ocr_reader_capture_backend": ("ocr_reader", "ocr_reader_capture_backend"),
        "ocr_reader_capture_backend_explicit": ("ocr_reader", "ocr_reader_capture_backend_explicit"),
        "ocr_reader_strict_dxcam": ("ocr_reader", "ocr_reader_strict_dxcam"),
        "ocr_reader_dxcam_processor_backend": (
            "ocr_reader",
            "ocr_reader_dxcam_processor_backend",
        ),
        "capture_printwindow_background_fallback": (
            "bridge",
            "capture_printwindow_background_fallback",
        ),
        "ocr_reader_zero_click_calibration_enabled": (
            "ocr_reader",
            "ocr_reader_zero_click_calibration_enabled",
        ),
        "ocr_reader_zero_click_top_ratio": ("ocr_reader", "ocr_reader_zero_click_top_ratio"),
        "ocr_reader_zero_click_inset_ratio": ("ocr_reader", "ocr_reader_zero_click_inset_ratio"),
        "ocr_reader_zero_click_bottom_inset_ratio": (
            "ocr_reader",
            "ocr_reader_zero_click_bottom_inset_ratio",
        ),
        "ocr_reader_install_manifest_url": ("ocr_reader", "ocr_reader_install_manifest_url"),
        "ocr_reader_install_target_dir": ("ocr_reader", "ocr_reader_install_target_dir"),
        "ocr_reader_install_timeout_seconds": ("ocr_reader", "ocr_reader_install_timeout_seconds"),
        "ocr_reader_poll_interval_seconds": ("ocr_reader", "ocr_reader_poll_interval_seconds"),
        "ocr_reader_background_poll_interval_seconds": (
            "ocr_reader",
            "ocr_reader_background_poll_interval_seconds",
        ),
        "ocr_reader_trigger_mode": ("ocr_reader", "ocr_reader_trigger_mode"),
        "ocr_reader_fast_loop_enabled": ("ocr_reader", "ocr_reader_fast_loop_enabled"),
        "ocr_reader_no_text_takeover_after_seconds": ("ocr_reader", "ocr_reader_no_text_takeover_after_seconds"),
        "ocr_reader_background_scene_change_distance": ("ocr_reader", "ocr_reader_background_scene_change_distance"),
        "ocr_reader_languages": ("ocr_reader", "ocr_reader_languages"),
        "ocr_reader_winocr_lang": ("ocr_reader", "ocr_reader_winocr_lang"),
        "ocr_reader_left_inset_ratio": ("ocr_reader", "ocr_reader_left_inset_ratio"),
        "ocr_reader_right_inset_ratio": ("ocr_reader", "ocr_reader_right_inset_ratio"),
        "ocr_reader_top_ratio": ("ocr_reader", "ocr_reader_top_ratio"),
        "ocr_reader_bottom_inset_ratio": ("ocr_reader", "ocr_reader_bottom_inset_ratio"),
        "ocr_reader_screen_awareness_full_frame_ocr": ("ocr_reader", "ocr_reader_screen_awareness_full_frame_ocr"),
        "ocr_reader_screen_awareness_multi_region_ocr": ("ocr_reader", "ocr_reader_screen_awareness_multi_region_ocr"),
        "ocr_reader_screen_awareness_visual_rules": ("ocr_reader", "ocr_reader_screen_awareness_visual_rules"),
        "ocr_reader_screen_awareness_latency_mode": ("ocr_reader", "ocr_reader_screen_awareness_latency_mode"),
        "ocr_reader_screen_awareness_min_interval_seconds": ("ocr_reader", "ocr_reader_screen_awareness_min_interval_seconds"),
        "ocr_reader_screen_awareness_sample_collection_enabled": ("ocr_reader", "ocr_reader_screen_awareness_sample_collection_enabled"),
        "ocr_reader_screen_awareness_sample_dir": ("ocr_reader", "ocr_reader_screen_awareness_sample_dir"),
        "ocr_reader_screen_awareness_model_enabled": ("ocr_reader", "ocr_reader_screen_awareness_model_enabled"),
        "ocr_reader_screen_awareness_model_path": ("ocr_reader", "ocr_reader_screen_awareness_model_path"),
        "ocr_reader_screen_awareness_model_min_confidence": ("ocr_reader", "ocr_reader_screen_awareness_model_min_confidence"),
        "ocr_reader_screen_templates": ("ocr_reader", "ocr_reader_screen_templates"),
        "ocr_reader_screen_type_transition_emit": ("ocr_reader", "ocr_reader_screen_type_transition_emit"),
        "ocr_reader_known_screen_timeout_seconds": ("ocr_reader", "ocr_reader_known_screen_timeout_seconds"),
        "ocr_reader_max_unobserved_advances_before_hold": ("ocr_reader", "ocr_reader_max_unobserved_advances_before_hold"),
        "ocr_reader_unobserved_advance_hold_duration_seconds": ("ocr_reader", "ocr_reader_unobserved_advance_hold_duration_seconds"),
        "ocr_reader_frame_cache_enabled": ("ocr_reader", "ocr_reader_frame_cache_enabled"),
        "ocr_reader_full_frame_enabled": ("ocr_reader", "ocr_reader_full_frame_enabled"),
        "vision_classifier_enabled": ("vision", "vision_classifier_enabled"),
        "vision_classifier_model_dir": ("vision", "vision_classifier_model_dir"),
        "vision_classifier_model_name": ("vision", "vision_classifier_model_name"),
        "vision_classifier_threshold": ("vision", "vision_classifier_threshold"),
        "vision_classifier_tick_interval": ("vision", "vision_classifier_tick_interval"),
        "vision_classifier_inference_timeout_ms": ("vision", "vision_classifier_inference_timeout_ms"),
        "vision_classifier_input_size": ("vision", "vision_classifier_input_size"),
        "vision_classifier_input_size_low": ("vision", "vision_classifier_input_size_low"),
        "rapidocr_enabled": ("rapidocr", "rapidocr_enabled"),
        "rapidocr_enabled_explicit": ("rapidocr", "rapidocr_enabled_explicit"),
        "rapidocr_install_target_dir": ("rapidocr", "rapidocr_install_target_dir"),
        "rapidocr_engine_type": ("rapidocr", "rapidocr_engine_type"),
        "rapidocr_lang_type": ("rapidocr", "rapidocr_lang_type"),
        "rapidocr_model_type": ("rapidocr", "rapidocr_model_type"),
        "rapidocr_ocr_version": ("rapidocr", "rapidocr_ocr_version"),
        "rapidocr_auto_detect_lang": ("rapidocr", "rapidocr_auto_detect_lang"),
        "rapidocr_auto_detect_last_lang": ("rapidocr", "rapidocr_auto_detect_last_lang"),
        "rapidocr_use_cls": ("rapidocr", "rapidocr_use_cls"),
        "hotkey_3d_combo": ("game_mode", "hotkey_3d_combo"),
        "reading_debounce_seconds": ("smart_reading", "reading_debounce_seconds"),
        "reading_resend_interval_seconds": ("smart_reading", "reading_resend_interval_seconds"),
        "reading_llm_timeout_seconds": ("smart_reading", "reading_llm_timeout_seconds"),
        "reading_edge_tts_first_chunk_timeout_seconds": (
            "smart_reading",
            "reading_edge_tts_first_chunk_timeout_seconds",
        ),
        "llm_slot1_provider": ("llm_routing", "llm_slot1_provider"),
        "llm_slot1_model": ("llm_routing", "llm_slot1_model"),
        "llm_slot1_api_key_env": ("llm_routing", "llm_slot1_api_key_env"),
        "llm_slot2_provider": ("llm_routing", "llm_slot2_provider"),
        "llm_slot2_model": ("llm_routing", "llm_slot2_model"),
        "llm_slot2_api_key_env": ("llm_routing", "llm_slot2_api_key_env"),
        "llm_auto_fallback_on_429": ("llm_routing", "llm_auto_fallback_on_429"),
        "pure_menu_gate_enabled": ("pure_menu_gate", "pure_menu_gate_enabled"),
        "pure_menu_gate_stopwords_ru": ("pure_menu_gate", "pure_menu_gate_stopwords_ru"),
        "pure_menu_gate_stopwords_en": ("pure_menu_gate", "pure_menu_gate_stopwords_en"),
        "pure_menu_gate_max_lines": ("pure_menu_gate", "pure_menu_gate_max_lines"),
        "pure_menu_gate_min_match_ratio": ("pure_menu_gate", "pure_menu_gate_min_match_ratio"),
    }

    def __init__(
        self,
        *,
        bridge: GalgameBridgeConfig | None = None,
        history: GalgameHistoryConfig | None = None,
        llm: GalgameLLMConfig | None = None,
        reader: GalgameReaderConfig | None = None,
        narrator: GalgameNarratorConfig | None = None,
        memory_reader: GalgameMemoryReaderConfig | None = None,
        ocr_reader: GalgameOcrReaderConfig | None = None,
        vision: GalgameVisionConfig | None = None,
        rapidocr: GalgameRapidOcrConfig | None = None,
        game_mode: GalgameGameModeConfig | None = None,
        smart_reading: GalgameSmartReadingConfig | None = None,
        llm_routing: GalgameLLMRoutingConfig | None = None,
        pure_menu_gate: GalgamePureMenuGateConfig | None = None,
        **legacy_fields: Any,
    ) -> None:
        self.bridge = bridge if bridge is not None else GalgameBridgeConfig()
        self.history = history if history is not None else GalgameHistoryConfig()
        self.llm = llm if llm is not None else GalgameLLMConfig()
        self.reader = reader if reader is not None else GalgameReaderConfig()
        self.narrator = narrator if narrator is not None else GalgameNarratorConfig()
        self.memory_reader = memory_reader if memory_reader is not None else GalgameMemoryReaderConfig()
        self.ocr_reader = ocr_reader if ocr_reader is not None else GalgameOcrReaderConfig()
        self.vision = vision if vision is not None else GalgameVisionConfig()
        self.rapidocr = rapidocr if rapidocr is not None else GalgameRapidOcrConfig()
        self.game_mode = game_mode if game_mode is not None else GalgameGameModeConfig()
        self.smart_reading = (
            smart_reading if smart_reading is not None else GalgameSmartReadingConfig()
        )
        self.llm_routing = (
            llm_routing if llm_routing is not None else GalgameLLMRoutingConfig()
        )
        self.pure_menu_gate = (
            pure_menu_gate
            if pure_menu_gate is not None
            else GalgamePureMenuGateConfig()
        )

        for field_name in self._FIELD_MAP:
            if field_name in legacy_fields:
                setattr(self, field_name, legacy_fields.pop(field_name))
        if legacy_fields:
            unexpected = ", ".join(sorted(legacy_fields))
            raise TypeError(f"unexpected GalgameConfig field(s): {unexpected}")


for _field_name, (_group_name, _field_group_attr) in GalgameConfig._FIELD_MAP.items():
    setattr(GalgameConfig, _field_name, _ConfigFieldProxy(_group_name, _field_group_attr))
del _field_name, _group_name, _field_group_attr
