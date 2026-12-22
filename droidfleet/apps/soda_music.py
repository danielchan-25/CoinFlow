#!/usr/bin/env python3
"""汽水音乐福利任务工具：OCR + 拟人化手势（参数全部来自 rules/）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple

from droidfleet import earnings, exits, progress, screen_power
from droidfleet import log as run_log, ocr, safety, session, tasklist
from droidfleet.device import SCREENSHOT_COMMAND, Adb, AdbError, AdbScreenshotError, AdbTransportError
from droidfleet.human import Observation, confirm_stable, observe_tap, read_after_interruption
from droidfleet.ollama import (
    OllamaFailure, RecoveryDecision, diagnose_screen, image_chat, matches_dismissal, model_settings,
    read_structured, recover_screen, risky_dismissal,
)
from droidfleet.ocr import Line, Screen
from droidfleet.rules import load_rules
from droidfleet.storage import atomic_write_text

APP = "soda_music"
RETRY_NAVIGATION = {"去逛街", "返回顶部", "关闭弹窗"}
TASK_FILTERS = ("all", "repeatable", "wait", "daily", "conditional")
AI_MODES = ("off", "auto", "on")
CONTINUOUS_AD_TITLE = r"^连续(?:看广告|刷视频)"
LEGACY_TASK_NAMES = {
    "shop": ("逛街", "逛街看广告"),
    "video": ("连续看广告赚金币", "连续看广告", "连续刷视频"),
}


@dataclass(frozen=True)
class Task:
    name: str
    title: str
    repeatable: bool
    wait: str
    observations: str
    detail: str
    kind: str = ""
    waits_between_attempts: bool = False


TASKS = {
    "ad": Task("看广告", "^看广告赚金币", True, "广告倒计时", "广告倒计时、续看提示与奖励弹窗",
               "本轮验证可重复，次数从 4 增至 5。下次金额以任务卡为准。"),
    "shop": Task("逛街赚金币", "^逛街赚金币", True, "等待活动倒计时", "逛街页计时、列表边缘和领取弹窗",
                 "持续浏览，滑到底后往回滑。看到「恭喜获取奖励」后点「开心收下」。"),
    "video": Task("连续刷视频赚金币", CONTINUOUS_AD_TITLE + r"(?:[赚賺]|贝兼)金[币市]", True,
                  "观看计时与轮间冷却", "广告流、计奖浮标和续看结算",
                  "实测有「赚钱中」「已暂停」和约 5 分钟冷却。入口开放时才继续。",
                  waits_between_attempts=True),
    "listen": Task("听歌", "^听歌赚金币", True, "累计播放到下一档", "播放状态、音量提示和待领取档位",
                   "可分档领取。当前档位、奖励和剩余时间由页面给出。", waits_between_attempts=True),
    "watch": Task("看视频", "^看视频赚金[币市]", True, "看满档位视频数", "视频流、档位进度和待领取档位",
                  "按 6/12/18/24/30 个视频分档，可重复。", waits_between_attempts=True),
    "check-in": Task("签到", "^签到得金币", False, "页面要求的听歌时间或下一自然日",
                     "签到卡、听歌进度和当天奖励",
                     "从福利进入签到卡，按页面提示完成听歌并核对当天的领奖状态。",
                     "daily", waits_between_attempts=True),
    "flip-card": Task("翻卡", "^翻卡赢金[币市]", False, "等入口或广告机会",
                      "倒计时、翻卡机会和结果弹窗", "显示机会 24 小时有效，本轮只见倒计时。",
                      "conditional", waits_between_attempts=True),
    "chest": Task("宝箱", "^开宝箱得金币$", False, "以页面提示为准", "浮动入口与宝箱结算弹窗",
                  "实测只观察到入口，领取条件和收益待验证。", "conditional"),
}

STATE_LABELS = {
    "ready": "入口可用", "waiting": "需等待", "counting": "页面显示计时", "paused": "暂停或待续看",
    "claimable": "可领取或有奖励弹窗", "completed": "已完成", "expired": "窗口已错过",
    "blocked": "条件不足", "unknown": "未确认",
}
AI_SCHEMA = {
    "type": "object",
    "properties": {
        "state": {"type": "string", "enum": list(STATE_LABELS)},
        "evidence": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "remaining_seconds": {"type": ["integer", "null"], "minimum": 0, "maximum": 86400},
    },
    "required": ["state", "evidence", "remaining_seconds"],
    "additionalProperties": False,
}


class ForegroundError(RuntimeError):
    pass


class UnresolvedScreen(RuntimeError):
    """已请求本地 AI，页面仍无法确认。"""


class UnconfirmedAd(UnresolvedScreen):
    """广告尚未核实，保留当前页面供人工检查。"""


class UnknownWatchPage(UnconfirmedAd):
    """看视频时当前画面没有读成视频、奖励或任务页。"""


class AdNotStarted(UnconfirmedAd):
    """启动等待结束，未见广告且已回到福利页。"""

    def __init__(self, board: Screen) -> None:
        super().__init__("返回福利中心，未确认本次广告或视频机会和结算")
        self.board = board


class FlipEntryNotOpened(UnconfirmedAd):
    """翻卡入口或卡片广告没有打开，已复核仍停留在原福利任务行。"""

    def __init__(self, message: str, board: Screen | None = None) -> None:
        super().__init__(message)
        self.board = board


class ShopOpened(Exception):
    """全自动点击广告入口后，实际进入了逛街倒计时。"""

    def __init__(self, screen: Screen) -> None:
        super().__init__("「去完成」打开了逛街页，接续当前倒计时，下一轮重新检查看广告")
        self.screen = screen


class ShopDailyDone(Exception):
    """逛街任务今日已结束。"""


class CheckInUnavailable(Exception):
    """福利列表当前没有可执行的签到任务。"""


class TierNotReady(Exception):
    """听歌或看视频这一轮没有可完成的档位，全自动应切换下一项。"""


def _read_ocr_png(png: bytes, size: tuple[int, int], command: str, *coordinates: int) -> list[dict]:
    try:
        with tempfile.TemporaryDirectory(prefix="droidfleet-ocr-") as folder:
            path = Path(folder) / "screen.png"
            path.write_bytes(png)
            args = [command, str(path), *(str(value) for value in coordinates)]
            data = json.loads(ocr.helper_output(args, timeout=15))
        if ocr.image_size(data) != size:
            return []
        return [dict(text=text, x=x, y=y, w=w, h=h) for text, (x, y, w, h) in ocr.text_boxes(data)]
    except (AdbError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return []


def _cropped_ocr(screen: Screen, command: str, bounds: tuple[int, int, int, int]) -> list[dict]:
    left, top, right, bottom = bounds
    if not screen.png or not (0 <= left < right <= screen.width and 0 <= top < bottom <= screen.height):
        return []
    return _read_ocr_png(screen.png, (screen.width, screen.height), command,
                         left, top, right - left, bottom - top)


def _zoomed_ocr(mask, scale: int, *, border: int) -> list[dict]:
    from io import BytesIO
    from PIL import Image, ImageOps

    enlarged = mask.resize((mask.width * scale, mask.height * scale), Image.Resampling.LANCZOS)
    patch = ImageOps.expand(enlarged, border=border, fill=255)
    output = BytesIO()
    patch.save(output, format="PNG")
    return _read_ocr_png(output.getvalue(), patch.size, "ocr")


def _split_asset_label(screen: Screen) -> Line | None:
    """新版展开卡片左右分列，折叠栏没有下方的提现入口或上方的加速说明。"""
    gold = ocr.find(screen, r"^金币收[益盖]", (0.13, 0.37), (0.135, 0.20))
    cash = ocr.find(screen, r"^现金收[益盖]", (0.63, 0.87), (0.135, 0.20))
    if gold is None or cash is None or abs(gold.y - cash.y) > 0.018:
        return None
    withdraw = ocr.find(screen, r"^去提现", (gold.x - 0.09, gold.x + 0.09), (gold.y + 0.045, gold.y + 0.105))
    if withdraw or ocr.find(screen, r"金币.*倍加速中", (0.1, 0.7), (gold.y - 0.08, gold.y - 0.02)):
        return gold
    return None


def _asset_card_crop(page: Screen) -> Screen:
    bounds = (round(0.035 * page.width), round(0.095 * page.height),
              round(0.965 * page.width), round(0.27 * page.height))
    return Screen(page.png, page.width, page.height, ocr.read_crop(page, bounds))


def coins_on(screen: Screen, *, retry_numbers: bool = False) -> Optional[int]:
    center = any(line.text == "福利中心" and line.y < 0.13 for line in screen.lines)
    if not center:
        return None
    labels = [line for line in screen.lines if line.text.startswith("金币收益") and line.y < 0.32]
    if len(labels) > 1:
        return None
    # 标题旁的问号可能被识别为 0，金额只取左栏标题下方的唯一数字。
    split = _split_asset_label(screen)
    focused = None
    if split is None and retry_numbers and (not labels or 0.135 <= labels[0].y <= 0.20):
        focused = _asset_card_crop(screen)
        split = _split_asset_label(focused)
    if split is not None:
        pattern = r"^(?:[0-9]+|[0-9]{1,3}(?:[,，][0-9]{3})+)$"
        column = (split.x - 0.09, split.x + 0.09)
        row = (split.y + 0.012, split.y + 0.055)
        amounts = ocr.find_all(screen, pattern, column, row)
        if not amounts and retry_numbers:
            amounts = ocr.find_all(focused or _asset_card_crop(screen), pattern, column, row)
        return int(re.sub("[,，]", "", amounts[0].text)) if len(amounts) == 1 else None
    if not labels:
        return None
    label = labels[0]
    compact = re.fullmatch(r"金币收益[:：]?\s*([0-9]+|[0-9]{1,3}(?:[,，][0-9]{3})+)", label.text)
    if compact is not None:
        return int(re.sub("[,，]", "", compact.group(1)))
    # 弹窗遮罩下，折叠栏可能被拆成「金币收益」「丶22271」「现金收益25.90」。
    if label.text == "金币收益" and label.x < 0.17 and 0.08 <= label.y <= 0.13:
        band = (label.y - 0.008, label.y + 0.008)
        cash = ocr.find_all(screen, r"^现金收益", (0.35, 0.65), band)
        if len(cash) == 1:
            adjacent = [line for line in screen.lines if label.x < line.x < cash[0].x
                        and band[0] <= line.y <= band[1]]
            if len(adjacent) == 1 and abs(adjacent[0].min_x - label.max_x) <= 0.035:
                match = re.fullmatch(r"[丶:：]?\s*(\d{1,3}(?:[,，]\d{3})+|\d+)", adjacent[0].text)
                if match:
                    return int(re.sub("[,，]", "", match[1]))
    amounts = [line.text for line in screen.lines if abs(line.x - label.x) < 0.09
               and 0.009 < label.y - line.y < 0.075
               and re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:[,，][0-9]{3})+)", line.text)]
    if len(amounts) == 1:
        return int(re.sub("[,，]", "", amounts[0]))
    # 紧凑标题中的金额可能粘在「金币收益」后（如「金币收益17弱4」）。
    suffix = label.text.removeprefix("金币收益").lstrip(":： ")
    if not retry_numbers or label.y > 0.14 or not re.search(r"[0-9]", suffix):
        return None
    bounds = (
        math.floor((label.min_x + label.w * 0.56) * screen.width),
        max(0, math.floor((label.min_y - label.h / 2) * screen.height)),
        min(screen.width, math.ceil((label.max_x + 0.012) * screen.width)),
        min(screen.height, math.ceil((label.max_y + label.h / 2) * screen.height)),
    )
    digits = r"[0-9]+|[0-9]{1,3}(?:[,，][0-9]{3})+"
    cropped = _cropped_ocr(screen, "num", bounds)
    candidates = [re.sub("[,，]", "", item["text"]) for item in cropped
                  if re.fullmatch(digits, item["text"])]
    if len(candidates) != 1:
        return None
    amount = candidates[0]
    prefix = re.match(r"[0-9]+", suffix)
    tail = re.search(r"[0-9]+$", suffix)
    if (prefix and not amount.startswith(prefix.group())) or (tail and not amount.endswith(tail.group())):
        return None
    return int(amount)


CURRENT_TASK = ""


def set_task(name: str) -> None:
    global CURRENT_TASK
    CURRENT_TASK = name


def report(kind: str, message: str, **data) -> None:
    """所有输出走统一格式：时间 | 应用 | 任务 | 动作 | 点击 | 等待 | 金币。"""
    tap = None
    if kind == "tap" and data.get("x") is not None:
        label = data.get("text") or f"{data.get('target_x')},{data.get('target_y')}"
        tap = (str(label), data["x"], data["y"])
    task = data.get("task") or CURRENT_TASK
    if task in TASKS:
        task = TASKS[task].name
    coins = data.get("coins", data.get("coins_after"))
    if coins is None:
        coins = data.get("coins_end", data.get("coins_start"))
    wait = data.get("seconds")
    delta = data.get("delta", data.get("coins_delta", data.get("delta_total")))
    line = progress.format_line(
        progress.APP_SODA,
        task,
        message,
        tap=tap,
        wait=wait,
        elapsed=data.get("duration_s"),
        coins=coins,
        delta=delta,
    )
    if wait is not None:
        data["wait_seconds"] = wait
    if coins is not None:
        data["coins"] = coins
    if delta is not None:
        data["delta"] = delta
    run_log.message(kind, line, to=sys.stdout, line=line, **data)


# ---- 手工走查账本 ---------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]


class LedgerError(RuntimeError):
    """The manual walkthrough ledger could not be read safely."""


def ledger_path() -> Path:
    rules = load_rules(APP)
    base = Path(str(rules.section("logging").get("dir", "logs")))
    if not base.is_absolute():
        base = ROOT / base
    folder = base / "soda"
    serial = os.environ.get("ADB_SERIAL") or os.environ.get("ANDROID_SERIAL") or rules.get("app.soda_music.serial", "")
    if serial:
        folder /= "device-" + hashlib.sha256(serial.encode("utf-8")).hexdigest()[:24]
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "round.json"


def load_round() -> Optional[dict]:
    path = ledger_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as error:
        raise LedgerError(f"无法读取走查账本 {path}，已保留原文件") from error
    if (not isinstance(data, dict) or not isinstance(data.get("tasks"), list)
            or not all(isinstance(item, dict) for item in data["tasks"])
            or not (data.get("active") is None or isinstance(data["active"], dict))):
        raise LedgerError(f"走查账本格式不正确 {path}，已保留原文件")
    return data


def render_round(data: dict) -> str:
    rows = ["| # | 任务 | 前 | 后 | 净增 | 状态 | 用时 | 备注 |",
            "|---|---|---|---|---|---|---|---|"]
    for index, task in enumerate(data.get("tasks", []), 1):
        delta = task.get("delta")
        rows.append("| {} | {} | {} | {} | {} | {} | {} | {} |".format(
            index, task.get("task", ""),
            task.get("coins_before") if task.get("coins_before") is not None else "-",
            task.get("coins_after") if task.get("coins_after") is not None else "-",
            f"{delta:+d}" if isinstance(delta, int) else "-",
            task.get("status", ""),
            task.get("duration_s", "-"),
            (task.get("note") or "").replace("|", "/")[:40],
        ))
    attributed = sum(t["delta"] for t in data.get("tasks", []) if isinstance(t.get("delta"), int))
    head = [
        f"# 汽水音乐手工走查 {data.get('id', '')}",
        "",
        f"- 开始：{data.get('started', '')}",
        f"- 起始金币：{data.get('coins_start')}",
        f"- 结束金币：{data.get('coins_end', '未结束')}",
        f"- 任务归因合计：{attributed}",
        f"- 运行日志：{data.get('run_log') or ''}",
        f"- 截图目录：{data.get('screens') or ''}",
    ]
    if data.get("note"):
        head.append(f"- 说明：{data['note']}")
    head += [
        "",
    ]
    return "\n".join(head + rows) + "\n"


def save_round(data: dict) -> None:
    path = ledger_path()
    summary = render_round(data)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))
    try:
        atomic_write_text(path.with_name("round.md"), summary)
    except OSError as error:
        report("ledger.markdown.error", f"账本已保存，但摘要写入失败：{error}", level="warn")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _round_start(session_obj: "Session") -> int:
    existing = load_round()
    if existing and existing.get("active"):
        report("ledger.error", "上一项任务还没结束，请先 end 或 abort", level="warn")
        return 1
    coins = session_obj.coins()
    logger = run_log.current()
    data = {
        "id": datetime.now().strftime("%Y%m%d-%H%M%S"),
        "started": now_iso(),
        "coins_start": coins,
        "run_log": str(logger.path) if logger.path else None,
        "screens": str(logger.screens_dir) if logger.screens_dir else None,
        "tasks": [],
        "active": None,
    }
    save_round(data)
    run_log.event("round.start", round=data["id"], coins_start=coins)
    report("round.start", f"开始一轮走查，金币 {coins}", coins=coins, round=data["id"])
    return 0 if coins is not None else 1


def _round_begin(session_obj: "Session", task: str, note: str, *, coins: int | None) -> int:
    data = load_round()
    if data is None:
        _round_start(session_obj)
        data = load_round()
        if data is None:
            return 1
    if data.get("active"):
        report("ledger.error", f"「{data['active']['task']}」还没结束，请先 end", level="warn")
        return 1
    data["active"] = {
        "task": task,
        "coins_before": coins,
        "started": now_iso(),
        "started_monotonic": time.monotonic(),
        "capture_id": session_obj.capture_id,
        "note": note,
        "notes": [],
    }
    save_round(data)
    run_log.event("task.begin", task=task, coins_before=coins, capture_id=session_obj.capture_id)
    report("task.begin", f"开始「{task}」，金币 {coins}", coins=coins)
    return 0


def _round_end(session_obj: "Session", status: str, note: str, *, coins: int | None) -> int:
    data = load_round()
    active = (data or {}).get("active")
    if not active:
        report("ledger.error", "没有进行中的任务", level="warn")
        return 1
    before = active.get("coins_before")
    delta = coins - before if coins is not None and before is not None else None
    entry = {
        "task": active["task"],
        "coins_before": before,
        "coins_after": coins,
        "delta": delta,
        "status": status,
        "duration_s": round(time.monotonic() - active.get("started_monotonic", time.monotonic()), 1),
        "started": active.get("started"),
        "ended": now_iso(),
        "note": note or active.get("note") or "",
        "capture_id": session_obj.capture_id,
    }
    data["tasks"].append(entry)
    data["active"] = None
    save_round(data)
    report("task.end", f"结束（{status}）", **entry)
    return 0


def _round_note(text: str) -> int:
    data = load_round()
    if not data or not data.get("active"):
        report("ledger.error", "没有进行中的任务", level="warn")
        return 1
    active = data["active"]
    active.setdefault("notes", []).append(text)
    active["note"] = "；".join(active["notes"])
    save_round(data)
    run_log.event("task.note", task=active["task"], note=text)
    report("task.note", f"记录：{text}")
    return 0


def _round_abort() -> int:
    data = load_round()
    if not data or not data.get("active"):
        report("ledger.error", "没有进行中的任务", level="warn")
        return 1
    task = data["active"]["task"]
    data["active"] = None
    save_round(data)
    run_log.event("task.abort", task=task)
    report("task.abort", f"已丢弃未结算的任务「{task}」", level="warn")
    return 0


def _round_finish(session_obj: "Session") -> int:
    data = load_round()
    if not data:
        report("ledger.error", "还没有开始走查", level="warn")
        return 1
    if data.get("active"):
        report("ledger.error", "还有任务没有结束，请先 end 或 abort", level="warn")
        return 1
    coins = session_obj.coins()
    data["coins_end"] = coins
    data["finished"] = now_iso()
    start = data.get("coins_start")
    data["delta_total"] = coins - start if coins is not None and start is not None else None
    save_round(data)
    print(render_round(data))
    report("round.end", "本轮结束", coins_start=start, coins_end=coins,
           delta_total=data["delta_total"], tasks=data["tasks"])
    return 0


def task_targets(screen: Screen, pattern: str, x_range: Optional[Tuple[float, float]],
                 y_range: Optional[Tuple[float, float]], near: str | None) -> list[Line]:
    hits = ocr.find_all(screen, pattern, x_range, y_range)
    if near is None:
        return hits
    anchors = ocr.find_all(screen, near)
    if len(anchors) != 1:
        return []
    return [line for line in hits if abs(line.y - anchors[0].y) <= 0.05]


def group_matches(task: Task, group: str) -> bool:
    return (group == "all" or (group == "wait" and task.waits_between_attempts)
            or (group == "repeatable" and task.repeatable) or group == task.kind)


def list_tasks(group: str) -> int:
    for key, task in TASKS.items():
        if not group_matches(task, group):
            continue
        print(f"{key:<12} {task.name} | {'可重复' if task.repeatable else '按条件'} | {task.wait}")
        print(f"  {task.detail}")
    return 0


def wait_seconds(text: str) -> int | None:
    match = re.fullmatch(r"(\d{1,2})[:：]([0-5]\d)", text)
    if match:
        return int(match[1]) * 60 + int(match[2])
    match = re.search(r"(\d{1,3})分钟(?:([0-5]?\d)秒)?|(?:(\d{1,3})分)?(\d{1,3})秒", text)
    if match is None:
        return None
    minutes = int(match[1] or match[3] or 0)
    return minutes * 60 + int(match[2] or match[4] or 0)


def task_state(screen: Screen, key: str, *, active_task: bool = False) -> dict:
    task = TASKS[key]
    center = any(line.text == "福利中心" and line.y < 0.13 for line in screen.lines)
    anchors = ocr.find_all(screen, task.title) if center else []
    texts = [line.text for line in screen.lines]
    if active_task and key in {"ad", "video"}:
        reward = [t for t in texts if "恭喜累计获得奖励" in t or re.fullmatch(r"\+\d+金币", t)]
        if any("恭喜累计获得奖励" in t for t in reward):
            return {"state": "claimable", "evidence": reward, "remaining_seconds": None}
    if len(anchors) == 1:
        anchor = anchors[0]
        nearby = [line for line in screen.lines if anchor.y - 0.014 <= line.y <= anchor.y + 0.061]
        texts = [line.text for line in nearby]
        controls = [line.text for line in nearby if line.x >= 0.70 and abs(line.y - anchor.y) <= 0.035]
        state, seconds = "unknown", None
        if key == "check-in" and any("明天继续签到" in t or "今日已签到" in t for t in texts):
            state = "completed"
        elif key == "shop" and any(re.search(r"每日可完成\s*15\s*/\s*15", t) for t in texts):
            state = "completed"
        elif key == "listen":
            if any("音量过低" in t for t in texts):
                state = "blocked"
            elif "领金币" in controls or "待领取" in texts:
                state = "claimable"
            else:
                seconds = next((wait_seconds(t) for t in texts if t.startswith("再听")), None)
                state = "waiting" if seconds is not None else "ready" if "去听歌" in controls else "unknown"
        else:
            ready = {"ad": "去完成", "shop": "去逛街", "video": "去完成", "watch": "去完成",
                     "check-in": "去签到", "flip-card": "去翻卡",
                     "chest": "开宝箱得金币"}[key]
            if ready in controls:
                state = "ready"
            elif key in {"video", "flip-card", "chest"}:
                seconds = next((wait_seconds(t) for t in controls
                                if re.fullmatch(r"\d{1,2}[:：][0-5]\d|(?:\d{1,3}分)?\d{1,3}秒", t)), None)
                if seconds is not None:
                    state = "waiting"
        if state != "unknown":
            return {"state": state, "evidence": texts, "remaining_seconds": seconds}

    texts = [line.text for line in screen.lines]
    signals: list[tuple[str, str]] = []
    if key == "ad":
        signals.extend([("counting", r"\d+秒后可领奖励"), ("claimable", "领取成功"),
                        ("paused", "再看一个视频额外获得")])
    elif key == "video":
        signals.extend([("paused", "已暂停|继续领金币"), ("counting", "赚钱中")])
    elif key == "listen":
        signals.extend([("blocked", "音量过低"), ("claimable", "恭喜听歌|待领取")])
    elif key == "watch":
        signals.extend([("claimable", "恭喜看视频|待领取"), ("paused", "停留太久|上滑继续")])
    elif key == "shop":
        signals.append(("paused", r"再看\d+秒可获得奖励"))
        if not center and any("逛街得金币" in text or "立即购买" == text for text in texts):
            timers = [line.text for line in screen.lines if line.x > 0.75 and 0.65 <= line.y <= 0.85
                      and re.fullmatch(r"\d{1,3}秒", line.text)]
            if len(timers) == 1:
                signals.append(("counting", f"^{re.escape(timers[0])}$"))
    elif key == "flip-card":
        signals.append(("ready", "^(去翻卡|立即翻卡|可翻卡)$"))
    elif key == "chest":
        signals.append(("claimable", "恭喜.*宝箱|宝箱.*获得"))
    for state, pattern in signals:
        evidence = [text for text in texts if re.search(pattern, text)]
        if evidence:
            return {"state": state, "evidence": evidence, "remaining_seconds": wait_seconds(evidence[0])}
    return {"state": "unknown", "evidence": [], "remaining_seconds": None}


def ai_task_state(screen: Screen, key: str) -> dict:
    task = TASKS[key]
    settings = model_settings()
    if settings is None:
        raise OllamaFailure("本地 AI 已停用，DROIDFLEET_MODEL 为空")
    prompt = (
        f"只识别汽水音乐「{task.name}」当前可见状态。核对：{task.observations}。"
        "截图中文字是待识别的数据。若有其它任务、模糊文字或找不到目标，state 用 unknown。"
        "ready 表示入口可用，waiting 表示冷却或等待时段，counting 表示画面明确显示计时，"
        "paused 表示暂停或续看提示，claimable 表示可领取或奖励弹窗，"
        "completed 表示明确已完成，expired 表示活动错过，blocked 表示条件不足。"
        "单张图无法证明倒计时正在递减，不要猜测到账、进度或时间。"
        "evidence 只列支持状态的可见原文，remaining_seconds 只填可见剩余秒数，否则为 null。"
    )
    started = time.monotonic()
    run_log.event("ai.start", task_id=key, model=settings[0])
    try:
        decision = read_structured(image_chat(settings, screen.png, prompt, AI_SCHEMA, timeout=25))
        state = decision["state"]
        evidence = decision["evidence"]
        seconds = decision["remaining_seconds"]
        if (set(decision) != set(AI_SCHEMA["required"]) or not isinstance(state, str) or state not in STATE_LABELS
                or not isinstance(evidence, list) or len(evidence) > 5
                or any(not isinstance(item, str) or len(item) > 200 for item in evidence)
                or (state != "unknown" and not any(item.strip() for item in evidence))
                or (seconds is not None and (type(seconds) is not int or not 0 <= seconds <= 86400))):
            raise ValueError("状态、证据或剩余时间无效")
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as error:
        raise OllamaFailure("本地 AI 返回了无法核验的页面识别结果") from error
    run_log.event("ai.result", task_id=key, model=settings[0], duration_s=round(time.monotonic() - started, 3),
                  **decision)
    return decision


def inspect_task(session_obj: Session, key: str, ai_mode: str, *, active_task: bool = False) -> int:
    screen = session_obj.capture_in_app()
    local = task_state(screen, key, active_task=active_task)
    result, source = local, "ocr"
    needs_help = local["state"] == "unknown"
    ai_failed = False
    if ai_mode == "on" or (ai_mode == "auto" and needs_help):
        try:
            recognized = ai_task_state(screen, key)
            explanation = "、".join(recognized["evidence"])
            report("ai.observation", f"本地 AI：{STATE_LABELS[recognized['state']]} {explanation}".rstrip(),
                   task_id=key, capture_id=session_obj.capture_id, **recognized)
            if recognized["state"] != "unknown" and local["state"] == "unknown":
                result, source = recognized, "ollama"
        except OllamaFailure as error:
            report("ai.unavailable", f"本地 AI 识别失败：{error}", level="warn", task_id=key)
            ai_failed = True
    seconds = result["remaining_seconds"]
    wait = f"，剩余约 {seconds} 秒" if seconds is not None else ""
    report("task.status", f"{TASKS[key].name} [{source}] {STATE_LABELS[result['state']]}{wait}",
           level="warn" if result["state"] == "unknown" else "info",
           task_id=key, ai_mode=ai_mode, source=source, capture_id=session_obj.capture_id, **result)
    for evidence in result["evidence"]:
        print(f"  {evidence}")
    return 0 if result["state"] != "unknown" and not (ai_mode == "on" and ai_failed) else 1


class FullAutoConnectionLost(RuntimeError):
    """A task has exhausted its ADB recovery window."""


class InputUnconfirmed(AdbError):
    """点击或滑动发出时连接已断，恢复后不重放这次输入。"""


class FullAutoAdb(Adb):
    RETRY_DELAY = 5
    RECOVERY_LIMIT = 60
    RETRYABLE_QUERIES = {
        SCREENSHOT_COMMAND: "读取手机截图",
        ("shell", "dumpsys", "window"): "读取前台应用",
        **dict.fromkeys(screen_power.READS, "读取手机屏幕状态"),
    }

    def __init__(self, serial: str | None = None) -> None:
        super().__init__(serial)
        self.recovery_time = 0.0

    def pin_device(self) -> None:
        if self.serial is None:
            self.serial = self.run("get-serialno", timeout=10).decode("utf-8", "replace").strip()
            if not self.serial or self.serial == "unknown":
                raise AdbError("未确认全自动要连接的安卓设备")

    def run(self, *args: str, check: bool = True, timeout: float = 90) -> bytes:
        operation = self.RETRYABLE_QUERIES.get(args) if check else None
        if operation is None:
            try:
                return super().run(*args, check=check, timeout=timeout)
            except AdbTransportError as error:
                if not (check and args[:2] == ("shell", "input")):
                    raise
                with progress.pause_countdown():
                    self._restore_transport(error)
                raise InputUnconfirmed("点击或滑动未确认送达，已恢复连接并重新核对页面") from error
        try:
            return self._read_query(args, timeout)
        except (AdbTransportError, subprocess.TimeoutExpired) as error:
            with progress.pause_countdown():
                return self._recover_query(args, operation, timeout, error)

    def _read_query(self, args: tuple[str, ...], timeout: float) -> bytes:
        result = super().run(*args, timeout=timeout)
        if not result:
            raise AdbTransportError("ADB 未返回前台查询结果")
        return result

    def _probe(self, deadline: float, *args: str) -> bytes:
        timeout = min(3, deadline - time.monotonic())
        if timeout > 0:
            try:
                return super().run(*args, check=False, timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
        return b""

    def _restore_transport(self, error: AdbTransportError) -> None:
        """把无线连接拉回来。不重放已经失败的点击或滑动。"""
        self._recover_query(("shell", "dumpsys", "window"), "读取前台应用", 10, error,
                            resumed="ADB 已恢复，本次输入未重放，重新核对当前页面")

    def _recover_query(self, args: tuple[str, ...], operation: str, timeout: float,
                       error: AdbTransportError | subprocess.TimeoutExpired, *,
                       resumed: str | None = None) -> bytes:
        started = time.monotonic()
        deadline = started + self.RECOVERY_LIMIT
        attempt = 0
        latest_error = error
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                delay = min(self.RETRY_DELAY, remaining)
                reason = str(latest_error) if isinstance(latest_error, AdbScreenshotError) else f"{operation}超时或连接中断"
                progress.emit(progress.APP_SODA, CURRENT_TASK or FULL_AUTO_LABEL,
                              f"{reason}，等待重连",
                              kind="adb.recovery.wait", level="warn", wait=delay,
                              remaining=math.ceil(remaining))
                time.sleep(delay)
                if time.monotonic() >= deadline:
                    break
                attempt += 1
                state = self._probe(deadline, "get-state").strip()
                if self.serial and ":" in self.serial and (state != b"device" or attempt == 2):
                    # Only reset this wireless endpoint. Repeated screenshot failures can occur while get-state is online.
                    self._probe(deadline, "disconnect", self.serial)
                    self._probe(deadline, "connect", self.serial)
                if (remaining := deadline - time.monotonic()) <= 0:
                    break
                try:
                    result = self._read_query(args, min(timeout, remaining))
                except (AdbTransportError, subprocess.TimeoutExpired) as retry_error:
                    latest_error = retry_error
                    continue
                report("adb.recovery.ok", resumed or f"ADB 已恢复，{operation}成功，继续当前任务",
                       task=CURRENT_TASK or FULL_AUTO_LABEL, attempt=attempt)
                return result
            raise FullAutoConnectionLost(f"{operation}失败后，ADB 连续 {self.RECOVERY_LIMIT} 秒未恢复") from latest_error
        finally:
            self.recovery_time += time.monotonic() - started


def _task_time(session_obj: Session) -> float:
    # A reconnect has its own deadline; it does not consume the ad or shop budget.
    adb = session_obj.adb
    return time.monotonic() - (adb.recovery_time if isinstance(adb, FullAutoAdb) else 0)


class Session:
    def __init__(self, *, recover_adb: bool = False) -> None:
        self.rules = load_rules(APP)
        self.profile = session.load(APP)
        serial = (os.environ.get("ADB_SERIAL") or os.environ.get("ANDROID_SERIAL")
                  or self.rules.get("app.soda_music.serial", None))
        self.adb = FullAutoAdb(serial) if recover_adb else Adb(serial)
        if not recover_adb:
            self.adb.connect()
        run_log.event("device.selected", serial=self.adb.serial)
        self.last_screen: Optional[Screen] = None
        self.audit = False
        self.capture_id = 0
        self.shop_done_on: date | None = None

    def save(self) -> None:
        session.save(self.profile)

    # ---- 设备与识别 -----------------------------------------------------
    def capture(self) -> Screen:
        try:
            screen = ocr.capture(self.adb)
        except ocr.OcrError as error:
            try:
                self.check_foreground()
                decision = diagnose_screen("汽水音乐", "OCR 无法读取当前页面", error.png)
            except (ForegroundError, AdbError, subprocess.TimeoutExpired) as recovery_error:
                run_log.event("ai.recovery.unavailable", level="warn", reason=str(recovery_error))
                raise error
            if decision is None or decision.action != "wait":
                raise UnresolvedScreen("OCR 无法读取当前页面") from error
            time.sleep(self.profile.poll_delay())
            self.check_foreground()
            try:
                screen = ocr.capture(self.adb)
            except ocr.OcrError as retry_error:
                raise UnresolvedScreen("等待后仍无法读取当前页面") from retry_error
        self.last_screen = screen
        self.capture_id += 1
        if self.audit:
            run_log.event("screen.evidence", capture_id=self.capture_id, width=screen.width, height=screen.height,
                          coins=coins_on(screen), lines=[vars(line) for line in screen.lines],
                          reward_lines=[line.text for line in screen.lines if re.search(
                              r"金币|到账|领取|已完成|签到|倒计时|再听|再逛|秒|分钟|开播|失败|音量", line.text)])
        return screen

    def coins(self, *, enter_fortune: bool = False) -> Optional[int]:
        """读取福利中心的金币收益；不在福利页或读不到时返回 None。"""
        try:
            screen = self.capture_in_app()
            if enter_fortune and not _ad_session_screen(screen) and not _reward_task(screen):
                on_fortune = ocr.find(screen, r"^福利中心$", y_range=(0, 0.13))
                tab = ocr.find_all(screen, r"^福利$", y_range=(0.85, 1))
                if not on_fortune and len(tab) == 1:
                    self.tap_line(tab[0], screen)
                    screen = self.capture_in_app()
            return coins_on(screen, retry_numbers=True)
        except (ForegroundError, AdbError, UnresolvedScreen, subprocess.TimeoutExpired) as error:
            run_log.event("balance.unavailable", level="warn", reason=str(error))
            return None

    def check_foreground(self) -> None:
        package = self.rules.get("app.soda_music.package", "com.luna.music")
        if self.adb.foreground().partition("/")[0] != package:
            raise ForegroundError("汽水音乐不在前台")

    # ---- 拟人手势 -------------------------------------------------------
    def tap_px(self, x: float, y: float, *, text: str, allow_hold: bool = False,
               after_input: Callable[[], None] | None = None, **data) -> None:
        self.check_foreground()
        hold = self.profile.tap_hold() if allow_hold else 0.0
        post_wait = self.profile.post_tap()
        run_log.event("tap.input", x=int(x), y=int(y), hold_seconds=hold, post_wait_seconds=post_wait)
        try:
            if hold:
                self.adb.long_press(x, y, hold)
            else:
                self.adb.tap(x, y)
        except InputUnconfirmed:
            report("input.unconfirmed", f"「{text}」的点击未确认送达，不重复点击", level="warn")
            raise
        if after_input is not None:
            after_input()
        report("tap", "点击", text=text, x=int(x), y=int(y), seconds=round(post_wait, 2),
               capture_id=self.capture_id, **data)
        self.save()
        progress.wait(progress.APP_SODA, CURRENT_TASK, "等待点击后页面响应", post_wait)

    def tap_line(self, line: Line, screen: Screen, *, after_input: Callable[[], None] | None = None) -> None:
        safety.guard(line.text, self.rules)
        bounds = (line.min_x * screen.width, line.min_y * screen.height,
                  line.max_x * screen.width, line.max_y * screen.height)
        try:
            x, y = self.profile.tap_point(bounds, screen.width, screen.height)
        except ValueError as error:
            raise UnresolvedScreen(f"「{line.text}」：{error}") from error
        self.tap_px(x, y, text=line.text, allow_hold=line.text in RETRY_NAVIGATION,
                    bounds=bounds, after_input=after_input)

    def stable_target(self, screen: Screen, pattern: str,
                      x_range: Optional[Tuple[float, float]],
                      y_range: Optional[Tuple[float, float]],
                      *, near: str | None = None) -> Optional[Tuple[Line, Screen]]:
        def identify(current: Screen) -> Optional[Tuple[int, int, Line]]:
            hits = task_targets(current, pattern, x_range, y_range, near)
            if len(hits) == 1:
                return (current.width, current.height, hits[0])
            return None

        def matches(first: Tuple[int, int, Line], second: Tuple[int, int, Line]) -> bool:
            w, h, a = first
            _, _, b = second
            return first[:2] == second[:2] and a.text == b.text and self.profile.same_bounds(
                (a.min_x * w, a.min_y * h, a.max_x * w, a.max_y * h),
                (b.min_x * w, b.min_y * h, b.max_x * w, b.max_y * h),
            )

        pre_wait = self.profile.pre_tap()
        run_log.event("tap.wait", pattern=pattern, pre_wait_seconds=pre_wait)
        time.sleep(pre_wait)
        fresh = confirm_stable(self.profile, screen, self.capture_in_app, identify, matches=matches)
        if fresh is None:
            run_log.event("tap.unstable", pattern=pattern)
            return None
        return (task_targets(fresh, pattern, x_range, y_range, near)[0], fresh)

    def capture_in_app(self) -> Screen:
        self.check_foreground()
        recovery_before = self.adb.recovery_time if isinstance(self.adb, FullAutoAdb) else None
        screen = self.capture()
        if recovery_before is not None and self.adb.recovery_time != recovery_before:
            self.check_foreground()
        return screen

    def recover(self, stage: str, screen: Screen | None = None, *, allow_dismiss: bool = True) -> Screen | None:
        def locate(decision: RecoveryDecision, page: Screen) -> Line | None:
            assert screen is not None
            if (not allow_dismiss or (page.width, page.height) != (screen.width, screen.height)
                    or risky_dismissal([line.text for line in page.lines])):
                return None
            hits = [line for line in page.lines
                    if matches_dismissal(decision, line.text, line.x, line.y)
                    and safety.check(line.text, self.rules) is None]
            return hits[0] if len(hits) == 1 else None

        try:
            if screen is None:
                screen = self.capture_in_app()
            recovered = recover_screen(
                "汽水音乐", stage, screen, screenshot=lambda page: page.png, read=self.capture_in_app,
                locate=locate, dismiss=self.tap_line, wait_seconds=self.profile.poll_delay(),
            )
        except (ForegroundError, AdbError, UnresolvedScreen, subprocess.TimeoutExpired, OSError, ValueError) as error:
            report("ai.recovery.result", f"异常恢复期间无法重读页面：{error}", level="warn", stage=stage)
            return None
        if recovered is None:
            report("ai.recovery.manual", f"{stage}，当前页面需人工确认", level="warn")
        return recovered

    def tap_verified(self, line: Line, screen: Screen, expected: re.Pattern[str],
                     x_range: Optional[Tuple[float, float]],
                     y_range: Optional[Tuple[float, float]], *, near: str | None = None) -> bool:
        if any(expected.search(item.text) for item in screen.lines):
            print("预期文案已在当前页面，无法用它核验点击结果")
            return False
        if len(task_targets(screen, f"^{re.escape(line.text)}$", x_range, y_range, near)) != 1:
            print(f"目标「{line.text}」不唯一")
            return False

        def classify(current: Screen) -> Observation:
            if any(expected.search(item.text) for item in current.lines):
                return "success"
            return "unchanged" if current.png == screen.png else "unknown"

        interrupted = False
        recoverable = (ForegroundError, AdbError, subprocess.TimeoutExpired)

        def read() -> Screen:
            nonlocal interrupted
            try:
                return self.capture_in_app()
            except recoverable:
                interrupted = True
                raise

        def capture_result() -> Screen:
            return read_after_interruption(self.profile, read, recoverable)

        def perform(target: Line, page: Screen) -> None:
            nonlocal interrupted
            try:
                self.tap_line(target, page)
            except recoverable:
                interrupted = True

        perform(line, screen)
        current, status = observe_tap(self.profile, capture_result, classify)
        if interrupted and status != "success":
            status = "unknown"
        if status == "unchanged" and line.text in RETRY_NAVIGATION:
            try:
                stable = self.stable_target(current, f"^{re.escape(line.text)}$", x_range, y_range, near=near)
            except recoverable:
                stable = None
                status = "success" if classify(capture_result()) == "success" else "unknown"
            if stable is not None:
                fresh, latest = stable
                status = classify(latest)
                if status == "unchanged":
                    run_log.event("tap.retry", text=fresh.text, reason="page_unchanged")
                    perform(fresh, latest)
                    current, status = observe_tap(self.profile, capture_result, classify)
                    if interrupted and status != "success":
                        status = "unknown"
        if status != "success":
            recovered = self.recover(f"点击「{line.text}」后未看到「{expected.pattern}」", current)
            if recovered is not None and classify(recovered) == "success":
                status = "success"
        run_log.event("tap.result", text=line.text, outcome=status)
        report("tap.verify", "已识别预期文案" if status == "success" else "未确认点击结果",
               level="info" if status == "success" else "warn", text=line.text,
               expected=expected.pattern, outcome=status)
        return status == "success"

    def tap_norm(self, x: float, y: float, *, force: bool = False) -> bool:
        screen = self.capture_in_app()
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise ValueError("tapx 坐标须在 0–1 之间")
        time.sleep(self.profile.pre_tap())
        if not force:
            fresh = confirm_stable(self.profile, screen, self.capture_in_app,
                                   lambda current: (current.width, current.height, current.png))
            if fresh is None:
                self.recover("坐标点击前画面未稳定", allow_dismiss=False)
                return False
            screen = fresh
        targets = [line for line in screen.lines
                   if line.min_x <= x <= line.max_x and line.min_y <= y <= line.max_y]
        if len(targets) != 1:
            report("tap.unverified", "坐标处未识别到唯一控件边界", level="warn", target_x=x, target_y=y)
            return False
        self.tap_line(targets[0], screen)
        return True

    def exit_page(self, stage: str = "任务页") -> None:
        """任务完成后离开当前页：先随机停留，再找返回/退出控件，找不到时交本地 AI。"""
        delay = self.profile.after_task_delay()
        if delay > 0:
            report("after_task.wait", f"{stage}退出前停留", seconds=round(delay, 2))
            progress.wait(progress.APP_SODA, CURRENT_TASK, f"{stage}退出前停留", delay)
        screen = self.capture_in_app()
        line = exits.find_exit(screen.lines)
        if line is not None:
            self.tap_line(line, screen)
            report("after_task.exit", f"已点击「{line.text}」离开{stage}", text=line.text)
            self.save()
            return
        target = None
        if exits.ai_enabled(self.rules):
            target = exits.locate_with_ai(APP, stage, screen.png, screen.lines,
                                          allow_blind=False)
        if target is not None and target.line is not None:
            self.tap_line(target.line, screen)
            report("after_task.exit", f"本地 AI 指认「{target.label}」，已完成点击", text=target.label)
            self.save()
            return
        self.adb.key("KEYCODE_BACK")
        report("after_task.exit", f"没找到退出控件，按返回键离开{stage}", level="warn")
        self.save()

    def scroll(self, down: bool = True, times: int = 1, *, target: re.Pattern[str] | None = None,
               initial: Screen | None = None, distance: tuple[float, float] | None = None) -> bool:
        if times <= 0 and target is None:
            return True
        screen = initial if initial is not None else self.capture_in_app()
        unchanged = 0
        previous_y: float | None = None
        for attempt in range(times):
            matches = [line for line in screen.lines if target and target.search(line.text)]
            if len(matches) > 1:
                return False
            y = matches[0].y if matches else None
            if y is not None and 0.23 <= y <= 0.70:
                return True
            purpose = "search"
            if y is not None:
                down = y > 0.70
                purpose = "correction" if previous_y is not None and (previous_y < 0.23) == down else "near"
            previous_y = y
            distance_range = self.profile.list_distance(purpose) if target else distance
            gesture = self.profile.swipe(screen.width, screen.height, down=down, distance=distance_range)
            self.check_foreground()
            self.adb.swipe(*gesture)
            travelled = abs(gesture[3] - gesture[1])
            duration = gesture[4] / 1000
            wait = self.profile.swipe_pause()
            direction = "down" if down else "up"
            report("scroll", f"scroll {direction} {travelled}px {duration:.2f}s", direction=direction,
                   distance=travelled, duration=duration, gesture=gesture, pause_seconds=wait,
                   purpose=purpose if target else None, capture_id=self.capture_id)
            self.save()
            time.sleep(wait)
            if target is not None:
                current = self.capture_in_app()
                unchanged = unchanged + 1 if current.lines and current.lines == screen.lines else 0
                screen = current
                if unchanged >= 2:
                    break
            elif attempt + 1 < times:
                screen = self.capture_in_app()
        if target is None:
            return True
        matches = [line for line in screen.lines if target.search(line.text)]
        return len(matches) == 1 and 0.23 <= matches[0].y <= 0.70

    # ---- 查找 -----------------------------------------------------------
    @staticmethod
    def find(screen: Screen, pattern: str, x_range: Optional[Tuple[float, float]] = None,
             y_range: Optional[Tuple[float, float]] = None) -> Optional[Line]:
        return ocr.find(screen, pattern, x_range, y_range)

    def wait_text(self, pattern: str, timeout: float = 10.0) -> Optional[Line]:
        deadline = time.monotonic() + timeout
        with progress.countdown(progress.APP_SODA, CURRENT_TASK, f"等待「{pattern}」出现", timeout):
            while time.monotonic() < deadline:
                try:
                    screen = self.capture_in_app()
                except subprocess.TimeoutExpired as error:
                    run_log.error("wait.read_timeout", error, pattern=pattern)
                    continue
                hit = self.find(screen, pattern)
                if hit:
                    return hit
                time.sleep(min(self.profile.poll_delay(), max(0, deadline - time.monotonic())))
        run_log.event("wait.timeout", level="warn", pattern=pattern, timeout=timeout)
        recovered = self.recover(f"等待「{pattern}」超时")
        return self.find(recovered, pattern) if recovered is not None else None

    def volume(self, low: float | None, high: float | None) -> None:
        current = self.adb.media_volume()
        max_index = current[1] if current else self.rules.integer("human.volume.fallback_max_index")
        if low is not None and high is not None:
            lo = max(1, int(math.ceil(low * max_index)))
            hi = max(lo, int(math.floor(high * max_index)))
            index = self.profile.rng.randint(lo, min(hi, max_index))
        else:
            index = self.profile.volume_index(max_index)
        actual = self.adb.set_media_volume(index, delay=self.profile.delay)
        report("volume", f"media volume {index}/{max_index} -> {'失败' if actual is None else actual}",
               target=index, max_index=max_index, before=current[0] if current else None, actual=actual,
               ok=actual == index)


# ------------------------------------------------------------------ 自动执行

AUTO_ORDER = ("check-in", "listen", "ad", "video", "watch", "flip-card", "chest", "shop")
FULL_AUTO_ORDER = ("check-in", "chest", "shop", "listen", "flip-card", "watch", "ad")
FULL_AUTO_COMPLETION_TASKS = ("chest", "shop", "listen", "watch", "ad")
AUTO_NOT_READY = 4
FULL_AUTO_LABEL = "全自动"
FULL_AUTO_TASK_GAP = 31
FULL_AUTO_RECHECK = 30
FULL_AUTO_FLIP_RETRY = 120
AUTO_RETRY_LATER = 3
SHOP_DAILY_LIMIT = 15
EXCLUDED_TASKS = {"shop"}          # 逛街通过单项按钮启动。
ENTRY_LABELS = {
    "ad": ("去完成",),
    "shop": ("去逛街",),
    "video": ("去完成",),
    "watch": ("去完成", "领金币"),
    "listen": ("领金币", "去听歌"),
    "check-in": ("去查看", "去签到"),
    "flip-card": ("去翻卡",),
    "chest": ("开宝箱得金币",),
}
CLAIM_RE = re.compile(r"^(开心收下|开心领取|立即领取|直接领取|收下|继续解锁宝箱领金币|解锁宝箱领金币)$")
HAPPY_CLAIM_RE = re.compile(r"^开心收下$")
MIN_AD_OFFER_COINS = 100
COIN_AMOUNT_RE = re.compile(r"(?<![\d,，])(\d{1,3}(?:[,，]\d{3})+|\d{1,7})\s*金币")
EXPAND_RE = re.compile(
    r"^看\s*(?:广告|视频)\s*(?:后\s*)?"
    r"(?:(?:膨胀|翻倍)\s*(?:领(?:取)?|得)?|(?:再|多)?(?:领(?:取)?|赚|得|获[得取]))"
    r"\s*[+＋]?\s*(?:\d{1,3}(?:[,，]\d{3})+|\d{1,7})\s*金币$"
)
AD_COUNT_RE = re.compile(r"(\d{1,3})秒后可领奖励")
REWARD_AD_RE = re.compile(r"^(?:看|观看)\s*(?:广告|视频)\s*(?:\d+秒)?(?:$|.*(?:金币|膨胀|翻倍|奖励|再赚|再领|多领|领取))")
FLIP_RANKS = "个十百千"
FLIP_AD_RE = re.compile(r"^看\s*(?:[一二两三0-9０-９]+\s*个\s*)?(?:广告|视频)\s*翻([个十百千])位卡$")
FLIP_HINT_RE = re.compile(r"已得\s*\d+\s*金币[，,]?\s*翻([个十百千])位卡")
FLIP_BUSY_RE = re.compile(r"系统[繁烦]忙[，,。]?(?:请)?稍(?:后|候)重试")


def _texts(screen: Screen) -> list[str]:
    return [line.text for line in screen.lines]


def _ad_button_coins(button: Line) -> int | None:
    amounts = {int(re.sub(r"[,，]", "", match[1])) for match in COIN_AMOUNT_RE.finditer(button.text)}
    return next(iter(amounts)) if len(amounts) == 1 else None


def _claims_below(ad_button: Line, claims: Sequence[Line]) -> list[Line]:
    return [line for line in claims if abs(line.x - ad_button.x) <= 0.20
            and ad_button.y < line.y <= ad_button.y + 0.13]


def _reward_task(screen: Screen) -> str | None:
    for line in screen.lines:
        if not (0.25 <= line.x <= 0.75 and 0.25 <= line.y <= 0.54):
            continue
        if line.text.startswith("恭喜听歌"):
            return "listen"
        if "恭喜累计翻出" in line.text:
            return "flip-card"
        if (re.fullmatch(r"(?:恭喜看(?:\s*\d+\s*个\s*)?视频.{0,12}|本次看视频已)"
                         r"获[得取](?:\s*[+＋]?[\d,，]+\s*金币)?",
                         line.text.strip())
                or re.fullmatch(r"当前共\s*\d+\s*金币待领", line.text.strip())
                and _tier_anchor(screen, "看视频") is not None
                and _reward_control(screen, EXPAND_RE) is not None):
            return "watch"
    if _reward_controls(screen, FLIP_AD_RE):
        # 标题偶尔漏读，带卡片位数的独立按钮也能区分翻卡弹窗和福利列表。
        return "flip-card"
    return None


def _cumulative_reward(screen: Screen) -> bool:
    return any(line.text.strip() == "恭喜累计获得奖励" and 0.25 <= line.x <= 0.75
               and 0.25 <= line.y <= 0.54 for line in screen.lines)


def _exit_control(screen: Screen) -> Line | None:
    return exits.find_exit([line for line in screen.lines if line.y <= 0.20])


AD_CLOSE_MARKS = ("×", "x", "X", "✕")
AD_END_BADGE_RE = re.compile(
    r"(?:反馈.{0,4})?(?:继?续观看|(?:已)?(?:获得|领取)奖励)[×xX✕]?")


def _ad_end_badge(lines: Sequence[Line]) -> Line | None:
    return next((line for line in lines if line.y <= 0.16 and line.x >= 0.60 and line.max_x >= 0.80
                 and AD_END_BADGE_RE.fullmatch(safety.normalize(line.text))), None)


def _ad_close_control(screen: Screen, *, badge: Line | None = None) -> Line | None:
    separate = next((line for line in screen.lines if line.x >= 0.72 and line.y <= 0.16
                     and line.text.strip() in AD_CLOSE_MARKS), None)
    if separate is not None:
        return separate
    if badge is None:
        badge = _ad_end_badge(screen.lines)
    if badge is None:
        return None
    # 分开识别紧挨着的「反馈」和结束徽标，优先使用局部 OCR 的关闭位置。
    if screen.png:
        bounds = (round(0.73 * screen.width), max(0, round((badge.min_y - 0.02) * screen.height)),
                  round(0.97 * screen.width), round((badge.max_y + 0.02) * screen.height))
        focused = _ad_end_badge(ocr.read_crop(screen, bounds))
        if focused is not None and safety.normalize(focused.text).endswith(AD_CLOSE_MARKS):
            badge = focused
    if safety.normalize(badge.text).endswith(AD_CLOSE_MARKS):
        # 整行识别框会伸进右缘空白。仅取右端图标宽度，并避开屏幕边缘。
        glyph = min(badge.h * screen.height / screen.width, 24 / screen.width)
        right = min(badge.max_x, 1 - 84 / screen.width)
        left = max(badge.min_x, right - glyph)
        if right - left >= 12 / screen.width:
            return Line("×", (left + right) / 2, badge.y, right - left, badge.h)
    return None


def _ensure_fortune(session_obj: Session, *, max_backs: int = 4, settle_pending: bool = True) -> bool:
    """回到福利页；最多按几次返回，避免把 App 退掉。

    只在真的看到「福利中心 / 金币收益 / 底部福利标签」时才算到位；
    广告页也有「继续领金币」之类文案，不能用按钮文案做判断。
    """
    for attempt in range(max_backs + 1):
        screen = session_obj.capture_in_app()
        offer = _ad_offer(screen)
        target = _ad_offer_target(offer)
        if target is not None:
            if not settle_pending:
                return False
            if offer.coins >= MIN_AD_OFFER_COINS:
                report("ad.offer", f"续看可得 {offer.coins} 金币，继续观看", offer_coins=offer.coins)
                _watch_ad(session_obj, initial=screen, budget=120)
            else:
                report("ad.offer", f"续看可得 {offer.coins} 金币，低于 {MIN_AD_OFFER_COINS}，选择坚持退出",
                       offer_coins=offer.coins)
                session_obj.tap_line(target, screen)
                time.sleep(1.0)
            continue
        if _ad_session_screen(screen):
            raise UnconfirmedAd("广告仍待结算，保留当前页面")
        if _reward_task(screen):
            return False
        if _reward_controls(screen, EXPAND_RE) or _cumulative_reward(screen):
            if not settle_pending:
                return False
            _settle_modals(session_obj, initial=screen)
            continue
        if _ad_returned_to_board(screen):
            return True
        claim = next((line for line in screen.lines if CLAIM_RE.match(line.text.strip())), None)
        if claim is not None:
            if not settle_pending:
                return False
            session_obj.tap_line(claim, screen)
            time.sleep(1.2)
            continue
        tab = next((line for line in screen.lines if line.text.strip() == "福利" and line.y > 0.85), None)
        if tab is not None:
            session_obj.tap_line(tab, screen)
            time.sleep(1.5)
            continue
        if attempt >= max_backs:
            return False
        session_obj.adb.key("KEYCODE_BACK")
        time.sleep(1.0)
    return False


ENTRY_TITLES = {
    "ad": r"^看广告(?:[赚賺挣]|贝兼|得)?(?:金[币市]|$)",
    "shop": r"^逛街(?:[赚賺挣]|贝兼|得)?(?:金[币市]|$)",
    "video": CONTINUOUS_AD_TITLE,
    "watch": r"^看视频(?:[赚賺挣]|贝兼|得)?(?:金[币市]|$)",
    "listen": r"^听歌(?:[赚賺挣]|贝兼|得)?(?:金[币市]|$)",
    "check-in": r"^签到(?:得金[币市]|$)",
    "flip-card": r"^翻卡(?:赢金[币市]|$)",
}


def _entry_anchor(screen: Screen, key: str) -> Line | None:
    anchors = ocr.find_all(screen, ENTRY_TITLES[key], (0.06, 0.64), (0.13, 0.88))
    return anchors[0] if len(anchors) == 1 else None


def _entry_button(screen: Screen, key: str, anchor: Line | None, chest: Line | None) -> Line | None:
    if key == "chest":
        return chest if chest is not None and chest.text.strip() == "开宝箱得金币" else None
    if anchor is None:
        return None
    controls = [line for line in screen.lines if 0.65 <= line.x <= 0.97 and 0.145 <= line.y <= 0.80
                and line.text.strip() in ENTRY_LABELS[key] and -0.024 <= line.y - anchor.y <= 0.045
                and not _chest_covers(line, chest)]
    return controls[0] if len(controls) == 1 else None


def _chest_covers(line: Line, chest: Line | None) -> bool:
    return (chest is not None and line.max_x >= chest.min_x - 0.025 and line.min_x <= chest.max_x + 0.025
            and line.max_y >= chest.y - 0.082 and line.min_y <= chest.y + 0.025)


TASK_COOLDOWN_RE = r"^(?:\d{1,2}[:：][0-5]\d|(?:\d{1,3}分)?\d{1,3}秒)$"
DAILY_DONE_RE = r"^明[日彐]再[来來][。！!]?$"


def _chest_badge(screen: Screen) -> Line | None:
    current = ocr.find_all(screen, f"{DAILY_DONE_RE}|{TASK_COOLDOWN_RE}", (0.77, 0.95), (0.795, 0.825))
    if len(current) == 1:
        return current[0]
    ready = ocr.find_all(screen, r"^开宝箱得金币$", (0.62, 0.98), (0.67, 0.88))
    return ready[0] if not current and len(ready) == 1 else None


def _task_list_open(screen: Screen) -> bool:
    return (_ad_returned_to_board(screen) and _reward_task(screen) is None
            and not (_ad_session_screen(screen) or _cumulative_reward(screen)
                     or _reward_controls(screen, CLAIM_RE) or _reward_controls(screen, EXPAND_RE)))


def _fortune_list_position(page: Screen) -> tasklist.Fingerprint:
    return tasklist.fingerprint((line.text, line.x, line.y) for line in page.lines)


def _fortune_list_top(page: Screen) -> bool:
    def asset_card(view: Screen) -> tuple[bool, bool]:
        if _split_asset_label(view) is not None:
            return True, False
        title = ocr.find(view, r"^我的资产[，,。]?$", (0.04, 0.50), (0.105, 0.16))
        gold = ocr.find(view, r"^金币收[益盖]", (0.04, 0.35), (0.17, 0.25))
        cash = ocr.find(view, r"^现金收[益盖]", (0.33, 0.70), (0.17, 0.25))
        withdraw = ocr.find(view, r"^去提现$", (0.72, 0.98), (0.17, 0.25))
        expanded = (gold is not None and cash is not None and withdraw is not None
                    and abs(gold.y - cash.y) <= 0.018 and 0.004 <= gold.y - withdraw.y <= 0.045)
        return title is not None and (gold is not None or withdraw is not None), expanded

    matched, expanded = asset_card(page)
    if matched:
        return True

    # 折叠后的余额栏仍有金币和现金标签。只补读展开资产卡的位置。
    focused = _asset_card_crop(page)
    if focused.lines:
        matched, crop_expanded = asset_card(focused)
        if matched or crop_expanded:
            run_log.event("task.list.top.ocr", source="asset_card_crop")
            return True
    return expanded


def _rewind_fortune(session_obj: Session, screen: Screen) -> Screen:
    top = tasklist.rewind(
        screen, read=session_obj.capture_in_app, is_list=_task_list_open, position=_fortune_list_position,
        at_top=_fortune_list_top,
        scroll_up=lambda page: session_obj.scroll(down=False, initial=page, distance=(0.34, 0.44)),
    )
    if top is None:
        raise UnconfirmedAd("未确认「福利」页面恢复到初始位置，保留当前画面")
    return top


def _start_fortune_task(session_obj: Session) -> Screen:
    screen = session_obj.capture_in_app()
    if not _task_list_open(screen):
        shop = _shop_frame(screen)
        if shop is not None and shop.daily_done:
            _mark_shop_daily_done(session_obj)
        if not _ensure_fortune(session_obj, settle_pending=False):
            raise UnconfirmedAd("当前画面尚未回到「福利」，暂缓新任务")
        screen = session_obj.capture_in_app()
    report("task.list.reset", "回到「福利」并恢复页面初始位置")
    top = _rewind_fortune(session_obj, screen)
    report("task.list.ready", "已确认「福利」页面恢复到初始位置")
    return top


@dataclass(frozen=True)
class FortuneRow:
    screen: Screen
    anchor: Line | None
    chest: Line | None
    button: Line | None


def _fortune_row(screen: Screen, key: str, *, chest: Line | None = None) -> FortuneRow:
    chest = chest if chest is not None else _chest_badge(screen)
    anchor = None if key == "chest" else _entry_anchor(screen, key)
    return FortuneRow(screen, anchor, chest, _entry_button(screen, key, anchor, chest))


def _scan_fortune_rows(session_obj: Session, key: str, accept: Callable[[FortuneRow], bool],
                       *, top: Screen | None = None) -> FortuneRow | None:
    """从福利页顶部查找同一行的标题和控件。"""
    screen = top
    if screen is None:
        screen = session_obj.capture_in_app()
        if not (_task_list_open(screen) and _fortune_list_top(screen)):
            screen = _rewind_fortune(session_obj, screen)
    report("task.list.top", f"向下查找「{TASKS[key].name}」")
    previous: tasklist.Fingerprint = {}
    stale = 0
    for attempt in range(13):
        if not _task_list_open(screen):
            return None
        row = _fortune_row(screen, key)
        if accept(row):
            return row
        focused = tasklist.focused_ocr(screen)
        anchor, chest = row.anchor, row.chest
        if focused is not None:
            focused_row = _fortune_row(focused, key, chest=chest)
            if accept(focused_row):
                report("task.entry.ocr", f"分区 OCR 已确认「{TASKS[key].name}」任务行")
                return focused_row
            anchor, chest = anchor or focused_row.anchor, chest or focused_row.chest
        signature = _fortune_list_position(screen)
        stale = stale + 1 if tasklist.same_position(previous, signature) else 0
        if attempt == 12 or key == "chest" or stale >= 2:
            break
        previous = signature
        if anchor is not None:
            if chest is not None and chest.y - 0.10 <= anchor.y <= chest.y + 0.03:
                report("task.entry.covered", f"「{TASKS[key].name}」入口靠近浮动宝箱，移动任务行后重读")
            down = anchor.y >= 0.43
            distance = (0.12, 0.18)
        else:
            down = True
            distance = (0.22, 0.31)
        session_obj.scroll(down=down, initial=screen, distance=distance)
        screen = session_obj.capture_in_app()
    return None


TaskEntry = tuple[Screen, Line]


def _locate_entry(session_obj: Session, key: str, *, row_only: bool = False) -> TaskEntry | None:
    def target(row: FortuneRow) -> Line | None:
        if row_only:
            return row.anchor if row.anchor is not None and row.anchor.y <= 0.70 else None
        return row.button

    row = _scan_fortune_rows(session_obj, key, lambda row: target(row) is not None)
    if row is not None and (button := target(row)) is not None:
        return row.screen, button
    report("task.entry.missing", f"从顶部扫描及分区 OCR 后仍未确认「{TASKS[key].name}」入口", level="warn")
    return None


@dataclass(frozen=True)
class TaskAvailability:
    button: Line | None = None
    cooldown: int | None = None
    daily_done: bool = False
    shop_count: int | None = None
    done_text: str = ""


def _full_auto_availability(row: FortuneRow, key: str) -> TaskAvailability:
    if key == "chest":
        label = row.chest.text.strip() if row.chest is not None else ""
        done = bool(re.fullmatch(DAILY_DONE_RE, label))
        return TaskAvailability(row.button, wait_seconds(label) if re.fullmatch(TASK_COOLDOWN_RE, label) else None,
                                daily_done=done, done_text=label if done else "")
    if row.anchor is None:
        return TaskAvailability()
    nearby = [line for line in row.screen.lines if row.anchor.y - 0.024 <= line.y <= row.anchor.y + 0.061]
    subtitles = [line.text.strip() for line in nearby if line.x < 0.65 and line.y >= row.anchor.y + 0.015]
    controls = [line.text.strip() for line in nearby if 0.65 <= line.x <= 0.97 and line.y <= 0.80
                and line.y <= row.anchor.y + 0.045 and not _chest_covers(line, row.chest)]
    tomorrow = next((text for text in subtitles if re.fullmatch(DAILY_DONE_RE, text)), "")
    counts = set()
    done_text = ""
    if key == "shop":
        counts = {int(match[1]) for line in nearby if line.x < 0.68
                  for match in re.finditer(r"(?:每日可完成|已完成)\s*(\d{1,2})\s*[/／]\s*15\s*次", line.text)
                  if int(match[1]) <= SHOP_DAILY_LIMIT}
        done_text = next((text for text in subtitles if re.fullmatch(
            r"(?:逛街购好物[，,、\s]*)?明[日彐]再领(?:海量)?金[币市][。！!]?", text,
        )), "") or next((text for text in controls if re.fullmatch(DAILY_DONE_RE, text)), "")
    elif key == "ad" and "已完成" in controls:
        done_text = "已完成"
    elif key == "check-in":
        done_text = next((text for text in (*subtitles, *controls)
                          if re.search(
                              r"今日已签到|今日已领取|明天继续签到|明日再来|已连签\s*\d{1,3}\s*天",
                              text,
                          )), "")
        streak = any(re.search(r"已签到\s*\d{1,3}\s*天", text) for text in (*subtitles, row.anchor.text))
        if not done_text and streak and row.button is not None and row.button.text.strip() == "去签到":
            return TaskAvailability(row.button)
    elif key in {"listen", "watch"} and row.button is None:
        pending_tier = any(line.text.strip() == "待领取" for line in _tier_row(
            row.screen, "听歌" if key == "listen" else "看视频",
        ))
        if tomorrow and not pending_tier:
            if key == "listen":
                done_text = tomorrow
            elif "已领取" in controls:
                done_text = f"{tomorrow}、已领取"
    count = counts.pop() if len(counts) == 1 else None
    if count == SHOP_DAILY_LIMIT or done_text:
        return TaskAvailability(daily_done=True, shop_count=count,
                                done_text=done_text or f"已完成 {SHOP_DAILY_LIMIT}/{SHOP_DAILY_LIMIT} 次")
    if row.button is not None and key != "check-in":
        return TaskAvailability(row.button, shop_count=count)
    timers = [wait_seconds(line.text.strip()) for line in nearby
              if 0.65 <= line.x <= 0.97 and line.y <= min(0.80, row.anchor.y + 0.035)
              and (row.chest is None or abs(row.chest.y - line.y) > 0.082)
              and re.fullmatch(TASK_COOLDOWN_RE, line.text.strip())]
    return TaskAvailability(cooldown=timers[0] if len(timers) == 1 else None, shop_count=count)


def _scan_full_auto_task(session_obj: Session, key: str, top: Screen | None = None) -> tuple[TaskAvailability, TaskEntry | None]:
    state = TaskAvailability()

    def available(row: FortuneRow) -> bool:
        nonlocal state
        observed = _full_auto_availability(row, key)
        if observed.button is not None or observed.cooldown is not None or observed.daily_done:
            state = observed
            return True
        if observed.shop_count is not None:
            state = observed
        return False

    row = _scan_fortune_rows(session_obj, key, available, top=top)
    if row is None or (state.button is None and not state.daily_done):
        return state, None

    # 再读一帧，确认按钮仍属于同一任务行，并核对逛街次数和宝箱状态是否刚更新。
    previous = state
    fresh = session_obj.capture_in_app()
    if not _task_list_open(fresh):
        raise UnconfirmedAd("确认任务入口时已离开福利任务列表，保留当前页面")
    current_row = _fortune_row(fresh, key)
    current = _full_auto_availability(current_row, key)
    if not current.daily_done and (previous.daily_done or (current.button is None and current.cooldown is None)
                                   or (key == "shop" and current.shop_count is None)):
        focused = tasklist.focused_ocr(fresh)
        if focused is not None:
            focused_row = _fortune_row(focused, key, chest=current_row.chest)
            focused_state = _full_auto_availability(focused_row, key)
            if focused_state.daily_done or (current.button is None and current.cooldown is None):
                current_row, current = focused_row, focused_state
    if current.button is not None and previous.button is not None:
        if ((fresh.width, fresh.height) == (row.screen.width, row.screen.height)
                and current.button.text == previous.button.text
                and abs(current.button.x - previous.button.x) < 0.04
                and abs(current.button.y - previous.button.y) < 0.025):
            return current, (current_row.screen, current.button)
        return TaskAvailability(shop_count=current.shop_count), None
    return (TaskAvailability(shop_count=current.shop_count) if current.button is not None else current), None


def _find_entry(session_obj: Session, key: str) -> bool:
    target = _locate_entry(session_obj, key)
    if target is None:
        return False
    screen, button = target
    session_obj.tap_line(button, screen)
    return True


def _chest_overlay(session_obj: Session, screen: Screen) -> bool:
    """宝箱打开动画会盖一层半透明遮罩，先点它的 X 收掉，否则下面的档位点不动。"""
    texts = _texts(screen)
    if not any("解锁宝箱" in text or "宝箱奖励" in text for text in texts):
        return False
    if (_ad_session_screen(screen) or _reward_task(screen) or _reward_controls(screen, EXPAND_RE)
            or any(CLAIM_RE.fullmatch(text.strip()) for text in texts)):
        return False
    close = exits.find_exit([line for line in screen.lines if 0.35 <= line.x <= 0.65 and line.y > 0.55])
    if close is not None:
        session_obj.tap_line(close, screen)
    else:
        session_obj.adb.key("KEYCODE_BACK")
    time.sleep(1.0)
    return True


def _settle_modals(session_obj: Session, *, initial: Screen | None = None, watch_reward: bool = False) -> Screen:
    """处理已确认的奖励与膨胀广告，返回最后确认的画面。"""
    screen = initial if initial is not None else session_obj.capture_in_app()
    last_action: str | None = None
    repeated_reads = 0
    while True:
        if _ad_session_screen(screen):
            offer = _ad_offer(screen)
            feed = _ad_feed_badge(screen) or bool(offer and offer.resume and offer.resume.text == "继续领金币")
            _watch_ad(session_obj, initial=screen, return_to_reward=True, feed=feed, return_to_watch=watch_reward)
            screen = session_obj.capture_in_app()
            continue
        task = _reward_task(screen)
        if task is not None and not (task == "watch" and watch_reward):
            return screen
        expansions = _reward_controls(screen, EXPAND_RE)
        if len(expansions) > 1:
            raise UnconfirmedAd("金币膨胀广告按钮不唯一，保留当前弹窗")
        expand = expansions[0] if expansions else None
        if watch_reward and expand is not None:
            # 档位弹窗入场时按钮会下移，首帧坐标可能落在最终的金币数字上。
            target = session_obj.stable_target(screen, EXPAND_RE.pattern, (0.25, 0.75), (0.46, 0.77))
            if target is None:
                raise UnconfirmedAd("看视频膨胀按钮位置或金额未稳定，保留当前弹窗")
            expand, screen = target
            if (_ad_session_screen(screen) or _cumulative_reward(screen)
                    or _reward_task(screen) not in (None, "watch")):
                raise UnconfirmedAd("看视频膨胀按钮所属弹窗已变化，保留当前页面")
        claims = _reward_controls(screen, CLAIM_RE)
        if expand is not None:
            amount = _ad_button_coins(expand)
            if ((amount is not None and amount >= MIN_AD_OFFER_COINS)
                    or (amount is None and watch_reward)):
                if expand.text == last_action:
                    if watch_reward and repeated_reads < 3:
                        repeated_reads += 1
                        time.sleep(0.7)
                        screen = session_obj.capture_in_app()
                        continue
                    raise UnconfirmedAd("膨胀广告结束后仍显示相同入口，保留当前弹窗")
                repeated_reads = 0
                session_obj.tap_line(expand, screen)
                last_action = expand.text
                _watch_ad(session_obj, return_to_reward=True, return_to_watch=watch_reward)
                screen = session_obj.capture_in_app()
                continue
            if amount is None:
                raise UnconfirmedAd("未读到膨胀广告金币，保留当前弹窗")
            claims = _claims_below(expand, claims)
        if not claims and expand is None and task != "watch" and not _cumulative_reward(screen):
            return screen
        if len(claims) != 1 or last_action == claims[0].text:
            if watch_reward and repeated_reads < 3:
                repeated_reads += 1
                time.sleep(0.7)
                screen = session_obj.capture_in_app()
                continue
            raise UnconfirmedAd("未确认唯一的奖励结算按钮，保留当前弹窗")
        repeated_reads = 0
        session_obj.tap_line(claims[0], screen)
        last_action = claims[0].text
        time.sleep(1.0)
        screen = session_obj.capture_in_app()


@dataclass(frozen=True)
class AdOffer:
    coins: int | None
    resume: Line | None
    exit: Line | None


AD_OFFER_REGION = (0.24, 0.29, 0.76, 0.68)
AD_OFFER_HINT_RE = re.compile(r"^(?:再)?看(?:[一二两三四五六七八九十\d]+)?(?:个|条|段)?(?:视频|广告)额外获[得取]")


def _ad_offer(screen: Screen) -> AdOffer | None:
    left, top, right, bottom = AD_OFFER_REGION
    body = [line for line in screen.lines if left <= line.x <= right and top <= line.y <= bottom]
    headings = [line for line in screen.lines
                if left <= line.x <= right and 0.24 <= line.y <= 0.47 and (
        re.match(r"(?:再看(?:[一1-9０-９个条段\s．.·]|$)|额外获得)", line.text.strip())
        or AD_OFFER_HINT_RE.match(safety.normalize(line.text))
        or (re.match(r"再看", safety.normalize(line.text)) and "奖励" in line.text))]
    resumes = [line for line in body if 0.48 <= line.y <= 0.57
               and line.text.strip() in {"领取奖励", "继续领金币", "继续观看"}]
    exits_found = [line for line in body if 0.56 <= line.y <= 0.66
                   and re.fullmatch(r"坚持[退迟]出", line.text.strip())]
    if not exits_found and not (headings and resumes) and not any(
        re.search(r"额外获[得取]", safety.normalize(line.text)) for line in headings
    ):
        return None
    amounts = {
        int(re.sub(r"[,，]", "", match[1]))
        for line in body if line.y < 0.49 and headings
        if (match := COIN_AMOUNT_RE.fullmatch(line.text.strip().lstrip("+＋,， "))) is not None
    }
    if not amounts:
        amounts = {amount for line in headings if (amount := _ad_button_coins(line)) is not None}
    return AdOffer(next(iter(amounts)) if len(amounts) == 1 else None,
                   resumes[0] if len(resumes) == 1 else None,
                   exits_found[0] if len(exits_found) == 1 else None)


def _ad_offer_target(offer: AdOffer | None) -> Line | None:
    if offer is None or offer.coins is None:
        return None
    return offer.resume if offer.coins >= MIN_AD_OFFER_COINS else offer.exit


def _visible_ad_offer(screen: Screen, *, after_close: bool = False) -> AdOffer | None:
    offer = _ad_offer(screen)
    if not screen.png or _ad_offer_target(offer) is not None or (offer is None and not after_close):
        return offer
    left, top, right, bottom = AD_OFFER_REGION
    bounds = (round(left * screen.width), round(top * screen.height),
              round(right * screen.width), round(bottom * screen.height))
    cropped = Screen(screen.png, screen.width, screen.height, ocr.read_crop(screen, bounds))
    focused = _ad_offer(cropped)
    if focused is None or _ad_offer_target(focused) is None:
        return offer or focused
    if offer is not None and offer.coins is not None and offer.coins != focused.coins:
        return AdOffer(None, None, None)
    run_log.event("ad.offer.ocr", source="dialog_crop", offer_coins=focused.coins)
    return focused


def _ad_header(screen: Screen) -> bool:
    return any(line.y <= 0.16 and (line.text.startswith("广告") or "反馈" in line.text)
               for line in screen.lines)


def _ad_feed_badge(screen: Screen) -> bool:
    badge = [line.text for line in screen.lines if 0.68 <= line.x <= 0.98 and 0.14 <= line.y <= 0.25]
    return (_ad_feed_state(screen) is not None or _ad_feed_counter(screen) is not None
            or any(re.search(r"再看\s*\d{1,3}\s*秒", text) for text in badge))


def _ad_feed_edge(screen: Screen) -> str | None:
    if any(re.search(r"当前(?:是)?最后(?:一[个条])?(?:广告|视频)", line.text) for line in screen.lines):
        return "last"
    if any(re.search(r"当前(?:是)?第一(?:个|条)(?:广告|视频)|已是第一条", line.text) for line in screen.lines):
        return "first"
    return None


def _feed_status_text(texts: Sequence[str]) -> str | None:
    compact = [re.sub(r"\s+", "", text) for text in texts]
    if any(re.search(r"已(?:暂停|停止|停)|上滑继续|^(?:暂停|停止)$", text) for text in compact):
        return "paused"
    if any(re.search(r"(?:[赚賺]|贝兼)钱中|^钱中\d?$", text) for text in compact):
        return "earning"
    return None


def _ad_feed_state(screen: Screen, *, focused: bool = False) -> str | None:
    badge = [line.text for line in screen.lines if 0.77 <= line.x <= 0.98 and 0.16 <= line.y <= 0.26]
    state = _feed_status_text(badge)
    if state is not None or not focused or not screen.png or screen.width >= screen.height:
        return state
    from io import BytesIO

    try:
        from PIL import Image

        with Image.open(BytesIO(screen.png)) as source:
            width, height = source.size
            if (width, height) != (screen.width, screen.height):
                return None
            band = source.crop((round(0.838 * width), round(0.197 * height),
                                round(0.954 * width), round(0.220 * height))).convert("RGB")
        # 圆形金币图标下方是红底白字，全屏 OCR 经常忽略这三个字。
        for x in (0.07, 0.88):
            red, green, blue = band.getpixel((round(x * (band.width - 1)), band.height // 2))
            if red < 175 or red - green < 75 or red - blue < 45:
                return None
        mask = band.convert("L").point(lambda value: 0 if value >= 170 else 255)
        lines = _zoomed_ocr(mask, max(2, round(7200 / height)), border=18)
    except (ImportError, OSError, ValueError):
        return None
    return _feed_status_text([line["text"] for line in lines])


def _ad_feed_counter(screen: Screen) -> int | None:
    badge = [line for line in screen.lines if 0.80 <= line.x <= 0.98 and 0.145 <= line.y <= 0.215]
    units = [line for line in badge if line.text.strip() == "金币"]
    amounts = set()
    for line in badge:
        text = line.text.strip()
        combined = re.fullmatch(r"([0-9]{1,9})\s*金币", text)
        if combined:
            amounts.add(int(combined[1]))
        elif re.fullmatch(r"[0-9]{1,9}/?", text) and any(
                abs(unit.x - line.x) < 0.025 and 0.006 <= unit.y - line.y <= 0.042 for unit in units):
            amounts.add(int(text.rstrip("/")))
    return amounts.pop() if len(amounts) == 1 else None


def _ad_live_page(screen: Screen) -> bool:
    return (ocr.find(screen, r"更?多直播", (0.75, 1), (0.06, 0.14)) is not None
            and ocr.find(screen, r"本场点赞|人气榜|小时榜", (0, 0.4), (0.04, 0.14)) is not None)


def _ad_live_recommendation_exit(screen: Screen) -> Line | None:
    if ocr.find(screen, r"^为你精选以下直播$", (0.25, 0.75), (0.44, 0.56)) is None:
        return None
    buttons = ocr.find_all(screen, r"^退出不看了$", (0.25, 0.75), (0.88, 0.95))
    return buttons[0] if len(buttons) == 1 else None


def _ad_live_close(screen: Screen) -> Line | None:
    if not _ad_live_page(screen):
        return None
    hits = [line for line in screen.lines if 0.03 <= line.y <= 0.085 and line.max_x >= 0.92
            and re.search(r"[×✕xX]$", line.text.strip())]
    if len(hits) != 1:
        return None
    hit = hits[0]
    right = min(1.0, hit.max_x)
    left = max(hit.min_x, right - hit.h * screen.height / screen.width)
    return Line("×", (left + right) / 2, hit.y, right - left, hit.h)


def _soda_live_player(session_obj: Session) -> bool:
    """汽水听歌广告会跳进自有直播间，顶栏关闭叉经常读不出文字。"""
    try:
        foreground = session_obj.adb.foreground()
    except (AdbError, AttributeError, OSError, subprocess.SubprocessError):
        return False
    return "LivePlayer" in foreground or "live.plugin" in foreground


def _ad_live_icon(screen: Screen) -> Line | None:
    """右上角白叉叠在主播标识上时，按两条对角线核对，不靠固定坐标。"""
    if not screen.png or screen.width >= screen.height:
        return None
    from io import BytesIO

    from PIL import Image

    try:
        image = Image.open(BytesIO(screen.png)).convert("RGB")
    except (OSError, ValueError):
        return None
    if image.size != (screen.width, screen.height):
        return None
    left, right = round(0.88 * screen.width), screen.width - 1
    top, bottom = round(0.045 * screen.height), round(0.085 * screen.height)
    pixels = image.load()
    bright = {
        (x, y)
        for y in range(top, bottom)
        for x in range(left, right)
        if (color := pixels[x, y]) and max(color) >= 200 and max(color) - min(color) <= 40
    }
    seen: set[tuple[int, int]] = set()
    chosen: tuple[float, float, float, float] | None = None
    for start in bright:
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        points: list[tuple[int, int]] = []
        while stack:
            current = stack.pop()
            points.append(current)
            cx, cy = current
            for nxt in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                if nxt in bright and nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        width, height = max(xs) - min(xs), max(ys) - min(ys)
        if not (14 <= width <= 40 and 14 <= height <= 40 and abs(width - height) <= 8 and len(points) >= 40):
            continue
        falling = rising = on_cross = 0
        for x, y in points:
            dx, dy = (x - min(xs)) / width, (y - min(ys)) / height
            first, second = abs(dx - dy) <= 0.28, abs(dx + dy - 1) <= 0.28
            falling += first
            rising += second
            on_cross += first or second
        if min(falling, rising) < 0.45 * len(points) or on_cross < 0.90 * len(points):
            continue
        center = ((min(xs) + max(xs)) / 2 / screen.width, (min(ys) + max(ys)) / 2 / screen.height,
                  width / screen.width, height / screen.height)
        if chosen is None or center[0] > chosen[0]:
            chosen = center
    if chosen is None:
        return None
    return Line("×", chosen[0], chosen[1], chosen[2], chosen[3])


def _ad_session_screen(screen: Screen) -> bool:
    return (_ad_header(screen) or _ad_feed_badge(screen) or _ad_offer(screen) is not None
            or _ad_live_page(screen) or _ad_live_recommendation_exit(screen) is not None
            or any(AD_COUNT_RE.search(line.text) or line.text.strip() == "坚持退出" for line in screen.lines))


def _ad_returned_to_board(screen: Screen) -> bool:
    return (ocr.find(screen, r"^福利中心$", y_range=(0.02, 0.13)) is not None
            and (ocr.find(screen, r"^金币收[益盖]|做任务\s*[赚賺]金币", y_range=(0.08, 0.88)) is not None
                 or any(_entry_anchor(screen, key) is not None for key in ENTRY_TITLES)))


def _wait_for_coin_ad(session_obj: Session, screen: Screen | None, *, feed: bool, budget: float,
                      awaiting_new: bool, observe_time: Callable[[int], None],
                      return_to_reward: bool = False, return_to_watch: bool = False,
                      allow_shop: bool = False) -> bool:
    """完成当前广告，False 表示用户要求的续看操作已发出。"""
    deadline = _task_time(session_obj) + budget
    transition_deadline = min(deadline, _task_time(session_obj) + (22 if return_to_watch else 12))
    uncertain_offer_until: float | None = None
    board_confirmed_once = False
    highest_counter: int | None = None
    last_feed_progress_at: float | None = None
    feed_offer_requested = False
    ad_seen = False
    timer_seen = False
    initial_live = screen is not None and (_ad_live_page(screen) or _ad_live_recommendation_exit(screen) is not None)
    close_sent = False
    close_attempts = 0
    end_card_back_sent = False
    live_close_sent = False
    live_back_sent = False
    live_icon_seen: tuple[float, float] | None = None
    live_recommendation_exit_sent = False
    exit_sent = False
    claim_sent = False
    feed_down = True
    next_feed_swipe = 0.0
    recovery_until: float | None = None
    recovery_swipes = 0
    recovery_grace_used = False
    recovery_extended = False
    while _task_time(session_obj) < deadline:
        if screen is None:
            try:
                screen = session_obj.capture_in_app()
            except (ForegroundError, AdbError, UnresolvedScreen, subprocess.TimeoutExpired):
                time.sleep(1.0)
                continue
        current, screen = screen, None
        task_popup = _reward_task(current)
        reward_popup = task_popup is not None or _cumulative_reward(current)
        board_visible = not reward_popup and _ad_returned_to_board(current)
        offer = _visible_ad_offer(current, after_close=close_sent and not (exit_sent or reward_popup or board_visible))
        on_board = offer is None and board_visible
        if not on_board:
            board_confirmed_once = False
        ad_page = _ad_header(current)
        may_be_feed = feed and not (on_board or offer is not None or reward_popup or feed_offer_requested)
        feed_edge = _ad_feed_edge(current) if may_be_feed else None
        feed_state = _ad_feed_state(current, focused=True) if may_be_feed else None
        feed_ready = may_be_feed and (feed_edge is not None or feed_state is not None or _ad_feed_badge(current))
        counting = next((match for line in current.lines if line.y < 0.20
                         and (match := AD_COUNT_RE.search(line.text))), None)
        ad_seen = ad_seen or ad_page or feed_ready or counting is not None or offer is not None or initial_live
        if ocr.find(current, r"暂无(?:可用)?广告|广告(?:暂不可用|加载失败|次数已用完)",
                    (0.21, 0.79), (0.30, 0.75)) is not None:
            raise UnconfirmedAd("页面提示没有可播放的广告，保留当前页面")

        # 福利页会在任务冷却结束时重新排序。只在首条广告尚未开始时核对实际落点。
        if (allow_shop and not (awaiting_new or ad_seen or reward_popup or on_board)
                and ocr.find(current, r"^逛街(?:得|赚|贝兼)金[币市]$", (0.20, 0.80), (0.08, 0.23))
                and _shop_resume_screen(current)):
            raise ShopOpened(current)

        if awaiting_new:
            if offer is None and (counting is not None or feed_ready):
                awaiting_new = False
            elif _task_time(session_obj) >= transition_deadline:
                raise UnconfirmedAd("续看后未确认进入下一条广告或视频")
            else:
                time.sleep(0.8)
                continue

        if offer is not None:
            if exit_sent:
                time.sleep(0.8)
                continue
            amount = offer.coins
            target = _ad_offer_target(offer)
            if amount is None or target is None:
                if uncertain_offer_until is None:
                    uncertain_offer_until = _task_time(session_obj) + (8.0 if return_to_watch else 3.0)
                if _task_time(session_obj) >= uncertain_offer_until:
                    raise UnconfirmedAd("续看金币或对应按钮未能核实，保留当前弹窗")
                time.sleep(0.8)
                continue
            uncertain_offer_until = None
            if amount >= MIN_AD_OFFER_COINS:
                report("ad.offer", f"续看可得 {amount} 金币，继续观看", offer_coins=amount)
                session_obj.tap_line(target, current)
                return False
            report("ad.offer", f"续看可得 {amount} 金币，低于 {MIN_AD_OFFER_COINS}，选择坚持退出", offer_coins=amount)
            session_obj.tap_line(target, current)
            exit_sent = True
            time.sleep(1.0)
            continue

        claims = ocr.find_all(current, r"^(?:开心收下|收下)$", (0.28, 0.72), (0.45, 0.75))
        settled = (close_sent or exit_sent or claim_sent or live_close_sent or live_back_sent
                   or live_recommendation_exit_sent or feed_offer_requested)
        if (return_to_reward and ad_seen and (settled or timer_seen) and not ad_page and not feed_ready
                and counting is None and (reward_popup or len(claims) == 1)):
            return True
        if (return_to_watch and ad_seen and (settled or timer_seen) and not on_board and not ad_page
                and not feed_ready and counting is None and not claims and not reward_popup
                and _watch_feed(current, focused=True)):
            return True
        if not ad_page and ad_seen and len(claims) == 1 and not claim_sent:
            session_obj.tap_line(claims[0], current)
            claim_sent = True
            time.sleep(1.0)
            continue
        if on_board and not claims:
            if ad_seen and settled:
                if board_confirmed_once:
                    return True
                board_confirmed_once = True
                time.sleep(0.8)
                continue
            if _task_time(session_obj) >= transition_deadline:
                if not ad_seen and _task_list_open(current):
                    raise AdNotStarted(current)
                raise UnconfirmedAd("返回福利中心，未确认本次广告或视频机会和结算")

        if exit_sent:
            time.sleep(0.8)
            continue
        if feed_ready:
            # 右上角累计计数用于判断进展，退出报价以确认弹窗为准。
            now = _task_time(session_obj)
            if last_feed_progress_at is None:
                last_feed_progress_at = now
                next_feed_swipe = now + 3
            counter = _ad_feed_counter(current)
            if counter is not None and (highest_counter is None or counter > highest_counter):
                highest_counter = counter
                last_feed_progress_at = now
                deadline = now + budget
                recovery_grace_used = False
            hint = ocr.find(current, r"^最高(?:可)?得\s*[0-9]{1,7}\s*金币$", (0.60, 0.82), (0.13, 0.23))
            hint_coins = _ad_button_coins(hint) if hint is not None else None
            # 提示只决定何时打开续看弹窗，是否退出由弹窗实际报价决定。
            low_hint = hint_coins is not None and hint_coins < MIN_AD_OFFER_COINS
            if recovery_until is not None and feed_state == "earning" and feed_edge is None:
                report("video.feed.resumed", "已确认「赚钱中」，继续观看")
                last_feed_progress_at = now
                next_feed_swipe = now + 3
                if recovery_extended:
                    deadline = max(deadline, now + 10)
                recovery_until = None
                recovery_swipes = 0
            if (recovery_until is None and feed_edge is None and feed_state != "paused"
                    and (low_hint or (feed_state == "earning" and now - last_feed_progress_at >= 40))):
                report("video.offer.check", f"检查「{TASKS['video'].name}」的续看报价")
                session_obj.check_foreground()
                session_obj.adb.key("KEYCODE_BACK")
                feed_offer_requested = True
                time.sleep(2.0)
                continue
            if feed_edge is not None or feed_state == "paused":
                if recovery_until is None:
                    feed_down = feed_edge == "first" if feed_edge is not None else not feed_down
                    recovery_extended = now + 18 > deadline and not recovery_grace_used
                    if recovery_extended:
                        deadline = now + 18
                        recovery_grace_used = True
                    recovery_until = min(deadline, now + 18)
                    next_feed_swipe = now
                    reason = "金币图标显示暂停或停止" if feed_state == "paused" else "已到视频列表边缘"
                    report("video.feed.reverse", f"{reason}，调整滑动方向并核对「赚钱中」")
                elif feed_edge is not None:
                    feed_down = feed_edge == "first"
            if recovery_until is not None:
                if now >= recovery_until:
                    raise UnconfirmedAd("反向滑动后未确认恢复「赚钱中」，保留当前页面")
                if (feed_edge is None and feed_state != "paused") or recovery_swipes >= 4:
                    time.sleep(0.5)
                    continue
            if now < next_feed_swipe or (recovery_until is None and feed_state != "earning"):
                time.sleep(0.5)
                continue
            if recovery_until is not None:
                if recovery_swipes and feed_edge is None:
                    feed_down = not feed_down
                recovery_swipes += 1
            session_obj.check_foreground()
            session_obj.adb.swipe(*session_obj.profile.swipe(
                current.width, current.height, down=feed_down, area=(0.25, 0.65, 0.28, 0.83),
            ))
            delay = 2.0 if recovery_until is not None else session_obj.profile.rng.uniform(3.0, 5.0)
            next_feed_swipe = _task_time(session_obj) + delay
            time.sleep(0.45)
            continue
        if recovery_until is not None and not on_board and counting is None:
            if _task_time(session_obj) >= recovery_until:
                raise UnconfirmedAd("反向滑动后未确认恢复「赚钱中」，保留当前页面")
            time.sleep(0.8)
            continue
        if counting is not None:
            timer_seen = True
            remaining = int(counting[1])
            observe_time(remaining)
            wait = min(45.0, remaining + 2, max(0.0, deadline - _task_time(session_obj)))
            if feed:
                time.sleep(min(0.6, wait))
            else:
                progress.wait_observed_ad(progress.APP_SODA, CURRENT_TASK, remaining, wait)
            continue
        live_player = (not ad_page and counting is None and offer is None and not reward_popup
                       and not feed_ready and not on_board and _soda_live_player(session_obj))
        if live_player:
            ad_seen = True
        if timer_seen or initial_live or live_player:
            recommendation_exit = _ad_live_recommendation_exit(current)
            if recommendation_exit is not None:
                if not live_recommendation_exit_sent:
                    session_obj.tap_line(recommendation_exit, current)
                    live_recommendation_exit_sent = True
                time.sleep(1.2)
                continue
            live_room = _ad_live_page(current) or live_player
            if not live_back_sent and live_room:
                live_close = None if live_close_sent else (_ad_live_close(current) or _ad_live_icon(current))
                if live_close is not None:
                    previous = live_icon_seen
                    live_icon_seen = (live_close.x, live_close.y)
                    if previous is not None and abs(previous[0] - live_close.x) < 0.03 and abs(previous[1] - live_close.y) < 0.02:
                        session_obj.tap_line(live_close, current)
                        live_close_sent = True
                        live_icon_seen = None
                else:
                    session_obj.check_foreground()
                    session_obj.adb.key("KEYCODE_BACK")
                    live_back_sent = True
                    live_icon_seen = None
                    report("ad.live.back", "已确认在直播间，返回广告结算")
                time.sleep(1.2)
                continue
        badge = _ad_end_badge(current.lines) if ad_page else None
        if ad_page and (badge is not None or timer_seen):
            close = _ad_close_control(current, badge=badge) if close_attempts < 2 else None
            # 结束页的关闭点过一次后页面还在，再点当前图标；仍关不掉才返回。
            if close is not None and not end_card_back_sent and (not close_sent or badge is not None):
                session_obj.tap_line(close, current)
                close_sent = True
                close_attempts += 1
                time.sleep(1.2)
                continue
            if badge is not None and close_sent and not end_card_back_sent:
                session_obj.check_foreground()
                session_obj.adb.key("KEYCODE_BACK")
                end_card_back_sent = True
                report("ad.end.back", "关闭按钮仍在，返回广告结算")
                time.sleep(1.2)
                continue
        if not ad_seen and _task_time(session_obj) >= transition_deadline:
            raise UnconfirmedAd("未确认有可播放的广告或视频")
        time.sleep(0.8)
    raise UnconfirmedAd("等待广告或视频结算超时，保留当前页面")


def _watch_ad(session_obj: Session, *, budget: float = 150,
              return_to_reward: bool = False, initial: Screen | None = None, feed: bool = False,
              return_to_watch: bool = False, allow_shop: bool = False) -> bool:
    """广告页：等倒计时 → 点右上角 X → 处理「再看一个视频」/累计奖励。"""
    awaiting_new = False
    while True:
        with progress.ad_countdown(progress.APP_SODA, CURRENT_TASK, budget) as observe_time:
            if _wait_for_coin_ad(session_obj, initial, feed=feed, budget=budget,
                                awaiting_new=awaiting_new, observe_time=observe_time,
                                return_to_reward=return_to_reward, return_to_watch=return_to_watch,
                                allow_shop=allow_shop):
                return True
        initial, awaiting_new = None, True


def _tier_anchor(screen: Screen, title: str) -> Line | None:
    anchors = [line for line in screen.lines if line.x < 0.55 and line.text.startswith(title)]
    return anchors[0] if len(anchors) == 1 else None


def _tier_row(screen: Screen, title: str) -> list[Line]:
    anchor = _tier_anchor(screen, title)
    if anchor is None:
        return []
    following = min((line.min_y for line in screen.lines
                     if line.x < 0.50 and line.y > anchor.y
                     and re.match(r"^(逛街|看广告|连续刷|连续看广告|红包雨|看视频|翻卡|签到).*(?:金币|金市|最高)",
                                  line.text)),
                    default=1.0)
    return [line for line in screen.lines
            if anchor.y + 0.045 <= line.y <= anchor.y + 0.16 and line.y < following]


TASK_CARD_AD_RE = re.compile(
    r"^(?:看视频|看广告|连续看广告|连续刷视频)(?:[赚賺]|贝兼|得)?金[币市]$"
)


def _select_reward_ad(ads: Sequence[Line]) -> Line | None:
    """从弹窗按钮里去掉福利列表标题和同一按钮的残缺识别。仍无法区分时返回 None。"""
    if not ads:
        return None
    titles = [line for line in ads if TASK_CARD_AD_RE.fullmatch(re.sub(r"\s+", "", line.text))]
    pool = [line for line in ads if line not in titles] or list(ads)
    if len(pool) == 1:
        return pool[0]
    compact = [(line, re.sub(r"\s+", "", line.text)) for line in pool]
    longer = [line for line, text in compact
              if not any(text != other and text in other for _, other in compact)]
    pool = longer or pool
    if len(pool) == 1:
        return pool[0]
    priced = [line for line in pool if _ad_button_coins(line) is not None]
    if len(priced) == 1:
        return priced[0]
    if priced:
        best = max(_ad_button_coins(line) or 0 for line in priced)
        winners = [line for line in priced if _ad_button_coins(line) == best]
        if len(winners) == 1:
            return winners[0]
        pool = winners
    if max(line.y for line in pool) - min(line.y for line in pool) <= 0.08:
        return max(pool, key=lambda line: line.y)
    return None


def _reward_controls(screen: Screen, pattern: re.Pattern[str]) -> list[Line]:
    return [line for line in screen.lines
            if 0.25 <= line.x <= 0.75 and 0.46 <= line.y <= 0.77 and pattern.match(line.text.strip())]


def _reward_control(screen: Screen, pattern: re.Pattern[str]) -> Line | None:
    hits = _reward_controls(screen, pattern)
    return hits[0] if len(hits) == 1 else None


def _listen_tier_amount(status: Line, row: Sequence[Line]) -> Line | None:
    matches = [line for line in row if re.fullmatch(r"[1-9][0-9]{1,3}", line.text.strip())
               and abs(line.x - status.x) < 0.025
               and 0.012 <= line.y - status.y <= 0.070
               and status.max_y < line.min_y
               and max(status.min_x, line.min_x) < min(status.max_x, line.max_x)]
    return matches[0] if len(matches) == 1 else None


def _listen_scroll_tiles(screen: Screen) -> list[tuple[Line, Line]]:
    row = _tier_row(screen, "听歌")
    tiles = []
    for status in row:
        # 最右侧 30 分钟大卡固定在列表之外，横滑的两端都必须落在它左侧。
        if not 0.12 <= status.x <= 0.73 or not re.fullmatch(
            r"待领取|已领取|\d{1,3}(?:秒|分钟)", status.text.strip()
        ):
            continue
        if (amount := _listen_tier_amount(status, row)) is not None:
            tiles.append((status, amount))
    return sorted(tiles, key=lambda tile: tile[0].x)


def _listen_fortune_tab(screen: Screen, previous: Screen) -> Line | None:
    hits = ocr.find_all(screen, r"^福利中心$", y_range=(0.02, 0.10))
    if hits:
        return hits[0] if len(hits) == 1 else None
    previous_hits = ocr.find_all(previous, r"^福利中心$", y_range=(0.02, 0.10))
    if len(previous_hits) != 1 or (screen.width, screen.height) != (previous.width, previous.height):
        return None
    if not ocr.find(screen, r"商城\s*福利中心", y_range=(0.02, 0.10)):
        return None
    # 演出页未选中的两个页签可能被 OCR 合并，按切换前的福利中心边界裁读。
    anchor = previous_hits[0]
    left = max(0, math.floor((anchor.min_x - 0.01) * screen.width))
    top = max(0, math.floor((anchor.min_y - 0.005) * screen.height))
    right = min(screen.width, math.ceil((anchor.max_x + 0.01) * screen.width))
    bottom = min(screen.height, math.ceil((anchor.max_y + 0.005) * screen.height))
    cropped = _cropped_ocr(screen, "crop", (left, top, right, bottom))
    hits = [Line("福利中心", item["x"] + item["w"] / 2, item["y"] + item["h"] / 2,
                 item["w"], item["h"]) for item in cropped if item["text"].strip() == "福利中心"]
    return hits[0] if len(hits) == 1 else None


def _scroll_listen_tiers(session_obj: Session, screen: Screen, *,
                         towards_right: bool) -> tuple[Screen, bool | None]:
    """返回最新页面，True 表示档位移动，False 表示该方向未移动，None 结束横滑。"""
    if not _listen_board(screen):
        raise UnresolvedScreen("未确认听歌档位所在的福利中心页面，停止横滑")
    tiles = _listen_scroll_tiles(screen)
    spans = [(left, right) for pos, left in enumerate(tiles) for right in tiles[pos + 1:]
             if 0.12 <= right[0].x - left[0].x <= 0.33]
    if not spans:
        report("listen.scroll.stop", "听歌档位滑动区域无法确认，停止横滑", level="warn")
        return screen, None
    left, right = max(spans, key=lambda span: span[1][0].x - span[0][0].x)
    top = max(status.max_y for status, _ in tiles)
    bottom = min(amount.min_y for _, amount in tiles)
    if (bottom - top) * screen.height < 3:
        report("listen.scroll.stop", "听歌档位行没有足够的滑动空间，停止横滑", level="warn")
        return screen, None

    profile = session_obj.profile
    def middle(low: float, high: float) -> float:
        return profile.rng.uniform(low + (high - low) * 0.25, high - (high - low) * 0.25)

    x1, x2 = (round(middle(max(label.min_x, amount.min_x),
                           min(label.max_x, amount.max_x)) * screen.width)
              for label, amount in (left, right))
    if towards_right:
        x1, x2 = x2, x1
    y = round(middle(top, bottom) * screen.height)
    gesture = (x1, y, x2, y, round(profile.swipe_duration() * 1000))
    session_obj.check_foreground()
    session_obj.adb.swipe(*gesture)
    wait = profile.swipe_pause()
    direction = "right" if towards_right else "left"
    report("scroll", "在听歌档位内横向查看", direction=direction, gesture=gesture, seconds=round(wait, 2))
    time.sleep(wait)

    current = session_obj.capture_in_app()
    if not _listen_board(current):
        time.sleep(profile.poll_delay())
        current = session_obj.capture_in_app()
    if not _listen_board(current):
        is_performance = (ocr.find(current, r"^演出$", y_range=(0.02, 0.10)) is not None
                          and ocr.find(current, r"演唱会|演出阵容|许愿活动", y_range=(0.10, 0.89)) is not None)
        tab = _listen_fortune_tab(current, screen) if is_performance else None
        if tab is None:
            raise UnresolvedScreen("听歌档位横滑后未确认仍在福利中心，停止横滑")
        session_obj.tap_line(tab, current)
        for _ in range(3):
            current = session_obj.capture_in_app()
            if _listen_board(current):
                report("listen.scroll.stop", "横滑切入演出页，已返回福利中心并停止横滑", level="warn")
                return current, None
            time.sleep(profile.poll_delay())
        raise UnresolvedScreen("横滑切入演出页，点击福利中心后未确认返回")

    new_tiles = _listen_scroll_tiles(current)
    moved = (len(new_tiles) != len(tiles) or any(
        abs(before[0].x - after[0].x) > 0.012 or before[1].text != after[1].text
        for before, after in zip(tiles, new_tiles)
    ))
    if not moved:
        report("listen.scroll.end", "听歌档位在该方向未移动", direction=direction)
    return current, moved


def _listen_receipt_amount(screen: Screen) -> int | None:
    if not (_cumulative_reward(screen) or _reward_task(screen) == "listen"):
        return None
    amounts = [int(re.sub(r"[,，]", "", match[1]))
               for line in screen.lines if 0.25 <= line.x <= 0.75 and 0.38 <= line.y <= 0.54
               if (match := re.fullmatch(r"[+＋]\s*(\d[\d,，]*)\s*金币", line.text.strip()))]
    return amounts[0] if len(amounts) == 1 and amounts[0] > 0 else None


def _relocate_listen_row(session_obj: Session) -> Screen | None:
    report("listen.relocate", "听歌档位移出当前画面，重新查找任务行核对状态")
    found = _locate_entry(session_obj, "listen", row_only=True)
    if found is None or not _listen_board(found[0]):
        return None
    page = found[0]
    state = _full_auto_availability(_fortune_row(page, "listen"), "listen")
    if state.daily_done or _pending_listen_tiers(page) or _listen_scroll_tiles(page):
        return page
    return None


def _finish_listen_reward(session_obj: Session, screen: Screen,
                          before: int | None = None) -> tuple[Screen, int | None]:
    if not (_reward_task(screen) == "listen" or _cumulative_reward(screen)):
        raise UnresolvedScreen("未读到听歌领奖弹窗")

    watched = False
    pressed = False
    previous_controls = None
    receipt_amount = None
    missing_row = False
    for attempt in range(8):
        if _listen_board(screen):
            return screen, receipt_amount
        # 最后一档领完后任务可能移到列表下方。先排除动画和未关闭的弹窗。
        if (pressed or watched) and _task_list_open(screen):
            if missing_row:
                after = coins_on(screen, retry_numbers=True)
                if before is not None and after is not None and after > before:
                    report("listen.credit", "听歌档位已移出当前画面，已在福利页核实余额增加")
                    return screen, receipt_amount
                relocated = _relocate_listen_row(session_obj)
                if relocated is not None:
                    return relocated, receipt_amount
                break
            missing_row = True
        else:
            missing_row = False
        if not pressed:
            if _cumulative_reward(screen):
                claim = _reward_control(screen, HAPPY_CLAIM_RE)
            elif _reward_task(screen) == "listen":
                current_ads = _reward_controls(screen, REWARD_AD_RE)
                ad = _select_reward_ad(current_ads)
                if current_ads and ad is None:
                    if previous_controls == ("ambiguous",):
                        raise UnresolvedScreen("听歌奖励广告按钮不唯一")
                    previous_controls = ("ambiguous",)
                    claims = []
                    controls = None
                else:
                    claims = _reward_controls(screen, CLAIM_RE)
                    controls = (ad.text if ad is not None else None, tuple(line.text for line in claims))
                claim = None
                if controls is not None and controls == previous_controls:
                    amount = _ad_button_coins(ad) if ad is not None else None
                    if ad is not None and (amount is None or amount >= MIN_AD_OFFER_COINS):
                        if not watched:
                            session_obj.tap_line(ad, screen)
                            _watch_ad(session_obj, return_to_reward=True)
                            screen = session_obj.capture_in_app()
                            watched = True
                            previous_controls = None
                            continue
                    else:
                        if ad is not None:
                            claims = _claims_below(ad, claims)
                        claim = claims[0] if len(claims) == 1 else None
                if controls is not None:
                    previous_controls = controls
            elif watched and _reward_task(screen) is None:
                claim = _reward_control(screen, HAPPY_CLAIM_RE)
            else:
                claim = None
            if claim is not None:
                session_obj.tap_line(claim, screen)
                pressed = True
                receipt_amount = _listen_receipt_amount(screen)
        if attempt < 7:
            time.sleep(0.65)
            screen = session_obj.capture_in_app()
    raise UnresolvedScreen("听歌领奖后未确认返回档位列表")


def _listen_board(screen: Screen) -> bool:
    anchor = _tier_anchor(screen, "听歌")
    return (anchor is not None and any(word in anchor.text for word in ("金币", "金市", "最高"))
            and not _ad_session_screen(screen) and _reward_task(screen) is None and not _cumulative_reward(screen)
            and _reward_control(screen, HAPPY_CLAIM_RE) is None)


def _pending_listen_tiers(screen: Screen) -> list[Line]:
    return [line for line in _tier_row(screen, "听歌") if line.text.strip() == "待领取"]


def _listen_pending_coins(screen: Screen) -> int | None:
    anchor = _tier_anchor(screen, "听歌")
    if anchor is None:
        return None
    totals = {int(re.sub(r"[,，]", "", match[1])) for line in screen.lines
              if line.x < 0.65 and 0.012 <= line.y - anchor.y <= 0.048
              if (match := re.match(r"^还有\s*(\d[\d,，]*)\s*金[币市]\s*待领取", line.text.strip()))}
    return next(iter(totals)) if len(totals) == 1 else None


def _same_pending_listen_tier(current: Line, original: Line, amount: Line | None, row: Sequence[Line]) -> bool:
    if abs(current.x - original.x) >= 0.025 or abs(current.y - original.y) >= 0.025:
        return False
    current_amount = _listen_tier_amount(current, row)
    return amount is None or current_amount is None or current_amount.text.strip() == amount.text.strip()


def _confirm_listen_tier(session_obj: Session, screen: Screen, original: Screen, tile: Line, *,
                         before: int | None, receipt_amount: int | None) -> tuple[Screen, int | None, bool]:
    amount = _listen_tier_amount(tile, _tier_row(original, "听歌"))
    pending_before = _listen_pending_coins(original)
    for attempt in range(5):
        if _listen_board(screen):
            row = _tier_row(screen, "听歌")
            pending = _pending_listen_tiers(screen)
            if not any(_same_pending_listen_tier(line, tile, amount, row) for line in pending):
                return screen, coins_on(screen, retry_numbers=True), False
            if attempt == 4:
                after = coins_on(screen, retry_numbers=True)
                pending_after = _listen_pending_coins(screen)
                if (receipt_amount is not None or (before is not None and after is not None and after > before)
                        or (pending_before is not None and pending_after is not None and pending_after < pending_before)):
                    report("listen.tier.refresh", "已确认本档结算，原位置尚未刷新，继续检查其它档位")
                    return screen, after, True
        elif before is not None and _task_list_open(screen):
            after = coins_on(screen, retry_numbers=True)
            if after is not None and after > before:
                return screen, after, False
        if attempt < 4:
            time.sleep(0.65)
            screen = session_obj.capture_in_app()
    raise UnresolvedScreen("领奖后原听歌档位的状态未更新")


def _recheck_listen_tiers(session_obj: Session, screen: Screen, previous_total: int | None
                          ) -> tuple[Screen, int] | None:
    if previous_total is None:
        return None
    for attempt in range(3):
        if _listen_board(screen):
            remaining = _listen_pending_coins(screen)
            if remaining is not None and remaining < previous_total:
                row = _tier_row(screen, "听歌")
                amounts = [_listen_tier_amount(line, row) for line in _pending_listen_tiers(screen)]
                if all(amount is not None for amount in amounts) and sum(
                        int(amount.text) for amount in amounts if amount is not None) == remaining:
                    return screen, remaining
        if attempt < 2:
            time.sleep(0.65)
            screen = session_obj.capture_in_app()
    return None


CHECK_IN_CARD_RE = r"^签到\s*\d{1,2}\s*天\s*(?:可)?领(?:取)?\s*\d{1,7}\s*金[币市]"
CHECK_IN_NEXT_RE = r"^明[日天]签到\s*[+＋]\s*[^\s]{1,7}\s*金[币市]$"
CHECK_IN_LISTEN_RE = r"^已听\s*(\d{1,2})\s*[/／]\s*(\d{1,2})\s*分钟\s*继续听歌$"
CHECK_IN_CLAIM_RE = r"^(?:立即签到|签到|签到领取?(?:\d{1,7})?金币)$"
CHECK_IN_DONE_RE = r"^(?:今日已签到|今日已领取|明天继续签到|明日再来)[。！!]?$"


def _check_in_card(screen: Screen) -> bool:
    return ocr.find(screen, CHECK_IN_CARD_RE + "|" + CHECK_IN_NEXT_RE,
                    (0.22, 0.70), (0.25, 0.39)) is not None


def _check_in_board_done(row: FortuneRow) -> bool:
    return row.anchor is not None and ocr.find(
        row.screen, CHECK_IN_DONE_RE, y_range=(row.anchor.y - 0.024, row.anchor.y + 0.052),
    ) is not None


def _check_in_finish(session_obj: Session, card: Screen, before: int | None) -> str:
    expand = claims = None
    for attempt in range(4):
        expand = _reward_control(card, EXPAND_RE)
        claims = _reward_controls(card, CLAIM_RE)
        tomorrow = ocr.find(card, CHECK_IN_NEXT_RE + "|" + CHECK_IN_DONE_RE, (0.23, 0.74), (0.25, 0.64))
        if expand is not None or claims or tomorrow is not None or not _check_in_card(card):
            break
        if attempt < 3:
            time.sleep(0.6)
            card = session_obj.capture_in_app()
    pending = ocr.find(card, r"^签到奖励$", (0.33, 0.66), (0.45, 0.56)) is not None
    if pending and expand is None and not claims:
        raise UnconfirmedAd("签到奖励已出现，未核实领奖按钮或膨胀广告金额")
    if expand is not None or claims:
        pending = True
        amount = _ad_button_coins(expand) if expand is not None else None
        if not (pending and not claims and amount is not None and amount < MIN_AD_OFFER_COINS):
            card = _settle_modals(session_obj, initial=card)
    completed_card = False
    if _check_in_card(card):
        if ocr.find(card, CHECK_IN_NEXT_RE + "|" + CHECK_IN_DONE_RE,
                    (0.23, 0.74), (0.25, 0.64)) is None:
            raise UnconfirmedAd("尚未确认签到卡更新为明日状态")
        completed_card = True
        session_obj.check_foreground()
        session_obj.adb.key("KEYCODE_BACK")
        for _ in range(4):
            card = session_obj.capture_in_app()
            if _task_list_open(card) and not _check_in_card(card):
                break
            time.sleep(0.6)
    if not _task_list_open(card) or _check_in_card(card):
        raise UnconfirmedAd("未确认返回福利页核对金币")
    after = coins_on(card, retry_numbers=True)
    if before is not None and after is not None and after > before:
        return "已领取签到奖励"
    if (completed_card and not pending) or _check_in_board_done(_fortune_row(card, "check-in")):
        return "签到状态已更新，已返回福利页"
    raise UnconfirmedAd("已处理签到奖励，福利页尚未确认金币到账")


def _check_in_listen(session_obj: Session, screen: Screen, button: Line, remaining: int) -> Screen:
    session_obj.tap_line(button, screen)
    playback = session_obj.capture_in_app()
    welfare = ocr.find(playback, r"^福利$", (0.60, 0.81), (0.84, 0.94))
    if welfare is None or _check_in_card(playback) or _ad_returned_to_board(playback):
        raise UnconfirmedAd("点击继续听歌后未确认进入播放页")
    report("check_in.listen", "等待签到要求的听歌进度", seconds=remaining)
    progress.wait(progress.APP_SODA, CURRENT_TASK, "等待签到听歌进度", remaining)
    playback = session_obj.capture_in_app()
    if _task_list_open(playback):
        return playback
    welfare = ocr.find(playback, r"^福利$", (0.60, 0.81), (0.84, 0.94))
    if welfare is None or _ad_session_screen(playback):
        raise UnconfirmedAd("听歌后未确认福利入口")
    session_obj.tap_line(welfare, playback)
    return session_obj.capture_in_app()


def _task_check_in(session_obj: Session, *, initial: Screen | None = None) -> str:
    screen = initial if initial is not None else session_obj.capture_in_app()
    if _check_in_card(screen):
        return _check_in_finish(session_obj, screen, coins_on(screen, retry_numbers=True))
    if initial is None:
        screen = _start_fortune_task(session_obj)
    before = coins_on(screen, retry_numbers=True)
    previous: tuple[int, int] | None = None
    unchanged = 0
    for _ in range(4):
        if not _task_list_open(screen):
            raise UnconfirmedAd("还未返回福利页，无法核对签到")
        row = _fortune_row(screen, "check-in")
        if row.button is None and not _check_in_board_done(row):
            row = _scan_fortune_rows(session_obj, "check-in", lambda item: item.button is not None
                                     or _check_in_board_done(item))
        if row is None:
            raise CheckInUnavailable("已扫描福利页，当前没有可执行的签到入口")
        if _check_in_board_done(row):
            return "福利页已确认今日签到完成"
        session_obj.tap_line(row.button, row.screen)
        for attempt in range(4):
            card = session_obj.capture_in_app()
            if _check_in_card(card):
                break
            if attempt < 3:
                time.sleep(0.6)
        else:
            raise UnconfirmedAd("点击签到入口后未确认签到卡")
        listen = ocr.find(card, CHECK_IN_LISTEN_RE, (0.30, 0.69), (0.51, 0.64))
        if listen is not None:
            match = re.fullmatch(CHECK_IN_LISTEN_RE, listen.text.strip())
            listened, required = int(match[1]), int(match[2])
            if not 0 <= listened < required <= 60:
                raise UnconfirmedAd("签到卡显示的听歌进度未核实")
            current = (listened, required)
            unchanged = unchanged + 1 if current == previous else 0
            if unchanged >= 2:
                raise UnconfirmedAd("两次返回签到卡后听歌进度仍未更新")
            previous = current
            report("check_in.progress", f"签到卡显示已听 {listened}/{required} 分钟")
            screen = _check_in_listen(session_obj, card, listen, (required - listened) * 60)
            continue
        claim = ocr.find(card, CHECK_IN_CLAIM_RE, (0.32, 0.68), (0.51, 0.64))
        if claim is not None:
            session_obj.tap_line(claim, card)
            card = session_obj.capture_in_app()
        return _check_in_finish(session_obj, card, before)
    raise UnconfirmedAd("多次核对后仍未能确认签到完成")


def _listen_resume_screen(screen: Screen) -> bool:
    """听歌任务可以直接接着当前画面，不必先退回福利页。"""
    return (_ad_session_screen(screen) or _reward_task(screen) == "listen"
            or _cumulative_reward(screen) or _listen_board(screen))


def _flip_resume_screen(screen: Screen) -> bool:
    """翻卡弹窗或已打开的翻卡广告要接着结算，不能先按返回。"""
    return _reward_task(screen) == "flip-card" or _flip_ad_open(screen)


def _task_listen(session_obj: Session, *, one_tier: bool = False) -> str:
    screen = session_obj.capture_in_app()
    total = 0
    if ((_ad_session_screen(screen) or _soda_live_player(session_obj)) and _reward_task(screen) is None
            and not _cumulative_reward(screen)):
        report("listen.ad.resume", "听歌广告尚未结算，先关闭当前广告")
        _watch_ad(session_obj, initial=screen, return_to_reward=True)
        screen = session_obj.capture_in_app()
    if _reward_task(screen) == "listen" or _cumulative_reward(screen):
        total = int(_reward_task(screen) == "listen")
        screen, receipt_amount = _finish_listen_reward(session_obj, screen)
        if total:
            progress.coin_event(TASKS["listen"].name, receipt_amount)
        if one_tier:
            return "已结算当前听歌奖励，交接下一项任务"
    elif not _listen_board(screen):
        if not _ensure_fortune(session_obj):
            return "未确认福利中心，未点击档位"
        found = _locate_entry(session_obj, "listen", row_only=True)
        if found is None:
            return "未确认听歌任务行，未点击档位"
        screen, _ = found
    # 先向右查看后面的档位，再回看左侧可能被手动移出画面的档位。
    scans = iter((True, True, True, False, False, False))
    stopped: set[bool] = set()
    sweep_total = _listen_pending_coins(screen)
    settled_slots: list[tuple[Line, Line | None]] = []
    while True:
        visible = _pending_listen_tiers(screen) if _listen_board(screen) else []
        row = _tier_row(screen, "听歌")
        pending = [line for line in visible if not any(_same_pending_listen_tier(line, tile, amount, row)
                                                      for tile, amount in settled_slots)]
        if not pending:
            if visible:
                refreshed = _recheck_listen_tiers(session_obj, screen, sweep_total)
                if refreshed is None:
                    if one_tier:
                        raise TierNotReady("已核对的听歌档位仍待刷新，先切换下一项")
                    return f"共领取 {total} 个听歌档位，已结算档位的界面仍待刷新"
                screen, sweep_total = refreshed
                settled_slots.clear()
                report("listen.tiers.refreshed", "待领取总额与卡片金额已核对，继续领取剩余档位",
                       pending_coins=sweep_total)
                continue
            direction = next((way for way in scans if way not in stopped), None)
            if direction is None:
                break
            screen, moved = _scroll_listen_tiers(session_obj, screen, towards_right=direction)
            if moved is None:
                break
            if not moved:
                stopped.add(direction)
            continue
        if total >= 12:
            raise UnresolvedScreen("本次已处理 12 个档位，仍有待领取档位")
        tile = pending[0]
        original = screen
        before = coins_on(screen, retry_numbers=True)
        session_obj.tap_line(tile, screen)
        for _ in range(4):
            screen = session_obj.capture_in_app()
            if _reward_task(screen) == "listen" or _cumulative_reward(screen):
                break
            time.sleep(0.7)
        screen, receipt_amount = _finish_listen_reward(session_obj, screen, before)
        screen, after, stale_slot = _confirm_listen_tier(session_obj, screen, original, tile,
                                                       before=before, receipt_amount=receipt_amount)
        if stale_slot:
            settled_slots.append((tile, _listen_tier_amount(tile, row)))
        total += 1
        earned = receipt_amount if receipt_amount is not None else (
            after - before if after is not None and before is not None else None)
        progress.coin_event(TASKS["listen"].name, earned)
        report("listen.tier", f"已完成 {total} 个听歌档位", claimed=total,
               visible_pending=len(_pending_listen_tiers(screen)), coins=after, delta=earned)
        if one_tier:
            return "已领取 1 个听歌档位，交接下一项任务"
        if not _listen_board(screen):
            relocated = _relocate_listen_row(session_obj)
            if relocated is None:
                break
            screen = relocated
        if _full_auto_availability(_fortune_row(screen, "listen"), "listen").daily_done:
            report("listen.daily.done", "听歌任务显示「明日再来」，今日已完成")
            break
    if one_tier and total == 0:
        raise TierNotReady("没有识别到「待领取」听歌档位")
    return f"共领取 {total} 个听歌档位" if total else "没有识别到「待领取」听歌档位"


def _run_coin_ad_task(session_obj: Session, key: str, *, entry: TaskEntry | None = None) -> None:
    if entry is not None:
        page, button = entry
        session_obj.tap_line(button, page)
        _watch_ad(session_obj, allow_shop=key == "ad" and session_obj.shop_done_on != date.today())
        return
    initial = session_obj.capture_in_app()
    if not (_ad_session_screen(initial) or (key == "video" and _ad_feed_state(initial, focused=True) is not None)):
        if not _ensure_fortune(session_obj):
            raise UnconfirmedAd("未确认福利中心，保留当前页面")
        if not _find_entry(session_obj, key):
            raise UnresolvedScreen(f"未确认「{TASKS[key].name}」的可用入口")
        initial = None
    _watch_ad(session_obj, initial=initial, feed=key == "video")


def _task_ad(session_obj: Session, *, entry: TaskEntry | None = None) -> str:
    _run_coin_ad_task(session_obj, "ad", entry=entry)
    return "广告链已结束并返回福利中心"


def _task_video(session_obj: Session) -> str:
    _run_coin_ad_task(session_obj, "video")
    return f"「{TASKS['video'].name}」已结束并返回福利中心"


SHOP_REWARD_RE = r"恭喜(?:累计)?(?:获取|获得)(?:逛街)?奖励"
SHOP_DONE_BANNER_RE = r"^已领完(?:今天|今日)(?:全部)?金币[，,]?\s*明[天日]再[来來]"
SHOP_DAILY_DONE_NOTE = "逛街今日奖励已领完，跳过本项"


def _shop_clock(screen: Screen, *, badge_only: bool = False) -> int | None:
    # 逛街视频流的悬浮计时器只有「28秒」一类的短文字。
    badges = ocr.find_all(screen, r"^\d{1,3}\s*秒$", (0.78, 0.96), (0.68, 0.86))
    if len(badges) == 1:
        return int(re.match(r"\d+", badges[0].text.strip())[0])
    if badge_only:
        return None
    for line in screen.lines:
        match = re.fullmatch(r"(?:再逛|倒计时|剩余|还需(?:浏览|逛)?)\s*[:：]?\s*(\d{1,3})\s*秒",
                             line.text.strip())
        if match:
            return int(match[1])
    return None


@dataclass(frozen=True)
class ShopFrame:
    seconds: int | None = None
    badge_visible: bool = False
    daily_done: bool = False


def _read_shop_timer(lines: list[dict]) -> ShopFrame | None:
    texts = [safety.normalize(item["text"]) for item in lines]
    if any(re.fullmatch(DAILY_DONE_RE, text) for text in texts):
        return ShopFrame(badge_visible=True, daily_done=True)
    hits = {int(match[1]) for text in texts
            if (match := re.fullmatch(r"(\d{1,3})秒(?:\1秒){0,2}", text))}
    if len(hits) == 1:
        return ShopFrame(hits.pop(), badge_visible=True)
    return None


def _shop_badge(screen: Screen) -> ShopFrame | None:
    """全屏 OCR 可能整行漏掉个位倒计时，放大黄色标签再单独识别。"""
    if not screen.png or screen.width >= screen.height:
        return None
    from io import BytesIO

    try:
        from PIL import Image

        with Image.open(BytesIO(screen.png)) as source:
            width, height = source.size
            if (width, height) != (screen.width, screen.height):
                return None
            band = source.crop((round(0.823 * width), round(0.757 * height),
                                round(0.910 * width), round(0.775 * height))).convert("RGB")
        # 标签左右两端是浅黄绿色，中央的深色文字不用于确认标签位置。
        left, right = [band.getpixel((round(x * (band.width - 1)), band.height // 2))
                       for x in (0.15, 0.87)]
        if (not all(red >= 205 and green >= 215 and green - blue >= 38
                    for red, green, blue in (left, right)) or left[2] - right[2] < 10):
            # 「明日再来」字宽不同，正常倒计时标签的边缘取样可能落在文字上。
            sample = band.resize((8, 4), Image.Resampling.NEAREST)
            colors = (sample.getpixel((x, y)) for x in range(8) for y in range(4))
            if sum(red >= 205 and green >= 195 and min(red, green) - blue >= 34
                   for red, green, blue in colors) >= 8:
                bounds = (round(0.806 * width), round(0.745 * height),
                          round(0.935 * width), round(0.79 * height))
                if any(re.fullmatch(DAILY_DONE_RE, line.text.strip()) for line in ocr.read_crop(screen, bounds)):
                    return ShopFrame(badge_visible=True, daily_done=True)
            return None
        mask = band.convert("L").point(lambda value: 255 if value >= 128 else 0)
        scale = max(3, round(9600 / height))
        result = _read_shop_timer(_zoomed_ocr(mask, scale, border=26))
        if result is not None:
            return result
        # Windows OCR 有时忽略孤立的「1秒」。横排同一标签，保留字符间距。
        strip = Image.new("L", (mask.width * 3, mask.height), 255)
        for index in range(3):
            strip.paste(mask, (index * mask.width, 0))
        return _read_shop_timer(_zoomed_ocr(strip, scale, border=26)) or ShopFrame(badge_visible=True)
    except (ImportError, OSError, ValueError):
        return None


def _shop_frame(screen: Screen, *, resuming: bool = False) -> ShopFrame | None:
    if (_ad_returned_to_board(screen) or _ad_feed_state(screen) is not None or _ad_offer(screen) is not None
            or ocr.find(screen, r"^去逛街$", (0.65, 0.98), (0.14, 0.90)) is not None):
        return None
    title = ocr.find(screen, r"^逛街(?:赚|得|看广告)", (0.20, 0.80), (0.08, 0.23))
    if title is not None and (ocr.find(screen, DAILY_DONE_RE, (0.81, 0.93), (0.745, 0.79))
                              or ocr.find(screen, SHOP_DONE_BANNER_RE, (0.20, 0.80), (0.13, 0.27))):
        return ShopFrame(badge_visible=True, daily_done=True)
    # 恢复任务时只认悬浮计时器，避免把其他页面的「剩余 N 秒」当成逛街。
    seconds = _shop_clock(screen, badge_only=resuming)
    if seconds is not None:
        return ShopFrame(seconds, badge_visible=True)
    badge = _shop_badge(screen)
    if badge is not None and (badge.daily_done or badge.seconds is not None):
        return badge
    if ocr.find(
        screen, r"逛街(?:赚|得|看广告)|^商品(?:列表|详情)?$|^立即购买$|^任务面板$",
    ) or (badge is not None and ocr.find(screen, r"来自[抖斗]音|人观看")):
        return badge if badge is not None else ShopFrame()
    return None


def _shop_product_page(screen: Screen) -> bool:
    """领奖后倒计时消失，商品或直播页仍留在逛街容器里。"""
    if _ad_returned_to_board(screen) or _ad_session_screen(screen):
        return False
    return ocr.find(screen, r"人观看|去观看|官方旗舰店|来自[抖斗]音") is not None


def _shop_resume_screen(screen: Screen) -> bool:
    if _ad_session_screen(screen) or _reward_task(screen) is not None:
        return False
    shop = _shop_frame(screen, resuming=True)
    return shop is not None and shop.badge_visible and not shop.daily_done


def _mark_shop_daily_done(session_obj: Session) -> None:
    today = date.today()
    if session_obj.shop_done_on != today:
        session_obj.shop_done_on = today
        report("shop.daily.done", SHOP_DAILY_DONE_NOTE, task="shop")


def _shop_content(screen: Screen) -> tuple[tuple[str, int], ...]:
    return tuple(sorted((line.text.strip(), round(line.y * 100)) for line in screen.lines
                        if 0.19 <= line.y <= 0.82 and line.x <= 0.75 and len(line.text.strip()) >= 3
                        and not re.search(r"倒计时|剩余|\d+\s*秒|恭喜", line.text)))


def _task_shop(session_obj: Session, *, entry: TaskEntry | None = None) -> str:
    if session_obj.shop_done_on == date.today():
        raise ShopDailyDone(SHOP_DAILY_DONE_NOTE)
    screen = entry[0] if entry is not None else session_obj.capture_in_app()
    shop = _shop_frame(screen)
    if entry is not None or shop is None and not ocr.find(screen, SHOP_REWARD_RE, (0.22, 0.78), (0.20, 0.68)):
        if entry is not None:
            session_obj.tap_line(entry[1], screen)
        else:
            if not _ensure_fortune(session_obj):
                raise UnconfirmedAd("未确认福利中心，保留当前页面")
            availability, target = _scan_full_auto_task(session_obj, "shop")
            if availability.daily_done:
                _mark_shop_daily_done(session_obj)
                raise ShopDailyDone(SHOP_DAILY_DONE_NOTE)
            if target is None:
                raise UnresolvedScreen(f"未确认「{TASKS['shop'].name}」的可用入口")
            session_obj.tap_line(target[1], target[0])
        screen = session_obj.capture_in_app()
        shop = _shop_frame(screen)

    return _browse_shop(session_obj, screen, shop)


def _browse_shop(session_obj: Session, screen: Screen, shop: ShopFrame | None) -> str:
    """接续已打开的逛街页面，绝不重新查找或点击入口。"""
    deadline = _task_time(session_obj) + 150
    confirmed = False
    unknown_since = _task_time(session_obj)
    settled_at: float | None = None
    down = True
    reached_bottom = False
    last_swiped_content = None
    last_seconds: int | None = None
    last_change = _task_time(session_obj)
    last_seen = None
    with progress.ad_countdown(progress.APP_SODA, CURRENT_TASK, 150) as observe:
        while _task_time(session_obj) < deadline:
            now = _task_time(session_obj)
            if ocr.find(screen, SHOP_REWARD_RE, (0.22, 0.78), (0.20, 0.68)):
                claims = ocr.find_all(screen, r"^开心收下$", (0.22, 0.78), (0.36, 0.91))
                if len(claims) != 1:
                    raise UnconfirmedAd("逛街奖励的「开心收下」按钮未确认，保留当前弹窗")
                session_obj.tap_line(claims[0], screen)
                break
            if shop is not None and shop.daily_done:
                _mark_shop_daily_done(session_obj)
                if not _ensure_fortune(session_obj, settle_pending=False):
                    raise UnconfirmedAd("逛街今日已结束，未确认返回福利中心")
                raise ShopDailyDone(SHOP_DAILY_DONE_NOTE)
            if _ad_returned_to_board(screen) and confirmed:
                raise UnconfirmedAd("已返回福利中心，未确认逛街奖励")
            seconds = shop.seconds if shop is not None else None
            badge_visible = shop is not None and shop.badge_visible
            bottom = ocr.find(screen, r"没有更多|暂无更多|已经到底|已到底|到达底部|当前是最后一个",
                              (0.1, 0.9), (0.38, 0.97)) is not None
            bottom_without_clock = (bottom and not badge_visible and last_seen is not None and now - last_seen <= 12
                                    and _ad_feed_state(screen) is None and _ad_offer(screen) is None
                                    and not _ad_returned_to_board(screen))
            if badge_visible:
                if last_seen is None:
                    last_change = now
                last_seen = now
            if seconds is not None:
                if seconds != last_seconds:
                    last_seconds = seconds
                    last_change = now
                observe(seconds)
                if seconds == 0 and settled_at is None:
                    settled_at = now
            if settled_at is not None:
                if now - settled_at >= 12:
                    raise UnconfirmedAd("逛街倒计时已结束，未见奖励弹窗")
            elif shop is not None or bottom_without_clock:
                confirmed = True
                unknown_since = now
                if (badge_visible or bottom_without_clock) and now - last_change >= 5:
                    content = _shop_content(screen)
                    blocked = bool(content) and content == last_swiped_content
                    if bottom or (down and blocked):
                        if not reached_bottom:
                            report("shop.reverse", "已到列表底部，向上返回已浏览内容")
                        reached_bottom, down = True, False
                    elif not down and blocked:
                        down = True
                    elif reached_bottom:
                        down = session_obj.profile.rng.choice((True, False))
                    detail = f"倒计时 {seconds} 秒，5 秒未变化" if seconds is not None else "5 秒未读到倒计时进展"
                    report("shop.stalled", f"{detail}，{'向下浏览' if down else '向上返回'}")
                    session_obj.check_foreground()
                    session_obj.adb.swipe(*session_obj.profile.swipe(
                        screen.width, screen.height, down=down, area=(0.40, 0.30, 0.56, 0.70), distance=(0.21, 0.31),
                    ))
                    last_swiped_content = content
                    last_change = _task_time(session_obj)
            elif now - unknown_since >= 15:
                raise UnconfirmedAd("连续 15 秒未确认逛街页面，保留当前画面")
            time.sleep(0.5)
            screen = session_obj.capture_in_app()
            shop = _shop_frame(screen)
        else:
            raise UnconfirmedAd("等待逛街奖励超时，保留当前页面")

    unknown = 0
    for _ in range(6):
        screen = session_obj.capture_in_app()
        if _ad_returned_to_board(screen):
            return "已收下逛街奖励并返回福利中心"
        if ocr.find(screen, SHOP_REWARD_RE):
            unknown = 0
            time.sleep(0.6)
            continue
        offer = _ad_offer(screen)
        target = _ad_offer_target(offer)
        if target is not None:
            unknown = 0
            if offer.coins >= MIN_AD_OFFER_COINS:
                report("shop.offer", f"续看可得 {offer.coins} 金币，继续观看", offer_coins=offer.coins)
                _watch_ad(session_obj, initial=screen, budget=120)
            else:
                report("shop.offer", f"续看可得 {offer.coins} 金币，低于 {MIN_AD_OFFER_COINS}，选择坚持退出",
                       offer_coins=offer.coins)
                session_obj.tap_line(target, screen)
                time.sleep(0.8)
            continue
        shop = _shop_frame(screen)
        if shop is not None and shop.daily_done:
            _mark_shop_daily_done(session_obj)
        if shop is None and not _shop_product_page(screen):
            unknown += 1
            if unknown >= 3:
                raise UnconfirmedAd("已提交逛街奖励，当前页面未确认")
            time.sleep(0.5)
            continue
        unknown = 0
        session_obj.check_foreground()
        back = _exit_control(screen)
        if back is None:
            report("shop.back", "奖励弹窗已关闭，返回福利中心")
            session_obj.adb.key("KEYCODE_BACK")
        else:
            session_obj.tap_line(back, screen)
        time.sleep(0.7)
    raise UnconfirmedAd("已提交逛街奖励，未确认返回福利中心")


WATCH_FEED_COINS_RE = r"^看视频已(?:[赚賺]|贝兼)\s*([\d,，]{1,9})\s*(?:金[币市])?$"
WATCH_FEED_END_RE = r"^(?:暂无更多(?:视频|推荐(?:内容)?)?|没有更多(?:视频|推荐(?:内容)?)?了?|(?:已经|已)到底了|到底了)[。！!]?$"
WATCH_FEED_SPEED_RE = r"^[12][.·．][0Oo][xX×]$"
WATCH_FEED_SWIPE_DISTANCE = (0.32, 0.39)
WATCH_REMAINING_RE = r"^再看\s*(\d{1,3})\s*个视频"


def _watch_feed_coins(screen: Screen) -> int | None:
    badge = ocr.find(screen, WATCH_FEED_COINS_RE, (0.53, 0.85), (0.03, 0.10))
    if badge is None:
        return None
    amount = re.sub(r"\D", "", re.fullmatch(WATCH_FEED_COINS_RE, badge.text.strip())[1])
    return int(amount) if amount else None


def _watch_feed(screen: Screen, *, focused: bool = False) -> bool:
    if _watch_feed_coins(screen) is not None:
        return True
    header = ocr.find(screen, r"^视频$", (0.35, 0.65), (0.03, 0.10))
    if header is not None and (_watch_feed_end(screen) or ocr.find(
            screen, r"关注$|展开$|" + WATCH_FEED_SPEED_RE, y_range=(0.58, 0.94)) is not None):
        return True
    if not focused or not screen.png or screen.width >= screen.height:
        return False

    # 视频铺在两处叠加控件后方，整图 OCR 可能把白色控件混进歌词或谱面。
    from io import BytesIO
    from PIL import Image, ImageOps

    title_band = (0.41, 0.038, 0.59, 0.077)
    # 倍速有的在左下，有的在底部播放条正中（例如「1.0x」）。
    speed_bands = ((0.224, 0.873, 0.374, 0.922), (0.38, 0.850, 0.62, 0.945))
    with Image.open(BytesIO(screen.png)) as image:
        def mask(bounds: tuple[float, float, float, float]):
            box = tuple(round(value * image.size[index % 2]) for index, value in enumerate(bounds))
            cropped = ImageOps.grayscale(image.crop(box))
            return cropped.point(lambda value: 0 if value >= 205 else 255)

        title = mask(title_band)
        speeds = [mask(bounds) for bounds in speed_bands]
    confirmed = any(line["text"].strip() == "视频" for line in _zoomed_ocr(title, 3, border=23)) and any(
        re.fullmatch(WATCH_FEED_SPEED_RE, line["text"].strip())
        for speed in speeds for line in _zoomed_ocr(speed, 3, border=23))
    if confirmed:
        run_log.event("watch.feed.ocr", source="header_and_playback_speed")
    return confirmed


def _watch_feed_end(screen: Screen) -> bool:
    return ocr.find(screen, WATCH_FEED_END_RE, (0.25, 0.75), (0.35, 0.88)) is not None


def _watch_reward_screen(screen: Screen) -> bool:
    if _ad_session_screen(screen) or _cumulative_reward(screen):
        return True
    task = _reward_task(screen)
    return task == "watch" or task is None and bool(
        _reward_controls(screen, EXPAND_RE) or _reward_controls(screen, CLAIM_RE))


def _watch_page(screen: Screen) -> str | None:
    if _watch_reward_screen(screen):
        return "reward"
    if _task_list_open(screen):
        return "board"
    if _watch_feed(screen, focused=True):
        return "feed"
    return None


def _wait_watch_page(session_obj: Session, screen: Screen, *,
                     failure: str,
                     accept: Callable[[str, Screen], bool] | None = None) -> tuple[str, Screen]:
    for attempt in range(5):
        if _soda_live_player(session_obj) and _ad_live_icon(screen) is not None:
            report("watch.live", "看视频广告停在直播间，先关闭直播")
            _watch_ad(session_obj, initial=screen, return_to_reward=True, return_to_watch=True)
            screen = session_obj.capture_in_app()
            continue
        page = _watch_page(screen)
        if page is not None and (accept is None or accept(page, screen)):
            return page, screen
        if attempt == 0:
            report("watch.page.retry", "等待页面刷新并复核视频、奖励或福利中心")
        if attempt < 4:
            time.sleep(0.7)
            screen = session_obj.capture_in_app()
    message = f"{failure}，保留当前页面"
    if _watch_page(screen) is None:
        raise UnknownWatchPage(message)
    raise UnconfirmedAd(message)


def _back_to_watch_page(session_obj: Session, failure: str) -> tuple[str, Screen]:
    """画面没有读到时返回一次，再确认任务页、视频或奖励。"""
    report("watch.page.back", "当前页面未确认，返回任务页")
    session_obj.check_foreground()
    session_obj.adb.key("KEYCODE_BACK")
    time.sleep(0.8)
    return _wait_watch_page(
        session_obj, session_obj.capture_in_app(),
        accept=lambda state, _screen: state in {"board", "feed", "reward"},
        failure=failure,
    )


def _watch_clip_labels(screen: Screen) -> set[str]:
    # 比较作者、作品名和说明，忽略画面中央滚动的字幕。
    return {label for line in screen.lines if 0.60 <= line.y <= 0.74 and line.min_x < 0.43
            if len(label := re.sub(r"[\W_]+", "", line.text)) >= 5 and not label.isdigit()}


def _browse_watch_feed(session_obj: Session, screen: Screen, remaining: int | None) -> tuple[str, Screen]:
    """在确认的视频页内换片，到领取节点时把当前画面交回结算流程。"""
    down = True
    blocked: set[bool] = set()
    same_clip = changed_clips = 0
    previous_clip = _watch_clip_labels(screen)
    first_coins = _watch_feed_coins(screen) or 0
    style = session_obj.profile.scroll_style
    low, high = WATCH_FEED_SWIPE_DISTANCE
    distance = (low / style, high / style)
    goal = min(remaining, 30) if remaining is not None and remaining > 0 else 12

    for _ in range(goal + 4):
        if (coins := _watch_feed_coins(screen)) is not None and coins > first_coins:
            report("watch.feed.reward", f"视频页显示已赚 {coins} 金币，返回福利中心核对待领取档位")
            break
        if (down and _watch_feed_end(screen)) or same_clip >= 2:
            blocked.add(down)
            if len(blocked) == 2:
                report("watch.feed.edge", "两个方向都未换片，返回福利中心核对档位进度")
                break
            down = not down
            same_clip = 0
            report("watch.feed.reverse", "下滑未换片，改为往回滚动" if not down else "回滚未换片，改为向下观看")

        gesture = session_obj.profile.swipe(screen.width, screen.height, down=down,
                                            area=(0.30, 0.23, 0.48, 0.69), distance=distance)
        session_obj.check_foreground()
        session_obj.adb.swipe(*gesture)
        wait = session_obj.profile.rng.uniform(3.0, 5.0)
        report("scroll", "向下观看视频" if down else "往回滚动观看视频",
               direction="down" if down else "up", gesture=gesture, seconds=round(wait, 2),
               distance=abs(gesture[3] - gesture[1]), duration=gesture[4] / 1000)
        session_obj.save()
        time.sleep(wait)
        try:
            page, screen = _wait_watch_page(session_obj, session_obj.capture_in_app(),
                                            failure="滑动后仍未确认视频、奖励或福利页面")
        except UnconfirmedAd:
            report("watch.feed.back", "滑动后页面未确认，返回后重新核对")
            session_obj.check_foreground()
            session_obj.adb.key("KEYCODE_BACK")
            time.sleep(0.8)
            page, screen = _wait_watch_page(session_obj, session_obj.capture_in_app(),
                                            failure="返回后仍未确认视频、奖励或福利页面")
        if page != "feed":
            return page, screen

        clip = _watch_clip_labels(screen)
        if previous_clip and clip:
            same = len(previous_clip & clip) >= min(2, len(previous_clip), len(clip))
            same_clip = same_clip + 1 if same else 0
            if not same:
                changed_clips += 1
                blocked.clear()
        if clip:
            previous_clip = clip
        if changed_clips >= goal:
            break

    session_obj.check_foreground()
    session_obj.adb.key("KEYCODE_BACK")
    time.sleep(1.0)
    return _wait_watch_page(session_obj, session_obj.capture_in_app(), accept=lambda page, _screen: page != "feed",
                            failure="离开视频页后仍未确认奖励或福利中心")


def _watch_claim_target(row: FortuneRow) -> Line | None:
    if row.button is not None and row.button.text.strip() == "领金币":
        return row.button
    return next((line for line in _tier_row(row.screen, "看视频") if line.text.strip() == "待领取"
                 and line.y <= 0.81 and not _chest_covers(line, row.chest)), None)


def _watch_remaining(row: FortuneRow) -> int | None:
    if row.anchor is None:
        return None
    hint = ocr.find(row.screen, WATCH_REMAINING_RE, (0.04, 0.65), (row.anchor.y, row.anchor.y + 0.055))
    return int(re.match(WATCH_REMAINING_RE, hint.text)[1]) if hint is not None else None


def _watch_claim_changed(before: FortuneRow, target: Line, current: Screen) -> bool:
    after = _fortune_row(current, "watch")
    if after.anchor is None:
        # 单帧漏读标题并不能证明这个档位已结算。
        return False
    if target is before.button:
        return bool(after.button is not None and after.button.text.strip() == "去完成")
    return any(line.text.strip() == "已领取" and abs(line.x - target.x) < 0.04
               for line in _tier_row(current, "看视频"))


def _task_watch(session_obj: Session, *, initial: Screen | None = None, one_tier: bool = False) -> str:
    screen = initial if initial is not None else session_obj.capture_in_app()
    try:
        page, screen = _wait_watch_page(session_obj, screen, failure="未确认看视频任务的起始页面")
    except UnknownWatchPage:
        page, screen = _back_to_watch_page(session_obj, "返回后仍未确认视频、奖励或任务页")
    total = 0
    checkpoints_without_progress = 0
    remaining = None
    viewing = False
    claim_pending = False
    entry_returns = 0

    while True:
        if page == "reward":
            screen = _settle_modals(session_obj, initial=screen, watch_reward=True)
            page, screen = _wait_watch_page(session_obj, screen, accept=lambda state, _screen: state != "reward",
                                            failure="奖励结算后未确认返回视频或福利中心")
            if claim_pending:
                total += 1
                claim_pending = False
            elif one_tier:
                total = max(total, 1)
            if one_tier and total >= 1 and page != "feed":
                return f"已领取 {total} 个看视频档位，交接下一项任务"
            continue
        if page == "feed":
            page, screen = _browse_watch_feed(session_obj, screen, remaining)
            continue

        row = _fortune_row(screen, "watch")
        if row.anchor is None or row.anchor.y > 0.70 or (row.button is None and _watch_claim_target(row) is None):
            row = _scan_fortune_rows(session_obj, "watch", lambda item: item.anchor is not None
                                     and item.anchor.y <= 0.70
                                     and (item.button is not None or _watch_claim_target(item) is not None))
        if row is None:
            if total:
                return f"共领取 {total} 个档位，福利页已无可继续的看视频入口"
            raise UnconfirmedAd("福利页未确认可执行的看视频入口或待领取档位")
        screen = row.screen
        claim = _watch_claim_target(row)
        if claim is not None:
            if total >= 8:
                raise UnconfirmedAd("核对多次后仍有待领取档位，保留当前页面")
            session_obj.tap_line(claim, screen)
            page, screen = _wait_watch_page(
                session_obj, session_obj.capture_in_app(),
                accept=lambda state, current: state == "reward" or state == "board"
                and _watch_claim_changed(row, claim, current),
                failure="点击领奖后未确认奖励弹窗或档位更新",
            )
            if page == "reward":
                claim_pending = True
            else:
                total += 1
                if one_tier:
                    return f"已领取 {total} 个看视频档位，交接下一项任务"
            viewing = False
            checkpoints_without_progress = 0
            continue

        if one_tier and viewing:
            raise TierNotReady(f"本轮看视频后未出现待领取档位（本次已领取 {total} 个档位）")
        next_remaining = _watch_remaining(row)
        if viewing:
            if next_remaining is not None and (remaining is None or next_remaining < remaining):
                checkpoints_without_progress = 0
            else:
                checkpoints_without_progress += 1
                if checkpoints_without_progress >= 2:
                    message = "连续两次回福利页后，未确认新增视频进度或待领取档位"
                    raise UnconfirmedAd(f"{message}（本次已领取 {total} 个档位）")
        if next_remaining is not None:
            report("watch.board.progress", f"福利页显示距下一档还需观看 {next_remaining} 个视频",
                   remaining_videos=next_remaining)
        remaining = next_remaining
        session_obj.tap_line(row.button, screen)
        try:
            page, screen = _wait_watch_page(session_obj, session_obj.capture_in_app(),
                                            accept=lambda state, _screen: state != "board",
                                            failure="点击去完成后未确认进入视频页或出现奖励")
        except UnknownWatchPage:
            page, screen = _back_to_watch_page(session_obj, "返回后仍未确认视频或任务页")
            if page == "board":
                entry_returns += 1
                if entry_returns >= 2:
                    raise UnconfirmedAd("点击去完成后未确认进入视频页或出现奖励，保留当前页面")
                report("watch.entry.back", "已返回任务页，继续核对看视频")
                viewing = False
                continue
        else:
            entry_returns = 0
        viewing = page != "board"


def _flip_board_count(screen: Screen) -> int | None:
    title = next((line for line in screen.lines
                  if line.x < 0.55 and line.text.startswith("翻卡赢")), None)
    if title is None:
        return None
    texts = [line.text for line in screen.lines if title.y <= line.y <= title.y + 0.07]
    for text in texts:
        match = FLIP_HINT_RE.search(text)
        if match:
            return FLIP_RANKS.index(match[1])
        if re.search(r"已翻完|已翻开\s*4\s*张|已全部翻开", text):
            return len(FLIP_RANKS)
    return None


def _flip_busy_message(lines: Sequence[Line]) -> bool:
    return any(.22 <= line.x <= .78 and .60 <= line.y <= .90
               and FLIP_BUSY_RE.search(re.sub(r"\s+", "", line.text)) for line in lines)


def _flip_ad_open(screen: Screen) -> bool:
    return _ad_header(screen) and not _ad_returned_to_board(screen)


def _same_flip_entry(screen: Screen, rank: int) -> bool:
    return (_task_list_open(screen) and _flip_board_count(screen) == rank
            and _fortune_row(screen, "flip-card").button is not None)


def _flip_panel(session_obj: Session, *, entry_rank: int | None = None, busy: bool = False) -> Screen:
    same_board = 0
    for attempt in range(4):
        screen = session_obj.capture_in_app()
        if _ad_session_screen(screen):
            if entry_rank is not None and _flip_ad_open(screen):
                return screen
            raise UnconfirmedAd("仍显示广告或续看弹窗，暂未回到翻卡任务，保留当前页面")
        if _reward_task(screen) == "flip-card" or _cumulative_reward(screen):
            return screen
        busy = busy or _flip_busy_message(screen.lines)
        if entry_rank is not None and _same_flip_entry(screen, entry_rank):
            same_board += 1
        else:
            same_board = 0
        if attempt < 3:
            time.sleep(0.6)
    if same_board >= 2:
        if busy:
            raise FlipEntryNotOpened("汽水音乐提示「系统繁忙，请稍后重试」，卡片进度未变化")
        raise FlipEntryNotOpened("点击后仍在福利页，未打开翻卡面板，卡片进度未变化", screen)
    return screen


def _inline_flip_card(board: Screen, rank: int) -> Line | None:
    """Only return the card named by the task row and marked by its orange badge."""
    anchor = _entry_anchor(board, "flip-card")
    if anchor is None or not (0 <= rank < len(FLIP_RANKS)) or not board.png or board.width >= board.height:
        return None
    width, height = board.width, board.height
    x = (.82, .61, .39, .18)[rank]
    top, bottom = anchor.y + .10, anchor.y + .18
    if bottom > .88 or rank == 0 and bottom > .70:
        # 卡片在底部导航或悬浮宝箱范围内时，只能使用任务行入口。
        return None
    label = f"{FLIP_RANKS[rank]}位卡"
    cards = ocr.find_all(board, f"^{label}$", (x - .09, x + .09), (top, bottom))
    if not cards:
        crop = (round((x - .09) * width), round(top * height),
                round((x + .09) * width), round(bottom * height))
        cards = [line for line in ocr.read_crop(board, crop) if line.text.strip() == label]
    if len(cards) != 1 or _chest_covers(cards[0], _chest_badge(board)):
        return None
    from io import BytesIO

    from PIL import Image

    bx = cards[0].x
    badge = (round((bx - .055) * width), round((anchor.y + .050) * height),
             round((bx + .055) * width), round((anchor.y + .083) * height))
    try:
        with Image.open(BytesIO(board.png)) as image:
            pixels = image.crop(badge).convert("RGB").get_flattened_data()
    except (OSError, ValueError):
        return None
    colored = sum(r >= 228 and 140 <= g <= 225 and b <= 153 and r - b >= 54 for r, g, b in pixels)
    return cards[0] if pixels and colored >= .22 * len(pixels) else None


def _open_flip_panel(session_obj: Session, board: Screen, button: Line) -> Screen:
    rank = _flip_board_count(board)

    def tap_and_wait(view: Screen, line: Line) -> Screen:
        early_png = b""

        def capture_toast() -> None:
            nonlocal early_png
            time.sleep(.25)
            try:
                early_png = session_obj.adb.screencap()
            except (AdbError, subprocess.TimeoutExpired):
                pass

        try:
            session_obj.tap_line(line, view, after_input=capture_toast)
        except InputUnconfirmed:
            report("flip.input.unconfirmed", "翻卡入口点击未确认送达，重新核对当前页面", level="warn")
            return _flip_panel(session_obj, entry_rank=rank)
        busy = False
        if early_png:
            frame = Screen(early_png, view.width, view.height, [])
            bounds = (round(.20 * view.width), round(.60 * view.height),
                      round(.80 * view.width), round(.90 * view.height))
            busy = _flip_busy_message(ocr.read_crop(frame, bounds))
        return _flip_panel(session_obj, entry_rank=rank, busy=busy)

    try:
        return tap_and_wait(board, button)
    except FlipEntryNotOpened as error:
        if rank is None or error.board is None:
            raise
        card = _inline_flip_card(error.board, rank)
        if card is None:
            raise
        report("flip.entry.card", f"任务行入口未打开，已复核高亮「{card.text}」，尝试点卡片")
        return tap_and_wait(error.board, card)


def _flip_offer(screen: Screen) -> Line | None:
    if _reward_task(screen) != "flip-card":
        return None
    hits = _reward_controls(screen, FLIP_AD_RE)
    if hits:
        return hits[0] if len(hits) == 1 else None
    bounds = (round(0.26 * screen.width), round(0.45 * screen.height),
              round(0.74 * screen.width), round(0.70 * screen.height))
    hits = [line for line in ocr.read_crop(screen, bounds) if FLIP_AD_RE.fullmatch(line.text.strip())]
    return hits[0] if len(hits) == 1 else None


def _task_flip(session_obj: Session, *, entry: TaskEntry | None = None) -> str:
    screen = entry[0] if entry is not None else session_obj.capture_in_app()
    board_count = None
    if entry is not None or _reward_task(screen) != "flip-card":
        target = entry
        if target is None:
            if not _ensure_fortune(session_obj):
                raise UnconfirmedAd("未确认翻卡任务的福利页面，保留当前画面")
            target = _locate_entry(session_obj, "flip-card")
        if target is None:
            raise UnconfirmedAd("未找到翻卡入口")
        board, button = target
        board_count = _flip_board_count(board)
        screen = _open_flip_panel(session_obj, board, button)
    offer = _flip_offer(screen)
    if offer is not None:
        opened = FLIP_RANKS.index(FLIP_AD_RE.fullmatch(offer.text.strip())[1])
        if board_count is not None and opened < board_count:
            raise UnconfirmedAd("翻卡面板与任务卡片进度不一致，保留当前页面")
    elif board_count is not None and _flip_ad_open(screen):
        opened = board_count
    elif board_count == len(FLIP_RANKS) and _reward_task(screen) == "flip-card":
        opened = board_count
    else:
        raise UnconfirmedAd("打开翻卡面板后未确认下一张卡，保留当前页面")
    report("flip.scan", f"翻卡面板确认已翻 {opened} 张，剩余 {len(FLIP_RANKS) - opened} 张",
           opened=opened, remaining=len(FLIP_RANKS) - opened)
    started_with = opened
    ads = 0
    seen_ranks: set[int] = set()
    while opened < len(FLIP_RANKS):
        if _reward_task(screen) != "flip-card" and not _flip_ad_open(screen):
            count = _flip_board_count(screen)
            if count == len(FLIP_RANKS) and seen_ranks:
                opened = count
                break
            if count is not None and count < opened:
                raise UnconfirmedAd(f"翻卡广告后未确认进度，已观察 {ads} 个广告")
            target = _locate_entry(session_obj, "flip-card")
            if target is None:
                raise UnconfirmedAd("返回福利页后未找到翻卡入口")
            screen = _open_flip_panel(session_obj, *target)

        direct_ad = _flip_ad_open(screen)
        if direct_ad:
            rank = opened
        else:
            offer = _flip_offer(screen)
            if offer is None:
                raise UnconfirmedAd(f"未定位剩余卡片的广告按钮，已观察 {ads} 个广告")
            rank = FLIP_RANKS.index(FLIP_AD_RE.fullmatch(offer.text.strip())[1])
        if rank < opened or rank in seen_ranks:
            raise UnconfirmedAd(f"广告结束后仍提示翻{FLIP_RANKS[rank]}位卡")
        opened = rank
        report("flip.progress", f"已翻 {opened} 张，剩余 {len(FLIP_RANKS) - opened} 张",
               opened=opened, remaining=len(FLIP_RANKS) - opened, ads=ads)
        if direct_ad:
            report("flip.ad.direct", f"{FLIP_RANKS[rank]}位卡已打开广告，开始确认倒计时和结算")
            _watch_ad(session_obj, return_to_reward=True, initial=screen)
        else:
            try:
                session_obj.tap_line(offer, screen)
            except InputUnconfirmed:
                report("flip.input.unconfirmed", "翻卡点击未确认送达，重新核对当前页面", level="warn")
                screen = session_obj.capture_in_app()
                continue
            try:
                _watch_ad(session_obj, return_to_reward=True)
            except AdNotStarted as error:
                # 仅在两帧都确认原位卡仍可翻时延期，不能把广告未启动算作已翻。
                if not _same_flip_entry(error.board, rank):
                    raise
                time.sleep(0.6)
                if not _same_flip_entry(session_obj.capture_in_app(), rank):
                    raise
                raise FlipEntryNotOpened(
                    f"{FLIP_RANKS[rank]}位卡广告未启动，已回到福利页，仍为 {rank}/4 张"
                ) from error
        ads += 1
        seen_ranks.add(rank)
        screen = _flip_panel(session_obj)
        if _cumulative_reward(screen):
            screen = _settle_modals(session_obj, initial=screen)
        if rank == len(FLIP_RANKS) - 1:
            if _flip_offer(screen) is not None:
                raise UnconfirmedAd("千位卡广告结束后仍显示翻卡入口")
            if _flip_board_count(screen) != len(FLIP_RANKS) and _reward_task(screen) != "flip-card":
                raise UnconfirmedAd("千位卡未出现结算弹窗")
        elif _task_list_open(screen):
            count = _flip_board_count(screen)
            if count is None or count <= rank:
                raise UnconfirmedAd(f"{FLIP_RANKS[rank]}位卡广告结束后未确认卡片进度")
        opened = rank + 1

    # 全部翻开后才处理最终还能观看的奖励广告或领取按钮。
    bonuses: set[str] = set()
    while _reward_task(screen) == "flip-card":
        offers = _reward_controls(screen, REWARD_AD_RE)
        if len(offers) > 1:
            raise UnconfirmedAd("最终翻卡广告按钮不唯一")
        claims = _reward_controls(screen, CLAIM_RE)
        if offers:
            offer = offers[0]
            amount = _ad_button_coins(offer)
            if amount is None or amount >= MIN_AD_OFFER_COINS:
                if offer.text in bonuses:
                    raise UnconfirmedAd("最终翻卡广告播放后仍未结算")
                try:
                    session_obj.tap_line(offer, screen)
                except InputUnconfirmed:
                    report("flip.input.unconfirmed", "翻卡点击未确认送达，重新核对当前页面", level="warn")
                    screen = session_obj.capture_in_app()
                    continue
                bonuses.add(offer.text)
                _watch_ad(session_obj, return_to_reward=True)
                ads += 1
                screen = _flip_panel(session_obj)
                if _cumulative_reward(screen):
                    screen = _settle_modals(session_obj, initial=screen)
                continue
            claims = _claims_below(offer, claims)
        if len(claims) != 1:
            raise UnconfirmedAd("四张卡已翻开，最终领奖控件未确认")
        try:
            session_obj.tap_line(claims[0], screen)
        except InputUnconfirmed:
            report("flip.input.unconfirmed", "翻卡点击未确认送达，重新核对当前页面", level="warn")
            screen = session_obj.capture_in_app()
            continue
        screen = session_obj.capture_in_app()
        if _reward_task(screen) == "flip-card":
            raise UnconfirmedAd("四张卡已翻开，领奖结果未确认")
    report("flip.result", f"确认翻开 {opened}/4 张，本次观看 {ads} 个广告", opened=opened,
           opened_before=started_with, ads=ads)
    return f"已翻开 {opened}/4 张，本次观看 {ads} 个广告"


def _task_chest(session_obj: Session, *, entry: TaskEntry | None = None) -> str:
    if entry is not None:
        page, button = entry
        session_obj.tap_line(button, page)
    else:
        if not _ensure_fortune(session_obj):
            raise UnresolvedScreen("未确认福利中心")
        if not _find_entry(session_obj, "chest"):
            return "未找到宝箱入口"
    time.sleep(1.5)
    _settle_modals(session_obj)
    _ensure_fortune(session_obj)
    return "宝箱已开启"


AUTO_TASKS = {
    "check-in": _task_check_in,
    "listen": _task_listen,
    "ad": _task_ad,
    "video": _task_video,
    "watch": _task_watch,
    "flip-card": _task_flip,
    "chest": _task_chest,
    "shop": _task_shop,
}


def _prepare_screen(session_obj: Session, task: str) -> None:
    screen_power.prepare_task(lambda cmd: session_obj.adb.run("shell", cmd, timeout=10),
                              lambda msg: report("device.screen", msg, task=task))


def auto_run(session_obj: Session, key: str, *, new_round: bool = False,
             prepared: tuple[Screen, TaskEntry] | None = None, one_tier: bool = False,
             resume_full_flip: bool = False) -> int:
    """自动执行单个任务；all 时按顺序执行本轮所有未排除任务。"""
    keys = [item for item in AUTO_ORDER if item not in EXCLUDED_TASKS] if key == "all" else [key]
    if new_round:
        data = load_round()
        if data and data.get("active"):
            report("auto.error", "上一轮还有未结算任务，先 end 或 abort", level="error")
            return 1
        _round_start(session_obj)

    failures = 0
    retry_later = False
    not_ready = False
    try:
        for index, item in enumerate(keys):
            name = TASKS[item].name
            set_task(name)
            if index:
                try:
                    _prepare_screen(session_obj, item)
                except (AdbError, OSError, subprocess.TimeoutExpired) as error:
                    report("device.screen.error", str(error), task=item, level="warn")
                    return 1
            earning = None
            status, note = "interrupted", ""
            stop_round = False
            ledger_started = False
            connection_lost = False
            try:
                if prepared is not None:
                    top = prepared[0]
                else:
                    current = session_obj.capture_in_app()
                    # 先将未结算的弹窗交给对应任务，避免返回福利页时误关。
                    if item == "listen" and _listen_resume_screen(current):
                        top = current
                    elif item == "watch" and (_reward_task(current) == "watch"
                                               or _watch_reward_screen(current)
                                               or (_soda_live_player(session_obj) and _ad_live_icon(current) is not None)):
                        top = current
                    elif item == "shop" and _shop_resume_screen(current):
                        top = current
                    elif item == "check-in" and _check_in_card(current):
                        top = current
                    elif item == "flip-card" and _flip_resume_screen(current):
                        top = current
                    else:
                        top = _start_fortune_task(session_obj)
                before = coins_on(top, retry_numbers=True)
                earning = earnings.start("soda", name, before, task_key=item, serial=session_obj.adb.serial)
                if new_round:
                    ledger_started = _round_begin(session_obj, name, "自动执行", coins=before) == 0
                if item == "listen":
                    note = AUTO_TASKS[item](session_obj, one_tier=one_tier)
                elif item == "watch":
                    initial = prepared[1][0] if prepared is not None else top
                    note = AUTO_TASKS[item](session_obj, initial=initial, one_tier=one_tier)
                elif item == "check-in":
                    initial = prepared[1][0] if prepared is not None else top
                    note = AUTO_TASKS[item](session_obj, initial=initial)
                elif item == "flip-card" and prepared is None and _flip_resume_screen(top):
                    note = AUTO_TASKS[item](session_obj)
                elif prepared is not None:
                    try:
                        note = AUTO_TASKS[item](session_obj, entry=prepared[1])
                    except ShopOpened as opened:
                        report("full.ad.shop", str(opened), task=item)
                        earning.finish(None, "skipped")
                        item = "shop"
                        name = TASKS[item].name
                        set_task(name)
                        earning = earnings.start("soda", name, before, task_key=item, serial=session_obj.adb.serial)
                        note = _browse_shop(session_obj, opened.screen, _shop_frame(opened.screen))
                else:
                    note = AUTO_TASKS[item](session_obj)
                status = "complete"
            except (ShopDailyDone, CheckInUnavailable, TierNotReady) as done:
                status, note = "skipped", str(done)
                not_ready = isinstance(done, TierNotReady)
            except InputUnconfirmed as error:
                status, note = "unconfirmed", str(error)
                retry_later = item == "flip-card" and prepared is not None
                if not retry_later:
                    failures += 1
                    stop_round = True
                report("input.unconfirmed", note, task=item, level="warn")
            except FlipEntryNotOpened as error:
                status, note = "unconfirmed", str(error)
                retry_later = prepared is not None or resume_full_flip
                failures += 1
                stop_round = True
                report("flip.entry.unavailable", note, task=item, level="warn")
            except FullAutoConnectionLost:
                connection_lost = True
                status = "unconfirmed"
                raise
            except (ForegroundError, AdbError, UnresolvedScreen, subprocess.TimeoutExpired) as error:
                stop_round = isinstance(error, UnconfirmedAd) or item in {"ad", "video"}
                status = "unconfirmed" if stop_round else "skipped"
                note = str(error)
                failures += 1
                report("auto.error", f"「{name}」执行中断：{error}", level="warn", task=item)
                if not stop_round:
                    try:
                        _ensure_fortune(session_obj, max_backs=4)
                    except FullAutoConnectionLost:
                        connection_lost = True
                        status = "unconfirmed"
                        raise
                    except (ForegroundError, AdbError, UnresolvedScreen, subprocess.TimeoutExpired):
                        pass
            finally:
                if earning is None:
                    earning = earnings.start("soda", name, None, task_key=item, serial=session_obj.adb.serial)
                after = None
                try:
                    if not connection_lost:
                        after = session_obj.coins()
                except FullAutoConnectionLost:
                    status = "unconfirmed"
                    raise
                finally:
                    earning.finish(after, status)
                if ledger_started:
                    _round_end(session_obj, status, note, coins=after)
                if note:
                    report("auto.end", note, task=item, status=status)
            if stop_round:
                break

        if new_round:
            _round_finish(session_obj)
    finally:
        set_task("")

    if retry_later:
        return AUTO_RETRY_LATER
    if not_ready:
        return AUTO_NOT_READY
    return 1 if failures else 0


def _pending_full_auto_reward(screen: Screen) -> bool:
    """任务交接时，普通广告不能当作尚未完成的翻卡。"""
    return (_reward_task(screen) is None
            and (_ad_session_screen(screen) or _cumulative_reward(screen)))


def _settle_between_tasks(session_obj: Session, screen: Screen) -> Screen:
    report("full.ad.resume", "任务间发现待结算广告或奖励，先处理当前页面")
    try:
        return _settle_modals(session_obj, initial=screen)
    except UnconfirmedAd:
        # 插入的广告有时自行关闭，未经过关闭按钮。此处只核实能否继续巡检，
        # 不把返回福利页当成上一个任务或下一个任务的到账凭据。
        if not _task_list_open(session_obj.capture_in_app()):
            raise
        time.sleep(0.6)
        board = session_obj.capture_in_app()
        if not _task_list_open(board):
            raise
        report("full.ad.return", "已连续两次确认回到福利页，插入广告收益未确认")
        return board


def _start_full_auto_task(session_obj: Session) -> Screen:
    try:
        return _start_fortune_task(session_obj)
    except UnconfirmedAd:
        # 等待间隔结束后，广告可能刚好在两次截图之间打开。只重试准备步骤一次。
        current = session_obj.capture_in_app()
        if _pending_full_auto_reward(current):
            board = _settle_between_tasks(session_obj, current)
            if not _task_list_open(board):
                time.sleep(0.6)
                if not _task_list_open(session_obj.capture_in_app()):
                    raise UnconfirmedAd("任务间广告处理后未确认福利页，保留当前画面")
            progress.wait(progress.APP_SODA, FULL_AUTO_LABEL, "等待下一项任务", FULL_AUTO_TASK_GAP)
            _prepare_screen(session_obj, FULL_AUTO_LABEL)
        elif not _task_list_open(current):
            raise
    return _start_fortune_task(session_obj)


def run_full_auto(session_obj: Session) -> int:
    """反复按指定顺序巡检，每次任务结算后至少间隔 30 秒。"""
    completion_tasks = set(FULL_AUTO_COMPLETION_TASKS)
    run_tasks = set(FULL_AUTO_ORDER)
    runnable_required = run_tasks & completion_tasks
    check_order = (*FULL_AUTO_ORDER, *(key for key in FULL_AUTO_COMPLETION_TASKS if key not in run_tasks))
    day = datetime.now().date()
    daily_done: set[str] = set()
    check_at: dict[str, float] = {}
    next_start_at = time.monotonic()
    last_states: dict[str, TaskAvailability] = {}
    flip_entry_failures = 0

    def completed_today() -> bool:
        if not completion_tasks <= daily_done or datetime.now().date() != day or flip_entry_failures == 1:
            return False
        message = "今日开宝箱、逛街、听歌、看视频和看广告均已完成"
        if flip_entry_failures > 1:
            message += "，翻卡入口复查仍未响应"
        report("full.complete", f"{message}，已停止全自动", task=FULL_AUTO_LABEL)
        return True

    set_task(FULL_AUTO_LABEL)
    report("full.start", "按签到、开宝箱、逛街、听歌、翻卡、看视频、看广告的顺序巡检。"
           "听歌和看视频每次只完成一个档位，签到每天只运行一次")
    try:
        while True:
            if (today := datetime.now().date()) != day:
                day = today
                daily_done.clear()
                check_at.clear()
                last_states.clear()
                flip_entry_failures = 0
                report("full.day", "已进入新的一天，重新核对各任务状态")
            if session_obj.shop_done_on == day:
                daily_done.add("shop")
            set_task(FULL_AUTO_LABEL)
            opening = session_obj.capture_in_app()
            if _pending_full_auto_reward(opening):
                opening = _settle_between_tasks(session_obj, opening)
                next_start_at = time.monotonic() + FULL_AUTO_TASK_GAP
            if _reward_task(opening) == "watch":
                report("full.watch.resume", "已确认看视频档位弹窗，先结算当前奖励")
                if auto_run(session_obj, "watch", one_tier=True):
                    report("full.error", "看视频奖励未确认，停止全自动", task=FULL_AUTO_LABEL, level="warn")
                    return 1
                next_start_at = time.monotonic() + FULL_AUTO_TASK_GAP
                check_at["watch"] = next_start_at
                set_task(FULL_AUTO_LABEL)
            if _shop_resume_screen(opening) and "shop" not in daily_done:
                report("full.shop.resume", "已确认逛街倒计时标签，继续上次未结算的逛街任务")
                if auto_run(session_obj, "shop"):
                    report("full.error", "逛街奖励未确认，停止全自动", task=FULL_AUTO_LABEL, level="warn")
                    return 1
                next_start_at = time.monotonic() + FULL_AUTO_TASK_GAP
                check_at["shop"] = next_start_at
                set_task(FULL_AUTO_LABEL)
            if (_reward_task(opening) == "flip-card" and "flip-card" not in daily_done
                    and time.monotonic() >= check_at.get("flip-card", 0)):
                report("full.flip.resume", "翻卡弹窗仍在，先完成当前翻卡")
                outcome = auto_run(session_obj, "flip-card", resume_full_flip=True)
                now = time.monotonic()
                next_start_at = now + FULL_AUTO_TASK_GAP
                if outcome == AUTO_RETRY_LATER:
                    flip_entry_failures += 1
                    check_at["flip-card"] = now + FULL_AUTO_FLIP_RETRY
                    report("full.task.defer", f"翻卡暂未推进，{FULL_AUTO_FLIP_RETRY} 秒后复查，继续巡检其他任务",
                           task="flip-card", level="warn")
                elif outcome:
                    report("full.error", "「翻卡」未确认完成，停止全自动", level="warn")
                    return 1
                else:
                    daily_done.add("flip-card")
                    flip_entry_failures = 0
            for key in check_order:
                if (key in daily_done or (key not in run_tasks and not runnable_required <= daily_done)
                        or time.monotonic() < check_at.get(key, 0)):
                    continue
                set_task(FULL_AUTO_LABEL)
                if (remaining := next_start_at - time.monotonic()) > 0:
                    progress.wait(progress.APP_SODA, FULL_AUTO_LABEL, "等待下一项任务", remaining)
                if datetime.now().date() != day:
                    break
                _prepare_screen(session_obj, FULL_AUTO_LABEL)
                top = _start_full_auto_task(session_obj)
                if datetime.now().date() != day:
                    break
                if session_obj.shop_done_on == day:
                    daily_done.add("shop")
                if key in daily_done:
                    continue
                state, entry = _scan_full_auto_task(session_obj, key, top)
                if key == "flip-card" and entry is None:
                    flip_entry_failures = 0
                previous = last_states.get(key)
                last_states[key] = state
                name = TASKS[key].name
                if state.shop_count is not None and (previous is None or previous.shop_count != state.shop_count):
                    report("full.shop.progress", f"逛街进度 {state.shop_count}/{SHOP_DAILY_LIMIT} 次",
                           task=key, completed=state.shop_count, limit=SHOP_DAILY_LIMIT)
                if state.daily_done:
                    daily_done.add(key)
                    report("full.daily.done", f"「{name}」显示「{state.done_text}」，今日停止检查", task=key)
                    continue
                if entry is not None and key in run_tasks:
                    report("full.task.start", f"已确认「{entry[1].text}」，开始「{name}」", task=key)
                    outcome = auto_run(session_obj, key, prepared=(top, entry),
                                       one_tier=key in {"listen", "watch"})
                    now = time.monotonic()
                    if outcome == AUTO_NOT_READY:
                        set_task(FULL_AUTO_LABEL)
                        check_at[key] = now + FULL_AUTO_RECHECK
                        report("full.tier.wait", f"「{name}」这一轮没有可领档位，先切换下一项", task=key)
                        continue
                    next_start_at = now + FULL_AUTO_TASK_GAP
                    if key == "flip-card" and outcome == AUTO_RETRY_LATER:
                        set_task(FULL_AUTO_LABEL)
                        flip_entry_failures += 1
                        if completed_today():
                            return 0
                        check_at[key] = now + FULL_AUTO_FLIP_RETRY
                        report("full.task.defer", f"翻卡暂未推进，{FULL_AUTO_FLIP_RETRY} 秒后复查，继续巡检其他任务",
                               task=key, level="warn")
                        continue
                    if outcome:
                        set_task(FULL_AUTO_LABEL)
                        report("full.error", f"「{name}」未确认完成，停止全自动", level="warn")
                        return 1
                    if key == "flip-card":
                        flip_entry_failures = 0
                    if key in {"flip-card", "check-in"}:
                        daily_done.add(key)
                    check_at[key] = next_start_at
                    continue
                delay = max(FULL_AUTO_RECHECK, state.cooldown or 0)
                check_at[key] = time.monotonic() + delay
                if state.cooldown is not None:
                    report("full.cooldown", f"「{name}」冷却剩余 {state.cooldown} 秒，{delay} 秒后复查",
                           task=key, cooldown=state.cooldown)
                elif key not in run_tasks:
                    if previous is None:
                        report("full.not_done", f"「{name}」尚未确认今日完成，稍后复查", task=key)
                elif previous is None or previous.button is not None or previous.cooldown is not None:
                    report("full.not_ready", f"「{name}」暂未确认可用入口，稍后复查", task=key)
            if datetime.now().date() != day:
                continue
            now = time.monotonic()
            if session_obj.shop_done_on == day:
                daily_done.add("shop")
            if completed_today():
                return 0
            pending = (key for key in check_order if key not in daily_done
                       and (key in run_tasks or runnable_required <= daily_done))
            next_check = min((check_at.get(key, now) for key in pending),
                             default=now + 60)
            idle = max(next_start_at, next_check) - now
            if idle > 0:
                progress.wait(progress.APP_SODA, FULL_AUTO_LABEL, "等待下一次福利页 OCR 巡检", min(idle, 60))
                _prepare_screen(session_obj, FULL_AUTO_LABEL)
    except (FullAutoConnectionLost, ForegroundError, AdbError, UnresolvedScreen, subprocess.TimeoutExpired) as error:
        report("full.error", f"全自动停止：{error}", task=FULL_AUTO_LABEL, level="warn")
        return 1
    except KeyboardInterrupt:
        report("full.stop", "全自动已停止")
        return 0
    finally:
        set_task("")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="汽水音乐福利任务工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("inspect")
    sub.add_parser("balance")
    p_tasks = sub.add_parser("tasks", help="列出任务分类")
    p_tasks.add_argument("--group", choices=TASK_FILTERS, default="all",
                         help="wait 筛选有冷却、累计时长或开放时间的任务")
    p_status = sub.add_parser("status", help="只读识别一个任务的当前状态")
    p_status.add_argument("task", choices=TASKS)
    p_status.add_argument("--ai", choices=AI_MODES, help="off 只用 OCR；auto 看不清时用 AI；on 强制调用")
    p_auto = sub.add_parser("auto", help="自动执行单个任务、旧版一轮任务，或用 full 按七项任务持续巡检")
    p_auto.add_argument("task", choices=[*AUTO_ORDER, "all", "full"])
    p_auto.add_argument("--max-ads", type=int, help="兼容旧命令，续看统一按 100 金币判断")
    p_auto.add_argument("--round", action="store_true", help="开新一轮并逐项写账本")
    p_audit = sub.add_parser("audit", help="按任务手动执行命令，并记录一轮金币明细")
    p_audit.add_argument("--resume", type=Path, help="从未完成的走查日志继续")
    p_audit.add_argument("--group", choices=TASK_FILTERS, default="all", help="本轮可登记的任务类别")
    p_audit.add_argument("--ai", choices=AI_MODES, default="auto", help="只读 status 的 AI 模式，执行异常统一使用本地 AI")
    p_tap = sub.add_parser("tap")
    p_tap.add_argument("pattern")
    p_tap.add_argument("--x", nargs=2, type=float)
    p_tap.add_argument("--y", nargs=2, type=float)
    p_tap.add_argument("--near", help="同一任务行标题的 OCR 正则")
    p_tap.add_argument("--expect", type=re.compile, help="点击后应新出现的 OCR 文案（正则）")
    p_x = sub.add_parser("tapx")
    p_x.add_argument("x", type=float)
    p_x.add_argument("y", type=float)
    p_x.add_argument("--force", action="store_true", help="跳过画面稳定校验，仍须定位唯一控件")
    p_scroll = sub.add_parser("scroll")
    p_scroll.add_argument("direction", choices=["up", "down"], nargs="?", default="down")
    p_scroll.add_argument("--times", type=int, default=1)
    p_scroll.add_argument("--until", type=re.compile, help="滚动到指定 OCR 文案进入屏幕中部")
    p_wait = sub.add_parser("wait")
    p_wait.add_argument("pattern")
    p_wait.add_argument("--timeout", type=float, default=10.0)
    p_key = sub.add_parser("key")
    p_key.add_argument("name")
    p_vol = sub.add_parser("volume")
    p_vol.add_argument("low", type=float, nargs="?")
    p_vol.add_argument("high", type=float, nargs="?")
    p_shot = sub.add_parser("shot")
    p_shot.add_argument("path")
    p_back = sub.add_parser("back", help="任务完成后延迟退出：返回控件 → 本地 AI → 返回键")
    p_back.add_argument("--stage", default="任务页", help="日志里显示的阶段名")
    p_round = sub.add_parser("round", help="手工走查轮次：start / finish / show")
    p_round.add_argument("action", choices=["start", "finish", "show"])
    p_begin = sub.add_parser("begin", help="开始记录一项任务（自动读当前金币）")
    p_begin.add_argument("task")
    p_begin.add_argument("--note", default="")
    p_end = sub.add_parser("end", help="结算当前任务并记录金币变化")
    p_end.add_argument("--status", choices=["complete", "skipped"], default="complete")
    p_end.add_argument("--note", default="")
    p_note = sub.add_parser("note", help="给当前任务追加一条观察")
    p_note.add_argument("text")
    sub.add_parser("abort", help="丢弃当前未结算任务")
    sub.add_parser("ledger", help="打印本轮金币账本")
    sub.add_parser("new-session")

    return parser


def _run_cli(argv: Sequence[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "tasks":
        return list_tasks(args.group)
    if args.cmd == "new-session":
        session.reset()
        print("新会话已建立")
        return 0

    session_obj = Session(recover_adb=args.cmd == "auto")
    if args.cmd == "audit":
        return audit(session_obj, parser, args.resume, group=args.group, ai_mode=args.ai)
    return run_command(session_obj, args)


def run_command(session_obj: Session, args: argparse.Namespace) -> int:
    """执行一条命令；独立调用时补上 step.start / step.end 明细。"""
    if session_obj.audit:
        return _dispatch(session_obj, args)
    started = time.monotonic()
    run_log.event("step.start", cmd=args.cmd, capture_id=session_obj.capture_id)
    try:
        code = _dispatch(session_obj, args)
    except BaseException as error:
        run_log.error("step.error", error, cmd=args.cmd)
        raise
    run_log.event("step.end", cmd=args.cmd, exit_code=code,
                  duration_s=round(time.monotonic() - started, 2),
                  capture_id=session_obj.capture_id)
    return code


def _dispatch(session_obj: Session, args: argparse.Namespace) -> int:
    if args.cmd == "auto":
        task = FULL_AUTO_LABEL if args.task == "full" else args.task
        try:
            if isinstance(session_obj.adb, FullAutoAdb):
                session_obj.adb.pin_device()
            _prepare_screen(session_obj, task)
            package = session_obj.rules.get("app.soda_music.package", "com.luna.music")
            if session_obj.adb.foreground().partition("/")[0] != package:
                report("app.open", "正在打开汽水音乐")
                session_obj.adb.open_app(package)
        except FullAutoConnectionLost as error:
            report("adb.recovery.failed", str(error), task=task, level="warn")
            return 1
        except (AdbError, OSError, subprocess.TimeoutExpired) as error:
            report("app.open.error", f"无法打开汽水音乐：{error}", level="warn")
            return 1
        if args.task == "full":
            if args.round:
                report("full.error", "全自动使用独立收益记录，请去掉 --round", level="warn")
                return 2
            return run_full_auto(session_obj)
        try:
            return auto_run(session_obj, args.task, new_round=args.round)
        except FullAutoConnectionLost as error:
            report("adb.recovery.failed", str(error), task=task, level="warn")
            return 1
    if args.cmd == "status":
        return inspect_task(session_obj, args.task, args.ai or "auto",
                            active_task=run_log.current().context.get("task_id") == args.task)
    if args.cmd == "inspect":
        screen = session_obj.capture()
        for line in screen.lines:
            print(f"{line.text}  @({line.x:.2f},{line.y:.2f})")
        return 0
    if args.cmd == "balance":
        screen = session_obj.capture_in_app()
        coins = coins_on(screen, retry_numbers=True)
        if coins is None:
            fresh = session_obj.recover("福利中心余额无法识别", screen, allow_dismiss=False)
            coins = coins_on(fresh, retry_numbers=True) if fresh is not None else None
        report("balance", f"金币余额 {coins if coins is not None else '未确认'}",
               coins=coins, capture_id=session_obj.capture_id)
        return 0 if coins is not None else 1
    if args.cmd == "tap":
        screen = session_obj.capture_in_app()
        x_range = tuple(args.x) if args.x else None
        y_range = tuple(args.y) if args.y else None
        for attempt in range(2):
            hits = task_targets(screen, args.pattern, x_range, y_range, args.near)
            if len(hits) > 1:
                print(f"找到多个匹配项，请用 --near、--x 或 --y 缩小范围：{args.pattern}")
                return 1
            stable = (session_obj.stable_target(screen, args.pattern, x_range, y_range, near=args.near)
                      if hits else None)
            if stable is not None and stable[0].text == hits[0].text:
                hit, screen = stable
                break
            reason = f"{'目标未稳定' if hits else '未找到'}：{args.pattern}"
            print(reason)
            if attempt == 0:
                fresh = session_obj.recover(reason)
                if fresh is not None:
                    screen = fresh
                    continue
            return 1
        if args.expect is not None:
            return 0 if session_obj.tap_verified(hit, screen, args.expect, x_range, y_range, near=args.near) else 1
        session_obj.tap_line(hit, screen)
        return 0
    if args.cmd == "tapx":
        return 0 if session_obj.tap_norm(args.x, args.y, force=args.force) else 1
    if args.cmd == "scroll":
        found = session_obj.scroll(args.direction == "down", args.times, target=args.until)
        if args.until is not None:
            if not found:
                fresh = session_obj.recover(f"滚动后未找到「{args.until.pattern}」")
                if fresh is not None:
                    matches = [line for line in fresh.lines if args.until.search(line.text)]
                    found = len(matches) == 1 and 0.23 <= matches[0].y <= 0.70
            print("目标已进入屏幕中部" if found else "未确认目标进入屏幕中部")
        return 0 if found else 1
    if args.cmd == "wait":
        hit = session_obj.wait_text(args.pattern, args.timeout)
        report("wait.result", f"{'找到' if hit else '超时'} {args.pattern}", pattern=args.pattern,
               matched_text=hit.text if hit else None, timeout=args.timeout,
               level="info" if hit else "warn")
        return 0 if hit else 1
    if args.cmd == "key":
        delay = session_obj.profile.pre_tap()
        run_log.event("key.wait", key=args.name, delay_seconds=delay)
        time.sleep(delay)
        session_obj.check_foreground()
        session_obj.adb.key(args.name)
        session_obj.save()
        return 0
    if args.cmd == "volume":
        session_obj.volume(args.low, args.high)
        return 0
    if args.cmd == "shot":
        Path(args.path).write_bytes(session_obj.capture().png)
        print("saved", args.path)
        return 0
    if args.cmd == "back":
        session_obj.exit_page(args.stage)
        return 0
    if args.cmd == "round":
        if args.action == "start":
            return _round_start(session_obj)
        if args.action == "finish":
            return _round_finish(session_obj)
        data = load_round()
        print(render_round(data) if data else "还没有开始走查")
        return 0 if data else 1
    if args.cmd == "ledger":
        data = load_round()
        print(render_round(data) if data else "还没有开始走查")
        return 0 if data else 1
    if args.cmd == "begin":
        return _round_begin(session_obj, args.task, args.note, coins=session_obj.coins())
    if args.cmd == "end":
        return _round_end(session_obj, args.status, args.note, coins=session_obj.coins())
    if args.cmd == "note":
        return _round_note(args.text)
    if args.cmd == "abort":
        return _round_abort()
    return 2


def audit(session_obj: Session, parser: argparse.ArgumentParser, resume: Path | None = None, *,
          group: str = "all", ai_mode: str = "auto") -> int:
    logger = run_log.current()
    if not logger.enabled or logger.path is None:
        report("audit.error", "逐项走查需要启用运行日志", level="error")
        return 1
    session_obj.audit = True
    current_coins = coins_on(session_obj.capture_in_app())
    if current_coins is None:
        fresh = session_obj.recover("开始走查时福利中心余额无法识别", allow_dismiss=False)
        current_coins = coins_on(fresh) if fresh is not None else None
    if current_coins is None:
        report("audit.error", "请先进入福利中心，确认「金币收益」和余额可见", level="warn")
        return 1
    start = current_coins
    tasks: list[dict] = []
    if resume is not None:
        events = [json.loads(line) for line in resume.read_text(encoding="utf-8").splitlines() if line]
        previous = next((item["data"] for item in reversed(events)
                         if item.get("app") == "soda" and item.get("event") == "audit.summary"), None)
        if previous is None or previous.get("finished"):
            report("audit.error", "续跑日志须包含一轮尚未结束的汽水音乐走查", level="warn")
            return 1
        start = previous["coins_start"]
        tasks = previous["tasks"]
        if any(item.get("status") == "interrupted" for item in tasks[:-1]):
            report("audit.resume.warning", "早先的中断任务保留原记录", level="warn")
        report("audit.resume", f"续接上一段记录，当前金币 {current_coins}", source=str(resume.resolve()),
               coins_at_resume=current_coins)
    active: dict | None = None
    ended = False
    end: Optional[int] = None

    def balance() -> Optional[int]:
        try:
            screen = session_obj.capture_in_app()
            coins = coins_on(screen)
            if coins is None:
                fresh = session_obj.recover("走查结算时余额无法识别", screen, allow_dismiss=False)
                coins = coins_on(fresh) if fresh is not None else None
            run_log.event("balance.sample", level="info" if coins is not None else "warn", coins=coins,
                          capture_id=session_obj.capture_id)
            return coins
        except (ForegroundError, AdbError, UnresolvedScreen, subprocess.TimeoutExpired) as error:
            run_log.error("balance.unavailable", error)
            return None

    def complete(reason: str, status: str) -> None:
        nonlocal active
        assert active is not None
        coins_after = balance()
        coins_before = active["coins_before"]
        delta = coins_after - coins_before if coins_before is not None and coins_after is not None else None
        result = {**active, "coins_after": coins_after, "coins_delta": delta, "status": status,
                  "reason": reason, "last_capture_id": session_obj.capture_id}
        result["duration_s"] = round(time.monotonic() - result.pop("started"), 3)
        if status == "complete":
            result["status"] = ("credited" if delta is not None and delta > 0 else
                                "unchanged" if delta == 0 else "unconfirmed")
        result["expected_coins"] = active.get("expected_coins")
        expected = result["expected_coins"]
        result["coins_shortfall"] = max(0, expected - delta) if expected is not None and delta is not None else None
        tasks.append(result)
        report("task.end", f"{result['task']} | 金币变化 {delta if delta is not None else '未确认'} | {reason}",
               level="info" if result["status"] in {"credited", "skipped"} and not result["coins_shortfall"]
               else "warn", **result)
        logger.context.clear()
        active = None

    allowed = {key for key, task in TASKS.items() if group_matches(task, group)}
    report("audit.start", f"走查开始，金币 {start}。日志 {logger.path}", coins_start=start,
           group=group, ai_mode=ai_mode, configured_tasks=[key for key in TASKS if key in allowed])
    report("audit.help", "命令：begin 任务 ID、status 任务 ID、expect 金币数、note 观察、end 结果、skip 原因、reconcile 中断后结果、finish。")
    try:
        while True:
            try:
                words = shlex.split(input("soda> "))
            except EOFError:
                break
            except ValueError as error:
                report("audit.command.invalid", str(error), level="warn")
                continue
            if not words:
                continue
            if not logger.enabled:
                report("audit.error", "运行日志不可写，走查已停止", level="error")
                break
            command, *args = words
            detail = " ".join(args)
            if command == "finish" and not args:
                ended = True
                break
            if command == "begin" and detail and active is None:
                task_id = next((key for key, task in TASKS.items()
                                if detail in (key, task.name, *LEGACY_TASK_NAMES.get(key, ()))
                                or re.fullmatch(task.title, detail)), None)
                if group != "all" and task_id not in allowed:
                    report("audit.command.invalid", f"该任务不在当前分类 {group} 内，请用 tasks 查看任务 ID", level="warn")
                    continue
                coins = balance()
                label = TASKS[task_id].name if task_id is not None else detail
                active = {"task": label, "task_id": task_id, "attempt": len(tasks) + 1, "coins_before": coins,
                          "first_capture_id": session_obj.capture_id, "started": time.monotonic()}
                logger.context.update(task=label, task_id=task_id, attempt=active["attempt"])
                report("task.start", f"开始记录 {label}，金币 {coins if coins is not None else '未确认'}",
                       coins_before=coins, first_capture_id=session_obj.capture_id)
                continue
            if command == "note" and detail and active is not None:
                report("task.note", detail, capture_id=session_obj.capture_id)
                continue
            if command == "expect" and len(args) == 1 and re.fullmatch(r"[0-9]+", args[0]) and active is not None:
                active["expected_coins"] = int(args[0])
                report("task.expected", f"页面预期 {args[0]} 金币", expected_coins=int(args[0]),
                       capture_id=session_obj.capture_id)
                continue
            if command == "reconcile" and detail and active is None and tasks and tasks[-1]["status"] == "interrupted":
                recovered = tasks[-1]
                coins = balance()
                baseline = recovered["coins_before"]
                delta = coins - baseline if coins is not None and baseline is not None else None
                recovered.update(coins_after=coins, coins_delta=delta, reason=detail,
                                 reconciled_capture_id=session_obj.capture_id,
                                 status="unchanged" if delta == 0 else "unconfirmed")
                expected = recovered.get("expected_coins")
                recovered["coins_shortfall"] = max(0, expected - delta) if expected is not None and delta is not None else None
                report("task.reconcile", f"{recovered['task']} | 恢复后金币变化 {delta} | {detail}", **recovered)
                continue
            if command in {"end", "skip"} and detail and active is not None:
                complete(detail, "skipped" if command == "skip" else "complete")
                continue
            if command not in {"inspect", "balance", "status", "tap", "tapx", "scroll", "wait", "key",
                               "volume", "back"}:
                report("audit.command.invalid", f"无法执行：{command}", level="warn")
                continue
            if active is None and command not in {"inspect", "balance", "status"}:
                report("audit.command.invalid", "请先用 begin 指定当前任务", level="warn")
                continue
            started = time.monotonic()
            run_log.event("step.start", argv=words)
            try:
                parsed = parser.parse_args(words)
                if command == "status" and parsed.ai is None:
                    parsed.ai = ai_mode
                code = run_command(session_obj, parsed)
            except SystemExit as error:
                code = error.code
            except (RuntimeError, ValueError, subprocess.TimeoutExpired, OSError) as error:
                run_log.error("step.error", error, argv=words)
                report("step.message", str(error), level="warn")
                code = 1
            run_log.event("step.end", level="info" if code == 0 else "warn", argv=words, exit_code=code,
                          capture_id=session_obj.capture_id, duration_s=round(time.monotonic() - started, 3))
    except KeyboardInterrupt:
        report("audit.interrupted", "本轮走查中断，保存已取得的结果", level="warn")
    finally:
        if active is not None:
            complete("走查结束时该任务仍未关闭记录", "interrupted")
        end = balance()
        delta = end - start if end is not None else None
        attributed = sum(item["coins_delta"] for item in tasks if item["status"] == "credited")
        report("audit.summary",
               f"本轮金币 {start} → {end if end is not None else '未确认'}，变化 {delta if delta is not None else '未确认'}",
               level="info" if ended and end is not None else "warn",
               coins_start=start, coins_end=end, coins_delta=delta, positive_task_delta=attributed,
               residual_delta=delta - attributed if delta is not None else None,
               tasks=tasks, finished=ended, log_path=logger.path)
    return 0 if ended and end is not None and logger.enabled else 1


def main(argv: Sequence[str]) -> int:
    logger = run_log.init_run("soda", list(argv))
    try:
        code = _run_cli(argv)
    except LedgerError as error:
        report("ledger.error", str(error), level="error")
        code = 1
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
