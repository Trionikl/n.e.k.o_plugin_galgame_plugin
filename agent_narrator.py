from __future__ import annotations

import asyncio
import hashlib
import os
import random as _narrator_random
import time
from collections import deque
from typing import Any, Mapping

from .trace_log import trace as _trace_log_write


def _narrator_bounded_text(text: Any, limit: int = 120) -> str:
    """Обрезанный однострочный фрагмент текста для трейс-лога."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"

# Режимы, в которых нарратор вообще работает (генерирует реплику).
# «Тихо» (silent) тоже входит: в нём реплика уходит в лог и субтитры панели,
# но без синтеза речи (см. _is_quiet_mode ниже).
_NARRATOR_ALLOWED_MODES = frozenset({"narrator", "companion", "choice_advisor", "silent"})
# Режимы, при которых озвучивание через TTS блокируется (только лог/субтитры).
_NARRATOR_QUIET_MODES = frozenset({"silent", "quiet"})


def _narrator_is_pass_marker(text: str) -> bool:
    """Право на молчание (Слой 3): служебный маркер [PASS] от модели.

    Принимает регистронезависимые варианты "[PASS]", "pass", "[ pass ]".
    Маркер или пустой ответ = осознанное молчание: ни пуша, ни TTS.
    """
    return text.strip().strip("[] \t").upper() == "PASS"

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
    except asyncio.CancelledError:
        # ТЗ 01.12 (потерянные строки): отмена перестаёт быть молчаливой и
        # безымянной. Штатно inflight-TTS никто не отменяет (воркер буфера
        # её больше не ждёт; прерывание звука — interrupt_audio на стороне
        # ядра). Если CancelledError всё же пришёл — фиксируем в трейсе.
        _trace_log_write(
            "TTS",
            "Прямой запрос TTS отменён внешней задачей (CancelledError) "
            "на этапе HTTP-ожидания",
            {
                "url": url,
                "line": _narrator_bounded_text(line, 160),
                "line_chars": len(str(line or "")),
            },
        )
        raise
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

    def _narrator_finish_detached_tts(
        self,
        task: "asyncio.Task[tuple[bool, Any]]",
        *,
        shared: dict[str, Any],
        scene_id: str,
        route_id: str,
        content: str,
        quiet: bool,
        pipeline: str,
        line_id: str,
    ) -> None:
        """ТЗ 01.12: завершить отсоединённую TTS-задачу и запушить субтитры.

        Воркер буфера мог быть отменён новым кадром OCR прямо во время
        HTTP-ожидания. Ссылка на задачу сохраняется в
        ``_narrator_tts_inflight_task``: этот done-callback достаёт результат
        (или исключение), завершает пайплайн-метку и доставляет пуш
        субтитров независимо от отменённого воркера. Ошибка TTS не
        фатальна — субтитры уходят со статусом failed.
        """

        def _on_done(done_task: "asyncio.Task[tuple[bool, Any]]") -> None:
            try:
                ok, detail = done_task.result()
            except asyncio.CancelledError:
                # ТЗ 01.12 (потерянные строки): отмена detached-задачи
                # перестаёт быть безымянной — в трейс идёт место отмены
                # (стек задачи, если он сохранился). Штатно эта задача не
                # отменяется никем: воркер буфера её больше не ждёт, а
                # прерывание звука — interrupt_audio на стороне ядра.
                _cancel_stack = []
                try:
                    for frame in done_task.get_stack(limit=6):
                        code = getattr(frame, "f_code", None)
                        if code is not None:
                            _cancel_stack.append(
                                f"{code.co_filename}:{getattr(frame, 'f_lineno', '?')}"
                            )
                        else:
                            _cancel_stack.append(str(frame))
                except Exception:
                    _cancel_stack = []
                self._narrator_trace(
                    "[direct_tts] detached task cancelled (speech aborted); "
                    "кто-то вызвал cancel() на TTS-задаче",
                    data={
                        "cancel_stack": _cancel_stack[:6],
                        "line_id": line_id,
                    },
                )
                self._pipeline_mark(
                    "speak", line_id=line_id, outcome="tts_cancelled"
                )
                return
            except Exception as exc:  # noqa: BLE001 — деталь для метаданных
                ok, detail = False, f"{type(exc).__name__}: {exc}"
            metadata = {
                "context_type": "galgame_narration",
                "tts_pipeline": pipeline,
                "narration_quiet": quiet,
                "llm_ms": 0.0,
                "tts_status": "sent" if ok else "failed",
                "tts_detail": str(detail or "")[:200],
            }
            self._pipeline_mark(
                "speak", line_id=line_id, outcome="tts_ok" if ok else "tts_failed"
            )
            raw_tts_ms = (
                detail.get("tts_ms") if isinstance(detail, dict) else None
            )
            if (
                isinstance(raw_tts_ms, (int, float))
                and not isinstance(raw_tts_ms, bool)
                and raw_tts_ms >= 0
            ):
                metadata["tts_ms"] = round(float(raw_tts_ms), 1)
            self._narrator_trace(
                f"[direct_tts][detached] {'OK' if ok else 'FAIL'} {detail}"
            )
            try:
                push_task = asyncio.ensure_future(
                    self._push_agent_message(
                        shared,
                        kind="narration",
                        content=content,
                        scene_id=scene_id,
                        route_id=route_id,
                        priority=7,
                        metadata=metadata,
                        # ТЗ 01.12 (п.1): субтитры видны только в чате, ядро
                        # не отвечает и не озвучивает (blind → silent, LLM-
                        # канал ядра пропущен; chat-рендер не зависит от
                        # ai_behavior — см. PROJECT_STATE.md, аудит ядра).
                        visibility=["chat"],
                        ai_behavior="blind",
                    )
                )
                self._narrator_tts_subtitles_task = push_task
            except Exception as push_exc:  # noqa: BLE001
                self._narrator_trace(
                    f"detached subtitles push failed: "
                    f"{type(push_exc).__name__}: {push_exc}"
                )

        task.add_done_callback(_on_done)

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
        # R7 (ТЗ 27.11.2026): N секунд стабильного текста (dwell) задаётся
        # в настройках «Сопровождение» (дефолт 10, границы 1..120 — кламп
        # на входе в persist/override, здесь только чтение; 0 = гейт выключен,
        # как и раньше — детерминизм тестов).
        dwell_seconds = max(
            0.0, float(getattr(cfg, "narrator_dwell_min_seconds", 0.0) or 0.0)
        )
        # R2 (ТЗ 27.11.2026): дедлайн жизни реплики не должен убивать её
        # раньше dwell-таймера — иначе при N >= 12 реплика протухала до
        # озвучки («dropped: stale»). drop_after >= dwell + 2 c.
        drop_after_seconds = float(
            getattr(cfg, "narrator_drop_after_seconds", 12.0) or 12.0
        )
        if dwell_seconds > 0.0:
            drop_after_seconds = max(drop_after_seconds, dwell_seconds + 2.0)
        return {
            "enabled": bool(getattr(cfg, "narrator_enabled", True)),
            "pipeline": str(getattr(cfg, "tts_output_pipeline", "agent") or "agent").strip().lower(),
            "max_lines": int(getattr(cfg, "narrator_max_lines_per_push", 3) or 3),
            "max_chars": int(getattr(cfg, "narrator_max_chars", 240) or 240),
            "drop_after": drop_after_seconds,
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
            # Частота ответов агента: минимальный интервал между ответами
            # (сек). 0 — на каждую реплику.
            "min_respond_interval": float(
                getattr(cfg, "narrator_respond_min_interval_seconds", 0.0) or 0.0
            ),
            # Слой 1 (dwell) и Слой 2 (вероятностное внимание).
            # Дефолты кода — OFF (детерминизм тестов/легких окружений);
            # прод-включение — секция [narrator] в plugin.toml.
            "dwell_min_seconds": dwell_seconds,
            "skip_gap_seconds": float(
                getattr(cfg, "narrator_skip_gap_seconds", 2.0) or 0.0
            ),
            "attention_gate_enabled": bool(
                getattr(cfg, "narrator_attention_gate_enabled", False)
            ),
        }

    @staticmethod
    def _narrator_is_quiet(mode: str) -> bool:
        """«Тихо»: реплика в лог/субтитры, но без вызова синтеза речи."""
        return mode in _NARRATOR_QUIET_MODES

    def play_sound_check_phrase(self, phrase: str) -> None:
        """Саунд-чек (ТЗ): короткая тестовая фраза в TTS, best-effort.

        Вызывается при включении режима сопровождения/рассказчика, чтобы
        пользователь сразу оценил громкость в динамиках. Прямой TTS-путь
        ядра N.E.K.O (минуя LLM-фильтр диктора); пустая фраза и pipeline
        off — тихий выход. Одна сетевая неудача не фатальна.
        """
        text = str(phrase or "").strip()
        if not text:
            return
        conf = self._narrator_config()
        if str(conf.get("pipeline", "agent") or "agent") == "off":
            self._narrator_trace("sound_check skipped: pipeline_off")
            return
        try:
            task = asyncio.ensure_future(_narrator_direct_tts_speak(conf, text))
            task.add_done_callback(lambda _task: None)  # не держим ссылку
            self._narrator_trace(
                "sound_check: phrase queued",
                data={"chars": len(text)},
            )
        except Exception as exc:
            self._narrator_trace(
                f"sound_check failed: {type(exc).__name__}: {exc}"
            )

    async def _maybe_narrate_lines(
        self,
        shared: dict[str, Any],
        lines: list[dict[str, Any]],
        *,
        scene_id: str,
        route_id: str,
        max_lines_override: int | None = None,
        dwell_override: float | None = None,
    ) -> None:
        """Слой 1 (физика времени чтения): dwell-гейт перед наррацией.

        Ответ на реплику готовится только если она прожила на экране
        >= ``dwell_min_seconds`` после стабилизации. Пока dwell-таймер
        ждёт, пришедшая новая реплика заменяет кандидата (быстрая смена
        строк = перемотка Skip/Ctrl — компаньон молчит). Гейт полностью
        локальный: ни LLM, ни TTS до его прохождения не вызываются.
        """
        mode = str(shared.get("mode") or "").strip().lower()
        if mode not in _NARRATOR_ALLOWED_MODES:
            # R2 (ТЗ 27.11.2026): «тихий» выход больше не молчит — иначе
            # причину тишины в режиме рассказчика невозможно диагностировать
            # по трейс-логу (сеанс 27.11: 4,5 минуты без единого следа).
            self._narrator_trace(
                f"skip: mode_not_allowed mode={mode or '(empty)'} "
                f"lines={len(lines)} (дозволены: {sorted(_NARRATOR_ALLOWED_MODES)})"
            )
            return
        conf = self._narrator_config()
        if not conf.get("enabled", True):
            self._narrator_trace(
                f"skip: narrator_disabled lines={len(lines)} mode={mode}"
            )
            return
        pipeline = conf.get("pipeline", "agent")
        if pipeline == "off":
            self._narrator_trace(
                f"skip: pipeline_off lines={len(lines)} mode={mode}"
            )
            return

        dwell_seconds = max(0.0, float(conf.get("dwell_min_seconds", 0.0) or 0.0))
        newest = lines[-1] if isinstance(lines, list) and lines else None
        candidate_key = ""
        if isinstance(newest, Mapping):
            raw_key = f"{newest.get('speaker') or ''}:{newest.get('text') or ''}"
            candidate_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]
        if dwell_seconds <= 0.0 or not candidate_key or dwell_override is not None:
            # Гейт выключен или кандидат нечитаем — прежнее поведение.
            await self._narrate_lines_core(
                shared,
                lines,
                scene_id=scene_id,
                route_id=route_id,
                max_lines_override=max_lines_override,
                dwell_override=dwell_override,
            )
            return
        # Та же реплика уже ждёт своего dwell — не пересобираем таймер.
        if (
            str(getattr(self, "_narrator_pending_key", "")) == candidate_key
            and not self._narrator_pending_dwell_done()
        ):
            return
        # Новая реплика отменяет ожидающую (fast text advance = перемотка).
        self._narrator_cancel_pending_dwell()
        self._narrator_pending_key = candidate_key
        task = asyncio.ensure_future(
            self._narrate_after_dwell(
                shared,
                lines,
                scene_id=scene_id,
                route_id=route_id,
                dwell_seconds=dwell_seconds,
                candidate_key=candidate_key,
                max_lines_override=max_lines_override,
                dwell_override=dwell_override,
            )
        )
        self._narrator_pending_dwell_task = task

    def _narrator_pending_dwell_done(self) -> bool:
        task = getattr(self, "_narrator_pending_dwell_task", None)
        return task is None or task.done()

    def _narrator_cancel_pending_dwell(self) -> None:
        task = getattr(self, "_narrator_pending_dwell_task", None)
        if task is not None and not task.done():
            _trace_log_write(
                "CANCEL",
                "Отмена задачи: narrator_pending_dwell",
                {
                    "task_name": "narrator_pending_dwell",
                    "reason": "новая реплика отменила ожидающую dwell "
                              "(fast text advance)",
                },
            )
            task.cancel()
        self._narrator_pending_dwell_task = None

    def _narrator_stable_gap_seconds(
        self, lines: list[dict[str, Any]], now_mono: float
    ) -> float:
        """Гэп (сек) между ts последней стабильной строки и предыдущей.

        Маленький гэп между последовательными стабилизациями — признак
        перемотки (Skip/Ctrl). 0.0 = гэп неизвестен (нет ts/одна строка) —
        проверка не применяется (graceful degradation).
        """
        if not isinstance(lines, list) or len(lines) < 2:
            return 0.0
        newest_ts = _narrator_to_monotonic(
            lines[-1].get("ts") if isinstance(lines[-1], Mapping) else None, now_mono
        )
        prev_ts = _narrator_to_monotonic(
            lines[-2].get("ts") if isinstance(lines[-2], Mapping) else None, now_mono
        )
        if newest_ts <= 0.0 or prev_ts <= 0.0 or newest_ts <= prev_ts:
            return 0.0
        return newest_ts - prev_ts

    async def _narrate_after_dwell(
        self,
        shared: dict[str, Any],
        lines: list[dict[str, Any]],
        *,
        scene_id: str,
        route_id: str,
        dwell_seconds: float,
        candidate_key: str,
        max_lines_override: int | None = None,
        dwell_override: float | None = None,
    ) -> None:
        try:
            await asyncio.sleep(dwell_seconds)
        except asyncio.CancelledError:
            return
        # За время dwell пришла новая реплика: кандидат устарел (это была
        # перемотка/следующая строка) — осознанное молчание.
        if str(getattr(self, "_narrator_pending_key", "")) != candidate_key:
            self._narrator_trace(
                "dropped: dwell_superseded (fast text advance)"
            )
            return
        self._narrator_pending_dwell_task = None
        now_mono = asyncio.get_running_loop().time()
        # Слой 1b: гэп между двумя последними стабилизациями короче
        # skip_gap_seconds = режим перемотки — молчим без LLM.
        conf = self._narrator_config()
        skip_gap = max(0.0, float(conf.get("skip_gap_seconds", 2.0) or 0.0))
        gap = self._narrator_stable_gap_seconds(lines, now_mono)
        if skip_gap > 0.0 and 0.0 < gap < skip_gap:
            self._narrator_trace(
                f"dropped: fast_forward_skip gap_s={gap:.2f} < skip_gap_s={skip_gap:g}"
            )
            return
        await self._narrate_lines_core(
            shared,
            lines,
            scene_id=scene_id,
            route_id=route_id,
            max_lines_override=max_lines_override,
            dwell_override=dwell_override,
        )

    async def _narrate_lines_core(
        self,
        shared: dict[str, Any],
        lines: list[dict[str, Any]],
        *,
        scene_id: str,
        route_id: str,
        max_lines_override: int | None = None,
        dwell_override: float | None = None,
    ) -> None:
        mode = str(shared.get("mode") or "").strip().lower()
        if mode not in _NARRATOR_ALLOWED_MODES:
            self._narrator_trace(
                f"dropped: mode_not_allowed mode={mode or '(empty)'} "
                f"lines={len(lines)} (дозволены: {sorted(_NARRATOR_ALLOWED_MODES)})"
            )
            return
        conf = self._narrator_config()
        if not conf.get("enabled", True):
            self._narrator_trace(
                f"dropped: narrator_disabled lines={len(lines)}"
            )
            return
        pipeline = conf.get("pipeline", "agent")
        # ТЗ 01.12 (п.2): Рассказчик всегда идёт прямым конвейером —
        # независимо от tts_output_pipeline на пульте. Форс локальной
        # переменной, конфиг плагина не трогаем.
        if mode == "narrator" and pipeline != "direct":
            self._narrator_trace(
                f"pipeline forced direct (mode=narrator, configured={pipeline})"
            )
            pipeline = "direct"
        if pipeline == "off":
            self._narrator_trace(
                f"dropped: pipeline_off lines={len(lines)} mode={mode}"
            )
            return
        # Полная диагностика: сколько реплик пришло из суммаризации и что в них.
        self._narrator_trace(
            "narrate_enter",
            data={
                "mode": mode,
                "pipeline": pipeline,
                "lines": len(lines),
                "preview": [
                    _narrator_bounded_text(item.get("text") if isinstance(item, Mapping) else item)
                    for item in list(lines)[:3]
                ],
            },
        )

        quiet = self._narrator_is_quiet(mode)

        # ТЗ 01.12 (п.5): строка решения по каждой стабильной строке —
        # фактические mode/pipeline и действие (TTS / буфер / дроп).
        # Также предупреждение при расхождении фактического mode обработки
        # с mode пульта (живое состояние плагина).
        try:
            _plugin = getattr(self, "_plugin", None)
            _panel_mode = ""
            if _plugin is not None:
                _panel_mode = str(
                    getattr(getattr(_plugin, "_state", None), "mode", "") or ""
                )
            if _panel_mode and _panel_mode != mode:
                _trace_log_write(
                    "NARRATOR",
                    "Предупреждение: фактический mode обработки не совпадает "
                    "с mode пульта",
                    {"processing_mode": mode, "panel_mode": _panel_mode},
                )
            _action = (
                "TTS" if pipeline == "direct" else
                ("буфер" if quiet else "LLM-конвейер агента")
            )
            _trace_log_write(
                "NARRATOR",
                f"Решение по стабильной строке: mode={mode}, "
                f"pipeline={pipeline}, действие={_action}",
                {"mode": mode, "pipeline": pipeline, "action": _action, "lines": len(lines)},
            )
        except Exception:
            pass

        now_mono = asyncio.get_running_loop().time()
        # Троттлинг ответов агента: ДО валидации и LLM-вызова. Контекст сцены
        # (scene_delta) не трогаем — агент продолжает «видеть» сюжет, просто
        # не комментирует каждую реплику.
        #
        # ТЗ 30.11: троттлинг и гейты внимания — механика КОМПАНЬОНА. Диктор
        # (mode == narrator / pipeline == direct) обязан озвучивать каждую
        # стабильную реплику; его единственные фильтры — dwell и skip_gap
        # (проверяются выше, в _maybe_narrate_lines).
        narrator_direct_mode = (
            mode == "narrator" or pipeline == "direct"
        )
        min_respond_interval = float(conf.get("min_respond_interval", 0.0) or 0.0)
        last_respond_at = float(getattr(self, "_narrator_last_respond_at", 0.0) or 0.0)
        if (
            not narrator_direct_mode
            and min_respond_interval > 0.0
            and (now_mono - last_respond_at) < min_respond_interval
        ):
            self._narrator_trace(
                f"dropped: respond_rate_limited since_last_s="
                f"{round(now_mono - last_respond_at, 1)} < min={min_respond_interval:g} "
                f"lines={len(lines)}"
            )
            return

        # ─── Слой 2: вероятностное внимание и усталость (Zero-LLM Gate) ────
        # До валидации и LLM-вызова: DEEP/GLANCE разрешают запрос (GLANCE
        # дополнительно требует короткий ответ), IGNORE/SILENCE — осознанный
        # пропуск. Между «внимательными» ответами счётчик усталости
        # съедает несколько реплик подряд без обращения к LLM.
        #
        # ТЗ 30.11: гейт применяется ТОЛЬКО к компаньону (mode == companion,
        # pipeline == agent). Для диктора (narrator / direct) кубик внимания,
        # декремент _streak_fatigue и attention_fatigue-drop полностью
        # пропускаются — диктор читает каждую стабильную реплику.
        #
        # Интеграция с UI («ЧАСТОТА ОТВЕТОВ АГЕНТА»,
        # narrator_respond_min_interval_seconds): чем реже пользователь
        # просит агент отвечать, тем сильнее сдвигается кубик к молчанию
        # (IGNORE получает бонус +5% на каждые 30 с интервала, потолок
        # +15% при 120 c+). DEEP-диапазон остаётся 25%.
        glance = False
        # ТЗ 01.12 (C): признак «диктор молчит по гейту» для
        # _run_scene_capsule_task — подавляет respond-пуш scene_delta.
        attention_suppressed = False
        if bool(conf.get("attention_gate_enabled", False)) and not narrator_direct_mode:
            fatigue = int(getattr(self, "_streak_fatigue", 0) or 0)
            if fatigue > 0:
                self._streak_fatigue = fatigue - 1
                attention_suppressed = True
                self._narrator_attention_decision = ""
                self._narrator_trace(
                    f"dropped: attention_fatigue streak_left={fatigue - 1} "
                    f"lines={len(lines)}"
                )
                try:
                    _trace_log_write(
                        "COMPANION",
                        f"Пропуск реакции: активна усталость "
                        f"(streak_left={fatigue - 1}), чат хоста не "
                        f"провоцируется",
                        {"streak_left": fatigue - 1, "lines": len(lines)},
                    )
                except Exception:
                    pass
                self._narrator_attention_decision_suppressed = True
                return
            ignore_bonus = 0.0
            if min_respond_interval >= 120.0:
                ignore_bonus = 0.15
            elif min_respond_interval >= 60.0:
                ignore_bonus = 0.10
            elif min_respond_interval >= 30.0:
                ignore_bonus = 0.05
            glance_threshold = 0.60 + ignore_bonus
            roll = _narrator_random.random()
            if roll < 0.25:
                # DEEP (~25%): развернутая реакция разрешена.
                self._streak_fatigue = _narrator_random.randint(6, 8)
                attention_decision = "DEEP"
            elif roll < glance_threshold:
                # GLANCE (~35% и меньше при редких ответах): короткая реплика.
                self._streak_fatigue = _narrator_random.randint(4, 5)
                attention_decision = "GLANCE"
                glance = True
            else:
                # IGNORE / SILENCE (~40%+): LLM не вызывается вовсе.
                self._streak_fatigue = _narrator_random.randint(2, 3)
                attention_suppressed = True
                self._narrator_attention_decision = ""
                self._narrator_trace(
                    f"dropped: attention_ignore fatigue_next={self._streak_fatigue} "
                    f"ignore_bonus={ignore_bonus:g} "
                    f"lines={len(lines)}"
                )
                try:
                    _trace_log_write(
                        "COMPANION",
                        f"Пропуск реакции: кубик внимания выбрал IGNORE "
                        f"(fatigue_next={self._streak_fatigue}), чат хоста "
                        f"не провоцируется",
                        {
                            "fatigue_next": self._streak_fatigue,
                            "ignore_bonus": ignore_bonus,
                            "lines": len(lines),
                        },
                    )
                except Exception:
                    pass
                self._narrator_attention_decision_suppressed = True
                return
            self._narrator_attention_decision = attention_decision
            self._narrator_trace(
                f"attention_gate: {attention_decision} "
                f"fatigue_next={self._streak_fatigue} lines={len(lines)}"
            )
        # ТЗ 01.12 (C): реплика прошла гейт (или гейта нет) — снимаем флаг
        # подавления, scene_delta доставляется штатно (respond для
        # компаньона).
        self._narrator_attention_decision_suppressed = False
        max_chars = conf.get("max_chars", 240)
        drop_after = conf.get("drop_after", 12.0)
        max_lines = conf.get("max_lines", 3)
        if max_lines_override is not None:
            max_lines = max(int(max_lines), int(max_lines_override))
        include_speaker = conf.get("include_speaker", True)

        # valid_lines: (sub_text, speak_text, speaker) — sub_text уходит в
        # субтитры-пуш (speaker уже встроен, если include_speaker), speak_text
        # — чистая реплика без «【speaker】»-рамки (для TTS/агента), speaker —
        # для событийной строки в агентном пайплайне.
        valid_lines: list[tuple[str, str, str]] = []
        drop_reasons: dict[str, int] = {}

        def _drop(reason: str) -> None:
            drop_reasons[reason] = drop_reasons.get(reason, 0) + 1

        for item in lines:
            if not isinstance(item, Mapping):
                _drop("not_mapping")
                continue
            text = str(item.get("text") or "").strip()
            if not text or len(text) < 2:
                _drop("too_short_or_empty")
                continue
            if len(text) > max_chars:
                _drop("too_long")
                self._narrator_trace(
                    f"dropped: too_long chars={len(text)} > max={max_chars} "
                    f"text={_narrator_bounded_text(text)}"
                )
                continue
            ts = _narrator_to_monotonic(item.get("ts"), now_mono)
            if ts > 0.0 and (now_mono - ts) > drop_after:
                _drop("stale_too_old")
                self._narrator_trace(
                    f"dropped: stale age_s={round(now_mono - ts, 1)} > "
                    f"drop_after={drop_after:.1f} text={_narrator_bounded_text(text)}"
                )
                continue
            speaker = str(item.get("speaker") or "").strip()
            formatted = f"【{speaker}】{text}" if (speaker and include_speaker) else text
            core = text

            h = hashlib.sha256(formatted.encode("utf-8")).hexdigest()[:16]
            hashes = self._ensure_narrator_hashes()
            if h in hashes:
                _drop("duplicate_hash")
                # ТЗ 28.11 UI3: точный дубликат — similarity 1.0.
                self._narrator_trace(
                    f"dropped: duplicate_unchanged_stable sim=1.00 "
                    f"text={_narrator_bounded_text(text)}"
                )
                continue
            hashes.append(h)
            valid_lines.append((formatted, core, speaker))

        if not valid_lines:
            self._narrator_trace(
                "dropped: no_valid_lines",
                data={
                    "reasons": drop_reasons,
                    "mode": mode,
                    "pipeline": pipeline,
                    "max_chars": max_chars,
                    "drop_after_s": drop_after,
                },
            )
            return
        if drop_reasons:
            self._narrator_trace(
                f"partial_drop {drop_reasons} kept={len(valid_lines)}/{len(lines)}"
            )

        chunk = valid_lines[:max_lines]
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
                "llm_ms": 0.0,
            }
            if not quiet:
                # R9/D4 (ТЗ 27.11.2026): шаг «speak» конвейера отражается в
                # индикаторе UI и трейс-логе до вызова TTS.
                self._pipeline_mark(
                    "speak",
                    line_id=hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16],
                    outcome="tts_started",
                )
                speak_fn = getattr(self, "_narrator_direct_tts_speak", None)
                if not callable(speak_fn):
                    speak_fn = _narrator_direct_tts_speak
                self._narrator_trace(
                    "TTS speak",
                    data={
                        "pipeline": pipeline,
                        "speaker": str(conf.get("tts_lanlan_name") or "(default)"),
                        "tts_model": str(conf.get("tts_model") or ""),
                        "speak_text": _narrator_bounded_text(clean, 240),
                        "speak_chars": len(clean),
                    },
                )
                # ТЗ 01.12 (потерянные строки): TTS-задача отсоединена от
                # отмены воркера буфера. Воркер ждёт завершения TTS через
                # двойную защиту: asyncio.wait при собственной отмене НЕ
                # отменяет переданные задачи, asyncio.shield не достаёт
                # отмену воркера до tts_task. Прежняя схема
                # await asyncio.shield(tts_task) позволяла отмене воркера
                # (повторные отмены flush-задачи при новом кадре OCR)
                # добираться до HTTP-вызова — озвучка обрывалась и строка
                # терялась. Теперь при отмене воркера TTS доигрывает, а
                # пуш субтитров и финальную метку доставит done-callback
                # (_narrator_finish_detached_tts). Прерывание звука —
                # только interrupt_audio на стороне ядра (payload
                # interrupt_audio, уже в _narrator_direct_tts_speak).
                tts_task = asyncio.ensure_future(
                    speak_fn(self._narrator_config(), clean)
                )
                self._narrator_tts_inflight_task = tts_task
                try:
                    await asyncio.shield(asyncio.wait({tts_task}))
                    # Штатный путь: TTS завершён (не отменён) — берём его
                    # результат для метаданных субтитров. Done-callback
                    # (_narrator_finish_detached_tts._on_done) при успехе
                    # метки/пуша не дублирует: пуш субтитров делает воркер.
                    ok, detail = tts_task.result()
                except asyncio.CancelledError:
                    # Воркера отменили, но TTS-задача продолжает жить.
                    # Субтитры и финальную метку конвейера доставит
                    # done-callback независимой задачи (_narrator_...
                    # _finish_detached_tts), чтобы реплика не потерялась.
                    self._narrator_finish_detached_tts(
                        tts_task,
                        shared=shared,
                        scene_id=scene_id,
                        route_id=route_id,
                        content=clean,
                        quiet=quiet,
                        pipeline=str(pipeline),
                        line_id=hashlib.sha256(
                            clean.encode("utf-8")
                        ).hexdigest()[:16],
                    )
                    self._narrator_trace(
                        "direct pipeline worker cancelled during TTS "
                        "(speech continues detached)"
                    )
                    raise
                except Exception as exc:  # noqa: BLE001 — не роняем пуш
                    ok, detail = False, f"{type(exc).__name__}: {exc}"
                metadata["tts_status"] = "sent" if ok else "failed"
                metadata["tts_detail"] = str(detail or "")[:200]
                self._pipeline_mark(
                    "speak",
                    line_id=hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16],
                    outcome="tts_ok" if ok else "tts_failed",
                )
                raw_tts_ms = (detail or {}).get("tts_ms") if isinstance(detail, dict) else None
                if isinstance(raw_tts_ms, (int, float)) and not isinstance(raw_tts_ms, bool) and raw_tts_ms >= 0:
                    metadata["tts_ms"] = round(float(raw_tts_ms), 1)
                self._narrator_trace(
                    f"[direct_tts] {'OK' if ok else 'FAIL'} {detail}"
                )
            else:
                # ТЗ 01.12: quiet-режим TTS не вызывает — незавершённой
                # задачи нет, ссылку очищаем.
                self._narrator_tts_inflight_task = None
            await self._push_agent_message(
                shared,
                kind="narration",
                content=clean,
                scene_id=scene_id,
                route_id=route_id,
                priority=7,
                metadata=metadata,
                # ТЗ 01.12 (п.1): v2-пуш вместо legacy proactive_notification —
                # субтитры только в чат, ядро молчит (blind → silent).
                visibility=["chat"],
                ai_behavior="blind",
            )
            self._narrator_last_respond_at = asyncio.get_running_loop().time()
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
        # D2 (ТЗ 27.11.2026): деградация/сбой LLM-фильтра — сырой OCR-текст
        # не уходит в озвучку и не провоцирует ответ хоста; только субтитры.
        narration_degraded = False
        gateway = getattr(self, "_llm_gateway", None)
        narrate = getattr(gateway, "narrate_line", None) if gateway is not None else None
        if callable(narrate):
            # Диагностика тишины: входной текст в LLM-фильтр и доступность
            # гейтвея видны в трейсе ДО долгого ожидания инференса.
            self._narrator_trace(
                f"LLM narrate_line: input chars={len(combined_core)} "
                f"lines={len(combined_core.splitlines())}",
                data={"input_text": _narrator_bounded_text(combined_core, 240)},
            )
            llm_started = time.monotonic()
            try:
                narrate_request: dict[str, Any] = {
                    "lines": combined_core.split("\n"),
                    "scene_id": scene_id,
                }
                if glance:
                    # GLANCE-режим (Слой 2): модель явно просится на
                    # короткую живую фразу (10-15 слов).
                    narrate_request["glance"] = True
                res = await narrate(narrate_request)
                narration = str(res.get("narration") or "").strip()
                degraded = bool(res.get("degraded")) if isinstance(res, Mapping) else False
                reason = str(res.get("diagnostic") or res.get("reason") or "") if isinstance(res, Mapping) else ""
                self._narrator_trace(
                    f"LLM narrate_line: result {round((time.monotonic() - llm_started) * 1000.0, 1)}ms "
                    f"degraded={degraded} out_chars={len(narration)}",
                    data={
                        # ТЗ 29.11: фиксируем ответ LLM до передачи в TTS.
                        "chars": len(narration),
                        "content": _narrator_bounded_text(narration, 240),
                        "response": _narrator_bounded_text(narration, 240),
                        "diagnostic": reason[:200],
                    },
                )
                if narration and _narrator_is_pass_marker(narration):
                    # Право на молчание (Слой 3): [PASS] = полная тишина —
                    # ни пуша в интерфейс, ни TTS-озвучки.
                    # ТЗ 29.11: reason-логирование решения молчать.
                    self._narrator_trace(
                        "AGENT decision: silent_pass (right_to_silence)",
                        data={
                            "action": "silent_pass",
                            "prompt_rule": "rule_5_pass",
                            "input_summary": _narrator_bounded_text(
                                combined_core, 160
                            ),
                        },
                    )
                    return
                if narration:
                    if glance:
                        # GLANCE: жёсткий пост-трим до 15 слов — короткая
                        # реплика даже при игнорировании инструкции моделью.
                        glance_words = narration.split()
                        if len(glance_words) > 15:
                            narration = " ".join(glance_words[:15]) + "…"
                            self._narrator_trace(
                                "glance trimmed narration to 15 words"
                            )
                    clean_narration = narration
                else:
                    self._narrator_trace(
                        f"dropped: no_clean_dialogue_after_llm_filter "
                        f"(LLM вернула пустую наррацию; {reason[:120] or 'reason не указан'})",
                        data={"input_text": _narrator_bounded_text(combined_core, 240)},
                    )
                    return
                narration_degraded = bool(degraded)
                if degraded:
                    # D2 (ТЗ 27.11.2026): деградировавший вызов не пробрасывает
                    # сырой текст в озвучку — пуш пойдёт с ai_behavior="read"
                    # (только субтитры в чат, без TTS и без ответа хоста).
                    self._narrator_trace(
                        "agent pipeline: narrate_line degraded to raw lines "
                        "(LLM unavailable); push как субтитры БЕЗ TTS "
                        "(ai_behavior=read)"
                    )
            except asyncio.TimeoutError:
                narration_degraded = True
                self._narrator_warning(
                    "narrate_line timed out; falling back to raw OCR text "
                    "(D2: push без TTS, ai_behavior=read)"
                )
            except Exception as exc:
                narration_degraded = True
                self._narrator_warning(
                    f"narrate_line failed: {type(exc).__name__}: {exc} "
                    "(D2: push без TTS, ai_behavior=read)"
                )
        else:
            self._narrator_trace(
                "dropped: llm_gateway_narrate_unavailable — "
                "narrate_line отсутствует в гейтвее, реплика не уходит в LLM"
            )
            return
        if quiet:
            self._narrator_trace(
                f"note: mode_silent ({mode}) — наррация в пуш/субтитры без TTS "
                f"(ai_behavior=read)"
            )
        # В блоке agent-пайплайна llm_started замерялся до narrate_line:
        # конвертируем в metadata для Live-монитора UI (pipeline_latencies).
        llm_ms = None
        try:
            llm_ms = round(float((asyncio.get_running_loop().time() - llm_started) * 1000.0), 1)
        except Exception:
            llm_ms = None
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
                "narration_degraded": narration_degraded,
                "llm_ms": llm_ms,
            },
            # D2 (ТЗ 27.11.2026): деградировавшая/тихая наррация идёт в чат
            # как субтитры (ai_behavior="read") — хост не озвучивает и не
            # отвечает на сырой текст.
            ai_behavior="read" if (quiet or narration_degraded) else "respond",
        )
        self._narrator_last_respond_at = asyncio.get_running_loop().time()
        self._narrator_trace(
            f"narration pushed pipeline=agent mode={mode or 'narrator'} "
            f"quiet={quiet} chars={len(clean_narration)}"
        )

    def _narrator_trace(self, message: str, data: Any = None) -> None:
        try:
            _trace_log_write("NARRATOR", f"narrator: {message}", data)
        except Exception:
            pass
        suffix = f" | {data}" if data is not None else ""
        trace = getattr(self, "_trace_runtime", None)
        if callable(trace):
            try:
                trace(f"narrator: {message}{suffix}")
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
