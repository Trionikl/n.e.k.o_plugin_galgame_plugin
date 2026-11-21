from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections import deque
from typing import Any, Mapping

# Режимы, в которых нарратор вообще работает (генерирует реплику).
# «Тихо» (silent) тоже входит: в нём реплика уходит в лог и субтитры панели,
# но без синтеза речи (см. _is_quiet_mode ниже).
_NARRATOR_ALLOWED_MODES = frozenset({"narrator", "companion", "choice_advisor", "silent"})
# Режимы, при которых озвучивание через TTS блокируется (только лог/субтитры).
_NARRATOR_QUIET_MODES = frozenset({"silent", "quiet"})

# Реальный TTS-эндпоинт ядра N.E.K.O: POST /api/game/{game_type}/speak на
# main-сервере (main_routers/game_router/runtime.py, game_project_speak).
# allow_pre_route=True — route/start не нужен; персонаж берётся по
# lanlan_name (или текущий по умолчанию). CSRF-проверки у эндпоинта нет,
# Origin не нужен (httpx не шлёт Origin — нативный клиент).
_NARRATOR_TTS_PATH_TEMPLATE = "/api/game/{game_type}/speak"
_NARRATOR_TTS_DEFAULT_PORT = 48911


def _narrator_tts_url(conf: dict[str, Any]) -> str:
    port = conf.get("tts_api_port")
    if not port:
        try:
            port = int(str(os.environ.get("NEKO_MAIN_SERVER_PORT") or "").strip() or 0)
        except (TypeError, ValueError):
            port = 0
    if not port:
        port = _NARRATOR_TTS_DEFAULT_PORT
    game_type = str(conf.get("tts_game_type") or "galgame").strip().lower() or "galgame"
    return f"http://127.0.0.1:{port}" + _NARRATOR_TTS_PATH_TEMPLATE.format(game_type=game_type)


async def _narrator_direct_tts_speak(conf: dict[str, Any], line: str) -> tuple[bool, str]:
    """Прямой вызов TTS ядра N.E.K.O. Возвращает (ok, detail).

    Любое исключение (нет сети, сервер не поднят, 4xx/5xx) НЕ роняет
    конвейер: субтитры-пуш уходит в любом случае, а здесь — только деталь.
    """
    import httpx  # lazy: прямой пайплайн — опциональная функция
    from .trace_log import trace as _trace_log_write

    url = _narrator_tts_url(conf)
    payload: dict[str, Any] = {
        "line": line,
        "mirror_text": bool(conf.get("tts_mirror_text", True)),
        "interrupt_audio": bool(conf.get("tts_interrupt", True)),
    }
    lanlan_name = str(conf.get("tts_lanlan_name") or "").strip()
    if lanlan_name:
        payload["lanlan_name"] = lanlan_name
    timeout = float(conf.get("tts_timeout", 8.0) or 8.0)
    try:
        _trace_log_write(
            "NET",
            f"TTS-запрос: POST {url}",
            {
                "method": "POST",
                "url": url,
                "payload": {k: v for k, v in payload.items() if k != "line"},
                "line_chars": len(str(line or "")),
            },
        )
        started = time.monotonic()
        async with httpx.AsyncClient(
            timeout=timeout,
            proxy=None,
            trust_env=False,
        ) as client:
            response = await client.post(url, json=payload)
        tts_ms = round((time.monotonic() - started) * 1000.0, 1)
        if response.is_success:
            try:
                data = response.json()
            except Exception:
                data = {}
            if isinstance(data, dict) and data.get("ok") is False:
                _trace_log_write(
                    "NET",
                    f"TTS-ответ: HTTP {response.status_code}, отклонено",
                    {
                        "url": url,
                        "tts_ms": tts_ms,
                        "response": str(data.get("reason") or "")[:200],
                    },
                )
                return False, f"rejected: {str(data.get('reason') or data)[:160]}"
            _trace_log_write(
                "NET",
                f"TTS-ответ: HTTP {response.status_code} (queued)",
                {"url": url, "tts_ms": tts_ms},
            )
            return True, f"queued (HTTP {response.status_code})"
        _trace_log_write(
            "NET",
            f"TTS-ответ: HTTP {response.status_code} (ошибка)",
            {"url": url, "tts_ms": tts_ms, "response": response.text[:200]},
        )
        return False, f"HTTP {response.status_code}: {response.text[:160]}"
    except Exception as exc:  # noqa: BLE001 — сетевые сбои не фатальны
        _trace_log_write(
            "NET",
            f"TTS-запрос не выполнен: {type(exc).__name__}: {exc}",
            {"url": url, "tts_ms": -1},
        )
        return False, f"{type(exc).__name__}: {exc}"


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
            # Прямой TTS-пайплайн: настройки HTTP-вызова в ядро N.E.K.O.
            "tts_api_port": getattr(cfg, "narrator_tts_api_port", None),
            "tts_game_type": str(getattr(cfg, "narrator_tts_game_type", "galgame") or "galgame").strip().lower() or "galgame",
            "tts_lanlan_name": str(getattr(cfg, "narrator_tts_lanlan_name", "") or "").strip(),
            "tts_mirror_text": bool(getattr(cfg, "narrator_tts_mirror_text", True)),
            "tts_interrupt": bool(getattr(cfg, "narrator_tts_interrupt", True)),
            "tts_timeout": float(getattr(cfg, "narrator_tts_timeout_seconds", 8.0) or 8.0),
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

        # valid_lines: (sub_text, speak_text, speaker) — sub_text уходит в
        # субтитры-пуш (speaker уже встроен, если include_speaker), speak_text
        # — чистая реплика без «【speaker】»-рамки (для TTS/агента), speaker —
        # для событийной строки в агентном пайплайне.
        valid_lines: list[tuple[str, str, str]] = []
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
            formatted = f"【{speaker}】{text}" if (speaker and include_speaker) else text
            core = text

            h = hashlib.sha256(formatted.encode("utf-8")).hexdigest()[:16]
            hashes = self._ensure_narrator_hashes()
            if h in hashes:
                continue
            hashes.append(h)
            valid_lines.append((formatted, core, speaker))

        if not valid_lines:
            return

        chunk = valid_lines[:max_lines]
        combined = "\n".join(item[0] for item in chunk)
        combined_core = "\n".join(item[1] for item in chunk)
        speakers = list(dict.fromkeys(item[2] for item in chunk if item[2]))

        if pipeline == "direct":
            # Прямой TTS: LLM не участвует, UI-шум отсекает офлайн-фильтр,
            # озвучка — реальный HTTP-вызов в ядро N.E.K.O
            # (POST /api/game/{game_type}/speak). Пуш субтитров идёт в любом
            # случае; сбой TTS только логируется.
            clean = self._narrator_strip_ui_noise(combined_core)
            if not clean.strip():
                self._narrator_trace(
                    "direct pipeline: only UI noise detected, skipping narration"
                )
                return
            metadata = {
                "context_type": "galgame_narration",
                "tts_pipeline": pipeline,
                "narration_quiet": quiet,
            }
            if not quiet:
                speak_fn = getattr(self, "_narrator_direct_tts_speak", None)
                if not callable(speak_fn):
                    speak_fn = _narrator_direct_tts_speak
                try:
                    ok, detail = await speak_fn(self._narrator_config(), clean)
                except Exception as exc:  # noqa: BLE001 — не роняем пуш
                    ok, detail = False, f"{type(exc).__name__}: {exc}"
                metadata["tts_status"] = "sent" if ok else "failed"
                metadata["tts_detail"] = str(detail or "")[:200]
                self._narrator_trace(
                    f"[direct_tts] {'OK' if ok else 'FAIL'} {detail}"
                )
            await self._push_agent_message(
                shared,
                kind="narration",
                content=clean,
                scene_id=scene_id,
                route_id=route_id,
                priority=7,
                metadata=metadata,
            )
            self._narrator_trace(
                f"narration pushed pipeline={pipeline} mode={mode or 'narrator'} "
                f"quiet={quiet} chars={len(clean)}"
            )
            return

        # pipeline == "agent": реплика передаётся LLM-ассистенту ядра N.E.K.O
        # как событие «[Игра] Спикер: Текст» с ai_behavior="respond" — ассистент
        # сам отвечает и озвучивает (proactive-канал). LLM-фильтр narrate_line
        # сначала очищает UI-мусор и переводит EN→RU; пустая наррация = «в кадре
        # только шум» — событие не шлём.
        clean_narration = combined_core
        gateway = getattr(self, "_llm_gateway", None)
        narrate = getattr(gateway, "narrate_line", None) if gateway is not None else None
        if callable(narrate):
            try:
                res = await narrate({"lines": combined_core.split("\n"), "scene_id": scene_id})
                narration = str(res.get("narration") or "").strip()
                degraded = bool(res.get("degraded")) if isinstance(res, Mapping) else False
                if narration:
                    clean_narration = narration
                else:
                    self._narrator_trace(
                        "agent pipeline: no clean dialogue after LLM filter, skipping narration"
                    )
                    return
                if degraded:
                    self._narrator_trace(
                        "agent pipeline: narrate_line degraded to raw lines "
                        "(LLM unavailable); using raw dialogue as fallback"
                    )
            except asyncio.TimeoutError:
                self._narrator_warning(
                    "narrate_line timed out; falling back to raw OCR text"
                )
            except Exception as exc:
                self._narrator_warning(
                    f"narrate_line failed: {type(exc).__name__}: {exc}"
                )
        event_text = f"[Игра] {speakers[0]}: {clean_narration}" if speakers else f"[Игра] {clean_narration}"
        await self._push_agent_message(
            shared,
            kind="narration",
            content=event_text,
            scene_id=scene_id,
            route_id=route_id,
            priority=7,
            metadata={
                "context_type": "galgame_narration",
                "tts_pipeline": pipeline,
                "narration_quiet": quiet,
            },
            ai_behavior="respond" if not quiet else "read",
        )
        self._narrator_trace(
            f"narration pushed pipeline=agent mode={mode or 'narrator'} "
            f"quiet={quiet} chars={len(clean_narration)}"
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
