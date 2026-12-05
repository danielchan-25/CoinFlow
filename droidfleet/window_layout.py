"""Window placement in the Windows monitor work area."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from typing import Sequence

PREFERRED_CLIENT = (1024, 813)
UNKNOWN_DEVICE_SIZE = (9, 20)
BASE_DPI = 96


@dataclass(frozen=True)
class Bounds:
    x: int
    y: int
    width: int
    height: int

    @classmethod
    def from_rect(cls, area: wintypes.RECT) -> Bounds:
        return cls(area.left, area.top, area.right - area.left, area.bottom - area.top)

    def fit(self, area: Bounds) -> Bounds:
        width, height = min(self.width, area.width), min(self.height, area.height)
        return Bounds(max(area.x, min(self.x, area.x + area.width - width)),
                      max(area.y, min(self.y, area.y + area.height - height)), width, height)


@dataclass(frozen=True)
class Display:
    work: Bounds
    dpi: int = BASE_DPI

    def pixels(self, value: float) -> int:
        return round(value * self.dpi / BASE_DPI)


@dataclass(frozen=True)
class Placement:
    bounds: Bounds
    dpi: int
    maximized: bool = False

    @classmethod
    def read(cls, value: object) -> Placement | None:
        if not isinstance(value, dict):
            return None
        fields = [value.get(key) for key in ("x", "y", "width", "height", "dpi")]
        if any(type(field) is not int for field in fields):
            return None
        x, y, width, height, dpi = fields
        if width <= 0 or height <= 0 or not 48 <= dpi <= 768:
            return None
        return cls(Bounds(x, y, width, height), dpi, value.get("maximized") is True)

    def settings(self) -> dict:
        return {**vars(self.bounds), "dpi": self.dpi, "maximized": self.maximized}


def initial_bounds(display: Display, frame: tuple[int, int], saved: Placement | None) -> Bounds:
    work = display.work
    if saved is not None:
        scale = display.dpi / saved.dpi
        return Bounds(saved.bounds.x, saved.bounds.y, max(1, round(saved.bounds.width * scale)),
                      max(1, round(saved.bounds.height * scale))).fit(work)
    width = min(work.width, display.pixels(PREFERRED_CLIENT[0]) + frame[0])
    height = min(work.height, display.pixels(PREFERRED_CLIENT[1]) + frame[1])
    return Bounds(work.x + (work.width - width) // 2, work.y + (work.height - height) // 2, width, height)


def projection_size(device: tuple[int, int], available: tuple[int, int]) -> tuple[int, int]:
    width, height = device
    scale = min(max(1, available[0]) / width, max(1, available[1]) / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def projection_layout(devices: Sequence[tuple[int, int]], available: tuple[int, int], *,
                      gap: int = 0, caption: int = 0) -> list[Bounds]:
    """Arrange at most two devices per row, with each image keeping its own aspect ratio."""
    if not devices:
        return []
    width, height = available
    rows = [devices[index:index + 2] for index in range(0, len(devices), 2)]
    ratios = [[w / h for w, h in row] for row in rows]
    image_height = min((height - gap * (len(rows) - 1)) // len(rows) - caption,
                       *(int((width - gap * (len(row) - 1)) / sum(row)) for row in ratios))
    if image_height <= 0:
        return []
    widths = [[max(1, int(value * image_height)) for value in row] for row in ratios]
    row_widths = [sum(row) + gap * (len(row) - 1) for row in widths]
    if max(row_widths) > width:
        return []
    tile_height = image_height + caption
    cells = []
    for index, (row, row_width) in enumerate(zip(widths, row_widths)):
        x = (max(row_widths) - row_width) // 2
        for tile_width in row:
            cells.append(Bounds(x, index * (tile_height + gap), tile_width, tile_height))
            x += tile_width + gap
    return cells


class MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


_user32 = ctypes.windll.user32
_user32.MonitorFromRect.argtypes = (ctypes.POINTER(wintypes.RECT), wintypes.DWORD)
_user32.MonitorFromRect.restype = wintypes.HANDLE
_user32.MonitorFromPoint.argtypes = (wintypes.POINT, wintypes.DWORD)
_user32.MonitorFromPoint.restype = wintypes.HANDLE
_user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
_user32.MonitorFromWindow.restype = wintypes.HANDLE
_user32.GetMonitorInfoW.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfo))
_user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
_user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
_user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
_user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, wintypes.UINT)


def get_display(hwnd: int | None = None, *, near: Bounds | None = None) -> Display | None:
    nearest = 2
    if hwnd is not None:
        monitor = _user32.MonitorFromWindow(hwnd, nearest)
    elif near is not None:
        rect = wintypes.RECT(near.x, near.y, near.x + near.width, near.y + near.height)
        monitor = _user32.MonitorFromRect(ctypes.byref(rect), nearest)
    else:
        pointer = wintypes.POINT()
        _user32.GetCursorPos(ctypes.byref(pointer))
        monitor = _user32.MonitorFromPoint(pointer, nearest)
    info = MonitorInfo(ctypes.sizeof(MonitorInfo))
    if not monitor or not _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    dpi = BASE_DPI
    try:
        if hwnd is not None:
            _user32.GetDpiForWindow.argtypes = (wintypes.HWND,)
            dpi = _user32.GetDpiForWindow(hwnd) or BASE_DPI
        else:
            read_dpi = ctypes.windll.shcore.GetDpiForMonitor
            read_dpi.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT))
            x, y = wintypes.UINT(), wintypes.UINT()
            if read_dpi(monitor, 0, ctypes.byref(x), ctypes.byref(y)) == 0 and x.value:
                dpi = x.value
    except (AttributeError, OSError):
        pass
    return Display(Bounds.from_rect(info.work), dpi)


def frame_size(hwnd: int, display: Display) -> tuple[int, int]:
    rect = wintypes.RECT()
    try:
        adjust = _user32.AdjustWindowRectExForDpi
        adjust.argtypes = (ctypes.POINTER(wintypes.RECT), wintypes.DWORD,
                           wintypes.BOOL, wintypes.DWORD, wintypes.UINT)
        if adjust(ctypes.byref(rect), _user32.GetWindowLongW(hwnd, -16), False,
                  _user32.GetWindowLongW(hwnd, -20), display.dpi):
            return rect.right - rect.left, rect.bottom - rect.top
    except AttributeError:
        pass
    return display.pixels(16), display.pixels(39)


def get_bounds(hwnd: int) -> Bounds | None:
    rect = wintypes.RECT()
    return Bounds.from_rect(rect) if _user32.GetWindowRect(hwnd, ctypes.byref(rect)) else None


def set_bounds(hwnd: int, bounds: Bounds) -> None:
    _user32.SetWindowPos(hwnd, None, bounds.x, bounds.y, bounds.width, bounds.height, 0x0014)
