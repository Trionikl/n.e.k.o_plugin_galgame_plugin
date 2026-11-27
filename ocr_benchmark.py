"""Бенчмарк OCR-движков плагина (ТЗ 27.11.2026, R1).

Синхронный замер скорости инференса WinOCR и RapidOCR (DirectML) на живых
кадрах текущего окна игры. Вызывается из entry ``galgame_ocr_benchmark``:
тот приостанавливает основной OCR-цикл (через ``_ocr_reader_tick_lock``),
снимает заданное число кадров активным бэкендом захвата (строго dxcam) и
прогоняет каждый кадр через доступные OCR-движки.

Только измерение: настройки не меняются; движки берутся уже
сконфигурированные из кэшей менеджера OCR (общий runtime RapidOCR и его
inference-lock соблюдаются). Каждый прогон кадра пишется в trace-лог с
префиксом [BENCH]. Возвращаемые структуры — MessagePack-безопасные
(только dict/list/str/int/float/bool/None).
"""
from __future__ import annotations

import time
from typing import Any

from .trace_log import trace
from .ocr_runtime_types import OcrCaptureProfile

_BENCH_DEFAULT_FRAMES = 30
_BENCH_MAX_FRAMES = 120
_BENCH_FRAME_INTERVAL_SECONDS = 0.15
_BENCH_TOTAL_DEADLINE_SECONDS = 150.0
_BENCH_MAX_CONSECUTIVE_CAPTURE_FAILURES = 5


def _stats_ms(samples: list[float]) -> dict[str, Any]:
    """MessagePack-безопасная статистика списка времён (мс)."""
    if not samples:
        return {"frames": 0, "avg_ms": None, "median_ms": None}
    ordered = sorted(samples)
    count = len(ordered)
    mid = count // 2
    if count % 2:
        median = float(ordered[mid])
    else:
        median = (float(ordered[mid - 1]) + float(ordered[mid])) / 2.0
    return {
        "frames": count,
        "avg_ms": round(sum(ordered) / count, 1),
        "median_ms": round(median, 1),
    }


def _dml_provider_state() -> tuple[bool, str]:
    """(DML доступен глобально, причина отсутствия).

    Проверяется системный onnxruntime; фактические провайдеры сессии
    RapidOCR дополнительно читаются из backend.execution_providers().
    """
    try:
        import onnxruntime

        providers = [str(p) for p in (onnxruntime.get_available_providers() or [])]
    except Exception as exc:
        return False, f"onnxruntime недоступен: {exc}"
    for provider in providers:
        if "dml" in provider.lower():
            return True, ""
    return False, (
        "DmlExecutionProvider недоступен (провайдеры onnxruntime: "
        + (", ".join(providers) if providers else "нет")
        + ")"
    )


def _run_engine_once(engine: Any, frame: Any) -> str:
    """Один вызов extract_text без обработки ошибок (для warmup/замера)."""
    return str(engine.extract_text(frame) or "")


def run_ocr_benchmark(
    *,
    reader_manager: Any,
    frames: int = _BENCH_DEFAULT_FRAMES,
    logger: Any | None = None,
) -> dict[str, Any]:
    """Живой бенчмарк обоих OCR-движков на кадрах текущего окна игры.

    Блокирующая функция: вызывать из потока-исполнителя (asyncio.to_thread).
    Основной OCR-цикл к этому моменту уже приостановлен через
    ``_ocr_reader_tick_lock`` (см. entry), поэтому замер чистый.
    """
    target = getattr(reader_manager, "_attached_window", None)
    if target is None:
        return {
            "ok": False,
            "error": "no_attached_window",
            "rows": [],
            "dml_note": "",
        }
    backend = getattr(reader_manager, "_capture_backend", None)
    if backend is None:
        return {
            "ok": False,
            "error": "capture_backend_unavailable",
            "rows": [],
            "dml_note": "",
        }

    profile = OcrCaptureProfile()
    try:
        frames = int(frames)
    except (TypeError, ValueError):
        frames = _BENCH_DEFAULT_FRAMES
    frames = max(1, min(_BENCH_MAX_FRAMES, frames))

    # ─── Движки из кэшей менеджера (уже сконфигурированы) ────────────────
    engines: dict[str, Any] = {}
    engine_errors: dict[str, str] = {}
    winocr_factory = getattr(reader_manager, "_winocr_backend_for_config", None)
    if callable(winocr_factory):
        try:
            engine = winocr_factory()
            if engine is not None and engine.is_available():
                engines["winocr"] = engine
        except Exception as exc:
            engine_errors["winocr"] = str(exc)
    else:
        engine_errors["winocr"] = "менеджер OCR не предоставляет WinOCR-движок"

    rapidocr_factory = getattr(reader_manager, "_rapidocr_backend_for_config", None)
    rapidocr_engine: Any | None = None
    if callable(rapidocr_factory):
        try:
            rapidocr_engine = rapidocr_factory()
            if rapidocr_engine is not None and rapidocr_engine.is_available():
                engines["rapidocr"] = rapidocr_engine
            else:
                engine_errors["rapidocr"] = "RapidOCR не установлен"
        except Exception as exc:
            engine_errors["rapidocr"] = str(exc)
    else:
        engine_errors["rapidocr"] = "менеджер OCR не предоставляет RapidOCR-движок"

    if not engines:
        return {
            "ok": False,
            "error": "no_ocr_engines_available",
            "rows": [],
            "dml_note": _dml_provider_state()[1],
            "engine_errors": engine_errors,
        }

    # ─── Прогрев: первый кадр каждого движка без замера (холодный старт) ──
    warmup_frame: Any | None = None
    warmup_failures: dict[str, str] = {}
    try:
        warmup_frame = backend.capture_frame(target, profile)
    except Exception as exc:
        warmup_failures["capture"] = str(exc)
    if warmup_frame is not None:
        for engine_name, engine in engines.items():
            try:
                _run_engine_once(engine, warmup_frame)
            except Exception as exc:
                warmup_failures[engine_name] = str(exc)
        # После прогрева RapidOCR читаем фактические провайдеры сессии.
    dml_note = ""
    dml_available, dml_reason = _dml_provider_state()
    if not dml_available:
        dml_note = dml_reason
    if rapidocr_engine is not None and "rapidocr" in engines:
        try:
            providers = [
                str(p)
                for p in (rapidocr_engine.execution_providers() or [])
                if p
            ]
            if providers and not any("dml" in p.lower() for p in providers):
                dml_note = (
                    "RapidOCR работает без GPU: фактические провайдеры — "
                    + ", ".join(providers)
                )
        except Exception:
            pass

    # ─── Основной цикл: кадр → оба движка с замером ──────────────────────
    timings: dict[str, list[float]] = {name: [] for name in engines}
    failures: dict[str, int] = {name: 0 for name in engines}
    last_engine_error: dict[str, str] = {}
    frames_captured = 0
    consecutive_capture_failures = 0
    last_capture_error = ""
    deadline = time.monotonic() + _BENCH_TOTAL_DEADLINE_SECONDS

    while frames_captured < frames and time.monotonic() < deadline:
        try:
            frame = backend.capture_frame(target, profile)
        except Exception as exc:
            consecutive_capture_failures += 1
            last_capture_error = str(exc)
            if consecutive_capture_failures >= _BENCH_MAX_CONSECUTIVE_CAPTURE_FAILURES:
                trace(
                    "BENCH",
                    "Бенчмарк прерван: подряд не удалось снять кадр",
                    {
                        "reason": last_capture_error[:300],
                        "captured": frames_captured,
                    },
                )
                break
            time.sleep(0.5)
            continue
        consecutive_capture_failures = 0
        frames_captured += 1
        frame_timings: dict[str, float] = {}
        for engine_name, engine in engines.items():
            if engine_name in warmup_failures:
                # Движок сломался уже на прогреве — не тратим время.
                failures[engine_name] = frames
                if engine_name not in last_engine_error:
                    last_engine_error[engine_name] = warmup_failures[engine_name]
                continue
            started = time.perf_counter()
            try:
                _run_engine_once(engine, frame)
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                timings[engine_name].append(elapsed_ms)
                frame_timings[engine_name] = round(elapsed_ms, 1)
            except Exception as exc:
                failures[engine_name] += 1
                last_engine_error[engine_name] = str(exc)
                frame_timings[engine_name] = -1.0
        trace(
            "BENCH",
            f"Бенчмарк OCR: кадр {frames_captured}/{frames}",
            {
                "winocr_ms": frame_timings.get("winocr", -1.0),
                "rapidocr_ms": frame_timings.get("rapidocr", -1.0),
            },
        )
        del frame
        if frames_captured < frames:
            time.sleep(_BENCH_FRAME_INTERVAL_SECONDS)

    if frames_captured == 0:
        reason = last_capture_error or "; ".join(
            f"{name}: {error}" for name, error in warmup_failures.items()
        )
        return {
            "ok": False,
            "error": "no_frames_captured",
            "detail": reason[:300],
            "rows": [],
            "dml_note": dml_note,
            "engine_errors": engine_errors,
        }

    rows: list[dict[str, Any]] = []
    for engine_name in ("winocr", "rapidocr"):
        if engine_name not in engines:
            continue
        stats = _stats_ms(timings.get(engine_name, []))
        rows.append(
            {
                "engine": engine_name,
                "frames": int(stats["frames"]),
                "avg_ms": stats["avg_ms"],
                "median_ms": stats["median_ms"],
                "failures": int(failures.get(engine_name, 0)),
            }
        )
        engine_error = last_engine_error.get(engine_name, "")
        if engine_error:
            trace(
                "BENCH",
                f"Бенчмарк OCR: {engine_name} — сбои инференса",
                {
                    "failures": int(failures.get(engine_name, 0)),
                    "last_error": engine_error[:300],
                },
            )

    summary = {
        "ok": True,
        "frames_requested": int(frames),
        "frames_captured": int(frames_captured),
        "rows": rows,
        "dml_note": dml_note,
        "engine_errors": engine_errors,
    }
    if frames_captured < frames:
        summary["capture_note"] = (
            f"Снято {frames_captured} из {frames} кадров"
            + (f"; последняя причина: {last_capture_error[:200]}" if last_capture_error else "")
        )
    try:
        trace(
            "BENCH",
            "Бенчмарк OCR завершён",
            {
                "frames_captured": frames_captured,
                "rows": rows,
            },
        )
    except Exception:
        pass
    return summary
