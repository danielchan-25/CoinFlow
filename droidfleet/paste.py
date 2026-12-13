"""One-shot Unicode paste for a specific Android mirror, independent of window focus."""

from __future__ import annotations

import re
import secrets
import socket
import struct
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Callable


class PasteError(Exception):
    """Safe to display. Never include clipboard data or raw subprocess output."""


def _message(text: str) -> bytes:
    if not text or "\0" in text:
        raise PasteError("请先在电脑上复制纯文本")
    data = text.replace("\r\n", "\n").encode("utf-8")
    # scrcpy SET_CLIPBOARD: type, sequence, paste, UTF-8 byte length.
    if len(data) > 256 * 1024 - 14:
        raise PasteError("剪贴板文本过长，请分段粘贴")
    return struct.pack(">BQBI", 9, 1, 1, len(data)) + data


def _connect(port: int, proc: subprocess.Popen) -> socket.socket:
    # ADB accepts connections before the Android side starts listening.
    deadline = time.monotonic() + 5
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=1)
            try:
                if sock.recv(1) == b"\0":
                    return sock
            except OSError:
                pass
            sock.close()
        except OSError:
            pass
        time.sleep(0.1)
    raise PasteError("手机粘贴通道未就绪，请检查设备连接和 scrcpy 版本")


def _send(sock: socket.socket, message: bytes) -> None:
    # Never retry an input on lost ACK. The phone may already have pasted it.
    sock.settimeout(3)
    sock.sendall(message)
    with sock.makefile("rb") as stream:
        if stream.read(9) != struct.pack(">BQ", 1, 1):
            raise PasteError("手机未确认剪贴板更新，请先检查输入框")


def paste_text(serial: str, text: str, *, adb: str, scrcpy: str, env: dict[str, str],
               active: Callable[[], bool]) -> None:
    if not serial or not active():
        raise PasteError("请先选择在线的投屏设备")
    message = _message(text)
    server = Path(env.get("SCRCPY_SERVER_PATH") or Path(scrcpy).with_name("scrcpy-server"))
    if not server.is_file():
        raise PasteError("未找到 scrcpy-server，请检查 scrcpy 安装目录")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def run(*args: str) -> str:
        return subprocess.run(args, capture_output=True, check=True, timeout=8,
                              env=env, creationflags=flags).stdout.decode("utf-8", "replace").strip()

    version = re.match(r"scrcpy (\d+(?:\.\d+)+)\b", run(scrcpy, "--version"))
    if not version or int(version[1].split(".")[0]) not in range(2, 6):
        raise PasteError("粘贴需要 scrcpy 2.x 至 5.x")
    target = (adb, "-s", serial)
    scid = f"{secrets.randbits(31):08x}"
    remote = f"/data/local/tmp/coinflow-paste-{scid}.jar"
    port = None
    proc = None
    try:
        run(*target, "push", str(server), remote)
        port = int(run(*target, "forward", "tcp:0", f"localabstract:scrcpy_{scid}"))
        proc = subprocess.Popen([
            *target, "shell", f"CLASSPATH={remote}", "app_process", "/",
            "com.genymobile.scrcpy.Server", version[1], f"scid={scid}", "tunnel_forward=true",
            "audio=false", "video=false", "control=true", "clipboard_autosync=false",
            "send_device_meta=false", "send_dummy_byte=true", "cleanup=false",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, env=env)
        with _connect(port, proc) as sock:
            if not active():
                raise PasteError("投屏已切换，已取消粘贴")
            _send(sock, message)
    finally:
        if proc is not None:
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if port is not None:
            with suppress(OSError, subprocess.SubprocessError):
                run(*target, "forward", "--remove", f"tcp:{port}")
        with suppress(OSError, subprocess.SubprocessError):
            run(*target, "shell", "rm", "-f", remote)
