#!/usr/bin/env python3
"""Temporary diagnostic script to enumerate and log windows with basic filtering."""
from __future__ import annotations

import sys
import time
from pathlib import Path

# Add project root to path
project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

try:
    import win32gui
    import win32process
except ImportError:
    print("ERROR: pywin32 not installed. Run: pip install pywin32")
    sys.exit(1)

import psutil

# Re-export constants for consistency
from ocr_runtime_types import (
    _HELPER_CLASS_NAMES,
    _AUTO_TARGET_DENY_PROCESS_NAMES,
    _OVERLAY_PROCESS_NAME_SUBSTRINGS,
    _OVERLAY_WINDOW_TITLE_SUBSTRINGS,
    _looks_like_self_window_path,
    _looks_like_self_window_title,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def foreground_window_handle() -> int:
    try:
        return int(win32gui.GetForegroundWindow())
    except Exception:
        return 0

def root_window_handle(hwnd: int) -> int:
    if not hwnd:
        return 0
    try:
        from ctypes import windll
        root = int(windll.user32.GetAncestor(int(hwnd), 2))
        return root or int(hwnd)
    except Exception:
        return int(hwnd)


# ---------------------------------------------------------------------------
# Window Enumeration with Basic Validation
# ---------------------------------------------------------------------------

def enumerate_and_count_windows():
    """Enumerate all visible windows and categorize them."""
    window_records = []
    foreground_hwnd = foreground_window_handle()

    def callback(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        is_minimized = bool(win32gui.IsIconic(hwnd))
        rect = win32gui.GetWindowRect(hwnd)
        width = max(0, rect[2] - rect[0])
        height = max(0, rect[3] - rect[1])
        title = win32gui.GetWindowText(hwnd)
        if not title or len(title) < 2:
            return
        class_name = win32gui.GetClassName(hwnd)
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        area = width * height
        window_records.append({
            "hwnd": hwnd,
            "title": title,
            "pid": int(pid),
            "class_name": class_name,
            "width": width,
            "height": height,
            "area": area,
            "is_minimized": is_minimized,
        })

    win32gui.EnumWindows(callback, None)

    # Resolve process names
    process_metadata = {}
    for record in window_records:
        pid = int(record["pid"])
        if pid not in process_metadata:
            try:
                proc = psutil.Process(pid)
                process_metadata[pid] = (str(proc.name() or ""), str(proc.exe() or ""))
            except Exception:
                process_metadata[pid] = ("", "")

    # Basic candidate building
    qualifying_windows = []
    disqualified_windows = []

    for record in window_records:
        pid = int(record["pid"])
        process_name, exe_path = process_metadata.get(pid, ("", ""))
        lowered_process_name = (process_name or "").strip().lower()
        lowered_class_name = (record["class_name"] or "").strip().lower()
        title = record["title"]
        width = record["width"]
        height = record["height"]
        area = record["area"]
        is_minimized = record["is_minimized"]

        # 1. Size check
        if area and area < (400 * 300):
            disqualified_windows.append({
                "title": title,
                "reason": "excluded_small_or_hidden_window",
                "size": f"{width}x{height}",
                "area": area,
                "process": process_name,
            })
            continue

        # 2. UI guards (self detection)
        if _looks_like_self_window_path(exe_path) or _looks_like_self_window_title(title):
            disqualified_windows.append({
                "title": title,
                "reason": "excluded_self_window",
                "process": process_name,
                "exe_path": exe_path,
            })
            continue

        # 3. Helper classes
        if lowered_class_name in _HELPER_CLASS_NAMES:
            disqualified_windows.append({
                "title": title,
                "reason": "excluded_helper_window",
                "class_name": lowered_class_name,
                "process": process_name,
            })
            continue

        # 4. Overlay title matches
        if any(token in title for token in _OVERLAY_WINDOW_TITLE_SUBSTRINGS):
            disqualified_windows.append({
                "title": title,
                "reason": "excluded_overlay_window",
                "overlay_substring": " ".join(_OVERLAY_WINDOW_TITLE_SUBSTRINGS),
                "process": process_name,
            })
            continue

        # 5. Overlay process matches
        if lowered_process_name and any(token in lowered_process_name for token in _OVERLAY_PROCESS_NAME_SUBSTRINGS):
            disqualified_windows.append({
                "title": title,
                "reason": "excluded_overlay_window",
                "overlay_substring": " ".join(_OVERLAY_PROCESS_NAME_SUBSTRINGS),
                "process": process_name,
            })
            continue

        # 6. Chrome widget + self detection
        if lowered_class_name.startswith("chrome_widgetwin") and _looks_like_self_window_title(title):
            disqualified_windows.append({
                "title": title,
                "reason": "excluded_self_window",
                "class_name": lowered_class_name,
                "process": process_name,
            })
            continue

        # 7. Denylist processes
        if lowered_process_name and lowered_process_name in _AUTO_TARGET_DENY_PROCESS_NAMES:
            disqualified_windows.append({
                "title": title,
                "reason": "excluded_non_game_process",
                "process": process_name,
                "denylist": " ".join(_AUTO_TARGET_DENY_PROCESS_NAMES),
            })
            continue

        qualifying_windows.append({
            "title": title,
            "process": process_name,
            "pid": pid,
            "class_name": lowered_class_name,
            "size": f"{width}x{height}",
            "area": area,
        })

    return {
        "total_windows": len(window_records),
        "qualifying_windows": qualifying_windows,
        "disqualified_windows": disqualified_windows,
        "foreground_hwnd": foreground_hwnd,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def print_banner():
    print("=" * 80)
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Diagnostics: Windows Enumeration")
    print("=" * 80)
    print()

def main():
    print_banner()

    result = enumerate_and_count_windows()

    print(f"Total visible windows: {result['total_windows']}")
    print(f"Qualifying windows:    {len(result['qualifying_windows'])}")
    print(f"Disqualified windows:  {len(result['disqualified_windows'])}")
    print(f"Foreground HWND:        {result['foreground_hwnd']}")
    print()

    if result['qualifying_windows']:
        print("--> QUALIFYING WINDOWS")
        print("-" * 80)
        for w in result["qualifying_windows"]:
            print(f"PROCESS: {w['process']:20s} | TITLE: {w['title'][:60]:60s}")
            print(f"          PID: {w['pid']:6d} | CLASS: {w['class_name']:36s}")
            print(f"          SIZE: {w['size']:10s} | AREA:  {w['area']:10d}")
            print()

    if result["disqualified_windows"]:
        print("--> DISQUALIFIED WINDOWS")
        print("-" * 80)
        for w in result["disqualified_windows"]:
            print(f"REASON:       {w['reason']}")
            print(f"PROCESS:      {w.get('process', 'N/A'):20s}")
            print(f"TITLE:        {w['title'][:80]:80s}")
            if "overlay_substring" in w:
                print(f"OVERLAY:      {w['overlay_substring']}")
            if "size" in w:
                print(f"SIZE:         {w['size']}")
            print()

    print("=" * 80)
    print("Done.")
    print("=" * 80)


if __name__ == "__main__":
    main()