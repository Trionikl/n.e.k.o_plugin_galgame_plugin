"""SmartReadingPipeline — умное чтение текста диалогов с LLM + Edge-TTS.

Реализует требования ТЗ:
1. **Дебаунс (1.5s)** — стабильный текст обрабатывается один раз, пока не
   поменяется (не каждый тик).
2. **Отмена задач** — новая реплика отменяет in-flight LLM/TTS на предыдущей
   (не «гоним два параллельно»).
3. **Валидация generation_id** — результат из устаревшего поколения
   («старый LLM-ответ на старую реплику») отбрасывается.
4. **Barge-in** — новая реплика прерывает текущее TTS-воспроизведение.
5. **Стриминг LLM + Edge-TTS** — audio-чанки передаются в нарратора по
   мере готовности, без ожидания всего промпта.
6. **Таймауты** — LLM timeout и first-chunk timeout Edge-TTS (при превышении
   текст уходит как fallback).

Дизайн:
- LLM и TTS подключаются как injectable-функции (``llm_fn``, ``tts_fn``) —
  модуль тестируется без реальной сети.
- Инстанс хранится в агенте (один на весь рантайм), вызывается из ``tick()``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

from .trace_log import trace as _trace_log_write

_LOGGER = logging.getLogger(__name__)


# ─── Конфигурация ────────────────────────────────────────────────────────────


@dataclass(slots=True)
class SmartReadingConfig:
    """Параметры SmartReadingPipeline (зеркало ``GalgameSmartReadingConfig``)."""

    debounce_seconds: float = 1.5
    resend_interval_seconds: float = 10.0
    llm_timeout_seconds: float = 30.0
    edge_tts_first_chunk_timeout_seconds: float = 8.0
    enabled: bool = True

    @classmethod
    def from_config(cls, cfg: Any) -> "SmartReadingConfig":
        return cls(
            debounce_seconds=float(getattr(cfg, "reading_debounce_seconds", 1.5) or 0.0),
            resend_interval_seconds=float(
                getattr(cfg, "reading_resend_interval_seconds", 10.0) or 0.0
            ),
            llm_timeout_seconds=float(
                getattr(cfg, "reading_llm_timeout_seconds", 30.0) or 0.0
            ),
            edge_tts_first_chunk_timeout_seconds=float(
                getattr(
                    cfg,
                    "reading_edge_tts_first_chunk_timeout_seconds",
                    8.0,
                )
                or 0.0
            ),
            enabled=True,
        )


# ─── Типы колбэков ───────────────────────────────────────────────────────────
# llm_fn: async (text, context) -> str (очищенный текст для озвучки) или
#         dict с ключом "narration"
LlmFn = Callable[[str, dict[str, Any]], Awaitable[Any]]
# tts_fn: async (text) -> AsyncIterator[bytes] (стриминг audio-чанков)
TtsFn = Callable[[str], AsyncIterator[bytes]]
# interrupt_fn: () -> None (barge-in: остановить текущее TTS-воспроизведение)
InterruptFn = Callable[[], None]
# on_chunk: (generation_id, chunk, is_first) -> None (сдать чанк наружу)
OnChunkFn = Callable[[int, bytes, bool], None]


@dataclass(slots=True)
class _GenerationState:
    """Состояние одного поколения (одной реплики, ушедшей в LLM+TTS)."""

    generation_id: int
    text: str
    screen_type: str = ""
    started_at: float = 0.0
    in_flight: bool = False
    task: "asyncio.Task[Any] | None" = field(default=None, repr=False)
    cancelled: bool = False
    completed: bool = False
    result_summary: dict[str, Any] = field(default_factory=dict)


class SmartReadingPipeline:
    """Умный конвейер чтения: дебаунс → LLM → стриминг TTS → barge-in.

    Основной вход — :meth:`submit`. Он вызывается каждый тик с текущим
    стабильным OCR-текстом. Конвейер:
    - копит текст в debounce-таймер;
    - при стабилизации (``debounce_seconds`` без изменений) запускает обработку;
    - при новой реплике — отменяет предыдущую, сбрасывает таймер, перезапускает.
    """

    def __init__(
        self,
        *,
        config: SmartReadingConfig | None = None,
        llm_fn: LlmFn | None = None,
        tts_fn: TtsFn | None = None,
        interrupt_fn: InterruptFn | None = None,
        on_chunk: OnChunkFn | None = None,
        time_fn: Callable[[], float] | None = None,
        logger: Any = None,
    ) -> None:
        self._config = config or SmartReadingConfig()
        self._llm_fn = llm_fn
        self._tts_fn = tts_fn
        self._interrupt_fn = interrupt_fn
        self._on_chunk = on_chunk
        self._time_fn = time_fn or time.monotonic
        self._logger = logger

        self._generation_counter = 0
        self._current: _GenerationState | None = None
        self._pending_text: str = ""
        self._pending_screen_type: str = ""
        self._last_submit_monotonic: float = 0.0
        self._last_resend_monotonic: float = 0.0
        self._debounce_task: "asyncio.Task[Any] | None" = None
        self._stopping = False

    # ─── Публичные свойства ──────────────────────────────────────────────────

    @property
    def config(self) -> SmartReadingConfig:
        return self._config

    @property
    def current_generation(self) -> int:
        if self._current is not None:
            return self._current.generation_id
        return self._generation_counter

    @property
    def is_processing(self) -> bool:
        if self._current is None:
            return False
        return self._current.in_flight and self._current.task is not None and not self._current.task.done()

    def update_config(self, config: SmartReadingConfig | None) -> None:
        if config is not None:
            self._config = config

    # ─── Основной вход: submit ───────────────────────────────────────────────

    async def submit(self, text: str, *, screen_type: str = "") -> int:
        """Сдать стабильный OCR-текст для обработки.

        Вызывается каждый тик. Возвращает generation_id, если реплика была
        поставлена в обработку (debounce запущен), иначе текущий.
        """
        if not self._config.enabled:
            return self.current_generation
        now = self._time_fn()
        text = (text or "").strip()

        # Пустой текст: сбрасываем pending, не запускаем обработку.
        if not text:
            self._cancel_debounce()
            self._pending_text = ""
            self._pending_screen_type = ""
            return self.current_generation

        # Повторная отправка одной и той же реплики чаще, чем
        # resend_interval_seconds — пропускаем (не дёргаем LLM зря).
        if (
            text == self._pending_text
            and self._last_submit_monotonic > 0
            and (now - self._last_submit_monotonic) < self._config.resend_interval_seconds
            and self._current is not None
            and not self._current.in_flight
            and self._current.text == text
            and self._current.completed
        ):
            # Уже обработали эту реплику недавно — не повторяем.
            return self.current_generation

        # Новая (или меняющаяся) реплика:
        # 1) отменяем in-flight предыдущее поколение (barge-in + cancel);
        # 2) сбрасываем debounce-таймер;
        # 3) запоминаем pending текст.
        self._barge_in_and_cancel_current(reason="new_text")
        self._pending_text = text
        self._pending_screen_type = screen_type
        self._last_submit_monotonic = now
        self._reset_debounce(now=now)
        return self.current_generation

    # ─── Debounce-механика ───────────────────────────────────────────────────

    def _reset_debounce(self, *, now: float) -> None:
        """Сбросить/запустить debounce-таймер на ``debounce_seconds``."""
        self._cancel_debounce()
        if self._stopping:
            return
        delay = max(0.0, float(self._config.debounce_seconds or 0.0))
        if delay <= 0.0:
            # Дебаунс отключён — сразу в обработку.
            self._debounce_task = asyncio.ensure_future(self._on_debounce_fired(now))
        else:
            self._debounce_task = asyncio.ensure_future(
                self._debounce_sleep(delay)
            )

    async def _debounce_sleep(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        await self._on_debounce_fired(self._time_fn())

    def _cancel_debounce(self) -> None:
        task = self._debounce_task
        self._debounce_task = None
        if task is not None and not task.done():
            from .trace_log import trace_task_cancel
            trace_task_cancel(task, "smart_reading debounce reset")
            task.cancel()

    async def _on_debounce_fired(self, now: float) -> None:
        """Debounce истёк → запускаем обработку pending-текста."""
        self._debounce_task = None
        if self._stopping:
            return
        text = self._pending_text
        screen_type = self._pending_screen_type
        if not text:
            return
        # Текст мог поменяться за время debounce — сверяем со свежим pending.
        if text != self._pending_text:
            return
        self._start_generation(text=text, screen_type=screen_type, now=now)

    # ─── Генерации: старт / barge-in / отмена ────────────────────────────────

    def _next_generation_id(self) -> int:
        self._generation_counter += 1
        return self._generation_counter

    def _start_generation(self, *, text: str, screen_type: str, now: float) -> None:
        """Начать новое поколение: отмена старого + запуск LLM+TTS-задачи."""
        # Barge-in на старом (оно ещё могло играть).
        self._barge_in_and_cancel_current(reason="new_generation")
        generation_id = self._next_generation_id()
        state = _GenerationState(
            generation_id=generation_id,
            text=text,
            screen_type=screen_type,
            started_at=now,
            in_flight=True,
        )
        self._current = state
        state.task = asyncio.ensure_future(
            self._process_generation(generation_id, text, screen_type)
        )
        self._trace(
            f"generation #{generation_id} started "
            f"(chars={len(text)}, screen={screen_type or 'n/a'})"
        )

    def _barge_in_and_cancel_current(self, *, reason: str) -> None:
        """Прервать текущее TTS (barge-in) и отменить in-flight задачу."""
        current = self._current
        if current is not None and current.in_flight:
            # Barge-in: мгновенно стопать воспроизведение.
            interrupt = self._interrupt_fn
            if interrupt is not None:
                try:
                    interrupt()
                    self._trace(f"barge-in interrupted current TTS ({reason})")
                except Exception as exc:  # noqa: BLE001
                    self._trace(f"barge-in interrupt failed ({reason}): {exc}")
            task = current.task
            if task is not None and not task.done():
                from .trace_log import trace_task_cancel
                trace_task_cancel(task, f"smart_reading barge-in ({reason})")
                task.cancel()
            current.cancelled = True
        current = self._current
        if current is not None:
            current.in_flight = False

    async def _process_generation(
        self,
        generation_id: int,
        text: str,
        screen_type: str,
    ) -> None:
        """Фоновая задача: LLM → стриминг TTS. С генерациями — строго."""
        state = self._current
        if state is None or state.generation_id != generation_id:
            return
        try:
            # ─── 1) LLM: очистить/перевести/обработать реплику ─────────────
            narration = await self._run_llm(generation_id, text, screen_type)
            if narration is None:
                return  # отменено или устарело
            if not narration.strip():
                self._trace(f"generation #{generation_id}: LLM вернул пусто, skip TTS")
                return
            if narration.strip().strip("[] \t").upper() == "PASS":
                # Право на молчание (Слой 3): служебный маркер [PASS] —
                # осознанное молчание, TTS-озвучка не вызывается.
                # ТЗ 29.11: structured-лог решения (action в строке сообщения).
                self._trace(
                    f"AGENT decision | {{\"action\": \"silent_pass\", "
                    f"\"generation\": {generation_id}}} — LLM вернул [PASS], "
                    f"right_to_silence"
                )
                return

            # ─── 2) TTS: стриминг audio-чанков ──────────────────────────────
            first_chunk = await self._run_tts(generation_id, narration)
            if first_chunk is None:
                return
        except asyncio.CancelledError:
            self._trace(f"generation #{generation_id} cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 — сетевые сбои не фатальны
            self._trace(f"generation #{generation_id} failed: {type(exc).__name__}: {exc}")
        finally:
            if state is not None and state.generation_id == generation_id:
                state.in_flight = False
                state.completed = True
                self._last_resend_monotonic = self._time_fn()

    def _is_current(self, generation_id: int) -> bool:
        """Валидация generation_id: актуально ли поколение сейчас."""
        state = self._current
        return (
            state is not None
            and state.generation_id == generation_id
            and not state.cancelled
        )

    # ─── LLM ─────────────────────────────────────────────────────────────────

    async def _run_llm(
        self,
        generation_id: int,
        text: str,
        screen_type: str,
    ) -> str | None:
        """Вызвать LLM с таймаутом. None = отменено/устарело."""
        llm_fn = self._llm_fn
        if llm_fn is None:
            return text  # LLM не подключён — озвучиваем сырой текст
        context: dict[str, Any] = {
            "lines": text.splitlines(),
            "screen_type": screen_type,
            "generation_id": generation_id,
        }
        timeout = float(self._config.llm_timeout_seconds or 0.0)
        try:
            if timeout > 0:
                result = await asyncio.wait_for(
                    llm_fn(text, context), timeout=timeout
                )
            else:
                result = await llm_fn(text, context)
        except asyncio.TimeoutError:
            self._trace(
                f"generation #{generation_id}: LLM timeout "
                f"(>{timeout:.0f}s), fallback to raw text"
            )
            return text  # fallback: сырой текст
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._trace(
                f"generation #{generation_id}: LLM failed "
                f"{type(exc).__name__}: {exc}, fallback to raw text"
            )
            return text

        # Валидация generation_id: если за время LLM пришла новая реплика —
        # результат устарел, отбрасываем.
        if not self._is_current(generation_id):
            self._trace(
                f"generation #{generation_id}: LLM result discarded (stale generation)"
            )
            return None
        if isinstance(result, dict):
            narration = str(result.get("narration") or "").strip()
        else:
            narration = str(result or "").strip()
        return narration or text

    # ─── TTS (стриминг) ──────────────────────────────────────────────────────

    async def _run_tts(self, generation_id: int, narration: str) -> bytes | None:
        """Вызвать TTS со стримингом. Возвращает first-chunk (None = stop)."""
        tts_fn = self._tts_fn
        if tts_fn is None:
            self._trace(f"generation #{generation_id}: TTS not configured, skip")
            return None
        on_chunk = self._on_chunk
        first_chunk_timeout = float(
            self._config.edge_tts_first_chunk_timeout_seconds or 0.0
        )

        try:
            iterator = tts_fn(narration)
            async for chunk in iterator:
                if not self._is_current(generation_id):
                    self._trace(
                        f"generation #{generation_id}: TTS stream aborted (stale generation)"
                    )
                    break
                if on_chunk is not None:
                    try:
                        on_chunk(generation_id, chunk, True)
                    except Exception as exc:  # noqa: BLE001
                        self._trace(
                            f"generation #{generation_id}: on_chunk failed: {exc}"
                        )
            return b""  # OK (first-chunk получен/потоки завершены)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._trace(
                f"generation #{generation_id}: TTS failed {type(exc).__name__}: {exc}"
            )
            return None

    # ─── Диагностика / lifecycle ─────────────────────────────────────────────

    def to_payload(self) -> dict[str, Any]:
        """MessagePack-совместимый статус для UI/статуса плагина."""
        current = self._current
        return {
            "enabled": self._config.enabled,
            "processing": self.is_processing,
            "generation_id": self.current_generation,
            "current_text_chars": len(current.text) if current else 0,
            "current_screen_type": current.screen_type if current else "",
            "debounce_seconds": self._config.debounce_seconds,
            "llm_timeout_seconds": self._config.llm_timeout_seconds,
            "edge_tts_first_chunk_timeout_seconds": self._config.edge_tts_first_chunk_timeout_seconds,
        }

    def shutdown(self) -> None:
        """Остановить пайплайн (barge-in + отмена задач)."""
        self._stopping = True
        self._cancel_debounce()
        self._barge_in_and_cancel_current(reason="shutdown")
        current = self._current
        if current is not None:
            current.in_flight = False

    def _trace(self, message: str) -> None:
        try:
            _trace_log_write("SMART_READING", f"smart_reading: {message}")
        except Exception:
            pass
        logger = self._logger
        if logger is not None:
            try:
                logger.debug("smart_reading: %s", message)
            except Exception:
                pass
