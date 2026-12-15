#!/usr/bin/env python3
"""抖音极速版自动赚钱脚本（Python 移植版）。

依赖：macOS（Vision OCR 走 osascript/JXA）、adb。
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple, TypeVar

from droidfleet import earnings, ocr, progress, screen_power, tasklist
from droidfleet.device import Adb, AdbError, focused_component, is_adb_transport_failure
from droidfleet.human import HumanProfile, Observation, confirm_stable, observe_tap, read_after_interruption
from droidfleet.ollama import (
    OllamaFailure, RECOVERY_SCHEMA, RecoveryDecision, decode_recovery, diagnose_screen, image_chat,
    model_settings, recover_screen, risky_dismissal,
)

APP_PACKAGE = "com.ss.android.ugc.aweme.lite"
DISMISS_LABELS = ["关闭", "取消", "稍后再说", "以后再说", "暂不", "暂不开启", "我知道了"]
AD_COUNTDOWN_RE = re.compile(r"([0-9]+)秒后可领(?:取)?奖励")

USAGE = """用法
  python3 scripts/douyin_rewards.py --help          显示帮助
  python3 scripts/douyin_rewards.py --inspect       只检查当前手机页面
  python3 scripts/douyin_rewards.py --image FILE    只识别本地截图
  python3 scripts/douyin_rewards.py --check-ollama  用纯色测试图检查 Ollama，手机无需连接

执行任务
  python3 scripts/douyin_rewards.py --run           依次运行看广告赚金币、连续看视频（限时）
  python3 scripts/douyin_rewards.py --run ad        看广告赚金币
  python3 scripts/douyin_rewards.py --run shop      逛街赚钱，来回滚动并核对一次任务进度
  python3 scripts/douyin_rewards.py --task full     循环执行开宝箱得金币、看广告赚金币、逛街赚钱
  python3 scripts/douyin_rewards.py --task chest    开宝箱，金币数字稳定后看广告并处理续看奖励
  python3 scripts/douyin_rewards.py --run video     连续看视频赚金币，完成当前档位后停止
  python3 scripts/douyin_rewards.py --run target-video  连续刷指定视频赚金币，每批 3 条，按页面提示结算
  python3 scripts/douyin_rewards.py --run daily     连续签到、天天领金币、7天签到、天天预约领金币、每天锤一下

实跑时请保持手机解锁，使用已授权的 USB 调试或无线调试连接。看视频最多尝试解锁并领取下一档。
单独执行视频任务时，遇到应用休息提醒会点击「忽略提醒」后继续。
单独执行视频任务时，视频页识别失败会返回任务页同步进度，尝试重进一次。
连续看视频读取当前档位的实时进度，停滞时滑动，并返回任务卡核对解锁。
看广告在确认额外奖励至少 100 金币时续看，逛街持续核对倒计时和累计结算。
指定视频按计奖状态换下一条，遇到继续领金币提示时尝试续看一次。
如连接多部设备，用 ANDROID_SERIAL 选择目标设备。
AI 使用脚本旁 .env 中的 DROIDFLEET_MODEL 和 DROIDFLEET_OLLAMA_URL，支持本机或私有局域网地址。
环境变量可临时覆盖 .env。
运行日志使用北京时间，金币字段显示最近一次从任务页读到的余额。
每日任务按应用内状态跳过已完成、无入口或要求认证、提交资料、开通服务的项目。
每日任务结束时汇总逐项结果和本轮金币净变化。
退出码 0 表示成功或只读检查完成，1 表示流程中止，2 表示有任务未确认完成。"""


class RunError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class CommandFailure(Exception):
    def __init__(self, program: str, status: int, detail: str = "") -> None:
        super().__init__(f"{program} 执行失败（{status}）" + (f"：{detail}" if detail else ""))
        self.program = program
        self.status = status
        self.detail = detail


class AdbRecoveryExpired(RunError):
    """The selected device did not recover within its reconnect window."""


class ForegroundError(Exception):
    def __init__(self, package: Optional[str]) -> None:
        super().__init__(f"抖音极速版没有取得手机前台焦点（{package or '切换中'}）")
        self.package = package


class ScreenRecognitionError(Exception):
    def __init__(self, stage: str) -> None:
        super().__init__(f"{stage}：未识别到预期界面")
        self.stage = stage


class UnresolvedScreen(ScreenRecognitionError):
    """异常恢复结束后，当前页面仍需人工确认。"""

class DailyTaskSkipped(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TaskKind(str, Enum):
    ad = "ad"
    shop = "shop"
    video = "video"
    target_video = "target-video"

    @property
    def label(self) -> str:
        return {
            TaskKind.ad: "看广告赚金币",
            TaskKind.shop: "逛街赚钱",
            TaskKind.video: "连续看视频",
            TaskKind.target_video: "连续刷指定视频赚金币",
        }[self]

    @property
    def buttons(self) -> List[str]:
        return {
            TaskKind.ad: ["去领取", "去完成", "去观看", "看视频", "去看广告", "去看视频"],
            TaskKind.shop: ["去逛街", "去浏览", "立即逛街"],
            TaskKind.video: ["去看视频", "立即领取"],
            TaskKind.target_video: ["去领取"],
        }[self]


class DailyTask(str, Enum):
    sign_in = "连续签到"
    wallet = "天天领金币"
    week = "7天签到"
    reservation = "天天预约领金币"
    hammer = "每天锤一下"

    @property
    def entry_buttons(self) -> List[str]:
        return {
            DailyTask.sign_in: ["去签到"],
            DailyTask.wallet: ["去领取", "去完成", "领取", "去看看"],
            DailyTask.week: ["去领取"],
            DailyTask.reservation: ["去领取", "去预约", "去完成"],
            DailyTask.hammer: ["锤一下", "去锤", "去完成"],
        }[self]


def matches(text: str, pattern: str) -> bool:
    return re.search(pattern, text) is not None


VIDEO_TIER_FRACTION = re.compile(r"([0-9]+)\s*[/／]\s*([0-9]+)")


def _parse_video_tier_count(text: str) -> tuple[int, int] | None:
    readings = VIDEO_TIER_FRACTION.findall(text)
    if len(readings) != 1 or any(len(part) > 4 for part in readings[0]):
        return None
    current, goal = map(int, readings[0])
    return (current, goal) if 0 <= current <= goal and goal > 0 else None


@dataclass(frozen=True)
class ScreenText:
    """OCR 识别到的一行文字，坐标归一化且以截图左上角为原点。"""

    text: str
    bounds: Tuple[float, float, float, float]  # x, y, 宽, 高

    @property
    def x(self) -> float:
        return self.bounds[0] + self.bounds[2] / 2

    @property
    def y(self) -> float:
        return self.bounds[1] + self.bounds[3] / 2

    @property
    def min_x(self) -> float:
        return self.bounds[0]

    @property
    def min_y(self) -> float:
        return self.bounds[1]

    @property
    def max_x(self) -> float:
        return self.bounds[0] + self.bounds[2]

    @property
    def max_y(self) -> float:
        return self.bounds[1] + self.bounds[3]

    def pixel_bounds(self, width: int, height: int) -> Tuple[float, float, float, float]:
        return (self.min_x * width, self.min_y * height, self.max_x * width, self.max_y * height)


_BEIJING = timezone(timedelta(hours=8))


def _timestamp() -> str:
    return datetime.now(_BEIJING).strftime("%Y-%m-%d %H:%M:%S")


class TaskLog:
    def __init__(self) -> None:
        self.task: Optional[TaskKind] = None
        self.label: Optional[str] = None
        self.balance: Optional[int] = None
        self.progress: Optional[str] = None

    def begin(self, task: Optional[TaskKind], label: Optional[str] = None) -> None:
        self.task = task
        self.label = label if label is not None else (task.label if task is not None else None)
        self.progress = None

    def observe(self, screen: "Screen", announce: bool = False) -> None:
        coins = screen.balance()
        if coins is not None:
            self.balance = coins
        value: Optional[str]
        if self.task == TaskKind.video:
            video = screen.video_progress()
            value = f"{video[0]}/{video[1]}" if video is not None else None
        elif self.task == TaskKind.shop:
            seconds = screen.shop_seconds()
            value = f"剩余 {seconds} 秒" if seconds is not None else screen.shopping_progress_text()
        elif self.task == TaskKind.ad:
            if screen.ad_finished():
                value = "广告页显示领取成功"
            else:
                badge = screen.ad_badge()
                value = badge.text if badge is not None else None
        else:
            value = None
        self.set_progress(value, announce=announce)

    def set_progress(self, value: Optional[str], announce: bool = True) -> None:
        if value is None or value == self.progress:
            return
        self.progress = value
        if announce:
            self.write()

    def credit(self, delta: int) -> None:
        self.write(f"确认到账 +{delta} 金币")
        task = DOUYIN_TASKS.get(self.task.value) if self.task is not None else None
        progress.coin_event(task[0] if task else self.label, delta)

    def write(
        self,
        message: Optional[str] = None,
        warning: bool = False,
        to: Optional[Any] = None,
    ) -> None:
        detail = " ".join(message.splitlines()) if message is not None else "进度"
        extra = f"进度[{self.progress}]" if self.progress else None
        if warning:
            extra = (extra + " " if extra else "") + "告警"
        line = progress.format_line(
            progress.APP_DOUYIN,
            self.label or "赚钱任务",
            detail,
            coins=self.balance,
            extra=extra,
        )
        try:
            from droidfleet import log as run_log

            run_log.message("task", line, level="warn" if warning else "info",
                            to=to if to is not None else sys.stdout, line=line, warning=warning,
                            coins=self.balance, progress=self.progress, task=self.label)
        except Exception:
            print(line, file=to if to is not None else sys.stdout)


task_log = TaskLog()


def _ocr_helper(args: Sequence[str]) -> dict:
    started = time.monotonic()
    try:
        output = ocr.helper_output(args, timeout=15)
    except (AdbError, OSError) as error:
        raise RunError(str(error)) from error
    finally:
        try:
            from droidfleet import log as run_log

            run_log.event("ocr", mode=args[0], args=list(args[1:2]),
                          ms=int((time.monotonic() - started) * 1000))
        except Exception:
            pass
    try:
        return json.loads(output)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RunError(f"OCR 助手返回了无效数据：{error}") from error


def _format_number(value: float) -> str:
    return repr(float(value))


def _integral_rect(x: float, y: float, width: float, height: float) -> Tuple[float, float, float, float]:
    min_x = math.floor(x)
    min_y = math.floor(y)
    max_x = math.ceil(x + width)
    max_y = math.ceil(y + height)
    return (float(min_x), float(min_y), float(max_x - min_x), float(max_y - min_y))


def _payload_lines(payload: dict) -> List[ScreenText]:
    return [ScreenText(text, bounds) for text, bounds in ocr.text_boxes(payload)]


def _contains(outer: Tuple[float, float, float, float], inner: Tuple[float, float, float, float]) -> bool:
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and outer[0] + outer[2] >= inner[0] + inner[2]
            and outer[1] + outer[3] >= inner[1] + inner[3])


def _expanded_contains(
    bounds: Tuple[float, float, float, float],
    point: Tuple[float, float],
    dx: float,
    dy: float,
) -> bool:
    return (bounds[0] - dx <= point[0] <= bounds[0] + bounds[2] + dx
            and bounds[1] - dy <= point[1] <= bounds[1] + bounds[3] + dy)


class Screen:
    def __init__(self, png: bytes) -> None:
        self.png = png
        self._gray_cache: dict[tuple[int, Tuple[float, float, float, float]], List[int] | None] = {}
        self._folder = tempfile.TemporaryDirectory(prefix="droidfleet-douyin-")
        path = Path(self._folder.name) / "screen.png"
        self.path = str(path)
        try:
            path.write_bytes(png)
            payload = _ocr_helper(["ocr", self.path])
            self.width, self.height = ocr.image_size(payload)
            self.lines = _payload_lines(payload)
        except BaseException:
            self._folder.cleanup()
            raise

    # ---- 像素采样 -------------------------------------------------------

    def gray(self, bounds: Tuple[float, float, float, float], size: int = 24) -> Optional[List[int]]:
        key = (size, bounds)
        if key in self._gray_cache:
            return self._gray_cache[key]
        spec = ",".join(_format_number(value) for value in bounds)
        payload = _ocr_helper(["probe", self.path, str(size), spec])
        patch = payload["patches"][0]
        value = [int(item) for item in patch] if patch is not None else None
        self._gray_cache[key] = value
        return value

    def shopping_badge_text(self) -> Optional[ScreenText]:
        if self.task_page():
            return None
        hits = [line for line in self.lines if 0.80 <= line.x <= 0.95 and 0.73 <= line.y <= 0.81
                and re.fullmatch(r"\d{1,3}秒", line.text.strip())]
        if len(hits) == 1:
            return hits[0]
        rect = _integral_rect(0.81 * self.width, 0.749 * self.height, 0.11 * self.width, 0.041 * self.height)
        try:
            payload = _ocr_helper(["crop", self.path, *(_format_number(value) for value in rect)])
        except (RunError, OSError, ValueError, subprocess.SubprocessError):
            return None
        lines = _payload_lines(payload)
        return next((line for line in lines if matches(line.text, "^[0-9]{1,3}秒$")), None)

    def read_shopping_badge(self) -> Optional[int]:
        badge = self.shopping_badge_text()
        if badge is None:
            return None
        try:
            return int(badge.text.strip()[:-1])
        except ValueError:
            return None

    # ---- 任务页 ---------------------------------------------------------

    @property
    def return_to_top(self) -> Optional[ScreenText]:
        return next((line for line in self.lines if line.text == "返回顶部" and line.y < 0.12 and line.x > 0.7), None)

    def task_page(self) -> bool:
        if any(line.text == "赚钱任务" and line.y < 0.12 for line in self.lines):
            return True
        return self.return_to_top is not None and self._task_coin_header() is not None

    def _task_coin_header(self) -> Optional[ScreenText]:
        # Windows OCR 会把左上角返回箭头粘进「金币收益」，允许前缀符号
        return next(
            (line for line in self.lines
             if line.x < 0.5 and line.y < 0.15
             and matches(line.text.lstrip("〈<‹＜ "), "^金[币市]收益")),
            None,
        )

    def balance(self) -> Optional[int]:
        if getattr(self, "_balance_checked", False):
            return getattr(self, "_balance_value", None)
        self._balance_checked = True
        self._balance_value = self._read_balance()
        return self._balance_value

    def _read_balance(self) -> Optional[int]:
        if not self.task_page():
            return None
        header = self._task_coin_header()
        if header is None:
            return None
        text = header.text.lstrip("〈<‹＜ ")
        direct = re.search(r"金[币市]收益[:：]?\s*([0-9]+)", text)
        if direct is not None:
            return int(direct.group(1))
        line = next(
            (item for item in self.lines
             if item.x < 0.4 and 0.13 <= item.y <= 0.20 and matches(item.text, "^[0-9]+$")),
            None,
        )
        if line is not None:
            try:
                return int(line.text)
            except ValueError:
                return None
        # 中文 OCR 常常整段漏读彩色大号数字（例如余额只有两位数时），
        # 裁出金币数字区域，用英文引擎专门再读一次
        try:
            rect = _integral_rect(
                0.01 * self.width,
                (header.y - 0.015) * self.height,
                0.45 * self.width,
                0.10 * self.height,
            )
            payload = _ocr_helper(["num", self.path, *(_format_number(value) for value in rect)])
        except RunError:
            return None
        for item in _payload_lines(payload):
            candidate = item.text.strip()
            if item.x < 0.40 and re.fullmatch(r"[0-9]{1,9}", candidate):
                return int(candidate)
        return None

    def shopping_progress_text(self) -> Optional[str]:
        if not self.task_page():
            return None
        row = self.task_row(TaskKind.shop)
        if row is None:
            return None
        found = next(
            (line for line in self.lines
             if line.x < 0.65 and line.y >= row.y and line.y - row.y < 0.09
             and matches(line.text, r"完成\s*[0-9]+\s*[/／]\s*[0-9]+\s*次")),
            None,
        )
        return found.text if found is not None else None

    def shopping_progress(self) -> Optional[int]:
        text = self.shopping_progress_text()
        if text is None:
            return None
        match = re.search(r"完成\s*(\d+)\s*[/／]", text)
        try:
            return int(match[1]) if match else None
        except ValueError:
            return None

    def video_progress(self) -> Optional[Tuple[int, int]]:
        if not self.task_page():
            return None
        row = self.task_row(TaskKind.video)
        if row is None:
            return None
        markers = self._video_tier_markers(row, self.lines)
        if (current := self._read_video_tier(row, self.lines, markers)) is not None:
            return current

        frame = ocr.Screen(self.png, self.width, self.height, [])
        bounds = (round(.04 * self.width), round((row.y + .024) * self.height),
                  round(.96 * self.width), round(min(1, row.y + .18) * self.height))
        cropped = ocr.read_crop(frame, bounds)
        lines = [ScreenText(line.text, (line.min_x, line.min_y, line.w, line.h)) for line in cropped]
        return self._read_video_tier(row, lines, markers or self._video_tier_markers(row, lines))

    @staticmethod
    def _video_tier_markers(row: ScreenText, lines: Sequence[ScreenText]) -> list[ScreenText]:
        return [line for line in lines if .06 <= line.x <= .94 and .045 < line.y - row.y < .18
                and re.fullmatch(r"解[锁鎖]中", re.sub(r"\s+", "", line.text))]

    def _read_video_tier(self, row: ScreenText, lines: Sequence[ScreenText],
                         markers: Sequence[ScreenText]) -> tuple[int, int] | None:
        ratios = [line for line in lines if .05 <= line.min_x <= .88 and .024 < line.y - row.y < .15
                  and VIDEO_TIER_FRACTION.search(line.text)]
        if len(markers) == 1:
            marker = markers[0]
            adjacent = [line for line in ratios if abs(line.x - marker.x) <= .06
                        and .008 < marker.y - line.y < .065 and line.bounds[2] <= .24]
            if len(adjacent) == 1 and (reading := _parse_video_tier_count(adjacent[0].text)) is not None:
                return reading
            # 只裁当前「解锁中」卡片的数字，避免把相邻档位拼进分母。
            return self._crop_video_progress(
                max(0.0, marker.x - .082), max(row.y + .024, marker.y - .061),
                min(1.0, marker.x + .082), marker.min_y,
            )
        if markers or len(ratios) != 1:
            return None
        ratio = ratios[0]
        if (reading := _parse_video_tier_count(ratio.text)) is not None:
            return reading
        return self._crop_video_progress(max(0.0, ratio.min_x - .015), max(0.0, ratio.min_y - .010),
                                         min(1.0, ratio.min_x + .16), min(1.0, ratio.max_y + .010))

    def _crop_video_progress(self, left: float, top: float, right: float, bottom: float) -> tuple[int, int] | None:
        if not (left < right and top < bottom):
            return None
        try:
            rect = _integral_rect(left * self.width, top * self.height,
                                  (right - left) * self.width, (bottom - top) * self.height)
            payload = _ocr_helper(["num", self.path, *(_format_number(value) for value in rect)])
            readings = {count for item in _payload_lines(payload)
                        if (count := _parse_video_tier_count(item.text)) is not None}
        except (RunError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return None
        return readings.pop() if len(readings) == 1 else None

    def earning_tab(self) -> Optional[ScreenText]:
        left = any(
            line.text in ("首页", "首页朋友") and line.min_x < 0.15 and line.x < 0.30 and 0.88 <= line.y <= 0.95
            for line in self.lines
        )
        right = any(
            line.text.startswith("消息") and line.x > 0.60 and 0.88 <= line.y <= 0.95
            for line in self.lines
        )
        if not (left and right):
            return None
        return next(
            (line for line in self.lines
             if line.text == "赚钱" and 0.38 <= line.x <= 0.62 and 0.86 <= line.y <= 0.95),
            None,
        )

    def on_video_feed(self) -> bool:
        """推荐视频页：底部有「首页/朋友/消息」，中间的「赚钱」是红底图标 OCR 读不到。"""
        if self.daily_text(r"^全屏观看$", y=(0.45, 0.75)) is not None:
            return True
        # Windows OCR 在深色视频上很不稳定：有时只认出「首页」，有时只认出「朋友」。
        # 底部这一排 tab 只要认出任意一个，就按推荐视频页处理。
        tab_labels = {"首页", "朋友", "同城", "赚钱", "消息", "我"}
        for line in self.lines:
            if not (0.88 <= line.y <= 0.95 and 0.02 <= line.x <= 0.98):
                continue
            if line.min_x < .15 and line.x < .30 and re.fullmatch(r"首页\s*朋友", line.text.strip()):
                return True
            label = line.text[:2] if line.text.startswith("消息") else line.text
            if label in tab_labels:
                return True
        # 背景变化时两侧标签都可能漏读，独立核验底部红色图标内的「赚钱」。
        return _earning_tab_icon(self) is not None

    def _packet_progress(self) -> int | None:
        """新版右侧圆框内，金色计数紧贴红色红包上缘。"""
        if not self.png or self.width >= self.height:
            return None
        from io import BytesIO

        try:
            from PIL import Image, ImageOps

            left, right = round(.85 * self.width), round(.94 * self.width)
            with Image.open(BytesIO(self.png)) as image:
                packet = image.crop((left, round(.267 * self.height), right, round(.305 * self.height))).convert("RGB")
                red = sum(r >= 200 and g < 100 and b < 125 for r, g, b in packet.get_flattened_data())
                if red < .30 * packet.width * packet.height:
                    return None
                band = image.crop((left, round(.251 * self.height), right, round(.271 * self.height))).convert("RGB")
            mask = Image.new("L", band.size)
            mask.putdata([0 if r > 205 and g > 185 and 10 < r - g < 45 and r - b > 45 else 255
                          for r, g, b in band.get_flattened_data()])
            if not mask.histogram()[0]:
                return None
            scale = 64 / mask.height
            large = mask.resize((round(mask.width * scale), 64), Image.Resampling.LANCZOS)
            with tempfile.TemporaryDirectory(prefix="droidfleet-ocr-") as folder:
                path = Path(folder) / "counter.png"
                ImageOps.expand(large, border=22, fill=255).save(path)
                lines = _payload_lines(_ocr_helper(["ocr", str(path)]))
            if len(lines) == 1 and re.fullmatch(r"[0-9]{1,4}", lines[0].text):
                return int(lines[0].text)
        except (ImportError, RunError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
        return None

    def feed_progress(self) -> Optional[int]:
        if self.task_page() or not (self.earning_tab() is not None or self.on_video_feed()):
            return None
        if (count := self._packet_progress()) is not None:
            return count
        line = next(
            (item for item in self.lines
             if matches(item.text, "^[0-9]{1,4}$")
             and ((0.06 <= item.x <= 0.15 and 0.16 <= item.y <= 0.20)     # 旧版左上角计数
                  or (0.86 <= item.x <= 0.94 and 0.158 <= item.y <= 0.199))),
            None,
        )
        if line is None:
            try:
                rect = _integral_rect(.852 * self.width, .158 * self.height, .088 * self.width, .040 * self.height)
                readings = {int(item.text) for item in _payload_lines(
                    _ocr_helper(["num", self.path, *(_format_number(v) for v in rect)]))
                            if re.fullmatch(r"[0-9]{1,4}", item.text)}
                return readings.pop() if len(readings) == 1 else None
            except (RunError, OSError, ValueError, subprocess.SubprocessError):
                return None
        try:
            return int(line.text)
        except ValueError:
            return None

    # ---- 指定视频 -------------------------------------------------------

    def target_video_back(self) -> Optional[ScreenText]:
        return next(
            (line for line in self.lines
             if line.text == "返回" and line.x < 0.25 and 0.035 <= line.y <= 0.11),
            None,
        )

    def target_video_badge(self) -> Optional[ScreenText]:
        if self.task_page():
            return None
        badge = next(
            (line for line in self.lines
             if line.x > 0.75 and 0.12 <= line.y <= 0.24
             and ("赚钱中" in line.text or "已暂停" in line.text)),
            None,
        )
        if badge is None:
            return None
        # OCR 常把「2186 金币 已暂停」粘成一行，统一成状态文案给上层比较
        state = "赚钱中" if "赚钱中" in badge.text else "已暂停"
        badge = ScreenText(state, badge.bounds)
        has_reward_label = any(
            line.x > 0.79 and 0.13 <= line.y <= 0.29
            and (line.text == "金币" or matches(line.text, "^观看[0-9]{1,3}秒$"))
            for line in self.lines
        )
        return badge if self.target_video_back() is not None or has_reward_label else None

    def target_video_watch_seconds(self) -> Optional[int]:
        if self.target_video_badge() is None:
            return None
        line = next(
            (item for item in self.lines
             if item.x > 0.79 and 0.20 <= item.y <= 0.29 and matches(item.text, "^观看[0-9]{1,3}秒$")),
            None,
        )
        if line is None:
            return None
        try:
            return int(line.text[2:-1])
        except ValueError:
            return None

    def target_video_coins(self) -> Optional[int]:
        badge = self.target_video_badge()
        if badge is None:
            return None
        unit = next(
            (line for line in self.lines
             if line.text == "金币" and abs(line.x - badge.x) < 0.07
             and 0.004 <= badge.y - line.y <= 0.045),
            None,
        )
        if unit is None:
            return None
        value = next(
            (line for line in self.lines
             if abs(line.x - unit.x) < 0.07 and 0.003 <= unit.y - line.y <= 0.035
             and matches(line.text, "^[0-9]+$")),
            None,
        )
        if value is None:
            return None
        try:
            return int(value.text)
        except ValueError:
            return None

    def target_video_offer(self) -> Optional[Tuple[ScreenText, int]]:
        title = next(
            (line for line in self.lines
             if matches(line.text, "^再看[0-9]{1,2}秒最高可得") and 0.30 <= line.y <= 0.50),
            None,
        )
        if title is None:
            return None
        digits = re.match(r"[0-9]+", title.text[2:])
        if digits is None:
            return None
        try:
            seconds = int(digits.group(0))
        except ValueError:
            return None
        if not (0 < seconds <= 60):
            return None
        button = next(
            (line for line in self.lines
             if line.text == "继续领金币" and 0.32 <= line.x <= 0.68 and 0.45 <= line.y <= 0.66),
            None,
        )
        if button is None:
            return None
        keep_watching = any(
            line.text == "坚持退出" and 0.32 <= line.x <= 0.68 and 0.53 <= line.y <= 0.74
            for line in self.lines
        )
        if not keep_watching:
            return None
        return (button, seconds)

    # ---- 通用状态 -------------------------------------------------------

    def rest_reminder(self) -> bool:
        return any("已到达你设置的休息时间" in line.text for line in self.lines)

    def video_reward(self) -> bool:
        return any("恭喜获得看视频奖励" in line.text for line in self.lines)

    def shopping_task_panel(self) -> bool:
        return (any("任务面板" in line.text for line in self.lines)
                and any("逛街得奖励" in line.text for line in self.lines))

    def _shopping_panel_row(self) -> Optional[ScreenText]:
        # OCR 可能把标题两侧的装饰点合并为「嘰任务面板」。
        title = _confirmed_button(self, r".{0,3}任务面板.{0,3}", x=(.32, .68), y=(.25, .76))
        if title is None:
            return None
        return _confirmed_button(self, "逛街得奖励", x=(.07, .48), y=(title.y + .035, title.y + .16))

    def shopping_done_panel(self) -> bool:
        row = self._shopping_panel_row()
        return row is not None and _confirmed_button(
            self, "已完成", x=(.67, .96), y=(row.y - .02, row.y + .042)) is not None

    def shopping_zero_button(self) -> Optional[ScreenText]:
        row = self._shopping_panel_row()
        if (row is None or self.task_page() or self.shopping_done_panel() or _accumulated_reward(self)
                or self.ad_badge() or _ad_offer_present(self) or self.rest_reminder()
                or self.network_error() or self.reward_rejected()):
            return None
        detail = _confirmed_button(self, r"再看\s*\d{1,3}\s*秒可领取?\s*[\d,，]+\s*金[币市]",
                                   x=(.08, .58), y=(row.y + .008, row.y + .055))
        if detail is None or not re.match(r"再看\s*0{1,3}\s*秒", detail.text.strip()):
            return None
        return _confirmed_button(self, "去浏览", x=(.67, .96), y=(row.y - .02, row.y + .042))

    def shopping_popup_suspected(self) -> bool:
        # 逛街卡片的广告正文也会写「每日签到领…」，只识别弹窗区域里的完整文案。
        return (self.shopping_task_panel() or self.rest_reminder() or _ad_offer_present(self)
                or any(0.26 <= line.x <= 0.74 and 0.22 <= line.y <= 0.82 and (
                    line.text.strip() in DISMISS_LABELS
                    or re.fullmatch(r"(?:连续)?签到领(?:取)?(?:\d{1,7})?(?:金币|现金|红包)|连续签到赚大钱",
                                    re.sub(r"\s+", "", line.text))) for line in self.lines))

    def shopping_network_error(self) -> bool:
        return any(0.25 <= line.x <= 0.75 and 0.38 <= line.y <= 0.62
                   and re.fullmatch(r"网络错误[，,]?请检查并重新进入页面[。.]?", re.sub(r"\s+", "", line.text))
                   for line in self.lines)

    def ad_badge(self) -> Optional[ScreenText]:
        return next(
            (line for line in self.lines
             if line.x > 0.58 and line.y < 0.12
             and ("领取成功" in line.text or AD_COUNTDOWN_RE.search(line.text))),
            None,
        )

    def ad_seconds(self) -> Optional[int]:
        badge = self.ad_badge()
        if badge is None or "领取成功" in badge.text:
            return None
        countdown = AD_COUNTDOWN_RE.search(badge.text)
        return int(countdown.group(1)) if countdown is not None else None

    def ad_finished(self) -> bool:
        badge = self.ad_badge()
        return badge is not None and "领取成功" in badge.text

    def ad_countdown(self) -> bool:
        return self.ad_badge() is not None and not self.ad_finished()

    def ad_exit_button(self) -> Optional[ScreenText]:
        if not self.ad_finished():
            return None
        if not any("再看一个视频额外获得" in line.text for line in self.lines):
            return None
        return next(
            (line for line in self.lines
             if line.text == "坚持退出" and 0.35 <= line.x <= 0.65 and 0.50 <= line.y <= 0.73),
            None,
        )

    def reward_rejected(self) -> bool:
        # 只认弹窗中的短提示。广告正文里的「金币溜走」不能当成结算失败。
        return any(
            0.22 <= line.x <= 0.78 and 0.28 <= line.y <= 0.72
            and re.fullmatch(
                r".{0,4}金币[溜滑流]走了?.{0,4}",
                re.sub(r"[\s，,。.!！？?~～]", "", line.text),
            )
            for line in self.lines
        )

    def shop_seconds(self) -> Optional[int]:
        if self.task_page():
            return None
        if not (self.shopping_header() or self.shopping_products()):
            return None
        timer = next(
            (line for line in self.lines
             if line.x > 0.78 and 0.68 <= line.y <= 0.85 and matches(line.text, "^[0-9]{1,3}秒$")),
            None,
        )
        if timer is None:
            return None
        try:
            return int(timer.text[:-1])
        except ValueError:
            return None

    def shopping_header(self) -> bool:
        # 页眉艺术字常被读成「金市」「贝兼」。只认顶部标题，避免广告正文误判。
        return any(
            0.30 <= line.x <= 0.70 and 0.07 <= line.y <= 0.24
            and re.match(
                r"^逛街(?:得|赚)?金[币市]",
                re.sub(r"\s+", "", line.text).replace("贝兼", "得").replace("賺", "赚"),
            )
            for line in self.lines
        )

    def shopping_products(self) -> bool:
        return not self.task_page() and any(
            0.25 <= line.x <= 0.75 and 0.19 <= line.y <= 0.88
            and line.text.strip() in {"立即购买", "去观看", "点击查看", "即刻开启"} for line in self.lines
        )

    def shopping_page(self) -> bool:
        return not self.task_page() and (self.shopping_header() or self.shop_seconds() is not None)

    def shopping_ended(self) -> bool:
        return (self.shopping_done_panel() or self.network_error() or self.reward_rejected()
                or self.shop_seconds() == 0)

    def network_error(self) -> bool:
        return any("网络错误" in line.text for line in self.lines)

    def popup_suspected(self) -> bool:
        for line in self.lines:
            if not (0.14 <= line.y <= 0.91):
                continue
            if (line.text in DISMISS_LABELS or "签到领" in line.text
                    or "连续签到赚大钱" in line.text or line.text == "任务面板"):
                return True
        if self.task_page():
            for x in (0.23, 0.74):
                patch = self.gray((x, 0.050, 0.04, 0.012), 8)
                if patch is None or max(patch) >= 195:
                    return False
            return True
        badge = self.ad_badge()
        labels = [badge] if badge is not None else [line for line in self.lines if line.text == "立即购买"]
        if not labels:
            return False
        for label in labels:
            patch = self.gray(label.bounds)
            if patch is None or max(patch) >= 195:
                return False
        return True

    def task_row(self, task: TaskKind) -> Optional[ScreenText]:
        if not self.task_page():
            return None
        titles = {TaskKind.shop: r"^逛街(?:赚[钱銭]|[赚得领]金[币市])",
                  TaskKind.ad: r"^看广告(?:[赚得领]金[币市]|赚钱)"}
        pattern = titles.get(task, "^" + re.escape(task.label))
        rows = [line for line in self.lines if line.min_x < 0.60 and 0.13 <= line.y <= 0.89
                and re.match(pattern, re.sub(r"\s+", "", line.text).replace("贝兼", "赚").replace("賺", "赚"))]
        return rows[0] if len(rows) == 1 else None

    def button_for(self, task: TaskKind) -> Optional[ScreenText]:
        if not self.task_page() or self.popup_suspected():
            return None
        row = self.task_row(task)
        if row is None:
            return None
        if task == TaskKind.video:
            # 任务卡右上角的「立即领取」一次领掉已完成的档位，优先点它
            top_claim = [
                line for line in self.lines
                if line.text in ("立即领取",) and line.x > 0.74 and abs(line.y - row.y) < 0.05
            ]
            if len(top_claim) == 1:
                return top_claim[0]
            claims = [
                line for line in self.lines
                if line.text == "领取" and 0.05 <= line.x <= 0.76 and 0.07 <= line.y - row.y <= 0.16
            ]
            if len(claims) == 1:
                return claims[0]
        y_before, y_after = (-.027, .062) if task in (TaskKind.shop, TaskKind.ad) else (-.05, .05)
        chest = _chest_label(self.lines)
        found = [
            line for line in self.lines
            if line.x > 0.74 and y_before < line.y - row.y < y_after and line.text.strip() in task.buttons
            and (chest is None or line.max_x < chest.min_x - .03 or line.min_x > chest.max_x + .03
                 or line.max_y < chest.y - .085 or line.min_y > chest.y + .025)
        ]
        return found[0] if len(found) == 1 else None

    # ---- 每日任务页面 ---------------------------------------------------

    def daily_text(
        self,
        pattern: str,
        x: Tuple[float, float] = (0.0, 1.0),
        y: Tuple[float, float] = (0.0, 1.0),
    ) -> Optional[ScreenText]:
        return next(
            (line for line in self.lines
             if x[0] <= line.x <= x[1] and y[0] <= line.y <= y[1] and matches(line.text, pattern)),
            None,
        )

    def daily_sign_in_panel(self) -> bool:
        # 标题是艺术字，OCR 时好时坏；用面板里的固定文案兜底
        return (self.daily_text("连续签到赚大钱", y=(0.20, 0.45)) is not None
                or self.daily_text(r"^已经连续签到", y=(0.20, 0.60)) is not None
                or self.daily_text(r"^签到提醒$", y=(0.55, 0.75)) is not None)

    def daily_wallet_page(self) -> bool:
        return (self.daily_text("的钱包", y=(0.03, 0.09)) is not None
                and self.daily_text("^天天领金币$|^可得[0-9]+金[币市]领金币$", x=(0.05, 0.35), y=(0.09, 0.72)) is not None)

    def daily_wallet_card(self) -> Optional[ScreenText]:
        if not self.daily_wallet_page():
            return None
        return self.daily_text("^累计金[币市]收益", x=(0.05, 0.45), y=(0.13, 0.80))

    def daily_wallet_offer(self) -> Optional[Tuple[float, float]]:
        if not self.daily_wallet_page():
            return None
        offer = self.daily_text("查看取现额度领奖励", y=(0.30, 0.45))
        if offer is not None:
            # 钱包页的任务行右侧有「去查看」，这是正常列表；只有浮层才需要关闭
            row_button = any(
                line.text in ("去查看", "去领取", "去完成")
                and line.x > 0.74 and abs(line.y - offer.y) < 0.06
                for line in self.lines
            )
            if not row_button:
                return (0.50, 0.69)
        if self.daily_text("乘车码开通福利", y=(0.28, 0.63)) is not None:
            return (0.069, 0.431)
        return None

    def daily_week_page(self) -> bool:
        return (self.daily_text("每日攒[金全]币", y=(0.06, 0.22)) is not None
                and self.daily_text("领今日金币", y=(0.44, 0.68)) is not None)

    def daily_week_receipt(self) -> bool:
        return (self.daily_text("今日金币奖励", y=(0.17, 0.74)) is not None
                and self.daily_text("已到[账帐]", y=(0.17, 0.74)) is not None
                and (self.daily_week_page() or self.daily_text("^查看奖励$", y=(0.33, 0.85)) is not None))

    def daily_reservation_page(self) -> bool:
        return self.daily_text("^天天预约领金币$", y=(0.07, 0.38)) is not None

    def daily_reservation_gift(self) -> bool:
        # 任务页上会随任务弹出「恭喜获得预约礼包 / 今日预约 明日领奖」浮层。
        # 标题是艺术字，OCR 只能读出「侦约礼包」这类残字，按钮也常读不到，
        # 所以用「预约/礼包残字 + 页面变暗 + 固定位置确实有 ×」三重确认。
        if not self.popup_suspected():
            return False
        hint = (self.daily_text(r"预约|礼包", x=(0.15, 0.85), y=(0.22, 0.45)) is not None
                or self.daily_text(r"^[0-9]+金币$", x=(0.38, 0.62), y=(0.46, 0.64)) is not None)
        return hint and close_icon((0.502, 0.769), self) is not None

    def daily_reservation_booked(self) -> bool:
        return (self.daily_reservation_page()
                and self.daily_text(
                    "^恭喜预约成功$|^已预约[，,:：]?(明日|[0-9]{1,2}[:：][0-9]{2}[:：][0-9]{2}后可领)",
                    y=(0.33, 0.83)) is not None)

    def daily_reservation_button(self) -> Optional[ScreenText]:
        if not self.daily_reservation_page():
            return None
        if self.daily_text("^今日预约[，,]?明日可领", x=(0.25, 0.75), y=(0.40, 0.86)) is None:
            return None
        return self.daily_text("^立即预约领取$", x=(0.25, 0.75), y=(0.36, 0.86))

    def daily_reservation_claim(self) -> Optional[ScreenText]:
        if not self.daily_reservation_page():
            return None
        if self.daily_reservation_booked() or self.daily_reservation_button() is not None:
            return None
        if self.daily_text("^已预约[，,]?(今日可领|24点前可领)", x=(0.25, 0.75), y=(0.47, 0.88)) is None:
            return None
        return self.daily_text("^直接领", x=(0.30, 0.70), y=(0.40, 0.85))

    def daily_reservation_receipt(self) -> bool:
        return (self.daily_reservation_page()
                and self.daily_text("^(金币领取成功|领取金币成功|领取成功|恭喜.*获得.*金币)",
                                    x=(0.25, 0.75), y=(0.19, 0.65)) is not None
                and self.daily_text("^(继续预约明日金币|开心收下)$", x=(0.25, 0.75), y=(0.35, 0.88)) is not None)

    def daily_hammer_page(self) -> bool:
        return self.daily_text("^每天锤一下$", y=(0.05, 0.36)) is not None

    def daily_hammer_reminder(self) -> bool:
        return self.daily_hammer_page() and self.daily_text("每天都来锤哦", y=(0.22, 0.40)) is not None

    def daily_blocked_reason(self) -> Optional[str]:
        if self.task_page() and not self.popup_suspected():
            return None
        sensitive = (
            "实名认证|身份认证|实名验证|人脸(识别|核验|认证)|身份信息核验|身份验证|"
            "上传(本人|您的)?(身份|证件|资料|材料|个人)|提交(资料|材料)|填写(个人|身份|实名|资料)|拍摄身份证"
        )
        gate = (
            "^(?:(?:请先|请|需先|需要|需|先|完成|进行|去|开始|立即|前往|继续))*(?:" + sensitive + ")|"
            "^(领取前|为保障).*(?:" + sensitive + ")"
        )
        in_wallet = self.daily_wallet_page()
        asks_for_identity = False
        for line in self.lines:
            if not (0.035 <= line.y <= 0.92 and matches(line.text, gate)):
                continue
            if (in_wallet and line.y < 0.095 and 0.35 <= line.x <= 0.60
                    and matches(line.text, "^请上传证件照片[〉＞>❯]$")):
                continue
            asks_for_identity = True
            break
        if asks_for_identity or self.daily_text(
            "^请输入(真实姓名|姓名|身份证号|证件号码|银行卡号|短信验证码)|^身份证(人像面|国徽面|正面|反面)"
        ) is not None:
            return "需实名认证、核验身份或提交资料"
        risky = (self.daily_text(
            "^((同意并|确认)(开通|授权|申请|借款|支付)|征信授权|绑定银行卡|立即开通(抖音月付|乘车码))"
        ) is not None) or (self.daily_text(
            "^(申请贷款|申请信用卡|开通抖音月付|借款申请|提现|银行卡管理)$", x=(0.25, 0.75), y=(0.03, 0.17)
        ) is not None)
        if not self.task_page() and self.daily_wallet_offer() is None and risky:
            return "涉及开通、授权、金融或提现操作"
        binding = re.compile(
            r"(?:去|立即|马上|先)?(?:绑定|关联)(?:银行卡|信用卡|储蓄卡|借记卡|手机号|账号|账户|支付|抖音号)?"
            r"|(?:上传|拍摄|提交|填写|认证|验证|核验).{0,6}(?:驾照|驾驶证|行驶证|身份证|证件|银行卡|信用卡|车牌|车辆信息)"
            r"|(?:驾照|驾驶证|行驶证|车牌|车辆信息|银行卡|信用卡|储蓄卡|借记卡|卡号).{0,4}(?:认证|绑定|验证|上传|核验)"
            r"|驾照|驾驶证|行驶证"
            r"|^(?:绑定银行卡|添加银行卡|上传证件|上传驾照|去认证|去绑定|立即绑定)$"
        )
        binding_hit = any(
            0.035 <= line.y <= 0.92 and binding.search(line.text) is not None
            for line in self.lines
        )
        if not self.task_page() and self.daily_wallet_offer() is None and binding_hit:
            return "涉及绑定、银行卡或驾照等任务"
        return None

    def daily_entry(self, task: DailyTask) -> Optional[Tuple[Optional[ScreenText], Optional[str]]]:
        if not self.task_page() or self.popup_suspected():
            return None
        if task == DailyTask.sign_in:
            title = "^(签到|连续签到)(?:[¥￥]?[0-9]+)?$|^已连续签到[0-9]+天$"
            completed = "^(今日已签到|已签到)"
        elif task == DailyTask.wallet:
            title = "^天天领金币"
            completed = "今日已领|明日再领|明日签到立即领"
        elif task == DailyTask.week:
            title = "^7天签到"
            completed = "今日已领|明日再来"
        elif task == DailyTask.reservation:
            title = "^(天天预约领金币|预约领金币|明日0点领金币|领金币$)"
            completed = "已预约[，,]?(明日|[0-9]{1,2}[:：][0-9]{2}[:：][0-9]{2}后可领)"
        else:
            title = "^(每天锤一下|今日[未已]锤)"
            completed = "今日已锤"
        row = self.daily_text(title, x=(0.0, 0.66), y=(0.10, 0.76))
        if row is None:
            return None
        nearby = [line for line in self.lines if line.x <= 0.68 and 0.0 <= line.y - row.y <= 0.07]
        if (task == DailyTask.reservation and row.text == "领金币"
                and not any("已预约" in line.text and "24点前" in line.text for line in nearby)):
            return None
        if any(matches(line.text, "(需|请先|完成|需先).*(实名认证|身份认证|上传|人脸)|上传(证件|身份证|资料)")
               for line in nearby):
            return (None, "需认证或上传资料")
        status = next((line for line in nearby if matches(line.text, completed)), None)
        if status is not None:
            return (None, status.text)
        if task == DailyTask.reservation and any(
            line.x > 0.74 and abs(line.y - row.y) < 0.047 and line.text == "已预约"
            for line in self.lines
        ):
            return (None, "已预约")
        buttons = [
            line for line in self.lines
            if line.x > 0.74 and abs(line.y - row.y) < 0.047 and line.text in task.entry_buttons
        ]
        if len(buttons) != 1:
            return None
        return (buttons[0], None)


# ---- adb ----------------------------------------------------------------


def local_argv(executable: str, arguments: Sequence[str]) -> list[str]:
    """macOS/Linux 用 /usr/bin/env 在 PATH 里查命令；Windows 直接执行第一个参数。"""
    if sys.platform == "win32" and executable == "/usr/bin/env":
        return list(arguments)
    return [executable, *arguments]


def command(executable: str, arguments: Sequence[str], input_data: Optional[bytes] = None,
            *, timeout: float | None = None) -> bytes:
    argv = local_argv(executable, arguments)
    try:
        completed = subprocess.run(
            argv,
            input=input_data,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as error:
        raise RunError(f"找不到可执行文件：{executable}") from error
    if completed.returncode != 0:
        program = arguments[0] if executable == "/usr/bin/env" and arguments else os.path.basename(executable)
        detail = (completed.stderr or completed.stdout).decode("utf-8", "replace").strip()[:500]
        raise CommandFailure(program, completed.returncode, detail)
    return completed.stdout


def device_serial() -> Optional[str]:
    return os.environ.get("ADB_SERIAL") or os.environ.get("ANDROID_SERIAL")


_ADB_FOCUS = ("shell", "dumpsys", "window", "displays")
_ADB_SCREENSHOT = ("exec-out", "screencap", "-p")
_ADB_READS = {_ADB_FOCUS, _ADB_SCREENSHOT, *screen_power.READS}


def _adb_command(serial: str | None, arguments: Sequence[str], timeout: float) -> bytes:
    selector = ["-s", serial] if serial else []
    return command("/usr/bin/env", ["adb", *selector, *arguments], timeout=timeout)


def _adb_read(serial: str | None, arguments: tuple[str, ...], timeout: float) -> bytes:
    output = _adb_command(serial, arguments, timeout)
    if not output.strip() or (arguments == _ADB_SCREENSHOT and not (
            output.startswith(b"\x89PNG\r\n\x1a\n") and output.endswith(b"IEND\xaeB`\x82"))):
        raise CommandFailure("adb", 1, "error: closed (未收到完整的设备响应)")
    return output


def _reconnect_adb_read(serial: str, arguments: tuple[str, ...], error: BaseException) -> bytes:
    deadline = time.monotonic() + 60
    with progress.pause_countdown():
        while (remaining := deadline - time.monotonic()) > 0:
            progress.emit(progress.APP_DOUYIN, task_log.label, "ADB 连接中断，等待重连当前设备",
                          kind="adb.recovery.wait", remaining=math.ceil(remaining), level="warn")
            time.sleep(min(5, remaining))
            if ":" in serial and (remaining := deadline - time.monotonic()) > 0:
                try:
                    _adb_command(serial, ("connect", serial), min(3, remaining))
                except (subprocess.TimeoutExpired, CommandFailure):
                    pass
            if (remaining := deadline - time.monotonic()) <= 0:
                break
            try:
                output = _adb_read(serial, arguments, min(10, remaining))
            except subprocess.TimeoutExpired as failure:
                error = failure
            except CommandFailure as failure:
                if not is_adb_transport_failure(failure.detail):
                    raise
                error = failure
            else:
                progress.emit(progress.APP_DOUYIN, task_log.label, "ADB 已恢复，重新核对当前页面",
                              kind="adb.recovery.ok")
                return output
    raise AdbRecoveryExpired("ADB 连续 60 秒未恢复，已停止抖音任务") from error


def adb(*arguments: str) -> bytes:
    from droidfleet import log as run_log

    serial = device_serial()
    started = time.monotonic()
    reading = arguments in _ADB_READS
    timeout = 10 if reading else 20
    try:
        with progress.countdown(progress.APP_DOUYIN, task_log.label, "等待 ADB 响应", timeout):
            try:
                operation = _adb_read if reading else _adb_command
                output = operation(serial, arguments, timeout)
            except (subprocess.TimeoutExpired, CommandFailure) as error:
                if (not serial or not reading or (isinstance(error, CommandFailure)
                        and not is_adb_transport_failure(error.detail))):
                    raise
                output = _reconnect_adb_read(serial, arguments, error)
    except subprocess.TimeoutExpired as error:
        run_log.adb_result(args=list(arguments), returncode=124, reason="ADB 响应超时",
                           ms=int((time.monotonic() - started) * 1000))
        raise CommandFailure("adb 超时", 124) from error
    except CommandFailure as error:
        run_log.adb_result(args=list(arguments), returncode=error.status,
                           ms=int((time.monotonic() - started) * 1000), reason=str(error))
        raise
    except Exception as error:
        run_log.event("adb", level="error", args=list(arguments),
                      ms=int((time.monotonic() - started) * 1000), error=repr(error))
        raise
    run_log.adb_result(args=list(arguments), ms=int((time.monotonic() - started) * 1000),
                       bytes=len(output))
    return output


def _prepare_screen() -> None:
    screen_power.prepare_task(lambda cmd: adb("shell", cmd), task_log.write)


def phone_focus() -> Optional[str]:
    windows = adb(*_ADB_FOCUS).decode("utf-8", "replace")
    lines = windows.split("\n")
    start = next((index for index, line in enumerate(lines) if "Display: mDisplayId=0 " in line), None)
    if start is None:
        display = lines
    else:
        display = []
        for line in lines[start + 1:]:
            if "Display: mDisplayId=" in line:
                break
            display.append(line)
    return focused_component("\n".join(display)).partition("/")[0] or None


def check_foreground() -> None:
    package = phone_focus()
    for _ in range(5):
        if package == APP_PACKAGE:
            break
        pause(0.4)
        package = phone_focus()
    if package != APP_PACKAGE:
        raise ForegroundError(package)


def capture() -> Screen:
    check_foreground()
    png = adb(*_ADB_SCREENSHOT)
    try:
        return Screen(png)
    except (RunError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        decision = diagnose_with_countdown("OCR 无法读取当前页面", png)
        if decision is None or decision.action != "wait":
            raise UnresolvedScreen("OCR 无法读取当前页面") from error
        time.sleep(human_profile().poll_delay())
        check_foreground()
        return Screen(adb(*_ADB_SCREENSHOT))


def input_cmd(*arguments: str, system_dialog: bool = False) -> None:
    if arguments[0] == "keyevent":
        time.sleep(human_profile().pre_tap(quick=True))
    if not system_dialog:
        check_foreground()
    adb("shell", "input", *arguments)


@lru_cache(maxsize=1)
def human_profile() -> HumanProfile:
    return HumanProfile.new(app="douyin")


def tap_bounds(bounds: Tuple[float, float, float, float], on: Screen,
               text: str, *, quick: bool = False, system_dialog: bool = False) -> None:
    profile = human_profile()
    try:
        x, y = profile.tap_point(bounds, on.width, on.height)
    except ValueError as error:
        raise RunError(str(error)) from error
    input_cmd("tap", str(x), str(y), system_dialog=system_dialog)
    wait = profile.post_tap(quick=quick)
    run_log_event_tap(text, x, y, wait=wait)
    time.sleep(wait)


def tap(target: ScreenText, on: Screen, *, quick: bool = False,
        deadline: float | None = None,
        locate: Callable[[Screen], Optional[ScreenText]] | None = None,
        system_dialog: bool = False) -> Screen:
    from droidfleet import safety
    from droidfleet.rules import load_rules

    reason = safety.check(target.text, load_rules("douyin"))
    if reason is not None:
        from droidfleet import log as run_log

        run_log.event("safety.block", level="warn", text=target.text, reason=reason)
        raise RunError(f"安全规则拦截：{reason}")

    def identify(screen: Screen) -> Optional[Tuple[ScreenText, bool]]:
        if (screen.width, screen.height) != (on.width, on.height):
            return None
        if locate is None:
            matches = [line for line in screen.lines if line.text == target.text
                       and abs(line.x - target.x) <= max(0.015, target.bounds[2] / 2)
                       and abs(line.y - target.y) <= max(0.015, target.bounds[3] / 2)]
        else:
            candidate = locate(screen)
            matches = [candidate] if candidate is not None and candidate.text == target.text else []
        if len(matches) == 1:
            return (matches[0], screen.popup_suspected())
        return None

    def stable(first: Tuple[ScreenText, bool], second: Tuple[ScreenText, bool]) -> bool:
        a, popup_a = first
        b, popup_b = second
        return popup_a == popup_b and human_profile().same_bounds(
            a.pixel_bounds(on.width, on.height), b.pixel_bounds(on.width, on.height),
        )

    time.sleep(human_profile().pre_tap(quick=quick))
    read = _raw_screen if system_dialog else capture
    fresh = confirm_stable(human_profile(), on, read, identify, deadline=deadline, matches=stable)
    if fresh is None or fresh.popup_suspected() != on.popup_suspected():
        raise unknown(on, f"确认「{target.text}」的位置")
    verified = identify(fresh)
    if verified is None:
        raise unknown(fresh, f"重新定位「{target.text}」")
    target = verified[0]
    on = fresh
    tap_bounds(target.pixel_bounds(on.width, on.height), on, target.text,
               quick=quick, system_dialog=system_dialog)
    return on


def tap_text(line: "ScreenText", on: "Screen") -> None:
    """直接点 OCR 到的这一行，不做两次定位比对。

    领奖按钮（领取 / 立即领取）常因为弹窗、列表刷新导致两次 OCR 位置抖动，
    严格比对会误判成「未识别到预期界面」。
    """
    from droidfleet import safety
    from droidfleet.rules import load_rules

    reason = safety.check(line.text, load_rules("douyin"))
    if reason is not None:
        raise RunError(f"安全规则拦截：{reason}")
    tap_bounds(line.pixel_bounds(on.width, on.height), on, line.text)


def tap_close_icon(point: Tuple[float, float], screen: Screen,
                   ignoring_behind: Optional[str] = None, *, diagnosed: bool = False) -> None:
    # 重新确认 × 图标，只在检测到的图标中心附近的像素范围内取点。
    patch = control_patch(point, screen)
    original = screen.gray(patch)
    time.sleep(human_profile().pre_tap(quick=True))
    time.sleep(human_profile().stable_delay())
    fresh = capture()
    if (original is None or (fresh.width, fresh.height) != (screen.width, screen.height)
            or fresh.gray(patch) != original):
        raise unknown(fresh, "确认关闭图标的位置", diagnosed=diagnosed)
    verified = close_icon(point, fresh, ignoring_behind)
    if verified is None:
        raise unknown(fresh, "确认关闭图标的位置", diagnosed=diagnosed)
    radius = patch[2] * fresh.width * 2 / 48
    x, y = verified[0] * fresh.width, verified[1] * fresh.height
    tap_bounds((x - radius, y - radius, x + radius, y + radius), fresh, "×", quick=True)


def swipe(screen: Screen, *, down: bool, area: Tuple[float, float, float, float],
          distance: Tuple[float, float] | None = None) -> None:
    profile = human_profile()
    gesture = profile.swipe(screen.width, screen.height, down=down, area=area,
                            distance=distance)
    input_cmd("swipe", *(str(value) for value in gesture))
    time.sleep(profile.swipe_pause())


def pause(seconds: float) -> None:
    progress.wait(progress.APP_DOUYIN, task_log.label, "等待页面响应", human_profile().delay(seconds))


def pause_after_task(stage: str) -> None:
    """任务完成后先随机停留几秒，再按返回/退出（模拟注意力分散）。"""
    from droidfleet import log as run_log

    seconds = human_profile().after_task_delay()
    if seconds <= 0:
        return
    task_log.write(f"{stage}已完成，停留 {seconds:.1f} 秒后再退出")
    run_log.event("human.after_task", stage=stage, seconds=round(seconds, 2))
    progress.wait(progress.APP_DOUYIN, task_log.label, f"{stage}完成后停留", seconds)


def exit_after_task(screen: Screen, stage: str) -> None:
    """离开当前页：先点页面上的返回/退出控件，找不到再让本地 AI 指认，最后按返回键。"""
    from droidfleet import exits

    line = exits.find_exit(screen.lines)
    if line is not None:
        tap(line, screen)
        task_log.write(f"已点击「{line.text}」离开{stage}")
        return
    rules = human_profile().rules
    target = None
    if exits.ai_enabled(rules):
        target = exits.locate_with_ai("douyin", stage, screen.png, screen.lines, allow_blind=False)
    if target is not None and target.kind == "line":
        tap(target.line, screen)
        task_log.write(f"本地 AI 指认「{target.label}」，已完成点击")
        return
    task_log.write(f"没找到退出控件，按返回键离开{stage}", warning=True)
    input_cmd("keyevent", "KEYCODE_BACK")


def enter_task(page: Screen, kind: TaskKind, until: Callable[[Screen], bool], *,
               deadline: float | None = None) -> Screen:
    """可逆的任务导航。余额或任务卡变化时交给调用方继续识别。"""
    from droidfleet import log as run_log

    target = _task_button(page, kind)
    if target is None:
        raise unknown(page, f"定位{kind.label}入口")
    if deadline is not None and time.monotonic() >= deadline:
        return page
    start_coins = page.balance()
    progress = page.video_progress() if kind == TaskKind.video else page.shopping_progress()

    def classify(screen: Screen) -> Observation:
        if until(screen):
            return "success"
        if not screen.task_page():
            return "unknown"
        fresh = _task_button(screen, kind)
        current_progress = screen.video_progress() if kind == TaskKind.video else screen.shopping_progress()
        if (fresh is not None and fresh.text == target.text and not screen.reward_rejected()
                and (screen.width, screen.height) == (page.width, page.height)
                and human_profile().same_bounds(
                    fresh.pixel_bounds(screen.width, screen.height),
                    target.pixel_bounds(page.width, page.height),
                )
                and screen.balance() == start_coins and current_progress == progress):
            return "unchanged"
        return "unknown"

    def locate(screen: Screen) -> Optional[ScreenText]:
        return _task_button(screen, kind) if classify(screen) == "unchanged" else None

    try:
        tap(target, page, quick=True, deadline=deadline, locate=locate)
    except ScreenRecognitionError:
        # 领完奖后任务卡还在刷新，两次定位比对偶尔对不上；按新截图直接点一次
        fresh = capture()
        again = _task_button(fresh, kind)
        if again is None:
            raise
        tap_text(again, fresh)
    current, outcome = observe_tap(human_profile(), capture, classify, deadline=deadline)
    if outcome != "success" and current.task_page() and (deadline is None or time.monotonic() < deadline):
        fresh = _task_button(current, kind)
        if fresh is not None:
            # 列表轻微滚动会让按钮坐标变化，结果既不是成功也不是原位未动。
            reason = "task_page_unchanged" if outcome == "unchanged" else "task_page_still_open"
            run_log.event("tap.retry", text=fresh.text, reason=reason)
            if outcome == "unchanged":
                tap(fresh, current, quick=True, deadline=deadline, locate=locate)
            else:
                tap_text(fresh, current)
            current, outcome = observe_tap(human_profile(), capture, classify, deadline=deadline)
    run_log.event("tap.result", text=target.text, outcome=outcome)
    return current


# ---- Ollama -------------------------------------------------------------


def decode_ollama_decision(data: bytes) -> dict:
    return vars(decode_recovery(data))


def request_ollama_decision(settings: Tuple[str, str], image: bytes, prompt: str) -> dict:
    name, _ = settings

    def attempt(token_limit: int) -> dict:
        timeout = 90
        with progress.countdown(progress.APP_DOUYIN, task_log.label, "等待本地 AI 自检结果", timeout):
            return decode_ollama_decision(image_chat(settings, image, prompt, RECOVERY_SCHEMA,
                                                    token_limit=token_limit, timeout=timeout))

    try:
        return attempt(512)
    except OllamaFailure as error:
        if not error.retryable:
            raise
        task_log.write(f"Ollama（{name}）请求失败：{error.reason}，2 秒后重试一次", warning=True)
        pause(2)
        return attempt(1024)


def check_ollama() -> None:
    settings = model_settings()
    if settings is None:
        raise RunError("Ollama 已停用，DROIDFLEET_MODEL 为空")
    name, endpoint = settings
    print(f"检查 {name} · POST {endpoint}")
    sample = (
        "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAeklEQVR4nO3PUQkAIBTAwFfDVkY0qiH8"
        "OITBAtxm7fN1wwUNaEEDWtCAFjSgBQ1oQQNa0IAWNKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1oQQNa0IAW"
        "NKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1oQQNa0IAWPHYBKq+Q8Rg2IZEAAAAASUVORK5CYII="
    )
    import base64

    try:
        image = base64.b64decode(sample)
    except ValueError as error:
        raise RunError("无法读取 Ollama 自检图片") from error
    decision = request_ollama_decision(
        settings,
        image,
        "这是一张纯色测试图，没有弹窗。返回 action 为 manual，label 为空，x 和 y 为 0，\n"
        "reason 用一句简短中文描述图片。只输出 JSON。\n",
    )
    if decision["action"] != "manual":
        raise RunError("Ollama 返回了有效 JSON，但纯色测试图的判定异常")
    print("Ollama 自检通过 · HTTP 200 · 图片推理和操作 JSON 解析成功")


# ---- 弹窗处理 -----------------------------------------------------------


def control_patch(point: Tuple[float, float], on: Screen) -> Tuple[float, float, float, float]:
    width = 0.09
    height = width * on.width / on.height
    return (point[0] - width / 2, point[1] - height / 2, width, height)


def close_icon(
    near: Tuple[float, float],
    on: Screen,
    ignoring_behind: Optional[str] = None,
) -> Optional[Tuple[float, float]]:
    patch = control_patch(near, on)
    size = 48
    pixels = on.gray(patch, size)
    if pixels is None:
        return None

    def value(x: int, y: int) -> int:
        return pixels[y * size + x]

    best_contrast = 35
    center: Optional[Tuple[float, float]] = None
    for y in range(15, 33):
        for x in range(15, 33):
            for radius in (5, 7, 9):
                strokes = [value(x, y)]
                for offset in (radius, radius // 2):
                    strokes += [
                        value(x - offset, y - offset),
                        value(x + offset, y + offset),
                        value(x - offset, y + offset),
                        value(x + offset, y - offset),
                    ]
                gaps = [
                    value(x - radius, y),
                    value(x + radius, y),
                    value(x, y - radius),
                    value(x, y + radius),
                ]
                contrast = max(min(strokes) - max(gaps), min(gaps) - max(strokes))
                if contrast > best_contrast:
                    best_contrast = contrast
                    center = (
                        patch[0] + (x + 0.5) * patch[2] / size,
                        patch[1] + (y + 0.5) * patch[3] / size,
                    )
    if center is None:
        return None
    for line in on.lines:
        if line.text in ("×", "X", "x", "✕"):
            continue
        if ignoring_behind is not None and line.text.startswith(ignoring_behind):
            continue
        if _expanded_contains(line.bounds, center, 0.008, 0.004):
            return None
    return center


def dismissal_target(decision: RecoveryDecision, on: Screen) -> Optional[Tuple[float, float]]:
    if not (55 <= decision.x <= 945 and 140 <= decision.y <= 870):
        return None
    if risky_dismissal([line.text for line in on.lines]):
        return None
    point = (decision.x / 1000, decision.y / 1000)
    if decision.label == "×":
        return close_icon(point, on)
    if decision.label not in (*DISMISS_LABELS, "关闭弹窗", "知道了"):
        return None
    labels = [
        line for line in on.lines
        if line.text == decision.label and abs(line.x - point[0]) < 0.055 and abs(line.y - point[1]) < 0.035
    ]
    if len(labels) != 1:
        return None
    return (labels[0].x, labels[0].y)


def diagnose_with_countdown(stage: str, png: bytes) -> RecoveryDecision | None:
    timeout = 60
    with progress.countdown(progress.APP_DOUYIN, task_log.label, f"{stage} · 等待本地 AI", timeout):
        return diagnose_screen(progress.APP_DOUYIN, stage, png, timeout=timeout)


def unknown(screen: Screen, stage: str, *, diagnosed: bool = False) -> ScreenRecognitionError:
    if not diagnosed:
        decision = diagnose_with_countdown(stage, screen.png)
        if decision is not None:
            task_log.write(f"本地 AI：{decision.reason}", warning=True)
    from droidfleet import log as run_log

    if path := run_log.save_screen(screen.png, "unrecognized"):
        task_log.write(f"待检查的截图：{path}", warning=True)
    return UnresolvedScreen(stage)


def recover_page(screen: Screen, stage: str, *,
                 read: Callable[[], Screen] | None = None,
                 validate: Callable[[Screen], None] | None = None) -> Screen | None:
    def locate(decision: RecoveryDecision, page: Screen) -> tuple[float, float, str] | None:
        if validate is not None:
            validate(page)
        if ((page.width, page.height) != (screen.width, screen.height)
                or not page.popup_suspected()):
            return None
        point = dismissal_target(decision, page)
        if point is None:
            return None
        patch = control_patch(point, page)
        initial_pixels = screen.gray(patch)
        if initial_pixels is None or page.gray(patch) != initial_pixels:
            return None
        return (*point, decision.label)

    def dismiss(target: tuple[float, float, str], page: Screen) -> None:
        x, y, label = target
        if label == "×":
            tap_close_icon((x, y), page, diagnosed=True)
        else:
            if validate is not None:
                validate(page)
            line = next(item for item in page.lines if item.text == label and (item.x, item.y) == (x, y))
            from droidfleet import safety

            safety.guard(line.text)
            tap_bounds(line.pixel_bounds(page.width, page.height), page, line.text, quick=True)

    timeout = 60
    with progress.countdown(progress.APP_DOUYIN, task_log.label, f"{stage} · 等待本地 AI 恢复", timeout):
        return recover_screen(
            progress.APP_DOUYIN, stage, screen, screenshot=lambda page: page.png, read=read or capture,
            locate=locate, dismiss=dismiss, wait_seconds=human_profile().poll_delay(), timeout=timeout,
        )


def wait_for(
    stage: str,
    seconds: float,
    until: Callable[[Screen], bool],
    known_popup: Optional[Callable[[Screen], bool]] = None,
    validate: Optional[Callable[[Screen], None]] = None,
) -> Screen:
    known = known_popup or (lambda screen: False)
    check = validate or (lambda screen: None)
    deadline = time.monotonic() + seconds

    def read() -> Screen:
        return read_after_interruption(human_profile(), capture, (ForegroundError, CommandFailure),
                                       deadline=deadline)

    with progress.countdown(progress.APP_DOUYIN, task_log.label, stage, seconds):
        screen = read()
        recoveries = 0
        while True:
            check(screen)
            if known(screen) and until(screen):
                return screen
            if not screen.popup_suspected():
                if until(screen):
                    return screen
                if time.monotonic() < deadline:
                    time.sleep(min(human_profile().poll_delay(), max(0.0, deadline - time.monotonic())))
                    screen = read()
                    continue
            if recoveries >= 2:
                raise unknown(screen, stage, diagnosed=True)
            recoveries += 1
            fresh = recover_page(screen, stage, read=read, validate=check)
            if fresh is None:
                raise unknown(screen, stage, diagnosed=True)
            screen = fresh
            deadline = max(deadline, time.monotonic() + 5)


def wait_for_daily(
    stage: str,
    seconds: float,
    until: Callable[[Screen], bool],
    known_popup: Optional[Callable[[Screen], bool]] = None,
) -> Screen:
    def validate(screen: Screen) -> None:
        reason = screen.daily_blocked_reason()
        if reason is not None:
            raise DailyTaskSkipped(reason)

    return wait_for(stage, seconds, until, known_popup=known_popup, validate=validate)


def return_from_finished_ad(initial: Screen) -> Screen:
    def settled(screen: Screen) -> bool:
        return screen.task_page() and screen.balance() is not None

    screen = initial
    pause_after_task("广告任务")
    if screen.ad_exit_button() is None:
        exit_after_task(screen, "广告退出")
        pause(0.7)
        screen = wait_for(
            "退出已播完的广告",
            10,
            known_popup=lambda item: item.ad_exit_button() is not None,
            until=lambda item: settled(item) or item.ad_exit_button() is not None,
        )
    exit_button = screen.ad_exit_button()
    if exit_button is not None:
        time.sleep(human_profile().ad_close_delay())
        screen = capture()
        if settled(screen):
            return screen
        exit_button = screen.ad_exit_button()
        if exit_button is None:
            raise unknown(screen, "重新定位广告退出按钮")
        tap(exit_button, screen)
        task_log.write("已点击「坚持退出」，返回任务页核对奖励")
        pause(0.7)
        return wait_for("核对广告奖励", 10, until=settled)
    return screen


def close_daily_panel(
    screen: Screen,
    near: Tuple[float, float],
    stage: str,
    ignoring_behind: Optional[str] = None,
) -> None:
    close = close_icon(near, screen, ignoring_behind)
    if close is None:
        raise unknown(screen, stage)
    tap_close_icon(close, screen, ignoring_behind)
    pause(0.7)


def finish_ad() -> Screen:
    def exit_offer(screen: Screen) -> bool:
        return screen.ad_exit_button() is not None

    screen = wait_for(
        "进入广告",
        18,
        known_popup=exit_offer,
        until=lambda item: item.ad_badge() is not None or (item.task_page() and item.reward_rejected()),
    )
    timeout = 100
    deadline = time.monotonic() + timeout
    with progress.ad_countdown(progress.APP_DOUYIN, task_log.label, timeout) as observe_time:
        seconds = screen.ad_seconds()
        if seconds is not None:
            observe_time(seconds)
        task_log.observe(screen, announce=seconds is None)
        while not screen.ad_finished() and not screen.task_page() and time.monotonic() < deadline:
            pause(2)
            screen = wait_for(
                "读取广告倒计时",
                6,
                known_popup=exit_offer,
                until=lambda item: item.ad_badge() is not None or item.task_page(),
            )
            seconds = screen.ad_seconds()
            if seconds is not None:
                observe_time(seconds)
            task_log.observe(screen, announce=seconds is None)
    if screen.task_page():
        return screen
    if not screen.ad_finished():
        raise unknown(screen, "广告倒计时超时")
    time.sleep(human_profile().ad_tail())
    screen = capture()
    if screen.task_page():
        return screen
    if not screen.ad_finished():
        raise unknown(screen, "重新确认广告已播完")
    return return_from_finished_ad(screen)


# ---- 逛街 ---------------------------------------------------------------


def finish_shopping(initial: Screen, *, entry_page: tuple[Screen, ScreenText] | None = None) -> Screen:
    if entry_page is None and initial.shopping_zero_button() is not None:
        task_log.write("接续上次归零后停留的逛街任务面板")
        return _settle_shopping_visit(initial, before=None, balance=None)
    kind = TaskKind.shop
    page, entry = entry_page or _search_reward_entry(initial, kind)
    if entry is None:
        raise RunError("任务列表里没有可操作的「逛街赚钱」入口")
    row = page.task_row(kind)
    subtitle = [line.text for line in page.lines if row is not None and 0 <= line.y - row.y <= .085 and line.x < .70]
    details = " ".join(subtitle)
    if re.search(r"\d{1,2}[:：]\d{2}后(?:浏览|可领)", details):
        raise DailyTaskSkipped("逛街任务仍在冷却，页面显示稍后可浏览")
    before = page.shopping_progress()
    balance = page.balance()

    def opened(item: Screen) -> bool:
        return (item.shopping_header() or item.read_shopping_badge() is not None
                or item.shopping_done_panel() or item.shopping_zero_button() is not None)

    def reenter() -> tuple[Screen, bool]:
        task_log.write("按页面提示重新进入逛街", warning=True)
        current = reach_task_page(prepare_task=True)
        found, button = _search_reward_entry(current, kind, quiet=True)
        if button is None:
            return found, False
        return enter_task(found, kind, opened), True

    screen = enter_task(page, kind, opened)
    return _settle_shopping_visit(screen, before=before, balance=balance, reenter=reenter)


def _settle_shopping_visit(
    screen: Screen,
    *,
    before: int | None,
    balance: int | None,
    reenter: Callable[[], tuple[Screen, bool]] | None = None,
) -> Screen:
    deadline = time.monotonic() + 190
    last_valid = last_change = last_swipe = time.monotonic()
    last_timer = None
    zero_since = None
    down = True
    group = human_profile().rng.randint(2, 4)
    badge_opened = False
    panel_browsed = False
    panel_done = receipt_claimed = False
    interruption_seen = False
    settlement_network_error = False
    reenter_attempted = False
    network_error_message = "逛街倒计时结束时抖音提示网络错误，未确认金币到账"
    with progress.ad_countdown(progress.APP_DOUYIN, task_log.label, 190) as observe:
        while time.monotonic() < deadline:
            now = time.monotonic()
            if _accumulated_reward(screen):
                screen = _receive_accumulated_reward(screen)
                receipt_claimed = True
                break
            if screen.shopping_done_panel():
                task_log.write("逛街任务面板显示「已完成」")
                panel_done = True
                break
            if (browse := screen.shopping_zero_button()) is not None:
                if not panel_browsed:
                    task_log.write("逛街任务面板显示「再看0秒」，核对同一行的「去浏览」")
                    try:
                        tap(browse, screen, quick=True, locate=Screen.shopping_zero_button)
                    except ScreenRecognitionError:
                        # 二次定位时可能已自动弹出奖励。不能继续点击旧坐标。
                        fresh = capture()
                        if not (_accumulated_reward(fresh) or fresh.shopping_done_panel() or fresh.task_page()):
                            raise
                        screen = fresh
                        last_timer = 0
                        continue
                    panel_browsed = badge_opened = True
                    last_timer = 0
                    zero_since = time.monotonic()
                elif zero_since is not None and now - zero_since >= 10:
                    task_log.write("逛街面板仍未刷新，不重复点击，返回赚钱页核对进度", warning=True)
                    break
                time.sleep(.5)
                screen = capture()
                continue
            if screen.task_page():
                if last_timer is not None:
                    break
                if now - last_valid < 8:
                    time.sleep(0.5)
                    screen = capture()
                    continue
                raise UnresolvedScreen("未确认进入逛街计时页面")

            badge = screen.shopping_badge_text()
            seconds = int(badge.text.strip()[:-1]) if badge is not None else None
            if ((seconds == 0 or last_timer is not None and last_timer <= 4) and screen.shopping_network_error()
                    and not settlement_network_error):
                settlement_network_error = True
                task_log.write("抖音提示网络错误，继续核对逛街奖励", warning=True)
                if reenter is not None:
                    screen, entered = reenter()
                    reenter = None
                    reenter_attempted = True
                    if entered:
                        last_timer = None
                        zero_since = None
                        badge_opened = False
                        panel_browsed = False
                        settlement_network_error = False
                        interruption_seen = False
                        last_valid = last_change = last_swipe = time.monotonic()
                        continue
                    break
            interrupted = seconds is None and (screen.reward_rejected()
                                                or screen.network_error() and not settlement_network_error)
            if interrupted and interruption_seen:
                raise UnresolvedScreen("连续两次确认逛街页面提示任务中断")
            interruption_seen = interrupted
            if interrupted:
                time.sleep(0.6)
                screen = capture()
                continue
            if seconds is not None:
                last_valid = now
                observe(seconds)
                if seconds != last_timer:
                    last_change = now
                    last_timer = seconds
                if seconds == 0 and zero_since is None:
                    zero_since = now
            if zero_since is not None:
                if now - zero_since >= 8 and not badge_opened and badge is not None and seconds == 0:
                    tap_text(badge, screen)
                    badge_opened = True
                if now - zero_since >= 18:
                    if settlement_network_error:
                        raise RunError(network_error_message)
                    raise unknown(screen, "逛街归零后未识别到奖励")
            else:
                on_shopping = (screen.shopping_header() or seconds is not None
                               or (last_timer is not None and now - last_valid < 10 and screen.shopping_products()))
                if not on_shopping and now - last_valid >= 14:
                    raise unknown(screen, "确认逛街页面")
                blocked = on_shopping and screen.shopping_popup_suspected()
                if last_timer is not None and now - last_change >= 30:
                    reason = "页面仍有弹窗" if blocked else "滑动后仍未恢复"
                    raise UnresolvedScreen(f"逛街倒计时停在 {last_timer} 秒，{reason}，保留当前页面")
                if on_shopping and not blocked and now - last_swipe >= 2.2:
                    if now - last_swipe >= 3.3 or now - last_change >= 5:
                        bottom = _confirmed_button(screen, r"(?:没有更多(?:商品|内容)?了?|已到底|到底了)", y=(.42, .88))
                        if bottom is not None:
                            down = False
                            group = human_profile().rng.randint(2, 4)
                        elif group <= 0:
                            down = not down
                            group = human_profile().rng.randint(2, 4)
                        if now - last_change >= 5:
                            task_log.write("逛街倒计时停滞，滑动后继续核对")
                        swipe(screen, down=down, area=(.40, .24, .55, .73), distance=(.26, .33))
                        last_swipe = time.monotonic()
                        group -= 1
            time.sleep(.35)
            screen = capture()
        else:
            raise unknown(screen, "逛街倒计时或奖励结算超时")

    if not screen.task_page():
        stalled_panel = panel_browsed and screen.shopping_zero_button() is not None
        if not (panel_done or receipt_claimed or stalled_panel) or _accumulated_reward(screen):
            raise UnresolvedScreen("逛街奖励仍未确认收下")
        input_cmd("keyevent", "KEYCODE_BACK")
        screen = reach_task_page(prepare_task=True)

    def settled(item: Screen) -> bool:
        completed = item.shopping_progress()
        return item.task_page() and ((before is not None and completed is not None and completed > before)
                                     or (balance is not None and (item.balance() or 0) > balance))

    if (settlement_network_error or panel_browsed) and not receipt_claimed:
        for _ in range(3):
            if settled(screen):
                return screen
            time.sleep(0.8)
            screen = capture()
        if not settled(screen):
            if panel_done or reenter_attempted or panel_browsed:
                task_log.write("逛街返回后未确认余额或任务进度增加，未确认到账", warning=True)
                screen._reward_unconfirmed = True
                return screen
            raise RunError(network_error_message)
    elif panel_done and not settled(screen):
        screen._reward_unconfirmed = True
    elif not (panel_done or receipt_claimed):
        screen = wait_for("核对逛街任务到账", 10, until=settled)
    return screen


# ---- 回到任务页 ---------------------------------------------------------


def _earning_tab_icon(screen: Screen) -> ScreenText | None:
    """Read the white label inside the red navigation icon when regular OCR misses it."""
    if (not screen.png or screen.width >= screen.height or screen.task_page()
            or screen.ad_badge() is not None or screen.popup_suspected()):
        return None
    if not hasattr(screen, "_earning_icon"):
        screen._earning_icon = _read_earning_icon(screen)
    return screen._earning_icon


def _read_earning_icon(screen: Screen) -> ScreenText | None:
    from io import BytesIO

    try:
        from PIL import Image, ImageOps

        left, top = round(.43 * screen.width), round(.86 * screen.height)
        with Image.open(BytesIO(screen.png)) as image:
            region = image.crop((left, top, round(.57 * screen.width), round(.948 * screen.height))).convert("RGB")
        reds = [(i % region.width, i // region.width) for i, (r, g, b) in enumerate(region.get_flattened_data())
                if r >= 175 and r - g >= 90 and r - b >= 65]
        if not reds:
            return None
        x0, y0 = min(x for x, _ in reds), min(y for _, y in reds)
        x1, y1 = max(x for x, _ in reds) + 1, max(y for _, y in reds) + 1
        width, height = x1 - x0, y1 - y0
        if not (.065 <= width / screen.width <= .135 and .033 <= height / screen.height <= .067
                and len(reds) >= width * height * .42):
            return None
        text = region.crop((round(x0 + width * .12), round(y0 + height * .20),
                            round(x1 - width * .12), round(y0 + height * .95))).convert("L")
        mask = text.point(lambda value: 0 if value >= 170 else 255)
        large = mask.resize((mask.width * 3, mask.height * 3), Image.Resampling.LANCZOS)
        data = BytesIO()
        ImageOps.expand(large, border=19, fill=255).save(data, format="PNG")
        with tempfile.TemporaryDirectory(prefix="droidfleet-ocr-") as folder:
            image_file = Path(folder) / "entry.png"
            image_file.write_bytes(data.getvalue())
            recognized = _payload_lines(_ocr_helper(["ocr", str(image_file)]))
    except (RunError, OSError, ValueError, ImportError, subprocess.SubprocessError):
        return None
    if [line.text.strip() for line in recognized] != ["赚钱"]:
        return None
    return ScreenText("赚钱", ((left + x0) / screen.width, (top + y0) / screen.height,
                             width / screen.width, height / screen.height))


def tap_earning_tab(screen: Screen) -> bool:
    x, y = (0.38, 0.62), (0.86, 0.95)

    def locate(page: Screen) -> Optional[ScreenText]:
        if page.task_page() or page.popup_suspected() or not page.on_video_feed():
            return None
        label = page.daily_text(r"^赚钱$", x=x, y=y)
        if label is not None:
            return label
        frame = ocr.Screen(page.png, page.width, page.height, [])
        bounds = (round(x[0] * page.width), round(y[0] * page.height),
                  round(x[1] * page.width), round(y[1] * page.height))
        hits = [line for line in ocr.read_crop(frame, bounds) if line.text.strip() == "赚钱"]
        if len(hits) != 1:
            return None
        hit = hits[0]
        return ScreenText(hit.text, (hit.min_x, hit.min_y, hit.w, hit.h))

    target = locate(screen)
    if target is not None:
        tap(target, screen, locate=locate)
        return True
    icon = _earning_tab_icon(screen)
    if icon is not None:
        fresh = capture()
        current = _earning_tab_icon(fresh)
        if current is not None and abs(current.x - icon.x) <= .012 and abs(current.y - icon.y) <= .012:
            tap_text(current, fresh)
            return True
    return tap_named_control(screen, "赚钱", x=x, y=y, label="底部赚钱")


def reach_task_page(
    ignore_rest_reminder: bool = False,
    keep_sign_in_panel: bool = False,
    daily_mode: bool = False,
    prepare_task: bool = False,
    settle_video_receipt: bool = False,
    resume_ad_offer: bool = False,
    returning_from_feed: bool = False,
    resume_shop: bool = False,
) -> Screen:
    relaunched = False
    latest: Optional[Screen] = None
    attempted_recovery = False
    backs = 0
    feed_rechecks = 0
    for _ in range(8):
        try:
            screen = capture()
        except ForegroundError as error:
            if relaunched:
                raise
            task_log.write("正在打开抖音极速版")
            Adb(device_serial()).open_app(APP_PACKAGE)
            relaunched = True
            pause(1)
            continue
        if ignore_rest_reminder and screen.rest_reminder():
            screen = resume_video_after_reminder(screen)
        latest = screen
        if resume_shop and screen.shopping_zero_button() is not None:
            return screen
        if settle_video_receipt and (screen.video_reward() or _accumulated_reward(screen)):
            task_log.write("收下上次连续看视频留下的奖励")
            after = _claim_video_tier(screen)
            if _task_list_open(after):
                return after
            continue
        if screen.ad_finished():
            if resume_ad_offer and _ad_offer_present(screen):
                return screen
            return return_from_finished_ad(screen)
        if screen.target_video_offer() is not None:
            raise RunError("指定视频页有「继续领金币」提示，请先处理该提示")
        if daily_mode and screen.daily_blocked_reason() is not None:
            input_cmd("keyevent", "KEYCODE_BACK")
            pause(1)
            continue
        if keep_sign_in_panel and screen.daily_sign_in_panel():
            return screen
        offer = screen.daily_wallet_offer()
        if offer is not None:
            close_daily_panel(screen, offer, "关闭钱包推广弹窗")
            continue
        if screen.daily_text(r"已成功添加", y=(0.45, 0.95)) is not None:
            close = screen.daily_text(r"^[×xX]$", x=(0.75, 1.0), y=(0.40, 0.75))
            if close is not None:
                tap(close, screen)
            else:
                input_cmd("keyevent", "KEYCODE_BACK")
            pause(1.0)
            continue
        if any("看广告再赚" in line.text or "获得开宝箱奖励" in line.text
               for line in screen.lines):
            close = screen.daily_text(r"^[×xX]$", x=(0.68, 0.95), y=(0.20, 0.42))
            if close is not None:
                tap(close, screen)
            else:
                input_cmd("keyevent", "KEYCODE_BACK")
            pause(1.0)
            continue
        keep = screen.daily_text(r"^坚持退出$", x=(0.1, 0.9), y=(0.30, 0.92))
        if keep is not None:
            tap(keep, screen)
            pause(1.0)
            continue
        if screen.ad_countdown():
            input_cmd("keyevent", "KEYCODE_BACK")
            pause(1.2)
            continue
        if screen.daily_sign_in_panel() and not keep_sign_in_panel:
            claim = None if prepare_task else screen.daily_text(r"^签到领", x=(0.18, 0.82), y=(0.47, 0.73))
            if claim is not None:
                # 顺手把连续签到的金币领掉，弹窗一般会自己关掉
                tap(claim, screen)
                pause(1.5)
                try:
                    after = capture()
                except Exception:  # noqa: BLE001
                    after = None
                if after is not None and after.daily_sign_in_panel():
                    close = after.daily_text(r"^[×xX]$", x=(0.58, 0.99), y=(0.17, 0.44))
                    if close is not None:
                        tap(close, after)
                    else:
                        close_daily_panel(after, (0.801, 0.304), "关闭连续签到弹窗")
                continue
            close = screen.daily_text(r"^[×xX]$", x=(0.58, 0.99), y=(0.17, 0.44))
            if close is not None:
                tap(close, screen)
            else:
                close_daily_panel(screen, (0.801, 0.304), "关闭连续签到弹窗")
            pause(0.8)
            continue
        if screen.daily_reservation_page():
            dismiss = screen.daily_text(r"^不用提醒我也能来$", x=(0.15, 0.85), y=(0.4, 0.9))
            if dismiss is not None:
                tap(dismiss, screen)
                pause(0.8)
            input_cmd("keyevent", "KEYCODE_BACK")
            pause(1.0)
            continue
        if screen.daily_hammer_reminder():
            dismiss = screen.daily_text("^我知道了$", x=(0.28, 0.72), y=(0.49, 0.70))
            if dismiss is not None:
                tap(dismiss, screen)
                pause(0.7)
            else:
                close_daily_panel(screen, (0.50, 0.68), "关闭锤子任务提醒", "累计已锤得")
            continue
        if screen.daily_reservation_gift():
            # 浮层的 × 在粉色按钮正下方。OCR 读不出 ×，但像素核验能定位，
            # 核验通过后点击；这一层只关闭浮层，预约任务另有入口。
            close = close_icon((0.502, 0.769), screen)
            if close is None:
                raise unknown(screen, "关闭预约礼包浮层")
            tap_close_icon(close, screen)
            task_log.write("关闭预约礼包浮层")
            pause(0.8)
            continue
        if screen.video_reward():
            if prepare_task:
                raise UnresolvedScreen("上一项视频奖励待处理，暂缓新任务")
            # 上次运行留下的看视频奖励弹窗：先收下，别让任务页判定卡住
            accept = next(
                (line for line in screen.lines
                 if "收下" in line.text and 0.30 <= line.x <= 0.70 and 0.45 <= line.y <= 0.80),
                None,
            )
            if accept is not None:
                tap_text(accept, screen)
                pause(1.0)
                continue
            close = screen.daily_text(r"^[×xX✕]$", x=(0.68, 0.92), y=(0.20, 0.40))
            if close is not None:
                tap(close, screen)
                pause(1.0)
                continue
        if screen.task_page():
            if screen.popup_suspected():
                cleared = wait_for(
                    "处理任务页弹窗",
                    4,
                    known_popup=lambda item: keep_sign_in_panel and item.daily_sign_in_panel(),
                    validate=lambda item: _daily_validate(item, daily_mode),
                    until=lambda item: (
                        (keep_sign_in_panel and item.daily_sign_in_panel())
                        or (item.task_page() and (item.balance() is not None or item.return_to_top is not None))
                    ),
                )
                if keep_sign_in_panel and cleared.daily_sign_in_panel():
                    return cleared
                if cleared.return_to_top is None and cleared.balance() is not None:
                    return cleared
                continue
            elif screen.return_to_top is not None:
                # 点完会立刻滚回顶部，「返回顶部」本身消失，严格两次定位会误判失败
                tap_text(screen.return_to_top, screen)
                pause(1)
                continue
            elif screen.balance() is not None:
                return screen
            else:
                if any("马上登录" in line.text or "登录赚更多钱" in line.text
                       for line in screen.lines):
                    raise RunError("抖音极速版未登录，请先在手机上手动登录后再运行")
                if prepare_task:
                    return screen
                return wait_for(
                    "读取任务页余额",
                    6,
                    until=lambda item: item.task_page() and item.balance() is not None,
                )
        if screen.daily_text(r"再按(?:一次|1次).*退出"):
            returning_from_feed = True
            pause(1)
            continue
        if (not screen.popup_suspected() and screen.target_video_badge() is not None
                and screen.target_video_back() is not None):
            tap(screen.target_video_back(), screen)  # type: ignore[arg-type]
        elif not screen.popup_suspected() and screen.on_video_feed():
            # 首页按返回可能触发退出。入口暂时漏读时留在视频页重读。
            returning_from_feed = True
            if not tap_earning_tab(screen):
                task_log.write("暂未确认底部「赚钱」，留在视频页重新识别")
            pause(1)
            continue
        elif (screen.ad_badge() is not None or screen.shopping_page() or screen.shopping_ended()
              or screen.target_video_badge() is not None):
            input_cmd("keyevent", "KEYCODE_BACK")
        else:
            if returning_from_feed and feed_rechecks < 3:
                feed_rechecks += 1
                pause(1)
                continue
            if not returning_from_feed and backs < 2:
                backs += 1
                input_cmd("keyevent", "KEYCODE_BACK")
                pause(1.0)
                continue
            if attempted_recovery:
                raise unknown(screen, "返回赚钱任务页", diagnosed=True)
            attempted_recovery = True
            recovered = recover_page(screen, "返回任务页时遇到未识别页面",
                                     validate=lambda item: _daily_validate(item, daily_mode))
            if recovered is None:
                raise unknown(screen, "返回赚钱任务页", diagnosed=True)
            if (recovered.task_page() and not recovered.popup_suspected()
                    and recovered.return_to_top is None and recovered.balance() is not None):
                return recovered
            continue
        pause(1)
    if latest is not None:
        raise unknown(latest, "返回赚钱任务页", diagnosed=attempted_recovery)
    raise RunError("无法返回赚钱任务页")


def _daily_validate(screen: Screen, daily_mode: bool) -> None:
    if not daily_mode:
        return
    reason = screen.daily_blocked_reason()
    if reason is not None:
        raise DailyTaskSkipped(reason)


def wait_for_video_feed(stage: str, seconds: float) -> Screen:
    return wait_for(
        stage,
        seconds,
        known_popup=lambda screen: screen.rest_reminder(),
        until=lambda screen: (screen.earning_tab() is not None or screen.on_video_feed()
                              or screen.rest_reminder()),
    )


def resume_video_after_reminder(reminder: Screen) -> Screen:
    buttons = [
        line for line in reminder.lines
        if line.text == "忽略提醒" and 0.60 <= line.y <= 0.94
    ]
    if not reminder.rest_reminder() or len(buttons) != 1:
        raise unknown(reminder, "定位「忽略提醒」")
    tap(buttons[0], reminder)
    pause(1.5)
    resumed = wait_for_video_feed("忽略提醒后返回视频", 6)
    if resumed.rest_reminder():
        raise unknown(resumed, "忽略提醒后弹窗仍在")
    task_log.write("已点击「忽略提醒」，继续看视频", warning=True)
    return resumed


# ---- 互动控件（uiautomator） ---------------------------------------------


@dataclass(frozen=True)
class AndroidControl:
    label: str
    text: str
    resource_id: str
    bounds: Tuple[float, float, float, float]
    clickable: bool
    tap_bounds: Optional[Tuple[float, float, float, float]]

    @property
    def mid_x(self) -> float:
        return self.bounds[0] + self.bounds[2] / 2

    @property
    def mid_y(self) -> float:
        return self.bounds[1] + self.bounds[3] / 2

    @property
    def max_x(self) -> float:
        return self.bounds[0] + self.bounds[2]

    @property
    def max_y(self) -> float:
        return self.bounds[1] + self.bounds[3]


def _bounds_of(element: ET.Element) -> Optional[Tuple[float, float, float, float]]:
    value = element.get("bounds")
    if value is None or re.fullmatch(r"\[[0-9]+,[0-9]+\]\[[0-9]+,[0-9]+\]", value) is None:
        return None
    parts = [int(part) for part in re.findall(r"[0-9]+", value)]
    if len(parts) != 4 or not (parts[0] < parts[2] and parts[1] < parts[3]):
        return None
    return (float(parts[0]), float(parts[1]), float(parts[2] - parts[0]), float(parts[3] - parts[1]))


class VideoControls:
    def __init__(self, xml: bytes, screen: Screen) -> None:
        self.width = float(screen.width)
        self.height = float(screen.height)
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as error:
            raise RunError(f"无法解析互动控件：{error}") from error
        parents = {child: parent for parent in root.iter() for child in parent}
        self.nodes: List[AndroidControl] = []
        for element in root.iter("node"):
            if element.get("package") != APP_PACKAGE:
                continue
            bounds = _bounds_of(element)
            if bounds is None:
                continue
            clickable = element.get("clickable") == "true"
            tap_bounds: Optional[Tuple[float, float, float, float]] = None
            if clickable:
                tap_bounds = bounds
            else:
                parent = parents.get(element)
                if parent is not None and parent.get("clickable") == "true":
                    parent_bounds = _bounds_of(parent)
                    if (parent_bounds is not None and _contains(parent_bounds, bounds)
                            and parent_bounds[2] < screen.width * 0.25
                            and parent_bounds[3] < screen.height * 0.08):
                        tap_bounds = parent_bounds
            self.nodes.append(
                AndroidControl(
                    label=element.get("content-desc") or "",
                    text=element.get("text") or "",
                    resource_id=element.get("resource-id") or "",
                    bounds=bounds,
                    clickable=clickable,
                    tap_bounds=tap_bounds,
                )
            )

    @property
    def comments_close(self) -> Optional[AndroidControl]:
        if not any(matches(node.text, "^[0-9.万千]+条评论$") for node in self.nodes):
            return None
        found = [
            node for node in self.nodes
            if node.label == "关闭" and node.resource_id.endswith("/back_btn") and node.clickable
            and node.mid_x > self.width * 0.80
            and node.mid_y > self.height * 0.15 and node.mid_y < self.height * 0.75
        ]
        return found[0] if len(found) == 1 else None

    @property
    def video_like(self) -> Optional[AndroidControl]:
        if self.comments_close is not None:
            return None
        found = [
            node for node in self.nodes
            if matches(node.label, "^未点赞[，,]喜欢.+[，,]按钮$") and node.clickable
            and node.mid_x > self.width * 0.75
            and self.height * 0.25 <= node.mid_y <= self.height * 0.85
        ]
        return found[0] if len(found) == 1 else None

    @property
    def comments_button(self) -> Optional[AndroidControl]:
        if self.comments_close is not None:
            return None
        found = [
            node for node in self.nodes
            if matches(node.label, "^评论[0-9.万千]*[，,]按钮$") and node.clickable
            and node.mid_x > self.width * 0.75
            and self.height * 0.25 <= node.mid_y <= self.height * 0.85
        ]
        return found[0] if len(found) == 1 else None

    @property
    def comment_likes(self) -> List[AndroidControl]:
        close = self.comments_close
        if close is None:
            return []
        return [
            node for node in self.nodes
            if matches(node.label, "^赞[0-9.万千]+[,，]未选中$") and node.tap_bounds is not None
            and node.mid_x > self.width * 0.70
            and node.mid_y > close.max_y
            and node.max_y < self.height * 0.86
        ]

    def is_selected(self, control: AndroidControl, pattern: str) -> bool:
        return any(
            node.resource_id == control.resource_id
            and abs(node.mid_y - control.mid_y) < self.height * 0.012
            and abs(node.max_x - control.max_x) < self.width * 0.04
            and matches(node.label, pattern)
            for node in self.nodes
        )


def read_video_controls(screen: Screen) -> VideoControls:
    check_foreground()
    path = f"/data/local/tmp/droidfleet-ui-{uuid.uuid4()}.xml"
    try:
        adb("shell", "uiautomator", "dump", path)
        xml = adb("exec-out", "cat", path)
    finally:
        try:
            adb("shell", "rm", "-f", path)
        except Exception:  # noqa: BLE001 - 清理失败不阻断
            pass
    return VideoControls(xml, screen)


def tap_control(control: AndroidControl, screen: Screen, *, label: str = "视频互动控件") -> None:
    def locate() -> Optional[AndroidControl]:
        controls = read_video_controls(screen)
        matches = [item for item in controls.nodes
                   if (item.label, item.text, item.resource_id) == (control.label, control.text, control.resource_id)
                   and human_profile().same_bounds(item.bounds, control.bounds)
                   and item.tap_bounds is not None]
        return matches[0] if len(matches) == 1 else None

    time.sleep(human_profile().pre_tap(quick=True))
    fresh = confirm_stable(human_profile(), control, locate,
                           lambda item: item.tap_bounds if item is not None else None,
                           matches=human_profile().same_bounds)
    bounds = fresh.tap_bounds if fresh is not None else None
    if (bounds is None or bounds[0] < 0 or bounds[1] < 0
            or bounds[0] + bounds[2] > screen.width or bounds[1] + bounds[3] > screen.height):
        raise RunError("互动控件坐标未通过核验")
    tap_bounds((bounds[0], bounds[1], bounds[0] + bounds[2], bounds[1] + bounds[3]),
               screen, label, quick=True)


def tap_named_control(screen: Screen, pattern: str, *, x: Tuple[float, float],
                      y: Tuple[float, float], label: str) -> bool:
    """OCR 漏读时，只使用指定区域内可点击的同名 Android 控件。"""
    try:
        controls = read_video_controls(screen)
    except (CommandFailure, RunError):
        return False
    candidates = {
        node.tap_bounds: node
        for node in controls.nodes
        if node.tap_bounds is not None
        and x[0] * screen.width <= node.mid_x <= x[1] * screen.width
        and y[0] * screen.height <= node.mid_y <= y[1] * screen.height
        and (re.fullmatch(pattern, node.text)
             or re.fullmatch(rf"(?:{pattern})(?:[，,]\s*(?:按钮|标签页))?", node.label))
    }
    if len(candidates) != 1:
        return False
    tap_control(next(iter(candidates.values())), screen, label=label)
    return True


def _confirmed_button(screen: Screen, pattern: str, *, x=(0.25, 0.75), y=(0.40, 0.78)) -> ScreenText | None:
    hits = [line for line in screen.lines if x[0] <= line.x <= x[1] and y[0] <= line.y <= y[1]
            and re.fullmatch(pattern, line.text.strip())]
    return hits[0] if len(hits) == 1 else None


def _claim_video_tier(reward: Screen) -> Screen:
    page = _boost_video_reward(reward) if reward.video_reward() and not _accumulated_reward(reward) else reward
    if _accumulated_reward(page):
        page = _receive_accumulated_reward(page)
    if page.video_reward():
        receive = _confirmed_button(page, r"(?:(?:开心|直接)?收下(?:金币)?|(?:直接|开心)领取(?:金币)?)",
                                    y=(0.45, 0.80))
        if receive is None:
            raise UnresolvedScreen("未确认本档视频奖励的领取按钮")
        tap_text(receive, page)
        page = capture()
    for _ in range(5):
        if _accumulated_reward(page):
            page = _receive_accumulated_reward(page)
        if _task_list_open(page) and not page.video_reward():
            pending = page.button_for(TaskKind.video)
            if pending is None or pending.text not in {"立即领取", "领取"}:
                return page
        time.sleep(.6)
        page = capture()
    raise UnresolvedScreen("本档视频奖励已处理，未确认返回赚钱任务页")


def finish_video(initial: Screen, until_complete: bool) -> Tuple[Screen, bool]:
    """Finish the tier visible at the start using the feed's actual progress."""
    kind = TaskKind.video

    def find(page: Screen) -> tuple[Screen, ScreenText | None]:
        return _search_task_list(page, lambda item: item.button_for(kind), row=lambda item: item.task_row(kind))

    def in_feed(screen: Screen) -> bool:
        return screen.rest_reminder() or (not screen.task_page() and screen.on_video_feed()
                                          and not screen.popup_suspected())

    page, button = find(initial)
    if button is None:
        return page, False
    stage = page.video_progress()
    if stage is None and button.text == "去看视频":
        task_log.write("已找到「去看视频」，正在重新核对解锁中的档位")
        for _ in range(3):
            time.sleep(.65)
            fresh, action = _read_task_entry(capture(), lambda item: item.button_for(kind))
            if action is not None:
                page, button = fresh, action
                stage = page.video_progress()
                if stage is not None or button.text != "去看视频":
                    break
        if stage is None and button.text == "去看视频":
            raise unknown(page, "找到「去看视频」，但仍未读到当前档位的进度和目标", diagnosed=True)
    start, goal = stage if stage is not None else (0, 0)
    highest = start
    deadline = time.monotonic() + (3 * 3600 if until_complete else 240)
    retries = 0

    while button.text == "去看视频" and highest < goal and time.monotonic() < deadline:
        task_log.set_progress(f"{highest}/{goal}", announce=False)
        task_log.write(f"本轮目标 {goal}，当前 {highest}，还需 {goal - highest}")
        feed = enter_task(page, kind, in_feed, deadline=deadline)
        if not in_feed(feed):
            feed = wait_for_video_feed("打开连续看视频", 12)
        last_change = last_swipe = last_seen = time.monotonic()
        starting_count = highest
        down = True
        swipes_since_progress = 0
        counter_seen = False
        uncounted_batch = min(6, max(3, goal - highest))
        while time.monotonic() < deadline:
            if feed.rest_reminder():
                feed = resume_video_after_reminder(feed)
            if feed.task_page() or feed.video_reward() or _accumulated_reward(feed):
                break
            now = time.monotonic()
            visible = in_feed(feed)
            if visible:
                last_seen = now
            current = feed.feed_progress() if visible else None
            if current is not None and start <= current <= goal:
                counter_seen = True
                if current > highest:
                    highest = current
                    last_change = now
                    swipes_since_progress = 0
                    task_log.set_progress(f"{highest}/{goal}")
            if highest >= goal:
                break
            if now - last_seen >= 20 or (counter_seen and now - last_change >= 55):
                task_log.write("视频进度暂未更新，返回任务卡核对", warning=True)
                break
            clip_wait = 5 if counter_seen else 12
            if visible and now - max(last_change, last_swipe) >= clip_wait:
                if not counter_seen and swipes_since_progress + 1 >= uncounted_batch:
                    task_log.write("视频页未显示计数，返回任务卡核对已观看进度")
                    break
                if counter_seen and swipes_since_progress and swipes_since_progress % 4 == 0:
                    down = not down
                swipe(feed, down=down, area=(0.35, 0.24, 0.55, 0.73), distance=(0.34, 0.40))
                swipes_since_progress += 1
                last_swipe = time.monotonic()
            time.sleep(0.45)
            feed = capture()

        if feed.video_reward() or _accumulated_reward(feed):
            return _claim_video_tier(feed), True
        page = feed if _task_list_open(feed) else reach_task_page(prepare_task=True, returning_from_feed=True)
        page, button = find(page)
        updated = page.video_progress()
        if updated is not None and updated[1] >= goal:
            highest = max(highest, min(updated[0], goal))
        if button is None:
            return page, bool(updated and updated[1] == goal and updated[0] >= goal)
        if highest >= goal and button.text == "去看视频":
            for _ in range(3):
                if updated is not None and (updated[1] > goal or updated == (goal, goal)):
                    break
                time.sleep(.65)
                fresh = capture()
                if fresh.video_reward() or _accumulated_reward(fresh):
                    return _claim_video_tier(fresh), True
                action = _task_button(fresh, kind)
                if action is not None:
                    page, button, updated = fresh, action, fresh.video_progress()
                if button.text != "去看视频":
                    break
        if button.text != "去看视频" or highest >= goal:
            break
        if updated is not None and updated[1] != goal:
            raise UnresolvedScreen("当前视频档位已改变，未确认原档位解锁")
        retries = 0 if highest > starting_count else retries + 1
        if retries >= 2:
            task_log.write(f"两次回到任务卡后进度仍为 {highest}/{goal}，本档待确认", warning=True)
            return page, False

    if button.text != "去看视频":
        tap(button, page, locate=lambda item: _task_button(item, kind))
        def reward_visible(item: Screen) -> bool:
            return item.video_reward() or _accumulated_reward(item)

        reward = wait_for("读取当前视频档位奖励", 12, known_popup=reward_visible,
                          until=lambda item: reward_visible(item)
                          or (_task_list_open(item) and (_task_button(item, kind) or button).text == "去看视频"))
        if reward_visible(reward):
            return _claim_video_tier(reward), True
        return reward, True
    verified = page.video_progress()
    if verified is not None and (verified == (goal, goal) or (highest >= goal > 0 and verified[1] > goal)):
        task_log.write(f"任务卡已确认达到 {goal}/{goal}")
        return page, True
    return page, False


def settle_reward(
    task: TaskKind,
    before: Screen,
    returned: Screen,
    video_claimed: bool,
) -> Tuple[Screen, bool, bool]:
    coins = before.balance()
    if coins is None:
        raise unknown(before, "读取奖励基准")
    deadline = time.monotonic() + 12
    rejected = returned.reward_rejected()
    page = returned
    while True:
        pause(1.5)
        page = reach_task_page()
        rejected = rejected or page.reward_rejected()
        progress_increased = (page.shopping_progress() or 0) > (before.shopping_progress() or 0)
        if task == TaskKind.shop:
            verified = progress_increased
        elif task == TaskKind.video:
            verified = video_claimed
        else:
            verified = True
        current = page.balance()
        if (current if current is not None else coins) > coins and verified and not rejected:
            return (page, True, False)
        if rejected or (task == TaskKind.video and not video_claimed):
            break
        if not time.monotonic() < deadline:
            break
    return (page, False, rejected)


def recover_task(task: TaskKind, before: Screen) -> Tuple[Screen, bool]:
    from droidfleet import log as run_log

    current = read_after_interruption(human_profile(), capture, (ForegroundError, CommandFailure))
    if task == TaskKind.ad and current.ad_countdown():
        task_log.write("恢复后广告仍在计时，继续等待")
        current = finish_ad()
    elif task == TaskKind.ad and current.ad_finished():
        current = return_from_finished_ad(current)
    if task in (TaskKind.ad, TaskKind.shop):
        if not current.task_page():
            current = reach_task_page()
        page, credited, _ = settle_reward(task, before, current, False)
    else:
        page = reach_task_page()
        credited = False
    task_log.observe(page, announce=True)
    run_log.event("recovery.task", task=task.value, coins=page.balance(),
                  progress=page.video_progress() if task == TaskKind.video else page.shopping_progress(),
                  credited=credited)
    return page, credited


def scroll_task_list(screen: Screen, *, target_y: float | None = None) -> None:
    # 相邻截图保留重叠区域，防止滑动惯性一次越过整张任务卡。
    low, high = (.10, .15) if target_y is not None else (.18, .24)
    style = human_profile().scroll_style
    swipe(screen, down=target_y is None or target_y > 0.52,
          area=(0.42, 0.31, 0.53, 0.81), distance=(low / style, high / style))


def _task_list_open(screen: Screen) -> bool:
    return screen.task_page() and not screen.popup_suspected()


def _task_list_position(screen: Screen) -> tasklist.Fingerprint:
    return tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)


def _top_task_list(initial: Screen) -> Screen:
    def go_up(screen: Screen) -> None:
        if screen.return_to_top is not None:
            tap_text(screen.return_to_top, screen)
            pause(0.8)
        else:
            swipe(screen, down=False, area=(0.42, 0.26, 0.54, 0.82), distance=(0.34, 0.44))

    task_log.write("回到「赚钱」并恢复页面初始位置")
    def at_top(screen: Screen) -> bool:
        return (screen.return_to_top is None and screen.daily_text(r"^赚钱任务$", y=(.025, .11)) is not None
                and (screen._task_coin_header() is not None or screen.daily_text(
                    r"现金收益|每天凌晨自动兑换现金|^连续看视频\d+天", y=(.08, .34),
                ) is not None))

    top = tasklist.rewind(
        initial, read=capture, scroll_up=go_up, is_list=_task_list_open, position=_task_list_position,
        at_top=at_top,
    )
    if top is None:
        raise UnresolvedScreen("未确认「赚钱」任务列表顶部")
    top._task_list_reset = True
    task_log.write("已确认「赚钱」初始位置，开始向下查找任务")
    return top


def _focused_task_page(screen: Screen) -> Screen | None:
    if not hasattr(screen, "_focused_list"):
        frame = ocr.Screen(screen.png, screen.width, screen.height, [
            ocr.Line(line.text, line.x, line.y, line.bounds[2], line.bounds[3]) for line in screen.lines
        ])
        focused = tasklist.focused_ocr(frame)
        screen._focused_list = None
        if focused is not None:
            page = copy(screen)
            page.lines = [ScreenText(line.text, (line.min_x, line.min_y, line.w, line.h)) for line in focused.lines]
            screen._focused_list = page
    return screen._focused_list


Entry = TypeVar("Entry")


def _read_task_entry(screen: Screen, match: Callable[[Screen], Entry | None]) -> tuple[Screen, Entry | None]:
    if not _task_list_open(screen):
        return screen, None
    entry = match(screen)
    if entry is not None:
        return screen, entry
    focused = _focused_task_page(screen)
    if focused is not None and (entry := match(focused)) is not None:
        return focused, entry
    return screen, None


def _task_button(screen: Screen, kind: TaskKind) -> ScreenText | None:
    return _read_task_entry(screen, lambda page: page.button_for(kind))[1]


def _search_task_list(initial: Screen, match: Callable[[Screen], Entry | None], *, tries: int = 20,
                      row: Callable[[Screen], ScreenText | None] | None = None,
                      quiet: bool = False) -> tuple[Screen, Entry | None]:
    screen = initial if getattr(initial, "_task_list_reset", False) else _top_task_list(initial)
    previous: tasklist.Fingerprint = {}
    stale = 0
    for attempt in range(tries):
        if not _task_list_open(screen):
            screen = capture()
            if not _task_list_open(screen):
                break
        matched, entry = _read_task_entry(screen, match)
        if entry is not None:
            if matched is not screen:
                task_log.write("分区 OCR 已核对任务标题和入口")
            return matched, entry
        signature = _task_list_position(screen)
        stale = stale + 1 if tasklist.same_position(previous, signature) else 0
        if stale >= 2 or attempt + 1 == tries:
            break
        previous = signature
        anchor = row(screen) if row is not None else None
        if anchor is None and row is not None and screen._focused_list is not None:
            anchor = row(screen._focused_list)
        target_y = anchor.y if anchor is not None and not 0.23 <= anchor.y <= 0.70 else None
        scroll_task_list(screen, target_y=target_y)
        screen = capture()
    if not quiet:
        from droidfleet import log as run_log
        run_log.event("task.entry.missing", screen=run_log.save_screen(screen.png, "task-entry-missing"))
        task_log.write("从顶部扫描及分区 OCR 后仍未确认任务入口", warning=True)
    return screen, None


def _search_reward_entry(initial: Screen, kind: TaskKind, *, quiet: bool = False) -> tuple[Screen, ScreenText | None]:
    return _search_task_list(initial, lambda page: page.button_for(kind),
                             row=lambda page: page.task_row(kind), quiet=quiet)


# ---- 指定视频 -----------------------------------------------------------


def read_target_video(stage: str, seconds: float) -> Screen:
    screen = wait_for_daily(
        stage,
        seconds,
        known_popup=lambda item: item.rest_reminder() or item.target_video_offer() is not None,
        until=lambda item: (item.target_video_badge() is not None or item.rest_reminder()
                            or item.network_error() or item.target_video_offer() is not None),
    )
    if screen.rest_reminder():
        raise RunError("应用提示休息，已结束本批指定视频")
    if screen.network_error():
        raise RunError("指定视频页提示网络错误")
    if screen.target_video_offer() is not None:
        raise RunError("指定视频页有「继续领金币」提示")
    return screen


def next_target_video(initial: Screen) -> Screen:
    screen = initial
    previous_coins = initial.target_video_coins()
    for _ in range(2):
        swipe(screen, down=True, area=(0.41, 0.27, 0.53, 0.77), distance=(0.33, 0.43))
        screen = read_target_video("读取下一条指定视频", 6)
        badge = screen.target_video_badge()
        if badge is not None and badge.text == "赚钱中":
            return screen
        coins = screen.target_video_coins()
        if previous_coins is not None and coins is not None and coins > previous_coins:
            return screen
    raise unknown(screen, "上划后未恢复指定视频计奖")


def keep_feed_active(screen: Screen, *, low: float = 3.0, high: float = 5.0) -> Screen:
    """连续视频/指定视频：隔 3~5 秒做一次小滑动，保持屏幕活跃。

    滑动距离刻意压小，避免把正在计时的视频划走；返回刷新后的页面。
    """
    profile = human_profile()
    pause(profile.rng.uniform(low, high))
    try:
        swipe(screen, down=bool(profile.rng.getrandbits(1)),
              area=(0.40, 0.30, 0.60, 0.72), distance=(0.06, 0.12))
    except Exception:  # noqa: BLE001 - 单次手势失败不影响计时
        pass
    try:
        return capture()
    except Exception:  # noqa: BLE001
        return screen


def resume_target_playback(feed: Screen) -> Screen:
    """「已暂停」时上划一条视频，把计奖重新拉起来。"""
    for _ in range(3):
        swipe(feed, down=True, area=(0.40, 0.28, 0.60, 0.75), distance=(0.20, 0.28))
        pause(1.5)
        feed = read_target_video("恢复指定视频计奖", 6)
        badge = feed.target_video_badge()
        if badge is None or badge.text == "赚钱中":
            return feed
    return feed


def finish_target_video_clip(initial: Screen) -> Screen:
    feed = initial
    watch = feed.target_video_watch_seconds()
    max_watch = min(120, max(60, (watch if watch is not None else 30) + 30))
    deadline = time.monotonic() + max_watch
    while True:
        badge = feed.target_video_badge()
        if badge is None:
            break
        if badge.text != "赚钱中":
            feed = resume_target_playback(feed)
            badge = feed.target_video_badge()
            if badge is None or badge.text != "赚钱中":
                break
        if not time.monotonic() < deadline:
            raise unknown(feed, "指定视频计奖超时")
        feed = keep_feed_active(feed)
        if feed.target_video_offer() is not None or feed.rest_reminder():
            break
    return feed


def open_target_video_settlement(feed: Screen) -> Screen:
    pause_after_task("指定视频任务")
    back = feed.target_video_back()
    if back is not None:
        tap(back, feed)
    else:
        exit_after_task(feed, "指定视频退出")
    return wait_for_daily(
        "读取指定视频结算",
        12,
        known_popup=lambda screen: screen.target_video_offer() is not None,
        until=lambda screen: screen.task_page() or screen.target_video_offer() is not None,
    )


def run_target_video(initial: Screen) -> Tuple[Screen, bool]:
    before: Optional[Screen] = None
    offer = initial.target_video_offer()
    if offer is not None:
        tap(offer[0], initial)
        feed = read_target_video("恢复指定视频", 12)
    elif initial.target_video_badge() is not None:
        feed = initial
    else:
        page, entry = _search_task_list(initial, lambda screen: screen.button_for(TaskKind.target_video),
                                         row=lambda screen: screen.task_row(TaskKind.target_video))
        if entry is None or page.balance() is None:
            task_log.write("当前没有可执行的指定视频入口", warning=True)
            return (reach_task_page(), False)
        before = page
        task_log.observe(page)
        tap(entry, page, quick=True, locate=lambda screen: _task_button(screen, TaskKind.target_video))
        feed = read_target_video("进入指定视频页", 18)

    clips = 3
    task_log.set_progress(f"0/{clips}", announce=False)
    task_log.write("开始一批指定视频")
    badge = feed.target_video_badge()
    if (badge is not None and badge.text == "已暂停"
            and (before is None or before.balance() is None
                 or (feed.target_video_coins() or 0) <= (before.balance() or 0))):
        feed = next_target_video(feed)
    for watched in range(1, clips + 1):
        feed = finish_target_video_clip(feed)
        task_log.set_progress(f"{watched}/{clips}", announce=False)
        coins = feed.target_video_coins()
        task_log.write(f"本条计奖已暂停，视频页显示 {coins} 金币" if coins is not None else "本条计奖已暂停")
        if watched < clips:
            feed = next_target_video(feed)

    returned = open_target_video_settlement(feed)
    offer = returned.target_video_offer()
    if offer is not None:
        tap(offer[0], returned)
        task_log.write(f"按页面提示继续观看 {offer[1]} 秒")
        feed = read_target_video("继续领指定视频金币", 12)
        deadline = time.monotonic() + offer[1]
        for _ in range(3):
            badge = feed.target_video_badge()
            if badge is not None and badge.text == "已暂停":
                feed = next_target_video(feed)
            feed = finish_target_video_clip(feed)
            if time.monotonic() >= deadline:
                break
        returned = open_target_video_settlement(feed)
    if returned.target_video_offer() is not None:
        task_log.write("续看后仍有「继续领金币」提示，已停在提示页等待结算", warning=True)
        return (returned, False)

    if before is None or before.balance() is None:
        task_log.observe(returned)
        task_log.write("已返回任务页，本次从视频页续跑，起始金币未读到", warning=True)
        return (returned, False)
    coins = before.balance()
    result = settle_reward(TaskKind.target_video, before, returned, False)
    task_log.observe(result[0])
    if result[1]:
        ending = result[0].balance()
        if ending is not None:
            task_log.credit(ending - coins)
    else:
        task_log.write("应用提示「金币溜走了」，未确认到账" if result[2] else "任务页余额未确认增加", warning=True)
    return (result[0], result[1])


# ---- 每日任务 -----------------------------------------------------------


def find_daily_entry(
    task: DailyTask,
    initial: Screen,
) -> Tuple[Screen, Optional[ScreenText], Optional[str]]:
    screen, entry = _search_task_list(
        initial, lambda page: page.daily_entry(task),
        row=lambda page: page.daily_text("^" + re.escape(task.value), x=(0, 0.66), y=(0.10, 0.88)),
    )
    if entry is None:
        return (screen, None, None)
    return (screen, entry[0], entry[1])


def finish_daily_sign_in(panel: Screen) -> Optional[str]:
    action = panel.daily_text("^签到领", x=(0.25, 0.75), y=(0.49, 0.71))
    if action is not None:
        streak_line = panel.daily_text("连续签到[0-9]+天", y=(0.34, 0.52))
        streak = streak_line.text if streak_line is not None else None
        tap(action, panel)

        def matched(screen: Screen) -> bool:
            if not screen.daily_sign_in_panel():
                return False
            if screen.daily_text("打开签到提醒|签到奖励|今日已签到", y=(0.32, 0.75)) is not None:
                return True
            updated_line = screen.daily_text("连续签到[0-9]+天", y=(0.34, 0.52))
            updated = updated_line.text if updated_line is not None else None
            return (streak is not None and updated is not None and updated != streak
                    and screen.daily_text("^签到领", x=(0.25, 0.75), y=(0.49, 0.71)) is None)

        final = wait_for_daily(
            "核对连续签到",
            10,
            known_popup=lambda item: item.daily_sign_in_panel(),
            until=matched,
        )
        result: Optional[str] = "确认已签到"
    else:
        if panel.daily_text("打开签到提醒|今日已签到", y=(0.32, 0.75)) is None:
            raise unknown(panel, "读取连续签到状态")
        final = panel
        result = None
    close_daily_panel(final, (0.804, 0.305), "关闭连续签到弹窗")
    return result


def finish_daily_wallet() -> Optional[str]:
    page = wait_for_daily(
        "打开天天领金币",
        15,
        known_popup=lambda screen: screen.daily_wallet_offer() is not None,
        until=lambda screen: screen.daily_wallet_card() is not None or screen.daily_wallet_offer() is not None,
    )
    offer = page.daily_wallet_offer()
    if offer is not None:
        close_daily_panel(page, offer, "关闭钱包推广弹窗")
        page = wait_for_daily(
            "读取钱包每日奖励",
            8,
            until=lambda screen: screen.daily_wallet_card() is not None and screen.daily_wallet_offer() is None,
        )

    def settled(screen: Screen) -> bool:
        card = screen.daily_wallet_card()
        if card is None:
            return False
        return screen.daily_text(
            "^今日已领|^明日再领",
            x=(0.05, 0.91),
            y=(card.y + 0.06, card.y + 0.16),
        ) is not None

    if settled(page):
        return None
    card = page.daily_wallet_card()
    row = None
    if card is not None:
        row = page.daily_text("^今日可领", x=(0.05, 0.48), y=(card.y + 0.06, card.y + 0.16))
    action = None
    if row is not None:
        action = page.daily_text("^领取$", x=(0.65, 0.91), y=(row.y - 0.025, row.y + 0.025))
    if action is None:
        raise unknown(page, "读取钱包每日奖励")
    tap(action, page)
    wait_for_daily("核对钱包每日奖励", 10, until=settled)
    return "确认已领钱包每日金币"


def finish_daily_week() -> Optional[str]:
    def settled(screen: Screen) -> bool:
        return screen.daily_week_receipt() or (
            screen.daily_week_page()
            and screen.daily_text("今日已领|明日再来", y=(0.66, 0.86)) is not None
        )

    page = wait_for_daily(
        "打开7天签到",
        15,
        known_popup=settled,
        until=lambda screen: screen.daily_week_page() or settled(screen),
    )
    if settled(page):
        return None
    action = page.daily_text("^立即领取$", x=(0.30, 0.70), y=(0.70, 0.84))
    if action is None:
        raise unknown(page, "读取7天签到领取状态")
    tap(action, page)
    wait_for_daily("核对7天签到奖励", 10, known_popup=lambda screen: screen.daily_week_receipt(), until=settled)
    return "确认已领7天签到的今日金币"


def finish_daily_hammer() -> Optional[str]:
    def settled(screen: Screen) -> bool:
        return screen.daily_hammer_page() and screen.daily_text("今日已锤|明日再来", y=(0.54, 0.89)) is not None

    def receipt(screen: Screen) -> bool:
        return screen.daily_hammer_page() and screen.daily_text("锤开啦|今日锤得", y=(0.20, 0.60)) is not None

    page = wait_for_daily(
        "打开每天锤一下",
        15,
        until=lambda screen: screen.daily_hammer_page() and not screen.daily_hammer_reminder(),
    )
    if settled(page):
        return None
    action = page.daily_text("^锤一下$", x=(0.28, 0.72), y=(0.74, 0.91))
    if action is None:
        raise unknown(page, "读取锤子任务状态")
    tap(action, page)
    result = wait_for_daily(
        "核对锤子任务",
        12,
        known_popup=receipt,
        until=lambda screen: settled(screen) or receipt(screen),
    )
    if receipt(result):
        accept = result.daily_text("^开心收下$", x=(0.25, 0.75), y=(0.48, 0.82))
        if accept is not None:
            tap(accept, result)
            wait_for_daily("核对今日锤子状态", 8, until=settled)
    return "确认今日已锤"


def finish_daily_reservation() -> Optional[str]:
    # 新版页面：先领今日（直接领 240 / 看视频 10 秒领 720），再预约明日。
    page = wait_for_daily(
        "打开天天预约领金币",
        15,
        until=lambda screen: (screen.daily_reservation_page()
                              or screen.daily_reservation_receipt()
                              or screen.daily_reservation_booked()),
    )
    collected = False
    direct = page.daily_text(r"^直接领", x=(0.05, 0.95), y=(0.45, 0.82))
    if direct is not None:
        tap(direct, page)
        pause(1.5)
        page = capture()
        accept = page.daily_text(r"^(开心收下|领取|立即领取)$", x=(0.2, 0.8), y=(0.3, 0.9))
        if accept is not None:
            tap(accept, page)
            collected = True
            pause(1.0)
            page = capture()
    reserve = page.daily_text(r"^(立即预约领取|预约明日领取|立即预约)$", x=(0.15, 0.85), y=(0.3, 0.92))
    if reserve is not None:
        tap(reserve, page)
        pause(1.5)
        page = wait_for_daily(
            "核对明日预约",
            10,
            until=lambda screen: (screen.daily_reservation_booked()
                                  or screen.daily_text(r"^恭喜预约成功$", y=(0.2, 0.9)) is not None),
        )
    dismiss = (page.daily_text(r"^不用提醒我也能来$", x=(0.15, 0.85), y=(0.4, 0.9))
               or page.daily_text(r"^(开心收下|知道了|关闭)$", x=(0.2, 0.8), y=(0.3, 0.9)))
    if dismiss is not None:
        tap(dismiss, page)
        pause(0.8)
    if collected:
        return "今日金币已领，明日已预约"
    return "已预约明日金币"


def finish_daily_reservation_legacy() -> Optional[str]:
    def after_claim(screen: Screen) -> bool:
        return (screen.daily_reservation_receipt() or screen.daily_reservation_button() is not None
                or screen.daily_reservation_booked())

    def known_panel(screen: Screen) -> bool:
        return screen.daily_reservation_receipt() or screen.daily_reservation_booked()

    page = wait_for_daily(
        "打开天天预约领金币",
        15,
        known_popup=known_panel,
        until=lambda screen: after_claim(screen) or screen.daily_reservation_claim() is not None,
    )
    collected_today = False
    if not after_claim(page):
        direct = page.daily_reservation_claim()
        if direct is not None:
            tap(direct, page)
            page = wait_for_daily("核对预约金币领取", 12, known_popup=known_panel, until=after_claim)
            collected_today = True
            task_log.set_progress("今日金币已领")
    if page.daily_reservation_receipt():
        accept = (page.daily_text("^开心收下$", x=(0.25, 0.75), y=(0.35, 0.88))
                  or page.daily_text("^继续预约明日金币$", x=(0.25, 0.75), y=(0.35, 0.88)))
        if accept is None:
            raise unknown(page, "读取预约金币到账弹窗")
        tap(accept, page)
        page = wait_for_daily(
            "读取次日预约状态",
            10,
            known_popup=lambda screen: screen.daily_reservation_booked(),
            until=lambda screen: (not screen.daily_reservation_receipt()
                                  and (screen.daily_reservation_button() is not None
                                       or screen.daily_reservation_booked())),
        )
    booked_tomorrow = False
    if not page.daily_reservation_booked():
        reserve = page.daily_reservation_button()
        if reserve is None:
            raise unknown(page, "读取次日预约入口")
        tap(reserve, page)
        page = wait_for_daily(
            "核对次日预约",
            12,
            known_popup=lambda screen: screen.daily_reservation_booked(),
            until=lambda screen: screen.daily_reservation_booked(),
        )
        booked_tomorrow = True
    dismiss = page.daily_text("^不用提醒我也能来$", x=(0.24, 0.76), y=(0.48, 0.88))
    if dismiss is not None:
        tap(dismiss, page)
        pause(0.7)
    if collected_today:
        return "确认今日金币已领，次日已预约"
    return "确认次日已预约" if booked_tomorrow else None


def start_task_earning(key: str, coins: int | None, *, fallback_label: str | None = None) -> earnings.TaskEarnings:
    task = DOUYIN_TASKS.get(key)
    label = task[0] if task is not None else fallback_label or key
    return earnings.start("douyin", label, coins, task_key=key, serial=device_serial())


def run_daily(tasks: Optional[Sequence["DailyTask"]] = None, *, record_earnings: bool = True,
              initial: Screen | None = None) -> bool:
    confirmed = "已确认"
    skipped = "已跳过"
    failed = "未确认"

    results: List[Tuple[DailyTask, str, str]] = []
    starting_balance: Optional[int] = None
    started_task = False

    def observe_before_task(screen: Screen) -> None:
        nonlocal starting_balance
        task_log.observe(screen)
        if not started_task and starting_balance is None:
            starting_balance = screen.balance()

    def record(task: DailyTask, status: str, detail: str) -> None:
        results.append((task, status, detail))
        task_log.set_progress(status, announce=False)
        task_log.write(detail, warning=status == failed)

    for task in (tasks if tasks else DailyTask):
        task_log.begin(None, label=task.value)
        if initial is None:
            _prepare_screen()
        key = next(key for key, daily in DAILY_MAP.items() if daily == task)
        attempt = None
        coins_before = None
        coins_after = None
        earning_status = "interrupted"
        try:
            page = initial if initial is not None else _top_task_list(reach_task_page(daily_mode=True, prepare_task=True))
            initial = None
            observe_before_task(page)
            coins_before = page.balance()
            entry = None
            reason = None
            if task != DailyTask.sign_in or not page.daily_sign_in_panel():
                page, entry, reason = find_daily_entry(task, page)
                observe_before_task(page)
                confirmed_coins = page.balance()
                if confirmed_coins is not None:
                    coins_before = confirmed_coins
            if record_earnings:
                attempt = start_task_earning(key, coins_before)
            if entry is not None:
                started_task = True

                def locate_daily(current: Screen) -> ScreenText | None:
                    _, result = _read_task_entry(current, lambda item: item.daily_entry(task))
                    return result[0] if result is not None else None

                tap(entry, page, locate=locate_daily)
            elif task != DailyTask.sign_in or not page.daily_sign_in_panel():
                earning_status = "skipped"
                coins_after = page.balance()
                record(task, skipped, reason or "任务列表未显示该项入口")
                continue
            started_task = True
            task_log.write("开始任务")
            result: Optional[str]
            if task == DailyTask.sign_in:
                source = page
                if not source.daily_sign_in_panel():
                    source = wait_for_daily(
                        "打开连续签到",
                        12,
                        known_popup=lambda screen: screen.daily_sign_in_panel(),
                        until=lambda screen: screen.daily_sign_in_panel(),
                    )
                result = finish_daily_sign_in(source)
            elif task == DailyTask.wallet:
                result = finish_daily_wallet()
            elif task == DailyTask.week:
                result = finish_daily_week()
            elif task == DailyTask.reservation:
                result = finish_daily_reservation()
            else:
                result = finish_daily_hammer()
            try:
                returned = reach_task_page(daily_mode=True)
                task_log.observe(returned)
                coins_after = returned.balance()
            except Exception:  # noqa: BLE001 - 与 Swift 的 try? 一致
                pass
            earning_status = "skipped" if result is None else "complete"
            record(task, skipped if result is None else confirmed, result or "今日已完成或已预约")
        except DailyTaskSkipped as blocked:
            earning_status = "skipped"
            record(task, skipped, blocked.reason)
        except UnresolvedScreen as error:
            earning_status = "unconfirmed"
            record(task, failed, str(error))
            return False
        except Exception as error:  # noqa: BLE001 - 单任务失败不中断整轮
            record(task, failed, str(error))
        finally:
            if record_earnings:
                if attempt is None:
                    attempt = start_task_earning(key, coins_before)
                attempt.finish(coins_after, earning_status)

    task_log.begin(None, label="每日任务")
    final_page: Optional[Screen] = None
    final_error: Optional[Exception] = None
    try:
        final_page = reach_task_page(daily_mode=True)
    except Exception as error:  # noqa: BLE001 - 汇总结束后再抛出
        final_error = error
    returned = final_page
    if returned is not None:
        task_log.observe(returned)
    ending_balance = returned.balance() if returned is not None else None

    task_log.begin(None, label="每日任务汇总")
    for task, status, detail in results:
        task_log.set_progress(status, announce=False)
        task_log.write(f"{task.value} · {detail}", warning=status == failed)
    done_count = sum(1 for item in results if item[1] == confirmed)
    skipped_count = sum(1 for item in results if item[1] == skipped)
    failed_count = len(results) - done_count - skipped_count
    start_text = str(starting_balance) if starting_balance is not None else "未读到"
    end_text = str(ending_balance) if ending_balance is not None else "未读到"
    coins = f"本轮金币 {start_text} → {end_text}"
    if starting_balance is not None and ending_balance is not None:
        change = ending_balance - starting_balance
        coins += f"，净变化 {'+' if change > 0 else ''}{change}"
    task_log.begin(None, label="每日任务")
    task_log.set_progress(f"确认{done_count}项，跳过{skipped_count}项，未确认{failed_count}项", announce=False)
    task_log.write(coins)
    if final_error is not None:
        raise final_error
    return failed_count == 0


# ---- 入口 ---------------------------------------------------------------


def run(tasks: Sequence[TaskKind], *, record_earnings: bool = True, initial: Screen | None = None) -> bool:
    all_credited = True
    dedicated_video = list(tasks) == [TaskKind.video]
    task_log.begin(tasks[0] if len(tasks) == 1 else None)
    page = initial
    if page is None:
        _prepare_screen()
        try:
            page = _top_task_list(reach_task_page(ignore_rest_reminder=dedicated_video, prepare_task=True))
        except BaseException:
            if record_earnings and tasks:
                task = tasks[0]
                start_task_earning(task.value, None, fallback_label=task.label).finish(None, "interrupted")
            raise

    for index, task in enumerate(tasks):
        task_log.begin(task)
        if index:
            _prepare_screen()
        before = None
        coins = None
        try:
            if index or not getattr(page, "_task_list_reset", False):
                page = _top_task_list(reach_task_page(ignore_rest_reminder=dedicated_video, prepare_task=True))
            if task != TaskKind.target_video and page.task_page():
                page, _ = _search_task_list(page, lambda item: item.button_for(task),
                                            row=lambda item: item.task_row(task))
            coins = page.balance()
            task_log.observe(page)
        except BaseException:
            if record_earnings:
                start_task_earning(task.value, coins, fallback_label=task.label).finish(None, "interrupted")
            raise
        coins_after = None
        earning_status = "interrupted"
        attempt = None
        if record_earnings:
            attempt = start_task_earning(task.value, coins, fallback_label=task.label)
        try:
            if task == TaskKind.target_video:
                result = run_target_video(page)
                page = result[0]
                coins_after = page.balance()
                earning_status = "complete" if result[1] else "unconfirmed"
                all_credited = all_credited and result[1]
                continue
            target = page.button_for(task)
            if coins is None or target is None or (task == TaskKind.shop and page.shopping_progress() is None):
                coins_after = coins
                earning_status = "skipped"
                task_log.write("当前没有可执行的入口，跳过", warning=True)
                all_credited = False
                continue
            before = page
            task_log.write("开始任务")
            if task == TaskKind.video:
                returned, video_claimed = finish_video(page, until_complete=dedicated_video)
            elif task == TaskKind.ad:
                tap(target, page)
                returned = finish_ad()
                video_claimed = False
            else:
                returned = finish_shopping(page)
                video_claimed = False
            result = settle_reward(task, before, returned, video_claimed)
            page = result[0]
            coins_after = page.balance()
            if coins_after is None:
                raise unknown(page, "核对金币余额")
            task_log.observe(page)
            if task == TaskKind.ad:
                task_log.set_progress("结算已核对", announce=False)
            if result[1]:
                if task == TaskKind.video:
                    task_log.write(f"本次连续看视频合计确认到账 +{coins_after - coins} 金币")
                else:
                    task_log.credit(coins_after - coins)
            else:
                task_log.write("抖音提示「金币溜走了」，未确认到账" if result[2] else "未确认到账", warning=True)
            earning_status = "complete" if result[1] else "unconfirmed"
            all_credited = all_credited and result[1]
        except (ForegroundError, CommandFailure) as error:
            if task == TaskKind.target_video or before is None:
                raise
            task_log.write(f"{error}，等待恢复并核对当前任务", warning=True)
            try:
                page, credited = recover_task(task, before)
            except UnresolvedScreen:
                earning_status = "unconfirmed"
                return False
            except (ForegroundError, CommandFailure, RunError, ScreenRecognitionError):
                page = reach_task_page()
                task_log.observe(page, announce=True)
                credited = False
            coins_after = page.balance()
            earning_status = "complete" if credited else "unconfirmed"
            all_credited = all_credited and credited
        except UnresolvedScreen as error:
            earning_status = "unconfirmed"
            task_log.write(str(error), warning=True)
            return False
        except Exception as error:  # noqa: BLE001 - 单任务失败继续处理后续任务
            all_credited = False
            if task == TaskKind.target_video:
                task_log.write(str(error), warning=True)
                break
            task_log.write(f"{error}，尝试返回任务页", warning=True)
            page = reach_task_page()
            coins_after = page.balance()
        finally:
            if attempt is not None:
                attempt.finish(coins_after, earning_status)
    return all_credited


# ---- 单任务入口（控制台按钮） ------------------------------------------

DOUYIN_TASKS: dict[str, tuple[str, str]] = {
    "chest": ("开宝箱得金币", "repeat"),
    "video": ("连续看视频", "repeat"),
    "shop": ("逛街赚钱", "repeat"),
    "reserve": ("预约领金币", "daily"),
    "ad": ("看广告赚金币", "repeat"),
    "wallet": ("天天领金币", "repeat"),
    "target-video": ("连续刷指定视频赚金币", "repeat"),
    "week": ("7日签到必拿", "daily"),
    "hammer": ("每天锤一下领现金", "daily"),
    "shortcut": ("添加抖音商城到桌面", "once"),
    "sign-in": ("明日签到", "daily"),
}

TASK_ORDER = ("chest", "video", "reserve", "ad", "wallet", "target-video",
              "week", "hammer", "shortcut", "sign-in")
FULL_AUTO_ORDER = ("chest", "ad", "shop")

DAILY_MAP = {
    "sign-in": DailyTask.sign_in,
    "reserve": DailyTask.reservation,
    "wallet": DailyTask.wallet,
    "week": DailyTask.week,
    "hammer": DailyTask.hammer,
}


def _raw_screen() -> Screen:
    """不校验前台，用来看系统弹窗。"""
    return Screen(adb("exec-out", "screencap", "-p"))


def run_log_event_tap(label: str, x: int, y: int, *, wait: float | None = None) -> None:
    progress.emit(progress.APP_DOUYIN, task_log.label, "点击", kind="tap",
                  tap=(label, x, y), wait=wait)


def _row_button(screen: Screen, keyword: str,
                buttons: Iterable[str]) -> Optional[Tuple[ScreenText, ScreenText]]:
    rows = [line for line in screen.lines if line.x < 0.66 and 0.12 <= line.y <= 0.88
            and line.text.startswith(keyword)]
    if len(rows) != 1:
        return None
    row = rows[0]
    choices = [line for line in screen.lines if 0.66 < line.x < 0.98 and abs(line.y - row.y) <= 0.047
               and 0.13 <= line.y <= 0.87 and line.text.strip() in buttons]
    return (choices[0], row) if len(choices) == 1 else None


VIDEO_BOOST_PATTERN = r"看(?:广告|视频)(?:再赚|翻倍).*"
CHEST_BOOST_PATTERN = r"看广告再赚.*"


def _parse_boost_coins(text: str) -> int | None:
    match = re.fullmatch(
        r"看(?:广告|视频)(?:再赚|翻倍)\s*[+＋]?\s*(\d{1,3}(?:[,，]\d{3})+|\d{1,7})"
        r"\s*(?:金[币市])?[。；;！!]?", text.strip(),
    )
    return int(re.sub(r"[,，]", "", match[1])) if match is not None else None


def _video_boost_coins(screen: Screen, button: ScreenText) -> int | None:
    if (amount := _parse_boost_coins(button.text)) is not None:
        return amount
    box = (
        max(0, round((button.min_x - .025) * screen.width)),
        max(0, round((button.y - .022) * screen.height)),
        min(screen.width, round((button.max_x + .025) * screen.width)),
        min(screen.height, round((button.y + .022) * screen.height)),
    )
    frame = ocr.Screen(screen.png, screen.width, screen.height, [])
    amounts = {amount for line in ocr.read_crop(frame, box) if (amount := _parse_boost_coins(line.text)) is not None}
    return amounts.pop() if len(amounts) == 1 else None


def _boost_video_reward(screen: Screen) -> Screen:
    boost = _confirmed_button(screen, VIDEO_BOOST_PATTERN, y=(.43, .76))
    if boost is None:
        return screen
    amount = _video_boost_coins(screen, boost)
    if amount is None:
        task_log.write("未核实视频奖励的膨胀金币，继续核对直接领取按钮", warning=True)
        return screen
    if amount < 100:
        task_log.write(f"膨胀奖励 {amount} 金币，直接领取本档奖励")
        return screen
    task_log.write(f"视频奖励可再赚 {amount} 金币，进入广告")
    tap_text(boost, screen)
    for _ in range(6):
        page = capture()
        if _accumulated_reward(page) or _task_list_open(page):
            return page
        if (page.ad_badge() is not None or _ad_offer_present(page) or _ad_live_room(page)):
            return _watch_ad_rewards(page, return_to_video_tier=True)
        time.sleep(.65)
    if page.video_reward():
        task_log.write("膨胀广告入口仍在，继续核对直接领取按钮", warning=True)
        return page
    raise unknown(page, "确认视频奖励膨胀广告是否打开")


def _chest_reward_panel(screen: Screen) -> bool:
    return any(.20 <= line.x <= .80 and .24 <= line.y <= .61 and
               "获得开宝箱奖励" in re.sub(r"\s+", "", line.text) for line in screen.lines)


def _chest_boost_coins(screen: Screen, button: ScreenText) -> int | None:
    if (amount := _parse_boost_coins(button.text)) is not None:
        return amount
    amounts = {
        amount for line in screen.lines
        if button.max_x - .005 <= line.min_x <= button.max_x + .12 and line.max_x <= .86
        and abs(line.y - button.y) <= .015
        and (amount := _parse_boost_coins(f"看广告再赚 {line.text}")) is not None
    }
    if amounts:
        return amounts.pop() if len(amounts) == 1 else None
    return _video_boost_coins(screen, button)


def _settle_chest(screen: Screen) -> Screen:
    deadline = time.monotonic() + 18
    seen_reward = boost_offered = boost_clicked = dismissed = False
    previous_amount: int | None = None
    stable_since = 0.0
    stable_frames = list_frames = 0
    while (now := time.monotonic()) < deadline:
        if boost_clicked and (followup := _chest_ad_followup(screen, settled=True)) is not None:
            task_log.write("宝箱结算后仍可领取奖励，继续观看")
            tap_text(followup, screen)
            screen = _watch_ad_rewards(capture(), return_to_chest=True)
            deadline = time.monotonic() + 18
            dismissed = False
            list_frames = 0
            continue
        if _chest_reward_panel(screen):
            seen_reward = True
            list_frames = 0
            boost = _confirmed_button(screen, CHEST_BOOST_PATTERN, x=(.20, .80), y=(.41, .81))
            if not boost_clicked and boost is not None:
                boost_offered = True
                amount = _chest_boost_coins(screen, boost)
                if amount and amount == previous_amount:
                    stable_frames += 1
                else:
                    previous_amount, stable_since, stable_frames = amount, now, 1
                if amount and stable_frames >= 3 and now - stable_since >= 1.0:
                    task_log.write(f"宝箱广告奖励数字已稳定，可再赚 {amount} 金币")
                    tap_text(boost, screen)
                    boost_clicked = True
                    screen = _watch_ad_rewards(capture(), return_to_chest=True)
                    deadline = time.monotonic() + 18
                    continue
            else:
                previous_amount, stable_frames = None, 0
                receive = _confirmed_button(screen, r"开心收下|收下(?:金币)?|直接领取|立即领取", y=(.45, .84))
                unavailable = any("暂无广告" in line.text or "广告暂不可用" in line.text for line in screen.lines
                                  if .20 <= line.x <= .80 and .29 <= line.y <= .81)
                if (boost_clicked or unavailable) and not dismissed:
                    if receive is None:
                        receive = _confirmed_button(screen, r"[×xX]", x=(.67, .95), y=(.20, .44))
                    if receive is not None:
                        tap_text(receive, screen)
                        dismissed = True
        else:
            previous_amount, stable_frames = None, 0
            if boost_clicked and (_ad_offer_present(screen) or _accumulated_reward(screen)
                                  or (not screen.task_page() and screen.ad_badge() is not None)
                                  or _ad_live_room(screen)):
                screen = _watch_ad_rewards(screen, return_to_chest=True)
                deadline = time.monotonic() + 18
                list_frames = 0
                continue
            settled = seen_reward and (boost_clicked or not boost_offered or dismissed)
            list_frames = list_frames + 1 if settled and _task_list_open(screen) else 0
            if list_frames >= 2:
                task_log.write("宝箱奖励已结算，返回赚钱任务页")
                return screen
        time.sleep(.55)
        screen = capture()
    raise unknown(screen, "确认宝箱奖励、滚动金币或后续广告结算")


CHEST_X, CHEST_Y = (.67, .98), (.68, .95)
CHEST_LABEL = r"开(?:宝)?箱(?:得金币)?"
CHEST_READY = "开宝箱得金币"


def _chest_label(lines: Sequence[ScreenText]) -> ScreenText | None:
    hits = []
    for line in lines:
        if not (CHEST_X[0] <= line.x <= CHEST_X[1] and CHEST_Y[0] <= line.y <= CHEST_Y[1]):
            continue
        text = re.sub(r"\s+", "", line.text)
        # 720p 斜体标签会读成「开至葙得金币」，局部 OCR 还可能带上右侧圆角。
        if re.fullmatch(CHEST_LABEL, text) or (
            .72 <= line.x <= .95 and .78 <= line.y <= .92
            and re.fullmatch(r"开[宝至][箱葙]得金[币市][）)]?", text)
        ):
            hits.append(ScreenText(CHEST_READY, line.bounds))
        elif (.78 <= line.x <= .91 and .80 <= line.y <= .92
              and re.fullmatch(r"(?:\d{1,2}分)?[0-5]?\d[秒耖]后领(?:取)?", text)):
            hits.append(ScreenText(text.replace("耖", "秒"), line.bounds))
    return hits[0] if len(hits) == 1 else None


def _chest_badge(screen: Screen) -> ScreenText | None:
    if not _task_list_open(screen):
        return None
    if not hasattr(screen, "_chest_entry"):
        _, chest = _read_task_entry(screen, lambda page: _chest_label(page.lines))
        if chest is None and screen.png and screen.height > screen.width:
            frame = ocr.Screen(screen.png, screen.width, screen.height, [])
            bounds = (round(.69 * screen.width), round(.84 * screen.height),
                      round(.99 * screen.width), round(.895 * screen.height))
            cropped = ocr.read_crop(frame, bounds)
            chest = _chest_label([ScreenText(line.text, (line.min_x, line.min_y, line.w, line.h))
                                  for line in cropped])
        screen._chest_entry = chest
    return screen._chest_entry


def run_chest(initial: Screen | None = None) -> Screen:
    screen = initial if initial is not None else _top_task_list(reach_task_page(prepare_task=True))
    chest = _chest_badge(screen)
    if chest is not None:
        if chest.text != CHEST_READY:
            raise DailyTaskSkipped(f"宝箱冷却中，{chest.text}，本次跳过")
        tap(chest, screen, locate=_chest_badge)
    elif not _task_list_open(screen) or not tap_named_control(
            screen, CHEST_LABEL, x=CHEST_X, y=CHEST_Y, label="开宝箱"):
        raise RunError("没有找到可点击的宝箱按钮")
    return _settle_chest(capture())


def run_shortcut(initial: Screen | None = None) -> str:
    keywords, buttons = ("添加抖音商城到桌面",), ("去添加", "立即添加", "添加", "已添加")
    screen, button = _find_entry_generic(keywords, buttons, initial=initial)
    if button is None:
        _screen, already = _find_entry_generic(("打开抖音商城小组件", "添加抖音商城"),
                                               ("去打开", "打开", "去添加"))
        if already is not None:
            return "之前已经添加过（入口已变成「打开抖音商城小组件」）"
        raise RunError("任务列表里没有「添加抖音商城到桌面」入口")
    if "已添加" in button.text:
        return "之前已经添加过"
    _tap_generic_entry(screen, button, keywords, buttons)
    pause(2.0)
    added = False
    for _ in range(3):
        try:
            system = _raw_screen()
        except Exception:  # noqa: BLE001 - 截图失败时交给下一步
            break
        labels = ("添加", "添加到主屏幕")
        if any(matches(line.text, r"添加.*(?:主屏幕|桌面)") for line in system.lines):
            labels += ("确定", "允许")
        confirm = max((line for line in system.lines if line.text.strip() in labels),
                      key=lambda line: line.y, default=None)
        if confirm is None:
            break
        tap(confirm, system, quick=True, system_dialog=True)
        added = True
        pause(1.5)
    if not added:
        task_log.write("没有看到系统确认弹窗，可能已直接添加")
    check_foreground()
    reach_task_page()
    return "已添加到桌面"


GENERIC_DAILY: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "week": (("7天签到", "7日签到"), ("去领取", "立即领取", "领取")),
    "hammer": (("每天锤一下", "锤一下"), ("锤一下", "去锤", "去完成")),
    "wallet": (("天天领金币",), ("去领取", "去完成", "领取")),
    "sign-in": (("明日签到", "连续签到"), ("去查看", "去签到", "去领取")),
    "reserve": (("明日0点", "预约领金币", "天天预约"), ("去预约", "立即预约领取", "去领取")),
}
CLAIM_BUTTONS = ("立即领取", "开心收下", "领取", "拆开礼包", "看广告领取", "继续预约明日金币")


def _generic_button(screen: Screen, keywords: Sequence[str], buttons: Sequence[str]) -> ScreenText | None:
    for keyword in keywords:
        found = _row_button(screen, keyword, buttons)
        if found is not None:
            return found[0]
    return None


def _find_entry_generic(keywords: Sequence[str], buttons: Sequence[str],
                        tries: int = 12, *, initial: Screen | None = None) -> Tuple[Screen, Optional[ScreenText]]:
    page = initial if initial is not None else reach_task_page(prepare_task=True)
    return _search_task_list(page, lambda screen: _generic_button(screen, keywords, buttons), tries=tries)


def _tap_generic_entry(screen: Screen, button: ScreenText, keywords: Sequence[str], buttons: Sequence[str]) -> None:
    tap(button, screen, locate=lambda page: _read_task_entry(
        page, lambda item: _generic_button(item, keywords, buttons),
    )[1])


def _accumulated_reward(screen: Screen) -> bool:
    return any(0.25 <= line.x <= 0.75 and 0.29 <= line.y <= 0.55 and re.search(
        r"看广告已累计获得|恭喜(?:已)?累计(?:获得|获取)(?:奖励|金币|[\d+＋])", line.text,
    ) for line in screen.lines)


def _receive_accumulated_reward(screen: Screen) -> Screen:
    if not _accumulated_reward(screen):
        raise UnresolvedScreen("未识别到累计奖励弹窗")
    button = _confirmed_button(screen, r"评价并(?:收下(?:金币|奖励)?|关闭)|开心收下|直接领取|收下金币")
    if button is None:
        raise unknown(screen, "确认累计奖励的收下按钮")
    tap_text(button, screen)
    for _ in range(4):
        fresh = capture()
        if not _accumulated_reward(fresh):
            return fresh
        time.sleep(0.6)
    raise UnresolvedScreen("累计奖励按钮已点击，弹窗尚未关闭")


def _ad_offer_titles(screen: Screen) -> list[ScreenText]:
    return [line for line in screen.lines if .25 <= line.x <= .75 and .28 <= line.y <= .53
            and re.search(r"再看(?:一|1)个视频.*(?:额外|获得|领取)", line.text)]


def _ad_offer_present(screen: Screen) -> bool:
    return bool(_ad_offer_titles(screen))


def _ad_red_digits(screen: Screen) -> int | None:
    """从续看标题和领取按钮之间提取大号红字，排除小号加号和金币单位。"""
    if not screen.png or screen.width >= screen.height:
        return None
    titles = _ad_offer_titles(screen)
    button = _confirmed_button(screen, r"领取奖励", y=(.46, .74))
    if len(titles) != 1 or button is None or not .04 <= button.min_y - titles[0].max_y <= .19:
        return None
    from io import BytesIO

    try:
        from PIL import Image, ImageChops, ImageOps

        box = (round(.23 * screen.width), round((titles[0].max_y + .006) * screen.height),
               round(.77 * screen.width), round((button.min_y - .028) * screen.height))
        with Image.open(BytesIO(screen.png)) as source:
            red, green, _ = source.crop(box).convert("RGB").split()
        mask = ImageChops.subtract(red, green).point(lambda value: 255 if value >= 100 else 0)
        digits = []
        for span in re.finditer(rb"\x01+", bytes(mask.getprojection()[0])):
            left, right = span.span()
            bounds = mask.crop((left, 0, right, mask.height)).getbbox()
            if bounds is None:
                return None
            _, top, _, bottom = bounds
            if .023 <= (bottom - top) / screen.height <= .065:
                digits.append((left, top, right, bottom))
        if not 1 <= len(digits) <= 7:
            return None
        top, bottom = min(d[1] for d in digits), max(d[3] for d in digits)
        if any(d[3] - d[1] < .8 * (bottom - top) for d in digits):
            return None
        strip = ImageOps.invert(mask.crop((digits[0][0], top, digits[-1][2], bottom)))
        readings = []
        with tempfile.TemporaryDirectory(prefix="droidfleet-ocr-") as folder:
            path = Path(folder) / "amount.png"
            for height in (28, 40):
                size = (round(strip.width * height / strip.height), height)
                scaled = strip.resize(size, Image.Resampling.LANCZOS)
                padded = ImageOps.expand(scaled, border=20, fill=255)
                padded.save(path)
                lines = _payload_lines(_ocr_helper(["ocr", str(path)]))
                # 中文 OCR 有时整行漏掉较短的报价。只在空读时用数字模式复核同一块图。
                if not lines:
                    lines = _payload_lines(_ocr_helper(
                        ["num", str(path), "0", "0", str(padded.width), str(padded.height)]
                    ))
                if len(lines) != 1 or not re.fullmatch(rf"[0-9]{{{len(digits)}}}", lines[0].text):
                    return None
                readings.append(int(lines[0].text))
        return readings[0] if readings[0] == readings[1] else None
    except (ImportError, RunError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


def _ad_followup_coins(screen: Screen) -> int | None:
    amount_pattern = r"(\d{1,3}(?:[,，]\d{3})+|\d{1,7})"

    def read(lines: Iterable[ScreenText]) -> set[int]:
        amounts = set()
        for line in lines:
            if not (0.30 <= line.x <= 0.70 and 0.32 <= line.y <= 0.52):
                continue
            text = line.text.strip().lstrip(",，").lstrip()
            match = (re.search(rf"(?<![\d,，]){amount_pattern}\s*金[币市]", text)
                     or re.fullmatch(rf"[+＋]\s*{amount_pattern}\s*[。．.]?", text))
            if match:
                amounts.add(int(re.sub(r"[,，]", "", match[1])))
        return amounts

    amounts = read(screen.lines)
    if not amounts:
        frame = ocr.Screen(screen.png, screen.width, screen.height, [])
        bounds = (round(.28 * screen.width), round(.32 * screen.height),
                  round(.72 * screen.width), round(.52 * screen.height))
        amounts = read(ScreenText(line.text, (line.min_x, line.min_y, line.w, line.h))
                       for line in ocr.read_crop(frame, bounds))
    if not amounts:
        return _ad_red_digits(screen)
    return amounts.pop() if len(amounts) == 1 else None


def _ad_live_room(screen: Screen) -> bool:
    return not screen.task_page() and (
        any(.025 <= line.y <= .17 and re.search(r"本场点赞|更多直播|直播人气榜|小时榜|人气榜|直播带货", line.text)
            for line in screen.lines)
        or any(line.y >= .86 and line.x <= .40 and re.search(r"说点什么|说两句|发个弹幕", line.text)
               for line in screen.lines)
    )


def _ad_header_detail(screen: Screen) -> Screen:
    """倒计时或领取成功漏读时，先复核右上角，避免把结算控件当成外层关闭键。"""
    if not screen.png or screen.ad_badge() is not None or screen.task_page() or screen.width >= screen.height:
        return screen
    frame = ocr.Screen(screen.png, screen.width, screen.height, [])
    bounds = (round(.55 * screen.width), round(.022 * screen.height), screen.width, round(.14 * screen.height))
    lines = ocr.read_crop(frame, bounds)
    if not lines:
        return screen
    focused = copy(screen)
    focused.lines = [ScreenText(re.sub(r"\s+", "", line.text), (line.min_x, line.min_y, line.w, line.h))
                     for line in lines] + screen.lines
    return focused


def _ad_trailing_cross(screen: Screen, line: ScreenText, label: str = "×") -> ScreenText:
    """头像、人数或领取文字可能和 × 合并，只取整行最右侧的小方块。"""
    width = min(line.bounds[2], line.bounds[3] * screen.height / screen.width, .032)
    height = width * screen.width / screen.height
    return ScreenText(label, (line.max_x - width, line.y - height / 2, width, height))


def _ad_overlay_close(screen: Screen, *, live_hint: bool = False) -> ScreenText | None:
    """只在已辨认的广告详情页或直播间定位右上角关闭控件。"""
    from droidfleet import safety

    if (screen.width >= screen.height or screen.task_page() or screen.ad_badge() is not None
            or _ad_offer_present(screen) or _accumulated_reward(screen) or _chest_reward_panel(screen)):
        return None
    header = {line.text.strip() for line in screen.lines if .02 <= line.y <= .18}
    live = _ad_live_room(screen)
    detail = live or live_hint or bool(header & {"广告详情", "广告页", "关闭广告", "关闭直播间"})
    if not detail and not header & {"广告", "广告反馈"}:
        return None
    hits = []
    merged = []
    for line in screen.lines:
        if not (.028 <= line.y <= .115 and .90 <= line.max_x <= 1):
            continue
        text = safety.normalize(line.text)
        if re.fullmatch(r"关闭(?:广告|直播间)?", text) and line.min_x >= .79:
            hits.append(line)
        elif re.fullmatch(r"(?:更多直播|[\d.万千]+(?:人观看|观看|人在线)?)?[×✕✖xX]", text):
            hits.append(_ad_trailing_cross(screen, line))
        elif detail and line.bounds[2] > .12 and re.fullmatch(r"[^\u4e00-\u9fff]{1,16}[×✕✖xX]", text):
            merged.append(line)
        elif (live and line.bounds[2] > .15 and line.bounds[3] <= .052
              and .035 <= line.y <= .09 and .92 <= line.max_x <= .985
              and re.fullmatch(r".{1,18}[×✕✖xX]", text)
              and not re.search(r"秒|领取|奖励|金币|退出|关注|购买|下单|下载|安装|打开", text)
              and not safety.check(text[:-1])):
            # 人数与背景叠加可能读成「资艮×」，也可能把整条直播顶栏合并为一行。
            # 只为图标核验排除合并行，真实交叉笔画仍须落在行末，其他文字仍遮挡。
            merged.append(line)
    if hits:
        # 局部和整屏 OCR 可能给出同一控件的两份结果，位置不一致时不点。
        first = hits[0]
        return first if all(abs(line.x - first.x) < .025 and abs(line.y - first.y) < .012
                            for line in hits) else None
    if screen.png and detail:
        # 头像偶尔被读成杂符号。仅在寻找真实交叉笔画时排除该行，其他文字仍遮挡点击。
        visual = screen
        if merged:
            visual = copy(screen)
            visual.lines = [line for line in screen.lines if line not in merged]
        for near_y in (.051, .064, .077):
            point = close_icon((.944, near_y), visual)
            if point is not None and (not merged or any(
                    0 <= line.max_x - point[0] <= .032 and line.min_y <= point[1] <= line.max_y for line in merged)):
                x, y = point
                dy = .011 * screen.width / screen.height
                return ScreenText("×", (x - .011, y - dy, .022, 2 * dy))
    return None


def _ad_success_control(screen: Screen) -> ScreenText | None:
    badge = screen.ad_badge()
    if (badge is None or not screen.ad_finished() or _ad_offer_present(screen)
            or _accumulated_reward(screen) or _chest_reward_panel(screen)):
        return None
    text = badge.text.strip()
    if badge.max_x >= .88 and re.search(r"领取成功\s*[×✕✖xX]$", text):
        return _ad_trailing_cross(screen, badge, "领取成功旁的×")
    crosses = [line for line in screen.lines if re.fullmatch(r"[×✕✖xX]", line.text.strip())
               and line.x >= .88 and 0 <= line.min_x - badge.max_x <= .09 and abs(line.y - badge.y) <= .015]
    if len(crosses) == 1:
        return _ad_trailing_cross(screen, crosses[0], "领取成功旁的×")
    x, y, width, height = badge.bounds
    start = text.index("领取成功")
    # 旧版广告没有独立的关闭键，保留领取成功文字入口。
    unit = width / len(text)
    return ScreenText("领取成功", (x + start * unit, y, 4 * unit, height))


def _chest_ad_followup(screen: Screen, *, settled: bool) -> ScreenText | None:
    button = _confirmed_button(screen, r"领取奖励", y=(.40, .81))
    if button is not None and (_ad_offer_present(screen) or (not screen.ad_countdown() and (
        _chest_reward_panel(screen) or _accumulated_reward(screen) or (settled and screen.popup_suspected())
    ))):
        return button
    return None


def _return_after_slipped_reward(screen: Screen) -> Screen:
    """金币溜走是已知结算提示。回到赚钱任务，用余额判断是否到账。"""
    task_log.write("抖音提示金币溜走了，返回赚钱任务核对余额", warning=True)
    page = reach_task_page(prepare_task=True)
    page._reward_unconfirmed = True
    return page


def _confirm_ad_credit(status: str, *, slipped: bool, before: int | None, after: int | None) -> str:
    if status == "complete" and slipped and not (before is not None and after is not None and after > before):
        return "unconfirmed"
    return status


def _watch_ad_rewards(screen: Screen, *, return_to_video_tier: bool = False, return_to_chest: bool = False) -> Screen:
    step_timeout = 120
    deadline = time.monotonic() + step_timeout
    last_known = time.monotonic()
    diagnosed = False
    awaiting_new = False
    success_tapped = False
    declined = False
    seen_ad = False
    live_attempts = 0
    live_hint = False
    previous_close: ScreenText | None = None
    retry_close_at = 0.0
    slip_seen = False
    with progress.ad_countdown(progress.APP_DOUYIN, task_log.label, step_timeout) as observe:
        while time.monotonic() < deadline:
            now = time.monotonic()
            chest_followup = (_chest_ad_followup(screen, settled=success_tapped)
                              if return_to_chest else None)
            if chest_followup is None and _accumulated_reward(screen):
                after = _receive_accumulated_reward(screen)
                if return_to_video_tier or return_to_chest or _task_list_open(after):
                    return after
                return reach_task_page(prepare_task=True)
            offer = _ad_offer_present(screen) or chest_followup is not None
            if not offer and not _chest_reward_panel(screen):
                screen = _ad_header_detail(screen)
            slip = screen.reward_rejected() and screen.ad_seconds() is None and not offer
            if slip:
                if return_to_chest or return_to_video_tier:
                    raise UnresolvedScreen("广告页面提示金币未领取")
                if slip_seen:
                    return _return_after_slipped_reward(screen)
                slip_seen = True
            else:
                slip_seen = False
            live = _ad_live_room(screen)
            seen_ad = seen_ad or offer or live or screen.ad_badge() is not None
            if return_to_video_tier and seen_ad and screen.video_reward() and not awaiting_new and not offer:
                return screen
            if return_to_chest and seen_ad and _chest_reward_panel(screen) and not (awaiting_new or offer):
                return screen
            if ((success_tapped or declined or (return_to_chest and seen_ad))
                    and not (awaiting_new or offer) and _task_list_open(screen)):
                return screen

            candidate = None
            if offer:
                if not awaiting_new and not declined:
                    if return_to_chest:
                        button = chest_followup
                        keep_watching = True
                        note = "出现「领取奖励」，继续观看宝箱奖励广告"
                    else:
                        amount = _ad_followup_coins(screen)
                        keep_watching = amount is not None and amount >= 100
                        pattern = r"领取奖励" if keep_watching else r"坚持退出"
                        button = _confirmed_button(screen, pattern, y=(.46, .74)) if amount is not None else None
                        note = f"续看可得 {amount} 金币，{'继续观看' if keep_watching else '低于 100，结束续看'}"
                    if button is not None:
                        task_log.write(note)
                        tap_text(button, screen)
                        awaiting_new = keep_watching
                        declined = not keep_watching
                        if return_to_chest:
                            success_tapped = False
                        deadline = time.monotonic() + step_timeout
                        last_known = time.monotonic()
                        diagnosed = False
                        live_attempts = 0
                        live_hint = False
                        retry_close_at = 0.0
            elif (seconds := screen.ad_seconds()) is not None:
                observe(seconds)
                awaiting_new = False
                success_tapped = False
                diagnosed = live_hint = False
                last_known = now
            elif (not (success_tapped or declined) and (return_to_chest or not awaiting_new)
                  and (action := _ad_success_control(screen))):
                tap_text(action, screen)
                success_tapped = True
                awaiting_new = False
                diagnosed = live_hint = False
                last_known = now
            elif (seen_ad and not (declined or slip) and live_attempts < 2 and now >= retry_close_at):
                candidate = _ad_overlay_close(screen, live_hint=live_hint)
                if (candidate is not None and previous_close is not None
                        and abs(previous_close.x - candidate.x) < .02
                        and abs(previous_close.y - candidate.y) < .01):
                    tap_bounds(candidate.pixel_bounds(screen.width, screen.height), screen,
                               "广告或直播页右上角关闭", quick=True)
                    task_log.write("已点击关闭，重新核对广告倒计时或「领取成功」")
                    live_attempts += 1
                    candidate = None
                    success_tapped = diagnosed = live_hint = False
                    last_known = time.monotonic()
                    retry_close_at = last_known + 5
            # 首次定位可能恰好落在异常退出的边界，给关闭键一次复核机会。
            confirming_close = candidate is not None and previous_close is None
            previous_close = candidate
            if now - last_known >= 14 and not confirming_close:
                if diagnosed:
                    if offer and not (awaiting_new or declined or return_to_chest):
                        raise unknown(screen, "已识别续看弹窗，未能核实金币金额或对应按钮", diagnosed=True)
                    raise unknown(screen, "未确认广告倒计时、续看金额或累计结算", diagnosed=True)
                diagnosed = True
                decision = diagnose_screen(progress.APP_DOUYIN, "识别广告当前阶段，仅供重新核对", screen.png, timeout=20)
                if decision is not None:
                    task_log.write(f"本地 AI 判断：{decision.reason}")
                    # 只作场景提示。关闭键仍须在后续两帧独立定位，不采信模型给出的点击坐标。
                    live_hint = seen_ad and bool(re.search(r"直播带货|直播间|直播购物|广告详情页", decision.reason))
                last_known = time.monotonic()
            time.sleep(.55)
            screen = capture()
    raise unknown(screen, "当前广告播放或结算超时", diagnosed=diagnosed)


def _run_ad(initial: Screen | None = None, *, entry_page: tuple[Screen, ScreenText] | None = None) -> Screen:
    kind = TaskKind.ad
    page = initial if initial is not None else reach_task_page(prepare_task=True)
    if entry_page is None and page.ad_finished() and _ad_offer_present(page):
        task_log.write("继续处理上次广告的续看弹窗")
        return _watch_ad_rewards(page)
    screen, button = entry_page or _search_reward_entry(page, kind)
    if button is None:
        raise RunError("任务列表里没有「看广告赚金币」入口")
    tap(button, screen, locate=lambda item: _task_button(item, kind))
    return _watch_ad_rewards(capture())


def _generic_daily(key: str, initial: Screen | None = None) -> Screen | None:
    keywords, buttons = GENERIC_DAILY[key]
    screen, button = _find_entry_generic(keywords, buttons, initial=initial)
    if button is None:
        raise RunError(f"任务列表里没有找到「{keywords[0]}」入口")
    if any(word in button.text for word in ("已领取", "已完成", "已签到", "已预约")):
        return None
    _tap_generic_entry(screen, button, keywords, buttons)
    pause(1.5)
    for _ in range(6):
        screen = capture()
        if screen.ad_countdown() or screen.ad_finished():
            screen = finish_ad()
            continue
        claim = next((line for line in screen.lines
                      if line.text.strip() in CLAIM_BUTTONS), None)
        if claim is None:
            break
        tap(claim, screen)
        pause(1.2)
    return reach_task_page()


def _run_target_video_keepalive(initial: Screen | None = None) -> Screen:
    """指定视频：每 3~5 秒滑动一次，保持「赚钱中」。"""
    keywords, buttons = ("连续刷指定视频",), ("去领取", "去完成")
    screen, button = _find_entry_generic(keywords, buttons, initial=initial)
    if button is None:
        raise RunError("任务列表里没有「连续刷指定视频赚金币」入口")
    _tap_generic_entry(screen, button, keywords, buttons)
    pause(2.0)
    feed = wait_for_daily(
        "进入指定视频页",
        15,
        until=lambda item: (item.target_video_back() is not None
                            or item.target_video_badge() is not None
                            or item.target_video_offer() is not None),
    )
    if feed.target_video_offer() is not None:
        tap(feed.target_video_offer()[0], feed)
        pause(1.5)
        feed = capture()
    start_coins = feed.target_video_coins()
    profile = human_profile()
    deadline = time.monotonic() + 150
    active_clips = 0
    while time.monotonic() < deadline:
        pause(profile.rng.uniform(3.0, 5.0))
        swipe(feed, down=True, area=(0.40, 0.28, 0.60, 0.75), distance=(0.22, 0.30))
        pause(1.0)
        try:
            feed = capture()
        except Exception:  # noqa: BLE001
            break
        badge = feed.target_video_badge()
        if badge is None:
            offer = feed.target_video_offer()
            if offer is not None:
                # 「再看 N 秒最高可得」：接住它，边滑边等
                tap(offer[0], feed)
                pause(1.5)
                offer_deadline = time.monotonic() + offer[1]
                feed = capture()
                while time.monotonic() < offer_deadline:
                    pause(profile.rng.uniform(3.0, 5.0))
                    swipe(feed, down=True, area=(0.40, 0.28, 0.60, 0.75),
                          distance=(0.22, 0.30))
                    pause(1.0)
                    try:
                        feed = capture()
                    except Exception:  # noqa: BLE001
                        break
                break
            if feed.task_page():
                break
            continue
        if badge.text == "赚钱中":
            active_clips += 1
        else:
            # 暂停时立刻再滑一条，把计时拉起来
            swipe(feed, down=True, area=(0.40, 0.28, 0.60, 0.75), distance=(0.24, 0.32))
            pause(1.5)
            feed = capture()
        coins = feed.target_video_coins()
        if start_coins is not None and coins is not None and coins > start_coins:
            break
    back = feed.target_video_back()
    if back is not None:
        tap(back, feed)
    else:
        input_cmd("keyevent", "KEYCODE_BACK")
    pause(2.0)
    offer = None
    try:
        offer = capture().target_video_offer()
    except Exception:  # noqa: BLE001
        pass
    if offer is not None:
        tap(offer[0], capture())
        pause(1.5)
    page = reach_task_page()
    task_log.write(f"指定视频保持活跃滑动 {active_clips} 次")
    return page


def run_task(key: str, *, prepared: tuple[Screen, Screen, ScreenText] | None = None,
             pending_offer: Screen | None = None, pending_shop: Screen | None = None) -> bool:
    if key not in DOUYIN_TASKS:
        raise RunError(f"未知任务：{key}")
    label, _kind = DOUYIN_TASKS[key]
    task_log.begin(None, label=label)
    if prepared is None and pending_offer is None and pending_shop is None:
        _prepare_screen()
    attempt = None
    connection_lost = False
    before = None
    ending_page = None
    ok = True
    status = "interrupted"
    slipped = False
    try:
        if pending_shop is not None:
            if (key != "shop" or prepared is not None or pending_offer is not None
                    or pending_shop.shopping_zero_button() is None):
                raise UnresolvedScreen("未确认上次逛街任务的归零面板")
            screen = pending_shop
        elif pending_offer is not None:
            if (key != "ad" or prepared is not None or not pending_offer.ad_finished()
                    or not _ad_offer_present(pending_offer)):
                raise UnresolvedScreen("未确认上次广告的续看弹窗")
            screen = pending_offer
        elif prepared is not None:
            screen = prepared[0]
        else:
            screen = reach_task_page(ignore_rest_reminder=key == "video", prepare_task=True,
                                     settle_video_receipt=key == "video", resume_ad_offer=key == "ad",
                                     resume_shop=key == "shop")
            if not ((key == "ad" and screen.ad_finished() and _ad_offer_present(screen))
                    or (key == "shop" and screen.shopping_zero_button() is not None)):
                screen = _top_task_list(screen)
        entry_page = None if prepared is None else (prepared[1], prepared[2])
        before = screen.balance()
        attempt = start_task_earning(key, before)
        if key == "ad":
            task_log.begin(TaskKind.ad)
            ending_page = _run_ad(screen, entry_page=entry_page)
            slipped = bool(getattr(ending_page, "_reward_unconfirmed", False))
        elif key == "video":
            task_log.begin(TaskKind.video)
            ending_page, ok = finish_video(screen, until_complete=True)
        elif key == "shop":
            task_log.begin(TaskKind.shop)
            ending_page = finish_shopping(screen, entry_page=entry_page)
            slipped = bool(getattr(ending_page, "_reward_unconfirmed", False))
        elif key == "target-video":
            ending_page = _run_target_video_keepalive(screen)
        elif key in GENERIC_DAILY:
            ending_page = _generic_daily(key, screen)
        elif key in DAILY_MAP:
            ok = run_daily([DAILY_MAP[key]], record_earnings=False, initial=screen)
        elif key == "chest":
            ending_page = run_chest(screen)
        elif key == "shortcut":
            run_shortcut(screen)
        status = "complete" if ok else "unconfirmed"
    except DailyTaskSkipped as skipped:
        task_log.write(skipped.reason)
        status = "skipped"
    except AdbRecoveryExpired:
        connection_lost = True
        status = "unconfirmed"
        raise
    except (UnresolvedScreen, RunError):
        status = "unconfirmed"
        raise
    finally:
        if attempt is None:
            attempt = start_task_earning(key, None)
            attempt.finish(None, status)
        else:
            after = None
            try:
                page = ending_page
                if page is None and not connection_lost:
                    page = capture()
                if page is not None:
                    after = page.balance()
                if page is not None and key in {"ad", "shop", "video", "chest"} and status == "complete":
                    if (key == "chest" and after is None and page.return_to_top is not None
                            and _task_list_open(page)):
                        task_log.write("宝箱已结算，回到赚钱页顶部补读金币")
                        page = _top_task_list(page)
                        after = page.balance()
                    # 余额刷新可能晚于弹窗关闭，保留完成证据并补读余额。
                    for _ in range(3):
                        if not page.task_page() or (after is not None and (before is None or after > before)):
                            break
                        time.sleep(.65)
                        page = capture()
                        if (fresh := page.balance()) is not None:
                            after = fresh
            except AdbRecoveryExpired:
                status = "unconfirmed"
                raise
            except Exception:  # noqa: BLE001 - 结束时读不到余额就留空
                pass
            except BaseException:
                status = "interrupted"
                raise
            finally:
                status = _confirm_ad_credit(status, slipped=slipped, before=before, after=after)
                attempt.finish(after, status)
    return ok


def run_full_auto() -> bool:
    """逐项巡检，宝箱从赚钱页右下角浮标判断，其他入口按任务行查找。"""
    task_log.begin(None, label="全自动")
    labels = "、".join(DOUYIN_TASKS[key][0] for key in FULL_AUTO_ORDER)
    task_log.write(f"按{labels}的顺序巡检")
    next_start = time.monotonic()
    while True:
        ran = False
        for key in FULL_AUTO_ORDER:
            task_log.begin(None, label="全自动")
            if (delay := next_start - time.monotonic()) > 0:
                progress.wait(progress.APP_DOUYIN, "全自动", "等待下一项任务", delay)
            _prepare_screen()
            current = reach_task_page(prepare_task=True, resume_ad_offer=True, resume_shop=True)
            if current.shopping_zero_button() is not None:
                if not run_task("shop", pending_shop=current):
                    return False
                next_start = time.monotonic() + 31
                ran = True
                break
            if current.ad_finished() and _ad_offer_present(current):
                # 先结清上次中断的广告，再从宝箱开始新一轮，避免通用返回流程直接退出续看。
                if not run_task("ad", pending_offer=current):
                    return False
                next_start = time.monotonic() + 31
                ran = True
                break
            top = _top_task_list(current)
            if key == "chest":
                page, button = top, _chest_badge(top)
                if button is not None and button.text != CHEST_READY:
                    task_log.write(f"宝箱冷却中，{button.text}，本轮跳过")
                    continue
            else:
                page, button = _search_reward_entry(top, TaskKind(key), quiet=True)
            if button is None:
                if not _task_list_open(page):
                    raise UnresolvedScreen("巡检时离开赚钱任务页，保留当前画面")
                task_log.write(f"「{DOUYIN_TASKS[key][0]}」暂未确认可用入口")
                continue
            ran = True
            if not run_task(key, prepared=(top, page, button)):
                return False
            next_start = time.monotonic() + 31
        if not ran:
            progress.wait(progress.APP_DOUYIN, "全自动", "等待复查三项任务", 31)


def run_task_all() -> bool:
    results: list[tuple[str, bool]] = []
    for key in TASK_ORDER:
        label = DOUYIN_TASKS[key][0]
        try:
            ok = run_task(key)
        except AdbRecoveryExpired:
            raise
        except Exception as error:  # noqa: BLE001 - 单项失败不中断整轮
            progress.emit(progress.APP_DOUYIN, label, f"失败：{error}", status="failed", level="error")
            ok = False
        results.append((label, ok))
    failed = [label for label, ok in results if not ok]
    progress.emit(progress.APP_DOUYIN, "本轮任务",
                  f"流程结束 {len(results) - len(failed)}/{len(results)}", kind="round.summary")
    for label, ok in results:
        progress.emit(progress.APP_DOUYIN, label, "流程结束" if ok else "未确认", kind="round.task")
    return not failed


def _bool_text(value: bool) -> str:
    return "true" if value else "false"


def inspect_screen(screen: Screen) -> None:
    if screen.popup_suspected():
        print("检测到疑似弹窗遮挡")
    balance = screen.balance()
    print(f"任务页：{_bool_text(screen.task_page())}，余额：{balance if balance is not None else '未读到'}")
    shopping = screen.shopping_progress()
    print(f"逛街完成次数：{shopping if shopping is not None else '未读到'}")
    video = screen.video_progress()
    if video is not None:
        print(f"连续看视频进度：{video[0]}/{video[1]}")
    if screen.earning_tab() is not None:
        print("推荐视频页：已识别赚钱入口")
    badge = screen.target_video_badge()
    if badge is not None:
        print(f"指定视频页：{badge.text}")
    for task in TaskKind:
        button = screen.button_for(task)
        if button is not None:
            position = progress.pixel_position(button.x * screen.width, button.y * screen.height)
            print(f"{task.label}：{button.text}（{position}）")
    if screen.ad_countdown():
        print("广告倒计时")
    if screen.ad_finished():
        print("广告页显示领取成功")
    if screen.reward_rejected():
        print("抖音提示金币溜走了")
    seconds = screen.shop_seconds()
    if seconds is not None:
        print(f"逛街剩余 {seconds} 秒")
    if screen.network_error():
        print("逛街页提示网络错误")


def _run_cli(argv: Sequence[str]) -> int:
    try:
        if not argv or argv[0] == "--help":
            print(USAGE)
            return 0
        if argv[0] == "--inspect" and len(argv) == 1:
            inspect_screen(capture())
            return 0
        if argv[0] == "--image" and len(argv) == 2:
            try:
                png = Path(argv[1]).read_bytes()
            except OSError as error:
                raise RunError(f"无法读取截图：{error}") from error
            inspect_screen(Screen(png))
            return 0
        if argv[0] == "--check-ollama" and len(argv) == 1:
            check_ollama()
            return 0
        if argv[0] == "--run" and len(argv) == 1:
            results = [run_task(key) for key in ("ad", "video")]
            return 0 if all(results) else 2
        if argv == ["--run", "daily"]:
            return 0 if run_daily() else 2
        if argv[0] == "--run" and len(argv) == 2:
            try:
                task = TaskKind(argv[1])
            except ValueError as error:
                raise RunError(USAGE) from error
            return 0 if (run_task(task.value) if task != TaskKind.target_video else run([task])) else 2
        if argv[0] == "--task" and len(argv) == 2:
            if argv[1] == "all":
                return 0 if run_task_all() else 2
            if argv[1] == "full":
                return 0 if run_full_auto() else 2
            return 0 if run_task(argv[1]) else 2
        raise RunError(USAGE)
    except KeyboardInterrupt:
        return 130
    except Exception as error:  # noqa: BLE001 - 入口统一输出错误信息
        message = str(error) or error.__class__.__name__
        if argv and argv[0] == "--run" and message != USAGE:
            task_log.write(message, warning=True, to=sys.stderr)
        else:
            sys.stderr.write(message + "\n")
        return 1


def main(argv: Sequence[str]) -> int:
    from droidfleet import log as run_log

    logger = run_log.init_run("douyin", list(argv))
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
    sys.exit(main(sys.argv[1:]))
