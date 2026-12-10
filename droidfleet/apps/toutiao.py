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
TASKS = {"chest": "开宝箱得金币", "ad": "看广告赚钱", "read": "看头条赚金币", "search": "搜索得金币"}
COUNTDOWN = re.compile(r"([0-9]{1,3})秒后可?(?:领取|获得|领奖)(?:奖励|金币)?")
AD_REGION = (.58, .015, 1., .18)
AD_CLOSE_GLYPH = r"[×xX✕╳]"
CHEST_READY = r"开(?:宝)?箱(?:[得领赚]金[币市幣])?"
CHEST_COOLDOWN = r"(?:(?:\d{1,3}分)?\d{1,2}秒|\d{1,3}[:：]\d{2})(?:后(?:可开|继续))?"
CHEST_REGION = (.71, .77, .99, .93)
AD_TITLE = r"看广告(?:赚钱|赚金币)(?:[+＋¥￥0-9,，]*金币)?"
READ_TITLE = r"看头条赚金[币市]"
READ_BUTTON = r"去阅读|去翻倍"
READ_DONE = r"已完成|明日再来|已领取"
READ_PROGRESS = r"已攒|再看|已看|已完成|可领|分钟|秒"
SEARCH_TITLE = r"搜索(?:得|赚)金[币市].*"
SEARCH_BUTTON = r"去搜索"
SEARCH_COUNT = re.compile(r"完成(\d{1,2})\s*[/／]\s*30(?!\d)")
TASK_LIST_FOOTER = r"如有疑问[，,]?请参考活动规则.{0,18}"
Screen = ocr.Screen
Line = ocr.Line
Locator = Callable[[Screen], Line | None]


class TaskError(RuntimeError):
    pass


class UnstableTarget(TaskError):
    pass


class ForegroundChanged(TaskError):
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


def _surprise_popup(screen: Screen) -> Line | None:
    surprise = _button(screen, r".{0,12}惊喜奖励.*", (.25, .75), (.22, .55))
    if surprise is not None and any(
            "限时福利" in _text(line) and .25 <= line.x <= .75 and surprise.y <= line.y <= .62
            for line in screen.lines):
        return surprise
    return None


def _surprise_video(screen: Screen) -> Line | None:
    title = _surprise_popup(screen)
    if title is None:
        return None
    return _button(screen, r"看视频再领(?:取)?[+\d,]*(?:金[币市])?", (.22, .78), (title.y + .02, .80))


def _read_boost_popup(screen: Screen) -> Line | None:
    title = _button(screen, r"看文章或视频金[币市]翻倍", (.30, .70), (.18, .36))
    if title is not None and (_button(screen, r"翻倍奖励仅限本周有效", (.28, .72), (title.y, .46))
                              or (_button(screen, r"翻倍前每小时", (.20, .46), (.37, .58))
                                  and _button(screen, r"翻倍后每小时", (.54, .80), (.37, .58)))):
        return title
    return None


def _read_boost_button(screen: Screen) -> Line | None:
    if _read_boost_popup(screen) is None:
        return None
    x, y = (.27, .73), (.45, .66)
    if (button := _button(screen, r"去阅读", x, y)) is not None:
        return button
    bounds = (round(x[0] * screen.width), round(y[0] * screen.height),
              round(x[1] * screen.width), round(y[1] * screen.height))
    region = Screen(screen.png, screen.width, screen.height, ocr.read_crop(screen, bounds))
    return _button(region, r"去阅读", x, y)


def _decline_download(screen: Screen) -> Line | None:
    decline = _button(screen, r"放弃下载", (.32, .68), (.50, .76))
    if decline is not None and _button(screen, r"立即下载", (.32, .68), (decline.y - .10, decline.y - .02)):
        return decline
    return None


def _dismissible_popup(screen: Screen) -> Line | None:
    if (shortcut := _shortcut_popup(screen)) is not None:
        return shortcut
    return _surprise_popup(screen) or _read_boost_popup(screen) or _decline_download(screen)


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
    if _read_boost_popup(screen) is not None:
        return _button(screen, glyph, (.42, .58), (.65, .78)) or _bright_cross(screen, .65, .78)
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


def _read_row(screen: Screen) -> Line | None:
    if _task_page(screen) and _read_boost_popup(screen) is None:
        return _button(screen, READ_TITLE, (.05, .62), (.12, .88))
    return None


def _read_entry(screen: Screen) -> Line | None:
    row = _read_row(screen)
    if row is None:
        return None
    return _button(screen, READ_BUTTON, (.70, .97), (max(.14, row.y - .04), min(.79, row.y + .05)))


def _read_done(screen: Screen) -> bool:
    row = _read_row(screen)
    return row is not None and _button(screen, READ_DONE, (.70, .97), (row.y - .04, row.y + .05)) is not None


def _read_remaining(progress: str) -> tuple[int, str] | None:
    match = re.search(r"再看(\d+)(分钟|秒)", progress)
    if match is None:
        return None
    amount = int(match[1])
    return (amount, match[2]) if amount > 0 else None


def _read_duration(progress: str) -> float | None:
    """「再看XX分钟/秒」就是这一次要持续浏览的时间。"""
    remaining = _read_remaining(progress)
    if remaining is None:
        return None
    amount, unit = remaining
    return amount * 60.0 if unit == "分钟" else float(amount)


def _read_progress(screen: Screen) -> str | None:
    row = _read_row(screen)
    if row is None:
        return None
    lines = [line for line in screen.lines if .04 <= line.x <= .72 and row.y + .012 <= line.y <= row.y + .05
             and re.search(READ_PROGRESS, _text(line))]
    if len(lines) != 1:
        return None
    return _text(lines[0])


def _read_task_page(screen: Screen) -> Screen:
    if (not _task_page(screen) or _read_boost_popup(screen) is not None or _read_done(screen)
            or (_read_entry(screen) is not None and _read_progress(screen) is not None)):
        return screen
    return tasklist.focused_ocr(screen) or screen


def _visible_read_entry(screen: Screen) -> Line | None:
    return _read_entry(_read_task_page(screen))


def _search_row(screen: Screen) -> Line | None:
    if _task_page(screen):
        return _button(screen, SEARCH_TITLE, (.05, .70), (.12, .88))
    return None


def _search_entry(screen: Screen) -> Line | None:
    row = _search_row(screen)
    if row is None:
        return None
    # 保持按钮在悬浮宝箱和底栏上方再点击。
    return _button(screen, SEARCH_BUTTON, (.70, .97), (max(.14, row.y - .04), min(.79, row.y + .05)))


def _search_done(screen: Screen) -> bool:
    row = _search_row(screen)
    return row is not None and _button(screen, READ_DONE, (.70, .97), (row.y - .04, row.y + .05)) is not None


def _search_count(screen: Screen) -> tuple[int, str] | None:
    row = _search_row(screen)
    if row is None:
        return None
    found = []
    for line in screen.lines:
        if not (.04 <= line.x <= .72 and row.y - .01 <= line.y <= row.y + .06):
            continue
        match = SEARCH_COUNT.search(_text(line))
        if match is not None and int(match[1]) <= 30:
            found.append((int(match[1]), _text(line)))
    return found[0] if len(found) == 1 else None


def _search_page(screen: Screen) -> Screen:
    """复读任务标题、次数和按钮，保留整张截图的坐标。"""
    if not _task_page(screen) or _search_done(screen):
        return screen
    count = _search_count(screen)
    if count is not None and (count[0] == 30 or _search_entry(screen) is not None):
        return screen
    return tasklist.focused_ocr(screen) or screen


def _visible_search_entry(screen: Screen) -> Line | None:
    return _search_entry(_search_page(screen))


def _search_countdown(screen: Screen) -> int | None:
    """右下角「15秒」或「浏览15秒获得」。单独的 0 不是倒计时。"""
    hits = []
    for line in screen.lines:
        if not (.68 <= line.x <= .98 and .68 <= line.y <= .95):
            continue
        text = _text(line)
        match = re.fullmatch(r"(\d{1,3})秒", text) or re.search(r"浏览(\d{1,3})秒", text)
        if match is not None:
            hits.append((int(match[1]), line.x + line.y))
    if not hits:
        return None
    hits.sort(key=lambda item: item[1], reverse=True)
    return hits[0][0]


def _money_tab(screen: Screen) -> Line | None:
    return _button(screen, r"赚钱", (.38, .62), (.87, .96))


def _feed_page(screen: Screen) -> bool:
    if _task_page(screen) or _dismissible_popup(screen) is not None:
        return False
    home = _button(screen, r"首页", (.02, .22), (.86, .98))
    earn = _button(screen, r"赚钱", (.38, .62), (.87, .96))
    return home is not None and earn is not None


def _progress_widget(screen: Screen) -> bool:
    return any(line.x <= .16 and .04 <= line.y <= .095 and len(_text(line)) <= 3 for line in screen.lines)


def _article_targets(screen: Screen, rules) -> list[Line]:
    nav = {"推荐", "科技", "短剧", "首页", "视频", "赚钱", "商城", "我的", "全文", "关注", "去阅读"}
    promos = [line.y for line in screen.lines
              if re.search(r"广告|推广|立即下载|立即办理|立即购买|查看详情|打开应用", _text(line))]
    found = []
    for line in screen.lines:
        text = _text(line)
        hanzi = [char for char in text if "\u4e00" <= char <= "\u9fff"]
        if not (.20 <= line.y <= .70 and .08 <= line.x <= .92 and line.h >= .0145 and len(hanzi) >= 6):
            continue
        # 广告标记和详情按钮通常在卡片底部，和顶部标题可能相差一个视频的高度。
        if (text in nav or safety.check(text, rules) or any(-.30 <= line.y - y <= .03 for y in promos)
                or any(word in text for word in ("惊喜奖励", "添加到桌面"))):
            continue
        found.append(line)
    return found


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
        self._watch_surprise = task == TASKS["read"]

    def say(self, message: str, **kwargs):
        progress.emit(progress.APP_TOUTIAO, self.task, message, **kwargs)

    def _capture(self, package: str = PACKAGE) -> Screen:
        def read() -> Screen:
            foreground = self.adb.foreground()
            if foreground.partition("/")[0] != package:
                if self._watch_surprise and "AddItemActivity" in foreground:
                    self.adb.key("KEYCODE_BACK")
                    time.sleep(self.profile.post_tap(quick=True))
                    foreground = self.adb.foreground()
                if foreground.partition("/")[0] != package:
                    raise ForegroundChanged("目标应用已离开前台，保留当前画面")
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
        if _decline_download(screen) is not None:
            screen = self._leave_download()
        if self._watch_surprise and _surprise_popup(screen) is not None:
            if _surprise_video(screen) is None:
                raise TaskError("惊喜奖励未确认「看视频再领」，保留当前弹窗")
            return self._look(screen)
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

    def _scroll(self, screen: Screen, *, down: bool, distance: tuple[float, float] = (.31, .40)) -> None:
        if not _task_page(screen) or self.adb.foreground().partition("/")[0] != PACKAGE:
            raise TaskError("未确认赚钱任务页，停止滑动")
        swipe = self.profile.swipe(screen.width, screen.height, down=down, area=(.30, .30, .59, .85),
                                   distance=distance)
        self.adb.swipe(*swipe)
        time.sleep(self.profile.swipe_pause())

    def top(self, page: Screen) -> Screen:
        if not _task_page(page):
            page = self._reach_task_page(page)
        self.say("回到赚钱任务页顶部")
        for _ in range(10):
            if _task_page(page) and _button(page, r"现金收益[>›]?", (.04, .40), (.08, .16)):
                return page
            self._scroll(page, down=False)
            page = self.read()
        raise TaskError("未确认赚钱任务页顶部")

    def wait_for(self, ready: Callable[[Screen], bool], error: str, *, timeout: float = 15) -> Screen:
        return self._wait(ready, error, timeout=timeout, look=False)

    def _wait(self, ready: Callable[[Screen], bool], error: str, *, timeout: float = 15,
              look: bool = False) -> Screen:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            screen = self._look() if look else self.read()
            if ready(screen):
                return screen
            time.sleep(self.profile.poll_delay())
        raise TaskError(error)

    def _look(self, screen: Screen | None = None) -> Screen:
        screen = self._capture() if screen is None else screen
        if _decline_download(screen) is not None:
            screen = self._leave_download()
        if _surprise_video(screen) is not None:
            self.say("出现惊喜奖励，观看视频")
            self._tap(screen, _surprise_video)
            return self.watch_ad(
                done=lambda page: _feed_page(page) or (_task_page(page) and not _chest_reward(page)),
                source=self._capture,
            )
        if _shortcut_popup(screen) is not None:
            if _popup_close(screen) is None:
                raise TaskError("「添加赚钱助手」挡在当前页面，未确认关闭图标")
            self._tap(screen, _popup_close)
            return self._capture()
        return screen

    def _leave_download(self) -> Screen:
        if self.adb.foreground().partition("/")[0] != PACKAGE:
            raise ForegroundChanged("目标应用已离开前台，保留当前画面")
        self.say("识别到下载提示，返回阅读")
        self.adb.key("KEYCODE_BACK")
        time.sleep(self.profile.post_tap(quick=True))
        page = self._capture()
        if _decline_download(page) is not None:
            raise TaskError("下载提示尚未关闭，保留当前画面")
        return page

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

    def watch_ad(self, *, done: Callable[[Screen], bool] | None = None,
                 source: Callable[[], Screen] | None = None) -> Screen:
        finished = done or (lambda screen: _task_page(screen) and not _chest_reward(screen))
        read = source or self.read
        deadline = time.monotonic() + 130
        receipt_seen = backed = False
        with progress.ad_countdown(progress.APP_TOUTIAO, self.task, 130) as observe:
            while time.monotonic() < deadline:
                screen = read()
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
                elif receipt_seen and finished(screen):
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
        elif key == "read":
            return self._run_read(page)
        elif key == "search":
            return self._run_search(page)
        else:
            ad = self.ad_entry(page)
            if ad is None:
                return self.read(), "skipped"
            self._tap(ad, _visible_ad_entry)
        return self.watch_ad(), "complete"

    def _scroll_feed(self, screen: Screen, *, down: bool) -> None:
        if self.adb.foreground().partition("/")[0] != PACKAGE:
            raise TaskError("目标应用已离开前台，保留当前画面")
        if not _feed_page(screen):
            raise TaskError("未确认阅读页，停止滑动")
        swipe = self.profile.swipe(screen.width, screen.height, down=down, area=(.28, .24, .72, .78),
                                   distance=(.22, .34))
        self.adb.swipe(*swipe)
        self.say("来回滚动页面" if not down else "向下浏览内容")
        time.sleep(self.profile.swipe_pause())

    def _open_article(self, screen: Screen) -> None:
        titles = _article_targets(screen, self.profile.rules)
        if not titles:
            self._scroll_feed(screen, down=True)
            return
        chosen = titles[self.profile.rng.randrange(len(titles))]

        def locate(page: Screen, line: Line = chosen) -> Line | None:
            if not _feed_page(page):
                return None
            hits = [item for item in _article_targets(page, self.profile.rules) if item.text == line.text]
            return hits[0] if len(hits) == 1 else None

        self._tap(screen, locate)
        try:
            opened = self._capture()
        except ForegroundChanged:
            self.say("打开内容后离开今日头条，回到应用继续阅读")
            time.sleep(self.profile.poll_delay())
            opened = self._capture_or_reopen()
        if _decline_download(opened) is not None:
            self._leave_download()
            return
        if _feed_page(opened) or _task_page(opened) or _surprise_video(opened) is not None:
            return
        for _ in range(self.profile.rng.randint(1, 2)):
            time.sleep(self.profile.rng.uniform(1.5, 4))
            opened = self._look()
            if _feed_page(opened) or _task_page(opened):
                return
            if self.adb.foreground().partition("/")[0] != PACKAGE:
                raise TaskError("目标应用已离开前台，保留当前画面")
            self._content_scroll(opened, down=self.profile.rng.random() < .7)
        opened = self._look()
        if _feed_page(opened) or _task_page(opened):
            return
        if self.adb.foreground().partition("/")[0] != PACKAGE:
            raise TaskError("目标应用已离开前台，保留当前画面")
        self.adb.key("KEYCODE_BACK")
        time.sleep(self.profile.post_tap(quick=True))

    def _content_scroll(self, screen: Screen, *, down: bool) -> None:
        if self.adb.foreground().partition("/")[0] != PACKAGE:
            raise TaskError("目标应用已离开前台，保留当前画面")
        swipe = self.profile.swipe(screen.width, screen.height, down=down, area=(.28, .24, .72, .78),
                                   distance=(.18, .32))
        self.adb.swipe(*swipe)
        self.say("滚动查看内容")
        time.sleep(self.profile.swipe_pause())

    def _read_for(self, page: Screen, *, progress: str | None = None) -> Screen:
        planned = None if progress is None else _read_duration(progress)
        if planned is None:
            seconds = self.profile.rng.uniform(60, 90)
            self.say(f"未读到再看时长，按约 {round(seconds)} 秒阅读")
        else:
            seconds = planned
            amount, unit = _read_remaining(progress)
            self.say(f"按进度再看{amount}{unit}，本次阅读 {round(seconds)} 秒")
        deadline = time.monotonic() + seconds
        down = True
        away = 0
        while time.monotonic() < deadline:
            page = self._look(page)
            if _task_page(page):
                if time.monotonic() >= deadline or _visible_read_entry(page) is None:
                    return page
                self.say("返回任务页后继续未完成的阅读")
                page = self._enter_reading(page)
                away = 0
                continue
            if not _feed_page(page):
                away += 1
                if away > 6:
                    page = self._reach_task_page(page)
                    continue
                self.say("当前不在信息流，返回后继续浏览")
                if self.adb.foreground().partition("/")[0] != PACKAGE:
                    page = self._capture_or_reopen()
                else:
                    self.adb.key("KEYCODE_BACK")
                    time.sleep(self.profile.post_tap(quick=True))
                    page = self._capture_or_reopen()
                continue
            away = 0
            try:
                if self.profile.rng.random() < .35:
                    self._open_article(page)
                else:
                    self._scroll_feed(page, down=down)
                    down = not down
                    fresh = self._capture()
                    if _feed_page(fresh):
                        self._scroll_feed(fresh, down=down)
                        down = not down
            except UnstableTarget as error:
                self.say(f"本次浏览未点中内容：{error}")
            page = None
        return self._look()

    def _enter_reading(self, page: Screen) -> Screen:
        def reading(screen: Screen) -> bool:
            return _feed_page(screen) or _surprise_video(screen) is not None

        self._tap(page, _visible_read_entry)
        page = self._wait(lambda screen: reading(screen) or _read_boost_button(screen) is not None,
                          "未确认进入阅读页或显示翻倍弹窗", look=True)
        if _read_boost_popup(page) is not None:
            self._tap(page, _read_boost_button)
            page = self._wait(reading, "点击翻倍弹窗的「去阅读」后未确认进入阅读页", look=True)
        return page

    def _find_read(self, screen: Screen, *, allow_done: bool = False) -> Screen | None:
        previous: tasklist.Fingerprint = {}
        stationary = 0
        for attempt in range(13):
            if not _task_page(screen):
                raise TaskError("查找阅读任务时已离开赚钱任务页，保留当前画面")
            page = _read_task_page(screen)
            row = _read_row(page)
            if _read_entry(page) is not None or (allow_done and row is not None):
                return page
            if _read_done(page):
                self.say("看头条赚金币当前已完成")
                return None
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)
            stationary = stationary + 1 if tasklist.same_position(previous, current) else 0
            if stationary >= 2:
                break
            previous = current
            if attempt < 12:
                self._scroll(screen, down=row is None or row.y >= .18, distance=(.17, .23))
                screen = self.read()
        raise TaskError("未找到看头条赚金币对应的「去阅读」或「去翻倍」按钮")

    def _capture_or_reopen(self) -> Screen:
        if self.adb.foreground().partition("/")[0] != PACKAGE:
            self.say("已回到主页，重新打开今日头条")
            self.open()
        return self._capture()

    def _reach_task_page(self, page: Screen) -> Screen:
        """没有底部「赚钱」时按返回；退到主页后重新打开今日头条。"""
        for _ in range(6):
            if _task_page(page):
                return page
            if _money_tab(page) is not None:
                self._tap(page, _money_tab)
                return self._wait(_task_page, "未确认回到赚钱任务页", look=True)
            if self.adb.foreground().partition("/")[0] != PACKAGE:
                self.say("已回到主页，重新打开今日头条")
                self.open()
                page = self._capture()
                continue
            self.say("未看到底部「赚钱」，返回上一页")
            self.adb.key("KEYCODE_BACK")
            time.sleep(self.profile.post_tap(quick=True))
            page = self._capture_or_reopen()
        raise TaskError("未确认底部「赚钱」，无法回看进度")

    def _return_to_read_task(self, page: Screen) -> Screen:
        page = self._reach_task_page(self._look(page))
        found = self._find_read(self.top(page), allow_done=True)
        if found is None:
            raise TaskError("回到赚钱页后未再看到「看头条赚金币」")
        return found

    def _settle_read_progress(self, page: Screen, before: str) -> tuple[Screen, str | None]:
        after = _read_progress(page)
        if _read_done(page) or (after is not None and after != before):
            return page, after
        timeout = 45
        deadline = time.monotonic() + timeout
        self.say("阅读结束，等待任务页更新进度")
        with progress.countdown(progress.APP_TOUTIAO, self.task, "等待阅读进度刷新", timeout):
            while (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(5.0, remaining))
                fresh = _read_task_page(self.read())
                if not _task_page(fresh):
                    break
                page = fresh
                after = _read_progress(page)
                if _read_done(page) or (after is not None and after != before):
                    break
        return page, after

    def _run_read(self, page: Screen) -> tuple[Screen, str]:
        page = self._find_read(page)
        if page is None:
            return self.read(), "skipped"
        before = _read_progress(page)
        if before is None:
            raise TaskError("未读到看头条赚金币的开始前进度")
        self.say(f"开始前进度：{before}")
        page = self._enter_reading(page)
        if _progress_widget(page):
            self.say("已看到左上角圆形任务进度")
        page = self._read_for(page, progress=before)
        page = self._return_to_read_task(page)
        page, after = self._settle_read_progress(page, before)
        self.say(f"结束后进度：{after or '未读到'}")
        if _read_done(page):
            return page, "complete"
        if after is None or after == before:
            return page, "unconfirmed"
        return page, "complete"

    def _find_search(self, screen: Screen) -> Screen:
        previous: tasklist.Fingerprint = {}
        stationary = 0
        saw_candidate = False
        for attempt in range(13):
            if not _task_page(screen):
                raise TaskError("查找搜索任务时已离开赚钱任务页，保留当前画面")
            page = _search_page(screen)
            count = _search_count(page)
            if _search_done(page) or (count is not None and (count[0] == 30 or _search_entry(page) is not None)):
                return page
            anchor = _search_row(page)
            saw_candidate = saw_candidate or anchor is not None or any(
                _text(line) == SEARCH_BUTTON and .70 <= line.x <= .97 and .12 <= line.y <= .90
                for line in page.lines
            )
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)
            stationary = stationary + 1 if tasklist.same_position(previous, current) else 0
            if stationary >= 2:
                footer = (_button(screen, TASK_LIST_FOOTER, (.24, .76), (.58, .90))
                          or _button(page, TASK_LIST_FOOTER, (.24, .76), (.58, .90)))
                if not saw_candidate and footer is not None:
                    return screen
                break
            previous = current
            if attempt < 12:
                self._scroll(screen, down=anchor is None or anchor.y >= .18, distance=(.17, .23))
                screen = self.read()
        if saw_candidate:
            raise TaskError("已识别搜索任务，未能核对同一行的「去搜索」和完成次数")
        raise TaskError("未确认搜索任务列表已扫描到底，保留当前画面")

    def _scroll_search(self, screen: Screen, *, down: bool) -> None:
        if self.adb.foreground().partition("/")[0] != PACKAGE:
            raise TaskError("目标应用已离开前台，保留当前画面")
        if _task_page(screen):
            return
        swipe = self.profile.swipe(screen.width, screen.height, down=down, area=(.28, .24, .72, .78),
                                   distance=(.22, .34))
        self.adb.swipe(*swipe)
        self.say("向上回看搜索结果" if not down else "向下浏览搜索结果")
        time.sleep(self.profile.swipe_pause())

    def _browse_search(self, page: Screen) -> Screen:
        deadline = time.monotonic() + 120
        seen = None
        blind = 0
        down = True
        while time.monotonic() < deadline:
            if _task_page(page):
                return page
            seconds = _search_countdown(page)
            if seconds == 0 and seen is None:
                seconds = None
            if seconds == 0:
                self.say("搜索倒计时结束")
                time.sleep(1.6)
                return page
            if seconds is not None:
                blind = 0
                if seconds != seen:
                    self.say(f"搜索倒计时还剩 {seconds} 秒")
                    seen = seconds
            elif seen is not None:
                again = self._capture()
                if _task_page(again) or _search_countdown(again) is None:
                    self.say("搜索倒计时结束")
                    time.sleep(1.6)
                    return again
                page = again
                continue
            else:
                blind += 1
                if blind == 4:
                    corner = [f"{_text(line)}({line.x:.2f},{line.y:.2f})" for line in page.lines
                              if line.x >= .62 and line.y >= .55]
                    self.say("未读到右下角倒计时：" + ("、".join(corner[:8]) or "该区域没有文字"))
            self._scroll_search(page, down=down)
            down = not down
            page = self._capture()
        raise TaskError("搜索倒计时未结束，保留当前页面")

    def _return_to_search_task(self, page: Screen) -> Screen:
        page = self._reach_task_page(page)
        if _search_row(page) is None:
            page = self.top(page)
        return self._find_search(page)

    def _search_end_status(self, page: Screen, *, previous_count: int | None = None) -> str | None:
        if _search_row(page) is None:
            detail = "" if previous_count is None else f"，最后确认进度 {previous_count}/30"
            self.say(f"已扫描到赚钱任务列表底部，当前未显示搜索任务{detail}，跳过")
            return "skipped"
        count = _search_count(page)
        if _search_done(page) or (count is not None and count[0] == 30):
            self.say("搜索得金币今日已完成或已领取")
            return "complete"
        return None

    def _run_search(self, page: Screen) -> tuple[Screen, str]:
        page = self._find_search(page)
        stalled = 0
        for _ in range(32):
            if (status := self._search_end_status(page)) is not None:
                return page, status
            current = _search_count(page)
            if current is None:
                raise TaskError("未读到搜索得金币的完成次数")
            count, text = current
            self.say(f"当前进度：{text}")
            self._tap(page, _visible_search_entry)
            try:
                page = self._wait(lambda screen: not _task_page(screen), "点击去搜索后未确认进入搜索结果",
                                  look=True, timeout=18)
            except TaskError:
                fresh = _search_page(self.read())
                if not (_task_page(fresh) and _search_entry(fresh) is not None):
                    raise
                self.say("仍停在任务页，再点一次「去搜索」")
                self._tap(fresh, _visible_search_entry)
                page = self._wait(lambda screen: not _task_page(screen), "点击去搜索后未确认进入搜索结果",
                                  look=True, timeout=18)
            page = self._browse_search(page)
            if not _task_page(page):
                self.say("搜索倒计时结束，返回任务")
            page = self._return_to_search_task(page)
            if (status := self._search_end_status(page, previous_count=count)) is not None:
                return page, status
            after = _search_count(page)
            if after is None:
                return page, "unconfirmed"
            done, text = after
            self.say(f"本轮结束后进度：{text}")
            if done <= count:
                time.sleep(2)
                page = self._return_to_search_task(self.read())
                if (status := self._search_end_status(page, previous_count=count)) is not None:
                    return page, status
                updated = _search_count(page)
                if updated is not None:
                    done, text = updated
                    if done > count:
                        self.say(f"进度已更新：{text}")
            if done <= count:
                stalled += 1
                if stalled >= 2:
                    return page, "unconfirmed"
                self.say("本轮次数未增加，再做一次")
            else:
                stalled = 0
        return page, "unconfirmed"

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
    parser = argparse.ArgumentParser(description="今日头条：开宝箱得金币、看广告赚钱、看头条赚金币、搜索得金币")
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
