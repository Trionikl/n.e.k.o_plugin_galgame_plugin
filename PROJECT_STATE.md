# PROJECT_STATE.md — фактическое состояние плагина

Обновлено: 02.12.2026 (ТЗ «Место отмены TTS»: хелпер trace_task_cancel с
caller_stack в момент .cancel(), вставлен во все точки отмены задач плагина).
Правило: код — источник истины. При расхождении
этого файла с кодом верить коду, файл исправить. Здесь только проверенные
факты; гипотезы живут в разделе 4 и фактами не считаются.

## 1. Целевой контракт режимов (требование владельца, НЕ описание кода)

- «Рассказчик»: экран → OCR → очистка → TTS. Без LLM, без реплик от себя,
  без диалоговых событий в ядро. Текст игры просто звучит.
- «Спутница»: экран → OCR → буфер → правило внимания → LLM → ответ голосом/в чат.
- Правка одного режима не должна ломать другой.

## 2. Проверенные факты

- 02.12.2026: `pytest tests/ -q` → 117 passed (116 прежних + 1 новый
  контрактный test_cancel_caller_stack_logged).
- 02.12.2026 (ТЗ «место отмены TTS»): трейс отмены задач переносится в
  МОМЕНТ вызова .cancel() — хелпер trace_task_cancel(task, reason) в
  trace_log.py (канал CANCEL: task_name, task_coro, caller_stack —
  traceback.format_stack()[-5:] вызывающего, reason). Стек, снятый внутри
  отменённой задачи (cancel_stack в _narrator_finish_detached_tts._on_done),
  всегда пуст — фреймы размотаны исключением; поэтому caller_stack
  снимается снаружи, до task.cancel().
- 02.12.2026 (ТЗ «место отмены TTS»): хелпер вставлен во ВСЕ точки .cancel()
  кода плагина (grep подтверждён): agent_lifecycle._cancel_foreign_task
  (внутри call_soon_threadsafe-callback), _cancel_scene_capsule_tasks,
  _cancel_scene_memory_tasks, _cancel_consultation_tasks, _reset_runtime_state
  (planning); agent_core._interrupt_for_status_query и _progress_planning
  (timeout); agent_narrator._narrator_cancel_pending_dwell; agent_summary
  (superseded капсулы); llm_gateway._cancel_foreign_task и shutdown;
  smart_reading_pipeline (_cancel_debounce, barge-in); plugin_core (5 мест:
  loop shutdown, bridge poll timeout/stop, ocr fast loop, advance monitor).
  Прямых cancel() на _narrator_tts_inflight_task в коде по-прежнему нет —
  inflight-TTS ничем не отменяется напрямую, доигрывает (контракт 01.12).
- 01.12.2026 (ТЗ «потерянные строки»): аудит лога 20:56–20:58 — главный
  отменяющий flush-воркера: _dialogue_buffer_schedule_flush (новый кадр OCR
  отменяет flush_task; 41 строка «Флаш буфера отменён», все штатные).
  inflight-TTS отсоединена от отмены воркера: await asyncio.shield(
  asyncio.wait({tts_task})) в direct-ветке; при отмене воркера TTS доигрывает,
  пуш/метку tts_ok|tts_cancelled доставляет done-callback
  _narrator_finish_detached_tts; прерывание звука — только interrupt_audio
  ядра.
- 01.12.2026: аудит ядра F:\PR\N.E.K.O (чтение, ядро не менялось):
  proactive_bridge.py:48-53 respond→proactive, read→passive, blind→silent;
  character_runtime.py silent пропускает LLM-канал ядра (не отвечает, не
  озвучивает), chat-рендер зависит только от "chat" в visibility. Legacy
  proactive_notification с дефолтами visibility=[]/respond уводил пуш в
  ответ-канал — источник «отсебятины». Субтитры Рассказчика = v2
  visibility=["chat"] + ai_behavior="blind" (оба direct-пуша).
- 01.12.2026: _narrate_lines_core при mode=="narrator" форсирует
  pipeline="direct"; _run_scene_capsule_task берёт живой mode пульта
  (plugin._state.mode), не снимок shared; WARN при расхождении.
- 01.12.2026: trace-лог штампует локальное время с offset
  (18:13:45.123+05:00), не UTC-Z. На каждую стабильную строку нарратор
  пишет «Решение по стабильной строке» (mode/pipeline/действие) и WARN при
  расхождении mode с пультом. Авто-саундчек при явном включении
  Рассказчика/Сопровождения через galgame_set_playback_mode; из store — нет.
- 01.12.2026: трейс «Сообщение/пуш успешно доставлен» дополнен ai_behavior,
  visibility, legacy_message_type; единая строка состояния конвейера —
  _playback_state_line/_playback_pipeline_tts_addr (порт: conf → env
  NEKO_MAIN_SERVER_PORT → 48911), промежуточные помечены, итоговая в
  set_playback_mode.
- 01.12.2026: сеанс с «отсебятиной» 30.11 шёл в mode=companion,
  pipeline=agent (narrate_enter ×42). Прямой TTS подтверждён живым прогоном
  (sound_check → HTTP 200 queued, tts_ms 734). OCR-бэкенд — winocr, захват
  dxcam.
- Миграционные тесты выведены из прогона pytest (legacy_archive/migrated/),
  возвращать в прогон запрещено. При выходе pytest ядро печатает в atexit
  `ModuleNotFoundError: plugin._logging_runtime` — безвредный шум, не чинить.
- Точка входа: `plugin.plugins.galgame_plugin.plugin_core:GalgamePlugin`.
- GitHub-копия отстаёт от локальной: последний push 20.11.2026 (`6627e3a`).
  Локальные правки декабря не запушены (push делает только владелец).

## 3. Карта файлов и связей (роли подтверждены чтением кода 01.12.2026)

| Зона | Файлы | Роль (подтверждено) |
|---|---|---|
| Точка входа | plugin_core.py, plugin.toml | класс GalgamePlugin; манифест, секция [narrator] |
| Агент | agent_core.py (tick), agent_narrator.py | цикл агента; нарратор: dwell/attention/TTS/пуш |
| Сцена/буфер | agent_summary.py, agent_dialogue_buffer.py, agent_observation.py, agent_scene_*.py | капсулы сцены, накопительный буфер, наблюдение |
| Связь с ядром | agent_sync.py (_push_agent_message), plugin_entries/ | пуши в N.E.K.O через SDK push_message |
| LLM | llm_gateway.py (narrate_line, agent_reply), llm_backend.py | LLM-фильтр наррации; ответы спутницы |
| OCR/захват | ocr_manager_poll/text/runtime/capture.py, ocr_bridge_writer.py, ocr_winocr/rapidocr_backend.py, dxcam_support.py | захват → события line_observed/line_changed |
| Настройки | plugin_config_service.py, store/core.py, models/config.py | persist, overrides из store, дефолты |
| UI пульта | static/, service/, ui_api.py | веб-пульт |
| Тесты | tests/, conftest.py; архив — legacy_archive/migrated/ | контрактные проверки |

Путь текста «Рассказчик» (OCR → аудио/ядро), шаги подтверждены:
1. plugin_core.bridge_tick (plugin_core.py:3912, интервал 1 с) →
   GameLLMAgent.tick (plugin_core.py:3932; agent_core.py:204) → _observe
   (agent_observation.py:17) → _maybe_push_periodic_scene_summary (:450) →
   _maybe_schedule_scene_capsule (agent_summary.py:2607) →
   _dialogue_buffer_ingest (agent_summary.py:3214) → буфер копит строки →
   флаш (agent_dialogue_buffer.py:432/573) → _run_scene_capsule_task
   (agent_summary.py:2394) → _maybe_narrate_lines (agent_summary.py:2430;
   agent_narrator.py:354).
2. Источник строк: OcrReaderManager.tick (ocr_manager_poll.py:848) →
   _emit_line_from_ocr_text (ocr_manager_text.py:1080) → OcrBridgeWriter
   emit_line_observed / emit_line (ocr_bridge_writer.py:293/235;
   line_observed=tentative, line_changed=stable) → apply_event_to_snapshot
   (service/__init__.py:2331) → latest_snapshot.
3. pipeline=direct: _narrator_direct_tts_speak (agent_narrator.py:57) →
   POST /api/game/{game_type}/speak (шаблон :40; порт: narrator_tts_api_port →
   env NEKO_MAIN_SERVER_PORT → 48911, :44-54). LLM не участвует. Субтитры-пуш
   идут независимо от результата TTS; TTS-задача отсоединена от отмены
   воркера: await asyncio.shield(asyncio.wait({tts_task})) (agent_narrator.py
   direct-ветка; при отмене воркера done-callback доставляет пуш).
4. pipeline=agent (дефолт, plugin.toml:68): gateway.narrate_line
   (llm_gateway.py:310, очистка/EN→RU) → _push_agent_message(kind="narration",
   ai_behavior="respond") (agent_narrator.py:981-999) → plugin.push_message
   (agent_sync.py:482) → SDK ctx.push_message (ядро
   plugin/sdk/shared/core/context.py:494) → ассистент ядра сам отвечает
   и озвучивает.
5. События в ядро: v2-поля ai_behavior="respond"|"read", visibility=["chat"],
   parts (agent_sync.py:435-459) либо legacy message_type=
   "proactive_notification". Директива «Право на молчание» — только в metadata
   llm_directives (agent_summary.py:2577), в чат/TTS не идёт.
6. Изоляция narrator: scene_delta-пуш блокирован при
   narrator_scene_delta_enabled=false (дефолт, plugin.toml:92;
   agent_summary.py:2443-2489), ledger коммитится, чтобы буфер не ретраил.
   Гейт капсул: mode_allows_scene_push (service/__init__.py:3461) пускает
   только companion/choice_advisor; narrator проходит по ветке
   push_notifications (agent_summary.py:3743-3745).
7. SmartReading при активном нарраторе заглушен (D3: один владелец реплики,
   agent_lifecycle.py:421-449) — второй параллельный LLM-озвук исключён.

## 4. Открытые проблемы

- [x] Симптом «отсебятина Рассказчика»: legacy respond-пуши уводили субтитры
  в ответ-канал ядра (сеанс 30.11, companion+agent). Снято 01.12.2026:
  blind-пуши + форс direct. Живой игровой сеанс narrator+direct — проверка
  за владельцем.
- [ ] Точная механика доставки CancelledError внутрь inflight-TTS в проде
  (лог 01.12 20:57:43 / 20:58:25) изолированно не воспроизведена: shield(tts)
  по докам и в тестах отмену воркера не пропускает. Подозреваемые: повторные
  cancel() flush-задачи (call_soon_threadsafe), httpx-внутренняя отмена.
  Диагностика 02.12: каналы CANCEL с caller_stack пишутся в момент .cancel()
  во всех точках отмены — следующий живой сеанс покажет, кто именно отменял
  TTS-задачу (если кто-то).
- [ ] OCR-мусор доходит до наррации/scene_delta; LLM-фильтр возвращал вход
  без очистки (лог 30.11). Отдельная задача.

## 5. Не проверено

- Живой игровой сеанс narrator + pipeline=direct после правки изоляции
  inflight-TTS (shield(wait)): строки не должны теряться, отмены TTS —
  отсутствовать или трассироваться.
- Качество LLM-фильтра narrate_line на «правильном» входе (реальная модель).
- Фактический путь файла store на диске (ключи и persist подтверждены кодом).
- Эндпоинт ядра main_routers/game_router/runtime.py — файл ядра не читался
  (HTTP-эндпоинт подтверждён ответом 200).

## 6. Правила ведения файла

1. Обновляется в конце каждой задачи, коммитится вместе с кодом.
2. Каждое утверждение: проверено (дата + чем) либо в разделе «Не проверено».
3. Только текущее состояние. История — в git, сюда не копится.
4. Объём ≤ 150 строк, устаревшее удалять.
5. Запрещено писать «работает» без проверки (тест, лог, ручной прогон).
