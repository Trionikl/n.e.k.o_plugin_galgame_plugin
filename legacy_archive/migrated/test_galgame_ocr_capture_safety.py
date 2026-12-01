from __future__ import annotations

import sys
import tomllib
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.support.plugin_runtime_stubs import install_plugin_runtime_stubs

install_plugin_runtime_stubs()

_helpers = import_module(
    "market_plugins.galgame_plugin.ocr_capture_backends._helpers"
)
dxcam_backend = import_module(
    "market_plugins.galgame_plugin.ocr_capture_backends.dxcam"
)
mss_backend = import_module(
    "market_plugins.galgame_plugin.ocr_capture_backends.mss"
)
pyautogui_backend = import_module(
    "market_plugins.galgame_plugin.ocr_capture_backends.pyautogui"
)
win32_backend = import_module(
    "market_plugins.galgame_plugin.ocr_capture_backends.win32"
)
ocr_reader_module = import_module("market_plugins.galgame_plugin.ocr_reader")
DetectedGameWindow = ocr_reader_module.DetectedGameWindow
OcrCaptureProfile = ocr_reader_module.OcrCaptureProfile
Win32CaptureBackend = ocr_reader_module.Win32CaptureBackend


pytestmark = pytest.mark.plugin_unit

_PRE_CAPTURE_MARKER = "target_not_foreground_for_screen_capture"
_POST_CAPTURE_MARKER = "foreground_changed_during_screen_capture"


def _target(*, hwnd: int = 101, pid: int = 77, foreground: bool = True):
    return DetectedGameWindow(
        hwnd=hwnd,
        pid=pid,
        title="Demo",
        process_name="DemoGame.exe",
        width=20,
        height=20,
        is_foreground=foreground,
    )


def test_win32_occlusion_scan_preserves_pointer_sized_hwnds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    large_hwnd = 0x1234567887654321
    visible_candidates: list[int] = []

    class _Win32Function:
        def __init__(self, callback) -> None:
            self._callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._callback(*args)

    def _get_window(hwnd: int, _command: int) -> int:
        return large_hwnd if int(hwnd) == 101 else 0

    def _get_pid(hwnd: int, pid_pointer) -> int:
        pid_pointer._obj.value = 77 if int(hwnd) == 101 else 88
        return 1

    def _is_visible(hwnd: int) -> int:
        visible_candidates.append(int(hwnd))
        return 1

    def _get_rect(_hwnd: int, rect_pointer) -> int:
        rect_pointer._obj.left = 0
        rect_pointer._obj.top = 0
        rect_pointer._obj.right = 20
        rect_pointer._obj.bottom = 20
        return 1

    user32 = SimpleNamespace(
        IsWindow=_Win32Function(lambda _hwnd: 1),
        GetWindowThreadProcessId=_Win32Function(_get_pid),
        GetWindow=_Win32Function(_get_window),
        IsWindowVisible=_Win32Function(_is_visible),
        IsIconic=_Win32Function(lambda _hwnd: 0),
        GetWindowRect=_Win32Function(_get_rect),
    )
    monkeypatch.setattr(
        win32_backend.ctypes,
        "windll",
        SimpleNamespace(user32=user32),
        raising=False,
    )
    monkeypatch.setattr(
        win32_backend,
        "_capture_region_rect",
        lambda _target_value, _profile: (0, 0, 20, 20),
    )

    assert (
        win32_backend._win32_capture_region_occluded(_target(), OcrCaptureProfile())
    ) is True
    assert user32.GetWindow.restype is win32_backend.ctypes.wintypes.HWND
    assert user32.GetWindow.argtypes == [
        win32_backend.ctypes.wintypes.HWND,
        win32_backend.ctypes.wintypes.UINT,
    ]
    assert visible_candidates == [large_hwnd]


def _install_occlusion_fake_api(
    monkeypatch: pytest.MonkeyPatch,
    *,
    class_names: dict[int, str] | None = None,
    cloaked_hwnds: set[int] | None = None,
    foreground_hwnd: int | None = None,
) -> SimpleNamespace:
    """Собирает фейковый user32 (+dwmapi) для чекера окклюзии: один
    видимый кандидат над целью, пересекающий регион захвата."""

    class _Win32Function:
        def __init__(self, callback) -> None:
            self._callback = callback
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._callback(*args)

    candidate_hwnd = 202
    # GA_ROOT-имитация: цель (101) и её foreground-клон считаются одним
    # корнем, чужой hwnd (999) — другим.
    root_map = {101: 101, 202: 202, 999: 999}

    def _get_window(hwnd: int, _command: int) -> int:
        return candidate_hwnd if int(hwnd) == 101 else 0

    def _get_pid(hwnd: int, pid_pointer) -> int:
        pid_pointer._obj.value = 77 if int(hwnd) == 101 else 88
        return 1

    def _is_visible(_hwnd: int) -> int:
        return 1

    def _get_rect(_hwnd: int, rect_pointer) -> int:
        rect_pointer._obj.left = 0
        rect_pointer._obj.top = 0
        rect_pointer._obj.right = 20
        rect_pointer._obj.bottom = 20
        return 1

    def _get_class_name(hwnd: int, buffer, _max_count: int) -> int:
        name = str((class_names or {}).get(int(hwnd), ""))
        buffer.value = name
        return len(name)

    def _dwm_cloaked(_hwnd, _attr, value_pointer, _size) -> int:
        # HWND в фейке не конвертируем через int(): c_void_p в ряде
        # сборок Python не поддерживает int() (ValueError на bytes).
        # Кандидат в этой фикстуре всегда один (202).
        value_pointer._obj.value = 1 if candidate_hwnd in (cloaked_hwnds or set()) else 0
        return 0

    def _get_foreground() -> int:
        return int(foreground_hwnd or 0)

    def _get_ancestor(hwnd: int, _flag: int) -> int:
        return root_map.get(int(hwnd), int(hwnd))

    user32 = SimpleNamespace(
        IsWindow=_Win32Function(lambda _hwnd: 1),
        GetWindowThreadProcessId=_Win32Function(_get_pid),
        GetWindow=_Win32Function(_get_window),
        IsWindowVisible=_Win32Function(_is_visible),
        IsIconic=_Win32Function(lambda _hwnd: 0),
        GetWindowRect=_Win32Function(_get_rect),
        GetClassNameW=_Win32Function(_get_class_name),
        GetForegroundWindow=_Win32Function(_get_foreground),
        GetAncestor=_Win32Function(_get_ancestor),
    )
    windll = SimpleNamespace(
        user32=user32,
        dwmapi=SimpleNamespace(DwmGetWindowAttribute=_Win32Function(_dwm_cloaked)),
    )
    monkeypatch.setattr(win32_backend.ctypes, "windll", windll, raising=False)
    monkeypatch.setattr(
        win32_backend,
        "_capture_region_rect",
        lambda _target_value, _profile: (0, 0, 20, 20),
    )
    return user32


def test_occlusion_checker_ignores_shell_taskbar_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Панель задач (Shell_TrayWnd) над регионом OCR не считается
    окклюзией: главный источник ложных срабатываний DXcam."""
    _install_occlusion_fake_api(
        monkeypatch,
        class_names={202: "Shell_TrayWnd"},
    )

    assert (
        win32_backend._win32_capture_region_occluded(_target(), OcrCaptureProfile())
    ) is False


def test_occlusion_checker_ignores_dwm_cloaked_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Невидимые DWM-cloaked UWP-окна (Widgets/InputHost) не считаются
    окклюзией, хотя IsWindowVisible возвращает для них True."""
    _install_occlusion_fake_api(monkeypatch, cloaked_hwnds={202})

    assert (
        win32_backend._win32_capture_region_occluded(_target(), OcrCaptureProfile())
    ) is False


def test_occlusion_checker_counts_real_visible_window_as_occluder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Обычное видимое окно чужого процесса над регионом OCR по-прежнему
    считается настоящей окклюзией (фильтр мусора не глушит чекер)."""
    _install_occlusion_fake_api(
        monkeypatch,
        class_names={202: "Chrome_WidgetWin_1"},
    )

    assert (
        win32_backend._win32_capture_region_occluded(_target(), OcrCaptureProfile())
    ) is True


def test_occlusion_checker_skips_when_target_is_foreground(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TZ (окклюзия DXcam): окно игры в фокусе => чекер возвращает False
    немедленно, даже если фейковый кандидат виден над регионом OCR."""
    _install_occlusion_fake_api(
        monkeypatch,
        class_names={202: "Chrome_WidgetWin_1"},
        foreground_hwnd=101,  # root цели == root foreground
    )

    assert (
        win32_backend._win32_capture_region_occluded(_target(), OcrCaptureProfile())
    ) is False


def test_occlusion_checker_still_runs_when_foreground_is_other_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Foreground — чужое окно (root не совпадает): ранний выход не
    срабатывает, чекер работает как раньше (кандидат = окклюзия)."""
    _install_occlusion_fake_api(
        monkeypatch,
        class_names={202: "Chrome_WidgetWin_1"},
        foreground_hwnd=999,
    )

    assert (
        win32_backend._win32_capture_region_occluded(_target(), OcrCaptureProfile())
    ) is True


def _install_foreground_api(
    monkeypatch: pytest.MonkeyPatch,
    *,
    foreground_hwnd: int,
    roots: dict[int, int],
) -> None:
    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(GA_ROOT=2))
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            GetForegroundWindow=lambda: foreground_hwnd,
            GetAncestor=lambda hwnd, _kind: roots.get(int(hwnd), 0),
        ),
    )


def test_screen_capture_foreground_guard_accepts_identical_hwnd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_foreground_api(monkeypatch, foreground_hwnd=101, roots={})

    _helpers._require_foreground_screen_capture_target_win32(
        _target(hwnd=101),
        backend_kind="dxcam",
        failure_marker=_PRE_CAPTURE_MARKER,
    )


def test_screen_capture_foreground_guard_accepts_shared_root_hwnd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_foreground_api(
        monkeypatch,
        foreground_hwnd=102,
        roots={101: 100, 102: 100},
    )

    _helpers._require_foreground_screen_capture_target_win32(
        _target(hwnd=101),
        backend_kind="mss",
        failure_marker=_PRE_CAPTURE_MARKER,
    )


def test_screen_capture_foreground_guard_rejects_same_pid_different_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_foreground_api(
        monkeypatch,
        foreground_hwnd=202,
        roots={101: 100, 202: 200},
    )

    with pytest.raises(RuntimeError, match=_PRE_CAPTURE_MARKER):
        _helpers._require_foreground_screen_capture_target_win32(
            _target(hwnd=101, pid=77),
            backend_kind="pyautogui",
            failure_marker=_PRE_CAPTURE_MARKER,
        )


def test_screen_capture_foreground_guard_fails_closed_for_zero_foreground(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_foreground_api(monkeypatch, foreground_hwnd=0, roots={101: 100})

    with pytest.raises(RuntimeError, match=_PRE_CAPTURE_MARKER):
        _helpers._require_foreground_screen_capture_target_win32(
            _target(),
            backend_kind="dxcam",
            failure_marker=_PRE_CAPTURE_MARKER,
        )


def _configured_pixel_backend(
    monkeypatch: pytest.MonkeyPatch,
    backend_name: str,
    guard,
):
    from PIL import Image

    api_calls: list[object] = []
    module = {
        "dxcam": dxcam_backend,
        "mss": mss_backend,
        "pyautogui": pyautogui_backend,
    }[backend_name]
    monkeypatch.setattr(module, "_require_visible_capture_target", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "_target_screen_capture_rect", lambda _target: (0, 0, 20, 20))
    monkeypatch.setattr(module, "_require_foreground_screen_capture_target", guard)

    if backend_name == "dxcam":
        import numpy as np

        class _Camera:
            def grab(self, *, region):
                api_calls.append(region)
                return np.zeros((20, 20, 3), dtype=np.uint8)

        backend = dxcam_backend.DxcamCaptureBackend()
        backend._camera = _Camera()
        return backend, api_calls

    if backend_name == "mss":
        class _Sct:
            def grab(self, monitor):
                api_calls.append(dict(monitor))
                return SimpleNamespace(size=(20, 20), rgb=b"\x00" * (20 * 20 * 3))

        backend = mss_backend.MssCaptureBackend()
        backend._sct = _Sct()
        return backend, api_calls

    def _screenshot(*, region):
        api_calls.append(region)
        return Image.new("RGB", (region[2], region[3]), "black")

    monkeypatch.setitem(
        sys.modules,
        "pyautogui",
        SimpleNamespace(size=lambda: (1920, 1080), screenshot=_screenshot),
    )
    return pyautogui_backend.PyAutoGuiCaptureBackend(), api_calls


@pytest.mark.parametrize("backend_name", ["dxcam", "mss", "pyautogui"])
@pytest.mark.parametrize(
    ("failed_check", "expected_marker", "expected_api_calls"),
    [
        (1, _PRE_CAPTURE_MARKER, 0),
        (2, _POST_CAPTURE_MARKER, 1),
    ],
)
def test_pixel_backends_discard_untrusted_capture_before_or_after_api(
    monkeypatch: pytest.MonkeyPatch,
    backend_name: str,
    failed_check: int,
    expected_marker: str,
    expected_api_calls: int,
) -> None:
    checked_markers: list[str] = []

    def _guard(_target, *, backend_kind: str, failure_marker: str) -> None:
        checked_markers.append(failure_marker)
        if len(checked_markers) == failed_check:
            raise RuntimeError(f"{backend_kind}: {failure_marker}")

    backend, api_calls = _configured_pixel_backend(monkeypatch, backend_name, _guard)

    with pytest.raises(RuntimeError, match=expected_marker):
        backend.capture_frame(_target(), OcrCaptureProfile())

    assert len(api_calls) == expected_api_calls
    assert checked_markers == (
        [_PRE_CAPTURE_MARKER]
        if failed_check == 1
        else [_PRE_CAPTURE_MARKER, _POST_CAPTURE_MARKER]
    )


@pytest.mark.parametrize("marker", [_PRE_CAPTURE_MARKER, _POST_CAPTURE_MARKER])
def test_foreground_capture_error_falls_back_to_printwindow(marker: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаг capture_printwindow_background_fallback=True сохраняет прежнее
    поведение: потеря foreground у pixel-бэкенда (несмарт-режим) рерутит в
    PrintWindow, а не роняет capture_failed: OCR обязан читать окно в фоне."""

    class _RejectedBackend:
        kind = "dxcam"

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            raise RuntimeError(f"dxcam: {marker}")

    class _FallbackBackend:
        kind = "mss"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "unsafe-frame"

    class _PrintWindowBackend:
        kind = "printwindow"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "printwindow-frame"

    monkeypatch.setattr(sys, "platform", "win32")
    fallback = _FallbackBackend()
    printwindow = _PrintWindowBackend()
    backend = Win32CaptureBackend(
        selection="dxcam",
        printwindow_background_fallback=True,
    )
    backend._backends = [_RejectedBackend(), fallback]
    backend._printwindow_backend = printwindow

    frame = backend.capture_frame(_target(foreground=False), OcrCaptureProfile())

    assert frame == "printwindow-frame"
    assert fallback.calls == 0
    assert printwindow.calls == 1
    assert backend.last_backend_kind == "printwindow"
    assert backend.last_capture_content_trusted is True


@pytest.mark.parametrize("selection", ["auto", "dxcam", "mss", "pyautogui"])
def test_non_smart_occluded_capture_error_does_not_fallback_to_printwindow(
    monkeypatch: pytest.MonkeyPatch, selection: str
) -> None:
    """Явная окклюзия в несмарт-режимах — жёсткая ошибка качества кадра:
    фолбэк в PrintWindow запрещён (смысл — не читать чужие пиксели как свои).
    Для `smart` рерут при окклюзии намеренный: см.
    test_smart_post_capture_occlusion_reroutes_to_printwindow."""

    class _PixelBackend:
        kind = "dxcam"

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            raise RuntimeError(
                "dxcam: capture_region_occluded_by_other_window"
            )

    class _PrintWindowBackend:
        kind = "printwindow"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "printwindow-frame"

    monkeypatch.setattr(sys, "platform", "win32")
    printwindow = _PrintWindowBackend()
    backend = Win32CaptureBackend(selection=selection)
    backend._backends = [_PixelBackend()]
    backend._printwindow_backend = printwindow

    with pytest.raises(
        RuntimeError, match="capture_region_occluded_by_other_window"
    ):
        backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert printwindow.calls == 0


@pytest.mark.parametrize("marker", [_PRE_CAPTURE_MARKER, _POST_CAPTURE_MARKER])
@pytest.mark.parametrize("selection", ["auto", "dxcam", "mss", "pyautogui"])
def test_pixel_capture_focus_loss_does_not_fallback_to_printwindow_by_default(
    monkeypatch: pytest.MonkeyPatch, marker: str, selection: str
) -> None:
    """Guard (ТЗ 4.2): при потере фокуса пиксельный бэкенд НЕ молча рерутится
    в PrintWindow (чёрные кадры на DirectX). Ошибка поднимается дальше —
    менеджер переводит поток в тихую паузу."""
    class _PixelBackend:
        kind = selection

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            raise RuntimeError(f"{selection}: {marker}")

    class _PrintWindowBackend:
        kind = "printwindow"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "printwindow-frame"

    monkeypatch.setattr(sys, "platform", "win32")
    pixel = _PixelBackend()
    printwindow = _PrintWindowBackend()
    backend = Win32CaptureBackend(
        selection=selection,
        printwindow_background_fallback=False,
        occlusion_checker=lambda _target, _profile: False,
    )
    backend._backends = [pixel]
    backend._printwindow_backend = printwindow

    with pytest.raises(
        RuntimeError,
        match="target_not_foreground_for_screen_capture|foreground_changed_during_screen_capture",
    ):
        backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert printwindow.calls == 0


@pytest.mark.parametrize("marker", [_PRE_CAPTURE_MARKER])
def test_pixel_capture_focus_loss_falls_back_to_printwindow_when_enabled(
    monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    """Флаг capture_printwindow_background_fallback=True возвращает прежнее
    поведение: рерут в PrintWindow, чтобы OCR продолжал читать фоновое окно."""
    class _PixelBackend:
        kind = "dxcam"

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            raise RuntimeError(f"dxcam: {marker}")

    class _PrintWindowBackend:
        kind = "printwindow"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "printwindow-frame"

    monkeypatch.setattr(sys, "platform", "win32")
    pixel = _PixelBackend()
    printwindow = _PrintWindowBackend()
    backend = Win32CaptureBackend(
        selection="dxcam",
        printwindow_background_fallback=True,
        occlusion_checker=lambda _target, _profile: False,
    )
    backend._backends = [pixel]
    backend._printwindow_backend = printwindow

    frame = backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert frame == "printwindow-frame"
    assert printwindow.calls == 1
    assert backend.last_backend_kind == "printwindow"


@pytest.mark.parametrize("marker", [_PRE_CAPTURE_MARKER, _POST_CAPTURE_MARKER])
def test_smart_foreground_capture_error_reroutes_to_printwindow(
    monkeypatch: pytest.MonkeyPatch,
    marker: str,
) -> None:
    class _RejectedBackend:
        kind = "dxcam"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            raise RuntimeError(f"dxcam: {marker}")

    class _PrintWindowBackend:
        kind = "printwindow"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "printwindow-frame"

    class _SkippedPixelBackend:
        def __init__(self, kind: str) -> None:
            self.kind = kind
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "unsafe-frame"

    monkeypatch.setattr(sys, "platform", "win32")
    rejected = _RejectedBackend()
    skipped_mss = _SkippedPixelBackend("mss")
    skipped_pyautogui = _SkippedPixelBackend("pyautogui")
    printwindow = _PrintWindowBackend()
    backend = Win32CaptureBackend(
        selection="smart",
        occlusion_checker=lambda _target, _profile: False,
    )
    backend._dxcam_backend = rejected
    backend._mss_backend = skipped_mss
    backend._pyautogui_backend = skipped_pyautogui
    backend._printwindow_backend = printwindow
    backend._backends = [rejected, skipped_mss, skipped_pyautogui, printwindow]

    frame = backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert frame == "printwindow-frame"
    assert rejected.calls == 1
    assert skipped_mss.calls == 0
    assert skipped_pyautogui.calls == 0
    assert printwindow.calls == 1
    assert backend.last_backend_kind == "printwindow"
    assert backend.last_capture_content_trusted is True


@pytest.mark.parametrize("selection", ["auto", "dxcam", "mss", "pyautogui"])
def test_explicit_pixel_backend_returns_occluded_foreground_frame(
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    """TZ (окклюзия DXcam): при активном foreground-окне чекер окклюзии
    для не-smart pixel-выборок НЕ вызывается вовсе — кадр возвращается
    доверенным без ложных флагов окклюзии (захват больше не "stalled")."""
    class _PixelBackend:
        kind = selection

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "unsafe-frame"

    occlusion_checks: list[bool] = []

    def _occlusion_checker(_target, _profile) -> bool:
        occlusion_checks.append(True)
        return True

    monkeypatch.setattr(sys, "platform", "win32")
    pixel_backend = _PixelBackend()
    backend = Win32CaptureBackend(
        selection=selection,
        occlusion_checker=_occlusion_checker,
    )
    backend._backends = [pixel_backend]

    frame = backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert frame == "unsafe-frame"
    assert pixel_backend.calls == 1
    # Чекер при фокусе не запускается: ни pre-grab, ни post-grab.
    assert len(occlusion_checks) == 0
    assert backend.last_capture_region_occluded is False
    assert backend.last_capture_content_trusted is True
    assert backend.last_capture_untrusted_reason == ""


@pytest.mark.parametrize("selection", ["auto", "dxcam", "mss", "pyautogui"])
def test_pixel_backend_returns_frame_that_becomes_occluded(
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    """TZ (окклюзия DXcam): для не-smart pixel-выборок при активном
    foreground-окне окклюзия не проверяется ни до, ни после захвата —
    кадр всегда доверенный, чекер молчит."""
    class _PixelBackend:
        kind = "dxcam" if selection == "auto" else selection

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "unsafe-frame"

    occlusion_checks: list[bool] = []

    def _occlusion_checker(_target, _profile) -> bool:
        occlusion_checks.append(True)
        return True

    monkeypatch.setattr(sys, "platform", "win32")
    pixel_backend = _PixelBackend()
    backend = Win32CaptureBackend(
        selection=selection,
        occlusion_checker=_occlusion_checker,
    )
    backend._backends = [pixel_backend]

    frame = backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert frame == "unsafe-frame"
    assert pixel_backend.calls == 1
    assert len(occlusion_checks) == 0
    assert backend.last_capture_region_occluded is False
    assert backend.last_capture_content_trusted is True
    assert backend.last_capture_untrusted_reason == ""


@pytest.mark.parametrize("selection", ["auto", "dxcam", "mss", "pyautogui"])
def test_occlusion_checker_failure_does_not_reject_foreground_pixel_capture(
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    """Сбой чекера окклюзии при активном foreground-окне трактуется как
    «регион свободен»: кадр возвращается, окклюзия не фиксируется."""
    class _PixelBackend:
        kind = "dxcam" if selection == "auto" else selection

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return "frame"

    def _broken_checker(_target, _profile) -> bool:
        raise RuntimeError("checker exploded")

    monkeypatch.setattr(sys, "platform", "win32")
    pixel_backend = _PixelBackend()
    backend = Win32CaptureBackend(
        selection=selection,
        occlusion_checker=_broken_checker,
    )
    backend._backends = [pixel_backend]

    frame = backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert frame == "frame"
    assert pixel_backend.calls == 1
    assert backend.last_capture_region_occluded is False
    assert backend.last_capture_content_trusted is True
    assert backend.last_capture_untrusted_reason == ""


def test_smart_post_capture_occlusion_reroutes_to_printwindow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Backend:
        def __init__(self, kind: str, frame: str) -> None:
            self.kind = kind
            self.frame = frame
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return self.frame

    occlusion_checks: list[bool] = []

    def _occlusion_checker(_target, _profile) -> bool:
        occlusion_checks.append(True)
        return len(occlusion_checks) == 2

    monkeypatch.setattr(sys, "platform", "win32")
    pixel_backend = _Backend("dxcam", "unsafe-frame")
    printwindow = _Backend("printwindow", "printwindow-frame")
    backend = Win32CaptureBackend(
        selection="smart",
        occlusion_checker=_occlusion_checker,
    )
    backend._dxcam_backend = pixel_backend
    backend._printwindow_backend = printwindow
    backend._backends = [pixel_backend, printwindow]

    frame = backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert frame == "printwindow-frame"
    assert pixel_backend.calls == 1
    assert printwindow.calls == 1
    assert len(occlusion_checks) == 2
    assert backend.last_backend_kind == "printwindow"
    assert backend.last_capture_region_occluded is True
    assert backend.last_capture_content_trusted is True


def test_printwindow_occluded_foreground_does_not_fallback_to_pixel_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Backend:
        def __init__(self, kind: str, *, available: bool = True) -> None:
            self.kind = kind
            self.available = available
            self.calls = 0

        def is_available(self) -> bool:
            return self.available

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return f"{self.kind}-frame"

    monkeypatch.setattr(sys, "platform", "win32")
    printwindow = _Backend("printwindow", available=False)
    pixel_backends = [_Backend("dxcam"), _Backend("mss"), _Backend("pyautogui")]
    backend = Win32CaptureBackend(
        selection="printwindow",
        occlusion_checker=lambda _target, _profile: True,
    )
    backend._printwindow_backend = printwindow
    backend._backends = [printwindow, *pixel_backends]

    with pytest.raises(RuntimeError, match="printwindow_unavailable"):
        backend.capture_frame(_target(foreground=True), OcrCaptureProfile())

    assert printwindow.calls == 0
    assert all(item.calls == 0 for item in pixel_backends)


def test_smart_background_uses_only_printwindow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Backend:
        def __init__(self, kind: str) -> None:
            self.kind = kind
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def capture_frame(self, _target, _profile):
            self.calls += 1
            return f"{self.kind}-frame"

    monkeypatch.setattr(sys, "platform", "win32")
    backend = Win32CaptureBackend(selection="smart")
    printwindow = _Backend("printwindow")
    pixel_backends = [_Backend("dxcam"), _Backend("mss"), _Backend("pyautogui")]
    backend._printwindow_backend = printwindow
    backend._backends = [*pixel_backends, printwindow]

    frame = backend.capture_frame(_target(foreground=False), OcrCaptureProfile())

    assert frame == "printwindow-frame"
    assert printwindow.calls == 1
    assert all(item.calls == 0 for item in pixel_backends)


def test_plugin_default_capture_backend_is_dxcam() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    config = tomllib.loads(
        (repo_root / "plugin.toml").read_text(encoding="utf-8")
    )

    # Стартовый дефолт — DXcam; 'smart' остаётся фолбэком только для
    # невалидных значений при очистке конфига (см. _coerce_ocr_capture_backend).
    assert config["ocr_reader"]["capture_backend"] == "dxcam"
