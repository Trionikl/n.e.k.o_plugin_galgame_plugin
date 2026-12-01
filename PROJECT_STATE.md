# PROJECT_STATE.md — фактическое состояние плагина

Обновлено: 01.12.2026 (ТЗ «Изоляция Рассказчика + прозрачность лога»: правки
кода п.1-7 + аудит ядра п.0). Правило: код — источник истины. При расхождении
этого файла с кодом верить коду, файл исправить. Здесь только проверенные
факты; гипотезы живут в разделе 4 и фактами не считаются.

## 1. Целевой контракт режимов (требование владельца, НЕ описание кода)

- «Рассказчик»: экран → OCR → очистка → TTS. Без LLM, без реплик от себя,
  без диалоговых событий в ядро. Текст игры просто звучит.
- «Спутница»: экран → OCR → буфер → правило внимания → LLM → ответ голосом/в чат.
- Правка одного режима не должна ломать другой.

## 2. Проверенные факты

- 01.12.2026: `pytest tests/ -q` → 115 passed (113 старых, из них 3 обновлены
  под новые контракты с разрешения владельца, + 2 новых контрактных).
- 01.12.2026: аудит ядра F:\PR\N.E.K.O (чтение, ядро не менялось) — обработка
  push_message: proactive_bridge.py:48-53 `_resolve_delivery_mode`:
  respond→"proactive", read→"passive", **blind→"silent"**;
  character_runtime.py:1529-1530 форс-гвард blind→silent, :1619-1623 при
  silent LLM-канал ядра полностью пропущен (не отвечает, не озвучивает);
  chat-рендер (:1423-1428) зависит только от "chat" в visibility.
  Legacy message_type="proactive_notification" (push_message_schema.py:
  237-241 DeprecationWarning) сам ничего не синтезирует, но его дефолты
  перевода visibility=[]/ai_behavior="respond" (:65-66) уводили пуш с
  content в respond-канал — источник «отсебятины». Вывод: субтитры Рассказчика
  = v2 visibility=["chat"] + ai_behavior="blind".
- 01.12.2026: оба direct-пуша субтитров (agent_narrator.py: основная ветка и
  _narrator_finish_detached_tts) переведены на v2: visibility=["chat"],
  ai_behavior="blind". Legacy proactive_notification из direct-ветки уходит.
- 01.12.2026: _narrate_lines_core при mode=="narrator" форсирует
  pipeline="direct" независимо от tts_output_pipeline (локальная переменная,
  конфиг не меняется; trace «pipeline forced direct»).
- 01.12.2026: _run_scene_capsule_task берёт живой mode пульта
  (plugin._state.mode), а не снимок shared из буфера (гонка режима:
  shared подменяется копией с живым mode + WARN-строка при расхождении).
- 01.12.2026: trace-лог штампует локальное время с offset
  (18:13:45.123+05:00), не UTC-Z (trace_log.py _format_line; docstring
  обновлён; парсеров старого штампа «Z» от trace-лога в коде нет —
  fromisoformat-парсеры других штампов не задеты).
- 01.12.2026: прозрачность лога — после каждой смены режима (galgame_set_mode)
  и канала озвучки (galgame_set_tts_pipeline) пишется итоговая строка
  состояния: mode, pipeline, адрес TTS, capture, алгоритм спутницы. На каждую
  стабильную строку нарратор пишет «Решение по стабильной строке»
  (mode/pipeline/действие) и WARN при расхождении фактического mode с mode
  пульта. Причины дропов (dwell/skip_gap/гейты/capture paused) уже
  логировались ранее — сохранены.
- 01.12.2026: авто-саундчек при явном включении Рассказчика/Сопровождения
  через galgame_set_playback_mode (после успешного применения плана; фразы
  «Рассказчик активен» / «Сопровождение активно» через
  play_sound_check_phrase). При восстановлении из store саундчека нет
  (плагин вызывает _set_runtime_from_store, не entry). Заменяет D1 от
  27.11.2026 (решение владельца в ТЗ 01.12); ручная кнопка
  galgame_sound_check осталась.
- 01.12.2026: разбор static/galgame_trace.log (1054 строки, 30.11 21:51 —
  01.12 10:40). Сеанс с «отсебятиной» (30.11 21:52–22:14) шёл в
  mode=companion, pipeline=agent: narrate_enter ×42 (все pipeline=agent),
  narration pushed ×3 «pipeline=agent mode=companion» (строки 29/457/690).
- 01.12.2026: прямой TTS подтверждён живым прогоном: sound_check 10:00:23 →
  POST http://127.0.0.1:48911/api/game/galgame/speak → HTTP 200 queued,
  tts_ms 734 (строки 1026-1027 лога).
- 01.12.2026: активный OCR-бэкенд на машине владельца — winocr, захват dxcam
  (строка 1028 лога).
- Миграционные тесты выведены из прогона pytest, лежат в `legacy_archive/migrated/`.
  Возвращать их в прогон запрещено.
- При выходе pytest ядро N.E.K.O печатает в atexit `ModuleNotFoundError:
  plugin._logging_runtime`. Безвредный шум teardown. НЕ чинить — ядро не трогаем.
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
   идут независимо от результата TTS; вызов изолирован asyncio.shield (:805).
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

- [x] Симптом «отсебятина Рассказчика» (подтверждён владельцем): причина —
  legacy proactive_notification пуш с дефолтами respond/visibility=[] уводил
  субтитры в ответ-канал ядра; в сеансе 30.11 отсебятина шла в
  mode=companion+pipeline=agent (narrate_enter ×42, narration pushed ×3,
  respond-пуши и scene_delta провоцировали ассистента). Снято 01.12.2026:
  direct-ветка шлёт v2 blind-пуши (ядро молчит), narrator форсирует direct
  (LLM ядра не участвует). Живой игровой сеанс narrator+direct — финальная
  проверка за владельцем.
- [ ] OCR-мусор («Диван Подвал Обновить Сохранить как Печать…», строка 763
  лога 30.11) доходит до наррации/scene_delta; LLM-фильтр возвращал вход без
  очистки (строки 26-27, 455: response == input). Отдельная задача.

## 5. Не проверено

- Живой игровой сеанс в связке narrator + pipeline=direct (сам direct-вызов
  подтверждён HTTP 200 01.12, но это был sound_check, не дубляж игры).
- Качество LLM-фильтра narrate_line: в логе 30.11 он возвращал вход без
  очистки OCR-мусора (строки 26-27, 455) — реакция фильтра на «правильный»
  вход не проверена тестами реальной модели.
- Фактический путь файла store на диске (ключи и persist подтверждены кодом:
  plugin_config_service.py:169, store/core.py:237-316, plugin_core.py:2968-3136).
- Эндпоинт ядра main_routers/game_router/runtime.py — файл ядра не читался
  (ссылка из комментария agent_narrator.py:35-39; сам HTTP-эндпоинт
  подтверждён ответом 200).

## 6. Правила ведения файла

1. Обновляется в конце каждой задачи, коммитится вместе с кодом.
2. Каждое утверждение: проверено (дата + чем) либо в разделе «Не проверено».
3. Только текущее состояние. История — в git, сюда не копится.
4. Объём ≤ 150 строк, устаревшее удалять.
5. Запрещено писать «работает» без проверки (тест, лог, ручной прогон).
