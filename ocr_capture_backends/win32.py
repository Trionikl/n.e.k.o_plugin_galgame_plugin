from __future__ import annotations

import ctypes
import ctypes.wintypes
import threading
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from ..ocr_backend_interface import CaptureBackend

from ..ocr_runtime_types import (
    _CAPTURE_BACKEND_AUTO,
    _CAPTURE_BACKEND_DXCAM,
    _CAPTURE_BACKEND_IMAGEGRAB,
    _CAPTURE_BACKEND_MSS,
    _CAPTURE_BACKEND_PRINTWINDOW,
    _CAPTURE_BACKEND_PYAUTOGUI,
    _CAPTURE_BACKEND_SMART,
    DetectedGameWindow,
    OcrCaptureProfile,
)
from ._helpers import (
    _target_screen_capture_rect,
)
from .dxcam import DxcamCaptureBackend
from .mss import MssCaptureBackend
from .printwindow import PrintWindowCaptureBackend
from .pyautogui import PyAutoGuiCaptureBackend


def _rects_intersect(left: tuple[int, int, int, int], right: tuple[int, int, int, int]) -> bool:
    return max(left[0], right[0]) < min(left[2], right[2]) and max(
        left[1], right[1]
    ) < min(left[3], right[3])


def _capture_region_rect(
    target: DetectedGameWindow,
    profile: OcrCaptureProfile,
) -> tuple[int, int, int, int] | None:
    try:
        left, top, right, bottom = _target_screen_capture_rect(target)
    except Exception:
        return None
    width = max(0, int(right) - int(left))
    height = max(0, int(bottom) - int(top))
    if width <= 0 or height <= 0:
        return None
    crop_left = int(left) + round(width * float(profile.left_inset_ratio))
    crop_right = int(right) - round(width * float(profile.right_inset_ratio))
    crop_top = int(top) + round(height * float(profile.top_ratio))
    crop_bottom = int(bottom) - round(height * float(profile.bottom_inset_ratio))
    if crop_right <= crop_left or crop_bottom <= crop_top:
        return None
    return crop_left, crop_top, crop_right, crop_bottom


def _configure_user32_occlusion_signatures(user32: Any) -> None:
    signatures = (
        ("IsWindow", [ctypes.wintypes.HWND], ctypes.wintypes.BOOL),
        (
            "GetWindowThreadProcessId",
            [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)],
            ctypes.wintypes.DWORD,
        ),
        (
            "GetWindow",
            [ctypes.wintypes.HWND, ctypes.wintypes.UINT],
            ctypes.wintypes.HWND,
        ),
        ("IsWindowVisible", [ctypes.wintypes.HWND], ctypes.wintypes.BOOL),
        ("IsIconic", [ctypes.wintypes.HWND], ctypes.wintypes.BOOL),
        (
            "GetWindowRect",
            [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT)],
            ctypes.wintypes.BOOL,
        ),
        (
            "GetClassNameW",
            [ctypes.wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int],
            ctypes.c_int,
        ),
        # Ранний выход чекера окклюзии по фокусу: root целевого окна ==
        # root текущего foreground => окклюзия невозможна (см.
        # _win32_capture_region_occluded). Отсутствуют в фейках тестов —
        # ранний выход просто не срабатывает (прежнее поведение).
        ("GetForegroundWindow", [], ctypes.wintypes.HWND),
        (
            "GetAncestor",
            [ctypes.wintypes.HWND, ctypes.wintypes.UINT],
            ctypes.wintypes.HWND,
        ),
    )
    for name, argtypes, restype in signatures:
        # Отсутствующие функции (например, в фейковом user32 тестов)
        # молча пропускаются: сам чекер окклюзии обрабатывает их ошибки.
        function = getattr(user32, name, None)
        if function is None:
            continue
        function.argtypes = argtypes
        function.restype = restype


_SHELL_WINDOW_CLASSES = frozenset(
    {
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Progman",
        "WorkerW",
    }
)


def _candidate_is_ignored_occluder(user32: Any, candidate: int) -> bool:
    """True для окон, не являющихся реальной окклюзией региона OCR.

    Отфильтровываются: DWM-cloaked окна (невидимые UWP/XAML-хосты вроде
    Widgets/InputHost, которые ``IsWindowVisible`` считает видимыми) и
    окна оболочки Windows (панель задач, Progman/WorkerW). Именно они
    давали ложные срабатывания окклюзии при активном foreground-окне.
    Любая ошибка при проверке трактуется как «не игнорируем», чтобы
    сохранить прежнее поведение и совместимость с фейковым user32 тестов.
    """
    try:
        class_buf = ctypes.create_unicode_buffer(256)
        if (
            int(user32.GetClassNameW(candidate, class_buf, 256) or 0) > 0
            and class_buf.value in _SHELL_WINDOW_CLASSES
        ):
            return True
    except Exception:
        pass
    try:
        dwmapi = ctypes.windll.dwmapi
        cloaked = ctypes.wintypes.DWORD(0)
        DWMWA_CLOAKED = 14
        if (
            int(
                dwmapi.DwmGetWindowAttribute(
                    ctypes.wintypes.HWND(candidate),
                    ctypes.wintypes.DWORD(DWMWA_CLOAKED),
                    ctypes.byref(cloaked),
                    ctypes.sizeof(cloaked),
                )
                or 0
            )
            == 0
            and cloaked.value != 0
        ):
            return True
    except Exception:
        pass
    return False


def _target_is_foreground_root(user32: Any, hwnd: int) -> bool:
    """True, если GA_ROOT цели совпадает с GA_ROOT foreground-окна.

    GetForegroundWindow/GetAncestor вызываются без предварительной
    сигнатурной конфигурации (zero-arg / простые int-аргументы), поэтому
    безопасны даже в сбойном пути, который сюда привёл: если цель в фокусе,
    окклюзия невозможна и чекер обязан пропустить кадр, а не ставить его
    в stalled (fail-closed допустим только для не-foreground цели).
    """
    try:
        get_foreground = getattr(user32, "GetForegroundWindow", None)
        get_ancestor_fn = getattr(user32, "GetAncestor", None)
        if get_foreground is None or get_ancestor_fn is None:
            return False
        foreground_hwnd = int(get_foreground() or 0)
        if not foreground_hwnd:
            return False
        GA_ROOT_VALUE = 2
        target_root = int(get_ancestor_fn(hwnd, GA_ROOT_VALUE) or 0)
        foreground_root = int(get_ancestor_fn(foreground_hwnd, GA_ROOT_VALUE) or 0)
        return bool(target_root and foreground_root and target_root == foreground_root)
    except Exception:
        return False


def _win32_capture_region_occluded(
    target: DetectedGameWindow,
    profile: OcrCaptureProfile,
) -> bool:
    """Return whether another visible process is above the target OCR region."""
    hwnd = int(getattr(target, "hwnd", 0) or 0)
    capture_rect = _capture_region_rect(target, profile)
    if hwnd <= 0 or capture_rect is None or not hasattr(ctypes, "windll"):
        return False
    user32 = ctypes.windll.user32
    try:
        _configure_user32_occlusion_signatures(user32)
        if not bool(user32.IsWindow(hwnd)):
            return False
    except Exception:
        # Fail-closed только вне фокуса: активное окно игры не может быть
        # перекрыто, сбой конфигурации чекера не должен ставить его в stalled.
        if _target_is_foreground_root(user32, hwnd):
            return False
        return True

    # Ранний выход по фокусу: если целевое окно (его GA_ROOT) — текущий
    # foreground, DXcam по определению снимает видимый экран и окклюзия
    # невозможна. Чекер полностью пропускается: именно cloaked/системные
    # окна над активным окном игры давали ложные срабатывания окклюзии
    # и намертво ставили захват в "stalled".
    if _target_is_foreground_root(user32, hwnd):
        return False

    target_pid = ctypes.wintypes.DWORD()
    try:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))
    except Exception:
        target_pid.value = int(getattr(target, "pid", 0) or 0)

    GW_HWNDPREV = 3
    candidate = int(user32.GetWindow(hwnd, GW_HWNDPREV) or 0)
    visited = 0
    while candidate and visited < 512:
        visited += 1
        try:
            if bool(user32.IsWindowVisible(candidate)) and not bool(user32.IsIconic(candidate)):
                if not _candidate_is_ignored_occluder(user32, candidate):
                    candidate_pid = ctypes.wintypes.DWORD()
                    user32.GetWindowThreadProcessId(candidate, ctypes.byref(candidate_pid))
                    rect = ctypes.wintypes.RECT()
                    if (
                        int(candidate_pid.value or 0) != int(target_pid.value or 0)
                        and bool(user32.GetWindowRect(candidate, ctypes.byref(rect)))
                        and _rects_intersect(
                            capture_rect,
                            (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                        )
                    ):
                        return True
            candidate = int(user32.GetWindow(candidate, GW_HWNDPREV) or 0)
        except Exception:
            # Fail-closed только вне фокуса: в фокусе окклюзия невозможна,
            # сбой Z-обхода не должен ставить активное окно игры в stalled.
            if _target_is_foreground_root(user32, hwnd):
                return False
            return True
    return False


class Win32CaptureBackend:
    def __init__(
        self,
        *,
        logger=None,
        selection: str = _CAPTURE_BACKEND_AUTO,
        occlusion_checker: Callable[[DetectedGameWindow, OcrCaptureProfile], bool] | None = None,
        printwindow_background_fallback: bool = False,
        strict_dxcam: bool = False,
        dxcam_processor_backend: str | None = None,
    ) -> None:
        self._logger = logger
        # Разрешён ли молчаливый рерут пиксельных бэкендов в PrintWindow,
        # когда окно игры ушло из фокуса (см. GalgameBridgeConfig).
        self._printwindow_background_fallback = bool(printwindow_background_fallback)
        # Строгий режим DXcam: при selection="dxcam" цепочка захвата
        # содержит ТОЛЬКО dxcam — никакого фолбэка на mss/pyautogui.
        # Сбой или потеря фокуса = честная ошибка/пауза, а не тихое
        # переключение на GDI-бэкенды (дублирующая телеметрия
        # `dxcam_failed_fallback` в trace-логе).
        self._strict_dxcam = bool(strict_dxcam)
        # Processor backend DXcam ("cv2" по умолчанию требует opencv-python;
        # "numpy" использует скомпилированные Cython-кернели пакета dxcam
        # и не требует cv2). None = дефолт библиотеки.
        self._dxcam_processor_backend = (
            str(dxcam_processor_backend).strip().lower()
            if dxcam_processor_backend
            else None
        )
        self.selection = str(selection or _CAPTURE_BACKEND_AUTO).strip().lower()
        # Legacy "imagegrab" selection migrates to MSS (same GDI capability, faster + cross-platform).
        if self.selection == _CAPTURE_BACKEND_IMAGEGRAB:
            self.selection = _CAPTURE_BACKEND_MSS
        if self.selection not in {
            _CAPTURE_BACKEND_AUTO,
            _CAPTURE_BACKEND_SMART,
            _CAPTURE_BACKEND_DXCAM,
            _CAPTURE_BACKEND_MSS,
            _CAPTURE_BACKEND_PYAUTOGUI,
            _CAPTURE_BACKEND_PRINTWINDOW,
        }:
            self.selection = _CAPTURE_BACKEND_AUTO
        self._mss_backend = MssCaptureBackend(logger=self._logger)
        self._pyautogui_backend = PyAutoGuiCaptureBackend(logger=self._logger)
        self._printwindow_backend = PrintWindowCaptureBackend(logger=self._logger)
        self._dxcam_backend = DxcamCaptureBackend(
            logger=self._logger,
            processor_backend=self._dxcam_processor_backend,
        )
        # Linux-only: HTTP bridge to Electron desktopCapturer for Wayland
        # (and as XWayland/X11 fallback). Lazy import to avoid pulling
        # httpx on platforms that don't need it.
        from ..capture_platform import is_linux  # noqa: PLC0415

        if is_linux():
            from ..electron_capture import ElectronCaptureBackend  # noqa: PLC0415

            self._electron_backend: CaptureBackend | None = ElectronCaptureBackend(
                logger=self._logger
            )
        else:
            self._electron_backend = None
        self._backends = self._build_backends()
        self._last_backend_lock = threading.RLock()
        self._last_backend_kind = ""
        self._last_backend_detail = ""
        self._last_capture_region_occluded = False
        self._last_capture_content_trusted = True
        self._last_capture_untrusted_reason = ""
        self._occlusion_checker = occlusion_checker or _win32_capture_region_occluded
        self._logged_fallback_details: set[str] = set()

    @property
    def last_backend_kind(self) -> str:
        with self._last_backend_lock:
            return self._last_backend_kind

    @property
    def last_backend_detail(self) -> str:
        with self._last_backend_lock:
            return self._last_backend_detail

    @property
    def last_capture_region_occluded(self) -> bool:
        with self._last_backend_lock:
            return self._last_capture_region_occluded

    @property
    def last_capture_content_trusted(self) -> bool:
        with self._last_backend_lock:
            return self._last_capture_content_trusted

    @property
    def last_capture_untrusted_reason(self) -> str:
        with self._last_backend_lock:
            return self._last_capture_untrusted_reason

    def _set_last_backend(self, *, kind: str, detail: str) -> None:
        with self._last_backend_lock:
            self._last_backend_kind = kind
            self._last_backend_detail = detail

    def _set_last_capture_trust(
        self,
        *,
        occluded: bool,
        trusted: bool,
        reason: str = "",
    ) -> None:
        with self._last_backend_lock:
            self._last_capture_region_occluded = bool(occluded)
            self._last_capture_content_trusted = bool(trusted)
            self._last_capture_untrusted_reason = str(reason or "")

    def _build_backends(self) -> list[CaptureBackend]:
        # Default fallback chain: dxcam → mss → pyautogui (cross-platform GDI
        # progression). PrintWindow is intentionally NOT in the default chain
        # because it's a "render to DC" mechanism that often produces stale
        # frames on DirectX/Unity games and is slower than BitBlt-based
        # backends. It's still reachable as an explicit user selection
        # (mainly for capturing occluded windows) and as the Smart-mode
        # background-target backend.
        from ..capture_platform import (  # noqa: PLC0415
            is_linux,
            is_linux_wayland_session,
            is_win32_only_backend_kind,
            is_windows,
        )

        def _filter(backends: list[CaptureBackend]) -> list[CaptureBackend]:
            """Remove backends that require Win32 APIs on non-Windows hosts,
            and append the Electron HTTP bridge as a last-resort entry on Linux
            (needed for pure Wayland where MSS/PyAutoGUI return blank frames).
            """
            if is_windows():
                return list(backends)
            cross_platform = [
                b
                for b in backends
                if not is_win32_only_backend_kind(str(getattr(b, "kind", "")))
            ]
            if is_linux() and self._electron_backend is not None:
                if (
                    is_linux_wayland_session()
                    and self.selection
                    in {_CAPTURE_BACKEND_AUTO, _CAPTURE_BACKEND_SMART}
                ):
                    # On Wayland, MSS/PyAutoGUI can import successfully yet
                    # return black frames. Prefer Electron's portal-backed
                    # path for automatic selections instead of treating those
                    # import probes as capture viability.
                    return [self._electron_backend]
                # X11/XWayland: MSS/PyAutoGUI work; Electron is a tail fallback.
                cross_platform.append(self._electron_backend)
            return cross_platform

        strict = self._strict_dxcam and is_windows()
        if self.selection == _CAPTURE_BACKEND_DXCAM:
            if strict:
                # Строгий режим: никакого фолбэка. Любая ошибка dxcam
                # (сбой DXGI, таймаут, потеря фокуса, минимизация) поднимается
                # как ошибка захвата — менеджер переводит поток в PAUSED,
                # а при возврате фокуса дxcam продолжит работу на том же
                # бэкенде (с чистым рестартом камеры при необходимости).
                return [self._dxcam_backend]
            return _filter([self._dxcam_backend, self._mss_backend, self._pyautogui_backend])
        if self.selection == _CAPTURE_BACKEND_MSS:
            return _filter([self._mss_backend, self._dxcam_backend, self._pyautogui_backend])
        if self.selection == _CAPTURE_BACKEND_PYAUTOGUI:
            return _filter([self._pyautogui_backend, self._dxcam_backend, self._mss_backend])
        if self.selection == _CAPTURE_BACKEND_PRINTWINDOW:
            return _filter(
                [
                    self._printwindow_backend,
                    self._dxcam_backend,
                    self._mss_backend,
                    self._pyautogui_backend,
                ]
            )
        if self.selection == _CAPTURE_BACKEND_SMART:
            if strict:
                # Smart + строгий DXcam: foreground — только dxcam (штанная
                # логика _ordered_backends_for_target отфильтрует до него),
                # фон — только PrintWindow (штатный smart-рерут при потере
                # фокуса). MSS/PyAutoGUI в цепочку не попадают: требование —
                # никакого MSS при установленном dxcam.
                return [self._dxcam_backend, self._printwindow_backend]
            return _filter(
                [
                    self._dxcam_backend,
                    self._mss_backend,
                    self._pyautogui_backend,
                    self._printwindow_backend,
                ]
            )
        if strict:
            # auto = dxcam-first; в строгом режиме dxcam — единственный.
            return [self._dxcam_backend]
        return _filter([self._dxcam_backend, self._mss_backend, self._pyautogui_backend])

    def _ordered_backends_for_target(
        self,
        target: DetectedGameWindow,
        *,
        capture_region_occluded: bool = False,
    ) -> list[CaptureBackend]:
        from ..capture_platform import is_linux, is_linux_wayland_session, is_windows  # noqa: PLC0415

        is_windows_host = is_windows()
        is_linux_host = is_linux()
        is_wayland_host = is_linux_wayland_session() if is_linux_host else False
        window_level_backends = [
            backend
            for backend in self._backends
            if str(getattr(backend, "kind", "")) == "electron"
        ]
        if self.selection == _CAPTURE_BACKEND_PRINTWINDOW:
            if not (
                is_windows_host and self._printwindow_backend in self._backends
            ):
                return list(self._backends)
            # Explicit PrintWindow selection: user is opting into the only
            # backend that can capture occluded / background windows. If we
            # silently fell through to dxcam/mss/pyautogui on a background
            # target after PrintWindow failed, those backends read whatever
            # is on screen — usually the occluding window — and OCR would
            # produce confident garbage from the wrong source. Match Smart
            # mode's strictness for background targets here.
            if bool(getattr(target, "is_minimized", False)):
                raise RuntimeError("printwindow: target_window_minimized_for_capture")
            if bool(getattr(target, "is_foreground", False)):
                if capture_region_occluded:
                    return [self._printwindow_backend]
                # Foreground: other backends would also see the right window,
                # so falling through after PrintWindow failure is safe only
                # when the requested capture region is not visibly occluded.
                return list(self._backends)
            return [self._printwindow_backend]
        if self.selection != _CAPTURE_BACKEND_SMART:
            return list(self._backends)
        if bool(getattr(target, "is_minimized", False)):
            raise RuntimeError("smart: target_window_minimized_for_capture")
        if not is_windows_host:
            if not is_linux_host or not is_wayland_host:
                return list(self._backends)
            if window_level_backends:
                return window_level_backends
            raise RuntimeError("smart: background_capture_requires_window_backend")
        if bool(getattr(target, "is_foreground", False)) and not capture_region_occluded:
            foreground_backends = {
                id(self._dxcam_backend),
                id(self._mss_backend),
                id(self._pyautogui_backend),
            }
            return [
                backend
                for backend in self._backends
                if id(backend) in foreground_backends
            ]
        # Background or visibly occluded target: PrintWindow is the only backend that can plausibly
        # capture occluded windows (others read screen pixels and would grab
        # the overlapping window). Quality is unreliable; ocr_reader emits
        # `backend_not_suitable_for_background` warning when it returns empty.
        return [self._printwindow_backend]

    def _background_screen_capture_backends(self) -> list[CaptureBackend]:
        """Резервная цепочка для фонового (не-foreground) целевого окна.

        Для режимов, где цепочка пиксельных бэкендов не включает PrintWindow
        (``auto``/``dxcam``/``mss``/``pyautogui``), возвращаем только
        PrintWindow — единственный бэкенд, способный снять фоновое окно без
        фокуса. Для ``smart`` целевую цепочку уже выбирает
        ``_ordered_backends_for_target``; здесь просто не вмешиваемся.
        """
        from ..capture_platform import is_windows  # noqa: PLC0415

        if not is_windows():
            return []
        # self._printwindow_backend создаётся всегда в __init__ (на всех
        # платформах), поэтому достаточно проверки на None; его отсутствие
        # из self._backends в цепочках pixel-режимов как раз и есть то место,
        # куда этот резерв нужен.
        if self._printwindow_backend is None:
            return []
        return [self._printwindow_backend]

    def is_available(self) -> bool:
        return any(backend.is_available() for backend in self._backends)

    def describe_target(self, target: DetectedGameWindow) -> str:
        return f"{target.process_name}({target.pid}) {target.title}"

    def capture_frame(self, target: DetectedGameWindow, profile: OcrCaptureProfile) -> Any:
        errors: list[str] = []
        capture_region_occluded = False
        target_is_foreground = bool(getattr(target, "is_foreground", False))
        # TZ (окклюзия DXcam): при активном фокусе целевого окна чекер
        # окклюзии вызывается только для окклюзия-чувствительных выборок
        # (smart — рерут в PrintWindow; printwindow — блокировка фолбэка
        # на пиксельные бэкенды, читающие чужие пиксели). Для не-smart
        # пиксельных выборок (auto/dxcam/mss/pyautogui) флаг окклюзии был
        # лишь телеметрией, а ложные срабатывания по cloaked/системным
        # окнам ставили захват в "stalled" — чекер там больше не
        # запускается. В smart/printwindow ранний выход по фокусу
        # (GA_ROOT-сравнение) делает сам чекер — см.
        # _win32_capture_region_occluded.
        occlusion_sensitive_selection = self.selection in {
            _CAPTURE_BACKEND_SMART,
            _CAPTURE_BACKEND_PRINTWINDOW,
        }
        should_check_occlusion = (
            target_is_foreground and occlusion_sensitive_selection
        )
        if should_check_occlusion:
            try:
                capture_region_occluded = bool(self._occlusion_checker(target, profile))
            except Exception:
                # Чекер упал при активном foreground-окне: регион считается
                # свободным для захвата. Для smart сохраняем рерут в
                # PrintWindow (True), для pixel-выборок кадр не блокируем.
                capture_region_occluded = self.selection == _CAPTURE_BACKEND_SMART
        backends = self._ordered_backends_for_target(
            target,
            capture_region_occluded=capture_region_occluded,
        )
        selected_kind = (
            str(getattr(backends[0], "kind", self.selection))
            if backends
            else self.selection
        )
        pending_backends = list(backends)
        while pending_backends:
            backend = pending_backends.pop(0)
            kind = str(getattr(backend, "kind", backend.__class__.__name__))
            if not backend.is_available():
                errors.append(f"{kind}_unavailable")
                continue
            try:
                frame = backend.capture_frame(target, profile)
                frame_info = getattr(frame, "info", None)
                window_level_capture = kind in {_CAPTURE_BACKEND_PRINTWINDOW, "electron"}
                if should_check_occlusion and not window_level_capture:
                    try:
                        capture_region_occluded = bool(self._occlusion_checker(target, profile))
                    except Exception:
                        capture_region_occluded = self.selection == _CAPTURE_BACKEND_SMART
                    if capture_region_occluded and self.selection == _CAPTURE_BACKEND_SMART:
                        # Smart: окклюзия, проявившаяся во время захвата,
                        # рерутит цепочку в PrintWindow (окно-уровневый
                        # захват мимо чужих пикселей). Pixel-выборки
                        # (auto/dxcam/mss/pyautogui) при активном
                        # foreground-окне кадр НЕ отбрасывают: флаг
                        # окклюзии остаётся только телеметрией.
                        untrusted_reason = "capture_region_occluded_by_other_window"
                        self._set_last_backend(kind=kind, detail=untrusted_reason)
                        self._set_last_capture_trust(
                            occluded=True,
                            trusted=False,
                            reason=untrusted_reason,
                        )
                        raise RuntimeError(f"{kind}: {untrusted_reason}")
                frame_backend_detail = (
                    str(frame_info.get("galgame_capture_backend_detail") or "")
                    if isinstance(frame_info, dict)
                    else ""
                )
                fallback_detail = (
                    f"{selected_kind}_unavailable_fallback"
                    if kind != selected_kind and f"{selected_kind}_unavailable" in errors
                    else f"{selected_kind}_failed_fallback"
                    if kind != selected_kind
                    and any(error.startswith(f"{selected_kind}_failed:") for error in errors)
                    else ""
                )
                last_backend_detail = fallback_detail or frame_backend_detail or (
                    "dxcam_unavailable_fallback"
                    if kind != _CAPTURE_BACKEND_DXCAM and "dxcam_unavailable" in errors
                    else "dxcam_failed_fallback"
                    if kind != _CAPTURE_BACKEND_DXCAM
                    and any(error.startswith("dxcam_failed:") for error in errors)
                    else "selected"
                )
                self._set_last_backend(kind=kind, detail=last_backend_detail)
                # Foreground-кадр по определению показывает экран с активным
                # целевым окном: даже при зафиксированном флаге окклюзии
                # (телеметрия) он не помечается как недоверенный.
                capture_content_trusted = (
                    window_level_capture
                    or target_is_foreground
                    or not capture_region_occluded
                )
                capture_untrusted_reason = (
                    "capture_region_occluded_by_other_window"
                    if not capture_content_trusted
                    else ""
                )
                self._set_last_capture_trust(
                    occluded=capture_region_occluded,
                    trusted=capture_content_trusted,
                    reason=capture_untrusted_reason,
                )
                if isinstance(frame_info, dict):
                    frame_info["galgame_capture_backend_kind"] = kind
                    frame_info["galgame_capture_backend_detail"] = last_backend_detail
                    frame_info["galgame_target_foreground"] = bool(
                        getattr(target, "is_foreground", False)
                    )
                    frame_info["galgame_capture_region_occluded"] = capture_region_occluded
                    frame_info["galgame_capture_content_trusted"] = capture_content_trusted
                    frame_info["galgame_capture_untrusted_reason"] = capture_untrusted_reason
                if fallback_detail:
                    self._warn_fallback_once(selected_kind, kind, fallback_detail)
                return frame
            except Exception as exc:
                errors.append(f"{kind}_failed:{exc}")
                fatal_target_failure = any(
                    marker in str(exc)
                    for marker in (
                        "target_window_not_resolved_for_capture",
                        "target_window_invalid_for_capture",
                        "target_window_not_visible_for_capture",
                        "target_window_minimized_for_capture",
                    )
                )
                screen_foreground_failure = any(
                    marker in str(exc)
                    for marker in (
                        "target_not_foreground_for_screen_capture",
                        "foreground_changed_during_screen_capture",
                        "capture_region_occluded_by_other_window",
                    )
                )
                if screen_foreground_failure:
                    # Окно ушло из фокуса (или зафиксирована потеря
                    # foreground во время захвата): пиксельные бэкенды
                    # (DXcam/MSS/PyAutoGUI) фоновое окно физически не
                    # снимают. По умолчанию (флаг выключен) фолбэк в
                    # PrintWindow запрещён: на DirectX-рендере он часто
                    # возвращает чёрные кадры (low_information_frame),
                    # поэтому потеря фокуса остаётся ошибкой захвата, а
                    # менеджер переводит поток в тихую паузу. Флаг
                    # `capture_printwindow_background_fallback` возвращает
                    # прежнее поведение (PrintWindow читает фоновое окно
                    # через DC). В `smart` рерут при потере фокуса
                    # намеренный и от флага не зависит. Маркер окклюзии в
                    # несмарт-режимах НЕ попадает в фолбэк: явная окклюзия
                    # пиксельного кадра остаётся жёсткой ошибкой качества.
                    if (
                        "capture_region_occluded_by_other_window" in str(exc)
                        and self.selection != _CAPTURE_BACKEND_SMART
                    ):
                        background_chain = []
                    elif self.selection == _CAPTURE_BACKEND_SMART:
                        background_chain = self._background_screen_capture_backends()
                    elif self._printwindow_background_fallback:
                        background_chain = self._background_screen_capture_backends()
                    else:
                        background_chain = []
                    if (
                        backend is not self._printwindow_backend
                        and self.selection != _CAPTURE_BACKEND_PRINTWINDOW
                        and background_chain
                    ):
                        pending_backends = list(background_chain)
                        self._warn_fallback_once(
                            selected_kind,
                            _CAPTURE_BACKEND_PRINTWINDOW,
                            "target_not_foreground_background_fallback",
                        )
                        continue
                    raise
                if fatal_target_failure:
                    raise
                continue
        if self.selection == _CAPTURE_BACKEND_SMART and not bool(
            getattr(target, "is_foreground", False)
        ):
            self._set_last_backend(kind=_CAPTURE_BACKEND_SMART, detail="background_requires_printwindow")
            raise RuntimeError(
                "smart: background_capture_requires_printwindow"
                + (f": {'; '.join(errors)}" if errors else "")
            )
        self._set_last_capture_trust(
            occluded=capture_region_occluded,
            trusted=False,
            reason="capture_backend_unavailable",
        )
        if self.selection != _CAPTURE_BACKEND_AUTO:
            raise RuntimeError(
                f"{self.selection}: capture_backend_unavailable"
                + (f": {'; '.join(errors)}" if errors else "")
            )
        raise RuntimeError("; ".join(errors) or "capture_backend_unavailable")

    def _warn_fallback_once(self, selected_kind: str, actual_kind: str, detail: str) -> None:
        if detail in self._logged_fallback_details:
            return
        self._logged_fallback_details.add(detail)
        # Смена движка захвата должна быть видна в сквозном trace-логе
        # (galgame_trace.log): раньше фолбэк DXcam -> MSS был невидим,
        # пользователь видел «mss» в телеметрии без объяснения причины.
        # Пишется независимо от plugin-логгера (может отсутствовать в тестах).
        try:
            from ..trace_log import trace as _trace

            _trace(
                "CAPTURE",
                f"Фолбэк захвата: {selected_kind} -> {actual_kind} ({detail})",
                {
                    "selected_kind": selected_kind,
                    "actual_kind": actual_kind,
                    "detail": detail,
                },
            )
        except Exception:
            pass
        if self._logger is None:
            return
        try:
            self._logger.warning(
                "ocr_reader capture backend {} unavailable/failed; falling back to {} ({})",
                selected_kind,
                actual_kind,
                detail,
            )
        except Exception:
            pass
