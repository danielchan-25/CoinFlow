#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快手极速版「去赚钱」任务自动化（adb 截屏 + Vision OCR 驱动）。

为什么用 OCR 而不是 uiautomator：
    该机型（SM-G986U1 / Android 13）上快手任务中心长期有悬浮动画
    （「大额奖励即将到账」等），uiautomator dump 经常报
    "could not get idle state" 并返回过期层级；而 screencap + Vision OCR
    稳定可用。优先使用可信的控件边界，缺失时用 OCR 文本框。

任务类型与处理：
    A 一键领取      -> 领奖弹窗 -> 关闭弹窗
    B 看广告得金币  -> AwardVideoPlayActivity -> 底部 CTA -> 广告/直播间 -> 关闭 -> 领奖
    C 刷广告视频    -> PhotoDetailActivity 广告信息流，逐条停留后上滑
    D 看内容领金币  -> AdKwaiRnActivity 应用推广页，只点「直接领金币」，下载类一律放弃
    E H5 活动       -> KwaiYodaWebViewActivity 内的「开心收下 / 立即领取」
    F 看直播        -> 停留 95s 后关闭并退出直播间

硬性黑名单（永不点击）：认证 / 实名 / 银行卡 / 身份证 / 驾照 / 绑定 / 支付 / 提现 /
借钱贷款 / 下单购买 / 商城逛街 / 下载安装 / 邀请分享 / 通讯录 / 第三方 App 跳转 /
刮奖抽奖翻倍竞猜报名 / 签到日历睡觉 等，详见 DENY_PATTERNS。

用法：
    python3 scripts/kuaishou_rewards.py --dry-run              # 只扫描打印计划
    python3 scripts/kuaishou_rewards.py --minutes 15           # 跑 15 分钟
    python3 scripts/kuaishou_rewards.py --rounds 1 --minutes 5 --verbose
    python3 scripts/kuaishou_rewards.py --only "广告|直播"      # 只跑匹配的任务

输出：stdout 逐条状态 + logs/kuaishou/ 下的每次运行日志
"""

from __future__ import annotations

import argparse
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional, Sequence, Tuple

from droidfleet import earnings, log as run_log, ocr as shared_ocr, progress, safety, screen_power, tasklist
from droidfleet.device import AdbError, AdbTransportError, focused_component, is_adb_transport_failure
from droidfleet.human import HumanProfile, Observation, confirm_stable, observe_tap, read_after_interruption
from droidfleet.ollama import (
    RecoveryDecision, diagnose_screen, locate_exit, matches_dismissal, recover_screen, risky_dismissal,
)
from droidfleet.rules import load_rules

PKG = "com.kuaishou.nebula"
MAIN_ACTIVITY = f"{PKG}/com.yxcorp.gifshow.HomeActivity"
DEFAULT_SERIAL = (os.environ.get("ADB_SERIAL") or os.environ.get("ANDROID_SERIAL")
                  or load_rules("kuaishou").get("app.kuaishou.default_serial", ""))

SCREEN_W, SCREEN_H = 1080, 2400
CONTENT_BOTTOM = 2127        # 底部导航上沿
TAP_MAX_Y = 2060            # 普通任务的点击上界
Bounds = tuple[float, float, float, float]

CENTER_TITLE = "任务中心"
CENTER_BACK_MARKS = "〈<‹＜《«←❮"
REWARDS_TAB_TEXTS = {"去赚钱", "去赚产"}
COIN_HEADER_RE = re.compile(r"^金[币市]\s*[:：]\s*(\d{1,9}(?:[,，]\d{3}){0,2})(?![\d,，])")
CASH_HEADER_RE = re.compile(r"现金\s*[:：]\s*(\d+(?:[.．·]\d{1,2})?)(?![\d.．·])")
SEARCH_TASK = "搜索看广告"
WATCH_AD_TASK = "看广告得金币"
MIN_WATCH_AD_OFFER = 100
SEARCH_TITLE = r"(?:搜索看广告|搜索广告赚金币|选词搜索赚金币|搜索[赚得领]金[币市])"
CHEST_BADGE_RE = re.compile(r"^[点卢]击领\d{1,7}(?:金[币市])?$")
SEARCH_COIN_AMOUNT = r"(\d+(?:[,，]\d{3})*)"
SEARCH_AD_TIMER_RE = re.compile(rf"([\dIl|]{{1,3}})(?:[sS]|秒)后可?(?:[领領嶺][取敢]?|取|敢){SEARCH_COIN_AMOUNT}金[币市幣]?")
SEARCH_AD_RECEIPT_RE = re.compile(rf"(?:已)?成功[领領][取収]{SEARCH_COIN_AMOUNT}(?:金[币市幣]|[币市幣][×xX]$)")
SEARCH_AD_PARTIAL_TIMER_RE = re.compile(r"[\dIl|]{1,3}(?:[sS]|秒)后(?:可)?(?:领|領|嶺|取|敢)")
SEARCH_REPLAY_RE = re.compile(r"再看[0-9一二三四五六七八九Il|]+个")
SEARCH_FINANCIAL_RE = re.compile(r"金融|银行|理财|投资|证券|保险|基金|信贷|炒股")
SEARCH_SAME_RECEIPT_WAIT = 7
OPEN_TASK_ACTIONS = {
    "连续看视频7天": {"去看视频"},
    "刷广告视频赚金币": {"领福利"},
    "连续刷广告得金币": {"领金币"},
    WATCH_AD_TASK: {"领福利", "领金币"},
    "看内容领金币": {"去观看"},
    SEARCH_TASK: {"去搜索"},
    "翻卡赢金币": {"去翻卡"},
    "看短剧领金币": {"去领取", "去看剧"},
    "到饭点领饭补": {"去领取"},
    "看小说领金币": {"领福利", "去领取"},
    "浏览金币商城权益兑换页面": {"去浏览"},
    "连续签到14天得18.5元": {"查看日历"},
    "前3天打卡得金币": {"查看日历", "去打卡", "去领取"},
    "任务中心宝箱": {"点击领"},
    "任务中心悬浮奖励": {"立即领取"},
}
OPEN_TASK_LOCAL_EXCEPTIONS = {
    "浏览金币商城权益兑换页面": {"商城"},
    "连续签到14天得18.5元": {"签到", "日历"},
    "前3天打卡得金币": {"日历"},
}

ACTION_LABELS = (
    "领福利", "去领取", "去观看", "去完成", "去打开", "去搜索", "去参与", "去赚钱",
    "去翻卡", "去打卡", "拆盲盒", "领红包", "去提现", "去下单", "去逛街", "去游玩",
    "去邀请", "喂饲料", "去看剧", "去浏览", "去抽奖", "去分享", "去刮奖", "去赚金",
    "去报名", "去翻倍", "去挖矿", "待睡觉", "查看日历", "领现金", "领",
)

DENY_PATTERNS = [
    r"认证", r"实名", r"银行卡", r"信用卡", r"身份证", r"驾照", r"驾驶证", r"绑定",
    r"支付", r"提现", r"借钱", r"贷款", r"借款", r"额度", r"分期",
    r"下单", r"购买", r"购物", r"商城", r"逛街", r"安装", r"下载",
    r"邀请", r"通讯录", r"分享", r"游戏", r"开通", r"注册",
    r"支付宝", r"夸克", r"快影", r"喜番", r"淘宝", r"微信", r"蚂蚁",
    r"刮奖", r"抽奖", r"翻倍", r"竞猜", r"报名", r"钓鱼", r"游玩", r"挖宝",
    r"睡觉", r"签到", r"日历", r"掼蛋", r"斗地主", r"红包",
    r"对局", r"牌友", r"寻宝", r"地图", r"骰子", r"鸭蛋", r"养女儿", r"换装",
    r"白拿", r"手机", r"邀好友", r"拉新", r"内容偏好", r"官方客服", r"超容易",
]

NEVER_TAP = (
    "下载", "安装", "立即打开", "关注", "关注并退出", "分享", "邀请", "支付",
    "确认支付", "绑定", "认证", "实名", "输入密码", "提现", "下单", "购买",
)

CLAIM_TEXTS = ("开心收下", "立即领取", "领取奖励", "去领奖", "点我再领", "领取")
CLOSE_TEXTS = ("关闭弹窗", "知道了", "我知道了", "关闭", "以后再说", "暂不")
AD_CTA_RE = re.compile(r"点击.{0,4}(看|领)|看\s*\d+\s*秒|领\s*\d+\s*金币")
NUM_RE = re.compile(r"^[\d,./%＋+\-]+$")
SUB_RE = re.compile(r"最高|单日|完成|^\d+/\d+$|已|天")
TASK_STATUS_LABELS = {
    "done": "完成",
    "skipped": "跳过",
    "failed": "失败",
    "unconfirmed": "未确认",
    "deferred": "待后续",
}


def report_progress(kind: str, label: str, *, task: str | None = None,
                    tap: tuple[str, int, int] | None = None, wait: float | None = None,
                    elapsed: float | None = None, coins: int | None = None, delta: int | None = None,
                    extra: str | None = None, level: str = "info",
                    visible: bool = True, **data) -> None:
    line = progress.format_line(progress.APP_KUAISHOU, task, label, tap=tap,
                                wait=wait, elapsed=elapsed, coins=coins, delta=delta, extra=extra)
    if task is not None:
        data["task"] = task
    if tap is not None:
        text, x, y = tap
        data.update(text=text, x=x, y=y)
    if wait is not None:
        data["wait_seconds"] = round(wait, 2)
    if elapsed is not None:
        data["duration_s"] = round(elapsed, 2)
    if coins is not None:
        data["coins"] = coins
    if delta is not None:
        data.update(delta=delta, coins_delta=delta)
    run_log.message(kind, line, to=sys.stdout if visible else None, level=level, line=line, **data)


class FlowError(RuntimeError):
    """流程中断，需要回退到任务中心。"""

class DeviceInterrupted(FlowError):
    """设备或前台应用暂时不可用。"""


class AdbRecoveryExpired(RuntimeError):
    """搜索任务的设备重连已超时。"""


class SearchActionUnconfirmed(FlowError):
    """设备恢复后，需要按新画面核对之前的操作。"""


class UnresolvedScreen(RuntimeError):
    """本地 AI 无法确认如何恢复当前页面。"""


class ScreenNotRecognized(FlowError):
    """当前页面与执行步骤不符。"""


class OcrFailure(FlowError):
    """快手截图已取得，文字识别失败。"""


# ------------------------------------------------------------------ adb

class Adb:
    def __init__(self, serial: str, profile: HumanProfile):
        self.serial = serial
        self.profile = profile
        self.width, self.height = SCREEN_W, SCREEN_H
        self.task_title: str | None = None
        self.recovery_seconds = 0.0
        self.recovery_expired = False

    def active_time(self) -> float:
        return time.monotonic() - self.recovery_seconds

    def _selector(self) -> list[str]:
        return ["-s", self.serial] if self.serial else []

    def _run(self, args: Sequence[str], timeout: float = 60, *, binary: bool = False) -> subprocess.CompletedProcess:
        started = time.monotonic()
        operation = "等待设备截图" if binary else "等待 ADB 响应"
        with progress.countdown(progress.APP_KUAISHOU, self.task_title, operation, timeout):
            text_options = {} if binary else {"encoding": "utf-8", "errors": "replace"}
            p = subprocess.run(["adb", *self._selector(), *args], capture_output=True,
                               timeout=timeout, **text_options)
        try:
            from droidfleet import log as run_log

            stderr = p.stderr.decode("utf-8", "replace") if binary else p.stderr
            run_log.adb_result(args=list(args), returncode=p.returncode,
                               ms=int((time.monotonic() - started) * 1000), stderr=stderr[:1000])
        except Exception:
            pass
        return p

    def ensure(self) -> None:
        for attempt in range(3):
            p = self._run(["get-state"], timeout=15)
            if p.returncode == 0 and p.stdout.strip() == "device":
                self.prepare_screen()
                return
            if attempt == 0:
                report_progress("device.reconnect", "重新连接设备")
                self._run(["connect", self.serial], timeout=20)
            self.pause(1.0)
        raise SystemExit(f"[adb] 设备不可用: {self.serial}")

    def prepare_screen(self) -> None:
        try:
            screen_power.prepare_task(lambda cmd: self.sh(cmd, timeout=10),
                                      lambda msg: report_progress("device.screen", msg, task=self.task_title))
        except (OSError, subprocess.TimeoutExpired) as error:
            raise DeviceInterrupted("未能确认屏幕状态，请检查 ADB 连接") from error

    def sh(self, command: str, timeout: int = 60) -> str:
        p = self._run(["shell", command], timeout=timeout)
        if p.returncode != 0:
            raise DeviceInterrupted(f"adb shell 失败: {command}: {p.stderr.strip()}")
        return p.stdout

    def tap(self, bounds: Bounds, text: str, *, allow_nav: bool = False) -> None:
        left, top, right, bottom = bounds
        if not allow_nav and top >= TAP_MAX_Y:
            raise FlowError(f"拒绝点击导航区控件「{text}」")
        sx, sy = self.width / SCREEN_W, self.height / SCREEN_H
        left, top, right, bottom = (
            round(left * sx, 9), round(top * sy, 9), round(right * sx, 9), round(bottom * sy, 9),
        )
        # 裁剪导航区后，仍须避开裁剪前的按钮中心。
        bottom_limit = bottom if allow_nav else min(bottom, round(TAP_MAX_Y * sy, 9))
        try:
            if not (0 <= left < right <= self.width and 0 <= top < bottom <= self.height):
                raise ValueError("按钮边界超出当前屏幕")
            center_x, center_y = (left + right) / 2, (top + bottom) / 2
            button_centers = {(int(center_x), int(center_y)), (round(center_x), round(center_y))}
            for _ in range(8):
                x, y = self.profile.tap_point((left, top, right, bottom_limit), self.width, self.height)
                if (x, y) not in button_centers:
                    break
            else:
                raise ValueError("无法在按钮内选出非中心落点")
        except ValueError as error:
            raise ScreenNotRecognized(f"「{text}」{error}") from error
        before = self.recovery_seconds
        if not self.foreground().startswith(PKG + "/"):
            raise DeviceInterrupted(f"快手已离开前台，未点击「{text}」")
        if self.recovery_seconds != before:
            raise SearchActionUnconfirmed(f"ADB 恢复后重新核对「{text}」的位置")
        self.sh(f"input tap {x} {y}")
        wait = self.profile.post_tap()
        report_progress("tap", "点击", task=self.task_title, tap=(text, x, y), wait=wait,
                        button_bounds=(left, top, right, bottom))
        progress.wait(progress.APP_KUAISHOU, self.task_title, "点击后等待页面响应", wait)

    def swipe(self, *, down: bool, distance: Tuple[float, float]) -> None:
        gesture = self.profile.swipe(self.width, self.height, down=down, distance=distance)
        before = self.recovery_seconds
        if not self.foreground().startswith(PKG + "/"):
            raise DeviceInterrupted("快手已离开前台")
        if self.recovery_seconds != before:
            raise SearchActionUnconfirmed("ADB 恢复后重新核对滑动前的页面")
        self.sh("input swipe " + " ".join(map(str, gesture)))
        progress.wait(progress.APP_KUAISHOU, self.task_title, "滑动后等待页面响应", self.profile.swipe_pause())

    def pause(self, seconds: float) -> None:
        progress.wait(progress.APP_KUAISHOU, self.task_title, "等待页面更新", self.profile.delay(seconds))

    def key(self, code: str) -> None:
        time.sleep(self.profile.pre_tap(quick=True))
        self.sh(f"input keyevent {code}")
        self.pause(0.5)

    def dump_xml(self) -> Optional[str]:
        """只使用本次生成的层级。动画导致取不到层级时尽快交给 OCR。"""
        command = (
            'path=$(mktemp /data/local/tmp/coinflow-ui.XXXXXX) || exit 1; '
            """trap 'rm -f "$path"' EXIT; """
            'timeout 5s uiautomator dump --compressed "$path" >/dev/null '
            '&& test -s "$path" && cat "$path"'
        )
        try:
            body = self.sh(command, timeout=8).lstrip()
        except (DeviceInterrupted, subprocess.TimeoutExpired):
            return None
        return body if body.startswith("<?xml") and "</hierarchy>" in body else None

    def screenshot(self) -> bytes:
        for _ in range(3):
            p = self._run(("exec-out", "screencap", "-p"), timeout=90, binary=True)
            if p.returncode == 0 and len(p.stdout) >= 24 and p.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
                width = int.from_bytes(p.stdout[16:20], "big")
                height = int.from_bytes(p.stdout[20:24], "big")
                if width > 0 and height > 0:
                    self.width, self.height = width, height
                    return p.stdout
            self.pause(0.8)
        raise DeviceInterrupted("screencap 失败")

    def foreground(self) -> str:
        return focused_component(self.sh("dumpsys window"))

    def start_app(self) -> None:
        self.sh(f"am start -n {MAIN_ACTIVITY}")
        self.pause(3.0)


class SearchAdb(Adb):
    RECONNECT_INTERVAL = 5
    RECONNECT_LIMIT = 60
    FOREGROUND = ("shell", "dumpsys window")
    SCREENSHOT = ("exec-out", "screencap", "-p")
    SAFE_COMMANDS = {FOREGROUND, SCREENSHOT, ("get-state",), ("shell", screen_power.WAKE), *screen_power.READS}

    def ensure(self) -> None:
        if not self.serial:
            result = super()._run(("get-serialno",), timeout=10)
            serial = result.stdout.strip()
            if result.returncode != 0 or not serial or serial == "unknown":
                raise DeviceInterrupted("未确认搜索任务应连接的设备，请核对控制台选中的设备")
            self.serial = serial
        super().ensure()

    def _run(self, args: Sequence[str], timeout: float = 60, *, binary: bool = False) -> subprocess.CompletedProcess:
        if self.recovery_expired:
            raise AdbRecoveryExpired(f"ADB 连续 60 秒未恢复，已停止{self.task_title or '任务'}")
        command = tuple(args)
        safe = command in self.SAFE_COMMANDS
        gesture = len(command) == 2 and command[0] == "shell" and command[1].startswith("input ")
        if not (safe or gesture):
            return super()._run(args, timeout=timeout, binary=binary)
        timeout = min(timeout, 12 if command == self.SCREENSHOT else 10)
        try:
            return self._checked(command, timeout, binary)
        except (AdbTransportError, subprocess.TimeoutExpired) as error:
            with progress.pause_countdown():
                retry = command if safe else self.FOREGROUND
                result = self._reconnect(retry, timeout, binary if safe else False, error)
            if not safe:
                raise SearchActionUnconfirmed("ADB 中断时手机操作结果待核实，重新识别当前页面") from error
            return result

    def _checked(self, args: tuple[str, ...], timeout: float, binary: bool) -> subprocess.CompletedProcess:
        result = super()._run(args, timeout=timeout, binary=binary)
        detail = result.stderr.decode("utf-8", "replace") if binary else result.stderr or result.stdout
        if result.returncode != 0 and is_adb_transport_failure(detail):
            raise AdbTransportError(detail.strip())
        if args == ("get-state",) and result.returncode == 0 and result.stdout.strip() != "device":
            raise AdbTransportError("ADB 未确认设备在线")
        if args == self.FOREGROUND and result.returncode == 0 and not result.stdout.strip():
            raise AdbTransportError("ADB 未返回前台应用")
        if args == self.SCREENSHOT and result.returncode == 0 and not (
            result.stdout.startswith(b"\x89PNG\r\n\x1a\n") and result.stdout.endswith(b"IEND\xaeB`\x82")
        ):
            raise AdbTransportError("未收到完整截图")
        return result

    def _probe(self, deadline: float, *args: str) -> subprocess.CompletedProcess | None:
        timeout = min(2.0, deadline - time.monotonic())
        if timeout > 0:
            try:
                return super()._run(args, timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
        return None

    def _reconnect(self, args: tuple[str, ...], timeout: float, binary: bool,
                   failure: AdbTransportError | subprocess.TimeoutExpired) -> subprocess.CompletedProcess:
        started = time.monotonic()
        deadline = started + self.RECONNECT_LIMIT
        next_attempt = started + self.RECONNECT_INTERVAL
        attempt = 0
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                delay = max(0.0, min(next_attempt - time.monotonic(), remaining))
                progress.emit(progress.APP_KUAISHOU, self.task_title, "ADB 连接中断，重新连接当前设备",
                              kind="adb.recovery.wait", level="warn", wait=delay, remaining=math.ceil(remaining))
                time.sleep(delay)
                if time.monotonic() >= deadline:
                    break
                attempt += 1
                next_attempt = time.monotonic() + self.RECONNECT_INTERVAL
                state = self._probe(deadline, "get-state")
                online = state is not None and state.returncode == 0 and state.stdout.strip() == "device"
                if self.serial and ":" in self.serial and (not online or attempt == 2):
                    if online or (state is not None and "offline" in (state.stderr + state.stdout).lower()):
                        self._probe(deadline, "disconnect", self.serial)
                    self._probe(deadline, "connect", self.serial)
                if (remaining := deadline - time.monotonic()) <= 0:
                    break
                try:
                    result = self._checked(args, min(timeout, remaining), binary)
                except (AdbTransportError, subprocess.TimeoutExpired) as error:
                    failure = error
                    continue
                if result.returncode == 0 or online:
                    report_progress("adb.recovery.ok", "ADB 已恢复，重新核对当前页面", task=self.task_title)
                    return result
            self.recovery_expired = True
            raise AdbRecoveryExpired(f"ADB 连续 60 秒未恢复，已停止{self.task_title or '任务'}") from failure
        finally:
            self.recovery_seconds += time.monotonic() - started


# ------------------------------------------------------------------ OCR



@dataclass
class Line:
    text: str
    x: float
    y: float
    w: float
    h: float

    @property
    def bounds(self) -> Bounds:
        return (self.x, self.y, self.x + self.w, self.y + self.h)

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def right(self) -> float:
        return self.x + self.w

    def __str__(self) -> str:
        return f"{self.text}（{progress.pixel_position(self.x, self.y)}）"


def _search_badge_texts(lines: Sequence[Line]) -> Iterator[str]:
    for line in lines:
        if line.cx < 570 and 75 <= line.cy <= 285:
            yield re.sub(r"\s+", "", line.text)


def _search_ad_badge(lines: Sequence[Line]) -> tuple[int | None, int] | None:
    readings = set()
    for text in _search_badge_texts(lines):
        if match := SEARCH_AD_RECEIPT_RE.search(text):
            readings.add((None, int(re.sub(r"[,，]", "", match[1]))))
        elif match := SEARCH_AD_TIMER_RE.search(text):
            readings.add((int(re.sub(r"[Il|]", "1", match[1])),
                          int(re.sub(r"[,，]", "", match[2]))))
    return readings.pop() if len(readings) == 1 else None


def _search_ad_content(lines: Sequence[Line]) -> frozenset[str]:
    """Use text in the advertisement itself, away from the timer and exit controls."""
    return frozenset(
        text[index:index + 2]
        for line in lines
        if 300 <= line.cy <= 2020 and not re.search(r"领取奖励|坚持退出|再看|金币", line.text)
        if len(text := re.sub(r"[^\u4e00-\u9fff]", "", line.text)) >= 5
        for index in range(len(text) - 1)
    )


def _search_bright_badge(png: bytes) -> list[Line]:
    """Isolate the white reward text from a high-contrast ad behind the badge."""
    from io import BytesIO

    from PIL import Image

    left, top, right, bottom = 115, 128, 473, 183
    try:
        with Image.open(BytesIO(png)) as image:
            sx, sy = image.width / SCREEN_W, image.height / SCREEN_H
            icon = image.convert("RGB").getpixel((round(67 * sx), round(145 * sy)))
            if icon[0] < 195 or icon[0] - icon[1] < 70:
                return []
            text = image.crop((round(left * sx), round(top * sy), round(right * sx), round(bottom * sy))).convert("RGB")
    except (OSError, ValueError):
        return []
    mask = Image.new("L", text.size)
    mask.putdata([0 if min(pixel) >= 180 and max(pixel) - min(pixel) <= 25 else 255
                  for pixel in text.get_flattened_data()])
    enlarged = mask.resize((mask.width * 2, mask.height * 2))
    stream = BytesIO()
    enlarged.save(stream, format="PNG")
    cropped = shared_ocr.Screen(stream.getvalue(), enlarged.width, enlarged.height, [])
    return [Line(line.text, left + line.min_x * (right - left), top + line.min_y * (bottom - top),
                 line.w * (right - left), line.h * (bottom - top))
            for line in shared_ocr.read_crop(cropped, (0, 0, enlarged.width, enlarged.height))]


@dataclass(frozen=True)
class SearchAdReceipt:
    amount: int
    content: frozenset[str]


@dataclass
class SearchOfferProgress:
    maximum: int | None = None
    low_receipts: int = 0


def _search_ad_changed(before: frozenset[str], after: frozenset[str]) -> bool:
    smallest = min(len(before), len(after))
    return smallest >= 12 and len(before & after) < smallest * .20


def _search_buttons(lines: Sequence[Line]) -> list[Line]:
    return sorted((line for line in lines if line.text.strip() == "去搜索"
                   and line.cx >= 780 and 290 < line.cy < 2250), key=lambda line: line.cy)


def _search_keywords(lines: Sequence[Line]) -> list[tuple[str, Line]]:
    rows = []
    for button in _search_buttons(lines):
        titles = {re.sub(r"[^\w\u4e00-\u9fff]", "", line.text) for line in lines
                  if 185 <= line.x <= 610 and 13 <= button.cy - line.cy <= 86
                  and not re.search(r"金币|最高|已完成|[+＋]|^[\d\s]+$", line.text)}
        titles = {title for title in titles if len(title) >= 2 and not title.isdecimal()}
        if len(titles) == 1:
            rows.append((titles.pop(), button))
    return [(title, button) for title, button in rows if sum(word == title for word, _ in rows) == 1]


def _search_list_end(lines: Sequence[Line]) -> bool:
    return any(re.fullmatch(r"(?:暂无更多|没有更多|已全部完成|已经到底|已到底)(?:热词|内容|了)?[。！!]?$",
                            line.text.strip()) for line in lines if line.cy > 750)


def _search_page(lines: Sequence[Line]) -> bool:
    if _search_ad_badge(lines) is not None or any(
        (line.text.strip() in {"仍要退出", "继续观看", "领取奖励"}
         or SEARCH_REPLAY_RE.search(re.sub(r"\s+", "", line.text)))
        and 730 <= line.cy <= 1750
        for line in lines
    ):
        return False
    if any("推荐热词" in re.sub(r"\s+", "", line.text) and line.cx < 450 for line in lines):
        return True
    header = any(line.text.strip() == "搜索" and line.cy < 235 and line.cx > 780 for line in lines)
    banner = any(re.fullmatch(r"选(?:词)?搜索(?:赚|贝兼)金?[币市]", re.sub(r"\s+", "", line.text))
                 and line.cx < 680 and 190 <= line.cy <= 460 for line in lines)
    progress_seen = any(re.search(r"今日任务|完成进度|已完成\d+[/／]\d+", re.sub(r"\s+", "", line.text))
                        and line.cy < 950 for line in lines)
    return (header or banner) and (progress_seen or bool(_search_buttons(lines)) or _search_list_end(lines))


def _floating_chest_badges(lines: Sequence[Line]) -> list[Line]:
    return [line for line in lines if line.cx >= 820 and line.cy >= 450
            and CHEST_BADGE_RE.fullmatch(re.sub(r"\s+", "", line.text))]


def _search_entry_covered(lines: Sequence[Line], bounds: Bounds) -> bool:
    left, top, right, bottom = bounds
    return any(right >= max(770, badge.x - 35) and left <= min(SCREEN_W, badge.right + 35)
               and bottom >= badge.y - 185 and top <= badge.bounds[3] + 24
               for badge in _floating_chest_badges(lines))


def _search_offer_heading(panel: Sequence[Line]) -> bool:
    return any(250 <= ln.cx <= 830 and 730 <= ln.cy <= 1670
               and SEARCH_REPLAY_RE.search(re.sub(r"\s+", "", ln.text)) for ln in panel)


def _search_offer(lines: Sequence[Line]) -> tuple[int | None, Line] | None:
    if not _search_offer_heading(lines):
        return None
    panel = [ln for ln in lines if 250 <= ln.cx <= 830 and 730 <= ln.cy <= 1670]
    amounts = {int(re.sub(r"[,，]", "", match[1])) for ln in panel
               if (match := re.search(rf"最高(?:可)?领(?:取)?{SEARCH_COIN_AMOUNT}金[币市]",
                                      re.sub(r"\s+", "", ln.text)))}
    buttons = [ln for ln in panel if ln.text.strip() == "领取奖励"]
    if len(buttons) == 1 and len(amounts) <= 1:
        return next(iter(amounts), None), buttons[0]
    return None


def _search_experience_bonus(lines: Sequence[Line]) -> bool:
    panel = [safety.normalize(line.text) for line in lines if 250 <= line.cx <= 830 and 870 <= line.cy <= 1480]
    amounts = {int(match[1]) for text in panel
               if (match := re.fullmatch(r"本次(?:还有|有)额外(\d{1,7})金[币市]", text))}
    return len(amounts) == 1 and "领取额外金币" in panel and (any(
        text.startswith("下载并体验") for text in panel
    ) or (min(amounts) < 100 and any(text.startswith("点击并体验") for text in panel)))


def _search_cross_bounds(png: bytes, region: tuple[int, int, int, int], *, bright: bool = False) -> Bounds | None:
    """Verify both strokes of a close icon inside the known region."""
    from io import BytesIO

    from PIL import Image

    left, top, right, bottom = region
    try:
        with Image.open(BytesIO(png)) as image:
            if image.width >= image.height:
                return None
            sx, sy = image.width / SCREEN_W, image.height / SCREEN_H
            region = (round(left * sx), round(top * sy), round(right * sx), round(bottom * sy))
            patch = image.crop(region).convert("RGB").resize((right - left, bottom - top))
    except (OSError, ValueError):
        return None
    points = [(index % patch.width, index // patch.width)
              for index, color in enumerate(patch.get_flattened_data())
              if max(color) - min(color) <= 30 and (min(color) >= 195 if bright else 65 <= max(color) <= 180)]
    if not points:
        return None
    x1, x2 = min(x for x, _ in points), max(x for x, _ in points)
    y1, y2 = min(y for _, y in points), max(y for _, y in points)
    width, height = x2 - x1, y2 - y1
    limit = 43 if bright else 37
    if not (13 <= width <= limit and 13 <= height <= limit and abs(width - height) <= 7):
        return None
    falling = rising = on_cross = 0
    for x, y in points:
        dx, dy = (x - x1) / width, (y - y1) / height
        first = abs(dx - dy) <= .20
        second = abs(dx + dy - 1) <= .20
        falling += first
        rising += second
        on_cross += first or second
    if min(falling, rising) < .30 * len(points) or on_cross < .88 * len(points):
        return None
    return left + x1, top + y1, left + x2 + 1, top + y2 + 1


def _search_bonus_close_bounds(png: bytes) -> Bounds | None:
    return _search_cross_bounds(png, (826, 830, 884, 895))


def _search_live_coupon(lines: Sequence[Line]) -> bool:
    panel = [safety.normalize(line.text) for line in lines if 300 <= line.cx <= 780 and 630 <= line.cy <= 1590]
    return any("主播新人券" in text for text in panel) and any("领取后自动关注" in text for text in panel)


def _search_live_close(lines: Sequence[Line], screenshot: Callable[[], bytes] | None = None) -> Line | None:
    if _search_live_coupon(lines):
        return None
    live_channel = any(line.cx >= 825 and 185 <= line.cy <= 295 and any(
        marker in safety.normalize(line.text) for marker in ("更多直播", "卖货频道")
    ) for line in lines)
    audience = [line for line in lines if line.x >= 760 and 90 <= line.cy <= 175
                and line.right >= 990 and (re.fullmatch(r"\d.*观看.*[×xX]", text := safety.normalize(line.text))
                or (live_channel and re.fullmatch(r"\d{1,7}[×xX]", text)))]
    if len(audience) == 1:
        line = audience[0]
        width = min(line.h, 42)
        return Line("关闭直播间", line.right - width, line.y, width, line.h)
    if live_channel and screenshot is not None:
        if (bounds := _search_cross_bounds(screenshot(), (986, 93, 1052, 158), bright=True)) is not None:
            left, top, right, bottom = bounds
            return Line("关闭直播间", left, top, right - left, bottom - top)
    return None


def _watch_ad_decline(lines: Sequence[Line]) -> Line | None:
    if not _search_offer_heading(lines):
        return None
    choices = [line for line in lines if 250 <= line.cx <= 830 and 1080 <= line.cy <= 1810
               and line.text.strip() in {"坚持退出", "仍要退出", "放弃奖励", "暂不领取", "直接退出"}]
    return choices[0] if len(choices) == 1 else None


def _watch_ad_live(foreground: str, lines: Sequence[Line]) -> bool:
    return "live" in foreground.lower() or (
        "PhotoDetailActivity" in foreground and any(
            line.cx >= 780 and 120 <= line.cy <= 360 and "更多直播" in safety.normalize(line.text)
            for line in lines
        )
    )


def _watch_ad_claim(lines: Sequence[Line]) -> Line | None:
    panel = [line for line in lines if 250 <= line.cx <= 830 and 500 <= line.cy <= 1750]
    if not any(re.fullmatch(r"任务完成奖励|金币已到账|奖励已发放|恭喜获得\s*[\d,，]+\s*金币",
                            line.text.strip()) for line in panel if line.cy < 1280):
        return None
    choices = [line for line in panel if line.cy >= 1050 and line.text.strip() in {
        "开心收下", "收下金币", "直接领取", "立即领取", "继续赚钱", "返回任务",
    }]
    return choices[0] if len(choices) == 1 else None


class Ocr:
    def read(self, png: bytes, *, task: str | None = None) -> List[Line]:
        import tempfile

        width = int.from_bytes(png[16:20], "big")
        height = int.from_bytes(png[20:24], "big")
        handle, tmp = tempfile.mkstemp(suffix=".png")
        try:
            with os.fdopen(handle, "wb") as fh:
                fh.write(png)
            timeout = 90
            with progress.countdown(progress.APP_KUAISHOU, task, "等待页面文字识别", timeout):
                output = shared_ocr.helper_output(["tsv", tmp], timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise OcrFailure("页面文字识别超时") from error
        except (AdbError, OSError) as error:
            raise OcrFailure(str(error)[:160]) from error
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        out: List[Line] = []
        for raw in output.decode("utf-8", "replace").splitlines():
            parts = raw.split("\t")
            if len(parts) != 5:
                continue
            try:
                x, y, w, h = (int(float(v)) for v in parts[:4])
            except (ValueError, OverflowError):
                continue
            text = parts[4].strip()
            if text and 0 <= x < x + w <= width and 0 <= y < y + h <= height:
                out.append(Line(text, x, y, w, h))
        try:
            from droidfleet import log as run_log

            run_log.event("ocr", mode="tsv", lines=len(out), bytes=len(png))
        except Exception:
            pass
        return out


@dataclass
class Node:
    cls: str
    text: str
    desc: str
    clickable: bool
    bounds: Bounds

    @property
    def cx(self) -> float:
        return (self.bounds[0] + self.bounds[2]) / 2

    @property
    def cy(self) -> float:
        return (self.bounds[1] + self.bounds[3]) / 2

    @property
    def width(self) -> float:
        return self.bounds[2] - self.bounds[0]

    @property
    def height(self) -> float:
        return self.bounds[3] - self.bounds[1]

    @property
    def label(self) -> str:
        return (self.text or self.desc).strip()


_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def parse_nodes(xml: str) -> List[Node]:
    import xml.etree.ElementTree as ET
    nodes: List[Node] = []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return nodes
    for el in root.iter():
        m = _BOUNDS_RE.match(el.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        nodes.append(Node(el.get("class", ""), el.get("text", ""), el.get("content-desc", ""),
                          el.get("clickable") == "true", (x1, y1, x2, y2)))
    return nodes


# ------------------------------------------------------------------ 模型

@dataclass
class TaskRow:
    title: str
    action: str
    bounds: Bounds
    sub: str = ""
    y: float = 0


@dataclass
class State:
    center: bool
    sidebar: bool
    tab: Optional[Bounds] = None
    source: str = "xml"


@dataclass
class Result:
    title: str
    status: str
    reason: str
    seconds: float = 0.0


# ------------------------------------------------------------------ 主体

class KuaishouRewards:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.rules = load_rules("kuaishou")
        self.profile = HumanProfile.new(rules=self.rules)
        self.adb = (SearchAdb if args.open_task in {SEARCH_TASK, WATCH_AD_TASK} else Adb)(args.serial, self.profile)
        self.adb.task_title = args.open_task
        self.ocr = Ocr()
        self.results: List[Result] = []
        self.started = time.time()
        self.deadline = (float("inf") if args.open_task == SEARCH_TASK and args.minutes == 0
                         else self.started + args.minutes * 60)
        task_exceptions = OPEN_TASK_LOCAL_EXCEPTIONS.get(args.open_task, set())
        self.deny = [re.compile(p) for p in DENY_PATTERNS if p not in task_exceptions]
        if args.deny:
            self.deny.extend(re.compile(p) for p in args.deny.split(",") if p)
        self.allow_override = re.compile(args.allow) if args.allow else None
        self.only = re.compile(args.only) if args.only else None
        self.coin_start: Optional[int] = None
        self._last_rows: List[TaskRow] = []

    # --- 基础设施
    def log(self, msg: str, *, level: str = "info") -> None:
        report_progress("task.detail", msg, task=self.adb.task_title,
                        level=level, visible=self.args.verbose)

    def lines(self, *, focus_list: bool = False, focus_search: bool = False,
              focus_navigation: bool = False, focus_search_entry: bool = False) -> List[Line]:
        png = self.adb.screenshot()
        try:
            lines = self.ocr.read(png, task=self.adb.task_title)
        except (OcrFailure, subprocess.TimeoutExpired):
            if self.adb.foreground().startswith(PKG + "/"):
                decision = diagnose_screen("快手极速版", "OCR 无法读取当前页面", png)
                if decision is not None and decision.action == "wait":
                    time.sleep(self.profile.poll_delay())
                    if self.adb.foreground().startswith(PKG + "/"):
                        png = self.adb.screenshot()
                        lines = self.ocr.read(png, task=self.adb.task_title)
                    else:
                        raise DeviceInterrupted("快手不在前台")
                else:
                    raise UnresolvedScreen("OCR 无法读取当前页面")
            else:
                raise DeviceInterrupted("快手不在前台")
        logical = self._logical_lines(lines)
        if focus_search:
            return self._focus_search_page(png, logical, confirm_entry=focus_search_entry)
        if (focus_navigation or focus_list) and not self._is_center(logical):
            header = self._ocr_region(png, (20, 60, 1000, 208))
            if self._is_center([*logical, *header]):
                logical.extend(header)
                run_log.event("task.center.ocr", source="header_crop")
            elif focus_navigation and self._rewards_tab(logical) is None:
                logical.extend(self._ocr_region(png, (590, 2090, 925, 2280)))
        if not focus_list or not self._is_task_list(logical):
            return logical
        frame = shared_ocr.Screen(png, self.adb.width, self.adb.height, [
            shared_ocr.Line(line.text, line.cx / SCREEN_W, line.cy / SCREEN_H,
                            line.w / SCREEN_W, line.h / SCREEN_H) for line in logical
        ])
        focused = tasklist.focused_ocr(frame)
        if focused is None:
            return logical
        # 中心页标题和固定余额优先使用原截图，分区结果只替换任务列表正文。
        result = [Line(line.text, line.min_x * SCREEN_W, line.min_y * SCREEN_H,
                       line.w * SCREEN_W, line.h * SCREEN_H) for line in focused.lines]
        if self.args.open_task == SEARCH_TASK:
            result.extend(_floating_chest_badges(logical))
        return result

    def _ocr_region(self, png: bytes, bounds: Bounds) -> list[Line]:
        width, height = self.adb.width, self.adb.height
        left, top, right, bottom = bounds
        cropped = shared_ocr.read_crop(shared_ocr.Screen(png, width, height, []), (
            round(left * width / SCREEN_W), round(top * height / SCREEN_H),
            round(right * width / SCREEN_W), round(bottom * height / SCREEN_H),
        ))
        return [Line(line.text, line.min_x * SCREEN_W, line.min_y * SCREEN_H,
                     line.w * SCREEN_W, line.h * SCREEN_H) for line in cropped]

    def _focus_search_page(self, png: bytes, lines: list[Line], *, confirm_entry: bool = False) -> list[Line]:
        if confirm_entry and self._is_center(lines):
            return lines
        if (confirm_entry and not _search_page(lines) and _search_ad_badge(lines) is None
                and not _search_offer_heading(lines)):
            recovered = lines.copy()
            for region in ((28, 75, 1050, 860), (25, 760, 530, 1050)):
                additions = self._ocr_region(png, region)
                recovered.extend(line for line in additions if not any(
                    line.text == known.text and abs(line.cy - known.cy) <= 28
                    and abs(line.cx - known.cx) <= 55 for known in recovered))
                if self._is_center(recovered):
                    return recovered
                if _search_page(recovered):
                    lines = recovered
                    run_log.event("task.search.page.ocr", task=SEARCH_TASK, source="header_crop")
                    break
        if _search_page(lines):
            matched = {button.bounds for _, button in _search_keywords(lines)}
            for button in _search_buttons(lines):
                if button.bounds in matched:
                    continue
                # 热词卡上半行是标题，下半行是金币。只补读当前按钮左侧的标题。
                row_y = round(button.cy)
                title = self._ocr_region(png, (230, max(190, row_y - 65), 480, row_y + 7))
                if not title:
                    title = self._ocr_region(png, (213, max(190, row_y - 60), 590, row_y + 48))
                if title:
                    lines = [line for line in lines if not (185 <= line.x <= 610
                             and 13 <= button.cy - line.cy <= 86)] + title
            return lines
        if not _search_experience_bonus(lines) and any(
            line.text.strip() == "领取额外金币" and 250 <= line.cx <= 830 and 1100 <= line.cy <= 1480
            for line in lines
        ):
            panel = self._ocr_region(png, (202, 940, 903, 1445))
            if _search_experience_bonus(panel):
                return [line for line in lines if not (202 <= line.cx <= 903 and 940 <= line.cy <= 1445)] + panel
        if _search_ad_badge(lines) is None and _search_offer(lines) is None:
            for region in ((50, 75, 615, 270), (118, 114, 555, 209)):
                badge = self._ocr_region(png, region)
                if _search_ad_badge(badge) is not None:
                    return [line for line in lines if not (line.cx < 570 and 75 <= line.cy <= 285)] + badge
            badge = _search_bright_badge(png)
            if _search_ad_badge(badge) is not None:
                return [line for line in lines if not (line.cx < 570 and 75 <= line.cy <= 285)] + badge
        return lines

    def _logical_lines(self, lines: Sequence[Line]) -> list[Line]:
        sx, sy = SCREEN_W / self.adb.width, SCREEN_H / self.adb.height
        return [Line(ln.text, ln.x * sx, ln.y * sy, ln.w * sx, ln.h * sy) for ln in lines]

    def recover(self, stage: str, *, allow_dismiss: bool = True) -> Tuple[str, List[Line]] | None:
        def read() -> tuple[bytes, str, List[Line]]:
            foreground = self.adb.foreground()
            if not foreground.startswith(PKG + "/"):
                raise DeviceInterrupted("快手不在前台")
            png = self.adb.screenshot()
            return png, foreground, self._logical_lines(self.ocr.read(png, task=self.adb.task_title))

        try:
            initial = read()

            def locate(decision: RecoveryDecision,
                       page: tuple[bytes, str, List[Line]]) -> tuple[Bounds, str] | None:
                _, foreground, lines = page
                if (not allow_dismiss or foreground != initial[1] or time.time() >= self.deadline
                        or risky_dismissal([ln.text for ln in lines])):
                    return None
                hits = [ln for ln in lines
                        if matches_dismissal(decision, ln.text, ln.cx / SCREEN_W, ln.cy / SCREEN_H)
                        and safety.check(ln.text, self.rules) is None]
                if len(hits) != 1:
                    return None
                line = hits[0]
                if line.text not in ("×", "X", "x", "✕"):
                    return line.bounds, line.text
                close_bounds = {
                    n.bounds for n in self.nodes() or []
                    if n.clickable and self._sane(n) and n.desc in self.OVERLAY_CLOSE_DESCS
                    and n.bounds[0] <= line.cx < n.bounds[2] and n.bounds[1] <= line.cy < n.bounds[3]
                    and matches_dismissal(decision, "×", n.cx / SCREEN_W, n.cy / SCREEN_H)
                }
                if len(close_bounds) == 1:
                    return close_bounds.pop(), line.text
                return None

            fresh = recover_screen(
                "快手极速版", stage, initial, screenshot=lambda page: page[0], read=read,
                locate=locate, dismiss=lambda target, _: self.adb.tap(*target),
                wait_seconds=self.profile.poll_delay(),
            )
        except (FlowError, OSError, subprocess.TimeoutExpired) as error:
            run_log.event("ai.recovery.unavailable", level="warn", stage=stage, reason=str(error))
            return None
        if fresh is None:
            return None
        return fresh[1], fresh[2]

    def read_current(self, *, focus_search: bool = False, focus_search_entry: bool = False) -> Tuple[str, List[Line]]:
        def read() -> Tuple[str, List[Line]]:
            foreground = self.adb.foreground()
            if not foreground.startswith(PKG + "/"):
                raise DeviceInterrupted("快手不在前台")
            return foreground, (self.lines(focus_search=True, focus_search_entry=focus_search_entry)
                                if focus_search else self.lines())

        return read_after_interruption(
            self.profile, read, (DeviceInterrupted, subprocess.TimeoutExpired),
            deadline=time.monotonic() + max(0.0, self.deadline - time.time()),
        )

    @staticmethod
    def find(lines: Sequence[Line], pattern: str, y_range: Optional[Tuple[int, int]] = None,
             below: Optional[int] = None) -> Optional[Line]:
        pat = re.compile(pattern)
        for ln in lines:
            if y_range and not (y_range[0] <= ln.y <= y_range[1]):
                continue
            if below is not None and ln.y <= below:
                continue
            if pat.search(ln.text):
                return ln
        return None

    def tap_line(self, ln: Line, why: str = "") -> None:
        self.tap_target(ln.bounds, ln.text, why=why)

    def tap_target(self, bounds: Bounds, text: str, *, why: str = "", allow_nav: bool = False,
                   row: TaskRow | None = None, layout_only: bool = False,
                   locate_line: Callable[[Sequence[Line]], Line | None] | None = None,
                   focus_search: bool = False) -> None:
        if any(word in text for word in NEVER_TAP):
            raise FlowError(f"拒绝点击禁止文案「{text}」{why}")
        reason = safety.check(text, self.rules)
        if reason is not None:
            run_log.event("safety.block", level="warn", text=text, reason=reason, why=why)
            raise FlowError(f"安全规则拦截「{text}」：{reason}")
        initial_recovery = self.adb.recovery_seconds
        origin = self.adb.foreground()
        if not origin.startswith(PKG + "/"):
            raise DeviceInterrupted("快手已离开前台")

        def locate() -> Bounds | None:
            foreground = self.adb.foreground()
            if not foreground.startswith(PKG + "/"):
                raise DeviceInterrupted("快手已离开前台")
            if foreground != origin:
                if self.adb.recovery_seconds != initial_recovery:
                    raise SearchActionUnconfirmed("ADB 恢复后页面已切换，重新核对操作结果")
                raise ScreenNotRecognized("快手页面已切换")
            if row is not None:
                current = self._locate(row.title, attempts=1)
                if current is None or current.action != text or self.deny_reason(current):
                    return None
                return current.bounds
            if locate_line is not None:
                line = locate_line(self.lines(focus_search=True) if focus_search else self.lines())
                return line.bounds if line is not None else None
            normalized = text.strip(" ›>|")
            rewards_nav = allow_nav and normalized == "去赚钱"
            tolerance = self.profile.rules.num("human.touch.stable_tolerance_px")
            left, top, right, bottom = bounds
            lines = [] if layout_only else self.lines(focus_navigation=rewards_nav)
            candidates = [
                ln.bounds for ln in lines
                if (ln.text.strip(" ›>|") == normalized
                    or (rewards_nav and self._rewards_tab((ln,)) is not None))
                and left - tolerance <= ln.cx <= right + tolerance
                and top - tolerance <= ln.cy <= bottom + tolerance
            ]
            if len(candidates) == 1 and self.profile.same_bounds(bounds, candidates[0]):
                return candidates[0]
            nodes = {
                node.bounds for node in self.nodes() or [] if node.clickable and self._sane(node)
                and normalized in (node.text.strip(" ›>|"), node.desc.strip(" ›>|"))
                and left - tolerance <= node.cx <= right + tolerance
                and top - tolerance <= node.cy <= bottom + tolerance
            }
            if len(nodes) == 1:
                return nodes.pop()
            return candidates[0] if len(candidates) == 1 else None

        time.sleep(self.profile.pre_tap())
        same_bounds = self.profile.same_bounds
        if locate_line is not None or (row is not None and self.args.open_task):
            # 身份仍须重复确认，允许同一文字框有几个像素的 OCR 抖动。
            def same_bounds(before: Bounds, after: Bounds) -> bool:
                return all(abs(previous - current) <= 8 for previous, current in zip(before, after))
        checked_recovery = initial_recovery
        while True:
            deadline = time.monotonic() + max(0.0, self.deadline - time.time() + self.adb.recovery_seconds)
            fresh = confirm_stable(self.profile, bounds, locate, lambda item: item, deadline=deadline,
                                   matches=same_bounds)
            if fresh is not None:
                self.adb.tap(fresh, text, allow_nav=allow_nav)
                return
            if self.adb.recovery_seconds == checked_recovery:
                run_log.event("tap.unstable", text=text)
                raise ScreenNotRecognized(f"「{text}」位置未稳定")
            checked_recovery = self.adb.recovery_seconds
            current = locate()
            if current is None:
                raise SearchActionUnconfirmed(f"ADB 恢复后未看到原「{text}」按钮，重新核对页面")
            bounds = current

    # --- 页面判定
    def fg_now(self) -> str:
        try:
            return self.adb.foreground()
        except (RuntimeError, subprocess.SubprocessError):
            return ""

    @staticmethod
    def _rewards_tab(lines: Sequence[Line]) -> Optional[Line]:
        hits = [line for line in lines if line.text.strip(" ›>|") in REWARDS_TAB_TEXTS
                and line.y > 2100 and 600 <= line.cx <= 900]
        return hits[0] if len(hits) == 1 else None

    @staticmethod
    def _header_text(text: str) -> str:
        # 快手原生任务页的返回箭头可能跟标题或金币余额被 OCR 粘成一行。
        return text.strip().lstrip(CENTER_BACK_MARKS + " ")

    @staticmethod
    def _sticky_balance(lines: Sequence[Line]) -> tuple[Optional[int], Optional[str]]:
        header = [KuaishouRewards._header_text(line.text) for line in lines if 50 <= line.y < 200]
        coins = next((match[1] for text in header if (match := COIN_HEADER_RE.match(text))), None)
        cash = next((match[1] for text in header if (match := CASH_HEADER_RE.search(text))), None)
        return (int(coins.replace(",", "").replace("，", "")) if coins else None,
                cash.replace("．", ".").replace("·", ".") if cash else None)

    def _is_center(self, lines: Sequence[Line]) -> bool:
        if any(re.sub(r"\s+", "", self._header_text(ln.text)) == CENTER_TITLE
               for ln in lines if ln.y < 330):
            return True
        # 原生任务中心下滑后显示带返回键的紧凑余额栏，底部没有「去赚钱」。
        coins, cash = self._sticky_balance(lines)
        if coins is None or cash is None:
            return False
        return self._rewards_tab(lines) is not None or any(
            50 <= ln.y < 200 and ln.cx < 440 and ln.text.lstrip().startswith(tuple(CENTER_BACK_MARKS))
            and COIN_HEADER_RE.match(self._header_text(ln.text)) for ln in lines
        )

    def _is_task_list(self, lines: Sequence[Line]) -> bool:
        return self._is_center(lines) and not any(
            260 <= ln.cx <= 820 and 470 <= ln.cy <= 1680
            and any(label in ln.text for label in self.REWARD_MODAL_TITLES) for ln in lines
        )

    def state(self) -> State:
        """优先用当前截图确认任务中心，必要时再读取界面层级。"""
        lines = self.lines(focus_navigation=True)
        center = self._is_center(lines)
        sidebar = not center and any(ln.text in ("常用功能", "工具服务", "我的钱包") and ln.x < 560
                                    and ln.y > 600 for ln in lines)
        tab_line = self._rewards_tab(lines)
        tab = tab_line.bounds if tab_line else None
        if not center and not sidebar and tab is None:
            tab_node = next((n for n in self.nodes() or [] if self._sane(n) and n.clickable
                             and (n.desc or n.text) == "去赚钱" and n.cy > 2100), None)
            tab = tab_node.bounds if tab_node else None
        self._last_rows = self.rows_from(lines)
        return State(center=center, sidebar=sidebar, tab=tab, source="ocr")

    def sidebar_open(self) -> bool:
        return self.state().sidebar

    @staticmethod
    def is_action(text: str) -> bool:
        t = text.strip(" ›>|")
        return t in ACTION_LABELS

    def ensure_center(self, tries: int = 8) -> bool:
        self._last_rows = []
        recovered = False
        nav_attempts = 0
        for _ in range(tries):
            fg = self.adb.foreground()
            if fg.partition("/")[0] != PKG:
                report_progress("app.open", "正在打开快手极速版", task=self.adb.task_title)
                self.adb.start_app()
                continue
            try:
                st = self.state()
            except FlowError as exc:
                self.log(f"状态探测失败: {exc}")
                self.adb.pause(1.0)
                continue
            if st.sidebar:
                try:
                    self.adb.key("KEYCODE_BACK")
                except SearchActionUnconfirmed:
                    continue
                self.adb.pause(0.8)
                continue
            if st.center:
                return True
            try:
                if self.close_overlay():
                    continue
            except SearchActionUnconfirmed:
                continue
            if st.tab:
                if nav_attempts >= 2:
                    raise UnresolvedScreen("「去赚钱」点击后未确认任务中心，已停止重复点击")
                try:
                    self.tap_target(st.tab, "去赚钱", allow_nav=True)
                except SearchActionUnconfirmed:
                    continue
                nav_attempts += 1
                self.adb.pause(2.2)
            elif any(k in fg for k in ("AwardVideoPlayActivity", "KwaiYodaWebViewActivity",
                                       "AdKwaiRnActivity", "PhotoDetailActivity")) or "live" in fg.lower():
                try:
                    self.adb.key("KEYCODE_BACK")
                except SearchActionUnconfirmed:
                    continue
                self.adb.pause(1.2)
            else:
                if recovered or self.recover("进入任务中心时遇到未识别页面") is None:
                    raise UnresolvedScreen("任务中心页面无法确认")
                recovered = True
        if self.state().center:
            return True
        if not recovered:
            fresh = self.recover("导航重试后仍无法进入任务中心")
            if fresh is not None and self.state().center:
                return True
        raise UnresolvedScreen("无法确认任务中心")

    def back_to_center(self, tries: int = 4) -> bool:
        recovered = False
        for _ in range(tries):
            try:
                state = self.state()
                if state.center:
                    return True
            except FlowError:
                state = None
            foreground = self.adb.foreground()
            if not foreground.startswith(PKG + "/"):
                raise DeviceInterrupted("快手不在前台")
            if state is not None and state.tab is not None and not state.sidebar:
                self.tap_target(state.tab, "去赚钱", allow_nav=True)
                self.adb.pause(2.2)
                continue
            if not (any(k in foreground for k in ("AwardVideoPlayActivity", "KwaiYodaWebViewActivity",
                                                   "AdKwaiRnActivity", "PhotoDetailActivity"))
                    or "live" in foreground.lower()):
                if recovered or self.recover("返回任务中心时遇到未识别页面") is None:
                    raise UnresolvedScreen("返回任务中心时页面无法确认")
                recovered = True
                continue
            self.adb.key("KEYCODE_BACK")
            self.adb.pause(1.6)
        self.adb.start_app()
        return self.ensure_center()

    def nodes(self) -> Optional[List[Node]]:
        xml = self.adb.dump_xml()
        if not xml:
            return None
        nodes = parse_nodes(xml)
        for node in nodes:
            x1, y1, x2, y2 = node.bounds
            node.bounds = (x1 / self.adb.width * SCREEN_W, y1 / self.adb.height * SCREEN_H,
                           x2 / self.adb.width * SCREEN_W, y2 / self.adb.height * SCREEN_H)
        return nodes

    @staticmethod
    def _sane(n: Node) -> bool:
        x1, y1, x2, y2 = n.bounds
        return 0 <= x1 < x2 <= SCREEN_W and 0 <= y1 < y2 <= SCREEN_H

    def parse_rows_xml(self, nodes: Sequence[Node], scroll_index: int = 0) -> List[TaskRow]:
        """行容器(宽>=950/高120..250) -> 最上方文本为标题，动作按钮范围为点击点。"""
        sane = [n for n in nodes if self._sane(n)]
        rows: List[TaskRow] = []
        for c in sane:
            if not c.clickable or c.width < 950 or not (110 <= c.height <= 260):
                continue
            if c.bounds[1] < 150 or c.bounds[3] > CONTENT_BOTTOM - 8:
                continue
            inner = [n for n in sane if n is not c
                     and c.bounds[0] <= n.bounds[0] and n.bounds[2] <= c.bounds[2]
                     and c.bounds[1] <= n.bounds[1] and n.bounds[3] <= c.bounds[3]
                     and (n.text or n.desc)]
            titles = [n for n in inner
                      if n.text and len(n.text) >= 4 and n.bounds[0] >= 120
                      and n.text not in ACTION_LABELS
                      and not NUM_RE.match(n.text) and not SUB_RE.search(n.text)]
            titles.sort(key=lambda n: (n.bounds[1], -n.width))
            acts = [n for n in inner if (n.text in ACTION_LABELS or n.desc in ACTION_LABELS)
                    and n.bounds[0] >= 600]
            if not titles or not acts:
                continue
            act = acts[0]
            sub = next((n.desc or n.text for n in inner
                        if re.search(r"最高|单日|完成|\d+/\d+|已", n.desc or n.text)), "")
            rows.append(TaskRow(title=titles[0].text.strip(), action=act.text or act.desc,
                                bounds=act.bounds, sub=sub,
                                y=titles[0].bounds[1]))
        seen, unique = set(), []
        for r in sorted(rows, key=lambda r: r.y):
            if r.title in seen:
                continue
            seen.add(r.title)
            unique.append(r)
        return unique

    def rows_from(self, lines: Sequence[Line], min_y: int = 640) -> List[TaskRow]:
        rows: List[TaskRow] = []
        for act in lines:
            if not self.is_action(act.text):
                continue
            if act.y < min_y or act.y > CONTENT_BOTTOM - 20:
                continue
            band = [ln for ln in lines if act.y - 140 <= ln.y <= act.y + 70 and ln.x < act.x + 40]
            titles = [ln for ln in band
                      if len(ln.text) >= 4 and ln.x >= 120 and ln.w >= 100
                      and not self.is_action(ln.text)
                      and not NUM_RE.match(ln.text) and not SUB_RE.search(ln.text)]
            titles.sort(key=lambda ln: (ln.y, -ln.w))
            if not titles:
                continue
            title = titles[0]
            sub = next((ln.text for ln in band
                        if ln is not title and SUB_RE.search(ln.text) and "金币" in ln.text), "")
            rows.append(TaskRow(title=title.text, action=act.text,
                                bounds=act.bounds,
                                sub=sub, y=title.y))
        seen, unique = set(), []
        for r in sorted(rows, key=lambda r: r.y):
            key = r.title
            if key in seen:
                continue
            seen.add(key)
            unique.append(r)
        return unique

    def scroll_top(self) -> list[Line]:
        report_progress("task.list.reset", "回到「去赚钱」并恢复页面初始位置", task=self.adb.task_title)
        def read() -> list[Line]:
            return self.lines(focus_navigation=True)

        def scroll_up(_lines: list[Line]) -> None:
            try:
                self.adb.swipe(down=False, distance=self.profile.list_distance("search"))
            except SearchActionUnconfirmed:
                pass  # rewind 先重读任务列表，再决定是否还需要滑动。

        top = tasklist.rewind(
            read(), read=read, is_list=self._is_task_list,
            at_top=lambda lines: any(ln.text.startswith("我的金币") and ln.y < 420 for ln in lines),
            position=lambda lines: tasklist.fingerprint(
                (ln.text, ln.cx / SCREEN_W, ln.cy / SCREEN_H) for ln in lines),
            scroll_up=scroll_up,
        )
        if top is None:
            raise UnresolvedScreen("未确认「去赚钱」任务列表顶部")
        return top

    def scroll_down(self) -> None:
        self.adb.swipe(down=True, distance=self.profile.list_distance("search"))

    def scan_all(self, max_scrolls: int = 14) -> List[TaskRow]:
        self.scroll_top()
        self.adb.pause(0.8)
        out: List[TaskRow] = []
        stale = 0
        for _ in range(max_scrolls):
            nodes = self.nodes()
            trusted = bool(nodes) and any(n.text == CENTER_TITLE for n in nodes)
            rows = self.parse_rows_xml(nodes) if trusted else []
            if not rows:
                try:
                    rows = self.rows_from(self.lines())
                except FlowError:
                    rows = []
            new = [r for r in rows if r.title not in {o.title for o in out}]
            out.extend(new)
            stale = 0 if new else stale + 1
            if stale >= 2:
                break
            self.scroll_down()
            self.adb.pause(1.0)
        self.scroll_top()
        self.adb.pause(0.6)
        return out

    def deny_reason(self, row: TaskRow) -> Optional[str]:
        if self.only and not self.only.search(row.title):
            return "--only 未匹配"
        for text in (row.title, row.action, row.sub):
            reason = safety.check(text, self.rules)
            if reason:
                return reason
        if any(word in row.title or word in row.action for word in NEVER_TAP):
            return "禁止文案"
        if self.args.open_task and (row.title != self.args.open_task
                                    or row.action not in OPEN_TASK_ACTIONS[self.args.open_task]):
            return "任务按钮与预期不符"
        hay = f"{row.title}|{row.action}|{row.sub}"
        if self.allow_override and self.allow_override.search(row.title):
            return None
        long_live = re.search(r"(\d+)\s*分钟", row.title)
        if long_live and int(long_live.group(1)) >= 10:
            return f"耗时过长({long_live.group(1)}分钟)"
        for pat in self.deny:
            if pat.search(hay):
                return f"黑名单 /{pat.pattern}/"
        return None

    # --- 领奖弹窗
    REWARD_MODAL_TITLES = ("任务完成奖励", "金币已到账", "恭喜获得", "奖励已发放")
    CONTINUE_TEXTS = ("继续赚钱", "继续看视频", "去赚钱", "再赚一笔", "返回任务")

    OVERLAY_CLOSE_DESCS = ("关闭弹窗", "关闭", "close", "close_view", "cancel")
    EXIT_LABELS = (*OVERLAY_CLOSE_DESCS, "返回", "返回上一页", "返回上一级",
                   "返回上层", "退出", "退出直播间", "navigate up", "go back")

    def close_overlay(self, *, region: Bounds | None = None) -> bool:
        """XML 优先：领奖弹窗的关闭按钮是无文字的 ViewGroup(content-desc=关闭弹窗)。"""
        if region is not None:
            left, top, right, bottom = region
            choices = {n.bounds: n for n in self.nodes() or []
                       if n.clickable and self._sane(n) and left <= n.cx <= right and top <= n.cy <= bottom
                       and (n.desc in self.OVERLAY_CLOSE_DESCS or n.text in CLOSE_TEXTS)}
            if len(choices) != 1:
                return False
            btn = next(iter(choices.values()))
            self.tap_target(btn.bounds, btn.label, layout_only=True)
            return True
        nodes = self.nodes()
        if nodes:
            btn = next((n for n in nodes if self._sane(n) and n.clickable and n.bounds[3] <= CONTENT_BOTTOM
                        and (n.desc in self.OVERLAY_CLOSE_DESCS or n.text in CLOSE_TEXTS)), None)
            if btn:
                self.tap_target(btn.bounds, btn.label)
                self.adb.pause(1.6)
                return True
        try:
            lines = self.lines()
        except FlowError:
            return False
        ln = next((x for x in lines if x.y < CONTENT_BOTTOM - 20
                   and x.text.strip() in CLOSE_TEXTS), None)
        if ln:
            self.tap_line(ln)
            self.adb.pause(1.5)
            return True
        return False

    def dismiss_popup(self, rounds: int = 3) -> bool:
        for _ in range(rounds):
            if not self.close_overlay():
                return True
        return True

    def claim_all(self) -> Optional[str]:
        nodes = self.nodes()
        bounds = None
        if nodes and any(n.text == CENTER_TITLE for n in nodes):
            btn = next((n for n in nodes if self._sane(n) and n.desc == "一键领取" and n.clickable), None)
            if btn:
                bounds = btn.bounds
        if bounds is None:
            try:
                ln = self.find(self.lines(), "^一键领取$", y_range=(500, TAP_MAX_Y))
            except FlowError:
                ln = None
            bounds = ln.bounds if ln else None
        if bounds is None:
            return None
        before = self.read_center_coins()
        record = earnings.start("kuaishou", "一键领取", before,
                                task_key="claim-all", serial=self.adb.serial or None)
        after = None
        status = "interrupted"
        try:
            try:
                self.tap_target(bounds, "一键领取")
                self.adb.pause(2.4)
                after = self.read_center_coins(self.read_current())
            except (DeviceInterrupted, subprocess.TimeoutExpired):
                after = self.read_center_coins(self.read_current())
            self.dismiss_popup()
            if after is None or (before is not None and after <= before):
                after = self.read_center_coins()
            status = "done" if before is not None and after is not None and after > before else "unconfirmed"
        finally:
            if after is None and status == "interrupted":
                after = self.read_center_coins()
            delta = record.finish(after, status)
        if status == "done":
            result = f"+{delta}"
            report_progress("claim_all", "确认到账", task="一键领取", coins=after, delta=delta,
                            result=result, status=status)
            return result
        result = "已点击，到账未确认"
        report_progress("claim_all", result, task="一键领取", coins=after,
                        result=result, status=status, level="warn")
        return result

    def read_center_coins(self, snapshot: Tuple[str, List[Line]] | None = None) -> Optional[int]:
        try:
            foreground, lines = self.read_current() if snapshot is None else snapshot
            if (not foreground.startswith(PKG + "/") or "live" in foreground.lower()
                    or any(activity in foreground for activity in (
                        "AwardVideoPlayActivity", "AdKwaiRnActivity", "PhotoDetailActivity",
                        "KwaiYodaWebViewActivity"))):
                return None
            if not self._is_center(lines):
                return None
            return self.read_balance(lines, strict_coins=True)[0]
        except AdbRecoveryExpired:
            raise
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return None

    def read_balance(self, lines: List[Line] | None = None, *,
                     strict_coins: bool = False) -> Tuple[Optional[int], Optional[str]]:
        if lines is None:
            try:
                lines = self.lines()
            except FlowError:
                return None, None
        sticky = self._sticky_balance(lines)
        if sticky[0] is not None and sticky[1] is not None and self._is_center(lines):
            return sticky
        coins = None
        anchor = self.find(lines, r"我的金币", y_range=(120, 420))
        if anchor:
            pattern = (r"(?:\d{1,9}|\d{1,3}(?:[,，]\d{3}){1,2})[、。.]?"
                       if strict_coins else r"[\d,]{3,9}[^\d]{0,2}")
            cand = [ln for ln in lines if anchor.y < ln.y <= anchor.y + 130
                    and (not strict_coins or ln.cx < SCREEN_W / 2)
                    and re.fullmatch(pattern, ln.text.strip(" ›>》〉»"))]
            if cand and (not strict_coins or len(cand) == 1):
                coins = int(re.sub(r"\D", "", cand[0].text))
        if coins is None and not strict_coins:
            cand = [ln for ln in lines if ln.y < 420
                    and re.fullmatch(r"[\d,]{3,9}[^\d]{0,2}", ln.text.strip())
                    and 3 <= len(re.sub(r"\D", "", ln.text)) <= 8]
            coins = int(re.sub(r"\D", "", cand[0].text)) if cand else None
        cash = None
        anchor = self.find(lines, r"我的现金", y_range=(120, 420))
        if anchor:
            cand = [ln for ln in lines if anchor.y < ln.y <= anchor.y + 130
                        and re.fullmatch(r"[\d.]+[、，.]?", ln.text.strip())]
            cash = re.sub(r"[^\d.]", "", cand[0].text) if cand else None
        return coins, cash

    # --- 各任务流程
    def handle_ad_landing(self) -> str:
        lines = self.lines()
        cta = next((ln for ln in lines if AD_CTA_RE.search(ln.text) and ln.y > 1600), None)
        if cta is None:
            recovered = self.recover("广告页未识别到观看按钮")
            if recovered is not None and "AwardVideoPlayActivity" in recovered[0]:
                cta = next((ln for ln in recovered[1] if AD_CTA_RE.search(ln.text) and ln.y > 1600), None)
            if cta is None:
                raise UnresolvedScreen("广告页观看按钮无法确认")
        self.tap_target(cta.bounds, cta.text, why="广告CTA", allow_nav=True)
        self.adb.pause(3.0)

        fg = self.adb.foreground()
        lines = self.lines()
        if "Live" not in fg and any(
                ("下载" in ln.text or "立即打开" in ln.text) and ln.y > 1000 for ln in lines):
            self.log("广告页需下载 App，放弃")
            self.back_to_center()
            return "deferred:广告要求下载 App"

        timeout = 50
        deadline = time.time() + timeout
        with progress.countdown(progress.APP_KUAISHOU, self.adb.task_title, "等待广告奖励", timeout):
            while time.time() < deadline:
                lines = self.lines()
                if any("退出直播间" in ln.text for ln in lines):
                    ln = self.find(lines, "退出直播间")
                    self.tap_line(ln)
                    self.adb.pause(2.0)
                    break
                if any("已成功领取" in ln.text for ln in lines):
                    break
                if "live" in self.fg_now().lower():
                    if not self.close_overlay():
                        self.adb.key("KEYCODE_BACK")
                time.sleep(min(self.profile.poll_delay(), max(0.0, deadline - time.time())))

        reward = next((m.group(1) for ln in self.lines()
                       for m in [re.search(r"已成功领取\s*([\d,]+)\s*金币", ln.text)] if m), None)
        if reward is None:
            self.recover("广告奖励未确认", allow_dismiss=False)
        else:
            amount = reward.replace(",", "")
            if amount.isdecimal():
                progress.coin_event(self.adb.task_title or "看广告得金币", int(amount))
        self.dismiss_popup()
        self.back_to_center()
        return f"done:+{reward}金币" if reward else "unconfirmed:广告奖励未确认"

    def handle_ad_feed(self, dwell: float = 16.0, max_ads: int = 5) -> str:
        watched = 0
        for _ in range(max_ads):
            if time.time() > self.deadline:
                break
            remaining = self.deadline - time.time()
            if remaining < dwell:
                break
            wait = min(dwell + self.profile.poll_delay(), remaining)
            progress.wait(progress.APP_KUAISHOU, self.adb.task_title, "等待当前广告播放", wait)
            if time.time() >= self.deadline:
                break
            badge = ""
            try:
                badge = next((ln.text for ln in self.lines() if re.fullmatch(r"\d+/\d+", ln.text)), "")
            except FlowError:
                pass
            self.adb.swipe(down=True, distance=(0.46, 0.59))
            self.adb.pause(2.0)
            watched += 1
            report_progress("task.detail", f"已浏览第 {watched} 条广告", task=self.adb.task_title,
                            wait=wait, extra=badge or None)
        self.back_to_center()
        return f"done:浏览{watched}条"

    def handle_h5(self) -> str:
        self.adb.pause(2.6)
        lines = self.lines()
        for text in CLAIM_TEXTS:
            ln = self.find(lines, f"^{text}$", y_range=(200, TAP_MAX_Y))
            if ln:
                return self.claim_on_page(ln, lines)
        recovered = self.recover("H5 页面未识别到领奖按钮")
        if recovered is not None and "KwaiYodaWebViewActivity" in recovered[0]:
            for text in CLAIM_TEXTS:
                ln = self.find(recovered[1], f"^{text}$", y_range=(200, TAP_MAX_Y))
                if ln:
                    return self.claim_on_page(ln, recovered[1])
        raise UnresolvedScreen("H5 页面领奖入口无法确认")

    def handle_rn_ad(self) -> str:
        self.adb.pause(2.2)
        lines = self.lines()
        ln = self.find(lines, "直接领金币", y_range=(200, TAP_MAX_Y))
        if ln:
            return self.claim_on_page(ln, lines)
        if not any("下载" in line.text or "立即打开" in line.text for line in lines):
            recovered = self.recover("推广页缺少直接领奖入口")
            if recovered is not None and "AdKwaiRnActivity" in recovered[0]:
                ln = self.find(recovered[1], "^直接领金币$", y_range=(200, TAP_MAX_Y))
                if ln:
                    return self.claim_on_page(ln, recovered[1])
            raise UnresolvedScreen("推广页领奖入口无法确认")
        self.back_to_center()
        return "deferred:需下载 App"

    def claim_on_page(self, line: Line, before: List[Line]) -> str:
        def receipt(lines: List[Line]) -> set[str]:
            return {ln.text for ln in lines if "已成功领取" in ln.text
                    or any(label in ln.text for label in self.REWARD_MODAL_TITLES)}

        existing = receipt(before)
        self.tap_line(line)
        _, outcome = observe_tap(
            self.profile, self.lines, lambda lines: "success" if receipt(lines) - existing else "unknown",
        )
        if outcome != "success":
            recovered = self.recover("点击领取后没有确认奖励回执", allow_dismiss=False)
            if recovered is not None and receipt(recovered[1]) - existing:
                outcome = "success"
        self.dismiss_popup()
        self.back_to_center()
        if outcome == "success":
            return f"done:{line.text}"
        return f"unconfirmed:{line.text}已点击，到账未确认"

    def pause_after_task(self, stage: str) -> None:
        """任务完成后先随机停留几秒，再按返回/退出（模拟注意力分散）。"""
        seconds = self.profile.after_task_delay()
        if seconds <= 0:
            return
        report_progress("human.after_task", f"{stage}结束后停留", task=self.adb.task_title,
                        wait=seconds, stage=stage, seconds=round(seconds, 2))
        progress.wait(progress.APP_KUAISHOU, self.adb.task_title, f"{stage}结束后停留", seconds)

    def exit_after_task(self, stage: str) -> None:
        """使用 OCR 或布局确认退出按钮，无法定位时按系统返回键。"""
        from droidfleet import exits

        try:
            lines = self.lines()
        except FlowError:
            lines = []
        line = exits.find_exit(lines)
        if line is not None:
            try:
                self.tap_line(line, stage)
                return
            except ScreenNotRecognized:
                pass

        controls = {(node.bounds, node.label) for node in self.nodes() or []
                    if self._sane(node) and node.clickable and node.bounds[1] < TAP_MAX_Y
                    and node.label.casefold() in self.EXIT_LABELS}
        if len(controls) > 1 and exits.ai_enabled(self.profile.rules):
            try:
                png = self.adb.screenshot()
            except (RuntimeError, subprocess.SubprocessError):
                png = b""
            decision = locate_exit("kuaishou", stage, png, timeout=25)
            if decision is not None and decision.action == "tap":
                x, y = decision.x / 1000 * SCREEN_W, decision.y / 1000 * SCREEN_H
                controls = {(bounds, label) for bounds, label in controls
                            if bounds[0] < x < bounds[2] and bounds[1] < y < bounds[3]}
        if len(controls) == 1:
            bounds, label = controls.pop()
            try:
                self.tap_target(bounds, label, why=stage, layout_only=True)
                return
            except ScreenNotRecognized:
                pass
        self.log(f"没找到退出控件，按返回键离开{stage}", level="warn")
        self.adb.key("KEYCODE_BACK")

    def handle_live(self, seconds: int = 95) -> str:
        required = time.time() + seconds
        end = min(required + self.profile.poll_delay(), self.deadline)
        wait = max(0.0, end - time.time())
        report_progress("task.detail", "直播停留", task=self.adb.task_title, wait=wait)
        progress.wait(progress.APP_KUAISHOU, self.adb.task_title, "直播停留", wait)
        if "live" in self.fg_now().lower():
            self.pause_after_task("直播观看")
            if not self.close_overlay():
                self.exit_after_task("直播退出")
        self.adb.pause(2.2)
        try:
            ln = self.find(self.lines(), "退出直播间")
        except FlowError:
            ln = None
        if ln:
            self.tap_line(ln)
            self.adb.pause(1.8)
        self.back_to_center()
        return f"done:停留至少{seconds}s" if end >= required else "deferred:直播停留时间不足"

    def handle_generic(self) -> str:
        self.adb.pause(2.2)
        try:
            lines = self.lines()
        except FlowError:
            lines = []
        for text in CLAIM_TEXTS:
            ln = next((x for x in lines if text == x.text and x.y < TAP_MAX_Y), None)
            if ln:
                return self.claim_on_page(ln, lines)
        if self.find(lines, r"^(搜索|取消)$", y_range=(0, 220)):
            self.adb.key("KEYCODE_BACK")
            self.back_to_center()
            return "done:已确认搜索页"
        fresh = self.recover("任务落地页没有可确认的处理流程")
        if fresh is not None:
            for text in CLAIM_TEXTS:
                ln = self.find(fresh[1], f"^{text}$", y_range=(200, TAP_MAX_Y))
                if ln:
                    return self.claim_on_page(ln, fresh[1])
            if self._is_center(fresh[1]):
                return "unconfirmed:已恢复到任务中心，奖励未确认"
        raise UnresolvedScreen("任务落地页无法确认")

    def dispatch(self, fg: str) -> str:
        self.log(f"落地页 {fg}")
        if "AwardVideoPlayActivity" in fg:
            return self.handle_ad_landing()
        if "AdKwaiRnActivity" in fg:
            return self.handle_rn_ad()
        if "KwaiYodaWebViewActivity" in fg:
            return self.handle_h5()
        if "PhotoDetailActivity" in fg:
            return self.handle_ad_feed()
        if "live" in fg.lower():
            return self.handle_live()
        return self.handle_generic()

    # --- 单行执行
    def enter_row(self, target: TaskRow) -> Optional[str]:
        origin = self.adb.foreground()
        before = self.lines()
        if not origin.startswith(PKG + "/") or not self._is_center(before):
            return None
        if any(any(label in ln.text for label in self.REWARD_MODAL_TITLES) for ln in before):
            return None
        latest = next((row for row in self.rows_from(before) if row.title == target.title), None)
        if latest is not None:
            if latest.action != target.action or self.deny_reason(latest):
                return None
            target = latest

        def capture() -> Tuple[str, List[Line]]:
            foreground = self.adb.foreground()
            if not foreground.startswith(PKG + "/"):
                raise DeviceInterrupted("快手不在前台")
            return foreground, self.lines()

        def classify(state: Tuple[str, List[Line]]) -> Observation:
            foreground, lines = state
            if not foreground.startswith(PKG + "/"):
                return "unknown"
            center = self._is_center(lines)
            if foreground == origin and lines == before:
                return "unchanged"
            landing = any(kind in foreground for kind in (
                "AwardVideoPlayActivity", "AdKwaiRnActivity", "KwaiYodaWebViewActivity",
                "PhotoDetailActivity",
            )) or "live" in foreground.lower()
            reward = any(any(label in ln.text for label in self.REWARD_MODAL_TITLES) for ln in lines)
            search = target.action == "去搜索" and not center and any(
                ln.text in {"搜索", "取消"} and ln.y < 220 for ln in lines
            )
            return "success" if reward or search or (foreground != origin and not center and landing) else "unknown"

        deadline = time.monotonic() + max(0.0, self.deadline - time.time())
        if time.monotonic() >= deadline:
            return None
        self.tap_target(target.bounds, target.action, row=target)
        state, outcome = observe_tap(self.profile, capture, classify, deadline=deadline)
        if (outcome == "unchanged" and target.action in {"去观看", "去浏览"}
                and time.monotonic() < deadline):
            rows = self.rows_from(state[1])
            fresh = next((row for row in rows if row.title == target.title), None)
            if fresh is None:
                fresh = self._locate(target.title, attempts=1)
            if (fresh and fresh.action == target.action and not self.deny_reason(fresh)
                    and time.monotonic() < deadline):
                run_log.event("tap.retry", text=fresh.action, task=fresh.title, reason="task_center_unchanged")
                self.tap_target(fresh.bounds, fresh.action, row=fresh)
                state, outcome = observe_tap(self.profile, capture, classify, deadline=deadline)
        run_log.event("tap.result", text=target.action, task=target.title, outcome=outcome)
        if outcome == "unknown":
            fresh = self.recover(f"「{target.title}」点击后未识别落地页")
            if fresh is None or classify(fresh) != "success":
                raise UnresolvedScreen("点击后页面无法确认，已暂停该任务")
            return fresh[0]
        if outcome == "unchanged":
            self.recover(f"「{target.title}」点击后页面仍未变化", allow_dismiss=False)
        return state[0] if outcome == "success" else None

    def run_row(self, row: TaskRow) -> Result:
        t0 = time.time()
        record = None
        status = "interrupted"
        try:
            self.scroll_top()
            target = self._locate(row.title)
            if not target:
                recovered = self.recover(f"滚动后未找到「{row.title}」任务行")
                if recovered is not None:
                    target = self._locate(row.title, attempts=1)
                if target is None:
                    raise UnresolvedScreen("滚动后仍无法确认任务行")
            reason = self.deny_reason(target)
            if reason:
                return Result(row.title, "skipped", reason, time.time() - t0)
            record = earnings.start("kuaishou", row.title, self.read_center_coins(),
                                    task_key=row.title, serial=self.adb.serial or None)
            foreground = self.enter_row(target)
            if foreground is None:
                status = "unconfirmed"
                self._safe_back()
                return Result(row.title, status, "点击结果未确认，本次运行暂缓该任务", time.time() - t0)
            outcome = self._run_search() if target.title == SEARCH_TASK else self.dispatch(foreground)
            status, _, reason = outcome.partition(":")
            status = status or "done"
            return Result(row.title, status, reason, time.time() - t0)
        except UnresolvedScreen:
            status = "unconfirmed"
            raise
        except (DeviceInterrupted, subprocess.TimeoutExpired) as exc:
            status = "unconfirmed"
            try:
                snapshot = self.read_current()
                coins = self.read_center_coins(snapshot)
                _, lines = snapshot
                visible = next((item for item in self.rows_from(lines) if item.title == row.title), None)
                run_log.event("recovery.task", task=row.title, coins=coins,
                              progress=visible.sub if visible else None)
            except (FlowError, subprocess.TimeoutExpired):
                return Result(row.title, status, f"设备中断，进度未确认：{exc}", time.time() - t0)
            self._safe_back()
            return Result(row.title, status, "已重读进度，本次运行暂缓该任务", time.time() - t0)
        except ScreenNotRecognized as exc:
            status = "unconfirmed"
            recovered = self.recover(str(exc))
            if recovered is None:
                raise UnresolvedScreen(str(exc)) from exc
            return Result(row.title, status, f"已重读页面：{exc}", time.time() - t0)
        except FlowError as exc:
            status = "unconfirmed" if record is not None else "failed"
            self._safe_back()
            return Result(row.title, status, str(exc), time.time() - t0)
        except (RuntimeError, OSError) as exc:
            status = "unconfirmed" if record is not None else "failed"
            self._safe_back()
            return Result(row.title, status, f"异常: {exc}", time.time() - t0)
        finally:
            if record is not None:
                record.finish(self.read_center_coins(), status)

    def _floating_open_task(self, title: str, lines: Sequence[Line]) -> Optional[TaskRow]:
        if title == "任务中心宝箱":
            choices = [ln for ln in lines if ln.cx > 860 and 1450 <= ln.y < TAP_MAX_Y
                       and re.fullmatch(r"点击领\s*\d+\s*(?:金币)?", ln.text.strip())
                       and ln.bounds[3] <= TAP_MAX_Y]
            action = "点击领"
        else:
            amounts = [ln for ln in lines if ln.cx > 720 and 180 <= ln.y < 1050
                       and re.fullmatch(r"\d+\s*金币待领(?:取)?", ln.text.strip())]
            choices = [ln for ln in lines if ln.cx > 720 and 180 <= ln.y < 1050
                       and ln.text.strip() == "立即领取"
                       and any(abs(ln.cy - amount.cy) <= 115 for amount in amounts)]
            action = "立即领取"
        if len(choices) != 1:
            return None
        line = choices[0]
        return TaskRow(title, action, line.bounds, sub=line.text, y=line.y)

    @staticmethod
    def _task_entry_visible(row: TaskRow) -> bool:
        limit = TAP_MAX_Y if row.title == "任务中心宝箱" else 1770
        minimum = 180 if row.title == "任务中心悬浮奖励" else 300
        return minimum <= row.bounds[1] and row.bounds[3] <= limit

    @staticmethod
    def _open_task_heading(title: str, lines: Sequence[Line]) -> Line | None:
        prefix = re.escape(title).replace(r"\.", r"[.．·]")
        if title == SEARCH_TASK:
            prefix = SEARCH_TITLE
        rendered_title = re.compile(rf"^{prefix}(?:$|[\s0-9（(○◎©＋+]|最高)")
        is_banner = title == "连续看视频7天"
        titles = [ln for ln in lines if 200 <= ln.y < (1150 if is_banner else TAP_MAX_Y)
                  and (35 if is_banner else 100) <= ln.x <= 600
                  and rendered_title.match(re.sub(r"\s+(?=[0-9天])", "", ln.text.strip()))]
        return titles[0] if len(titles) == 1 else None

    def _open_task_row(self, title: str, lines: Sequence[Line]) -> Optional[TaskRow]:
        """从同一张截图配对左侧任务标题与右侧按钮，忽略标题后的金币标签。"""
        if not self._is_center(lines):
            return None
        if title in {"任务中心宝箱", "任务中心悬浮奖励"}:
            return self._floating_open_task(title, lines)
        heading = self._open_task_heading(title, lines)
        if heading is None:
            return None
        is_banner = title == "连续看视频7天"
        lower, upper = (0, 580) if is_banner else (-22, 90)
        relevant = [ln for ln in lines if lower <= ln.cy - heading.cy <= upper]
        actions = [ln for ln in relevant if ln.cx >= SCREEN_W * 0.72 and ln.w >= 40
                   and ln.bounds[3] <= TAP_MAX_Y and (is_banner or abs(ln.cy - heading.cy) <= 62)
                   and ln.text.strip() in OPEN_TASK_ACTIONS[title]]
        if len(actions) != 1:
            return None
        action = actions[0]
        if title in {SEARCH_TASK, WATCH_AD_TASK} and _search_entry_covered(lines, action.bounds):
            return None
        context = " ".join(ln.text for ln in relevant if ln is not action and ln.x < SCREEN_W * 0.72)
        return TaskRow(title, action.text.strip(), action.bounds, sub=context, y=heading.y)

    def _locate(self, title: str, attempts: int = 6, *, initial: list[Line] | None = None) -> Optional[TaskRow]:
        previous: list[tuple[str, float]] = []
        previous_side: bool | None = None
        stale = 0
        opening = self.args.open_task is not None
        for attempt in range(attempts):
            heading = None
            if opening:
                if time.time() - self.adb.recovery_seconds >= self.deadline:
                    return None
                lines = initial if attempt == 0 and initial is not None else self.lines(focus_navigation=True)
                if not self._is_task_list(lines):
                    lines = self.lines(focus_navigation=True)
                if not self._is_task_list(lines):
                    return None
                if title in {SEARCH_TASK, WATCH_AD_TASK}:
                    heading = self._open_task_heading(title, lines)
                hit = self._open_task_row(title, lines)
                if hit is None:
                    focused = self.lines(focus_list=True)
                    if self._is_task_list(focused):
                        if title in {SEARCH_TASK, WATCH_AD_TASK} and heading is None:
                            heading = self._open_task_heading(title, focused)
                        hit = self._open_task_row(title, focused)
                    if hit is not None and title in {SEARCH_TASK, WATCH_AD_TASK} and _search_entry_covered(lines, hit.bounds):
                        hit = None
                    if hit is not None:
                        # 同时保留全屏读到的同一行说明，供原有安全规则核对。
                        hit.sub = " ".join([hit.sub, *(ln.text for ln in lines
                                           if -32 <= ln.y - hit.y <= 100 and ln.cx < 0.66 * SCREEN_W)])
                        run_log.event("task.entry.ocr", task=title, mode="columns")
                snapshot = [(ln.text, round(ln.y / 20)) for ln in lines
                            if 250 < ln.y < TAP_MAX_Y and ln.x < 700]
            else:
                nodes = self.nodes()
                trusted = bool(nodes) and any(n.text == CENTER_TITLE for n in nodes)
                rows = self.parse_rows_xml(nodes) if trusted else []
                hit = next((r for r in rows if r.title == title), None)
                if hit is None:
                    try:
                        lines = self.lines()
                        if not self._is_task_list(lines):
                            return None
                        rows = self.rows_from(lines)
                        hit = next((r for r in rows if r.title == title), None)
                        if hit is None:
                            focused = self.lines(focus_list=True)
                            if not self._is_task_list(focused):
                                return None
                            hit = next((r for r in self.rows_from(focused) if r.title == title), None)
                    except FlowError:
                        pass
                snapshot = [(row.title, row.y) for row in rows]
            if hit and (attempts == 1 or (self._task_entry_visible(hit) if opening
                                          else 520 <= hit.bounds[1] and hit.bounds[3] <= 1770)):
                return hit
            stale = stale + 1 if snapshot and snapshot == previous else 0
            if stale >= 2 or attempt + 1 == attempts:
                return None if opening and attempts > 1 else hit
            previous = snapshot
            down = heading.cy >= 900 if hit is None and heading is not None else hit is None or hit.bounds[3] > 1770
            if hit is None:
                purpose = "search"
            else:
                purpose = "correction" if previous_side is not None and down != previous_side else "near"
            previous_side = down if hit is not None else None
            if hit is None and heading is not None:
                expected_button = (780, heading.cy - 40, 1035, heading.cy + 65)
                if _search_entry_covered(lines, expected_button):
                    report_progress("task.entry.chest", "任务入口靠近悬浮宝箱，移动任务行后复核", task=title)
                distance = (.08, .13)
            else:
                distance = (.16, .23) if opening and purpose == "search" else self.profile.list_distance(purpose)
            try:
                self.adb.swipe(down=down, distance=distance)
            except SearchActionUnconfirmed:
                continue
        return None

    def _safe_back(self) -> None:
        try:
            self.back_to_center()
        except UnresolvedScreen:
            raise
        except (RuntimeError, subprocess.TimeoutExpired):
            pass

    def _search_frames(self, timeout: float, *, entry: bool = False) -> Iterator[list[Line]]:
        session_remaining = self.deadline - time.time() + self.adb.recovery_seconds
        deadline = self.adb.active_time() + min(timeout, max(0.0, session_remaining))
        while self.adb.active_time() < deadline:
            yield self.read_current(focus_search=True, focus_search_entry=entry)[1]
            time.sleep(0.5)

    def _search_back(self) -> None:
        recovery = self.adb.recovery_seconds
        if not self.adb.foreground().startswith(PKG + "/"):
            raise DeviceInterrupted("快手已离开前台")
        if self.adb.recovery_seconds != recovery:
            raise SearchActionUnconfirmed("ADB 恢复后重新核对返回前的页面")
        self.adb.key("KEYCODE_BACK")

    def _wait_search_page(self) -> list[Line]:
        for lines in self._search_frames(15):
            if _search_page(lines):
                return lines
        raise UnresolvedScreen("未确认「推荐热词」页面，保留当前画面")

    def _reposition_search_entry(self, previous: TaskRow, lines: list[Line]) -> TaskRow:
        heading = self._open_task_heading(SEARCH_TASK, lines)
        down = (heading.cy if heading is not None else previous.y) >= 900
        for direction in (down, not down):
            try:
                self.adb.swipe(down=direction, distance=(.08, .12))
            except SearchActionUnconfirmed:
                pass
            fresh = self.lines(focus_navigation=True)
            if not self._is_task_list(fresh):
                raise UnresolvedScreen("调整搜索入口时已离开任务中心，保留当前画面")
            target = self._locate(SEARCH_TASK, attempts=5, initial=fresh)
            if (target is not None and self._task_entry_visible(target) and not self.deny_reason(target)
                    and abs(target.bounds[1] - previous.bounds[1]) >= 30):
                return target
            if not self._is_task_list(self.lines(focus_navigation=True)):
                break
        raise UnresolvedScreen("调整位置后未确认可点击的「搜索看广告」入口")

    def _enter_search_task(self, row: TaskRow) -> list[Line]:
        for attempt in range(3):
            try:
                self.tap_target(row.bounds, row.action, row=row)
            except (SearchActionUnconfirmed, ScreenNotRecognized):
                # 重新读取页面，区分已跳转与仍停留在任务中心。
                pass
            center_frames = 0
            for lines in self._search_frames(15, entry=True):
                if _search_page(lines):
                    report_progress("task.search.entered", "已确认「推荐热词」页面", task=SEARCH_TASK)
                    return lines
                center_frames = center_frames + 1 if self._is_task_list(lines) else 0
                if center_frames >= 3:
                    break
            else:
                raise UnresolvedScreen("搜索入口操作后，未确认「推荐热词」或任务中心，保留当前画面")
            if attempt < 2:
                report_progress("task.search.retry", "仍在任务中心，滚动调整「去搜索」的位置后复核", task=SEARCH_TASK)
                row = self._reposition_search_entry(row, lines)
        raise UnresolvedScreen("已调整搜索入口并复核，页面仍停在任务中心")

    def _watch_search_ad(self, previous: SearchAdReceipt | None) -> SearchAdReceipt | list[Line]:
        saw_timer = False
        same_since: float | None = None
        live_since: float | None = None
        live_close_sent = False
        coupon_back_sent = False

        def live_close(lines: Sequence[Line]) -> Line | None:
            return _search_live_close(lines, lambda: self.adb.screenshot())

        with progress.ad_countdown(progress.APP_KUAISHOU, SEARCH_TASK, 100) as observe:
            for lines in self._search_frames(100):
                if _search_offer_heading(lines):
                    if live_close_sent and _search_offer(lines) is not None:
                        return lines
                    same_since = None
                    continue
                if previous is not None and (_search_page(lines) or _search_experience_bonus(lines)):
                    return lines
                badge = _search_ad_badge(lines)
                if badge is None:
                    same_since = None
                    if any(SEARCH_AD_PARTIAL_TIMER_RE.search(text) for text in _search_badge_texts(lines)):
                        saw_timer = True
                    close = live_close(lines)
                    coupon = close is None and _search_live_coupon(lines)
                    if (close is not None or coupon) and "PhotoDetailActivity" in self.adb.foreground():
                        now = self.adb.active_time()
                        if live_since is None:
                            live_since = now
                            report_progress("search.ad.live", "识别到直播广告，停留 30 秒后返回结算", task=SEARCH_TASK)
                        if now - live_since < 30:
                            continue
                        if coupon and not coupon_back_sent:
                            coupon_back_sent = True
                            try:
                                self._search_back()
                            except SearchActionUnconfirmed:
                                pass
                        elif close is not None and not live_close_sent:
                            live_close_sent = True
                            try:
                                self.tap_target(close.bounds, close.text, locate_line=live_close,
                                                focus_search=True)
                            except ScreenNotRecognized:
                                live_close_sent = False
                            except SearchActionUnconfirmed:
                                pass
                    continue
                seconds, amount = badge
                if seconds is not None:
                    saw_timer = True
                    observe(seconds)
                    continue
                receipt = SearchAdReceipt(amount, _search_ad_content(lines))
                if (previous is None or saw_timer or amount != previous.amount
                        or _search_ad_changed(previous.content, receipt.content)):
                    report_progress("search.ad.receipt", f"已成功领取 {amount} 金币", task=SEARCH_TASK, delta=amount)
                    progress.coin_event(SEARCH_TASK, amount)
                    return receipt
                now = self.adb.active_time()
                if same_since is None:
                    same_since = now
                elif now - same_since >= SEARCH_SAME_RECEIPT_WAIT:
                    report_progress("search.ad.same_receipt",
                                    f"同额 {amount} 金币回执持续可见，返回后以任务中心余额核对",
                                    task=SEARCH_TASK)
                    return previous
        raise UnresolvedScreen("未读到当前搜索广告的到账提示，保留当前画面")

    def _after_search_ad(self, amount: int | None,
                         offer_progress: SearchOfferProgress | None = None) -> list[Line] | None:
        went_back = False
        offered = False
        bonus_closed = False
        decline_sent = False

        def experience_close(lines: Sequence[Line]) -> Line | None:
            if not _search_experience_bonus(lines):
                return None
            bounds = _search_bonus_close_bounds(self.adb.screenshot())
            if bounds is None:
                return None
            left, top, right, bottom = bounds
            return Line("关闭额外金币弹窗", left, top, right - left, bottom - top)

        for lines in self._search_frames(35):
            if _search_experience_bonus(lines):
                if not bonus_closed and (close := experience_close(lines)) is not None:
                    report_progress("search.ad.experience.skip", "关闭需额外体验的金币弹窗", task=SEARCH_TASK)
                    bonus_closed = True
                    try:
                        self.tap_target(close.bounds, close.text, locate_line=experience_close, focus_search=True)
                    except ScreenNotRecognized:
                        bonus_closed = False
                    except SearchActionUnconfirmed:
                        pass
                continue
            offer = _search_offer(lines)
            if offer is not None:
                maximum = offer[0]
                below_threshold = maximum is not None and maximum < 100
                repeated_low = (offer_progress is not None and maximum == offer_progress.maximum
                                and offer_progress.low_receipts >= 2)
                if below_threshold or repeated_low:
                    if not decline_sent:
                        def skip_offer(fresh: Sequence[Line]) -> Line | None:
                            current = _search_offer(fresh)
                            if current is None or current[0] != maximum:
                                return None
                            if (decline := _watch_ad_decline(fresh)) is not None:
                                return decline
                            bounds = _search_bonus_close_bounds(self.adb.screenshot())
                            if bounds is None:
                                return None
                            left, top, right, bottom = bounds
                            return Line("关闭续看弹窗", left, top, right - left, bottom - top)

                        if (close := skip_offer(lines)) is not None:
                            note = (f"续看奖励仅 {maximum} 金币" if below_threshold
                                    else f"相同续看弹窗连续两次实领低于 100 金币，最近到账 {amount} 金币")
                            report_progress("search.ad.offer.skip", note, task=SEARCH_TASK)
                            decline_sent = True
                            try:
                                self.tap_target(close.bounds, close.text, locate_line=skip_offer, focus_search=True)
                            except ScreenNotRecognized:
                                decline_sent = False
                            except SearchActionUnconfirmed:
                                pass
                    continue

                def next_ad(fresh: Sequence[Line]) -> Line | None:
                    current = _search_offer(fresh)
                    return current[1] if current is not None and (offer[0] is None or current[0] == offer[0]) else None

                note = f"续看最高领 {offer[0]} 金币" if offer[0] is not None else "已确认续看奖励弹窗"
                report_progress("search.ad.offer", note, task=SEARCH_TASK)
                try:
                    self.tap_target(offer[1].bounds, offer[1].text.strip(), locate_line=next_ad, focus_search=True)
                except ScreenNotRecognized:
                    continue
                except SearchActionUnconfirmed:
                    offered = True
                    continue
                if offer_progress is not None and offer_progress.maximum != maximum:
                    offer_progress.maximum = maximum
                    offer_progress.low_receipts = 0
                return None
            if _search_page(lines):
                if amount is None:
                    raise UnresolvedScreen("已返回推荐热词，直播广告的金币到账未确认")
                return lines
            badge = _search_ad_badge(lines)
            if offered and badge is not None and not _search_offer_heading(lines):
                return None
            if not went_back and not _search_offer_heading(lines) and badge == (None, amount):
                try:
                    self._search_back()
                except SearchActionUnconfirmed:
                    continue
                went_back = True
        if amount is None:
            raise UnresolvedScreen("未确认直播广告的续看结果，保留当前画面")
        raise UnresolvedScreen(f"已确认领取 {amount} 金币，未确认续看弹窗或返回推荐热词")

    def _finish_search_keyword(self, receipt: SearchAdReceipt | None = None, *, settled: bool = False,
                               offer_progress: SearchOfferProgress | None = None) -> list[Line]:
        if offer_progress is None:
            offer_progress = SearchOfferProgress()
        handled_live_offer = False
        while True:
            if not settled:
                state = self._watch_search_ad(receipt)
                if isinstance(state, SearchAdReceipt):
                    if state is not receipt:
                        handled_live_offer = False
                        if offer_progress.maximum is not None:
                            offer_progress.low_receipts = offer_progress.low_receipts + 1 if state.amount < 100 else 0
                    receipt = state
                elif _search_page(state):
                    return state
                elif _search_offer(state) is not None:
                    if handled_live_offer:
                        raise UnresolvedScreen("续看重复返回同一直播奖励弹窗，保留当前画面")
                    handled_live_offer = True
            if (lines := self._after_search_ad(receipt.amount if receipt is not None else None,
                                               offer_progress)) is not None:
                return lines
            settled = False

    def _leave_search_page(self) -> None:
        sent = False
        try:
            self._search_back()
            sent = True
        except SearchActionUnconfirmed:
            pass
        for lines in self._search_frames(12):
            if self._is_center(lines):
                return
            exits = [line for line in lines if line.text.strip() == "仍要退出" and 1200 <= line.cy <= 1870]
            if len(exits) == 1 and any(line.text.strip() == "继续赚金币" for line in lines):
                try:
                    self.tap_line(exits[0])
                except SearchActionUnconfirmed:
                    continue
                break
            if not sent and _search_page(lines):
                try:
                    self._search_back()
                    sent = True
                except SearchActionUnconfirmed:
                    continue
        else:
            raise UnresolvedScreen("搜索已结束，未确认返回任务中心")
        if not any(self._is_center(lines) for lines in self._search_frames(10)):
            raise UnresolvedScreen("搜索已结束，未确认返回任务中心")

    def _run_search(self, initial: list[Line] | None = None, *, completed_words: Sequence[str] = ()) -> str:
        lines = initial if initial is not None else self._wait_search_page()
        handled = set(completed_words)
        unstable: dict[str, int] = {}
        previous_rows: tuple[tuple[str, int], ...] | None = None
        no_movement = 0
        completed = len(handled)
        while time.time() - self.adb.recovery_seconds < self.deadline:
            rows = _search_keywords(lines)
            pending = [(word, button) for word, button in rows if word not in handled and unstable.get(word, 0) < 2]
            if pending:
                word, button = pending[0]
                reason = safety.check(word, self.rules)
                if not reason and SEARCH_FINANCIAL_RE.search(safety.normalize(word)):
                    reason = "金融类热词"
                if reason:
                    handled.add(word)
                    report_progress("search.keyword.skip", f"跳过「{word}」", task=SEARCH_TASK, extra=reason)
                    continue

                def keyword_button(fresh: Sequence[Line]) -> Line | None:
                    return dict(_search_keywords(fresh)).get(word) if _search_page(fresh) else None

                report_progress("search.keyword", f"推荐热词「{word}」", task=SEARCH_TASK)
                rescan = False
                while True:
                    try:
                        self.tap_target(button.bounds, "去搜索", allow_nav=True,
                                        locate_line=keyword_button, focus_search=True)
                        break
                    except ScreenNotRecognized:
                        unstable[word] = unstable.get(word, 0) + 1
                        report_progress("search.keyword.recheck", f"热词「{word}」位置未稳定，重新读取列表", task=SEARCH_TASK)
                        lines = self._wait_search_page()
                        rescan = True
                        break
                    except SearchActionUnconfirmed:
                        for fresh in self._search_frames(15):
                            if _search_ad_badge(fresh) is not None or _search_offer_heading(fresh):
                                button = None
                                break
                            if (located := keyword_button(fresh)) is not None:
                                button = located
                                break
                        else:
                            raise UnresolvedScreen("重连后未确认原热词入口或已打开的广告")
                        if button is None:
                            break
                if rescan:
                    continue
                lines = self._finish_search_keyword()
                handled.add(word)
                unstable.pop(word, None)
                previous_rows, no_movement = None, 0
                completed += 1
                report_progress("search.keyword.complete", f"已完成热词「{word}」", task=SEARCH_TASK, keyword=word)
                continue

            buttons = _search_buttons(lines)
            labels = {button.bounds: word for word, button in rows}
            current = tuple((labels.get(button.bounds, ""), round(button.cy / 26)) for button in buttons)
            end = _search_list_end(lines)
            no_movement = no_movement + 1 if current == previous_rows else 0
            if end or no_movement >= 2:
                visible = len(buttons)
                if visible > len(rows) or any(word not in handled for word, _ in rows):
                    raise UnresolvedScreen("仍有「去搜索」按钮或热词位置无法确认，保留当前列表")
                if not end and not visible and completed == 0:
                    raise UnresolvedScreen("未识别到可执行的推荐热词，保留当前列表")
                self._leave_search_page()
                message = f"已处理 {completed} 个推荐热词"
                report_progress("search.done", message, task=SEARCH_TASK)
                return f"done:{message}"
            previous_rows = current
            try:
                self.adb.swipe(down=True, distance=(0.16, 0.23))
            except SearchActionUnconfirmed:
                pass
            lines = self._wait_search_page()
        raise UnresolvedScreen("已到搜索任务的运行时限，保留当前画面")

    def _reward_ad_frames(self, timeout: float) -> Iterator[tuple[str, list[Line]]]:
        budget = min(timeout, max(0.0, self.deadline - time.time() + self.adb.recovery_seconds))
        deadline = self.adb.active_time() + budget
        while self.adb.active_time() < deadline:
            yield self.read_current(focus_search=True)
            time.sleep(.5)

    def _run_watch_ad(self, row: TaskRow) -> str:
        """Follow the ad from its task row through a confirmed task-center return."""
        task = WATCH_AD_TASK
        try:
            self.tap_target(row.bounds, row.action, row=row)
        except SearchActionUnconfirmed:
            report_progress("task.ad.recheck", "入口操作结果待核实，重新读取当前页面", task=task)

        timeout = 180
        entry_deadline = self.adb.active_time() + 18
        opened = False
        receipt_seen = False
        close_sent = False
        claim_sent = False
        decline_sent = False
        cta_sent = False
        offer_sent = False
        offer_left = False
        live_since: float | None = None
        live_backs = 0
        next_live_back = 0.0
        receipt: int | None = None

        with progress.ad_countdown(progress.APP_KUAISHOU, task, timeout) as countdown:
            for foreground, lines in self._reward_ad_frames(timeout):
                now = self.adb.active_time()
                if _search_offer_heading(lines):
                    opened = True
                    offer = _search_offer(lines)
                    if offer_sent:
                        if offer_left:
                            raise UnresolvedScreen("续看后再次出现同一类奖励提示，未确认新广告或到账")
                        continue
                    if offer is None or offer[0] is None:
                        continue
                    amount, accept = offer
                    offer_sent = True
                    if amount >= MIN_WATCH_AD_OFFER:
                        def accepted_control(fresh: Sequence[Line]) -> Line | None:
                            match = _search_offer(fresh)
                            return match[1] if match is not None and match[0] == amount else None

                        report_progress("task.ad.offer", f"续看最高领 {amount} 金币，继续观看", task=task)
                        try:
                            self.tap_target(accept.bounds, accept.text, locate_line=accepted_control)
                        except SearchActionUnconfirmed:
                            pass  # 已发出的操作可能生效，等待页面变化。
                        close_sent = claim_sent = False
                        live_since = None
                        live_backs = 0
                    else:
                        report_progress("task.ad.offer.low", f"续看奖励 {amount} 金币，结束本次观看", task=task)
                        decline = _watch_ad_decline(lines)
                        try:
                            if decline is not None:
                                self.tap_target(decline.bounds, decline.text, locate_line=_watch_ad_decline)
                            else:
                                self._search_back()
                        except SearchActionUnconfirmed:
                            pass
                        decline_sent = True
                    continue

                offer_left = offer_sent
                if self._is_task_list(lines):
                    if opened:
                        if receipt_seen:
                            return "receipt"
                        return "declined" if decline_sent else "returned"
                    if now >= entry_deadline:
                        raise UnresolvedScreen("点击「领福利」后仍在任务中心，未确认广告已打开")
                    continue

                badge = _search_ad_badge(lines)
                if badge is not None:
                    opened = True
                    seconds, amount = badge
                    if seconds is not None:
                        countdown(seconds)
                        receipt = None
                        close_sent = offer_sent = False
                        continue
                    if offer_sent and receipt == amount:
                        continue  # 续看请求后仍看到上一条广告的回执。
                    if receipt != amount:
                        receipt = amount
                        receipt_seen = True
                        offer_sent = False
                        report_progress("task.ad.receipt", f"已成功领取 {amount} 金币", task=task, delta=amount)
                        progress.coin_event(task, amount)
                    if not close_sent:
                        close_sent = True
                        try:
                            self._search_back()
                        except SearchActionUnconfirmed:
                            pass
                    continue

                claim = _watch_ad_claim(lines)
                if claim is not None:
                    opened = True
                    if not claim_sent:
                        claim_sent = True
                        try:
                            self.tap_target(claim.bounds, claim.text, locate_line=_watch_ad_claim)
                        except SearchActionUnconfirmed:
                            pass
                    continue

                if _watch_ad_live(foreground, lines) and not decline_sent:
                    opened = True
                    if live_since is None:
                        live_since = now
                        next_live_back = now + 30
                        report_progress("task.ad.live", "已确认直播广告，等待 30 秒后退回结算", task=task)
                    if now >= next_live_back and live_backs < 3:
                        live_backs += 1
                        next_live_back = now + 4
                        try:
                            self._search_back()
                        except SearchActionUnconfirmed:
                            pass
                    continue

                if not cta_sent and "AwardVideoPlayActivity" in foreground:
                    targets = [line for line in lines if 1600 < line.cy < TAP_MAX_Y and AD_CTA_RE.search(line.text)]
                    if len(targets) == 1:
                        opened = cta_sent = True
                        cta = targets[0]
                        try:
                            self.tap_target(cta.bounds, cta.text, why="广告观看入口")
                        except SearchActionUnconfirmed:
                            pass

        raise UnresolvedScreen("等待看广告结算超时，保留当前画面")

    def open_task(self, title: str) -> int:
        """从控制台进入指定任务，有独立执行流程的任务在这里运行。"""
        self.adb.task_title = title
        top = self.scroll_top()
        report_progress("task.list.top", "已确认「去赚钱」初始位置，开始向下查找任务", task=title)
        attempts = 16
        row = self._locate(title, attempts=attempts, initial=top)
        if row is None or not self._task_entry_visible(row):
            report_progress("task.open", "从顶部扫描及分区 OCR 后仍未确认任务入口", task=title, level="warn")
            return 2
        reason = self.deny_reason(row)
        if reason:
            report_progress("task.open", "跳过", task=title, level="warn", extra=reason)
            return 2
        if title in {SEARCH_TASK, WATCH_AD_TASK}:
            before = self.read_center_coins()
            record = earnings.start("kuaishou", title, before, serial=self.adb.serial or None)
            status = "unconfirmed"
            after = None
            try:
                if title == SEARCH_TASK:
                    self._run_search(self._enter_search_task(row))
                    status = "done"
                else:
                    outcome = self._run_watch_ad(row)
                    for _ in range(3):
                        balance = self.read_center_coins()
                        if balance is not None:
                            after = balance
                        if before is None or (after is not None and after > before):
                            break
                        self.adb.pause(.6)
                    if outcome == "receipt" or (before is not None and after is not None and after > before):
                        status = "done"
                    elif outcome == "declined":
                        status = "skipped"
                    else:
                        report_progress("task.ad.unconfirmed", "已回到任务中心，金币到账未确认", task=title, level="warn")
                return 0 if status in {"done", "skipped"} else 2
            finally:
                try:
                    if after is None and not self.adb.recovery_expired:
                        after = self.read_center_coins()
                except AdbRecoveryExpired:
                    status = "unconfirmed"
                    raise
                finally:
                    record.finish(after, status)
        self.tap_target(row.bounds, row.action, row=row)
        report_progress("task.open", "已点击任务入口，请在手机画面继续", task=title)
        return 0

    # --- 主循环
    def run(self) -> int:
        self.adb.ensure()
        self.adb.screenshot()
        if not self.ensure_center():
            report_progress("task.error", "无法进入「去赚钱」任务中心", level="error")
            return 2
        if self.args.open_task:
            return self.open_task(self.args.open_task)
        if self.args.claim_pending:
            self.scroll_top()
            result = self.claim_all()
            if result is None:
                report_progress("claim_all", "当前未找到待领奖励", task="一键领取")
            return 0 if result is None or result.startswith("+") else 2

        self.scroll_top()
        self.coin_start, cash = self.read_balance()
        mode = "开始扫描" if self.args.dry_run else "开始运行"
        details = (f"设备 {self.adb.serial or '默认设备'} | 现金 {cash if cash is not None else '未读到'}"
                   f" | 预算 {self.args.minutes:g} 分钟 | 最多 {self.args.rounds} 轮")
        if self.coin_start is None:
            details += " | 金币未读到"
        report_progress("start", mode, task="任务中心", coins=self.coin_start, extra=details,
                        cash=cash, serial=self.adb.serial, minutes=self.args.minutes,
                        rounds=self.args.rounds, dry_run=self.args.dry_run)

        skipped_left: List[TaskRow] = []
        unconfirmed: set[str] = set()
        claim_unconfirmed = False
        for rnd in range(1, self.args.rounds + 1):
            if time.time() > self.deadline:
                break
            report_progress("round.start", f"开始第 {rnd} 轮", task="任务中心", round=rnd)
            if not self.args.dry_run and not claim_unconfirmed:
                got = self.claim_all()
                if got:
                    claim_unconfirmed = not got.startswith("+")
            rows = self.scan_all()
            plan = [(r, self.deny_reason(r)) for r in rows]
            eligible = sum(1 for _, why in plan if not why)
            report_progress("round.scan", f"扫描到 {len(rows)} 项，可执行 {eligible} 项",
                            task="任务中心", round=rnd, total=len(rows), eligible=eligible)
            if self.args.dry_run:
                for r, why in plan:
                    label = "跳过" if why else "计划"
                    details = " | ".join(part for part in (r.action, why, r.sub) if part)
                    report_progress("task.plan", label, task=r.title, extra=details,
                                    action=r.action, progress=r.sub, reason=why, round=rnd)
                continue
            failures = 0
            for r, why in plan:
                if r.title in unconfirmed:
                    continue
                if why:
                    self.results.append(Result(r.title, "skipped", why))
                    continue
                if time.time() > self.deadline:
                    skipped_left.append(r)
                    self.results.append(Result(r.title, "deferred", "时间预算用尽"))
                    continue
                self.adb.task_title = r.title
                try:
                    self.adb.prepare_screen()
                    res = self.run_row(r)
                finally:
                    self.adb.task_title = None
                self.results.append(res)
                status = TASK_STATUS_LABELS.get(res.status, res.status)
                level = "warn" if res.status in ("failed", "unconfirmed") else "info"
                report_progress("task", status, task=r.title, elapsed=res.seconds,
                                extra=res.reason, level=level,
                                title=r.title, action=r.action, status=res.status,
                                reason=res.reason, seconds=round(res.seconds, 1))
                if res.status == "unconfirmed":
                    unconfirmed.add(r.title)
                if res.status in ("failed", "unconfirmed"):
                    failures += 1
                    if failures >= 3:
                        report_progress("round.abort", "连续 3 个任务失败或未确认，结束本轮",
                                        task="任务中心", round=rnd, level="warn")
                        break
                else:
                    failures = 0
        if not self.args.dry_run:
            self.back_to_center()
        coin_end, cash_end = self.read_balance()
        self.summary(coin_end, cash_end, skipped_left)
        return 0

    def summary(self, coin_end: Optional[int], cash_end: Optional[str],
                pending: Sequence[TaskRow]) -> None:
        done = [r for r in self.results if r.status == "done"]
        skipped = [r for r in self.results if r.status == "skipped"]
        failed = [r for r in self.results if r.status in ("failed", "unconfirmed")]
        deferred = [r for r in self.results if r.status == "deferred"]
        delta = (coin_end - self.coin_start) if (coin_end is not None and self.coin_start is not None) else None
        start = self.coin_start if self.coin_start is not None else "未读到"
        cash = cash_end if cash_end is not None else "未读到"
        details = f"初始金币 {start} | 现金 {cash}"
        if coin_end is None:
            details += " | 结束金币未读到"
        counts = f"完成 {len(done)} / 跳过 {len(skipped)} / 失败 {len(failed)} / 待后续 {len(deferred)}"
        report_progress("summary", counts, task="运行汇总", coins=coin_end, delta=delta,
                        extra=details, done=len(done), skipped=len(skipped), failed=len(failed),
                        deferred=len(deferred), cash=cash_end, coins_start=self.coin_start,
                        coins_end=coin_end, coins_delta=delta)
        for r in skipped[:20]:
            report_progress("summary.detail", "跳过", task=r.title, extra=r.reason,
                            status=r.status, reason=r.reason)
        if pending:
            report_progress("summary.detail", f"因预算未执行 {len(pending)} 项，可增大 --minutes 继续",
                            task="运行汇总", pending=len(pending))
        path = run_log.current().path
        if path is not None:
            report_progress("summary.detail", "日志文件", task="运行汇总", extra=str(path))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="快手极速版「去赚钱」任务自动化（OCR 驱动）")
    p.add_argument("--serial", default=DEFAULT_SERIAL, help="adb 设备序列号")
    p.add_argument("--minutes", type=float, default=15.0, help="总时间预算（分钟），搜索看广告用 0 表示持续到结束")
    p.add_argument("--rounds", type=int, default=3, help="最多轮数")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="导航并扫描任务中心，跳过任务与领奖")
    mode.add_argument("--claim-pending", action="store_true", help="只点击任务中心上一键领取")
    mode.add_argument("--open-task", choices=OPEN_TASK_ACTIONS, help="打开指定任务入口，搜索看广告和看广告得金币会自动执行")
    p.add_argument("--only", default="", help="只执行标题匹配该正则的任务")
    p.add_argument("--allow", default="", help="额外允许的标题正则（安全拦截优先）")
    p.add_argument("--deny", default="", help="追加黑名单正则，逗号分隔")
    p.add_argument("--verbose", action="store_true", help="输出调试日志")
    return p


def _run_cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not math.isfinite(args.minutes) or args.minutes < 0:
        parser.error("--minutes 必须是非负有限数字")
    if args.rounds < 1:
        parser.error("--rounds 必须至少为 1")
    try:
        app = KuaishouRewards(args)
    except re.error as error:
        parser.error(f"任务筛选正则无效：{error}")
    try:
        return app.run()
    except KeyboardInterrupt:
        report_progress("run.interrupt", "收到停止请求，正在汇总", task="任务中心", level="warn")
        coins, cash = app.read_balance()
        app.summary(coins, cash, [])
        return 130
    except SystemExit:
        raise
    except ScreenNotRecognized as exc:
        if not args.open_task:
            app.recover(str(exc), allow_dismiss=False)
        report_progress("task.error", str(exc), task=app.adb.task_title, level="error")
        return 2
    except (FlowError, RuntimeError) as exc:
        report_progress("task.error", str(exc), task=app.adb.task_title, level="error")
        return 2


def main(argv: Optional[Sequence[str]] = None) -> int:
    from droidfleet import log as run_log

    logger = run_log.init_run("kuaishou", list(argv) if argv is not None else sys.argv[1:])
    try:
        code = _run_cli(argv)
    except SystemExit as exc:
        logger.close(status="exit", exit_code=getattr(exc, "code", None))
        raise
    except BaseException as error:
        logger.error("run.error", error)
        logger.close(status="error")
        raise
    logger.close(status="ok" if code == 0 else "incomplete", exit_code=code)
    return code


if __name__ == "__main__":
    sys.exit(main())
