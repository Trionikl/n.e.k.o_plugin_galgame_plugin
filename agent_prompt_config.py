"""Управляемый системный промпт спутницы (Режим Agent).

ТЗ 5.1-5.3: единый потокобезопасный синглтон держит актуальный системный
промпт в памяти, атомарно пишет его в файл данных плагина и применяет
изменения «на лету» — без перезапуска рантайма. Заводское значение
(``DEFAULT_AGENT_PROMPT``) восстанавливается кнопкой «Сбросить к заводскому».

Важно: это промпт, который управляет LLM-слоем самого плагина в режиме agent
(``narrate_line`` и ``agent_reply`` в ``llm_backend.py``). Системный промпт
карточки персонажа ядра N.E.K.O (финальный голосовой ответ котики) лежит
вне досягаемости плагина и здесь не меняется.
"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_AGENT_PROMPT",
    "MAX_AGENT_PROMPT_CHARS",
    "AgentPromptConfig",
    "get_agent_prompt_config",
]

# TODO(ТЗ 5.1): подставить дословный заводской текст «Незримой спутницы»
# (начальная фраза + ПРАВИЛА И АТМОСФЕРА 1–4), как только он будет закреплён
# заказчиком. Пока держим согласованную стартовую фразу и структуру правил,
# чтобы логика «is_default» и кнопка сброса работали корректно.
DEFAULT_AGENT_PROMPT = (
    "Ты — незримая спутница и хранительница главного героя, привязанная к нему.\n"
    "Ты невидима для персонажей игры, слышишь и видишь только то, что видит он, "
    "и тихо комментируешь происходящее в его голове.\n\n"
    "ПРАВИЛА И АТМОСФЕРА:\n"
    "1. Ты ведёшь тихий внутренний монолог: 1-2 короткие фразы живыми, "
    "тёплыми, слегка игривыми словами.\n"
    "2. Ты не вмешиваешься в сюжет, не даёшь герою советов по игре и не "
    "комментируешь механику.\n"
    "3. Тональность — заботливая, ласковая, с лёгким чувством юмора; без "
    "приторности и без пошлости.\n"
    "4. Отвечаешь строго на языке, на котором ведётся текущий диалог игры, "
    "если он отличается от русского — кратко и по сути."
)

# Ограничение размера пользовательского промпта (ТЗ 5.2): не даёт случайно
# утащить гигантский текст в каждый LLM-запрос.
MAX_AGENT_PROMPT_CHARS = 8000

_DEFAULT_FILE_NAME = "agent_prompt.txt"


class AgentPromptConfig:
    """Потокобезопасный синглтон текста системного промпта.

    ``_value`` — актуальный текст в памяти (единственный источник правды для
    LLM-вызовов). ``_path`` — файл в data-dir плагина, куда текст пишется
    атомарно. ``initialize()`` поднимается из файла при старте плагина.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._value: str = DEFAULT_AGENT_PROMPT
        self._path: Path | None = None

    # -- lifecycle ---------------------------------------------------------
    def initialize(self, path: "Path | str") -> None:
        """Привязать файл хранения и подтянуть сохранённый промпт.

        Пустой/битый/отсутствующий файл -> заводское значение. Вызывается
        один раз при запуске плагина (после построения data-dir).
        """
        with self._lock:
            try:
                self._path = Path(str(path)).expanduser() if path else None
            except (TypeError, ValueError):
                self._path = None
            if self._path is None:
                # data-dir недоступен (например, лёгкий тестовый фасад):
                # работаем чисто in-memory, файл не трогаем.
                return
            loaded = self._read_file_unlocked()
            self._value = loaded if loaded else DEFAULT_AGENT_PROMPT

    # -- read --------------------------------------------------------------
    def get(self) -> str:
        with self._lock:
            return self._value

    def is_default(self) -> bool:
        with self._lock:
            return self._value.strip() == DEFAULT_AGENT_PROMPT.strip()

    def get_path(self) -> "Path | None":
        with self._lock:
            return self._path

    # -- write -------------------------------------------------------------
    def set(self, text: "str | Any") -> str:
        """Валидировать, сохранить в память и атомарно записать файл.

        Возвращает нормализованный текст. Бросает ``ValueError`` при пустом
        вводе, ``RuntimeError`` при ошибке записи на диск (в этом случае
        память НЕ меняется — вызывающий код откатывается на своё усмотрение).
        """
        normalized = self._normalize(text)
        with self._lock:
            if self._path is not None:
                # Атомарная запись на диск ПЕРЕД сменой памяти: при ошибке
                # файл остаётся прежним, память тоже (чистый откат).
                self._write_file_unlocked(normalized)
            self._value = normalized
            return normalized

    def reset(self) -> str:
        """Вернуть заводское значение и перезаписать файл."""
        with self._lock:
            if self._path is not None:
                self._write_file_unlocked(DEFAULT_AGENT_PROMPT)
            self._value = DEFAULT_AGENT_PROMPT
            return self._value

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _normalize(text: "str | Any") -> str:
        value = str(text or "").strip()
        if not value:
            raise ValueError("agent prompt must not be empty")
        if len(value) > MAX_AGENT_PROMPT_CHARS:
            raise ValueError(
                f"agent prompt too long: {len(value)} > {MAX_AGENT_PROMPT_CHARS}"
            )
        return value

    def _read_file_unlocked(self) -> str:
        if self._path is None or not self._path.exists():
            return ""
        try:
            raw = self._path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""
        text = raw.strip()
        return text if text else ""

    def _write_file_unlocked(self, text: str) -> None:
        if self._path is None:
            return
        directory = self._path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
            # Атомарная запись: tmp в той же директории + os.replace.
            fd, tmp_name = tempfile.mkstemp(
                dir=str(directory),
                prefix=self._path.name + ".",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(text)
                os.replace(tmp_name, self._path)
            finally:
                if os.path.exists(tmp_name):
                    try:
                        os.remove(tmp_name)
                    except OSError:
                        pass
        except OSError as exc:
            raise RuntimeError(f"failed to write agent prompt file: {exc}") from exc


# -- module-level singleton ------------------------------------------------
_AGENT_PROMPT_CONFIG: "AgentPromptConfig | None" = None
_AGENT_PROMPT_CONFIG_LOCK = threading.Lock()


def get_agent_prompt_config() -> AgentPromptConfig:
    """Ленивый синглтон. Позволяет LLM-слою читать промпт без хранения ссылки
    на плагин."""
    global _AGENT_PROMPT_CONFIG
    if _AGENT_PROMPT_CONFIG is None:
        with _AGENT_PROMPT_CONFIG_LOCK:
            if _AGENT_PROMPT_CONFIG is None:
                _AGENT_PROMPT_CONFIG = AgentPromptConfig()
    return _AGENT_PROMPT_CONFIG


def _reset_singleton_for_tests() -> None:
    """Тестовый сброс синглтона."""
    global _AGENT_PROMPT_CONFIG
    with _AGENT_PROMPT_CONFIG_LOCK:
        _AGENT_PROMPT_CONFIG = AgentPromptConfig()
