from __future__ import annotations

import hashlib

from .agent_shared import (
    Any,
    asyncio,
    json_copy,
    re,
    time,
)
from .trace_log import trace as _trace_log_write


# ТЗ 29.11.2026 (буфер реплик): подтверждённые OCR-строки НЕ должны уходить в
# чат/LLM поштучно. Накопительный буфер копит строки тихо и отдаёт модели
# единый связный блок:
#   periodic  — раз в N секунд (narrator_respond_min_interval_seconds, N<=0 → 30 с);
#   attention — после логической паузы без нового текста (3 с), эвристики
#               (вопрос/восклицание/многоточие/смена спикера/выбор игрока),
#               либо при достижении максимума строк пачки (5..7, дефолт 6).
# Блок формируется как «События/диалог за последние N секунд:» + «- Персонаж:
# реплика» (_format_scene_delta_batch_for_cat), затем существующий
# _run_scene_capsule_task доставляет его одним scene_delta-пушем и коммитит
# ledger, repeat guard и резервации как раньше.
#
# Резервации _scene_capsule_reservations держатся на всех event_keys буфера от
# ingest до успешного flush (буфер сам снимает их после доставки, а не
# _track_scene_capsule_task — flush-задача в _scene_capsule_tasks НЕ
# регистрируется, чтобы её done-callback не снял резервации преждевременно).


class AgentDialogueBufferMixin:
    # Пороги буфера (ТЗ: максимум 5..7 строк пачки).
    _DIALOGUE_BUFFER_MAX_LINES = 6
    _DIALOGUE_BUFFER_MAX_BATCH_LINES = 7
    # Логическая пауза «Внимания» (секунд без нового текста).
    _DIALOGUE_BUFFER_ATTENTION_PAUSE_SECONDS = 3.0
    # Сокращённая пауза после эвристического триггера (вопрос/эмоция/смена
    # спикера/выбор игрока).
    _DIALOGUE_BUFFER_HEURISTIC_PAUSE_SECONDS = 1.0
    # Периодический интервал по умолчанию, когда в конфиге 0.
    _DIALOGUE_BUFFER_PERIODIC_DEFAULT_SECONDS = 30.0
    # Общий бюджет символов batch-блока.
    _DIALOGUE_BUFFER_BUDGET_CHARS = 1600
    # Максимум попыток доставки пачки до принудительного дропа.
    _DIALOGUE_BUFFER_MAX_ATTEMPTS = 3

    # ------------------------------------------------------------------
    # состояние
    # ------------------------------------------------------------------

    def _dialogue_buffer_store(self) -> dict[str, dict[str, Any]]:
        store = getattr(self, "_dialogue_buffer", None)
        if not isinstance(store, dict):
            store = {}
            self._dialogue_buffer = store
        return store

    def _dialogue_buffer_state(self, boundary_key: str) -> dict[str, Any] | None:
        return self._dialogue_buffer_store().get(str(boundary_key or ""))

    def _dialogue_buffer_new_state(
        self,
        *,
        boundary_key: str,
        scene_id: str,
        route_id: str,
        session_id: str,
        data_source: str,
        source_identity: str,
        observation_epoch: int,
        order: int,
        normalized_tail: tuple[str, ...],
        choice_group_tail: tuple[str, ...],
        shared: dict[str, Any],
        content: str,
        item_count: int,
        choice_limit: int,
    ) -> dict[str, Any]:
        now_mono = time.monotonic()
        return {
            "items": {},
            "reserved_keys": [],
            "reserved_versions": {},
            "first_mono": now_mono,
            "last_mono": now_mono,
            "scene_id": scene_id,
            "route_id": route_id,
            "session_id": session_id,
            "data_source": data_source,
            "source_identity": source_identity,
            "observation_epoch": observation_epoch,
            "order": order,
            "choice_limit": max(1, int(choice_limit or 50)),
            "stable_tail": list(normalized_tail),
            "choice_group_tail": list(choice_group_tail),
            "shared": shared,
            "single_content": content if item_count == 1 else "",
            "flush_task": None,
            "flush_generation": 0,
            "flushing": False,
            "attempts": 0,
            "last_flush_trigger": "",
            "last_flush_window_s": 0.0,
            "last_flush_at": 0.0,
            "ts": self._utc_now_iso() if hasattr(self, "_utc_now_iso") else "",
        }

    def _dialogue_buffer_line_event_key(
        self,
        line: dict[str, Any],
        *,
        scene_id: str,
        route_id: str,
    ) -> str:
        raw_key = str(
            line.get("event_key") or line.get("line_id") or ""
        ).strip()
        if raw_key:
            return raw_key
        return hashlib.sha256(
            (
                f"{scene_id}:{route_id}:{line.get('speaker') or ''}:"
                f"{line.get('text') or ''}"
            ).encode("utf-8")
        ).hexdigest()[:16]

    def _dialogue_buffer_choice_event_key(self, choice: dict[str, Any]) -> str:
        raw_key = str(choice.get("event_key") or choice.get("choice_id") or "").strip()
        if raw_key:
            return raw_key
        return hashlib.sha256(
            (
                f"{choice.get('option_id') or ''}:{choice.get('text') or ''}:"
                f"{choice.get('label') or ''}:{choice.get('ts') or ''}"
            ).encode("utf-8")
        ).hexdigest()[:16]

    # ------------------------------------------------------------------
    # ingest (единственная точка сбора из _maybe_schedule_scene_capsule)
    # ------------------------------------------------------------------

    def _dialogue_buffer_ingest(
        self,
        *,
        boundary_key: str,
        scene_id: str,
        route_id: str,
        session_id: str,
        data_source: str,
        source_identity: str,
        observation_epoch: int,
        order: int,
        new_stable_lines: list[dict[str, Any]],
        new_choices: list[dict[str, Any]],
        content: str,
        event_keys: list[str],
        event_versions: dict[str, int],
        normalized_tail: tuple[str, ...],
        choice_group_tail: tuple[str, ...],
        shared: dict[str, Any],
        choice_limit: int = 50,
    ) -> bool:
        boundary_key = str(boundary_key or "")
        if not boundary_key:
            return False
        store = self._dialogue_buffer_store()
        state = store.get(boundary_key)
        if state is None:
            state = self._dialogue_buffer_new_state(
                boundary_key=boundary_key,
                scene_id=scene_id,
                route_id=route_id,
                session_id=session_id,
                data_source=data_source,
                source_identity=source_identity,
                observation_epoch=observation_epoch,
                order=order,
                normalized_tail=normalized_tail,
                choice_group_tail=choice_group_tail,
                shared=shared,
                content=content,
                item_count=len(new_stable_lines) + len(new_choices),
                choice_limit=choice_limit,
            )
            store[boundary_key] = state
        else:
            state["choice_limit"] = max(1, int(choice_limit or 50))

        now_mono = time.monotonic()
        state["last_mono"] = now_mono
        state["order"] = order
        state["observation_epoch"] = observation_epoch
        state["shared"] = shared
        if normalized_tail:
            state["stable_tail"] = list(normalized_tail)
        if choice_group_tail:
            state["choice_group_tail"] = list(choice_group_tail)

        previous_speaker = ""
        for item in state.get("items") or {}:
            item_obj = state["items"][item]
            if item_obj.get("kind") == "line" and isinstance(item_obj.get("line"), dict):
                previous_speaker = str(item_obj["line"].get("speaker") or "")
                break

        added_lines = 0
        added_choices = 0
        for line in list(new_stable_lines or []):
            if not isinstance(line, dict):
                continue
            event_key = self._dialogue_buffer_line_event_key(
                line, scene_id=scene_id, route_id=route_id
            )
            if event_key in state["items"]:
                continue
            state["items"][event_key] = {
                "kind": "line",
                "line": dict(line),
                "order": order,
                "event_version": int(
                    event_versions.get(event_key, observation_epoch)
                    or observation_epoch
                ),
            }
            added_lines += 1

        for choice in list(new_choices or []):
            if not isinstance(choice, dict):
                continue
            event_key = self._dialogue_buffer_choice_event_key(choice)
            if event_key in state["items"]:
                continue
            state["items"][event_key] = {
                "kind": "choice",
                "choice": dict(choice),
                "order": order,
                "event_version": int(
                    event_versions.get(event_key, observation_epoch)
                    or observation_epoch
                ),
            }
            added_choices += 1

        for raw_key in list(event_keys or []):
            key = str(raw_key or "")
            if not key:
                continue
            if key not in state["reserved_keys"]:
                state["reserved_keys"].append(key)
            version = event_versions.get(key, observation_epoch)
            state["reserved_versions"][key] = max(
                int(state["reserved_versions"].get(key, 0) or 0),
                int(version or observation_epoch),
            )

        if not added_lines and not added_choices:
            # Нет новых строк — перепланировать не нужно, но таймер уже стоит.
            return True

        if len(state["items"]) == 1:
            # Один элемент (строка или выбор) — одиночный формат капсулы
            # (содержит «Объект ответа:»), совместимый со старым планировщиком.
            state["single_content"] = content
        else:
            # Пачка из нескольких строк — одиночный формат больше не применим.
            state["single_content"] = ""

        self._dialogue_buffer_trace(
            "buffered",
            boundary_key=boundary_key,
            scene_id=scene_id,
            route_id=route_id,
            added_lines=added_lines,
            added_choices=added_choices,
            buffered_lines=sum(
                1 for item in state["items"].values() if item.get("kind") == "line"
            ),
            buffered_choices=sum(
                1 for item in state["items"].values() if item.get("kind") == "choice"
            ),
            order=order,
        )
        self._dialogue_buffer_schedule_flush(boundary_key)
        return True

    # ------------------------------------------------------------------
    # планирование flush
    # ------------------------------------------------------------------

    def _dialogue_buffer_mode(self, state: dict[str, Any]) -> str:
        conf = self._narrator_config()
        attention = bool(conf.get("attention_gate_enabled", False))
        return "attention" if attention else "periodic"

    def _dialogue_buffer_periodic_interval(self) -> float:
        conf = self._narrator_config()
        try:
            interval = max(0.0, float(conf.get("min_respond_interval", 0.0) or 0.0))
        except (TypeError, ValueError):
            interval = 0.0
        if interval <= 0.0:
            interval = float(self._DIALOGUE_BUFFER_PERIODIC_DEFAULT_SECONDS)
        return interval

    def _dialogue_buffer_attention_pause(self) -> float:
        conf = self._narrator_config()
        try:
            skip_gap = max(0.0, float(conf.get("skip_gap_seconds", 0.0) or 0.0))
        except (TypeError, ValueError):
            skip_gap = 0.0
        pause = max(
            float(self._DIALOGUE_BUFFER_ATTENTION_PAUSE_SECONDS),
            skip_gap,
        )
        return pause

    def _dialogue_buffer_line_heuristic(self, line: dict[str, Any] | None) -> bool:
        if not isinstance(line, dict):
            return False
        text = str(line.get("text") or "")
        return bool(re.search(r"[?？!！…]", text))

    def _dialogue_buffer_speaker_changed(self, state: dict[str, Any]) -> bool:
        speakers: list[str] = []
        for item in state.get("items") or {}:
            item_obj = state["items"][item]
            if item_obj.get("kind") == "line" and isinstance(item_obj.get("line"), dict):
                speaker = str(item_obj["line"].get("speaker") or "").strip()
                if speaker and (not speakers or speakers[-1] != speaker):
                    speakers.append(speaker)
        return len(speakers) > 1

    def _dialogue_buffer_has_selected_choice(self, state: dict[str, Any]) -> bool:
        for item in state.get("items") or {}:
            item_obj = state["items"][item]
            if item_obj.get("kind") != "choice":
                continue
            choice = item_obj.get("choice")
            if not isinstance(choice, dict):
                continue
            choice_state = str(
                choice.get("choice_state") or choice.get("action") or "selected"
            ).strip().lower()
            if choice_state in {"selected", "picked", "chosen"}:
                return True
        return False

    def _dialogue_buffer_remaining_seconds(self, state: dict[str, Any]) -> float:
        now_mono = time.monotonic()
        mode = self._dialogue_buffer_mode(state)
        if mode == "periodic":
            deadline = float(state.get("first_mono") or now_mono) + self._dialogue_buffer_periodic_interval()
        else:
            # Внимание: пауза отсчитывается от последней добавленной строки.
            deadline = float(state.get("last_mono") or now_mono) + self._dialogue_buffer_attention_pause()
        return max(0.0, deadline - now_mono)

    def _dialogue_buffer_schedule_flush(self, boundary_key: str) -> None:
        state = self._dialogue_buffer_state(boundary_key)
        if state is None:
            return
        old_task = state.get("flush_task")
        if old_task is not None and not old_task.done():
            self._cancel_foreign_task(old_task)
        generation = int(state.get("flush_generation") or 0)
        task = asyncio.ensure_future(
            self._capsule_buffer_flush_loop(boundary_key, generation)
        )
        state["flush_task"] = task

    # ------------------------------------------------------------------
    # flush
    # ------------------------------------------------------------------

    async def _capsule_buffer_flush_loop(
        self,
        boundary_key: str,
        generation: int,
    ) -> None:
        try:
            while True:
                state = self._dialogue_buffer_state(boundary_key)
                if (
                    state is None
                    or int(state.get("flush_generation") or 0) != generation
                ):
                    return
                delay = self._dialogue_buffer_remaining_seconds(state)
                item_count = len(state.get("items") or {})
                mode = self._dialogue_buffer_mode(state)
                if (
                    mode == "attention"
                    and item_count >= int(self._DIALOGUE_BUFFER_MAX_LINES)
                ):
                    delay = 0.0
                if delay <= 0.0:
                    break
                # ТЗ 01.12 (A2): таймер ожидания флаша виден в логе —
                # жизненный цикл реплики «Буферизовано -> Стабильно»
                # читается без гаданий.
                self._dialogue_buffer_trace(
                    "flush_wait",
                    boundary_key=boundary_key,
                    generation=generation,
                    remaining_s=round(delay, 2),
                    mode=mode,
                    buffered_lines=sum(
                        1
                        for item in (state.get("items") or {}).values()
                        if item.get("kind") == "line"
                    ),
                    buffered_choices=sum(
                        1
                        for item in (state.get("items") or {}).values()
                        if item.get("kind") == "choice"
                    ),
                    max_lines=int(self._DIALOGUE_BUFFER_MAX_LINES),
                )
                await asyncio.sleep(delay)
                # После сна пересчитываем: могла прийти новая строка.
                state = self._dialogue_buffer_state(boundary_key)
                if (
                    state is None
                    or int(state.get("flush_generation") or 0) != generation
                ):
                    return
                if self._dialogue_buffer_remaining_seconds(state) > 0.01:
                    continue
                break
            await self._dialogue_buffer_flush(boundary_key, generation)
        except asyncio.CancelledError:
            # ТЗ 01.12 (A1): отмена перестаёт быть молчаливой. Раньше новый
            # кадр OCR глушил выполняющийся флаш (включая HTTP-запрос TTS
            # внутри narrate) без единого следа в логе — «TTS-запрос» без
            # «TTS-ответ». Теперь обрыв фиксируется с причиной и контекстом.
            try:
                state_snapshot = self._dialogue_buffer_state(boundary_key)
                _trace_log_write(
                    "BUFFER",
                    "Флаш буфера отменён внешней задачей (CancelledError): "
                    "поступил новый кадр/пачка, воркер перезапускается",
                    {
                        "boundary_key": str(boundary_key)[:64],
                        "generation": generation,
                        "buffered_items": len(
                            (state_snapshot or {}).get("items") or {}
                        ),
                        "attempts": int(
                            (state_snapshot or {}).get("attempts") or 0
                        ),
                    },
                )
            except Exception:
                pass
            raise
        except Exception:
            self._dialogue_buffer_trace(
                "flush_loop_error",
                boundary_key=boundary_key,
                generation=generation,
            )
            self._dialogue_buffer_drop(boundary_key, reason="capsule_buffer_flush_error")

    async def _dialogue_buffer_flush(
        self,
        boundary_key: str,
        generation: int,
    ) -> None:
        state = self._dialogue_buffer_state(boundary_key)
        if state is None or int(state.get("flush_generation") or 0) != generation:
            return
        if state.get("flushing"):
            return
        state["flushing"] = True
        try:
            items = dict(state.get("items") or {})
            if not items:
                store = self._dialogue_buffer_store()
                store.pop(boundary_key, None)
                return

            # Атомарно забираем пачку (только текущий срез).
            taken_items = dict(state.get("items") or {})
            if not taken_items:
                store = self._dialogue_buffer_store()
                store.pop(boundary_key, None)
                return
            state["items"] = {}

            reserved_keys = list(state.get("reserved_keys") or [])
            reserved_versions = dict(state.get("reserved_versions") or {})

            lines: list[dict[str, Any]] = []
            choices: list[dict[str, Any]] = []
            event_keys: list[str] = []
            event_versions: dict[str, int] = {}
            last_order = int(state.get("order") or 0)
            now_mono = time.monotonic()
            first_mono = float(state.get("first_mono") or now_mono)
            last_mono = float(state.get("last_mono") or now_mono)
            window_seconds = max(1.0, round(last_mono - first_mono))

            for event_key, item in items.items():
                event_keys.append(event_key)
                version = int(item.get("event_version") or 0)
                event_versions[event_key] = version
                order_value = int(item.get("order") or 0)
                if order_value > last_order:
                    last_order = order_value
                if item.get("kind") == "line" and isinstance(item.get("line"), dict):
                    lines.append(dict(item["line"]))
                elif item.get("kind") == "choice" and isinstance(item.get("choice"), dict):
                    choices.append(dict(item["choice"]))

            if not lines and not choices:
                self._scene_capsule_reservations.difference_update(reserved_keys)
                store = self._dialogue_buffer_store()
                store.pop(boundary_key, None)
                return

            # Ограничение числа вариантов выбора (choice_limit из конфига) —
            # старый планировщик обрезал new_choices до этого лимита.
            choice_limit = max(1, int(state.get("choice_limit") or 50))
            if len(choices) > choice_limit:
                choices = choices[-choice_limit:]

            # Контент: один элемент (строка или выбор) — одиночный формат
            # (совместимость со старым планировщиком), пачка — batch-блок
            # «События/диалог за последние N секунд».
            if (len(lines) + len(choices)) == 1:
                content = str(state.get("single_content") or "").strip()
                if not content:
                    content = self._format_scene_delta_batch_for_cat(
                        lines=lines,
                        seconds=window_seconds,
                        choices=choices,
                        max_lines=int(self._DIALOGUE_BUFFER_MAX_BATCH_LINES),
                        budget=int(self._DIALOGUE_BUFFER_BUDGET_CHARS),
                    )
            else:
                content = self._format_scene_delta_batch_for_cat(
                    lines=lines,
                    seconds=window_seconds,
                    choices=choices,
                    max_lines=int(self._DIALOGUE_BUFFER_MAX_BATCH_LINES),
                    budget=int(self._DIALOGUE_BUFFER_BUDGET_CHARS),
                )

            trigger = "periodic" if self._dialogue_buffer_mode(state) == "periodic" else "attention"
            # ТЗ 01.12 (C2): честная пауза «Внимания». Эвристика препинания
            # (вопрос/восклицание на последней строке) больше не мгновенно
            # триггерит флаш на каждой строке со знаком — она применяется
            # только к СОБРАННОЙ пачке на границе flush (для метки trigger),
            # но НЕ сокращает паузу ожидания. Пауза задаётся
            # _DIALOGUE_BUFFER_ATTENTION_PAUSE_SECONDS (3 с тишины) и
            # max_lines-переполнением; смена спикера и выбор игрока
            # сохраняют сокращённую паузу как реальные диалоговые события.
            if trigger in {"periodic", "heuristic"}:
                trigger = "attention"
            elif len(lines) >= int(self._DIALOGUE_BUFFER_MAX_LINES):
                trigger = "max_lines"
            elif self._dialogue_buffer_speaker_changed(state):
                trigger = "speaker_change"
            elif self._dialogue_buffer_has_selected_choice(state):
                trigger = "choice_selected"

            state["last_flush_trigger"] = trigger
            state["last_flush_window_s"] = window_seconds
            state["last_flush_at"] = now_mono

            submitted = await self._run_scene_capsule_task(
                lifecycle_generation=self._start_generation,
                capsule_generation=self._scene_capsule_generation,
                order=last_order,
                observation_epoch=int(state.get("observation_epoch") or 0),
                shared=state.get("shared") or {},
                session_id=str(state.get("session_id") or ""),
                scene_id=str(state.get("scene_id") or ""),
                route_id=str(state.get("route_id") or ""),
                boundary_key=boundary_key,
                data_source=str(state.get("data_source") or ""),
                source_identity=str(state.get("source_identity") or ""),
                content=content,
                # В ledger должны коммититься ВСЕ consumed event_keys
                # (включая superseded от отменённых задач), а не только
                # keys фактически отправленных строк.
                event_keys=tuple(reserved_keys),
                stable_tail=tuple(state.get("stable_tail") or ()),
                choice_group_tail=tuple(state.get("choice_group_tail") or ()),
                target_line_count=len(lines),
                target_choice_count=len(choices),
                new_stable_lines=lines,
                max_lines_override=max(1, len(lines)),
                dwell_override=0.0,
            )

            if submitted:
                # Доставлено — снимаем резервации и удаляем состояние.
                self._scene_capsule_reservations.difference_update(reserved_keys)
                store = self._dialogue_buffer_store()
                store.pop(boundary_key, None)
                self._dialogue_buffer_trace(
                    "flushed",
                    boundary_key=boundary_key,
                    trigger=trigger,
                    window_s=window_seconds,
                    lines=len(lines),
                    choices=len(choices),
                    event_keys=len(event_keys),
                    order=last_order,
                )
                return

            # Не доставлено (stale/not submitted/дубликат) — возвращаем пачку
            # в буфер и пробуем ещё раз (до 3 попыток). Новые строки, пришедшие
            # во время flush, сохраняем (слияние, а не перезапись).
            incoming_items = dict(state.get("items") or {})
            merged_items = dict(items)
            merged_items.update(incoming_items)
            state["items"] = merged_items
            incoming_reserved = list(state.get("reserved_keys") or [])
            merged_reserved = list(reserved_keys)
            for key in incoming_reserved:
                if key not in merged_reserved:
                    merged_reserved.append(key)
            state["reserved_keys"] = merged_reserved
            merged_versions = dict(reserved_versions)
            for key, version in (state.get("reserved_versions") or {}).items():
                merged_versions[key] = max(
                    int(merged_versions.get(key, 0) or 0),
                    int(version or 0),
                )
            state["reserved_versions"] = merged_versions
            state["attempts"] = int(state.get("attempts") or 0) + 1
            attempts = int(state.get("attempts") or 0)
            self._dialogue_buffer_trace(
                "flush_rejected",
                boundary_key=boundary_key,
                attempts=attempts,
                lines=len(lines),
                choices=len(choices),
            )
            if attempts >= int(self._DIALOGUE_BUFFER_MAX_ATTEMPTS):
                self._dialogue_buffer_drop(
                    boundary_key, reason="capsule_buffer_dropped_max_attempts"
                )
            else:
                # Не перепланируем retry сразу: отклонённая пачка остаётся в
                # буфере и будет доставлена при следующем тике/ингсте (или по
                # таймеру). Раньше капсула с backpressure держалась в retry-таске
                # до появления новой строки — сохраняем это поведение.
                pass
        finally:
            state = self._dialogue_buffer_state(boundary_key)
            if state is not None:
                state["flushing"] = False

    # ------------------------------------------------------------------
    # drop (вызывается из cancel/reset/loop-bound/allow_delivery=False)
    # ------------------------------------------------------------------

    def _dialogue_buffer_drop(
        self,
        boundary_key: str | None = None,
        *,
        reason: str = "dialogue_buffer_drop",
    ) -> None:
        store = self._dialogue_buffer_store()
        if boundary_key is not None:
            keys: list[str] = [str(boundary_key)]
        else:
            keys = list(store.keys())
        if not keys:
            return
        for key in keys:
            state = store.get(key)
            if state is None:
                continue
            task = state.get("flush_task")
            if task is not None and not task.done():
                self._cancel_foreign_task(task)
            reserved_keys = list(state.get("reserved_keys") or [])
            reserved_versions = dict(state.get("reserved_versions") or {})
            if reserved_keys:
                for event_key in reserved_keys:
                    version = int(reserved_versions.get(event_key, 0) or 0)
                    previous = int(
                        self._scene_capsule_retired_event_versions.get(event_key) or 0
                    )
                    self._scene_capsule_retired_event_versions[event_key] = max(
                        previous, version
                    )
                self._scene_capsule_reservations.difference_update(reserved_keys)
            # Буфер не регистрирует свои отложенные капсулы в _scene_capsule_tasks,
            # поэтому _cancel_scene_capsule_tasks не может пометить их queued-сообщения
            # как superseded. Делаем это здесь: любой queued scene_delta от этого
            # буфера с тем же order становится superseded при дропе.
            buffer_order = int(state.get("order") or 0)
            if buffer_order > 0:
                for outbound_item in list(self._outbound_messages):
                    if str(outbound_item.get("kind") or "") != "scene_delta":
                        continue
                    if str(outbound_item.get("status") or "") != "queued":
                        continue
                    outbound_meta = outbound_item.get("metadata") or {}
                    if int(outbound_meta.get("capsule_order") or 0) != buffer_order:
                        continue
                    self._mark_message(
                        outbound_item,
                        status="superseded",
                        delivered=False,
                        metadata={
                            "cancelled_before_retry": True,
                            "cancellation_reason": str(reason or "dialogue_buffer_drop"),
                        },
                    )
                self._recent_pushes = self._recent_push_records()
            store.pop(key, None)
            self._dialogue_buffer_trace(
                "dropped",
                boundary_key=key,
                reason=reason,
                reserved_keys=len(reserved_keys),
            )

    def _dialogue_buffer_drop_all(self, *, reason: str = "dialogue_buffer_drop") -> None:
        self._dialogue_buffer_drop(None, reason=reason)

    # ------------------------------------------------------------------
    # диагностика
    # ------------------------------------------------------------------

    def _dialogue_buffer_trace(self, message: str, **data: Any) -> None:
        try:
            _trace_log_write(
                "DIALOGUE_BUFFER",
                f"dialogue_buffer: {message}",
                json_copy(data),
            )
        except Exception:
            try:
                _trace_log_write(
                    "DIALOGUE_BUFFER",
                    f"dialogue_buffer: {message}",
                    {},
                )
            except Exception:
                pass