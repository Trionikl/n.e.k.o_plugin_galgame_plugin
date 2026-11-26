from __future__ import annotations

from ._common import (
    Err,
    Ok,
    SdkError,
    _trace_log_write,
    asyncio,
    plugin_entry,
    tr,
)


class _GalgameSetOcrCaptureEnabledMixin:
    @plugin_entry(
        id="galgame_set_ocr_capture_enabled",
        name=tr("entries.galgame_set_ocr_capture_enabled.name", default='启用或禁用 OCR 捕获'),
        description=tr("entries.galgame_set_ocr_capture_enabled.description", default='控制 OCR 捕获和识别的启用状态。'),
        input_schema={
            "type": "object",
            "properties": {
                "capture_enabled": {"type": "boolean"},
            },
            "required": ["capture_enabled"],
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_ocr_capture_enabled(
        self,
        capture_enabled: bool = False,
        **_,
    ):
        if self._ocr_reader_manager is None:
            return Err(SdkError("ocr_reader manager is not initialized"))

        enabled = bool(capture_enabled)
        with self._state_lock:
            old_enabled = bool(self._state.capture_enabled)
            self._state.capture_enabled = enabled
            current_target = dict(self._state.ocr_window_target or {})

        last_window_key = str(current_target.get("window_key") or "")
        if not last_window_key:
            # Таргет в state пуст (например, после рестарта до выбора окна):
            # НЕ затираем сохранённый ключ «последней выбранной игры» из
            # ocr_target_state.json — иначе после рестарта восстанавливать
            # будет нечего.
            prev_state = self._load_ocr_target_state() or {}
            last_window_key = str(prev_state.get("last_window_key") or "")
        self._save_ocr_target_state({
            "last_window_key": last_window_key,
            "capture_enabled": enabled,
        })

        if enabled:
            self._start_ocr_fast_loop()
            self._start_background_bridge_poll()
            summary = "OCR capture and fast loop enabled"
        else:
            await self._cancel_ocr_fast_loop()
            summary = "OCR capture and fast loop disabled"

        try:
            _trace_log_write(
                "UI",
                f"Действие UI: galgame_set_ocr_capture_enabled ({old_enabled} -> {enabled})",
                {"old_capture_enabled": old_enabled, "capture_enabled": enabled},
            )
        except Exception:
            pass
        return Ok({
            "capture_enabled": enabled,
            "summary": summary,
        })
