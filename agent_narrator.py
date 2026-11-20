from __future__ import annotations

import asyncio
import hashlib
from collections import deque
from typing import Any, Mapping

# Режимы, в которых нарратор вообще работает (генерирует реплику).
# «Тихо» (silent) тоже входит: в нём реплика уходит в лог и субтитры панели,
# но без синтеза речи (см. _is_quiet_mode ниже).
_NARRATOR_ALLOWED_MODES = frozenset({"narrator", "companion", "choice_advisor", "silent"})
# Режимы, при которых озвучивание через TTS блокируется (только лог/субтитры).
_NARRATOR_QUIET_MODES = frozenset({"silent", "quiet"})


def _narrator_to_monotonic(raw_ts: Any, now_mono: float) -> float:
    """Нормализует метку времени реплики в `monotonic`-шкалу.

    Строки (ISO-8601 из history-линий) безопасным образом отбрасываются —
    иначе `float("2026-...")` роняет весь конвейер суммаризации сцены.
    """
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return float(raw_ts)
    if raw_ts is None or raw_ts == "":
        return 0.0
    try:
        value = float(raw_ts)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0.0:
        return 0.0
    # Реалистичный monotonic-диапазон — часы/дни, а не epoch-секунды (~1.7e9).
    # Если значение похоже на wall-clock/epoch — не сравним с now_mono,
    # возвращаем 0.0 (не сбрасываем свежую реплику по «возрасту»).
    if value > now_mono + 86400.0:
        return 0.0
    return value


class GalgameNarratorMixin:
    def _ensure_narrator_hashes(self) -> deque[str]:
        if not hasattr(self, "_narrator_recent_hashes"):
            self._narrator_recent_hashes = deque(maxlen=256)
        return self._narrator_recent_hashes

    def _narrator_config(self) -> dict[str, Any]:
        # Агента конструируют с `config=<flat GalgameConfig>`, который хранится в
        # `self._context_config`. Раньше здесь читался несуществующий `self._cfg`,
        # из-за чего `narrator_enabled` и `tts_output_pipeline` игнорировались
        # (наррация была всегда включена, а «direct»-пайплайн не выбирался).
        # Держим fallback на `self._cfg` (ядро) и `self._plugin._cfg` на случай,
        # если агента собрали без явного config.
        cfg = getattr(self, "_context_config", None)
        if cfg is None:
            cfg = getattr(self, "_cfg", None)
        if cfg is None:
            plugin = getattr(self, "_plugin", None)
            cfg = getattr(plugin, "_cfg", None) if plugin is not None else None
        if cfg is None:
            return {}
        return {
            "enabled": bool(getattr(cfg, "narrator_enabled", True)),
            "pipeline": str(getattr(cfg, "tts_output_pipeline", "agent") or "agent").strip().lower(),
            "max_lines": int(getattr(cfg, "narrator_max_lines_per_push", 3) or 3),
            "max_chars": int(getattr(cfg, "narrator_max_chars", 240) or 240),
            "drop_after": float(getattr(cfg, "narrator_drop_after_seconds", 12.0) or 12.0),
            "include_speaker": bool(getattr(cfg, "narrator_include_speaker", True)),
            "direct_audio": bool(getattr(cfg, "narrator_direct_audio_enabled", False)),
            "tts_model": str(getattr(cfg, "narrator_tts_model", "gemini-2.5-flash-preview-tts") or ""),
            "tts_voice": str(getattr(cfg, "narrator_tts_voice", "Leda") or ""),
        }

    @staticmethod
    def _narrator_is_quiet(mode: str) -> bool:
        """«Тихо»: реплика в лог/субтитры, но без вызова синтеза речи."""
        return mode in _NARRATOR_QUIET_MODES

    async def _maybe_narrate_lines(
        self,
        shared: dict[str, Any],
        lines: list[dict[str, Any]],
        *,
        scene_id: str,
        route_id: str,
    ) -> None:
        mode = str(shared.get("mode") or "").strip().lower()
        if mode not in _NARRATOR_ALLOWED_MODES:
            return
        conf = self._narrator_config()
        if not conf.get("enabled", True):
            return
        pipeline = conf.get("pipeline", "agent")
        if pipeline == "off":
            return

        quiet = self._narrator_is_quiet(mode)

        now_mono = asyncio.get_running_loop().time()
        max_chars = conf.get("max_chars", 240)
        drop_after = conf.get("drop_after", 12.0)
        max_lines = conf.get("max_lines", 3)
        include_speaker = conf.get("include_speaker", True)

        valid_lines: list[str] = []
        for item in lines:
            if not isinstance(item, Mapping):
                continue
            text = str(item.get("text") or "").strip()
            if not text or len(text) < 2 or len(text) > max_chars:
                continue
            ts = _narrator_to_monotonic(item.get("ts"), now_mono)
            if ts > 0.0 and (now_mono - ts) > drop_after:
                continue
            speaker = str(item.get("speaker") or "").strip()
            if speaker and include_speaker:
                formatted = f"【{speaker}】{text}"
            else:
                formatted = text

            h = hashlib.sha256(formatted.encode("utf-8")).hexdigest()[:16]
            hashes = self._ensure_narrator_hashes()
            if h in hashes:
                continue
            hashes.append(h)
            valid_lines.append(formatted)

        if not valid_lines:
            return

        chunk = valid_lines[:max_lines]
        combined = "\n".join(chunk)

        # final_text — то, что реально уйдёт в синтезатор речи / субтитры.
        final_text = combined
        # llm_clean — признак того, что LLM вернул «реплик нет» (пусто).
        llm_clean = False
        if pipeline == "agent":
            gateway = getattr(self, "_llm_gateway", None)
            narrate = getattr(gateway, "narrate_line", None) if gateway is not None else None
            if callable(narrate):
                try:
                    res = await narrate({"lines": chunk, "scene_id": scene_id})
                    narration = str(res.get("narration") or "").strip()
                    degraded = bool(res.get("degraded")) if isinstance(res, Mapping) else False
                    if narration:
                        # Передаём в TTS только чистый (отфильтрованный/
                        # переведённый) текст, а не сырой OCR-снимок.
                        final_text = narration
                    else:
                        # LLM решил, что в кадре только UI-шум/мусор — реплику
                        # не озвучиваем и не выжимаем в субтитры.
                        llm_clean = True
                        self._narrator_trace(
                            "agent pipeline: no clean dialogue after LLM filter, skipping narration"
                        )
                    if degraded:
                        self._narrator_trace(
                            "agent pipeline: narrate_line degraded to raw lines "
                            "(LLM unavailable); using raw dialogue as fallback"
                        )
                except asyncio.TimeoutError:
                    # Честный лог таймаута вместо проглатывания.
                    self._narrator_warning(
                        "narrate_line timed out; falling back to raw OCR text"
                    )
                except Exception as exc:
                    self._narrator_warning(
                        f"narrate_line failed: {type(exc).__name__}: {exc}"
                    )
        # Для «direct» LLM не вызывается: озвучиваем как есть, но UI-шум
        # всё равно отсеиваем базовым фильтром мусора.
        elif pipeline == "direct":
            final_text = self._narrator_strip_ui_noise(combined)
            if not final_text.strip():
                self._narrator_trace(
                    "direct pipeline: only UI noise detected, skipping narration"
                )
                llm_clean = True

        if not final_text.strip() or llm_clean:
            return

        # Тихий режим: реплика уходит в лог/субтитры, но флаги синтеза речи
        # глушим, чтобы ядро N.E.K.O не озвучивало.
        speak_audio = (not quiet) and pipeline in {"direct", "agent"}
        await self._push_agent_message(
            shared,
            kind="narration",
            content=final_text,
            scene_id=scene_id,
            route_id=route_id,
            priority=7,
            metadata={
                "context_type": "galgame_narration",
                "tts_pipeline": pipeline,
                # Прямые флаги синтеза для ядра N.E.K.O: при quiet они false,
                # тогда реплика рендерится как текст (субтитры/лог), но TTS не
                # вызывается.
                "speak": speak_audio,
                "tts": speak_audio,
                "tts_speak": speak_audio,
                "audio": speak_audio,
                "narration_quiet": quiet,
            },
        )
        self._narrator_trace(
            f"narration pushed pipeline={pipeline} mode={mode or 'narrator'} "
            f"speak={speak_audio} quiet={quiet} chars={len(final_text)}"
        )

    def _narrator_trace(self, message: str) -> None:
        trace = getattr(self, "_trace_runtime", None)
        if callable(trace):
            try:
                trace(f"narrator: {message}")
                return
            except Exception:
                pass
        logger = getattr(self, "_logger", None)
        if logger is not None:
            try:
                logger.debug("narrator: %s", message)
            except Exception:
                pass

    def _narrator_warning(self, message: str) -> None:
        logger = getattr(self, "_logger", None)
        if logger is not None:
            try:
                logger.warning("galgame narrator: %s", message)
            except Exception:
                pass
        trace = getattr(self, "_trace_runtime", None)
        if callable(trace):
            try:
                trace(f"narrator WARNING: {message}")
            except Exception:
                pass

    # Лёгкий офлайн-фильтр UI-шума для «direct» пайплайна (LLM не участвует).
    _UI_NOISE_TOKENS = frozenset(
        {
            "save", "load", "config", "setting", "settings", "auto", "skip",
            "history", "log", "backlog", "continue", "start", "resume", "exit",
            "volume", "name", "menu", "options", "options", "journal", "map",
            "status", "save/load", "save/load",
            "сохранить", "загрузить", "настройки", "конфиг", "журнал",
            "меню", "выход", "продолжить", "начать", "авто", "скип", "карта",
            "статус", "вкл", "выкл",
        }
    )

    def _narrator_strip_ui_noise(self, text: str) -> str:
        lines = [ln.strip() for ln in str(text or "").splitlines()]
        kept: list[str] = []
        for line in lines:
            if not line:
                continue
            core = line.lstrip("【[【").rstrip("】]】").strip()
            # Короткая «кнопка» (1-2 слова) из известного UI-набора — шум.
            word_count = len([w for w in core.split() if w])
            if word_count <= 2 and core.lower().rstrip(".,!?：:") in self._UI_NOISE_TOKENS:
                continue
            kept.append(line)
        return "\n".join(kept)
