#!/usr/bin/env python3
"""CoinFlow 控制台：内嵌手机画面 + 一键运行各 App 脚本。

- 启动后自动找当前在线的 adb 设备，并把画面嵌进窗口（优先 scrcpy，失败退回截图轮询）。
- 右侧按 App 选择模式后点「运行」，脚本输出实时显示在下方日志区。
- 不改变任何现有规则；只是把 soda / douyin / kuaishou 的入口收拢到一个界面。
"""

from __future__ import annotations

import ctypes
import io
import ipaddress
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

import tkinter as tk
from tkinter import font as tkfont, messagebox, simpledialog, ttk
from PIL import Image, ImageTk

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from droidfleet import alerts, earnings, log_storage, paste, screen_power, window_layout
from droidfleet.device import AdbError
from droidfleet.rules import RuleError, load_rules

APP_NAME = "CoinFlow"
APP_TITLE = f"{APP_NAME} 控制台"
CREATE_NO_WINDOW = 0x08000000
CONSOLE_LOG = "控制台"

GWL_STYLE = -16
WS_CHILD = 0x40000000
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_VISIBLE = 0x10000000
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_ASYNCWINDOWPOS = 0x4000
EMBEDDED_RESIZE_INTERVAL_MS = 150
EMBED_RETRY_SECONDS = (5, 15, 45, 120, 300)
LOG_LINE_LIMIT = 3000
ACTIVITY_PANE_WIDTH = 420

user32 = ctypes.windll.user32
user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT)
user32.SetParent.argtypes = (wintypes.HWND, wintypes.HWND)
user32.SetParent.restype = wintypes.HWND
user32.GetParent.argtypes = (wintypes.HWND,)
user32.GetParent.restype = wintypes.HWND


# --------------------------------------------------------------------------- 环境

def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def first_existing(*paths: str) -> str | None:
    for item in paths:
        found = shutil.which(item)
        if found:
            return found
        if Path(item).is_file():
            return item
    return None


def find_adb() -> str | None:
    local = os.environ.get("LOCALAPPDATA", "")
    return first_existing("adb", str(Path(local) / "Android" / "platform-tools" / "adb.exe"))


def find_scrcpy() -> str | None:
    local = os.environ.get("LOCALAPPDATA", "")
    return first_existing("scrcpy", str(Path(local) / "scrcpy" / "scrcpy.exe"))


def find_python() -> str:
    override = os.environ.get("DROIDFLEET_PYTHON")
    if override:
        return override
    if not getattr(sys, "frozen", False):
        return sys.executable
    local = os.environ.get("LOCALAPPDATA", "")
    venv = os.environ.get("VIRTUAL_ENV")
    path_python = shutil.which("python")
    if path_python and Path(path_python).parent.name.lower() == "windowsapps":
        path_python = None
    candidates = [
        str(Path(venv) / "Scripts" / "python.exe") if venv else "",
        path_python,
        str(Path(local) / "Programs" / "Python" / "Python311" / "python.exe"),
    ]
    for item in candidates:
        if item and (shutil.which(item) or Path(item).is_file()):
            return item
    return "python"


ADB = find_adb()
SCRCPY = find_scrcpy()
PYTHON = find_python()
BASE = app_dir()
SCRIPTS = BASE / "scripts"


def child_env() -> dict:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    parts = []
    if ADB:
        parts.append(str(Path(ADB).parent))
    if SCRCPY:
        parts.append(str(Path(SCRCPY).parent))
    parts.append(env.get("PATH", ""))
    env["PATH"] = ";".join(p for p in parts if p)
    return env


def log_directory() -> Path:
    rules_path = Path(os.environ.get("DROIDFLEET_RULES_DIR") or "rules").expanduser()
    try:
        directory = load_rules(root=BASE / rules_path).get("logging.dir", "logs")
    except (OSError, RuleError, ValueError):
        directory = "logs"
    return BASE / str(directory)


def format_log_size(size: int) -> str:
    for unit, factor in (("GB", 10**9), ("MB", 10**6), ("KB", 10**3)):
        if size >= factor:
            return f"{size / factor:.1f} {unit}"
    return f"{size} B"


def adb_run(args, serial: str | None = None, timeout: float = 15) -> subprocess.CompletedProcess:
    cmd = [ADB] if ADB else ["adb"]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=child_env(),
                          creationflags=CREATE_NO_WINDOW)


def device_report() -> list[tuple[str, str]] | None:
    """读取设备列表，ADB 查询失败时返回 None。"""
    try:
        result = adb_run(["devices"], timeout=6)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    items = []
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            items.append((parts[0], parts[1]))
    return items


def device_hardware_ids(items: list[tuple[str, str]] | None) -> dict[str, str]:
    """Read device identity independently of its USB or wireless ADB endpoint."""
    def read(serial: str) -> str | None:
        try:
            result = adb_run(["shell", "getprop", "ro.serialno"], serial, timeout=2.5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        identity = result.stdout.strip()
        if (result.returncode == 0 and re.fullmatch(r"[A-Za-z0-9._-]{4,128}", identity)
                and identity.lower() not in {"unknown", "null", "0123456789abcdef"} and identity.strip("0")):
            return identity
        return None

    online = [serial for serial, state in (items or ()) if state == "device"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return {serial: identity for serial, identity in zip(online, pool.map(read, online)) if identity is not None}


def preferred_device_transports(online: list[str], hardware: dict[str, str], busy: set[str],
                                requested: str | None) -> dict[str, str]:
    groups: dict[tuple[bool, str], list[str]] = {}
    for serial in online:
        groups.setdefault((serial in hardware, hardware.get(serial, serial)), []).append(serial)
    aliases = {}
    for connections in groups.values():
        chosen = min(connections, key=lambda serial: (serial not in busy, serial != requested,
                                                      ":" in serial or "_adb-tls" in serial))
        aliases.update(dict.fromkeys(connections, chosen))
    return aliases


def wireless_endpoint(address: str, port: str) -> str:
    try:
        host = ipaddress.IPv4Address(address)
    except ipaddress.AddressValueError as error:
        raise ValueError("请输入由四段数字组成的 IPv4 地址。") from error
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("调试端口必须在 1 到 65535 之间。")
    return f"{host}:{int(port)}"


class WirelessDialog(simpledialog.Dialog):
    def __init__(self, parent, saved: str):
        self.initial_address, _, self.initial_port = saved.rpartition(":")
        try:
            wireless_endpoint(self.initial_address, self.initial_port)
        except ValueError:
            self.initial_address, self.initial_port = "", ""
        super().__init__(parent, title="无线连接")

    @staticmethod
    def address_input(value: str) -> bool:
        return re.fullmatch(r"[0-9]{0,3}(?:\.[0-9]{0,3}){0,3}", value) is not None

    @staticmethod
    def port_input(value: str) -> bool:
        return re.fullmatch(r"[0-9]{0,5}", value) is not None

    def body(self, parent):
        ttk.Label(parent, text="使用手机「无线调试」主页面的地址和端口。\n通过 EasyTier 时填写手机的虚拟 IP。",
                  justify="left").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        self.address = tk.StringVar(parent, value=self.initial_address)
        self.port = tk.StringVar(parent, value=self.initial_port)
        ttk.Label(parent, text="IP 地址").grid(row=1, column=0, sticky="w", padx=(0, 8))
        entry = ttk.Entry(parent, textvariable=self.address, width=19, validate="key",
                          validatecommand=(parent.register(self.address_input), "%P"))
        entry.grid(row=1, column=1, sticky="ew")
        ttk.Label(parent, text="端口号").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        ttk.Entry(parent, textvariable=self.port, width=8, validate="key",
                  validatecommand=(parent.register(self.port_input), "%P")).grid(
                      row=2, column=1, sticky="w", pady=(6, 0))
        return entry

    def buttonbox(self):
        box = ttk.Frame(self, padding=(8, 0, 8, 5))
        ttk.Button(box, text="连接", command=self.ok, default="active").pack(side="left", padx=4)
        ttk.Button(box, text="取消", command=self.cancel).pack(side="left", padx=4)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)
        box.pack()

    def validate(self):
        try:
            self.result = wireless_endpoint(self.address.get(), self.port.get())
        except ValueError as error:
            messagebox.showerror("无线连接", str(error), parent=self)
            return False
        return True


def connect_wireless_device(endpoint: str) -> tuple[bool, str]:
    state = dict(device_report() or ()).get(endpoint)
    if state == "device":
        return True, ""
    try:
        if state == "offline":
            adb_run(["disconnect", endpoint], timeout=5)
        result = adb_run(["connect", endpoint], timeout=15)
    except subprocess.TimeoutExpired:
        return False, "连接超时。请检查手机的调试端口和网络是否可达。"
    except OSError as error:
        return False, f"无法启动 ADB：{error}"

    detail = (result.stdout.strip() or result.stderr.strip()).splitlines()
    reason = detail[-1] if detail else "ADB 未返回连接结果"
    response = " ".join(detail).lower()
    if "10061" in response or "connection refused" in response:
        return False, "目标端口拒绝连接。请保持手机无线调试开启，并使用主页面显示的当前调试端口。"
    if "10060" in response or "timed out" in response:
        return False, "目标端口无响应。请检查 EasyTier 节点是否在线，并核对手机主页面的端口。"
    if "failed to authenticate" in response or "authentication failed" in response:
        return False, "ADB 身份验证失败。请在手机「无线调试」的已配对设备中检查此电脑。"

    failed = result.returncode != 0 or "cannot connect" in response or "failed to connect" in response
    deadline = time.monotonic() + 10
    while True:
        state = dict(device_report() or ()).get(endpoint)
        if state == "device":
            return True, ""
        if state == "unauthorized":
            return False, "手机尚未授权。请检查无线调试的已配对设备。"
        remaining = deadline - time.monotonic()
        if failed or remaining <= 0:
            break
        time.sleep(min(0.5, remaining))

    if not failed and state == "offline":
        return False, "ADB 连接未完成，设备仍离线。请核对手机当前调试端口和配对状态。"
    if not failed and response.startswith(("connected to ", "already connected to ")):
        return False, "ADB 还未将设备登记为在线。请检查手机无线调试及已配对设备状态。"
    return False, f"{reason}。请核对无线调试主页面的端口。"


# --------------------------------------------------------------------------- 窗口内嵌

def find_window(title: str, timeout: float = 8.0) -> int | None:
    end = time.time() + timeout
    while time.time() < end:
        found: list[int] = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def callback(hwnd, _param):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value == title:
                    found.append(hwnd)
                    return False
            return True

        user32.EnumWindows(callback, 0)
        if found:
            return found[0]
        time.sleep(0.15)
    return None


class _JobLimits(ctypes.Structure):
    """Windows JOBOBJECT_EXTENDED_LIMIT_INFORMATION for embedded scrcpy only."""

    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD), ("io_counters", ctypes.c_uint64 * 6),
        ("memory_limits", ctypes.c_size_t * 4),
    ]


def _bind_mirror_lifetime(proc: subprocess.Popen) -> int | None:
    """Close the embedded mirror on GUI exit, including a forced exit. Leave adb children independent."""
    kernel = ctypes.windll.kernel32
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = _JobLimits()
    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK
    limits.flags = 0x2000 | 0x1000
    handle = wintypes.HANDLE(job)
    if (kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(handle, wintypes.HANDLE(int(proc._handle)))):
        return job
    kernel.CloseHandle(handle)
    return None


class ScrcpyMirror:
    """把 scrcpy 的窗口挂到 Tk 的 Frame 里。"""

    def __init__(self, app: "App", host_hwnd: int, serial: str, on_fail):
        self.app = app
        self.host_hwnd = host_hwnd      # 主线程里取的 HWND，工作线程不再碰 Tk
        self.serial = serial
        self.on_fail = on_fail
        self.proc: subprocess.Popen | None = None
        self._job_handle = None
        self.attached_at = None
        self.hwnd: int | None = None
        self.texture_size: tuple[int, int] | None = None
        self.resize_job: str | None = None
        self.title = f"{APP_NAME}Embed-{os.getpid()}-{uuid4().hex}"
        self.dead = False
        self._failure_lock = threading.Lock()
        self._failed = False

    def active(self) -> bool:
        proc = self.proc
        return bool(self.hwnd and not self.dead and not self._failed and proc and proc.poll() is None)

    def start(self):
        if not SCRCPY:
            self._report_fail("未找到 scrcpy")
            return
        cmd = [
            SCRCPY, "-s", self.serial,
            "--no-audio", "--stay-awake", "--window-borderless",
            # 键盘焦点在原生子窗口时由 scrcpy 直接处理 Ctrl+V 并发送 Android PASTE。
            "--shortcut-mod=lctrl,rctrl,lalt,lsuper",
            # 默认的 direct3d11 渲染器在跨进程 SetParent 后会黑屏/退出，opengl 正常
            "--render-driver=opengl",
            "--no-window-aspect-ratio-lock",
            "--window-title", self.title,
            "--window-x", "-3000", "--window-y", "0",
        ]
        try:
            log_dir = log_directory()
            log_dir.mkdir(parents=True, exist_ok=True)
            self.log_path = log_dir / f"gui-scrcpy-{date.today():%Y%m%d}.log"
            self.log_file = open(self.log_path, "ab")
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT,
                                         creationflags=CREATE_NO_WINDOW, env=child_env())
            self._job_handle = _bind_mirror_lifetime(self.proc)
            if not self._job_handle:
                self.log_file.write(b"WARN: Embedded scrcpy process lifetime binding unavailable\n")
        except (OSError, RuleError, ValueError) as error:
            self._kill_proc()
            self._report_fail(f"scrcpy 启动失败: {error}")
            return
        threading.Thread(target=self._attach, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()

    def _report_fail(self, reason: str):
        with self._failure_lock:
            if self.dead or self._failed:
                return
            self._failed = True
        self.on_fail(reason)

    def _watch(self):
        proc = self.proc
        if not proc:
            return
        log_file = self.log_file
        if proc.stdout is not None:
            with proc.stdout:
                for line in proc.stdout:
                    try:
                        if log_file is not None:
                            log_file.write(line)
                            log_file.flush()
                    except (OSError, ValueError):
                        pass
                    if match := re.search(rb"\bTexture:\s*(\d{1,5})x(\d{1,5})\b", line):
                        width, height = map(int, match.groups())
                        if width > 0 and height > 0:
                            self.app._post_ui(self._apply_texture_size, (width, height))
        code = proc.wait()
        self._report_fail(f"scrcpy 已退出（code {code}）")

    def _apply_texture_size(self, size: tuple[int, int]):
        if self.dead or self.app.mirror is not self:
            return
        self.texture_size = size
        self.app._projection_resized(self.serial, size)
        self.resize()

    def _attach(self):
        hwnd = find_window(self.title, timeout=20)
        if self.dead:
            return
        if not hwnd:
            self._report_fail("等不到 scrcpy 窗口")
            return
        self.app._post_ui(self._after_attach, hwnd)

    def _after_attach(self, hwnd: int):
        if self.dead or self._failed or self.app.mirror is not self:
            return
        style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
        style = (style & ~(WS_POPUP | WS_CAPTION | WS_THICKFRAME)) | WS_CHILD | WS_VISIBLE
        if style & 0x80000000:  # SetWindowLongW 需要 32 位有符号值
            style -= 0x100000000
        user32.SetWindowLongW(hwnd, GWL_STYLE, ctypes.c_long(style))
        user32.SetParent(hwnd, self.host_hwnd)
        if user32.GetParent(hwnd) != self.host_hwnd:
            self._report_fail("无法将 scrcpy 窗口嵌入控制台")
            return
        self.hwnd = hwnd
        self.attached_at = time.monotonic()
        self.resize(frame_changed=True)
        # 手机旋转会改变 scrcpy 子窗口，Tk 宿主不一定收到尺寸事件。
        self.resize_job = self.app.root.after(EMBEDDED_RESIZE_INTERVAL_MS, self._sync_bounds)
        self.app.set_status(f"内嵌投屏（scrcpy {self.serial}）")

    def _sync_bounds(self):
        self.resize_job = None
        if self.dead or self.app.mirror is not self or not self.hwnd:
            return
        self.resize()
        self.resize_job = self.app.root.after(EMBEDDED_RESIZE_INTERVAL_MS, self._sync_bounds)

    def resize(self, *, frame_changed: bool = False):
        hwnd = self.hwnd
        if not hwnd or self.dead or self.app.mirror is not self:
            return
        host, current = wintypes.RECT(), wintypes.RECT()
        origin = wintypes.POINT(0, 0)
        if (user32.GetParent(hwnd) != self.host_hwnd
                or not user32.GetClientRect(self.host_hwnd, ctypes.byref(host))
                or not user32.ClientToScreen(self.host_hwnd, ctypes.byref(origin))
                or not user32.GetWindowRect(hwnd, ctypes.byref(current))):
            return
        width, height = host.right - host.left, host.bottom - host.top
        if width <= 0 or height <= 0:
            return
        w, h = window_layout.projection_size(self.texture_size or (width, height), (width, height))
        x, y = (width - w) // 2, (height - h) // 2
        if not frame_changed and (current.left, current.top, current.right, current.bottom) == (
                origin.x + x, origin.y + y, origin.x + x + w, origin.y + y + h):
            return
        flags = SWP_NOZORDER | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
        if frame_changed:
            flags |= SWP_FRAMECHANGED
        user32.SetWindowPos(hwnd, None, x, y, w, h, flags)

    def _kill_proc(self):
        proc, self.proc = self.proc, None
        if self._job_handle:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self._job_handle))
            self._job_handle = None
        elif proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        log_file = getattr(self, "log_file", None)
        if log_file:
            try:
                log_file.close()
            except Exception:
                pass
            self.log_file = None

    def stop(self):
        self.dead = True
        if self.resize_job is not None:
            self.app.root.after_cancel(self.resize_job)
            self.resize_job = None
        # 不在 Tk 线程跨进程等待挂起的子窗口。退出由 _watch 回收。
        self.hwnd = None
        self._kill_proc()


class PollMirror:
    """兜底：定时截图显示，点画面即点手机。"""

    def __init__(self, app: "App", canvas: tk.Canvas, serial: str, on_fail):
        self.app = app
        self.canvas = canvas
        self.serial = serial
        self.on_fail = on_fail
        self.stop_event = threading.Event()
        self.queue: queue.Queue = queue.Queue(maxsize=1)
        self.photo = None
        self.frame = None
        self.latest_layout: tuple[tuple[int, int], int] | None = None
        self.displayed = None
        self.last_frame = time.monotonic()
        self.item = None
        self.paint_job = None
        self.tap_binding = self.canvas.bind("<Button-1>", self._tap)
        self.resize_binding = self.canvas.bind("<Configure>", self._redraw)

    def active(self) -> bool:
        return not self.stop_event.is_set() and self.displayed is not None

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        self.paint_job = self.canvas.after(60, self._paint)

    def _loop(self):
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                proc = subprocess.run(
                    ([ADB] if ADB else ["adb"]) + ["-s", self.serial, "exec-out", "screencap", "-p"],
                    capture_output=True, timeout=20, env=child_env(),
                    creationflags=CREATE_NO_WINDOW,
                )
                data = proc.stdout
            except Exception:
                time.sleep(0.5)
                continue
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                try:
                    image = Image.open(io.BytesIO(data))
                    image.load()
                    layout = self.latest_layout
                    if layout is None or layout[0] != image.size:
                        # 仅在截图尺寸改变时更新，按到旧方向的点击会被忽略。
                        layout = (image.size, 0 if layout is None else layout[1] + 1)
                        self.latest_layout = layout
                    try:
                        self.queue.get_nowait()
                    except queue.Empty:
                        pass
                    self.queue.put((image, layout))
                    self.last_frame = time.monotonic()
                except Exception:
                    pass
            self.stop_event.wait(max(0.05, 0.3 - (time.monotonic() - started)))

    def _paint(self):
        self.paint_job = None
        if self.stop_event.is_set():
            return
        previous = self.frame[1] if self.frame is not None else None
        try:
            self.frame = self.queue.get_nowait()
        except queue.Empty:
            pass
        else:
            layout = self.frame[1]
            if layout != previous:
                self.app._projection_resized(self.serial, layout[0])
            self._redraw()
        self.paint_job = self.canvas.after(60, self._paint)

    def _redraw(self, _event=None):
        if self.stop_event.is_set() or self.frame is None:
            return
        image, layout = self.frame
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 2 or ch < 2:
            return
        try:
            width, height = window_layout.projection_size(image.size, (cw, ch))
            left, top = (cw - width) // 2, (ch - height) // 2
            photo = ImageTk.PhotoImage(image.resize((width, height), Image.BILINEAR))
            if self.item is None:
                self.item = self.canvas.create_image(left, top, image=photo, anchor="nw")
            else:
                self.canvas.itemconfigure(self.item, image=photo)
                self.canvas.coords(self.item, left, top)
            self.photo = photo
            self.displayed = (layout, (left, top, width, height))
        except Exception:
            pass

    def _tap(self, event):
        if self.stop_event.is_set() or self.displayed is None:
            return
        layout, (left, top, width, height) = self.displayed
        if layout != self.latest_layout:
            return
        if not (left <= event.x < left + width and top <= event.y < top + height):
            return
        self.canvas.focus_set()
        (device_width, device_height), _ = layout
        x = (event.x - left) * device_width // width
        y = (event.y - top) * device_height // height
        threading.Thread(target=self._do_tap, args=(x, y, layout), daemon=True).start()

    def _do_tap(self, x: int, y: int, layout: tuple[tuple[int, int], int]):
        if self.stop_event.is_set() or layout != self.latest_layout:
            return
        try:
            adb_run(["shell", "input", "tap", str(x), str(y)], self.serial, timeout=8)
        except Exception:
            pass

    def stop(self):
        self.stop_event.set()
        if self.paint_job is not None:
            self.canvas.after_cancel(self.paint_job)
            self.paint_job = None
        if self.tap_binding is not None:
            self.canvas.unbind("<Button-1>", self.tap_binding)
            self.tap_binding = None
        if self.resize_binding is not None:
            self.canvas.unbind("<Configure>", self.resize_binding)
            self.resize_binding = None
        if self.item is not None:
            self.canvas.delete(self.item)
            self.item = None
        self.photo = None
        self.frame = None
        self.displayed = None


# --------------------------------------------------------------------------- 脚本清单

@dataclass(frozen=True)
class ConsoleTask:
    label: str
    detail: str
    key: str | None = None


SODA_FULL_AUTO = ConsoleTask(
    "全自动",
    "按签到得金币 → 开宝箱得金币 → 逛街赚金币 → 听歌赚金币 → 翻卡赢金币 → 看视频赚金币 → 看广告赚金币的顺序巡检。"
    "听歌和看视频每完成一个档位就切换下一项，与单独任务一次领完不同。"
    "签到只在「已签到N天 去签到」时执行；已显示「已连签N天，明天继续签到」则跳过，当天成功后不再运行。"
    "OCR 确认可开始才执行，每项结算后至少间隔 30 秒。点「停止脚本」结束。",
    "full",
)

DOUYIN_FULL_AUTO = ConsoleTask(
    "全自动",
    "按开宝箱得金币 → 看广告赚金币 → 逛街赚钱的顺序循环。宝箱冷却或入口未确认时跳过，每项结算后至少间隔 31 秒。",
    "full",
)

TOUTIAO_FULL_AUTO = ConsoleTask(
    "全自动",
    "出现今日签到弹窗时先点「看视频领金币」，再按开宝箱得金币 → 看广告赚钱 → 限时预约领金币的顺序循环。"
    "冷却时跳过，已预约当天不重复，每项结算后至少间隔 31 秒。点「停止脚本」结束。",
    "full",
)

SODA_TASKS = (
    ConsoleTask("听歌赚金币", "只处理「待领取」，逐个领取并「开心收下」。", "listen"),
    ConsoleTask("签到得金币", "从福利页打开签到卡，按页面提示完成听歌并核对当天的领奖状态。", "check-in"),
    ConsoleTask("逛街赚金币", "倒计时 5 秒不变时滑动。到底后向上返回，出现奖励后点「开心收下」。", "shop"),
    ConsoleTask("看广告赚金币", "按本轮可得金额处理续看，到账后返回。", "ad"),
    ConsoleTask("连续刷视频赚金币", "观看当前档位并结算，核对后续可得金币。", "video"),
    ConsoleTask("看视频赚金币", "领取待领奖励，处理膨胀广告，列表到底后回滚。", "watch"),
    ConsoleTask("翻卡赢金币", "先数未开卡片，逐卡完成要求的广告后收下。", "flip-card"),
    ConsoleTask("开宝箱得金币", "点击可开的宝箱，按金额处理追加奖励。", "chest"),
)

DOUYIN_TASKS = (
    ConsoleTask("开宝箱得金币", "等待「看广告再赚」的金币数字稳定，继续观看「领取奖励」提供的广告直至结算。", "chest"),
    ConsoleTask("连续看视频", "读取任务卡的当前目标，监测右侧圆形进度，刷满后返回核对解锁。", "video"),
    ConsoleTask("看广告赚金币", "等右上角显示领取成功。续看至少 100 金币才继续，最后收下累计奖励。", "ad"),
    ConsoleTask("逛街赚钱", "持续核对倒计时，停滞时滑动，归零后领取并核对任务进度。", "shop"),
)

KUAISHOU_TASKS = (
    ConsoleTask("看广告得金币", "从领福利进入，等待广告结算或返回直播推广。续看至少 100 金币才继续。", "看广告得金币"),
    ConsoleTask("搜索看广告", "逐个搜索推荐热词。左上角显示领取成功后返回，遇到续看奖励继续观看。", "搜索看广告"),
)

TOUTIAO_TASKS = (
    ConsoleTask("签到领金币", "在签到领金币一行点「去签到」，按弹窗看视频，续看到没有视频弹窗。", "checkin"),
    ConsoleTask("开宝箱得金币", "开启可用宝箱，点击看视频再领，核对倒计时和领取成功。", "chest"),
    ConsoleTask("看广告赚钱", "在看广告赚钱一行点领福利，等右上角确认领取成功。", "ad"),
    ConsoleTask("看头条赚金币", "点同一行的「去阅读」或「去翻倍」，按「再看」提示浏览，返回赚钱页核对本档进度。", "read"),
    ConsoleTask("限时预约领金币", "有昨日预约奖励时先领，再点「继续预约」。首次预约点「去预约」和「立即预约」。已预约则跳过，不开启日历提醒。", "reserve"),
    ConsoleTask("搜索得金币", "点「去搜索」后在结果页按右下角倒计时上下滚动，返回后继续，直到完成 30 次。", "search"),
)

TASK_TABS = (
    ("soda", "汽水音乐", "逐项执行。排除查额和红包雨。", SODA_TASKS),
    ("douyin", "抖音极速版", "从「赚钱」进入，确认任务进度后执行。", DOUYIN_TASKS),
    ("kuaishou", "快手极速版", "从「去赚钱」进入，逐个完成推荐热词。", KUAISHOU_TASKS),
    ("toutiao", "今日头条", "从「赚钱」进入。遇到添加赚钱助手弹窗时关闭。", TOUTIAO_TASKS),
)
AUTOMATION_TASKS = {
    "soda": (SODA_FULL_AUTO, "签到 → 开宝箱 → 逛街 → 听歌 → 翻卡 → 看视频 → 看广告"),
    "douyin": (DOUYIN_FULL_AUTO, "开宝箱 → 看广告 → 逛街"),
    "toutiao": (TOUTIAO_FULL_AUTO, "签到弹窗 → 开宝箱 → 看广告 → 限时预约"),
}
TASK_COMMANDS = {
    "soda": ("soda.py", "auto"),
    "douyin": ("douyin_rewards.py", "--task"),
    "kuaishou": ("kuaishou_rewards.py", "--open-task"),
    "toutiao": ("toutiao_rewards.py", "--task"),
}
COMMON_TASK_RULES = (
    "遇到银行卡、信用卡、实名、查额、付费、下载和邀请等任务时跳过。\n\n"
    "以领取提示、任务进度或余额确认结算。无法确认时保留当前状态。"
)
TASK_RULES = "每轮广告或视频明确可得至少 100 金币才看。累计金额和最高金额需另行核对。\n\n" + COMMON_TASK_RULES
DOUYIN_RULES = ("看广告和视频任务每轮明确可得至少 100 金币才续看。\n\n"
                "开宝箱得金币等滚动金额稳定后观看广告，按「领取奖励」续看至结束。\n\n" + COMMON_TASK_RULES)
SEARCH_RULES = "逐个点击推荐热词。等待左上角确认到账，遇到续看奖励继续，回热词页再做下一项。\n\n" + COMMON_TASK_RULES

COIN_EVENT_PREFIX = "DROIDFLEET_COIN\t"
SCRIPT_APPS = {"soda.py": "soda", "douyin_rewards.py": "douyin", "kuaishou_rewards.py": "kuaishou",
               "toutiao_rewards.py": "toutiao"}
WINDOWS_CONTROL_C_EXIT = 0xC000013A


@dataclass(frozen=True)
class LogHeading:
    title: str


@dataclass(frozen=True)
class CoinUpdate:
    task: str
    at: datetime
    scope: str
    delta: int | None


@dataclass
class DeviceJob:
    process: subprocess.Popen
    app: str | None
    label: str = "运行任务"
    stop_requested: bool = False
    hardware_id: str | None = None


@dataclass(frozen=True)
class JobExit:
    job: DeviceJob
    code: int


@dataclass(frozen=True)
class JobOutput:
    device: str | None
    pid: int
    entry: LogHeading | CoinUpdate | JobExit | alerts.Alert | str


@dataclass
class LiveCoins:
    task: str
    day: date
    received: int = 0
    running: bool = True
    delta: int | None = None

    def text(self) -> str:
        if self.running:
            note = f"本次已收到 {self.received:+,}" if self.received else "等待本次到账"
        else:
            note = "本次结算待确认" if self.delta is None else f"本次结算 {self.delta:+,}"
        return f"{self.task}\n{note}"


@dataclass(frozen=True)
class LogStorageUpdate:
    result: log_storage.LogStorage | None
    prune: bool
    error: str = ""


@dataclass(frozen=True)
class UiCallback:
    call: Callable[..., None]
    args: tuple


def read_earning(text: str) -> CoinUpdate | None:
    try:
        event = json.loads(text)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    task, delta, scope = event.get("task"), event.get("delta"), event.get("scope")
    if not isinstance(task, str) or not task.strip() or scope not in ("start", "credit", "task"):
        return None
    if type(delta) is not int and not (scope == "task" and delta is None):
        return None
    if scope == "credit" and delta <= 0:
        return None
    try:
        at = datetime.fromisoformat(event.get("at"))
        if at.tzinfo is None:
            return None
        return CoinUpdate(task.strip(), at.astimezone(), scope, delta)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class CoinPanel(ttk.LabelFrame):
    """展示当前应用今日结算和正在运行的任务。"""

    def __init__(self, panel, tasks: tuple[ConsoleTask, ...]):
        super().__init__(panel, text="今日金币", padding=(8, 5))
        self.task_names = {task.key: task.label for task in tasks if task.key is not None}
        self.day: date | None = None
        self.records: tuple[earnings.SettledEarning, ...] | None = None
        summary = ttk.Frame(self)
        summary.pack(fill="x")
        self.amount = ttk.Label(summary, text="0", style="Coin.Amount.TLabel")
        self.amount.grid(row=0, column=0, sticky="w")
        self.caption = ttk.Label(summary, text="暂无今日记录", foreground="#505c67")
        self.caption.grid(row=1, column=0, sticky="w")
        self.detail = ttk.Label(summary, text="", anchor="e", justify="right", foreground="#405166")
        self.detail.grid(row=0, column=1, rowspan=2, sticky="nsew", padx=(10, 0))
        summary.columnconfigure(1, weight=1)
        summary.bind("<Configure>", lambda event: self.detail.configure(
            wraplength=max(90, event.width - self.amount.winfo_reqwidth() - 78)))

        views = ttk.Notebook(self)
        views.pack(fill="x", pady=(5, 0))
        self.totals = self._make_table(views, "任务合计", (
            ("task", "任务", "w", False),
            ("runs", "次数", "e", True),
            ("amount", "到账", "e", True),
        ))
        self.history = self._make_table(views, "到账明细", (
            ("time", "时间", "w", False),
            ("task", "任务", "w", True),
            ("amount", "变动", "e", False),
        ))

    def resize_columns(self, display: window_layout.Display):
        pixel = display.pixels
        font = tkfont.nametofont("TkDefaultFont", self)
        task_width = max((font.measure(label) for label in self.task_names.values()), default=0) + pixel(20)
        sizes = (
            (self.totals, (("task", max(pixel(138), task_width), max(pixel(105), task_width)),
                           ("runs", pixel(54), pixel(41)), ("amount", pixel(82), pixel(62)))),
            (self.history, (("time", max(pixel(73), font.measure("23:59:59") + pixel(12)), pixel(65)),
                            ("task", pixel(126), pixel(64)), ("amount", pixel(82), pixel(62)))),
        )
        for tree, columns in sizes:
            for key, width, minimum in columns:
                tree.column(key, width=width, minwidth=minimum)

    @staticmethod
    def _make_table(views: ttk.Notebook, label: str, columns) -> ttk.Treeview:
        frame = ttk.Frame(views)
        views.add(frame, text=label)
        tree = ttk.Treeview(frame, columns=[item[0] for item in columns], show="headings", height=3,
                            selectmode="browse", style="Coin.Treeview")
        for key, title, align, stretch in columns:
            tree.heading(key, text=title, anchor=align)
            tree.column(key, stretch=stretch, anchor=align)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("gain", foreground="#0e694f")
        tree.tag_configure("unconfirmed", foreground="#505c67")
        return tree

    @staticmethod
    def _fill_table(tree: ttk.Treeview, rows) -> None:
        old = tree.get_children()
        top = round(tree.yview()[0] * len(old))
        anchor = old[top] if 0 < top < len(old) else None
        selected = tree.selection()
        if old:
            tree.delete(*old)
        for key, cells, tag in rows:
            tree.insert("", "end", iid=key, values=cells, tags=(tag,) if tag else ())
        tree.selection_set([key for key in selected if tree.exists(key)])
        if anchor is not None and tree.exists(anchor):
            tree.yview_moveto(tree.index(anchor) / len(rows))

    def set_day(self, day: date):
        if day == self.day:
            return
        self.day = day
        self.configure(text=f"今日金币 · {day:%m-%d}")
        self.records = None
        self.detail.configure(text="")
        self._display_today(())

    def set_records(self, records: tuple[earnings.SettledEarning, ...] | None):
        if records is None:
            self.caption.configure(text="暂无法读取收益记录")
        elif records != self.records:
            self.records = records
            self._display_today(records)
        else:
            self.caption.configure(text=f"{len(records)} 次结算" if records else "暂无今日记录")

    def _display_today(self, records: tuple[earnings.SettledEarning, ...]):
        groups: dict[str, list[int | None]] = {}
        history = []
        for record in records:
            label = self.task_names.get(record.task_key, record.task)
            groups.setdefault(label, []).append(record.delta)
            amount = "待确认" if record.delta is None else f"{record.delta:+,}"
            tag = "unconfirmed" if record.delta is None else "gain" if record.delta > 0 else ""
            history.append((record.id, (record.finished_at.strftime("%H:%M:%S"), label, amount), tag))

        total = 0
        totals = []
        for label, deltas in groups.items():
            confirmed = [delta for delta in deltas if delta is not None]
            coins = sum(max(0, delta) for delta in confirmed)
            total += coins
            tag = "unconfirmed" if not confirmed else "gain" if coins > 0 else ""
            amount = f"{coins:+,}" if confirmed else "待确认"
            totals.append((coins, label, (label, len(deltas), amount), tag))
        totals.sort(key=lambda item: (-item[0], item[1]))
        self.amount.configure(text=f"{total:,}")
        self.caption.configure(text=f"{len(records)} 次结算" if records else "暂无今日记录")
        self._fill_table(self.totals, [(label, cells, tag) for _, label, cells, tag in totals])
        self._fill_table(self.history, history)

    def show_live(self, live: LiveCoins | None) -> None:
        self.detail.configure(text=live.text() if live is not None and live.day == self.day else "")


class TaskTooltip:
    def __init__(self, button: ttk.Button, text: str):
        self.button = button
        self.text = text
        self.pending: str | None = None
        self.window: tk.Toplevel | None = None
        button.bind("<Enter>", self._schedule, add="+")
        for event in ("<Leave>", "<ButtonPress>", "<MouseWheel>", "<Unmap>", "<Destroy>"):
            button.bind(event, self._hide, add="+")

    def _schedule(self, _event):
        self._hide()
        self.pending = self.button.after(450, self._show)

    def _show(self):
        self.pending = None
        if not self.button.winfo_viewable():
            return
        owner = self.button.winfo_toplevel()
        tooltip = self.window = tk.Toplevel(owner)
        tooltip.withdraw()
        tooltip.overrideredirect(True)
        tooltip.attributes("-topmost", True)
        label = tk.Label(tooltip, text=self.text, wraplength=280, justify="left",
                         background="#f5f8fc", foreground="#26394d", relief="solid",
                         borderwidth=1, padx=8, pady=5)
        label.pack()
        width, height = label.winfo_reqwidth(), label.winfo_reqheight()
        x = min(self.button.winfo_rootx(), owner.winfo_rootx() + owner.winfo_width() - width)
        top = self.button.winfo_rooty()
        y = top + self.button.winfo_height() + 5
        if y + height > owner.winfo_rooty() + owner.winfo_height():
            y = top - height - 5
        tooltip.geometry(f"+{max(owner.winfo_rootx(), x)}+{y}")
        tooltip.deiconify()

    def _hide(self, _event=None):
        if self.pending is not None:
            self.button.after_cancel(self.pending)
            self.pending = None
        if self.window is not None:
            self.window.destroy()
            self.window = None


# --------------------------------------------------------------------------- 主界面

class App:
    def __init__(self, *, discover_devices: bool = True):
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_TITLE)
        self.root.resizable(True, True)
        saved = window_layout.Placement.read(self._read_gui_state().get("window"))
        self._display = (window_layout.get_display(near=saved.bounds if saved else None)
                         or self._fallback_display())
        self._normal_window = saved
        self._last_window_state = "withdrawn"
        self._toolbar_layout = None

        self.mirror = None
        self.mirror_kind = tk.StringVar(value="未连接")
        self.device_var = tk.StringVar()
        self.serial: str | None = None
        self.jobs: dict[str | None, DeviceJob] = {}
        self.log_queue: queue.Queue[JobOutput | LogStorageUpdate | UiCallback] = queue.Queue(maxsize=2048)
        self._alerts: deque[tuple[alerts.Alert, str]] = deque()
        self._alert_scheduled = False
        self.log_device_var = tk.StringVar(value=CONSOLE_LOG)
        self.log_views: dict[str | None, tk.Text] = {}
        self.visible_log_device: str | None = None
        self.log_size = tk.StringVar(value="Logs 计算中…")
        self._scanning_logs = False
        self.coin_panels: dict[str, CoinPanel] = {}
        self.live_coins: dict[tuple[str | None, str], LiveCoins] = {}
        self._last_reconnect = 0.0
        self._embed_fails = 0
        self._mirror_gen = 0
        self._busy_until = 0.0
        self._retry_embed_at: float | None = None
        self._pasting: set[str] = set()
        self._changing_power: set[str] = set()
        self.multi_view = False
        self.online_devices: list[str] = []
        self.device_hardware: dict[str, str] = {}
        self._connecting_wireless = False
        self._preferred_wireless: str | None = None
        self._transport_preference: str | None = None
        self.extras: dict[str, tuple[tk.Frame, PollMirror, ttk.Button]] = {}
        self.projection_sizes: dict[str, tuple[int, int]] = {}
        self._auto_width: tuple[int, int] | None = None
        self._layout_key: tuple[str | None, ...] | None = None

        self.root.tk.call("tk", "scaling", self._display.dpi / 72.0)
        self._log_font = tkfont.Font(root=self.root, family="Consolas", size=9)
        self._heading_font = tkfont.Font(root=self.root, family="Segoe UI", size=10, weight="bold")
        self._coin_font = tkfont.Font(root=self.root, family="Segoe UI", size=18, weight="bold")
        self._build()
        self._place_window(saved)
        self.root.bind("<Configure>", self._on_window_configure, add="+")
        self._tick_log()
        self._tick_earnings()
        self._tick_log_storage()
        self.append_log(f"目录   : {BASE}")
        self.append_log(f"adb    : {ADB or '未找到'}")
        self.append_log(f"scrcpy : {SCRCPY or '未找到'}")
        self.append_log(f"python : {PYTHON}")
        self.append_log("提示：在顶部选择任务设备。运行日志可切换设备查看。")
        if discover_devices:
            self.root.after(250, self.refresh_devices)
            self.root.after(5000, self._guard_mirror)
        self.root.after(650, self._watch_display)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- 布局
    def _fallback_display(self) -> window_layout.Display:
        return window_layout.Display(window_layout.Bounds(
            0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight(),
        ))

    def _place_window(self, saved: window_layout.Placement | None):
        self.root.update_idletasks()
        self._hwnd = int(self.root.wm_frame(), 0)
        frame = window_layout.frame_size(self._hwnd, self._display)
        position = window_layout.initial_bounds(self._display, frame, saved)
        self._set_window_bounds(position)
        self.root.deiconify()
        self.root.update_idletasks()
        self._fit_window_to_display()
        self._layout_body()
        self._remember_window()

    def _watch_display(self):
        state = self.root.state()
        if state not in ("iconic", "withdrawn") and not (user32.GetAsyncKeyState(1) & 0x8000):
            display = window_layout.get_display(self._hwnd)
            if display is not None and (display != self._display
                                        or state == "normal" and self._last_window_state == "zoomed"):
                dpi_changed = display.dpi != self._display.dpi
                self._display = display
                if dpi_changed:
                    self.root.tk.call("tk", "scaling", display.dpi / 72.0)
                    for name in tkfont.names(self.root):
                        font = tkfont.nametofont(name, self.root)
                        font.configure(size=font.cget("size"))
                    self._sync_theme_sizes()
                    self._layout_toolbar()
                    self._layout_body()
                    for panel in self.coin_panels.values():
                        panel.resize_columns(display)
                if state == "normal":
                    self._fit_window_to_display()
            self._remember_window()
            self._last_window_state = state
        self.root.after(650, self._watch_display)

    def _fit_window_to_display(self):
        bounds = window_layout.get_bounds(self._hwnd)
        if bounds is None:
            return
        frame = window_layout.frame_size(self._hwnd, self._display)
        width = max(1, self._display.work.width - frame[0])
        height = max(1, self._display.work.height - frame[1])
        self.root.maxsize(width, height)
        self.root.minsize(min(width, self._display.pixels(500)), min(height, self._display.pixels(430)))
        fitted = bounds.fit(self._display.work)
        if fitted != bounds:
            self._set_window_bounds(fitted)

    def _set_window_bounds(self, bounds: window_layout.Bounds):
        frame = window_layout.frame_size(self._hwnd, self._display)
        self.root.geometry(f"{max(1, bounds.width - frame[0])}x{max(1, bounds.height - frame[1])}")
        self.root.update_idletasks()
        window_layout.set_bounds(self._hwnd, bounds)

    def _remember_window(self):
        if self.root.state() == "normal" and (bounds := window_layout.get_bounds(self._hwnd)) is not None:
            self._normal_window = window_layout.Placement(bounds, self._display.dpi)

    def _on_window_configure(self, event):
        if event.widget is self.root:
            self._remember_window()

    def _sync_theme_sizes(self):
        style = ttk.Style(self.root)
        style.configure("Coin.Treeview", rowheight=tkfont.nametofont("TkDefaultFont").metrics("linespace") + 6)
        style.configure("Coin.Amount.TLabel", font=self._coin_font, foreground="#0e694f")
        style.configure("Automation.TButton", font=self._heading_font)
        if hasattr(self, "_activity"):
            pixel = self._display.pixels
            self._activity.configure(sashwidth=max(4, pixel(6)))
            self._activity.paneconfigure(self._tasks_notebook, minsize=pixel(115))
            self._activity.paneconfigure(self._log_area, minsize=pixel(135), height=pixel(215))

    def _build(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            pass
        self._sync_theme_sizes()
        style.configure("Automation.TFrame", background="#e6eef6")
        style.configure("Automation.TLabel", background="#e6eef6", foreground="#173654")

        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill="x")
        self._toolbar = toolbar = ttk.Frame(top)
        toolbar.pack(fill="x")
        toolbar.columnconfigure(1, weight=1)
        self._connect_label = ttk.Label(toolbar, text="连接设备")
        self._connect_label.grid(row=0, column=0, sticky="w")
        self.device_box = ttk.Combobox(toolbar, textvariable=self.device_var, width=16, state="readonly")
        self.device_box.grid(row=0, column=1, sticky="ew", padx=6)
        self.device_box.bind("<<ComboboxSelected>>", self._on_device_selected)
        self._connections = connections = ttk.Frame(toolbar)
        self.multi_btn = ttk.Button(connections, text="多设备投屏", command=self.toggle_multi_view)
        self.wireless_button = ttk.Button(connections, text="无线连接", command=self.connect_wireless)
        self._connect_buttons = (
            ttk.Button(connections, text="刷新设备", command=self.refresh_devices),
            ttk.Button(connections, text="重连投屏", command=self.reconnect),
            ttk.Button(connections, text="独立窗口投屏", command=self.open_standalone),
            self.multi_btn, self.wireless_button,
        )
        self._navigation_label = ttk.Label(toolbar, text="操控设备")
        self._navigation = navigation = ttk.Frame(toolbar)
        for text, action in (("主页", lambda: self.key(3)), ("返回", lambda: self.key(4)),
                             ("唤醒", lambda: self.set_screen_awake(True)), ("息屏", lambda: self.set_screen_awake(False))):
            ttk.Button(navigation, text=text, width=-5, command=action).pack(side="left", padx=(0, 6))
        self.paste_button = ttk.Button(navigation, text="粘贴到手机", width=-11, command=self.paste_phone)
        self.paste_button.pack(side="left")
        TaskTooltip(self.paste_button, "先点手机输入框，再粘贴电脑剪贴板文本到当前任务设备。副屏请在画面内按 Ctrl+V。")
        self.root.bind("<Control-v>", self._paste_shortcut, add="+")
        ttk.Label(navigation, textvariable=self.mirror_kind, foreground="#666", width=1,
                  anchor="w").pack(side="left", fill="x", expand=True, padx=(12, 0))

        toolbar.bind("<Configure>", lambda _event: self._layout_toolbar())
        self._layout_toolbar()

        background = style.lookup("TFrame", "background") or self.root.cget("bg")
        self._body = body = tk.Frame(self.root, bg=background)
        body.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        body.grid_propagate(False)

        self._mirror_pane = left = ttk.Frame(body)
        self._right_pane = right = ttk.Frame(body)
        right.pack_propagate(False)
        body.bind("<Configure>", lambda _event: self._layout_body())

        self.mirror_area = tk.Frame(left, bg="black", highlightthickness=0)
        self.video_grid = tk.Frame(self.mirror_area, bg="black")
        self.video_grid.pack(fill="both", expand=True)
        self.primary_tile = tk.Frame(self.video_grid, bg="black")
        self.primary_label = ttk.Label(self.primary_tile, anchor="center")
        self.stage = tk.Frame(self.primary_tile, bg="black")
        self.stage.bind("<Configure>", lambda _e: self._resize_mirror())
        self.canvas = tk.Canvas(self.stage, bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self._sync_video_layout()

        self._activity = activity = tk.PanedWindow(right, orient="vertical", bg=background,
                                                  borderwidth=0, sashwidth=6, sashrelief="flat")
        activity.pack(fill="both", expand=True)
        self._tasks_notebook = notebook = ttk.Notebook(activity, height=self._display.pixels(405))
        self._log_area = log_area = ttk.Frame(activity, padding=(4, 3))
        activity.add(notebook, stretch="always")
        activity.add(log_area, stretch="never")
        self._sync_theme_sizes()
        for key, name, guide, tasks in TASK_TABS:
            tab = ttk.Frame(notebook, padding=8)
            notebook.add(tab, text=name)
            self._build_task_tab(tab, key, name, guide, tasks)

        log_header = ttk.Frame(log_area)
        log_header.pack(fill="x", pady=(0, 4))
        ttk.Label(log_header, text="运行日志").pack(side="left")
        ttk.Label(log_header, textvariable=self.log_size, foreground="#505c67").pack(side="left", padx=(8, 0))
        self.prune_button = ttk.Button(log_header, text="清理7日前日志", command=self.prune_logs)
        self.prune_button.pack(side="right")

        selector = ttk.Frame(log_area)
        selector.pack(fill="x", pady=(0, 4))
        ttk.Label(selector, text="日志设备").pack(side="left", padx=(0, 6))
        self.log_device_box = ttk.Combobox(selector, textvariable=self.log_device_var, width=16, state="readonly")
        self.log_device_box.pack(side="left", fill="x", expand=True)
        self.log_device_box.bind("<<ComboboxSelected>>", self._on_log_device_selected)

        actions = ttk.Frame(log_area)
        actions.pack(fill="x", pady=(0, 4))
        for column in range(3):
            actions.columnconfigure(column, weight=1, uniform="logs")
        self.stop_button = ttk.Button(actions, text="停止脚本", command=self.stop_script, state="disabled")
        self.stop_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        TaskTooltip(self.stop_button, "仅停止当前日志设备的任务。")
        ttk.Button(actions, text="打开日志目录", command=self.open_logs).grid(row=0, column=1, sticky="ew", padx=(0, 4))
        ttk.Button(actions, text="清空日志", command=self.clear_log).grid(row=0, column=2, sticky="ew")

        self.log_frame = ttk.Frame(log_area)
        self.log_frame.pack(fill="both", expand=True)
        self.log_scroll = ttk.Scrollbar(self.log_frame, orient="vertical", command=lambda *args: self.log.yview(*args))
        self.log_scroll.pack(side="right", fill="y")
        self.log = self._log_view(None)
        self._show_log_device(None)

    def _layout_toolbar(self):
        width = self._toolbar.winfo_width()
        if width < 2:
            width = self._display.pixels(window_layout.PREFERRED_CLIENT[0])
        widths = [button.winfo_reqwidth() + 6 for button in self._connect_buttons]
        inline = width >= sum(widths) + self._connect_label.winfo_reqwidth() + self._display.pixels(152)
        positions = []
        row = column = used = 0
        for size in widths:
            if not inline and used and used + size > width:
                row, column, used = row + 1, 0, 0
            positions.append((row, column))
            column += 1
            used += size
        signature = (inline, positions)
        if signature == self._toolbar_layout:
            return
        self._toolbar_layout = signature
        self._connections.grid(row=0 if inline else 1, column=2 if inline else 0,
                               columnspan=1 if inline else 3, sticky="w", pady=0 if inline else (4, 0))
        nav_row = 1 if inline else 2
        self._navigation_label.grid(row=nav_row, column=0, sticky="w", pady=(4, 0))
        self._navigation.grid(row=nav_row, column=1, columnspan=2, sticky="ew", padx=(6, 0), pady=(4, 0))
        for button, (row, column) in zip(self._connect_buttons, positions):
            button.grid(row=row, column=column, sticky="w", padx=(0, 6), pady=(0, 2) if not inline else 0)

    def _layout_body(self):
        width, height = self._body.winfo_width(), self._body.winfo_height()
        if width < 2 or height < 2:
            return
        pixel = self._display.pixels
        gap = pixel(6)
        stacked = width < pixel(740)
        activity_width = 0 if stacked else pixel(ACTIVITY_PANE_WIDTH)
        if stacked:
            available = (width, max(1, min(round(height * .55), height - pixel(270) - gap)))
        else:
            available = (width - activity_width - gap, height)
        widgets = [(self.primary_tile, self.stage, self.primary_label)]
        widgets.extend((tile, mirror.canvas, label) for tile, mirror, label in self.extras.values())
        caption = pixel(26) if self.extras else 0
        layout = window_layout.projection_layout(self._projection_formats(), available,
                                                 gap=pixel(4), caption=caption)
        view_width = max((cell.x + cell.width for cell in layout), default=0)
        view_height = max((cell.y + cell.height for cell in layout), default=0)
        self._body.grid_columnconfigure(0, weight=1, minsize=0)
        self._body.grid_columnconfigure(1, weight=0, minsize=activity_width)
        self._body.grid_rowconfigure(0, weight=int(not stacked), minsize=view_height + gap if stacked else 0)
        self._body.grid_rowconfigure(1, weight=int(stacked), minsize=0)
        self._mirror_pane.grid(row=0, column=0, sticky="nsew", padx=0 if stacked else (0, gap))
        self._right_pane.grid(row=int(stacked), column=int(not stacked), sticky="nsew")
        if not layout:
            self.mirror_area.place_forget()
            return
        self.mirror_area.place(relx=.5, y=0, anchor="n", width=view_width, height=view_height)
        for (tile, content, label), cell in zip(widgets, layout):
            tile.place(x=cell.x, y=cell.y, width=cell.width, height=cell.height)
            if caption:
                label.place(x=0, y=0, relwidth=1, height=caption)
            else:
                label.place_forget()
            content.place(x=0, y=caption, relwidth=1, height=cell.height - caption)

    def _build_task_tab(self, tab, key, name, guide, tasks):
        background = ttk.Style().lookup("TFrame", "background") or self.root.cget("bg")
        canvas = tk.Canvas(tab, width=self._display.pixels(295), height=150, borderwidth=0,
                           highlightthickness=0, background=background)
        scroll = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        content = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, anchor="nw", window=content)
        self.coin_panels[key] = CoinPanel(content, tasks)
        self.coin_panels[key].resize_columns(self._display)
        self.coin_panels[key].pack(fill="x", pady=(0, 6))

        toolbar = ttk.Frame(content)
        toolbar.pack(fill="x", pady=(0, 5))
        rules = {"kuaishou": SEARCH_RULES, "douyin": DOUYIN_RULES, "toutiao": COMMON_TASK_RULES}.get(key, TASK_RULES)
        rule_button = ttk.Button(toolbar, text="规则", width=7, command=lambda: messagebox.showinfo(
            f"{name}规则", f"{guide}\n\n{rules}", parent=self.root,
        ))
        rule_button.pack(side="right", padx=(6, 0))
        summary = ttk.Label(toolbar, text=guide, wraplength=220, justify="left", foreground="#405166")
        summary.pack(side="left", fill="x", expand=True)
        summary.bind("<Configure>", lambda event: summary.configure(wraplength=max(60, event.width)))

        focusable = [rule_button]
        if key in AUTOMATION_TASKS:
            auto_task, sequence = AUTOMATION_TASKS[key]
            automation = ttk.Frame(content, padding=(7, 5), style="Automation.TFrame")
            automation.pack(fill="x", pady=(0, 6))
            button = ttk.Button(automation, text=auto_task.label, style="Automation.TButton",
                                command=lambda: self._select_task(key, name, auto_task))
            button.pack(side="left", padx=(0, 9))
            focusable.append(button)
            TaskTooltip(button, auto_task.detail)
            order = ttk.Label(automation, text=sequence, style="Automation.TLabel",
                              wraplength=240, justify="left")
            order.pack(side="left", fill="x", expand=True)
            order.bind("<Configure>", lambda event: order.configure(wraplength=max(70, event.width)))

        grid = ttk.Frame(content)
        grid.pack(fill="x")
        grid.columnconfigure((0, 1), weight=1, uniform="tasks")
        buttons = []
        button_font = tkfont.nametofont("TkDefaultFont", self.root)

        def resize(event):
            canvas.itemconfigure(window, width=event.width)
            columns = 2 if event.width >= self._display.pixels(266) else 1
            grid.columnconfigure(1, weight=1 if columns == 2 else 0, uniform="tasks" if columns == 2 else "")
            text_width = max(16, event.width // columns - self._display.pixels(22))
            for index, (button, title) in enumerate(buttons):
                button.grid_configure(row=index // columns, column=index % columns)
                rows, row = [], ""
                for char in title:
                    if row and button_font.measure(row + char) > text_width:
                        rows.append(row)
                        row = ""
                    row += char
                button.configure(text="\n".join((*rows, row)))

        def wheel(event):
            if canvas.yview() != (0.0, 1.0):
                canvas.yview_scroll(-int(event.delta / 120), "units")
            return "break"

        canvas.bind("<Configure>", resize)
        content.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox(window)))
        for index, task in enumerate(tasks):
            button = ttk.Button(grid, text=task.label, width=1,
                                command=lambda item=task: self._select_task(key, name, item))
            button.grid(row=index // 2, column=index % 2, sticky="nsew", padx=2, pady=3, ipady=4)
            buttons.append((button, task.label))
            TaskTooltip(button, task.detail)
            focusable.append(button)
        canvas.bind("<MouseWheel>", wheel)
        pending = [content]
        while pending:
            child = pending.pop()
            if not isinstance(child, (ttk.Treeview, ttk.Scrollbar)):
                child.bind("<MouseWheel>", wheel, add="+")
                pending.extend(child.winfo_children())
        for button in focusable:
            button.bind("<FocusIn>", lambda _event, item=button: self._reveal_task(canvas, content, item))

    @staticmethod
    def _reveal_task(canvas, content, button):
        top = canvas.canvasy(0)
        end = top + canvas.winfo_height()
        y = button.winfo_rooty() - content.winfo_rooty()
        if y < top or y + button.winfo_height() > end:
            canvas.yview_moveto(y / max(1, content.winfo_height()))

    def _select_task(self, key: str, name: str, task: ConsoleTask):
        if task.key is None:
            messagebox.showinfo(task.label, task.detail, parent=self.root)
            return
        argv = (*TASK_COMMANDS[key], task.key)
        if key == "kuaishou" and task.key == "搜索看广告":
            argv += ("--minutes", "0")
        self.run_cmd(argv, f"{name}·{task.label}", task_label=task.label)

    # ---- 设备 / 投屏
    def connect_wireless(self):
        if self._connecting_wireless:
            return
        endpoint = WirelessDialog(self.root, self._load_saved_serial()).result
        if endpoint is None:
            return

        self._connecting_wireless = True
        self.wireless_button.state(["disabled"])
        self.set_status(f"正在连接无线设备 {endpoint}…")

        def work():
            connected, detail = connect_wireless_device(endpoint)
            self._post_ui(self._wireless_finished, endpoint, connected, detail)

        threading.Thread(target=work, daemon=True).start()

    def _wireless_finished(self, endpoint: str, connected: bool, detail: str):
        self._connecting_wireless = False
        self.wireless_button.state(["!disabled"])
        if connected:
            self._preferred_wireless = endpoint
            self._transport_preference = endpoint
            self._save_serial(endpoint)
            self.append_log(f"[无线连接] 设备已上线：{endpoint}")
            self.append_log("[无线连接] 设备已上线", device=endpoint)
        else:
            self.append_log(f"[无线连接] {endpoint}：{detail}")
            messagebox.showerror("无线连接失败", detail, parent=self.root)
        self.refresh_devices()

    def refresh_devices(self):
        if getattr(self, "_refreshing", False) or self._connecting_wireless:
            return
        self._refreshing = True

        def work():
            items = device_report()
            self._post_ui(self._apply_devices, items, device_hardware_ids(items))

        threading.Thread(target=work, daemon=True).start()

    def _apply_devices(self, items, hardware):
        self._refreshing = False
        if self._connecting_wireless:
            return
        if items is None:
            if self.mirror is None:
                self.set_status("暂时无法读取 ADB 设备列表，稍后重试")
            return
        online = [serial for serial, state in items if state == "device"]
        known = {**self.device_hardware, **hardware}
        self.device_hardware = {serial: known[serial] for serial in online if serial in known}
        busy = {serial for serial, job in self.jobs.items() if serial is not None and job.process.poll() is None}
        aliases = preferred_device_transports(online, self.device_hardware, busy, self._transport_preference)
        devices = list(dict.fromkeys(aliases.values()))
        active_hardware = set(self.device_hardware.values())
        pending = [f"{serial}({state})" for serial, state in items
                   if state != "device" and known.get(serial) not in active_hardware]
        self.online_devices = devices
        self.device_box["values"] = devices
        self._refresh_log_choices()
        if self._preferred_wireless in aliases:
            self.device_var.set(aliases[self._preferred_wireless])
            self._preferred_wireless = None
        elif devices and self.device_var.get() not in devices:
            # 多设备时保留当前选择；没有选择时用上次用过的设备
            requested = self.device_var.get() or self.serial or ""
            attempt = aliases.get(requested)
            if attempt is None and requested in known:
                attempt = next((serial for serial in devices if self.device_hardware.get(serial) == known[requested]), None)
            if attempt is not None:
                self.device_var.set(attempt)
            else:
                saved = self._load_saved_serial()
                chosen = aliases.get(saved, devices[0])
                self.device_var.set(chosen)
                self.append_log(f"自动选择设备：{chosen}" + ("（上次使用）" if chosen == saved else ""))
        if not devices:
            if self.mirror is not None:
                self._mirror_gen += 1
                self.stop_mirror()
            self._sync_video_layout()
            hint = "、".join(pending) if pending else "无设备"
            if self.serial:
                self.set_status(f"等待设备上线（{hint}）")
            else:
                self.set_status(f"没有可用设备：{hint}。已配对的手机可点「无线连接」。")
            return
        if self.serial != self.device_var.get() or self.mirror is None:
            self.reconnect()
        else:
            self._sync_video_layout()
            self._guard_once()

    def _guard_mirror(self):
        self.refresh_devices()
        self.root.after(5000, self._guard_mirror)

    def _guard_once(self):
        """看门狗：设备在线但主投屏退出或长时间没有画面时重连。"""
        try:
            if self.serial not in self.online_devices or time.monotonic() < self._busy_until:
                return
            dead = self.mirror is None
            if isinstance(self.mirror, ScrcpyMirror):
                proc = self.mirror.proc
                dead = proc is None or proc.poll() is not None
            elif isinstance(self.mirror, PollMirror):
                # 截图仍在刷新也要恢复实时投屏，连续失败时逐步延长重试间隔。
                if self._retry_embed_at is not None and time.monotonic() >= self._retry_embed_at:
                    self.reconnect(retry=True)
                    return
                dead = self._retry_embed_at is None and time.monotonic() - self.mirror.last_frame > 12
            if dead and time.monotonic() - self._last_reconnect > 8:
                self._last_reconnect = time.monotonic()
                self.reconnect()
        except Exception:
            pass

    def _state_path(self) -> Path:
        return BASE / "logs" / "gui-state.json"

    def _read_gui_state(self) -> dict:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_gui_state(self, **values) -> None:
        path = self._state_path()
        temp = path.with_name(f".gui-state-{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps({**self._read_gui_state(), **values}, ensure_ascii=False), encoding="utf-8")
            temp.replace(path)
        except OSError:
            pass

    def _load_saved_serial(self) -> str:
        return str(self._read_gui_state().get("serial") or "")

    def _save_serial(self, serial: str) -> None:
        self._write_gui_state(serial=serial)

    def _on_device_selected(self, _event=None):
        serial = self.device_var.get().strip()
        self._save_serial(serial)
        self._show_log_device(serial)
        self._show_device_earnings()
        self.reconnect()

    def _choose_device(self, serial: str):
        if serial in self.online_devices:
            self.device_var.set(serial)
            self._on_device_selected()

    def reconnect(self, *, retry: bool = False):
        serial = self.device_var.get().strip()
        if serial not in self.online_devices:
            return
        self._mirror_gen += 1
        gen = self._mirror_gen
        self._busy_until = time.monotonic() + 6
        self.stop_mirror()
        changed = serial != self.serial
        self._retry_embed_at = None
        if changed or not retry:
            self._embed_fails = 0
        self.serial = serial
        self._sync_video_layout()
        self.canvas.pack_forget()
        if changed:
            self._show_log_device(serial)
            self._show_device_earnings()
        self.set_status("正在启动投屏…")

        def fallback(reason: str):
            self._post_ui(self._on_embed_fail, serial, gen, reason)

        self.root.update_idletasks()
        host_hwnd = self.stage.winfo_id()
        self.mirror = ScrcpyMirror(self, host_hwnd, serial, fallback)
        self.mirror.start()

    def _on_embed_fail(self, serial: str, gen: int, reason: str):
        if self.serial != serial or gen != self._mirror_gen:
            return
        now = time.monotonic()
        if (isinstance(self.mirror, ScrcpyMirror) and self.mirror.attached_at is not None
                and now - self.mirror.attached_at >= 60):
            self._embed_fails = 0
        self._embed_fails += 1
        delay = EMBED_RETRY_SECONDS[min(self._embed_fails, len(EMBED_RETRY_SECONDS)) - 1]
        self._retry_embed_at = now + delay if SCRCPY else None
        self._busy_until = now
        self._start_poll(serial, gen)
        note = f"约 {delay} 秒后重试实时投屏" if SCRCPY else "未安装 scrcpy"
        self.set_status(f"截图轮询中，{note}")
        self.append_log(f"[投屏] {reason}，临时切换截图轮询，{note}", device=serial)

    def _start_poll(self, serial: str, gen: int):
        if gen != self._mirror_gen:
            return
        self.stop_mirror()
        self.canvas.pack(fill="both", expand=True)
        self.mirror = PollMirror(self, self.canvas, serial, lambda r: None)
        self.mirror.start()

    def _projection_formats(self) -> list[tuple[int, int]]:
        return [self.projection_sizes.get(serial, window_layout.UNKNOWN_DEVICE_SIZE)
                for serial in (self.serial or "", *self.extras)]

    def _projection_resized(self, serial: str, size: tuple[int, int]):
        if self.projection_sizes.get(serial) == size:
            return
        self.projection_sizes[serial] = size
        self._expand_multi_window()
        self._layout_body()

    def _expand_multi_window(self):
        if not self.extras or self.root.state() != "normal":
            return
        bounds = window_layout.get_bounds(self._hwnd)
        if bounds is None:
            return
        pixel = self._display.pixels
        original, last = self._auto_width or (bounds.width, bounds.width)
        if abs(bounds.width - last) > 2:
            return  # 保留用户手动拖出来的宽度。
        frame = window_layout.frame_size(self._hwnd, self._display)
        reserve = frame[0] + pixel(ACTIVITY_PANE_WIDTH + 26)
        layout = window_layout.projection_layout(
            self._projection_formats(), (self._display.work.width - reserve, self._body.winfo_height()),
            gap=pixel(4), caption=pixel(26),
        )
        desired = max((cell.x + cell.width for cell in layout), default=0) + reserve
        width = min(self._display.work.width, max(original, desired))
        self._auto_width = (original, width)
        if width != bounds.width:
            self._set_window_bounds(window_layout.Bounds(
                bounds.x, bounds.y, width, bounds.height).fit(self._display.work))

    def _sync_video_layout(self):
        """Keep unchanged streams running while adding or removing screen tiles."""
        show_devices = self.multi_view and self.serial in self.online_devices
        extras = [serial for serial in self.online_devices if serial != self.serial][:3] if show_devices else []
        layout_key = (self.serial, *extras)
        if layout_key == self._layout_key:
            return

        for serial in list(self.extras):
            if serial not in extras:
                tile, mirror, _label = self.extras.pop(serial)
                mirror.stop()
                tile.destroy()
        if extras:
            self.primary_label.configure(text=f"{self.serial} · 任务设备")
        self.paste_button.configure(text="粘贴到主屏" if extras else "粘贴到手机")

        for serial in extras:
            if serial not in self.extras:
                tile = tk.Frame(self.video_grid, bg="black")
                label = ttk.Button(tile, text=f"{serial} · 选为任务设备",
                                   command=lambda device=serial: self._choose_device(device))
                canvas = tk.Canvas(tile, bg="black", highlightthickness=0)
                mirror = PollMirror(self, canvas, serial, lambda _r: None)
                mirror.start()
                self.extras[serial] = (tile, mirror, label)
        self._layout_key = layout_key
        self._expand_multi_window()
        self._layout_body()

    def toggle_multi_view(self):
        self.multi_view = not self.multi_view
        self.multi_btn.configure(text="关闭多设备" if self.multi_view else "多设备投屏")
        self._sync_video_layout()
        if not self.multi_view and self._auto_width is not None:
            original, widened = self._auto_width
            self._auto_width = None
            if self.root.state() == "normal" and (bounds := window_layout.get_bounds(self._hwnd)) is not None:
                if original != widened and abs(bounds.width - widened) <= 2:
                    self._set_window_bounds(window_layout.Bounds(
                        bounds.x, bounds.y, original, bounds.height).fit(self._display.work))

    def _resize_mirror(self):
        if isinstance(self.mirror, ScrcpyMirror):
            self.mirror.resize()

    def stop_mirror(self):
        if self.mirror:
            try:
                self.mirror.stop()
            except Exception:
                pass
            self.mirror = None

    def open_standalone(self):
        serial = self.serial or self.device_var.get().strip()
        if not serial:
            messagebox.showwarning(APP_TITLE, "还没有选择设备")
            return
        exe = SCRCPY or "scrcpy"
        self._spawn_console([exe, "-s", serial, "--stay-awake"], title="scrcpy")

    def key(self, code: int):
        serial = self.serial or self.device_var.get().strip()
        if not serial:
            return
        threading.Thread(target=lambda: adb_run(["shell", "input", "keyevent", str(code)],
                                                serial, timeout=8), daemon=True).start()

    def set_screen_awake(self, awake: bool):
        serial = self.device_var.get().strip()
        if not serial or serial not in self.online_devices:
            self.set_status("请先选择在线的手机")
            return
        if serial in self._changing_power:
            return
        self._changing_power.add(serial)
        action = "唤醒" if awake else "息屏"
        self.set_status(f"正在发送{action}指令…")

        def shell(command: str) -> str:
            result = adb_run(["shell", command], serial, timeout=8)
            if result.returncode:
                raise AdbError("ADB 操作失败，请检查设备连接")
            return result.stdout

        def finish(message: str):
            self._changing_power.discard(serial)
            if self.device_var.get().strip() == serial:
                self.set_status(message)
            self.append_log(f"[操控设备] {message}", device=serial)

        def work():
            try:
                screen_power.set_awake(shell, awake)
                message = f"手机已{action}"
            except AdbError as error:
                message = str(error)
            except (OSError, subprocess.SubprocessError):
                message = f"未确认{action}结果，请检查 ADB 连接"
            self._post_ui(finish, message)

        threading.Thread(target=work, daemon=True).start()

    def _paste_shortcut(self, event):
        # 仅接收投屏区域的按键，保留本机输入框、日志和对话框的原有行为。
        for _, mirror, _ in self.extras.values():
            if event.widget is mirror.canvas:
                self.paste_phone(mirror)
                return "break"
        if event.widget in (self.stage, self.canvas, self.paste_button) or (
                event.widget is self.root and isinstance(self.mirror, ScrcpyMirror) and not self.extras):
            self.paste_phone()
            return "break"

    def paste_phone(self, mirror: ScrcpyMirror | PollMirror | None = None):
        mirror = mirror or self.mirror
        if not mirror or mirror.serial not in self.online_devices or not mirror.active():
            self.set_status("请先连接手机并等待投屏就绪")
            return
        serial = mirror.serial
        if serial in self._pasting:
            return
        if not ADB or not SCRCPY:
            self.set_status("粘贴到手机需要安装 ADB 和 scrcpy")
            return
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            self.set_status("无法读取剪贴板，请先在电脑上复制文本")
            return
        self._pasting.add(serial)
        self.set_status(f"正在粘贴到 {serial}…")

        def finish(status: str):
            self._pasting.discard(serial)
            if mirror.active():
                self.set_status(status)

        def work():
            try:
                paste.paste_text(serial, text, adb=ADB, scrcpy=SCRCPY, env=child_env(),
                                 active=mirror.active)
                status = f"已向 {serial} 发送粘贴，请查看手机输入框"
            except paste.PasteError as error:
                status = str(error)
            except (OSError, subprocess.SubprocessError, ValueError):
                status = "未确认粘贴结果，请检查手机输入框和连接"
            self._post_ui(finish, status)

        threading.Thread(target=work, daemon=True).start()

    def set_status(self, text: str):
        self.mirror_kind.set(text)

    # ---- 脚本
    def run_cmd(self, argv, label: str = "", *, task_label: str | None = None):
        """设备独享一个脚本进程，输出按设备归档到界面。"""
        serial = self.device_var.get().strip()
        if serial not in self.online_devices:
            if task_label is not None:
                messagebox.showwarning(APP_TITLE, "请先选择一台在线的任务设备。", parent=self.root)
                return
            serial = None
        hardware_id = self.device_hardware.get(serial) if serial is not None else None
        running_serial = next((endpoint for endpoint, job in self.jobs.items() if job.process.poll() is None
                               and (endpoint == serial or (hardware_id is not None and job.hardware_id == hardware_id))),
                              serial)
        current = self.jobs.get(running_serial)
        if current and current.process.poll() is None:
            if not messagebox.askyesno(APP_TITLE, "此设备已有脚本在运行。停止它，再启动新任务？", parent=self.root):
                return
            if not self._stop_job(running_serial):
                return

        cmd = [PYTHON, str(SCRIPTS / argv[0])] + [str(a) for a in argv[1:]]
        env = child_env()
        env[alerts.GUI_EVENTS] = "1"
        app_key = SCRIPT_APPS.get(Path(argv[0]).name)
        if app_key is not None:
            env["DROIDFLEET_GUI_COIN_EVENTS"] = "1"
            env.pop("DROIDFLEET_LOG_FILE", None)
        if serial:
            env["ADB_SERIAL"] = serial
            env["ANDROID_SERIAL"] = serial
        self._drain_log(self.log_queue.qsize())
        self._show_log_device(serial)
        self.append_log(f"━━  {label or '运行任务'}  ━━", tag="task", device=serial)
        try:
            process = subprocess.Popen(
                cmd, cwd=str(BASE), env=env, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                bufsize=1, creationflags=CREATE_NO_WINDOW,
            )
        except OSError as error:
            self.append_log(f"启动失败：{error}", device=serial)
            return
        job = self.jobs[serial] = DeviceJob(process, app_key, task_label or label or "运行任务", hardware_id=hardware_id)
        if app_key is not None and task_label is not None:
            self.live_coins[serial, app_key] = LiveCoins(task_label, date.today())
            self._show_device_earnings()
        self._update_stop_button()
        threading.Thread(target=self._pump, args=(job, serial), daemon=True).start()

    def _pump(self, job: DeviceJob, serial: str | None):
        proc = job.process

        def enqueue(entry: LogHeading | CoinUpdate | JobExit | alerts.Alert | str):
            self.log_queue.put(JobOutput(serial, proc.pid, entry))

        assert proc.stdout is not None
        task_seen = False
        with proc.stdout:
            for line in proc.stdout:
                text = line.rstrip("\r\n")
                if text.startswith(COIN_EVENT_PREFIX):
                    earning = read_earning(text.removeprefix(COIN_EVENT_PREFIX))
                    if earning is not None:
                        enqueue(earning)
                    continue
                if text.startswith(alerts.PREFIX):
                    event = alerts.read(text.removeprefix(alerts.PREFIX))
                    if event is not None:
                        enqueue(event)
                    continue
                fields = text.split(" | ", 4)
                if len(fields) >= 4 and fields[3] == "开始前金币":
                    if task_seen:
                        enqueue(LogHeading(f"{fields[1]}·{fields[2]}"))
                    task_seen = True
                enqueue(text)
        enqueue(JobExit(job, proc.wait()))

    def stop_script(self):
        self._stop_job(self.visible_log_device)

    def _stop_job(self, serial: str | None) -> bool:
        job = self.jobs.get(serial)
        if job is None or job.process.poll() is not None:
            return True
        proc = job.process
        job.stop_requested = True
        try:
            try:
                result = subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                                        capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=4)
                terminated = result.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                terminated = False
            if not terminated and proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired) as error:
            if proc.poll() is None:
                job.stop_requested = False
                self.append_log(f"[停止失败] {error}", device=serial)
                return False
        self.append_log("[停止] 已终止此设备的脚本", device=serial)
        self._update_stop_button()
        return True

    def _spawn_console(self, argv, title=APP_NAME):
        workdir = str(BASE)
        inner = subprocess.list2cmdline([str(a) for a in argv])
        cmd = ["cmd", "/c", "start", title, "cmd", "/k", inner]
        try:
            subprocess.Popen(cmd, cwd=workdir, env=child_env(), creationflags=CREATE_NO_WINDOW)
        except Exception as error:
            messagebox.showerror(APP_TITLE, f"打开命令行失败: {error}")

    def open_logs(self):
        try:
            path = log_directory().resolve()
            path.mkdir(parents=True, exist_ok=True)
            explorer = Path(os.environ.get("WINDIR", r"C:\Windows")) / "explorer.exe"
            subprocess.Popen([str(explorer), str(path)])
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror(APP_TITLE, f"打开日志目录失败：{error}", parent=self.root)

    # ---- 日志
    def _log_view(self, device: str | None) -> tk.Text:
        view = self.log_views.get(device)
        if view is None:
            view = tk.Text(self.log_frame, width=36, height=10, wrap="word", state="disabled", font=self._log_font)
            # 每次传入 Python 回调都会注册新的 Tcl 命令，只在创建时绑定一次。
            def scroll(first, last):
                if self.log is view:
                    self.log_scroll.set(first, last)

            view.configure(yscrollcommand=scroll)
            view.tag_configure("alert", foreground="#9c3617")
            view.tag_configure("task", font=self._heading_font, foreground="#173654",
                               background="#e6eef6", spacing1=6, spacing3=4)
            self.log_views[device] = view
        return view

    def _refresh_log_choices(self):
        values = dict.fromkeys([CONSOLE_LOG, *self.online_devices, *filter(None, self.log_views)])
        self.log_device_box.configure(values=tuple(values))

    def _show_log_device(self, device: str | None):
        view = self._log_view(device)
        if view is not self.log:
            self.log.pack_forget()
            self.log = view
        self.visible_log_device = device
        self.log_device_var.set(device or CONSOLE_LOG)
        self.log_scroll.set(*self.log.yview())
        self.log.pack(side="left", fill="both", expand=True)
        self._refresh_log_choices()
        self._update_stop_button()

    def _on_log_device_selected(self, _event=None):
        value = self.log_device_var.get()
        self._show_log_device(None if value == CONSOLE_LOG else value)

    def _update_stop_button(self):
        job = self.jobs.get(self.visible_log_device)
        self.stop_button.state(["!disabled"] if job and job.process.poll() is None else ["disabled"])

    def append_log(self, text: str, *, tag: str = "", device: str | None = None):
        view = self._log_view(device)
        follow = view.yview()[1] >= 0.999
        view.configure(state="normal")
        view.insert("end", text + "\n", tag)
        excess = int(view.index("end-1c").split(".")[0]) - 1 - LOG_LINE_LIMIT
        if excess > 0:
            view.delete("1.0", f"{excess + 1}.0")
        if follow:
            view.see("end")
        view.configure(state="disabled")

    def clear_log(self):
        self._drain_log(self.log_queue.qsize())
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def notify_alert(self, event: alerts.Alert, *, device: str | None = None, app: str | None = None):
        source = next((name for key, name, _guide, _tasks in TASK_TABS if key == app), "")
        context = " · ".join(part for part in (source, device) if part)
        self.append_log(f"[告警] {event.title}\n{event.message}", tag="alert", device=device)
        self._alerts.append((event, context))
        if not self._alert_scheduled:
            self._alert_scheduled = True
            self.root.after_idle(self._show_next_alert)

    def _show_next_alert(self):
        event, context = self._alerts.popleft()
        try:
            if self.root.state() == "iconic":
                self.root.deiconify()
            body = f"{context}\n\n{event.message}" if context else event.message
            messagebox.showwarning(f"CoinFlow 告警 · {event.title}", body, parent=self.root)
        finally:
            if self._alerts:
                self.root.after_idle(self._show_next_alert)
            else:
                self._alert_scheduled = False

    def _post_ui(self, call: Callable[..., None], *args) -> None:
        # 投屏启动失败也可能由主线程上报，不能等自己消费队列。
        try:
            self.log_queue.put(UiCallback(call, args), block=threading.current_thread() is not threading.main_thread())
        except queue.Full:
            self.root.after_idle(call, *args)

    def _drain_log(self, count: int):
        settled = False
        pending: list[str] = []
        device = None
        for _ in range(count):
            try:
                output = self.log_queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(output, JobOutput) and isinstance(output.entry, str):
                if pending and device != output.device:
                    self.append_log("\n".join(pending), device=device)
                    pending.clear()
                device = output.device
                pending.append(output.entry)
                continue
            if pending:
                self.append_log("\n".join(pending), device=device)
                pending.clear()
            if isinstance(output, UiCallback):
                output.call(*output.args)
            elif isinstance(output, LogStorageUpdate):
                self._show_log_storage(output)
            elif isinstance(output.entry, LogHeading):
                self.append_log(f"━━  {output.entry.title}  ━━", tag="task", device=output.device)
            elif isinstance(output.entry, alerts.Alert):
                job = self.jobs.get(output.device)
                if job is not None and job.process.pid == output.pid:
                    self.notify_alert(output.entry, device=output.device, app=job.app)
            else:
                settled = self._record_job_update(output) or settled
        if pending:
            self.append_log("\n".join(pending), device=device)
        if settled:
            self._refresh_earnings()

    def _record_job_update(self, output: JobOutput) -> bool:
        event = output.entry
        if isinstance(event, JobExit):
            self.append_log(f"[退出码 {event.code}]", device=output.device)
            if (not event.job.stop_requested and event.code not in (0, 130)
                    and (event.code & 0xFFFFFFFF) != WINDOWS_CONTROL_C_EXIT):
                self.notify_alert(alerts.Alert(
                    "任务异常退出", f"「{event.job.label}」异常退出，退出码 {event.code}。请查看运行日志。",
                ), device=output.device, app=event.job.app)
        job = self.jobs.get(output.device)
        if job is None or job.process.pid != output.pid:
            return False
        if isinstance(event, JobExit):
            del self.jobs[output.device]
            self._update_stop_button()
        if job.app is None:
            return False
        key = (output.device, job.app)
        live = self.live_coins.get(key)
        if isinstance(event, JobExit):
            if live is not None:
                live.running = False
            self._show_device_earnings()
            return False
        if not isinstance(event, CoinUpdate) or event.at.date() != date.today():
            return False
        if event.scope == "start" or live is None or live.task != event.task or live.day != event.at.date():
            live = self.live_coins[key] = LiveCoins(event.task, event.at.date())
        if event.scope == "credit":
            live.received += event.delta or 0
        elif event.scope == "task":
            live.running, live.delta = False, event.delta
        self._show_device_earnings()
        return event.scope == "task"

    def _show_device_earnings(self):
        serial = self.device_var.get().strip() or None
        for app, panel in self.coin_panels.items():
            panel.show_live(self.live_coins.get((serial, app)))

    def _tick_log(self):
        self._drain_log(64)
        self.root.after(120 if self.log_queue.empty() else 12, self._tick_log)

    def prune_logs(self):
        if self._scanning_logs:
            return
        if messagebox.askyesno("清理日志", "删除修改时间超过 7 天的日志和任务截图。保留收益数据库和设备设置。"
                               "\n\n确定清理？", parent=self.root):
            self._scan_log_storage(prune=True)

    def _scan_log_storage(self, *, prune: bool = False):
        if self._scanning_logs:
            return
        self._scanning_logs = True
        self.prune_button.state(["disabled"])
        if prune:
            self.log_size.set("Logs 清理中…")

        def work():
            try:
                directory = log_directory()
                protected = ()
                if prune:
                    if directory.resolve() in {BASE.resolve(), Path.home().resolve()}:
                        raise ValueError("请选择专用日志目录")
                    database = earnings.database_path(base=BASE).resolve()
                    protected = (database,)
                result = log_storage.inspect_logs(directory, prune=prune, protected=protected)
                update = LogStorageUpdate(result, prune)
            except (OSError, RuleError, ValueError) as error:
                update = LogStorageUpdate(None, prune, str(error))
            self.log_queue.put(update)

        threading.Thread(target=work, daemon=not prune).start()

    def _show_log_storage(self, update: LogStorageUpdate):
        self._scanning_logs = False
        self.prune_button.state(["!disabled"])
        result = update.result
        if result is None:
            self.log_size.set("Logs 无法读取")
            if update.prune:
                messagebox.showerror("清理日志失败", update.error, parent=self.root)
            return
        self.log_size.set(f"Logs {format_log_size(result.size)}" + ("+" if result.errors else ""))
        if update.prune:
            summary = f"已清理 {result.removed:,} 个文件，释放 {format_log_size(result.reclaimed)}。"
            if result.errors:
                summary += f"\n另有 {result.errors} 处无法访问，已跳过。"
            self.append_log(f"[日志清理] {summary}")
            messagebox.showinfo("清理日志", summary, parent=self.root)

    def _tick_log_storage(self):
        self._scan_log_storage()
        self.root.after(45000, self._tick_log_storage)

    def _refresh_earnings(self):
        day = datetime.now().astimezone().date()
        for panel in self.coin_panels.values():
            panel.set_day(day)
        try:
            records = earnings.daily_earnings(earnings.database_path(base=BASE), day)
        except (OSError, sqlite3.Error, RuleError, ValueError):
            for panel in self.coin_panels.values():
                panel.set_records(None)
            return
        grouped: dict[str, list[earnings.SettledEarning]] = {key: [] for key in self.coin_panels}
        for record in records:
            if record.app in grouped:
                grouped[record.app].append(record)
        for key, panel in self.coin_panels.items():
            panel.set_records(tuple(grouped[key]))
        self._show_device_earnings()

    def _tick_earnings(self):
        self._refresh_earnings()
        self.root.after(5000, self._tick_earnings)

    # ---- 退出
    def _on_close(self):
        active = [serial for serial, job in self.jobs.items() if job.process.poll() is None]
        if active and not messagebox.askyesno(APP_TITLE, f"还有 {len(active)} 个脚本在运行。停止后关闭控制台？",
                                             parent=self.root):
            return
        for serial in active:
            if not self._stop_job(serial):
                return
        self._remember_window()
        if self._normal_window is not None:
            state = self.root.state()
            maximized = state == "zoomed" or state == "iconic" and self._last_window_state == "zoomed"
            saved = window_layout.Placement(self._normal_window.bounds, self._normal_window.dpi,
                                            maximized)
            self._write_gui_state(window=saved.settings())
        self.stop_mirror()
        for _tile, mirror, _label in self.extras.values():
            try:
                mirror.stop()
            except Exception:
                pass
        self.extras.clear()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main() -> int:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(f"{APP_NAME}.Console")
    except Exception:
        pass
    selftest = "--selftest" in sys.argv
    app = App(discover_devices=not selftest)
    if selftest:
        # 只列出已支持的任务，不运行手机任务。
        def start():
            app.run_cmd(("soda.py", "tasks"), "汽水音乐·查看任务清单")

        def finish():
            text = app.log.get("1.0", "end")
            out = BASE / "logs" / "gui-selftest.txt"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
            app._on_close()

        app.root.after(1200, start)
        app.root.after(15000, finish)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
