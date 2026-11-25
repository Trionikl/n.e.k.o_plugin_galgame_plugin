from __future__ import annotations

from ._common import (
    Err,
    Ok,
    SdkError,
    _log_plugin_noncritical,
    _trace_log_write,
    plugin_entry,
    tr,
)

_WINOCR_LANGS = {"auto", "ru", "en"}


class _GalgameSetWinocrLangMixin:
    @plugin_entry(
        id="galgame_set_winocr_lang",
        name=tr("entries.galgame_set_winocr_lang.name", default='设置 Windows OCR 语言'),
        description=tr(
            "entries.galgame_set_winocr_lang.description",
            default='切换系统 Windows Media OCR (winocr) 的识别语言：auto / ru / en。语言 "ru" 也能正确读取拉丁字母的角色名。',
        ),
        input_schema={
            "type": "object",
            "properties": {
                "lang": {
                    "type": "string",
                    "enum": sorted(_WINOCR_LANGS),
                },
            },
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_winocr_lang(self, lang: str | None = None, **_):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        normalized = str(lang or "").strip().lower()
        if not normalized:
            return Err(SdkError("lang is required (auto | ru | en)"))
        if normalized not in _WINOCR_LANGS:
            return Err(SdkError(f"invalid winocr lang: {lang!r}"))

        old_lang = str(getattr(self._cfg, "ocr_reader_winocr_lang", "auto") or "auto")
        if normalized == old_lang:
            return Ok({
                "lang": old_lang,
                "skipped": True,
                "already_applied": True,
                "summary": f"Windows OCR lang={old_lang} (already applied)",
            })
        self._cfg.ocr_reader_winocr_lang = normalized
        if self._ocr_reader_manager is not None:
            try:
                self._ocr_reader_manager.update_config(self._cfg)
            except Exception as exc:
                self._cfg.ocr_reader_winocr_lang = old_lang
                return Err(SdkError(f"apply winocr lang failed: {exc}"))

        with self._state_lock:
            self._state.next_poll_at_monotonic = 0.0
            self._state_dirty = True
            self._cached_snapshot = None

        try:
            self._config_service.persist_winocr_lang(lang=normalized)
        except Exception as exc:
            self._cfg.ocr_reader_winocr_lang = old_lang
            if self._ocr_reader_manager is not None:
                try:
                    self._ocr_reader_manager.update_config(self._cfg)
                except Exception as rollback_exc:
                    _log_plugin_noncritical(
                        self.logger,
                        "warning",
                        "galgame winocr lang rollback update_config failed: {}",
                        rollback_exc,
                    )
            return Err(SdkError(f"persist winocr lang failed: {exc}"))

        try:
            _trace_log_write(
                "UI",
                f"Действие UI: galgame_set_winocr_lang (winocr_lang {old_lang} -> {normalized})",
                {"old_lang": old_lang, "lang": normalized},
            )
        except Exception:
            pass
        return Ok({
            "lang": normalized,
            "summary": f"Windows OCR lang={normalized}",
        })
