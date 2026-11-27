"""Бенчмарк OCR-движков по запросу из UI (ТЗ 27.11.2026, R1).

Entry ``galgame_ocr_benchmark``: снимает заданное число кадров с текущего
окна игры активным бэкендом захвата (строго dxcam) и прогоняет каждый кадр
через WinOCR и RapidOCR, замеряя время инференса. На время замера основной
OCR-цикл приостанавливается (``_ocr_reader_tick_lock``), чтобы параллельные
тики не искажали измерение.

Возврат строго MessagePack-безопасный (dict/list/str/int/float/bool/None).
"""
from __future__ import annotations

import asyncio
from typing import Any

from ._common import (
    Err,
    Ok,
    SdkError,
    _trace_log_write,
    plugin_entry,
    tr,
)
from ..ocr_benchmark import (
    _BENCH_DEFAULT_FRAMES,
    _BENCH_MAX_FRAMES,
    run_ocr_benchmark,
)

# Задержка перед началом замера: даёт время переключиться в окно игры
# (захват dxcam требует, чтобы окно игры было на переднем плане).
_BENCH_DEFAULT_DELAY_SECONDS = 3.0
_BENCH_MAX_DELAY_SECONDS = 30.0


class _GalgameOcrBenchmarkMixin:
    @plugin_entry(
        id="galgame_ocr_benchmark",
        name=tr(
            "entries.galgame_ocr_benchmark.name",
            default="Бенчмарк OCR-движков",
        ),
        description=tr(
            "entries.galgame_ocr_benchmark.description",
            default=(
                "Замер скорости WinOCR и RapidOCR (DirectML) на живых кадрах "
                "текущего окна игры. На время замера основной OCR-цикл "
                "приостанавливается. Переключитесь в окно игры сразу после "
                "запуска."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "frames": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _BENCH_MAX_FRAMES,
                },
                "delay_seconds": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": _BENCH_MAX_DELAY_SECONDS,
                },
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_ocr_benchmark(
        self,
        frames: int = _BENCH_DEFAULT_FRAMES,
        delay_seconds: float = _BENCH_DEFAULT_DELAY_SECONDS,
        **_,
    ):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        manager = self._ocr_reader_manager
        if manager is None:
            return Err(SdkError("OCR-менеджер ещё не инициализирован"))
        if getattr(manager, "_attached_window", None) is None:
            return Err(
                SdkError(
                    "Нет активного окна игры: сначала выберите окно "
                    "(кнопка «Выбрать»), затем повторите бенчмарк"
                )
            )
        if getattr(self, "_ocr_benchmark_running", False):
            return Err(SdkError("Бенчмарк уже выполняется, дождитесь завершения"))

        try:
            frames = int(frames)
        except (TypeError, ValueError):
            frames = _BENCH_DEFAULT_FRAMES
        frames = max(1, min(_BENCH_MAX_FRAMES, frames))
        try:
            delay = float(
                str(delay_seconds).strip().replace(",", ".")
            )
        except (TypeError, ValueError):
            delay = _BENCH_DEFAULT_DELAY_SECONDS
        delay = max(0.0, min(_BENCH_MAX_DELAY_SECONDS, delay))

        self._ocr_benchmark_running = True
        lock_acquired = False
        try:
            try:
                _trace_log_write(
                    "BENCH",
                    "Бенчмарк OCR запущен из UI",
                    {
                        "frames": frames,
                        "delay_seconds": delay,
                    },
                )
            except Exception:
                pass

            if delay > 0.0:
                await asyncio.sleep(delay)
            # Приостанавливаем основной OCR-цикл на время замера: тики
            # fast-loop не смогут взять лок и будут пропущены.
            await self._acquire_ocr_tick_lock(wait=True)
            lock_acquired = True
            result = await asyncio.to_thread(
                run_ocr_benchmark,
                reader_manager=manager,
                frames=frames,
                logger=self.logger,
            )
        except Exception as exc:
            return Err(SdkError(f"ocr benchmark failed: {exc}"))
        finally:
            if lock_acquired:
                try:
                    self._ocr_reader_tick_lock.release()
                except Exception:
                    pass
            self._ocr_benchmark_running = False

        if not isinstance(result, dict):
            return Err(SdkError("ocr benchmark returned unexpected payload"))
        rows_raw = result.get("rows")
        rows = [dict(row) for row in rows_raw] if isinstance(rows_raw, list) else []
        engine_errors = result.get("engine_errors")
        if not isinstance(engine_errors, dict):
            engine_errors = {}
        payload: dict[str, Any] = {
            "ok": bool(result.get("ok")),
            "frames_requested": int(result.get("frames_requested") or frames),
            "frames_captured": int(result.get("frames_captured") or 0),
            "rows": rows,
            "dml_note": str(result.get("dml_note") or ""),
            "engine_errors": {
                str(key): str(value) for key, value in engine_errors.items()
            },
        }
        capture_note = result.get("capture_note")
        if capture_note:
            payload["capture_note"] = str(capture_note)
        error = result.get("error")
        if error:
            payload["error"] = str(error)
        detail = result.get("detail")
        if detail:
            payload["detail"] = str(detail)
        parts: list[str] = []
        for row in rows:
            avg = row.get("avg_ms")
            parts.append(
                f"{row.get('engine', '?')}: "
                f"{avg if avg is not None else '—'} мс/кадр"
            )
        payload["summary"] = (
            "Бенчмарк OCR (" + str(payload["frames_captured"]) + " кадров): "
            + ("; ".join(parts) if parts else str(payload.get("error") or "нет данных"))
        )
        return Ok(payload)
