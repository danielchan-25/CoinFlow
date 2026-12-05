"""Daily rewards for the standard 今日头条 app."""
from __future__ import annotations

import argparse
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from io import BytesIO

from PIL import Image

from droidfleet import earnings, log, ocr, progress, safety, tasklist
from droidfleet.device import Adb, AdbError, AdbTransportError
from droidfleet.human import HumanProfile, confirm_stable, read_after_interruption

APP = "toutiao"
PACKAGE = "com.ss.android.article.news"
TASKS = {"chest": "开宝箱得金币", "ad": "看广告赚钱"}
COUNTDOWN = re.compile(r"([0-9]{1,3})秒后可?(?:领取|获得|领奖)(?:奖励|金币)?")
AD_REGION = (.58, .015, 1., .18)
AD_CLOSE_GLYPH = r"[×xX✕╳]"
CHEST_READY = r"开(?:宝)?箱(?:[得领赚]金[币市幣])?"
CHEST_COOLDOWN = r"(?:(?:\d{1,3}分)?\d{1,2}秒|\d{1,3}[:：]\d{2})(?:后(?:可开|继续))?"
CHEST_REGION = (.71, .77, .99, .93)
AD_TITLE = r"看广告(?:赚钱|赚金币)(?:[+＋¥￥0-9,，]*金币)?"
Screen = ocr.Screen
Line = ocr.Line
Locator = Callable[[Screen], Line | None]


class TaskError(RuntimeError):
    pass


class UnstableTarget(TaskError):
    pass


def _text(line: Line) -> str:
    return safety.normalize(line.text).replace("贝兼", "赚")


def _button(screen: Screen, pattern: str, x: tuple[float, float], y: tuple[float, float]) -> Line | None:
    hits = [line for line in screen.lines if x[0] <= line.x <= x[1] and y[0] <= line.y <= y[1]
            and re.fullmatch(pattern, _text(line))]
    return hits[0] if len(hits) == 1 else None


def _task_page(screen: Screen) -> bool:
    return _button(screen, r"做任务领金[币市]", (.30, .70), (.02, .11)) is not None


def _coins(screen: Screen) -> int | None:
    if not _task_page(screen):
        return None
    counts = {int(match[1].replace(",", "")) for line in screen.lines if line.x < .39 and .12 < line.y < .24
              if (match := re.fullmatch(r"[^\w]*金[币市][：:]?([0-9][0-9,]*)", _text(line)))}
    return next(iter(counts), None) if len(counts) == 1 else None


def _shortcut_popup(screen: Screen) -> Line | None:
    centered = [line for line in screen.lines if .30 <= line.x <= .70 and .20 <= line.y <= .78]
    titles = [line for line in centered if "添加赚钱助手到桌面" in _text(line)]
    if len(titles) != 1:
        return None
    title = titles[0]
    if re.search(r"到桌面(?:可)?领[+\d,]+金[币市]", _text(title)) or any(
            title.y < line.y < title.y + .12 and re.fullmatch(r"(?:可|再)?领(?:取)?[+\d,]+金[币市]", _text(line))
            for line in centered):
        return title
    return None


def _dismissible_popup(screen: Screen) -> Line | None:
    if (shortcut := _shortcut_popup(screen)) is not None:
        return shortcut
    surprise = _button(screen, r".{0,8}惊喜奖励", (.30, .70), (.24, .53))
    if surprise is not None and _button(screen, r"限时福利", (.30, .70), (surprise.y, .58)):
        return surprise
    return None


def _bright_cross(screen: Screen, top: float, bottom: float) -> Line | None:
    left, right = round(.455 * screen.width), round(.545 * screen.width)
    y1, y2 = round(top * screen.height), round(bottom * screen.height)
    if y1 >= y2 or not screen.png:
        return None
    with Image.open(BytesIO(screen.png)) as original:
        patch = original.crop((left, y1, right, y2)).convert("RGB")
    pixels = [(i % patch.width, i // patch.width) for i, color in enumerate(patch.get_flattened_data())
              if min(color) >= 195 and max(color) - min(color) <= 30]
    if not pixels:
        return None
    x0, x1 = min(x for x, _ in pixels), max(x for x, _ in pixels)
    y0, y3 = min(y for _, y in pixels), max(y for _, y in pixels)
    w, h = x1 - x0, y3 - y0
    if not (.012 * screen.width <= w <= .042 * screen.width and .7 * w <= h <= 1.3 * w):
        return None
    down = up = cross = 0
    for x, y in pixels:
        nx, ny = (x - x0) / w, (y - y0) / h
        first, second = abs(nx - ny) <= .19, abs(nx + ny - 1) <= .19
        down += first
        up += second
        cross += first or second
    if min(down, up) < .30 * len(pixels) or cross < .88 * len(pixels):
        return None
    return Line("关闭弹窗", (left + (x0 + x1) / 2) / screen.width, (y1 + (y0 + y3) / 2) / screen.height,
                (w + 1) / screen.width, (h + 1) / screen.height)


def _popup_close(screen: Screen) -> Line | None:
    title = _dismissible_popup(screen)
    if title is None:
        return None
    top, bottom = max(.12, title.y - .22), min(.88, title.y + .39)
    glyph = r"[×xX✕╳]|关闭(?:弹窗)?"
    if (close := _button(screen, glyph, (.12, .94), (top, bottom))) is not None:
        return close
    action = _button(screen, r"看视频再领.*|(?:去|立即)?添加(?:到桌面)?", (.24, .77), (title.y + .06, .75))
    if action is not None and (cross := _bright_cross(screen, action.y + .071, min(.88, action.y + .22))):
        return cross
    region = (round(.12 * screen.width), round(top * screen.height),
              round(.94 * screen.width), round(bottom * screen.height))
    cropped = Screen(screen.png, screen.width, screen.height, ocr.read_crop(screen, region))
    return _button(cropped, glyph, (.12, .94), (top, bottom))


def _chest_entry(screen: Screen) -> Line | None:
    return _chest_state(screen)[0]


def _chest_state(screen: Screen) -> tuple[Line | None, bool]:
    if not _task_page(screen) or _dismissible_popup(screen) is not None or _chest_reward(screen):
        return None, False
    left, top, right, bottom = CHEST_REGION

    def read(page: Screen) -> tuple[Line | None, bool]:
        ready = _button(page, CHEST_READY, (.76, .95), (.81, .92))
        cooling = _button(page, CHEST_COOLDOWN, (.76, .95), (.81, .92)) is not None
        return (None if cooling else ready), cooling

    ready, cooling = read(screen)
    if ready is not None or cooling or not screen.png:
        return ready, cooling
    bounds = (round(left * screen.width), round(top * screen.height),
              round(right * screen.width), round(bottom * screen.height))
    lines = ocr.read_crop(screen, bounds)
    return read(Screen(screen.png, screen.width, screen.height, lines))


def _chest_reward(screen: Screen) -> bool:
    return any(.26 <= line.x <= .74 and .24 <= line.y <= .67
               and re.search(r"(?:恭喜)?获得(?:开)?宝箱奖励", _text(line)) for line in screen.lines)


def _chest_video(screen: Screen) -> Line | None:
    if _chest_reward(screen):
        return _button(screen, r"看视频再领(?:取)?[+\d,]*(?:金[币市])?", (.25, .75), (.40, .85))
    return None


def _ad_row(screen: Screen) -> Line | None:
    if _task_page(screen):
        return _button(screen, AD_TITLE, (.05, .63), (.16, .88))
    return None


def _ad_entry(screen: Screen) -> Line | None:
    if (row := _ad_row(screen)) is not None:
        return _button(screen, r"领福利", (.70, .97), (row.y - .028, row.y + .047))
    return None


def _visible_ad_entry(screen: Screen) -> Line | None:
    if (entry := _ad_entry(screen)) is not None:
        return entry
    if _task_page(screen) and (focused := tasklist.focused_ocr(screen)) is not None:
        return _ad_entry(focused)
    return None


def _ad_badge(screen: Screen) -> tuple[Line | None, int | None]:
    found = [line for line in screen.lines if line.x >= .62 and .018 <= line.y <= .17
             and ("领取成功" in _text(line) or COUNTDOWN.search(_text(line)))]
    if len(found) != 1:
        return None, None
    badge = found[0]
    match = COUNTDOWN.search(_text(badge))
    return badge, int(match[1]) if match else None


def _ad_region(screen: Screen) -> Screen:
    left, top, right, bottom = AD_REGION
    bounds = (round(left * screen.width), round(top * screen.height),
              round(right * screen.width), round(bottom * screen.height))
    return Screen(screen.png, screen.width, screen.height, ocr.read_crop(screen, bounds))


def _ad_close(screen: Screen) -> Line | None:
    badge, seconds = _ad_badge(screen)
    if badge is None or seconds is not None:
        return None
    text = _text(badge)
    if re.fullmatch(rf"领取成功{AD_CLOSE_GLYPH}", text):
        width = min(badge.w / len(text), badge.h * screen.height / screen.width)
        return Line("关闭广告", badge.max_x - width / 2, badge.y, width, badge.h)
    if text == "领取成功":
        close = _button(screen, AD_CLOSE_GLYPH, (badge.max_x, min(1., badge.max_x + .09)),
                        (badge.min_y, badge.max_y))
        if close is not None:
            return Line("关闭广告", close.x, close.y, close.w, close.h)
    return None


class Toutiao:
    def __init__(self, adb: Adb, task: str):
        self.adb = adb
        self.task = task
        self.profile = HumanProfile.new(app=APP)

    def say(self, message: str, **kwargs):
        progress.emit(progress.APP_TOUTIAO, self.task, message, **kwargs)

    def _capture(self, package: str = PACKAGE) -> Screen:
        def read() -> Screen:
            if self.adb.foreground().partition("/")[0] != package:
                raise TaskError("目标应用已离开前台，保留当前画面")
            return ocr.capture(self.adb)

        return read_after_interruption(self.profile, read, (AdbTransportError, ocr.OcrError, subprocess.TimeoutExpired))

    def _tap(self, screen: Screen, locate: Locator, *, package: str = PACKAGE) -> None:
        target = locate(screen)
        if target is None or safety.check(target.text, self.profile.rules):
            raise TaskError("未确认可点击的目标")

        def locate_bounds(fresh: Screen) -> tuple[float, float, float, float] | None:
            if (fresh.width, fresh.height) != (screen.width, screen.height):
                return None
            line = locate(fresh)
            if line is None or safety.check(line.text, self.profile.rules):
                return None
            return (line.min_x * fresh.width, line.min_y * fresh.height,
                    line.max_x * fresh.width, line.max_y * fresh.height)

        time.sleep(self.profile.pre_tap(quick=True))
        fresh = confirm_stable(self.profile, screen, lambda: self._capture(package), locate_bounds,
                               matches=self.profile.same_bounds)
        bounds = locate_bounds(fresh) if fresh is not None else None
        if self.adb.foreground().partition("/")[0] != package:
            raise TaskError("目标应用已离开前台，保留当前画面")
        if bounds is None:
            raise UnstableTarget(f"「{target.text}」位置未确认，保留当前画面")
        x, y = self.profile.tap_point(bounds, screen.width, screen.height)
        self.adb.tap(x, y)
        delay = self.profile.post_tap(quick=True)
        self.say("点击", kind="tap", tap=(target.text, x, y), wait=delay)
        time.sleep(delay)

    def read(self) -> Screen:
        screen = self._capture()
        if (popup := _dismissible_popup(screen)) is not None:
            if _popup_close(screen) is None:
                raise TaskError(f"「{popup.text}」挡在当前页面，未确认关闭图标")
            self._tap(screen, _popup_close)
            screen = self._capture()
            if _dismissible_popup(screen) is not None:
                raise TaskError("弹窗尚未确认关闭")
        return screen

    def open(self) -> None:
        if self.adb.foreground().partition("/")[0] == PACKAGE:
            return
        installed = self.adb.run("shell", "pm", "path", PACKAGE, check=False, timeout=8)
        if not installed.startswith(b"package:"):
            raise TaskError("所选设备未安装「今日头条」")
        launcher = self.adb.run("shell", "cmd", "package", "resolve-activity", "--brief", "-a",
                                "android.intent.action.MAIN", "-c", "android.intent.category.HOME",
                                check=False, timeout=8).decode("utf-8", "replace")
        home = launcher.strip().splitlines()[-1].partition("/")[0] if launcher.strip() else ""
        self.adb.key("KEYCODE_HOME")
        time.sleep(self.profile.post_tap(quick=True))
        if home and self.adb.foreground().partition("/")[0] == home:
            screen = self._capture(home)

            def icon(page: Screen) -> Line | None:
                return _button(page, r"今日头条", (.04, .96), (.10, .95))

            if icon(screen) is None:
                swipe = self.profile.swipe(screen.width, screen.height, down=True,
                                           area=(.43, .35, .56, .84), distance=(.27, .32))
                self.adb.swipe(*swipe)
                time.sleep(self.profile.post_tap(quick=True))
                screen = self._capture(home)
            if icon(screen) is not None:
                self._tap(screen, icon, package=home)
                for _ in range(6):
                    if self.adb.foreground().partition("/")[0] == PACKAGE:
                        return
                    time.sleep(self.profile.poll_delay())
                raise TaskError("点击桌面图标后未确认「今日头条」已打开")
        self.say("桌面未显示同名图标，打开今日头条的启动入口")
        self.adb.open_app(PACKAGE)

    def _scroll(self, screen: Screen, *, down: bool) -> None:
        if not _task_page(screen) or self.adb.foreground().partition("/")[0] != PACKAGE:
            raise TaskError("未确认赚钱任务页，停止滑动")
        swipe = self.profile.swipe(screen.width, screen.height, down=down, area=(.30, .30, .59, .85),
                                   distance=(.31, .40))
        self.adb.swipe(*swipe)
        time.sleep(self.profile.swipe_pause())

    def top(self, page: Screen) -> Screen:
        if not _task_page(page):
            def tab(screen: Screen) -> Line | None:
                return _button(screen, r"赚钱", (.38, .62), (.87, .96))

            self._tap(page, tab)
            page = self.wait_for(_task_page, "未确认赚钱任务页")
        self.say("回到赚钱任务页顶部")
        for _ in range(10):
            if _task_page(page) and _button(page, r"现金收益[>›]?", (.04, .40), (.08, .16)):
                return page
            self._scroll(page, down=False)
            page = self.read()
        raise TaskError("未确认赚钱任务页顶部")

    def wait_for(self, ready: Callable[[Screen], bool], error: str, *, timeout: float = 15) -> Screen:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            screen = self.read()
            if ready(screen):
                return screen
            time.sleep(self.profile.poll_delay())
        raise TaskError(error)

    def ad_entry(self, screen: Screen) -> Screen | None:
        previous: tasklist.Fingerprint = {}
        for _ in range(12):
            row = _ad_row(screen)
            if row is not None:
                if _ad_entry(screen) is not None:
                    return screen
                if _button(screen, r"[0-9]{1,2}[:：][0-9]{2}|明日再来|已完成", (.70, .97), (row.y - .028, row.y + .047)):
                    self.say("看广告当前冷却或已完成")
                    return None
            if _visible_ad_entry(screen) is not None:
                return screen
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)
            if tasklist.same_position(previous, current):
                break
            previous = current
            self._scroll(screen, down=True)
            screen = self.read()
        raise TaskError("未找到看广告赚钱对应的「领福利」按钮")

    def watch_ad(self) -> Screen:
        deadline = time.monotonic() + 130
        receipt_seen = backed = False
        with progress.ad_countdown(progress.APP_TOUTIAO, self.task, 130) as observe:
            while time.monotonic() < deadline:
                screen = self.read()
                badge, seconds = _ad_badge(screen)
                region = screen
                if seconds is None:
                    region = _ad_region(screen)
                    cropped_badge, seconds = _ad_badge(region)
                    badge = cropped_badge or badge
                if seconds is not None:
                    observe(seconds)
                elif badge is not None:
                    if not receipt_seen:
                        receipt_seen = True
                        self.say("广告倒计时结束，已识别领取成功")
                        self._close_ad(screen, region)
                    elif not backed:
                        if self.adb.foreground().partition("/")[0] != PACKAGE:
                            raise TaskError("目标应用已离开前台，保留当前画面")
                        self.say("结算页仍显示领取成功，按返回键回到任务页")
                        self.adb.key("KEYCODE_BACK")
                        backed = True
                elif receipt_seen and _task_page(screen) and not _chest_reward(screen):
                    return screen
                time.sleep(self.profile.poll_delay())
        if receipt_seen:
            raise TaskError("广告已领取成功，未确认返回赚钱任务页，保留当前画面")
        raise TaskError("未确认广告领取成功或返回赚钱任务页，保留当前画面")

    def _close_ad(self, screen: Screen, region: Screen) -> None:
        close = _ad_close(region)
        if close is None:
            return

        def locate(page: Screen) -> Line | None:
            return close if page is screen else _ad_close(_ad_region(page))

        try:
            self._tap(screen, locate)
        except UnstableTarget:
            self.say("关闭图标位置暂未确认，继续检查结算页")

    def run(self, key: str, page: Screen) -> tuple[Screen, str]:
        if key == "chest":
            chest, cooling = _chest_state(page)
            for _ in range(2):
                if chest is not None or cooling:
                    break
                time.sleep(self.profile.poll_delay())
                page = self.read()
                chest, cooling = _chest_state(page)
            if chest is None:
                if cooling:
                    self.say("宝箱冷却中")
                    return page, "skipped"
                raise TaskError("未确认可开的宝箱")
            self._tap(page, _chest_entry)
            reward = self.wait_for(lambda screen: _chest_video(screen) is not None,
                                   "未确认宝箱奖励的看视频按钮")
            self._tap(reward, _chest_video)
        else:
            ad = self.ad_entry(page)
            if ad is None:
                return self.read(), "skipped"
            self._tap(ad, _visible_ad_entry)
        return self.watch_ad(), "complete"

    def settled_coins(self, page: Screen, status: str) -> int | None:
        current = _coins(page)
        if not _task_page(page):
            return current
        try:
            if current is None:
                current = _coins(self.top(page))
            if status == "complete":
                for _ in range(4):
                    time.sleep(.9)
                    fresh = self.read()
                    if not _task_page(fresh):
                        break
                    if (balance := _coins(fresh)) is not None:
                        current = balance
        except (TaskError, AdbError, subprocess.SubprocessError):
            self.say("任务已结算，余额补读未完成", level="warn")
        return current


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="今日头条：开宝箱得金币、看广告赚钱")
    parser.add_argument("--task", choices=TASKS, required=True)
    parser.add_argument("--serial", help="ADB 设备序列号")
    args = parser.parse_args(argv)
    adb = Adb(args.serial)
    runner = Toutiao(adb, TASKS[args.task])
    logger = log.init_run(APP, list(argv))
    status = "unconfirmed"
    after = None
    earning = None
    try:
        if adb.serial is None:
            online = adb.devices()
            if len(online) != 1:
                raise TaskError("请先选择一台在线设备")
            adb.serial = online[0]
        adb.connect()
        runner.open()
        page = runner.top(runner.read())
        earning = earnings.start(APP, runner.task, _coins(page), task_key=args.task, serial=adb.serial)
        page, status = runner.run(args.task, page)
        after = runner.settled_coins(page, status)
    except (TaskError, AdbError, ValueError, OSError, subprocess.SubprocessError) as error:
        runner.say(str(error), level="warn")
        status = "unconfirmed"
    finally:
        if earning is None:
            earning = earnings.start(APP, runner.task, None, task_key=args.task, serial=adb.serial)
        earning.finish(after, status)
        logger.close(status=status, exit_code=int(status == "unconfirmed"))
    return int(status == "unconfirmed")
