from __future__ import annotations

import queue
import threading
import time
from typing import Any

from ..ocr_runtime_types import (
    _CAPTURE_BACKEND_DXCAM,
    _DXCAM_GRAB_RETRY_ATTEMPTS,
    _DXCAM_GRAB_RETRY_DELAY_SECONDS,
    _LOGGER,
    DetectedGameWindow,
    OcrCaptureProfile,
)
from ._helpers import (
    _clamp_region_to_virtual_screen,
    _crop_window_image,
    _display_topology_fingerprint,
    _intersect_screen_rect,
    _monitor_rect_for_window_win32,
    _require_foreground_screen_capture_target,
    _require_visible_capture_target,
    _target_screen_capture_rect,
)

_DXCAM_CREATE_TIMEOUT_SECONDS = 5.0


def _create_dxcam_camera_with_timeout(
    dxcam_module: Any,
    *,
    timeout_seconds: float,
    processor_backend: str | None = None,
    output_idx: int = 0,
):
    result_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)
    create_kwargs: dict[str, Any] = {
        "output_color": "RGB",
        # Мульти-монитор (ТЗ): окно игры может стоять на любом экране.
        # output_idx следует EnumDisplayMonitors-порядку (0 = основной).
        "output_idx": max(0, int(output_idx or 0)),
    }
    if processor_backend:
        create_kwargs["processor_backend"] = processor_backend

    def _create() -> None:
        try:
            result_queue.put(("ok", dxcam_module.create(**create_kwargs)))
        except Exception as exc:
            result_queue.put(("error", exc))

    thread = threading.Thread(
        target=_create,
        name="galgame-ocr-dxcam-create",
        daemon=True,
    )
    thread.start()
    try:
        status, payload = result_queue.get(timeout=max(0.01, float(timeout_seconds)))
    except queue.Empty as exc:
        thread.join(timeout=0.5)
        raise TimeoutError(
            f"dxcam_create_timed_out_after_{timeout_seconds:.1f}s"
        ) from exc
    if status == "error":
        raise payload
    return payload


class DxcamCaptureBackend:
    kind = _CAPTURE_BACKEND_DXCAM
    _MAX_CONSECUTIVE_FAILURES = 3
    _FAILURE_COOLDOWN_SECONDS = 30.0

    def __init__(self, *, logger=None, processor_backend: str | None = None) -> None:
        self._logger = logger
        self._camera = None
        self._camera_lock = threading.RLock()
        self._last_create_error = ""
        self._consecutive_failures = 0
        self._last_failure_time = 0.0
        # Метка времени последнего trace-лога сбоя DXcam (троттлинг: не
        # спамим лог чаще раза в _TRACE_FAIL_COOLDOWN_SECONDS).
        self._last_trace_fail_at = 0.0
        # Processor backend DXcam: "cv2" (дефолт библиотеки, требует
        # opencv-python) или "numpy" (Cython-кернели внутри пакета dxcam,
        # cv2 не нужен). На средах без opencv (браузерная N.E.K.O) cv2-
        # процессор ломает каждый grab() — поэтому передаём явный backend.
        self._processor_backend = (
            str(processor_backend).strip().lower()
            if processor_backend
            else None
        )
        # Был ли целевой кадр пропущен из-за сворачивания окна. При
        # разворачивании окна флаг форсирует пересоздание инстанса DXcam
        # (dx.release → dx.create при следующем grab): после минимизации
        # DirectX-сцена часто возвращает устаревшие/чёрные кадры без
        # переинициализации.
        self._was_minimized = False
        # Мульти-монитор (ТЗ): output_idx монитора, к которому привязан
        # текущий инстанс камеры. None — камера ещё не создавалась.
        self._camera_output_idx: int | None = None
        # ТЗ 29.11: (hmonitor, rcMonitor) монитора последнего успешного
        # определения; смена ключа => сброс камеры (сдвиг координат при
        # смене основного монитора инвалидирует существующий output).
        self._camera_monitor_key: tuple | None = None
        # ТЗ 29.11: fingerprint топологии дисплеев с прошлого grab; отличие
        # => сброс камеры (WM_DISPLAYCHANGE без оконного насоса).
        self._last_topology_fingerprint: tuple | None = None

    def is_available(self) -> bool:
        try:
            import dxcam
            return bool(dxcam)
        except ImportError:
            return False

    def describe_target(self, target: DetectedGameWindow) -> str:
        return f"{target.process_name}({target.pid}) {target.title}"

    def _camera_instance(self, *, output_idx: int = 0):
        with self._camera_lock:
            if self._camera is not None:
                # Инстанс мог быть released-нут (reset после минимизации,
                # DXGI_DEVICE_REMOVED изнутри dxcam). Фабрика dxcam возвращает
                # существующий released-инстанс без пересоздания — поэтому
                # детектим состояние здесь и делаем чистый create().
                is_released = getattr(self._camera, "is_released", None)
                if is_released is None or not bool(is_released):
                    # Мульти-монитор: инстанс жив, но привязан к другому output.
                    if self._camera_output_idx == int(output_idx):
                        return self._camera
                    self._reset_camera()
                    self._camera = None
                else:
                    self._camera = None
            import dxcam

            last_exc = None
            for _attempt in range(3):
                try:
                    self._camera = _create_dxcam_camera_with_timeout(
                        dxcam,
                        timeout_seconds=_DXCAM_CREATE_TIMEOUT_SECONDS,
                        processor_backend=self._processor_backend,
                        output_idx=output_idx,
                    )
                except TimeoutError as exc:
                    self._record_create_failure(exc)
                    raise
                except Exception as exc:
                    last_exc = exc
                    self._last_create_error = str(exc)
                    time.sleep(0.5)
                    continue
                if self._camera is not None:
                    self._camera_output_idx = int(output_idx)
                    return self._camera
                time.sleep(0.5)
            if last_exc is not None:
                self._record_create_failure(last_exc)
                raise RuntimeError(f"dxcam_create_failed: {last_exc}") from last_exc
            exc = RuntimeError("dxcam_create_failed: returned None after retries")
            self._record_create_failure(exc)
            raise exc

    def _record_create_failure(self, exc: BaseException) -> None:
        self._last_create_error = str(exc)
        self._consecutive_failures += 1
        self._last_failure_time = time.monotonic()
        # Точка падения dxcam.create() обязательна к видимости: раньше
        # трейс фиксировал только фолбэк dxcam -> mss без причины.
        self._trace_dxcam_failure("dxcam_create_failed", extra={"error": str(exc)})

    def _trace_dxcam_failure(self, reason: str, *, extra: dict[str, Any] | None = None) -> None:
        """Пишет провал DXcam в сквозной trace-лог (не реже 1 раза в 30 с)."""
        now = time.monotonic()
        if now - self._last_trace_fail_at < 30.0:
            return
        self._last_trace_fail_at = now
        payload: dict[str, Any] = {
            "reason": reason,
            "consecutive_failures": self._consecutive_failures,
        }
        if extra:
            payload.update(extra)
        try:
            from ..trace_log import trace as _trace

            _trace("CAPTURE", f"Сбой DXcam: {reason}", payload)
        except Exception:
            pass

    def _reset_camera(self) -> None:
        """Чистый сброс инстанса DXcam: stop() → release() → None.

        ``release()`` (dxcam >= 0.3) завершает DXGI-дескрипторы и ставит
        флаг ``is_released``; фабрика dxcam (DXFactory) сама выбрасывает
        released-инстанс из singleton-реестра при следующем ``create()``.
        Это даёт гарантированный чистый рестарт после сворачивания окна
        или DXGI_ERROR_DEVICE_REMOVED, а не возврат мёртвой сессии.
        """
        with self._camera_lock:
            camera = self._camera
            self._camera = None
            if camera is None:
                return
            stop = getattr(camera, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    _LOGGER.warning("ocr_reader camera stop() failed", exc_info=True)
            release = getattr(camera, "release", None)
            if callable(release):
                try:
                    release()
                except Exception:
                    _LOGGER.warning("ocr_reader camera release() failed", exc_info=True)

    def capture_frame(self, target: DetectedGameWindow, profile: OcrCaptureProfile) -> Any:
        """Capture a game window frame with focus-aware pause.

        Focus is enforced by the standard helper ``_require_foreground_screen_capture_target``
        inside the grab loop below (GA_ROOT-aware via win32gui.GetAncestor, so child
        windows of the game are counted correctly) — once before the grab and once
        after, with NO blocking sleep in the synchronous capture path. When the target
        loses foreground the helper raises *before* ``camera.grab`` and before the
        ``_consecutive_failures`` increment, so an Alt+Tab never counts toward the
        30s "dxcam rate limited" cooldown; on reacquire of focus the next call captures
        normally without a session reset or camera recreation.
        """
        try:
            from ..win32_compat import is_iconic as _is_iconic_compat

            minimized = bool(_is_iconic_compat(int(getattr(target, "hwnd", 0) or 0)))
        except Exception:
            minimized = False
        if minimized:
            self._was_minimized = True
            with self._camera_lock:
                self._reset_camera()
            raise RuntimeError(f"{self.kind}: target_window_minimized_for_capture")
        if self._was_minimized:
            # Окно развернули: сбрасываем счётчики сбоев и пересоздаём
            # инстанс DXcam, чтобы не читать устаревшую DirectX-поверхность.
            self._was_minimized = False
            with self._camera_lock:
                self._reset_camera()
                self._consecutive_failures = 0
                self._last_failure_time = 0.0
        _require_visible_capture_target(target, backend_kind=self.kind)
        rect = _target_screen_capture_rect(target)
        # ─── ТЗ 29.11: fingerprint топологии дисплеев ───────────────────────
        # Замена WM_DISPLAYCHANGE-насоса: поллинг-архитектура вызывает grab
        # на каждом OCR-тике; смена топологии => чистый сброс камеры.
        fingerprint = _display_topology_fingerprint()
        if (
            fingerprint is not None
            and self._last_topology_fingerprint is not None
            and fingerprint != self._last_topology_fingerprint
        ):
            with self._camera_lock:
                self._reset_camera()
            self._camera_output_idx = None
            self._camera_monitor_key = None
            self._trace_dxcam_failure(
                "dxcam_display_topology_change",
                extra={
                    "old": str(self._last_topology_fingerprint),
                    "new": str(fingerprint),
                },
            )
        if fingerprint is not None:
            self._last_topology_fingerprint = fingerprint
        # ─── Мульти-монитор (ТЗ): окно может стоять на любом экране ────────
        # Определяем фактический монитор через MonitorFromWindow и переводим
        # регион захвата в локальные координаты этого монитора: DXcam grab
        # работает в системе координат выбранного output, а не виртуального
        # экрана. output_idx сверяется по идентичности (HMONITOR/DeviceName,
        # ТЗ 29.11); смена монитора или его геометрии => чистое пересоздание
        # камеры на новом output_idx (см. _camera_instance).
        monitor_rect, output_idx, monitor_hmonitor, match_source = (
            _monitor_rect_for_window_win32(
                int(getattr(target, "hwnd", 0) or 0)
            )
        )
        if monitor_rect is None:
            # Фолбэк: прежнее поведение (виртуальный экран, основной output).
            clamped = _clamp_region_to_virtual_screen(rect)
            if clamped is None:
                raise RuntimeError(
                    f"{self.kind}: target_window_offscreen_for_capture"
                )
            rect = clamped
        else:
            monitor_key = (
                int(monitor_hmonitor),
                tuple(int(v) for v in monitor_rect),
            )
            if (
                self._camera_monitor_key is not None
                and monitor_key != self._camera_monitor_key
            ):
                with self._camera_lock:
                    self._reset_camera()
                self._trace_dxcam_failure(
                    "dxcam_monitor_changed",
                    extra={
                        "old_key": str(self._camera_monitor_key),
                        "new_key": str(monitor_key),
                        "match_source": match_source,
                    },
                )
            self._camera_monitor_key = monitor_key
            if (
                self._camera_output_idx is not None
                and int(output_idx) != self._camera_output_idx
            ):
                with self._camera_lock:
                    self._reset_camera()
                self._trace_dxcam_failure(
                    "dxcam_monitor_switch",
                    extra={
                        "old_output": self._camera_output_idx,
                        "new_output": int(output_idx),
                        "monitor_rect": list(monitor_rect),
                        "match_source": match_source,
                    },
                )
                self._camera_output_idx = int(output_idx)
            monitor_width = int(monitor_rect[2] - monitor_rect[0])
            monitor_height = int(monitor_rect[3] - monitor_rect[1])
            rect_local = (
                int(rect[0]) - int(monitor_rect[0]),
                int(rect[1]) - int(monitor_rect[1]),
                int(rect[2]) - int(monitor_rect[0]),
                int(rect[3]) - int(monitor_rect[1]),
            )
            # DXcam валидирует region по границам выбранного монитора:
            # окно за пределами экрана (GetWindowRect → -32000) даёт
            # "Invalid Region". Пустое пересечение = штатная ошибка паузы.
            clamped = _intersect_screen_rect(
                rect_local, (0, 0, monitor_width, monitor_height)
            )
            if clamped is None:
                raise RuntimeError(
                    f"{self.kind}: target_window_offscreen_for_capture"
                )
            rect = clamped
        frame = None
        with self._camera_lock:
            now = time.monotonic()
            if (
                self._consecutive_failures >= self._MAX_CONSECUTIVE_FAILURES
                and now - self._last_failure_time < self._FAILURE_COOLDOWN_SECONDS
            ):
                raise RuntimeError(
                    f"dxcam rate limited after {self._consecutive_failures} consecutive failures"
                )
            for attempt in range(_DXCAM_GRAB_RETRY_ATTEMPTS + 1):
                camera = self._camera_instance(output_idx=output_idx)
                _require_foreground_screen_capture_target(
                    target,
                    backend_kind=self.kind,
                    failure_marker="target_not_foreground_for_screen_capture",
                )
                frame = camera.grab(region=rect)
                _require_foreground_screen_capture_target(
                    target,
                    backend_kind=self.kind,
                    failure_marker="foreground_changed_during_screen_capture",
                )
                if frame is not None:
                    self._consecutive_failures = 0
                    break
                self._reset_camera()
                self._consecutive_failures += 1
                self._last_failure_time = time.monotonic()
                if attempt < _DXCAM_GRAB_RETRY_ATTEMPTS:
                    time.sleep(_DXCAM_GRAB_RETRY_DELAY_SECONDS)
            if frame is None:
                self._trace_dxcam_failure(
                    "dxcam_grab_returned_none_after_%d_attempts"
                    % (_DXCAM_GRAB_RETRY_ATTEMPTS + 1),
                    extra={"last_create_error": self._last_create_error},
                )
                raise RuntimeError(
                    f"dxcam_grab_returned_none_after_{_DXCAM_GRAB_RETRY_ATTEMPTS + 1}_attempts"
                    f"{f' (last_create_error={self._last_create_error})' if self._last_create_error else ''}"
                )
        from PIL import Image

        image = Image.fromarray(frame).convert("RGB")
        return _crop_window_image(
            image,
            window_rect=rect,
            profile=profile,
            backend_kind=self.kind,
            backend_detail="selected",
        )
