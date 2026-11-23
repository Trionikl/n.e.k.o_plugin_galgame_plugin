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
    _crop_window_image,
    _require_foreground_screen_capture_target,
    _require_visible_capture_target,
    _target_screen_capture_rect,
)

_DXCAM_CREATE_TIMEOUT_SECONDS = 5.0


def _create_dxcam_camera_with_timeout(dxcam_module: Any, *, timeout_seconds: float):
    result_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

    def _create() -> None:
        try:
            result_queue.put(("ok", dxcam_module.create(output_color="RGB")))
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

    def __init__(self, *, logger=None) -> None:
        self._logger = logger
        self._camera = None
        self._camera_lock = threading.RLock()
        self._last_create_error = ""
        self._consecutive_failures = 0
        self._last_failure_time = 0.0
        # Был ли целевой кадр пропущен из-за сворачивания окна. При
        # разворачивании окна флаг форсирует пересоздание инстанса DXcam
        # (dx.release → dx.create при следующем grab): после минимизации
        # DirectX-сцена часто возвращает устаревшие/чёрные кадры без
        # переинициализации.
        self._was_minimized = False

    def is_available(self) -> bool:
        try:
            import dxcam
            return bool(dxcam)
        except ImportError:
            return False

    def describe_target(self, target: DetectedGameWindow) -> str:
        return f"{target.process_name}({target.pid}) {target.title}"

    def _camera_instance(self):
        with self._camera_lock:
            if self._camera is not None:
                return self._camera
            import dxcam

            last_exc = None
            for _attempt in range(3):
                try:
                    self._camera = _create_dxcam_camera_with_timeout(
                        dxcam,
                        timeout_seconds=_DXCAM_CREATE_TIMEOUT_SECONDS,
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

    def _reset_camera(self) -> None:
        with self._camera_lock:
            camera = self._camera
            self._camera = None
            stop = getattr(camera, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    _LOGGER.warning("ocr_reader camera stop() failed", exc_info=True)

    def capture_frame(self, target: DetectedGameWindow, profile: OcrCaptureProfile) -> Any:
        """Capture a game window frame with focus-aware pause.

        If target window loses focus, pause softly for 200–300ms instead of raising
        exception. On reacquire of focus, capture resumes on the next call without
        session reset or camera recreation. Loss of foreground locks the ticker.
        """
        from .._types import _LOGGER
        try:
            import win32gui

            target_hwnd = int(getattr(target, "hwnd", 0) or 0)
            foreground_hwnd = int(win32gui.GetForegroundWindow() or 0)

            # Check if target is in foreground — if not, soft-pause.
            # This prevents spamming errors when user switches windows.
            if target_hwnd != foreground_hwnd:
                _LOGGER.debug("target_not_foreground_for_capture: soft-pausing")
                time.sleep(0.3)  # 300ms pause to unblock ticker
                raise RuntimeError(
                    f"{self.kind}: target_not_foreground_for_screen_capture_soft_paused"
                )
        except RuntimeError as exc:
            raise
        except Exception as raw_exc:
            # Log fallback failure and consider pausing instead of raising.
            _LOGGER.warning("dxcam foreground-check failed: %s", raw_exc)
            time.sleep(0.3)  # fallback soft-pause
            raise RuntimeError(
                f"{self.kind}: target_not_foreground_for_screen_capture_check_fail_soft_paused"
            )

        try:
            import win32gui

            minimized = bool(win32gui.IsIconic(int(getattr(target, "hwnd", 0) or 0)))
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
                camera = self._camera_instance()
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
                raise RuntimeError(
                    f"dxcam_grab_returned_none_after_{_DXCAM_GRAB_RETRY_ATTEMPTS + 1}_attempts"
                )
        image = Image.fromarray(frame).convert("RGB")
        return _crop_window_image(
            image,
            window_rect=rect,
            profile=profile,
            backend_kind=self.kind,
            backend_detail="selected",
        )
