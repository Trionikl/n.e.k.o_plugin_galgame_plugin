from __future__ import annotations

import asyncio
import logging
import re
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Protocol

from plugin.sdk.plugin import SdkError
from utils.config_manager import get_config_manager
from utils.file_utils import robust_json_loads
from utils.llm_client import create_chat_llm_async
from utils.token_tracker import set_call_type

from .context_tokens import truncate_tokens_heuristic
from .llm_prompts import build_prompt_messages_with_metadata, get_agent_prompt_override

if TYPE_CHECKING:
    from utils.llm_client import ChatOpenAI

_ALLOWED_OPERATIONS = frozenset(
    {"explain_line", "summarize_scene", "suggest_choice", "agent_reply", "narrate_line"}
)
_EXPLAIN_EVIDENCE_TYPES = frozenset({"current_line", "history_line", "choice"})
_KEY_POINT_TYPES = frozenset({"plot", "emotion", "decision", "reveal", "objective"})
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.DOTALL)
_JSON_CORRECTION_MAX_ATTEMPTS = 1
_JSON_CORRECTION_BAD_OUTPUT_MAX_TOKENS = 6000
_JSON_CORRECTION_ERROR_MAX_TOKENS = 300
_LLM_CALL_MAX_ATTEMPTS = 3
_LLM_CALL_RETRY_BASE_DELAY_SECONDS = 0.25
_PROMPT_METADATA: ContextVar[dict[str, Any] | None] = ContextVar(
    "galgame_prompt_metadata",
    default=None,
)
# Порядок фолбэков ролей LLM: именованная роль → основные роли хоста N.E.K.O
# (conversation — базовая «диалоговая» модель, к которой все слоты хоста
# в итоге сводятся). Никогда не хардкодим имена моделей — только роли,
# потому что конкретную модель задаёт пользователь в настройках рантайма.
_ROLE_FALLBACK_CHAIN: dict[str, tuple[str, ...]] = {
    "correction": ("correction", "agent", "summary", "conversation"),
    "summary": ("summary", "agent", "conversation"),
    "agent": ("agent", "conversation"),
    "conversation": ("conversation",),
}


class LoggerLike(Protocol):
    def debug(self, *args: Any, **kwargs: Any) -> Any: ...

    def warning(self, *args: Any, **kwargs: Any) -> Any: ...

    def error(self, *args: Any, **kwargs: Any) -> Any: ...


def _as_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _as_dict(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _strip_code_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        return _CODE_FENCE_RE.sub("", text).strip()
    return text


def _is_ocr_input_echo(text: str, joined_input: str) -> bool:
    """True, если модель вернула эхо OCR-входа (процитировала user-сообщение)."""
    def _norm(value: str) -> str:
        return re.sub(r"\s+", "", str(value or "")).lower()
    if not joined_input:
        return False
    return _norm(text) == _norm(joined_input)


def _bounded_prompt_text(value: object, *, max_tokens: int) -> str:
    text = _as_str(value, str(value))
    return truncate_tokens_heuristic(
        text,
        max_tokens,
        notice_template="\n...[truncated {omitted} chars]",
    )


def _api_key_cache_fingerprint(api_key: str) -> str:
    if not api_key:
        return ""
    return f"k:{hash(api_key) & 0xFFFFFFFF:08x}"


def _model_supports_vision(model: str) -> bool:
    normalized = str(model or "").strip().lower()
    if not normalized:
        return False
    return any(
        marker in normalized
        for marker in (
            "gpt-4o",
            "gpt-4.1",
            "gpt-4.5",
            "gpt-5",
            "vision",
            "vl",
            "qwen2.5-vl",
            "qwen-vl",
            "gemini",
            "claude-3",
            "claude-4",
        )
    )


def _api_config_supports_vision(api_config: dict[str, Any], model: str) -> bool:
    if "supports_vision" in api_config:
        return bool(api_config.get("supports_vision"))
    return _model_supports_vision(model)


def _message_has_image_content(message: dict[str, Any]) -> bool:
    content = message.get("content")
    if not isinstance(content, list):
        return False
    return any(isinstance(item, dict) and item.get("type") == "image_url" for item in content)


def _strip_image_content(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stripped: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            stripped.append(dict(message))
            continue
        text_parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        next_message = dict(message)
        next_message["content"] = "\n".join(part for part in text_parts if part).strip()
        stripped.append(next_message)
    return stripped


def _attach_vision_image_if_requested(
    messages: list[dict[str, Any]],
    context: dict[str, Any],
) -> list[dict[str, Any]]:
    if not bool(context.get("vision_enabled")):
        return messages
    image_base64 = str(
        context.get("vision_image_base64") or context.get("screen_image_base64") or ""
    ).strip()
    if not image_base64:
        return messages
    image_url = (
        image_base64
        if image_base64.startswith("data:image/")
        else f"data:image/png;base64,{image_base64}"
    )
    detail = str(context.get("vision_detail") or "low").strip().lower()
    if detail not in {"low", "high", "auto"}:
        detail = "low"
    result = [dict(message) for message in messages]
    for index in range(len(result) - 1, -1, -1):
        if str(result[index].get("role") or "") != "user":
            continue
        result[index]["content"] = [
            {"type": "text", "text": str(result[index].get("content") or "")},
            {
                "type": "image_url",
                "image_url": {
                    "url": image_url,
                    "detail": detail,
                },
            },
        ]
        return result
    return result


class GalgameLLMBackend:
    def __init__(self, logger: LoggerLike, config: Any = None) -> None:
        self._logger = logger
        self._config = config
        self._llm_cache: dict[tuple[Any, ...], ChatOpenAI] = {}
        self._llm_cache_loop: asyncio.AbstractEventLoop | None = None
        self._llm_cache_lock: asyncio.Lock | None = None

    def _ensure_loop_affinity(self) -> None:
        loop = asyncio.get_running_loop()
        if self._llm_cache_loop is loop and self._llm_cache_lock is not None:
            return
        if self._llm_cache_loop is not None and self._llm_cache_loop is not loop:
            self._drop_loop_bound_cache(previous_loop=self._llm_cache_loop)
        self._llm_cache_loop = loop
        self._llm_cache_lock = asyncio.Lock()

    def _cache_lock(self) -> asyncio.Lock:
        self._ensure_loop_affinity()
        assert self._llm_cache_lock is not None
        return self._llm_cache_lock

    def _drop_loop_bound_cache(
        self,
        *,
        previous_loop: asyncio.AbstractEventLoop,
    ) -> None:
        llms = list(self._llm_cache.values())
        self._llm_cache.clear()
        if not llms:
            return
        if previous_loop.is_closed():
            for llm in llms:
                close = getattr(llm, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            return
        for llm in llms:
            try:
                previous_loop.call_soon_threadsafe(
                    lambda current=llm: previous_loop.create_task(
                        self._close_llm_client(current, reason="loop switch")
                    )
                )
            except RuntimeError:
                close = getattr(llm, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass

    async def _close_llm_client(self, llm: ChatOpenAI, *, reason: str) -> None:
        try:
            await llm.aclose()
        except Exception as exc:
            try:
                self._logger.warning(
                    "galgame LLM client close failed during {}: {}",
                    reason,
                    exc,
                )
            except Exception:
                pass

    def invalidate_llm_cache(self, *, reason: str = "config_changed") -> None:
        """Сбросить кэш клиентов LLM (при смене настроек в рантайме).

        Дешёвая синхронная операция: просто выгнать из ``self._llm_cache`` и
        запланировать закрытие открытых клиентов. Клиенты создаются заново по
        следующему вызову, поэтому после изменения модели/endpoint в
        ``config_manager`` старые соединения не «застревают» в памяти.

        Метод намеренно не требует активного event loop (в отличие от
        ``shutdown``), чтобы его можно было вызывать из ``LLMGateway.
        update_config`` до того, как цикл текущего тика переподвяжет lock.
        Аккуратность по loop-affinity повторяет логику ``_drop_loop_bound_cache``:
        закрытие клиента делается по «его» циклу, а не по чужому.
        """
        cached = list(self._llm_cache.values())
        self._llm_cache.clear()
        loop = self._llm_cache_loop
        if not cached:
            return
        if loop is None or loop.is_closed():
            for llm in cached:
                close = getattr(llm, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            return
        for llm in cached:
            try:
                loop.call_soon_threadsafe(
                    lambda current=llm: loop.create_task(
                        self._close_llm_client(current, reason=reason)
                    )
                )
            except RuntimeError:
                close = getattr(llm, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        try:
            self._logger.warning(
                "galgame LLM client cache invalidated ({}): closed {} client(s)",
                reason,
                len(cached),
            )
        except Exception:
            pass

    def consume_prompt_metadata(self) -> dict[str, Any]:
        metadata = _PROMPT_METADATA.get()
        _PROMPT_METADATA.set(None)
        return dict(metadata) if isinstance(metadata, dict) else {}

    async def shutdown(self) -> None:
        async with self._cache_lock():
            llms = list(self._llm_cache.values())
            self._llm_cache.clear()
        for llm in llms:
            await self._close_llm_client(llm, reason="shutdown")

    async def invoke(
        self,
        *,
        operation: str,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        if operation not in _ALLOWED_OPERATIONS:
            raise SdkError(f"unsupported operation: {operation!r}")
        if not isinstance(context, dict):
            raise SdkError("context must be an object")
        return await self._invoke_operation(operation, dict(context))

    async def _invoke_operation(
        self,
        operation: str,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        # ТЗ 28.11.2026: эвфемизация NSFW-текста перед сторонним шлюзом.
        # Санитайзер возвращает копию, исходный контекст не мутируется.
        if bool(getattr(self._config, "llm_sanitize_nsfw_enabled", True)):
            try:
                from .llm_text_sanitizer import sanitize_llm_context

                context = sanitize_llm_context(context)
            except Exception:
                pass
        messages = _attach_vision_image_if_requested(
            self._build_messages(operation, context),
            context,
        )
        if operation == "narrate_line":
            return await self._invoke_narrate_line(messages=messages, context=context)
        raw_text = await self._invoke_json_with_correction(
            operation=operation,
            messages=messages,
        )
        parsed = self._parse_json_object(raw_text)
        return self._normalize_result(operation, parsed, context)

    async def _invoke_narrate_line(
        self,
        *,
        messages: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """narrate_line: JSON-контракт с мягким фолбэком на голый текст.

        Кастомный промпт спутницы просит 1-2 предложения текстом; маленькая
        модель часто игнорирует JSON-суффикс. Вместо correction-запроса и
        деградации до эха OCR-входа принимаем текстовый ответ как наррацию.
        Чистое эхо входа (модель процитировала user-сообщение) -> пустая
        наррация: agent_narrator молча пропустит реплику (empty-drop).
        """
        raw_text = await self._call_model(operation="narrate_line", messages=messages)
        try:
            parsed = self._parse_json_object(raw_text)
            return self._normalize_result("narrate_line", parsed, context)
        except SdkError:
            pass
        joined_input = "\n".join(
            str(item) for item in list(context.get("lines") or [])
        ).strip()
        text = _strip_code_fences(str(raw_text or "")).strip()
        if text.startswith("Raw OCR dialogue box text:"):
            text = text.split(":", 1)[1].strip()
        if text and _is_ocr_input_echo(text, joined_input):
            return {"narration": ""}
        if text:
            return {"narration": text[:2000]}
        raise SdkError("narrate_line produced empty output")

    async def _invoke_json_with_correction(
        self,
        *,
        operation: str,
        messages: list[dict[str, Any]],
    ) -> str:
        raw_text = await self._call_model(
            operation=operation,
            messages=messages,
        )
        last_error: SdkError | None = None
        for attempt in range(_JSON_CORRECTION_MAX_ATTEMPTS + 1):
            try:
                self._parse_json_object(raw_text)
                return raw_text
            except SdkError as exc:
                last_error = exc
                if attempt >= _JSON_CORRECTION_MAX_ATTEMPTS:
                    break

            correction_messages = self._build_json_correction_messages(
                operation=operation,
                messages=messages,
                bad_output=raw_text,
                parse_error=last_error,
                attempt=attempt + 1,
                max_attempts=_JSON_CORRECTION_MAX_ATTEMPTS,
            )
            raw_text = await self._call_model(
                operation=operation,
                messages=correction_messages,
                tier="correction",
            )

        raise SdkError(
            "llm result is not valid json object after "
            f"{_JSON_CORRECTION_MAX_ATTEMPTS} correction attempt(s): {last_error}"
        )

    def _build_json_correction_messages(
        self,
        *,
        operation: str,
        messages: list[dict[str, Any]],
        bad_output: object,
        parse_error: object,
        attempt: int,
        max_attempts: int,
    ) -> list[dict[str, Any]]:
        if operation not in _ALLOWED_OPERATIONS:
            raise SdkError(f"unsupported operation: {operation!r}")
        bounded_bad_output = _bounded_prompt_text(
            bad_output,
            max_tokens=_JSON_CORRECTION_BAD_OUTPUT_MAX_TOKENS,
        )
        bounded_error = _bounded_prompt_text(
            parse_error,
            max_tokens=_JSON_CORRECTION_ERROR_MAX_TOKENS,
        )
        correction_messages = list(messages)
        correction_messages.append({"role": "assistant", "content": bounded_bad_output})
        correction_messages.append(
            {
                "role": "user",
                "content": (
                    f"JSON correction attempt {attempt}/{max_attempts}, operation={operation}.\n"
                    f"Parse error: {bounded_error}\n"
                    "Your last response was not a valid JSON object. "
                    "Reply with ONLY a valid JSON object — "
                    "no markdown, no explanation, no extra text."
                ),
            }
        )
        return correction_messages

    def _resolve_model_api_config(self, model_role: str) -> dict[str, Any]:
        """Вернуть API-конфиг модели для роли с динамическим фолбэком.

        Берёт конфиг именованной роли (``summary`` / ``correction`` / ``agent``).
        Если роль не заполнена (нет ``base_url`` или ``model`` — например, в
        рантайме для неё не назначили отдельную модель), спускается по цепочке
        ``_ROLE_FALLBACK_CHAIN`` к основной активной модели (``agent`` /
        ``conversation``), вместо того чтобы упасть с ``missing configured``
        или пойти по несуществующему эндпоинту.

        Никогда не хардкодим имена моделей: здесь только роли, а конкретную
        модель/endpoint отдаёт ``config_manager`` хоста N.E.K.O.
        """
        chain = _ROLE_FALLBACK_CHAIN.get(model_role)
        if chain is None:
            chain = (model_role,)
        config_manager = get_config_manager()
        last_config: dict[str, Any] = {}
        for role in chain:
            try:
                api_config = config_manager.get_model_api_config(role)
            except Exception:
                # Неизвестная/битая роль в этом хосте — пропустить и идти дальше
                # по цепочке, не ломая весь вызов.
                continue
            if not isinstance(api_config, dict):
                continue
            base_url = _as_str(api_config.get("base_url")).strip()
            model = _as_str(api_config.get("model")).strip()
            if base_url and model:
                if role != model_role:
                    self._log_role_fallback(requested=model_role, resolved=role)
                return dict(api_config)
            last_config = dict(api_config)
        return last_config

    def _log_role_fallback(self, *, requested: str, resolved: str) -> None:
        try:
            from .trace_log import trace as _trace_log_write

            _trace_log_write(
                "LLM",
                f"LLM-фолбэк роли: {requested} -> {resolved}",
                {"requested_role": requested, "resolved_role": resolved},
            )
        except Exception:
            pass

    async def _call_model(
        self,
        *,
        operation: str,
        messages: list[dict[str, Any]],
        tier: str | None = None,
    ) -> str:
        model_role = tier or ("agent" if operation == "agent_reply" else "summary")
        api_config = self._resolve_model_api_config(model_role)
        base_url = _as_str(api_config.get("base_url")).strip()
        model = _as_str(api_config.get("model")).strip()
        api_key = _as_str(api_config.get("api_key")).strip()
        provider_type = api_config.get("provider_type")
        if not base_url or not model:
            raise SdkError(f"missing configured {model_role} model")
        if any(_message_has_image_content(message) for message in messages) and not bool(
            _api_config_supports_vision(api_config, model)
        ):
            messages = _strip_image_content(messages)

        cfg = self._config
        if operation == "agent_reply":
            max_completion_tokens = int(getattr(cfg, "llm_max_tokens_agent_reply", 900) if cfg else 900)
        else:
            max_completion_tokens = int(getattr(cfg, "llm_max_tokens_default", 1200) if cfg else 1200)
        cache_key = (
            model_role,
            base_url,
            _api_key_cache_fingerprint(api_key),
            model,
            max_completion_tokens,
            provider_type,
        )
        llm = await self._get_or_create_llm(
            cache_key=cache_key,
            model=model,
            base_url=base_url,
            api_key=api_key,
            max_completion_tokens=max_completion_tokens,
            provider_type=provider_type,
        )
        try:
            from .trace_log import trace as _trace_log_write

            _trace_log_write(
                "LLM",
                f"LLM-инференс старт: {operation} (tier={model_role or 'default'})",
                {
                    "operation": operation,
                    "model": model,
                    "base_url": base_url[:120],
                    "provider_type": str(provider_type or ""),
                    "max_completion_tokens": max_completion_tokens,
                },
            )
        except Exception:
            pass
        call_started = time.monotonic()
        raw = await self._invoke_llm_with_retry(
            model_role=model_role,
            llm=llm,
            messages=messages,
        )
        try:
            from .trace_log import trace as _trace_log_write

            # ТЗ 28.11 UI3: ответ LLM пишем в LLM_RESP с HTTP-статусом,
            # если он доступен в response_metadata (LangChain AIMessage).
            _trace_log_write(
                "LLM_RESP",
                f"LLM-ответ получен: {operation} (tier={model_role or 'default'})",
                {
                    "operation": operation,
                    "model": model,
                    "inference_ms": round((time.monotonic() - call_started) * 1000.0, 1),
                    "out_chars": len(str(raw or "")),
                },
            )
        except Exception:
            pass
        return raw

    async def _invoke_llm_with_retry(
        self,
        *,
        model_role: str,
        llm: ChatOpenAI,
        messages: list[dict[str, Any]],
    ) -> str:
        ainvoke = getattr(llm, "ainvoke", None)
        last_exc: Exception | None = None
        for attempt in range(_LLM_CALL_MAX_ATTEMPTS):
            try:
                set_call_type(model_role if model_role in {"agent", "correction"} else "summary")
                if callable(ainvoke):
                    response = await ainvoke(messages)
                else:
                    response = await asyncio.to_thread(llm.invoke, messages)
                return _as_str(getattr(response, "content", ""), str(response))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                # ТЗ 28.11 UI3: каждая неудачная попытка LLM-вызова пишется
                # в trace (LLM_ERR) — таймауты, сетевые сбои, HTTP-ошибки.
                try:
                    from .trace_log import trace as _trace_err_log

                    is_timeout = isinstance(
                        exc, (asyncio.TimeoutError, TimeoutError),
                    )
                    _trace_err_log(
                        "LLM_ERR",
                        (
                            "Сетевой таймаут LLM"
                            if is_timeout
                            else f"LLM-запрос упал (попытка {attempt + 1}/{_LLM_CALL_MAX_ATTEMPTS})"
                        ),
                        {
                            "operation": model_role,
                            "attempt": attempt + 1,
                            "max_attempts": _LLM_CALL_MAX_ATTEMPTS,
                            "error_type": type(exc).__name__,
                            "message": str(exc)[:200],
                        },
                    )
                except Exception:
                    pass
                if attempt >= _LLM_CALL_MAX_ATTEMPTS - 1:
                    raise
                delay = _LLM_CALL_RETRY_BASE_DELAY_SECONDS * (2 ** attempt)
                try:
                    self._logger.warning(
                        "galgame LLM {} call failed; retrying {}/{} after {:.2f}s: {}",
                        model_role,
                        attempt + 1,
                        _LLM_CALL_MAX_ATTEMPTS,
                        delay,
                        exc,
                    )
                except Exception:
                    logging.getLogger(__name__).warning(
                        "galgame logger.warning failed during LLM retry logging",
                        exc_info=True,
                    )
                await asyncio.sleep(delay)
        raise last_exc or RuntimeError("galgame LLM call failed")

    async def _get_or_create_llm(
        self,
        *,
        cache_key: tuple[Any, ...],
        model: str,
        base_url: str,
        api_key: str,
        max_completion_tokens: int,
        provider_type: str | None = None,
    ) -> ChatOpenAI:
        async with self._cache_lock():
            cached = self._llm_cache.get(cache_key)
            if cached is not None:
                return cached
            llm = await create_chat_llm_async(
                model=model,
                base_url=base_url,
                api_key=api_key,
                max_completion_tokens=max_completion_tokens,
                timeout=float(getattr(self._config, "llm_call_timeout_seconds", 30.0) or 30.0) + 0.5,
                provider_type=provider_type,
            )
            self._llm_cache[cache_key] = llm
            return llm

    def _build_messages(
        self,
        operation: str,
        context: dict[str, Any],
    ) -> list[dict[str, str]]:
        if operation == "narrate_line":
            lines = list(context.get("lines") or [])
            joined = "\n".join(str(item) for item in lines)
            if bool(context.get("glance")):
                # GLANCE (Слой 2 вероятностного внимания): требуем очень
                # короткую живую фразу — поверх любых других инструкций.
                joined += (
                    "\n(Требование режима GLANCE: ответь одной очень короткой "
                    "живой фразой — не больше 10–15 слов.)"
                )
            return [
                {
                    "role": "system",
                    "content": self._narrate_line_system_prompt(),
                },
                {
                    "role": "user",
                    "content": f"Raw OCR dialogue box text:\n{joined}",
                },
            ]
        result = build_prompt_messages_with_metadata(operation, context, self._config)
        _PROMPT_METADATA.set(dict(result.metadata))
        return result.messages

    def _narrate_line_system_prompt(self) -> str:
        """ТЗ 5: системный промпт операции narrate_line (хот-релоад).

        При активном кастомном промпте спутницы (user-configured, != default)
        он ЗАМЕНЯЕТ встроенную TTS-нарраторскую инструкцию: именно этот вызов
        в режиме agent формирует речь спутницы. JSON-контракт парсера
        (ключ "narration") сохраняем служебным суффиксом, чтобы разбор
        результата не сломался. Без кастомного промпта — исходная
        инструкция.
        """
        override = get_agent_prompt_override()
        try:
            from .trace_log import trace as _trace_log_write

            _trace_log_write(
                "LLM",
                "narrate_line system prompt: "
                f"{'custom' if override else 'default'} "
                f"(chars={len(override) if override else 0})",
                {"prompt_source": "custom" if override else "default"},
            )
        except Exception:
            pass
        if override:
            return (
                f"{override}\n\n"
                "Output MUST be a JSON object with a single key \"narration\" whose "
                "value is the speech-ready line (possibly empty). No markdown, "
                "no code fences, no extra keys."
            )
        return (
            "You are a Galgame dialogue TTS narrator. You receive raw OCR text "
            "captured from a visual-novel dialogue box. Your job is to produce a "
            "single line of CLEAN, SPEECH-READY dialogue for a text-to-speech "
            "engine.\n\n"
            "Rules:\n"
            "1. DROP UI and system noise entirely. Never narrate menu buttons or "
            "static chrome such as: Save, Load, Config, Settings, Auto, Skip, "
            "History/Log, Backlog, Continue, Start, Volume, Name, dialogue-number "
            "indicators, progress bars, watermark, or any short isolated "
            "one/two-word button label that is clearly a UI element rather than a "
            "character's speech.\n"
            "2. Keep ONLY the actual spoken dialogue of the character(s). If the "
            "input contains both a UI line and a real dialogue line, return only "
            "the dialogue line.\n"
            "3. If the dialogue is in ENGLISH (or any non-Russian language), "
            "translate it into natural, lively, colloquial Russian that a "
            "character would actually say. Keep tone, emotion and meaning. Do not "
            "add a speaker name, commentary, quotation marks, markdown or "
            "parentheses.\n"
            "4. If the dialogue is already in Russian, return it verbatim (trim "
            "leading/trailing whitespace and stray brackets), do not paraphrase.\n"
            "5. If there is no real dialogue at all (only UI noise or empty "
            "input), return an empty string for 'narration'.\n"
            "6. RIGHT TO SILENCE: if the line is mundane, routine, or carries no "
            "emotional trigger (background chatter, menus of daily life, plain "
            "exposition), return exactly the marker [PASS] as the 'narration' "
            "value. Staying silent on a mundane line is a valid and correct "
            "answer; do not force a comment.\n\n"
            "Output MUST be a JSON object with a single key \"narration\" whose "
            "value is the clean, speech-ready string (possibly the marker [PASS]). "
            "No markdown, no code fences, no extra keys."
        )

    def _parse_json_object(self, raw_text: str) -> dict[str, Any]:
        text = _strip_code_fences(raw_text)
        try:
            parsed = robust_json_loads(text)
        except Exception:
            match = re.search(r"\{[\s\S]*\}", text)
            if not match:
                raise SdkError("llm result is not valid json object")
            try:
                parsed = robust_json_loads(match.group(0))
            except Exception as exc:
                raise SdkError(f"llm result is not valid json object: {exc}") from exc
        if not isinstance(parsed, dict):
            raise SdkError("llm result must be a json object")
        return dict(parsed)

    def _normalize_result(
        self,
        operation: str,
        raw: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        if operation == "explain_line":
            return self._normalize_explain(raw)
        if operation == "summarize_scene":
            return self._normalize_summarize(raw)
        if operation == "suggest_choice":
            return self._normalize_suggest(raw, context)
        if operation == "narrate_line":
            narration = str(raw.get("narration") or "").strip()
            return {"narration": narration}
        return self._normalize_agent_reply(raw)

    def _normalize_explain(self, raw: dict[str, Any]) -> dict[str, Any]:
        explanation = _as_str(raw.get("explanation")).strip()
        if not explanation:
            raise SdkError("missing explanation")
        evidence_items = raw.get("evidence")
        if not isinstance(evidence_items, list):
            raise SdkError("evidence must be array")

        evidence: list[dict[str, Any]] = []
        for item in evidence_items:
            current = _as_dict(item)
            evidence_type = _as_str(current.get("type")).strip()
            text = _as_str(current.get("text")).strip()
            if evidence_type not in _EXPLAIN_EVIDENCE_TYPES or not text:
                continue
            evidence.append(
                {
                    "type": evidence_type,
                    "text": text,
                    "line_id": _as_str(current.get("line_id")),
                    "speaker": _as_str(current.get("speaker")),
                    "scene_id": _as_str(current.get("scene_id")),
                    "route_id": _as_str(current.get("route_id")),
                }
            )
        return {"explanation": explanation, "evidence": evidence}

    def _normalize_summarize(self, raw: dict[str, Any]) -> dict[str, Any]:
        summary = _as_str(raw.get("summary")).strip()
        if not summary:
            raise SdkError("missing summary")
        key_points_obj = raw.get("key_points")
        if not isinstance(key_points_obj, list):
            raise SdkError("key_points must be array")

        key_points: list[dict[str, Any]] = []
        for item in key_points_obj:
            current = _as_dict(item)
            item_type = _as_str(current.get("type")).strip()
            text = _as_str(current.get("text")).strip()
            if item_type not in _KEY_POINT_TYPES or not text:
                continue
            key_points.append(
                {
                    "type": item_type,
                    "text": text,
                    "line_id": _as_str(current.get("line_id")),
                    "speaker": _as_str(current.get("speaker")),
                    "scene_id": _as_str(current.get("scene_id")),
                    "route_id": _as_str(current.get("route_id")),
                }
            )
        return {"summary": summary, "key_points": key_points}

    def _normalize_suggest(
        self,
        raw: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        visible_choices = {
            _as_str(item.get("choice_id")).strip(): dict(item)
            for item in context.get("visible_choices", [])
            if isinstance(item, dict) and _as_str(item.get("choice_id")).strip()
        }
        raw_choices = raw.get("choices")
        if not isinstance(raw_choices, list):
            raise SdkError("choices must be array")

        preliminary: list[tuple[int, int, dict[str, Any]]] = []
        for index, item in enumerate(raw_choices):
            current = _as_dict(item)
            choice_id = _as_str(current.get("choice_id")).strip()
            if choice_id not in visible_choices:
                continue
            reason = _as_str(current.get("reason")).strip()
            if not reason:
                continue
            text = _as_str(current.get("text")).strip() or _as_str(
                visible_choices[choice_id].get("text")
            ).strip()
            if not text:
                continue
            try:
                rank = int(current.get("rank") or index + 1)
            except (TypeError, ValueError):
                rank = index + 1
            preliminary.append(
                (
                    max(1, rank),
                    index,
                    {
                        "choice_id": choice_id,
                        "text": text,
                        "reason": reason,
                    },
                )
            )

        preliminary.sort(key=lambda item: (item[0], item[1]))
        choices: list[dict[str, Any]] = []
        seen_choice_ids: set[str] = set()
        for original_rank, _, item in preliminary:
            choice_id = _as_str(item.get("choice_id"))
            if choice_id in seen_choice_ids:
                continue
            seen_choice_ids.add(choice_id)
            choices.append(
                {
                    "choice_id": choice_id,
                    "text": _as_str(item.get("text")),
                    "rank": original_rank,
                    "reason": _as_str(item.get("reason")),
                }
            )

        if visible_choices and not choices:
            raise SdkError("model returned no valid visible choice suggestions")
        return {"choices": choices}

    def _normalize_agent_reply(self, raw: dict[str, Any]) -> dict[str, Any]:
        reply = _as_str(raw.get("reply")).strip() or _as_str(raw.get("result")).strip()
        if not reply:
            raise SdkError("missing reply")
        return {"reply": reply}
