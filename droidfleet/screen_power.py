"""Android display checks shared by the console and per-device task runners."""

from __future__ import annotations

import re
import time
from typing import Callable

from droidfleet.device import AdbError

Shell = Callable[[str], str | bytes]
POWER = "dumpsys power"
DISPLAY = "dumpsys display"
POLICY = "dumpsys window policy"
READS = {("shell", query) for query in (POWER, DISPLAY, POLICY)}
WAKE = "input keyevent KEYCODE_WAKEUP"
SLEEP = "input keyevent KEYCODE_SLEEP"


def _text(output: str | bytes) -> str:
    return output.decode("utf-8", "replace") if isinstance(output, bytes) else output


def _display_state(dump: str) -> bool | None:
    match = re.search(r"(?:mScreenState|Display Power:\s*state|mGlobalDisplayState)\s*=\s*(\w+)", dump)
    if match:
        if match[1] in ("ON", "VR", "ON_SUSPEND"):
            return True
        if match[1] in ("OFF", "DOZE", "DOZE_SUSPEND"):
            return False
    return None


def is_awake(shell: Shell) -> bool | None:
    power = _text(shell(POWER))
    state = _display_state(power)
    if state is not None:
        return state
    match = re.search(r"\bmWakefulness\s*=\s*(Awake|Dreaming|Asleep|Dozing)\b", power, re.I)
    if match:
        return match[1].lower() in ("awake", "dreaming")
    return _display_state(_text(shell(DISPLAY)))


def set_awake(shell: Shell, awake: bool) -> None:
    # Dedicated keys are idempotent, unlike the power toggle.
    shell(WAKE if awake else SLEEP)
    deadline = time.monotonic() + 5
    while True:
        time.sleep(0.3)
        if is_awake(shell) is awake:
            return
        if time.monotonic() >= deadline:
            target = "亮屏" if awake else "息屏"
            raise AdbError(f"未确认手机已{target}，请检查设备")


def _locked(shell: Shell) -> bool:
    policy = _text(shell(POLICY))
    # Some Samsung devices keep showingAndNotOccluded=true after unlocking.
    match = re.search(r"(?m)^\s*(?:showing|mShowingLockscreen|mIsShowing)=(true|false)\b", policy)
    return bool(match and match[1] == "true")


def prepare_task(shell: Shell, report: Callable[[str], None]) -> None:
    state = is_awake(shell)
    if state is None:
        raise AdbError("未识别手机亮屏状态，请检查 ADB 连接")
    if not state:
        report("检测到手机息屏，正在唤醒")
        set_awake(shell, True)
        report("已确认手机亮屏")
    if not _locked(shell):
        return
    report("手机处于锁屏界面，请在 30 秒内手动解锁")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        time.sleep(1)
        if not _locked(shell) and is_awake(shell):
            report("已解锁，继续任务")
            return
    raise AdbError("手机仍未解锁，未开始任务")
