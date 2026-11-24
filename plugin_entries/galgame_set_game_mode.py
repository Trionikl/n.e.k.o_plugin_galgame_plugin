from __future__ import annotations

from ._common import (
    Err,
    GAME_MODES,
    Ok,
    SdkError,
    _log_plugin_noncritical,
    _trace_log_write,
    plugin_entry,
    tr,
)


class _GalgameSetGameModeMixin:
    @plugin_entry(
        id="galgame_set_game_mode",
        name=tr(
            "entries.galgame_set_game_mode.name",
            default="Режим игры (novel / hotkey 3D)",
        ),
        description=tr(
            "entries.galgame_set_game_mode.description",
            default=(
                "Переключить режим игры: novel (OCR по окну визуальной новеллы) "
                "или hotkey_3d (захват всего экрана по глобальному хоткею). "
                "Для hotkey_3d можно задать комбо (например, ctrl+shift+s)."
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "game_mode": {
                    "type": "string",
                    "enum": sorted(GAME_MODES),
                },
                "hotkey_3d_combo": {"type": "string"},
            },
            "required": ["game_mode"],
        },
        llm_result_fields=["summary"],
    )
    async def galgame_set_game_mode(
        self,
        game_mode: str,
        hotkey_3d_combo: str | None = None,
        **_,
    ):
        if self._cfg is None:
            return Err(SdkError(self._not_configured_message()))
        normalized_mode = str(game_mode or "").strip().lower()
        if normalized_mode not in GAME_MODES:
            return Err(SdkError(f"invalid game_mode: {game_mode!r}"))

        # Валидация хоткея (для hotkey_3d). Невалидное комбо — отклоняем.
        normalized_combo: str | None = None
        if hotkey_3d_combo is not None:
            normalized_combo = str(hotkey_3d_combo).strip()
        try:
            from ..global_hotkey import parse_hotkey_combo

            if normalized_mode == "hotkey_3d":
                combo_to_check = (
                    normalized_combo
                    if normalized_combo
                    else self._cfg.game_mode.hotkey_3d_combo
                )
                if parse_hotkey_combo(str(combo_to_check)) is None:
                    return Err(
                        SdkError(
                            f"invalid hotkey_3d_combo: {combo_to_check!r} "
                            "(пример: ctrl+shift+s)"
                        )
                    )
            elif normalized_combo:
                # Ненулевой комбо в режиме novel — тоже проверяем, чтобы
                # не сохранить мусор в конфиг.
                if parse_hotkey_combo(normalized_combo) is None:
                    return Err(
                        SdkError(
                            f"invalid hotkey_3d_combo: {normalized_combo!r}"
                        )
                    )
        except ImportError:
            # global_hotkey недоступен (non-Windows) — не блокируем.
            pass

        old_mode = str(self._cfg.game_mode.mode or "")
        old_combo = str(self._cfg.game_mode.hotkey_3d_combo or "")
        # Живая мутация общего объекта конфига: OCR-менеджер и хоткей-сервис
        # читают game_mode каждый тик (hot-reload без рестарта).
        self._cfg.game_mode.mode = normalized_mode
        if normalized_combo:
            self._cfg.game_mode.hotkey_3d_combo = normalized_combo

        # Персист (валидация повторно внутри persist_game_mode).
        try:
            self._config_service.persist_game_mode(
                game_mode=normalized_mode,
                hotkey_3d_combo=normalized_combo
                if normalized_combo
                else None,
            )
        except Exception as exc:
            # Откат в памяти.
            self._cfg.game_mode.mode = old_mode
            self._cfg.game_mode.hotkey_3d_combo = old_combo
            return Err(SdkError(f"persist game_mode failed: {exc}"))

        # Синхронизация hotkey_3d сервиса сразу (start/stop по режиму), чтобы
        # не ждать следующего OCR-тика.
        if self._ocr_reader_manager is not None:
            try:
                self._ocr_reader_manager.update_config(self._cfg)
            except Exception as exc:
                _log_plugin_noncritical(
                    self.logger,
                    "warning",
                    "galgame game_mode update_config failed: {}",
                    exc,
                )
            try:
                self._ocr_reader_manager._sync_hotkey3d_service()
            except Exception:
                pass

        payload = {
            "game_mode": self._cfg.game_mode.mode,
            "hotkey_3d_combo": self._cfg.game_mode.hotkey_3d_combo,
            "hotkey3d_active": self._hotkey3d_active(),
            "summary": (
                f"game_mode={self._cfg.game_mode.mode} "
                f"hotkey_3d_combo={self._cfg.game_mode.hotkey_3d_combo}"
            ),
        }
        try:
            _trace_log_write(
                "UI",
                f"Смена режима игры: {old_mode or '—'} -> {normalized_mode}",
                {
                    "old_mode": old_mode,
                    "game_mode": normalized_mode,
                    "old_combo": old_combo,
                    "hotkey_3d_combo": self._cfg.game_mode.hotkey_3d_combo,
                },
            )
        except Exception:
            pass
        return Ok(payload)

    def _hotkey3d_active(self) -> bool:
        """Активен ли сервис hotkey_3d (best-effort, безопасен)."""
        manager = getattr(self, "_ocr_reader_manager", None)
        if manager is None:
            return False
        service = getattr(manager, "_hotkey3d_service", None)
        if service is None:
            return False
        try:
            return bool(getattr(service, "is_active", False))
        except Exception:
            return False
