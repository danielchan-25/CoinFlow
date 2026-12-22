"""Daily rewards for the standard 今日头条 app."""
from __future__ import annotations

import argparse
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from datetime import date
from io import BytesIO

from PIL import Image

from droidfleet import earnings, log, ocr, progress, safety, screen_power, tasklist
from droidfleet.apps.soda_music import _ad_live_icon
from droidfleet.device import Adb, AdbError, AdbTransportError
from droidfleet.human import HumanProfile, confirm_stable, read_after_interruption

APP = "toutiao"
PACKAGE = "com.ss.android.article.news"
TASKS = {"checkin": "签到领金币", "chest": "开宝箱得金币", "ad": "看广告赚钱", "read": "看头条赚金币",
         "reserve": "限时预约领金币", "search": "搜索得金币", "full": "全自动"}
FULL_AUTO_ORDER = ("chest", "ad", "reserve")
FULL_AUTO_GAP = 31
CHECKIN_LABEL = "签到得金币"
COUNTDOWN = re.compile(r"([0-9]{1,3})秒后可?(?:领取|获得|领奖)(?:奖励|金币)?")
AD_REGION = (.58, .015, 1., .18)
AD_CLOSE_GLYPH = r"[×xX✕╳]"
CHEST_READY = r"开(?:宝)?箱(?:[得领赚]金[币市幣])?"
CHEST_COOLDOWN = r"(?:(?:\d{1,3}分)?\d{1,2}秒|\d{1,3}[:：]\d{2})(?:后(?:可开|继续))?"
CHEST_REGION = (.71, .77, .99, .93)
AD_TITLE = r"看广告(?:赚钱|赚金币)(?:[+＋¥￥0-9,，·.]*金币)?"
READ_TITLE = r"看头条赚金[币市]"
READ_BUTTON = r"去阅读|去翻倍"
READ_DONE = r"已完成|明日再来|已领取"
READ_PROGRESS = r"已攒|再看|已看|已完成|可领|分钟|秒"
RESERVE_READY = re.compile(r"今日预约[,，]明日额外获得(\d+)金[币市]")
RESERVE_DONE = re.compile(r"已预约[,，](\d{1,2}[:：]\d{2}[:：]\d{2})后可一键领取")
SEARCH_TITLE = r"搜索(?:得|赚)金[币市].*"
SEARCH_BUTTON = r"去搜索"
SEARCH_COUNT = re.compile(r"完成(\d{1,2})\s*[/／]\s*30(?!\d)")
TASK_LIST_FOOTER = r"如有疑问[，,]?请参考活动规则.{0,18}"
CASH_HEADER = r"现金收益[>›〉》❯]?"
COIN_BALANCE = r"[^\w]*金[币市][：:]?([0-9][0-9,]*)"
Screen = ocr.Screen
Line = ocr.Line
Locator = Callable[[Screen], Line | None]


class TaskError(RuntimeError):
    pass


class UnstableTarget(TaskError):
    pass


class ForegroundChanged(TaskError):
    pass


class AdNotStarted(TaskError):
    """Only raised after repeatedly confirming the unchanged, actionable task row."""

    def __init__(self, page: Screen, button: Line):
        super().__init__("「领福利」未启动广告")
        self.page = page
        self.button = button


def _text(line: Line) -> str:
    return safety.normalize(line.text).replace("贝兼", "赚")


def _button(screen: Screen, pattern: str, x: tuple[float, float], y: tuple[float, float]) -> Line | None:
    hits = [line for line in screen.lines if x[0] <= line.x <= x[1] and y[0] <= line.y <= y[1]
            and re.fullmatch(pattern, _text(line))]
    return hits[0] if len(hits) == 1 else None


_TASK_MARKER = re.compile(
    r"(?:看头条|看广告|看小说|看短剧|听书|走路|吃饭|睡觉)赚金[币市]"
    r"|搜索得金[币市]|每日看剧赚金[币市]|车主天天领金[币市]|限时预约领金[币市]|开宝箱得金[币市]"
)


def _task_list_visible(screen: Screen) -> bool:
    """列表滑离顶部后不再有「现金收益」，用任务标题确认仍在赚钱页。"""
    return any(.04 <= line.x <= .78 and .08 <= line.y <= .90 and _TASK_MARKER.search(_text(line))
               for line in screen.lines)


def _task_page(screen: Screen) -> bool:
    """赚钱页旧版顶栏是「做任务领金币」；新版是「现金收益」，滑下去后仍保留任务标题。"""
    if _button(screen, r"做任务领金[币市]", (.30, .70), (.02, .11)) is not None:
        return True
    if _money_tab(screen) is None:
        return False
    cash = _button(screen, CASH_HEADER, (.04, .55), (.04, .22))
    return cash is not None or _task_list_visible(screen)


def _coins(screen: Screen) -> int | None:
    if not _task_page(screen):
        return None
    counts = {int(match[1].replace(",", "")) for line in screen.lines if line.x < .39 and .12 < line.y < .24
              if (match := re.fullmatch(COIN_BALANCE, _text(line)))}
    return next(iter(counts), None) if len(counts) == 1 else None


def _top_summary(screen: Screen) -> Screen | None:
    """只用任务页左上角的收益区确认顶部，排除固定标题、浮动宝箱和任务报价。"""
    if not _task_page(screen):
        return None
    if _coins(screen) is not None:
        return screen
    cash = _button(screen, CASH_HEADER, (.04, .40), (.08, .16))
    if screen.png:
        bounds = (round(.02 * screen.width), round(.072 * screen.height),
                  round(.414 * screen.width), round(.242 * screen.height))
        extra = [line for line in ocr.read_crop(screen, bounds)
                 if re.fullmatch(COIN_BALANCE, _text(line))
                 or (cash is None and re.fullmatch(CASH_HEADER, _text(line)))]
        if extra:
            focused = Screen(screen.png, screen.width, screen.height, [*screen.lines, *extra])
            if _coins(focused) is not None or _button(focused, CASH_HEADER, (.04, .40), (.08, .16)):
                return focused
    return screen if cash is not None else None


def _top_shortcuts(screen: Screen) -> bool:
    """顶部三项横向并排，下方是阅读任务。单个固定标题或悬浮按钮不足以证明置顶。"""
    row = [_button(screen, label + r"赚金[币市]", column, (.25, .38))
           for label, column in (("走路", (.06, .25)), ("吃饭", (.28, .48)), ("睡觉", (.51, .72)))]
    positions = [line.y for line in row if line is not None]
    return (len(positions) == 3 and max(positions) - min(positions) <= .02
            and _button(screen, r"看头条赚金[币市]", (.06, .46),
                        (max(positions) + .035, max(positions) + .16)) is not None)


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


def _checkin_title(screen: Screen) -> Line | None:
    return _button(screen, r"今日签到得[+]?\d{1,6}金[币市]", (.22, .78), (.15, .49))


def _checkin_done(screen: Screen) -> Line | None:
    return _button(screen, r"签到奖励领取成功", (.22, .78), (.15, .49))


def _checkin_ok(screen: Screen) -> Line | None:
    if _checkin_done(screen) and not _checkin_title(screen):
        return _button(screen, r"好的", (.35, .65), (.46, .78))
    return None


def _checkin_panel(screen: Screen) -> bool:
    return bool(_checkin_title(screen) or _checkin_done(screen))


def _checkin_video(screen: Screen) -> Line | None:
    title = _checkin_title(screen)
    if not title or _checkin_done(screen) or _ad_badge(screen)[0] or _ad_receipt(screen) or _offer_title(screen):
        return None
    # 标题是基础签到额，视频按钮是另一档奖励，不能要求两者金额一致。
    return _button(screen, r"看视频领(?:取)?[+]?\d{1,6}金[币市]", (.30, .80), (title.y + .08, .80))


def _signin_reward(screen: Screen) -> bool:
    return any(.26 <= line.x <= .74 and .22 <= line.y <= .42
               and re.search(r"恭喜获得签到奖励", _text(line)) for line in screen.lines)


def _signin_video(screen: Screen) -> Line | None:
    if not _signin_reward(screen) or _ad_badge(screen)[0] or _offer_title(screen):
        return None
    return _button(screen, r"看视频领(?:取)?[+]?\d{0,6}金[币市]", (.25, .75), (.48, .72))


def _checkin_row(screen: Screen) -> Line | None:
    if _task_page(screen) and not _signin_reward(screen) and not _checkin_panel(screen):
        return _button(screen, r"签到领金[币市]", (.05, .55), (.12, .88))
    return None


def _checkin_entry(screen: Screen) -> Line | None:
    row = _checkin_row(screen)
    if row is None:
        return None
    return _button(screen, r"去签到", (.70, .97), (max(.14, row.y - .04), min(.82, row.y + .05)))


def _checkin_row_done(screen: Screen) -> bool:
    row = _checkin_row(screen)
    if row is None:
        return False
    return _button(screen, r"明日再来|已签到|已领取", (.70, .97), (row.y - .04, row.y + .05)) is not None


def _reserve_popup(screen: Screen) -> Line | None:
    return _button(screen, r"昨日已预约,?今日可领奖", (.27, .73), (.32, .68))


def _reserve_claim(screen: Screen) -> Line | None:
    notice = _reserve_popup(screen)
    if _checkin_panel(screen) or _reserve_done_text(screen):
        return None
    if notice:
        if _button(screen, r"立即领\d{1,6}金[币市]", (.28, .72), (notice.y - .12, notice.y)):
            return _button(screen, r"去领取", (.32, .68), (notice.y + .02, notice.y + .18))
    elif _task_page(screen):
        row = _button(screen, r"一键领预约金[币市].*", (.06, .63), (.16, .80))
        if row and _button(screen, r"24点前可一键领取", (.06, .68), (row.y, row.y + .055)):
            return _button(screen, r"去领取", (.70, .97), (row.y - .025, row.y + .045))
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
    if (not _task_page(screen) or _dismissible_popup(screen) or _chest_reward(screen)
            or _checkin_panel(screen) or _reserve_popup(screen)):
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
    if _task_page(screen) and not _checkin_panel(screen) and not _reserve_popup(screen):
        return _button(screen, AD_TITLE, (.05, .63), (.16, .88))
    return None


def _ad_entry(screen: Screen) -> Line | None:
    if (row := _ad_row(screen)) is not None:
        return _button(screen, r"领福利", (.70, .97), (row.y - .028, row.y + .047))
    return None


def _ad_progress(screen: Screen) -> tuple[int, int] | None:
    row = _ad_row(screen)
    if row is None:
        return None
    counts = {(int(match[1]), int(match[2])) for line in screen.lines
              if .05 <= line.x < .68 and row.y <= line.y <= row.y + .048
              if (match := re.search(r"已完成(\d{1,3})/(\d{1,3})(?!\d)", _text(line)))}
    if len(counts) == 1:
        done, total = counts.pop()
        if 0 <= done <= total and total > 0:
            return done, total
    return None


def _same_ad_entry(before: Screen, page: Screen) -> Line | None:
    """Retry only while the very same task remains available, with unchanged evidence."""
    if (_ad_badge(page)[0] or _offer_title(page) or _ad_receipt(page)
            or _dismissible_popup(page) or _chest_reward(page)):
        return None
    old, new = _ad_progress(before), _ad_progress(page)
    balance, now = _coins(before), _coins(page)
    if balance is not None and now is not None and balance != now:
        return None
    if old is not None:
        if new != old or old[0] >= old[1]:
            return None
    else:
        original, current = _ad_row(before), _ad_row(page)
        if (new is not None or balance is None or now != balance or original is None or current is None
                or _text(original) != _text(current)):
            return None
    return _ad_entry(page)


class _AdBoardCheck:
    """Distinguish a missed entry tap from a return after the ad started."""

    def __init__(self, entry: Screen | None, *, can_retry: bool):
        self.entry = entry
        self.can_retry = can_retry
        self.balance = _coins(entry) if entry is not None else None
        self.progress = _ad_progress(entry) if entry is not None else None
        self.since: float | None = None
        self.previous: Screen | None = None

    def observe(self, board: Screen | None) -> str | None:
        if board is None:
            # 广告、弹窗或未知页一旦出现，即使又回到列表也不再补点。
            self.can_retry = False
            self.since = self.previous = None
            return None
        previous, self.previous = self.previous, board
        if self.since is None:
            self.since = time.monotonic()
        elapsed = time.monotonic() - self.since
        if self.entry is not None:
            before, after = self.progress, _ad_progress(board)
            balance = _coins(board)
            if self.balance is not None and balance is not None and balance != self.balance:
                self.can_retry = False
            if before and after and before != after:
                self.can_retry = False
                if (previous and after == _ad_progress(previous)
                        and after[1] == before[1] and after[0] > before[0]):
                    return f"已返回赚钱页，广告进度从 {before[0]}/{before[1]} 增至 {after[0]}/{after[1]}，复核余额"
            if self.can_retry and elapsed >= 5 and previous and _same_ad_entry(self.entry, previous):
                if button := _same_ad_entry(self.entry, board):
                    raise AdNotStarted(board, button)
        if elapsed >= 10:
            raise TaskError("已返回赚钱页，未确认广告领取或进度增加，不重复点击")
        return None


def _visible_ad_entry(screen: Screen) -> Line | None:
    if _checkin_panel(screen) or _reserve_popup(screen):
        return None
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


OFFER_CONTINUE = r"看视频再得[+\d,]*金[币市]"


def _offer_continue(screen: Screen) -> Line | None:
    return _button(screen, OFFER_CONTINUE, (.25, .75), (.48, .72))


def _offer_title(screen: Screen) -> Line | None:
    if (title := _button(screen, r"再看(?:一|1)个视频额外获得", (.28, .72), (.30, .52))) is not None:
        return title
    if _button(screen, "坚持退出", (.32, .68), (.51, .75)) is None:
        return None
    if _offer_continue(screen) is None and _button(screen, "领取奖励", (.32, .68), (.51, .75)) is None:
        return None
    hits = [line for line in screen.lines if .28 <= line.x <= .72 and .30 <= line.y <= .52
            and re.search(r"(?:恭喜|喜)?已获得", _text(line))]
    return hits[0] if len(hits) == 1 else None


def _offer_amount(screen: Screen) -> int | None:
    title = _offer_title(screen)
    if title is None:
        return None
    pattern = r"\+?([0-9]{1,7}|[0-9]{1,3}(?:,[0-9]{3})+)金[币市]"
    top, bottom = title.max_y, title.y + .115

    def amounts(lines: list[Line]) -> list[int]:
        return [int(match[1].replace(",", "")) for line in lines
                if .32 <= line.x <= .68 and top < line.y < bottom
                and (match := re.fullmatch(pattern, _text(line)))]

    found = amounts(screen.lines)
    if not found and screen.png:
        bounds = (round(.26 * screen.width), round(top * screen.height),
                  round(.74 * screen.width), round(bottom * screen.height))
        found = amounts(ocr.read_crop(screen, bounds))
    shown = found[0] if len(found) == 1 else None
    button = _offer_continue(screen)
    quoted = None
    if button is not None and (match := re.search(r"([0-9]{1,7}|[0-9]{1,3}(?:,[0-9]{3})+)金[币市]", _text(button))):
        quoted = int(match[1].replace(",", ""))
    # 大号金额可能是刚领到的金币，续看报价以按钮上的这一次为准。
    return quoted if quoted is not None else shown


def _offer_action(screen: Screen, amount: int) -> Line | None:
    if _offer_amount(screen) != amount:
        return None
    if amount < 100:
        return _button(screen, "坚持退出", (.32, .68), (.51, .75))
    return _button(screen, "领取奖励", (.32, .68), (.51, .75)) or _offer_continue(screen)


def _ad_receipt(screen: Screen) -> bool:
    return any(.25 <= line.x <= .75 and .26 <= line.y <= .55 and
               re.search(r"看广告已累计获得|恭喜(?:已)?累计(?:获得|获取)(?:奖励|金币|[\d+])", _text(line))
               for line in screen.lines)


def _receive_ad(screen: Screen) -> Line | None:
    if not _ad_receipt(screen):
        return None
    return _button(screen, r"评价并(?:收下(?:金币|奖励)?|关闭)|开心收下|收下金币", (.25, .75), (.42, .78))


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


def _reserve_done_text(screen: Screen) -> str | None:
    for line in screen.lines:
        if RESERVE_DONE.search(_text(line)):
            return _text(line)
    if _reserve_page(screen):
        for line in screen.lines:
            if .25 <= line.x <= .75 and .30 <= line.y <= .74 and re.fullmatch(
                    r"已预约,?建议开启日历提醒|预约成功", _text(line)):
                return _text(line)
    return None


def _reserve_page(screen: Screen) -> bool:
    return _button(screen, r"天天预约领金[币市]", (.15, .85), (.02, .22)) is not None


def _reserve_video(screen: Screen) -> Line | None:
    if not _reserve_page(screen) or _reserve_done_text(screen):
        return None
    return _button(screen, r"看视频领\d{1,6}金[币市]", (.30, .70), (.40, .78))


def _reserve_receipt(screen: Screen) -> Line | None:
    return _button(screen, r"恭喜获得预约奖励", (.30, .70), (.15, .42))


def _reserve_bonus(screen: Screen) -> Line | None:
    if _reserve_receipt(screen):
        button = _button(screen, r"看视频再领\d{1,6}金[币市]", (.30, .70), (.42, .78))
        if button and int(re.search(r"\d+", _text(button))[0]) >= 100:
            return button
    return None


def _reserve_close(screen: Screen) -> Line | None:
    if not _reserve_receipt(screen) or _reserve_bonus(screen):
        return None
    return _button(screen, AD_CLOSE_GLYPH, (.45, .55), (.74, .87)) or _bright_cross(screen, .74, .87)


def _reserve_row(screen: Screen) -> Line | None:
    if _task_page(screen) and not _reserve_page(screen) and not _checkin_panel(screen):
        return _button(screen, r"限时预约领金[币市].*", (.05, .72), (.12, .88))
    return None


def _reserve_ready(screen: Screen) -> tuple[Line, str] | None:
    row = _reserve_row(screen)
    if row is None or _reserve_done_text(screen) is not None:
        return None
    detail = next((_text(line) for line in screen.lines
                   if .04 <= line.x <= .74 and row.y - .02 <= line.y <= row.y + .08
                   and RESERVE_READY.search(_text(line))), None)
    button = _button(screen, r"去预约", (.70, .97), (max(.14, row.y - .05), min(.84, row.y + .07)))
    if detail is None or button is None:
        return None
    return button, detail


def _reserve_now(screen: Screen) -> Line | None:
    if not _reserve_page(screen) or _reserve_done_text(screen) or _reserve_receipt(screen):
        return None
    return _button(screen, r"立即预约|继续预约", (.20, .80), (.28, .88))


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


def _live_reward_card(screen: Screen) -> bool:
    texts = [_text(line) for line in screen.lines]
    return any("直播间观看时长计入奖励" in text for text in texts) or (
        any("点击进入直播间" in text for text in texts) and any(text == "进入直播" for text in texts))


def _resume_watch(screen: Screen) -> Line | None:
    if not any(re.search(r"再看\d+秒可领奖励", _text(line)) for line in screen.lines):
        return None
    return _button(screen, "继续观看", (.32, .68), (.45, .62))


def _visual_ad_close(screen: Screen) -> Line | None:
    icon = _ad_live_icon(screen)
    if icon is None:
        return None
    width = max(icon.w, 24 / screen.width)
    height = max(icon.h, 24 / screen.height)
    return Line("关闭广告", icon.x, icon.y, width, height)


def _ad_close(screen: Screen) -> Line | None:
    badge, seconds = _ad_badge(screen)
    if badge is None or seconds is not None:
        return None
    text = _text(badge)
    if re.fullmatch(rf"领取成功(?:{AD_CLOSE_GLYPH}|[^\d秒]{{1,3}})", text):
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

    def _in_live(self) -> bool:
        try:
            foreground = self.adb.foreground()
        except (AdbError, AttributeError, OSError, subprocess.SubprocessError):
            return False
        return foreground.partition("/")[0] == PACKAGE and (
            "LivePlayer" in foreground or "live.plugin" in foreground)

    def _in_ad(self) -> bool:
        try:
            foreground = self.adb.foreground()
        except (AdbError, AttributeError, OSError, subprocess.SubprocessError):
            return False
        return foreground.partition("/")[0] == PACKAGE and (
            self._in_live() or "excitingvideo" in foreground.lower())

    def _capture(self, package: str = PACKAGE) -> Screen:
        def read() -> Screen:
            foreground = self.adb.foreground()
            if foreground.partition("/")[0] != package:
                raise ForegroundChanged("目标应用已离开前台，保留当前画面")
            return ocr.capture(self.adb)

        return read_after_interruption(self.profile, read, (AdbTransportError, ocr.OcrError, subprocess.TimeoutExpired))

    def _same_video_button(self, first: tuple[float, ...], second: tuple[float, ...]) -> bool:
        """看视频按钮的文字宽度会变，只要求中心位置稳定。"""
        return (abs((first[0] + first[2]) / 2 - (second[0] + second[2]) / 2) <= 12
                and abs((first[1] + first[3]) / 2 - (second[1] + second[3]) / 2) <= 8)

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
        matches = (self._same_video_button if locate in (_chest_video, _signin_video)
                   else self.profile.same_bounds)
        fresh = confirm_stable(self.profile, screen, lambda: self._capture(package), locate_bounds,
                               matches=matches)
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
        if self.task == TASKS["read"] and _surprise_popup(screen) is not None:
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
        previous: tasklist.Fingerprint = {}
        stationary = 0
        for attempt in range(11):
            if not _task_page(page):
                page = self.read()
                if not _task_page(page):
                    raise TaskError("置顶时离开赚钱任务页，停止滑动")
            if (summary := _top_summary(page)) is not None:
                return summary
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in page.lines)
            stationary = stationary + 1 if tasklist.same_position(previous, current) else 0
            if stationary and _top_shortcuts(page):
                self.say("收益区未读到，已通过顶部快捷任务排列和滚动位置确认置顶")
                return page
            if stationary >= 2 or attempt == 10:
                break
            previous = current
            self._scroll(page, down=False)
            page = self.read()
        raise TaskError("未确认赚钱任务页顶部，未读到现金收益或金币余额，保留当前画面")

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

    def ad_entry(self, screen: Screen, *, optional: bool = False) -> Screen | None:
        previous: tasklist.Fingerprint = {}
        for _ in range(12):
            row = _ad_row(screen)
            if row is not None:
                if _ad_entry(screen) is not None:
                    return screen
                if _button(screen, r"[0-9]{1,2}[:：][0-9]{2}|明日再来|已完成", (.70, .97), (row.y - .028, row.y + .047)):
                    self.say("看广告当前冷却或已完成")
                    return None
            focused = tasklist.focused_ocr(screen) if _task_page(screen) else None
            if focused is not None and _ad_entry(focused) is not None:
                return focused
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)
            if tasklist.same_position(previous, current):
                break
            previous = current
            self._scroll(screen, down=True)
            screen = self.read()
        if optional and _task_page(screen):
            self.say("本轮未确认「看广告赚钱」入口，稍后复查")
            return None
        raise TaskError("未找到看广告赚钱对应的「领福利」按钮")

    def _run_ad(self, page: Screen) -> tuple[Screen, str]:
        entry = self.ad_entry(page)
        if entry is None:
            return self.read(), "skipped"
        self._tap(entry, _visible_ad_entry)
        retried = False
        while True:
            try:
                return self.watch_ad(entry=entry), "complete"
            except AdNotStarted as error:
                if retried:
                    self.say("重试后仍停在原任务行，广告未启动，本次跳过", level="warn")
                    return error.page, "skipped"
                self.say("「领福利」后仍在原任务行，进度未变，滚动后重新定位一次")
                self._scroll(error.page, down=error.button.y >= .52, distance=(.16, .19))
                fresh = self.read()
                if not self._try_ad_action(fresh, lambda screen: _same_ad_entry(entry, screen)):
                    # 入口可能延迟生效，先核对当前画面，不再补点。
                    return self.watch_ad(entry=entry, initial=fresh), "complete"
                retried = True

    def watch_ad(self, *, done: Callable[[Screen], bool] | None = None,
                 source: Callable[[], Screen] | None = None, entry: Screen | None = None,
                 initial: Screen | None = None) -> Screen:
        finished = done or (lambda screen: _task_page(screen) and not _chest_reward(screen))
        read = source or self.read
        continuing = False
        while True:
            # 续看时的列表进度可能来自上一段，不能当成本段结算依据。
            check = None
            if entry is not None:
                check = _AdBoardCheck(None if continuing else entry, can_retry=not continuing and initial is None)
            result = self._watch_one_ad(read, finished, continuing, check, initial)
            if result is not None:
                return result
            continuing = True
            initial = None

    def _watch_one_ad(self, read: Callable[[], Screen], finished: Callable[[Screen], bool],
                      awaiting_timer: bool, check: _AdBoardCheck | None, initial: Screen | None) -> Screen | None:
        """每段独立计时。仅在已点击续看时返回 None，下一段先等新倒计时。"""
        deadline = time.monotonic() + 130
        receipt_seen = backed = declined = collected = live_backed = False
        live_misses = 0
        ad_seen = initial is not None and (
            _ad_badge(initial)[0] is not None or _live_reward_card(initial) or _visual_ad_close(initial) is not None)
        with progress.ad_countdown(progress.APP_TOUTIAO, self.task, 130) as observe:
            while time.monotonic() < deadline:
                screen, initial = initial or read(), None
                if self.task == CHECKIN_LABEL and _checkin_done(screen):
                    return screen
                if self._in_live():
                    ad_seen = True
                    self.say("广告进入直播间，关闭直播")
                    if _ad_live_icon(screen) is not None:
                        live_misses = 0
                        try:
                            self._tap(screen, _ad_live_icon)
                        except UnstableTarget:
                            self.say("直播关闭键位置暂未确认，重新检查")
                    else:
                        live_misses += 1
                        if live_misses >= 4 and not live_backed:
                            if self.adb.foreground().partition("/")[0] != PACKAGE:
                                raise TaskError("目标应用已离开前台，保留当前画面")
                            self.say("直播间关闭键未确认，按返回键")
                            self.adb.key("KEYCODE_BACK")
                            live_backed = True
                    awaiting_timer = False
                    time.sleep(self.profile.poll_delay())
                    continue
                if _resume_watch(screen) is not None:
                    self.say("广告还没看完，继续观看")
                    self._try_ad_action(screen, _resume_watch)
                    time.sleep(self.profile.poll_delay())
                    continue
                badge, seconds = _ad_badge(screen)
                offer, receipt = _offer_title(screen), _ad_receipt(screen)
                region = screen
                if seconds is None and not (offer or receipt):
                    region = _ad_region(screen)
                    cropped_badge, seconds = _ad_badge(region)
                    badge = cropped_badge or badge
                if check is not None and not receipt_seen:
                    on_board = not (badge or receipt or offer) and finished(screen)
                    if message := check.observe(screen if on_board else None):
                        self.say(message)
                        return screen
                if seconds is not None:
                    awaiting_timer = False
                    ad_seen = True
                    observe(seconds)
                elif awaiting_timer:
                    # 旧弹窗及其背后的「领取成功」可能仍在屏幕上，不能重复操作。
                    pass
                elif receipt:
                    if not collected and self._try_ad_action(screen, _receive_ad):
                        receipt_seen = collected = True
                elif offer:
                    if not (declined or collected) and (receipt_seen or badge is not None):
                        amount = _offer_amount(screen)
                        if amount is not None and self._try_ad_action(screen, lambda page: _offer_action(page, amount)):
                            self.say(f"续看可得 {amount} 金币，{'继续观看' if amount >= 100 else '低于 100，结束续看'}")
                            if amount >= 100:
                                return None
                            receipt_seen = declined = True
                elif badge is not None:
                    if not receipt_seen:
                        receipt_seen = True
                        ad_seen = True
                        self.say("广告倒计时结束，已识别领取成功")
                        self._close_ad(screen, region)
                    elif not backed and offer is None:
                        if self.adb.foreground().partition("/")[0] != PACKAGE:
                            raise TaskError("目标应用已离开前台，保留当前画面")
                        self.say("结算页仍显示领取成功，按返回键回到任务页")
                        self.adb.key("KEYCODE_BACK")
                        backed = True
                elif _live_reward_card(screen) and _visual_ad_close(screen) is not None:
                    if not receipt_seen:
                        receipt_seen = True
                        self.say("广告结束，已确认关闭键")
                    self._try_ad_action(screen, _visual_ad_close)
                elif receipt_seen and finished(screen):
                    return screen
                time.sleep(self.profile.poll_delay())
        if awaiting_timer:
            raise TaskError("续看后未确认新广告倒计时，保留当前画面")
        if receipt_seen:
            raise TaskError("广告已领取成功，未确认返回赚钱任务页，保留当前画面")
        raise TaskError("未确认广告领取成功或返回赚钱任务页，保留当前画面")

    def _try_ad_action(self, screen: Screen, locate: Locator) -> bool:
        target = locate(screen)
        if target is None:
            return False
        try:
            self._tap(screen, locate)
        except UnstableTarget:
            # 只有点击前的定位失败可重读；传输异常不能重放输入。
            self.say(f"「{target.text}」位置暂未确认，重新检查结算页")
            return False
        return True

    def _close_ad(self, screen: Screen, region: Screen) -> None:
        close = _ad_close(region)
        if close is None:
            return

        def locate(page: Screen) -> Line | None:
            return close if page is screen else _ad_close(_ad_region(page))

        self._try_ad_action(screen, locate)

    def _finish_checkin(self, page: Screen) -> Screen:
        if _checkin_done(page):
            self.say("签到奖励领取成功，确认关闭签到面板")
            if not _checkin_ok(page):
                page = self.wait_for(lambda p: bool(_checkin_ok(p)), "签到成功，未确认「好的」按钮", timeout=6)
            self._tap(page, _checkin_ok)
            page = self.wait_for(lambda frame: not _checkin_panel(frame) and
                                 (_task_page(frame) or _feed_page(frame)), "签到面板未关闭，保留当前画面")
        return self._reach_task_page(page)

    def run(self, key: str, page: Screen) -> tuple[Screen, str]:
        if key == "check-in":
            if _checkin_video(page) is None:
                page = self.wait_for(lambda frame: _checkin_video(frame) is not None,
                                     "签到弹窗未确认唯一的「看视频领金币」按钮，保留当前画面", timeout=8)
            self._tap(page, _checkin_video)
            page = self.watch_ad(done=lambda frame: not _checkin_title(frame)
                                 and (_task_page(frame) or _feed_page(frame)))
            return self._finish_checkin(page), "complete"
        if key == "checkin":
            return self._run_checkin(page)
        if key == "chest":
            if _chest_video(page) is None:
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
                page = self.wait_for(lambda screen: _chest_video(screen) is not None,
                                     "未确认宝箱奖励的看视频按钮")
            try:
                self._tap(page, _chest_video)
            except UnstableTarget:
                page = self.wait_for(lambda screen: _chest_video(screen) is not None,
                                     "未确认宝箱奖励的看视频按钮")
                self._tap(page, _chest_video)
        elif key == "read":
            return self._run_read(page)
        elif key == "reserve":
            return self._run_reserve(page)
        elif key == "search":
            return self._run_search(page)
        elif key == "ad":
            return self._run_ad(page)
        else:
            raise TaskError(f"未知的单项任务 {key}")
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
        saw_candidate = False
        for attempt in range(13):
            if not _task_page(screen):
                raise TaskError("查找阅读任务时已离开赚钱任务页，保留当前画面")
            page = _read_task_page(screen)
            row = _read_row(page)
            if allow_done and row is not None:
                return page
            if _read_done(page):
                self.say("看头条赚金币当前已完成")
                return None
            if _read_entry(page) is not None:
                return page
            saw_candidate = saw_candidate or row is not None or any(
                re.search(READ_TITLE, _text(line)) or re.fullmatch(READ_BUTTON, _text(line))
                for line in (*screen.lines, *page.lines)
            )
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)
            stationary = stationary + 1 if tasklist.same_position(previous, current) else 0
            if stationary >= 2:
                footer = (_button(screen, TASK_LIST_FOOTER, (.24, .76), (.58, .90))
                          or _button(page, TASK_LIST_FOOTER, (.24, .76), (.58, .90)))
                if not saw_candidate and footer is not None and not allow_done:
                    self.say("已扫描至活动规则，当前没有「看头条赚金币」，跳过")
                    return None
                break
            previous = current
            if attempt < 12:
                self._scroll(screen, down=row is None or row.y >= .18, distance=(.17, .23))
                screen = self.read()
        if saw_candidate:
            raise TaskError("未找到看头条赚金币对应的「去阅读」或「去翻倍」按钮")
        if allow_done:
            raise TaskError("回到赚钱页后未再看到「看头条赚金币」")
        raise TaskError("未确认阅读任务列表已扫描到底，保留当前画面")

    def _capture_or_reopen(self) -> Screen:
        if self.adb.foreground().partition("/")[0] != PACKAGE:
            self.say("已回到主页，重新打开今日头条")
            self.open()
        return self._capture()

    def _reach_task_page(self, page: Screen) -> Screen:
        """没有底部「赚钱」时按返回；退到主页后重新打开今日头条。"""
        for _ in range(6):
            if _task_page(page) or (self.task == TASKS["full"] and _checkin_panel(page)):
                return page
            if _money_tab(page) is not None:
                self._tap(page, _money_tab)
                if self.task == TASKS["full"]:
                    return self.wait_for(lambda p: _task_page(p) or _checkin_panel(p) or bool(_reserve_popup(p)),
                                         "未确认回到赚钱任务页")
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

    def _find_reserve(self, screen: Screen) -> Screen | None:
        previous: tasklist.Fingerprint = {}
        stationary = 0
        saw = False
        for attempt in range(13):
            if not _task_page(screen):
                raise TaskError("查找预约任务时已离开赚钱任务页，保留当前画面")
            if _reserve_done_text(screen) or _reserve_ready(screen) or _reserve_claim(screen):
                return screen
            saw = saw or _reserve_row(screen) is not None
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)
            stationary = stationary + 1 if tasklist.same_position(previous, current) else 0
            if stationary >= 2:
                footer = _button(screen, TASK_LIST_FOOTER, (.24, .76), (.58, .90))
                if not saw and footer is not None:
                    return None
                break
            previous = current
            if attempt < 12:
                anchor = _reserve_row(screen)
                self._scroll(screen, down=anchor is None or anchor.y >= .18, distance=(.17, .23))
                screen = self.read()
        if saw:
            raise TaskError("已识别限时预约领金币，未能核对「去预约」或预约倒计时")
        raise TaskError("未确认预约任务列表已扫描到底，保留当前画面")

    def _claim_reservation(self, page: Screen) -> Screen:
        """先结清昨天的预约。只在定位失败且尚未下发点击时复查。"""
        if _reserve_claim(page):
            self._tap(page, _reserve_claim)
            page = self.wait_for(lambda p: bool(_reserve_video(p) or _reserve_receipt(p) or _reserve_done_text(p)),
                                 "未确认昨日预约奖励页面")
        if _reserve_video(page):
            for _ in range(3):
                if self._try_ad_action(page, _reserve_video):
                    page = self.watch_ad(done=lambda p: bool(_reserve_receipt(p) or _reserve_page(p) or _task_page(p)))
                    break
                page = self.read()
            else:
                raise TaskError("未确认预约视频按钮位置，保留当前画面")
            if not _reserve_receipt(page) and not _reserve_done_text(page):
                page = self.wait_for(lambda p: bool(_reserve_receipt(p) or _reserve_done_text(p)),
                                     "未确认预约奖励回执")
        while _reserve_receipt(page):
            if not _reserve_bonus(page):
                self.say("已收到预约奖励，无明确的 100 金币以上续看，关闭回执")
                self._tap(page, _reserve_close)
                return self.wait_for(lambda p: bool(_reserve_now(p) or _reserve_done_text(p)),
                                     "未确认继续预约入口")
            self._tap(page, _reserve_bonus)
            page = self.watch_ad(done=lambda p: bool(_reserve_receipt(p) or _reserve_done_text(p) or _reserve_now(p)))
        return page

    def _run_reserve(self, page: Screen) -> tuple[Screen, str]:
        if not (_reserve_page(page) or _reserve_popup(page) or _reserve_receipt(page)):
            page = self._find_reserve(page)
        if page is None:
            self.say("赚钱任务列表里没有「限时预约领金币」")
            return self.top(self.read()), "skipped"
        if _reserve_claim(page) or _reserve_video(page) or _reserve_receipt(page):
            page = self._claim_reservation(page)
            return self._book_reservation(page)
        if _reserve_page(page) or _reserve_done_text(page):
            return self._book_reservation(page)
        ready = _reserve_ready(page)
        if ready is None:
            raise TaskError("未读到「今日预约，明日额外获得」和「去预约」")
        self.say(f"开始前：{ready[1]}")
        self._tap(page, lambda screen: (_reserve_ready(screen) or (None,))[0])
        page = self._wait(lambda screen: _reserve_page(screen) or _reserve_done_text(screen) is not None,
                          "点击「去预约」后未进入「天天预约领金币」", look=True)
        return self._book_reservation(page)

    def _book_reservation(self, page: Screen) -> tuple[Screen, str]:
        if (done := _reserve_done_text(page)):
            self.say(f"今日已预约：{done}")
            return self._reach_task_page(page), "skipped"
        if _reserve_now(page) is None:
            raise TaskError("天天预约领金币页未确认「立即预约」或「继续预约」")
        self._tap(page, _reserve_now)
        page = self._wait(lambda screen: _reserve_done_text(screen) is not None,
                          "点击预约后未确认预约成功或倒计时", look=True, timeout=20)
        self.say(f"预约完成：{_reserve_done_text(page)}")
        return self._reach_task_page(page), "complete"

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

    def _find_checkin(self, screen: Screen) -> Screen | None:
        previous: tasklist.Fingerprint = {}
        stationary = 0
        saw = False
        for attempt in range(13):
            if not _task_page(screen):
                raise TaskError("查找签到任务时已离开赚钱任务页，保留当前画面")
            if _checkin_entry(screen) is not None or _checkin_row_done(screen):
                return screen
            saw = saw or _checkin_row(screen) is not None
            current = tasklist.fingerprint((line.text, line.x, line.y) for line in screen.lines)
            stationary = stationary + 1 if tasklist.same_position(previous, current) else 0
            if stationary >= 2:
                footer = _button(screen, TASK_LIST_FOOTER, (.24, .76), (.58, .90))
                if not saw and footer is not None:
                    return None
                break
            previous = current
            if attempt < 12:
                anchor = _checkin_row(screen)
                self._scroll(screen, down=anchor is None or anchor.y >= .18, distance=(.17, .23))
                screen = self.read()
        if saw:
            raise TaskError("已识别签到领金币，未能核对「去签到」或「明日再来」")
        raise TaskError("未确认签到任务列表已扫描到底，保留当前画面")

    def _run_checkin(self, page: Screen) -> tuple[Screen, str]:
        if _signin_video(page) is None and not self._in_ad():
            found = self._find_checkin(page)
            if found is None:
                self.say("本轮未显示签到领金币，跳过")
                return page, "skipped"
            page = found
            if _checkin_row_done(page):
                self.say("今日已签到")
                return page, "skipped"
            if _checkin_entry(page) is None:
                raise TaskError("未确认签到领金币的「去签到」按钮")
            self._tap(page, _checkin_entry)
            page = self.wait_for(lambda frame: _signin_video(frame) is not None or _checkin_row_done(frame),
                                 "点击去签到后未确认看视频按钮", timeout=8)
            if _signin_video(page) is None:
                return page, "complete" if _checkin_row_done(page) else "unconfirmed"
        for _ in range(6):
            if _signin_video(page) is not None:
                try:
                    self._tap(page, _signin_video)
                except UnstableTarget:
                    page = self.wait_for(lambda frame: _signin_video(frame) is not None,
                                         "未确认签到的看视频按钮")
                    self._tap(page, _signin_video)
            page = self.watch_ad(done=lambda frame: _signin_video(frame) is not None or (
                _task_page(frame) and not _signin_reward(frame) and _offer_title(frame) is None))
            if _signin_video(page) is None:
                break
        if _task_page(page) and not _signin_reward(page):
            found = self._find_checkin(page)
            if found is not None and _checkin_row_done(found):
                return found, "complete"
            if found is not None and _checkin_entry(found) is not None:
                return found, "unconfirmed"
            return page, "complete"
        raise TaskError("签到看视频后未确认回到赚钱任务页，保留当前画面")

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

    def _in_app(self) -> bool:
        return self.adb.foreground().partition("/")[0] == PACKAGE

    def _return_to_app(self) -> bool:
        """搜索结果有时会跳到别的应用。先返回，仍不在今日头条再重新打开。"""
        if self._in_app():
            return True
        self.say("搜索时离开了今日头条，返回应用")
        self.adb.key("KEYCODE_BACK")
        time.sleep(self.profile.post_tap(quick=True))
        if self._in_app():
            return True
        self.open()
        return self._in_app()

    def _capture_search(self) -> Screen:
        if not self._return_to_app():
            raise TaskError("目标应用已离开前台，保留当前画面")
        try:
            return self._capture()
        except ForegroundChanged:
            if not self._return_to_app():
                raise
            return self._capture()

    def _scroll_search(self, screen: Screen, *, down: bool) -> None:
        if not self._return_to_app():
            raise TaskError("目标应用已离开前台，保留当前画面")
        if _task_page(screen) or _feed_page(screen):
            return
        swipe = self.profile.swipe(screen.width, screen.height, down=down, area=(.28, .24, .72, .78),
                                   distance=(.22, .34))
        self.adb.swipe(*swipe)
        self.say("向上回看搜索结果" if not down else "向下浏览搜索结果")
        time.sleep(self.profile.swipe_pause())

    def _browse_search(self, page: Screen) -> Screen:
        """右下角倒计时偶尔会漏识。漏识时按上次读到的秒数继续浏览，到点再返回。"""
        deadline = time.monotonic() + 120
        reported = None
        remain = None
        remain_at = None
        blind = 0
        down = True

        def finished(screen: Screen) -> bool:
            if remain is None or remain_at is None:
                return False
            if _task_page(screen):
                return True
            seconds = _search_countdown(screen)
            if seconds == 0:
                return True
            return seconds is None and time.monotonic() - remain_at >= remain

        while time.monotonic() < deadline:
            if _task_page(page):
                return page
            seconds = _search_countdown(page)
            if seconds == 0 and remain is None:
                seconds = None
            if seconds == 0 or (seconds is None and finished(page)):
                self.say("搜索倒计时结束")
                time.sleep(1.6)
                return page
            if seconds is not None:
                blind = 0
                if seconds != reported:
                    self.say(f"搜索倒计时还剩 {seconds} 秒")
                    reported = seconds
                if remain is None or seconds < remain:
                    remain = seconds
                    remain_at = time.monotonic()
            elif remain is not None:
                again = self._capture_search()
                if finished(again):
                    self.say("搜索倒计时结束")
                    time.sleep(1.6)
                    return again
                fresh = _search_countdown(again)
                if fresh is not None and (remain is None or fresh < remain):
                    page = again
                    continue
                page = again
            else:
                blind += 1
                if blind == 4:
                    corner = [f"{_text(line)}({line.x:.2f},{line.y:.2f})" for line in page.lines
                              if line.x >= .62 and line.y >= .55]
                    self.say("未读到右下角倒计时：" + ("、".join(corner[:8]) or "该区域没有文字"))
            self._scroll_search(page, down=down)
            down = not down
            page = self._capture_search()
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

    def _auto_item(self, key: str, page: Screen, before: int | None) -> str:
        self.task = CHECKIN_LABEL if key == "check-in" else TASKS[key]
        record = earnings.start(APP, self.task, before, task_key=key, serial=self.adb.serial)
        after, status = None, "unconfirmed"
        try:
            page, result = self.run(key, page)
            after = self.settled_coins(page, result)
            status = result
            if status == "unconfirmed":
                raise TaskError(f"「{self.task}」未确认完成，保留当前画面")
            return status
        finally:
            record.finish(after, status)
            self.task = TASKS["full"]

    def run_full_auto(self) -> None:
        self.say("有签到弹窗时先看视频签到，按开宝箱、看广告、限时预约的顺序巡检")
        reserved_on = signed_on = None
        index = 0
        ran = False
        while True:
            if index == len(FULL_AUTO_ORDER):
                if not ran:
                    progress.wait(progress.APP_TOUTIAO, self.task, "等待复查任务", FULL_AUTO_GAP)
                index, ran = 0, False
            key = FULL_AUTO_ORDER[index]
            if key == "reserve" and reserved_on == date.today():
                index += 1
                continue
            screen_power.prepare_task(lambda cmd: self.adb.run("shell", cmd, timeout=10), self.say)
            self.open()
            page = self.read()
            if (_ad_badge(page)[0] or _offer_title(page) or _ad_receipt(page) or self._in_ad()
                    or _live_reward_card(page)):
                self.say("先处理上次未结束的广告")
                self.watch_ad(initial=page)
                progress.wait(progress.APP_TOUTIAO, self.task, "等待下一项任务", FULL_AUTO_GAP)
                continue
            if not (_chest_video(page) is not None or _checkin_panel(page) or _reserve_popup(page)
                    or _reserve_page(page)):
                page = self._reach_task_page(page)
                if not (_checkin_panel(page) or _reserve_popup(page) or _chest_video(page) is not None):
                    page = self.top(page)
            before = _coins(page)
            today = date.today()
            # 弹窗可能覆盖任务列表。结清弹窗后仍从被打断的任务继续。
            if _checkin_done(page):
                self._finish_checkin(page)
                signed_on = today
                continue
            if _checkin_title(page):
                if signed_on == today:
                    raise TaskError("签到已完成，仍显示签到弹窗，保留当前画面")
                key = "check-in"
            elif _chest_video(page) is not None:
                self.say("宝箱奖励还在，先看视频再领")
                key = "chest"
            elif _reserve_popup(page) or _reserve_page(page):
                if reserved_on == today and not _reserve_done_text(page):
                    raise TaskError("已确认今日预约，不重复领取或预约，保留当前画面")
                key = "reserve"
            else:
                index += 1
                if key == "chest":
                    chest, cooling = _chest_state(page)
                    if not chest:
                        self.say("宝箱冷却中" if cooling else "暂未确认可开的宝箱，本轮跳过")
                        continue
                elif key == "ad":
                    page = self.ad_entry(page, optional=True)
                    if page is None:
                        continue
                else:
                    page = self._find_reserve(page)
                    if page is None:
                        self.say("本轮未显示限时预约，稍后复查")
                        continue
                    if _reserve_done_text(page):
                        self.say("今日已预约，今天不再重复预约")
                        reserved_on = today
                        continue
            status = self._auto_item(key, page, before)
            if key == "check-in" and status == "complete":
                signed_on = today
            if key == "reserve" and status == "complete":
                reserved_on = today
            ran = True
            progress.wait(progress.APP_TOUTIAO, self.task, "等待下一项任务", FULL_AUTO_GAP)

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
    parser = argparse.ArgumentParser(description="今日头条支持" + "、".join(TASKS.values()))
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
        if args.task == "full":
            runner.run_full_auto()
            status = "complete"
            return 0
        screen_power.prepare_task(lambda cmd: adb.run("shell", cmd, timeout=10), runner.say)
        runner.open()
        page = runner.read()
        badge, seconds = _ad_badge(page)
        pending_offer = _offer_title(page) is not None and badge is not None and seconds is None
        if args.task in {"chest", "ad", "checkin"} and (
                _ad_receipt(page) or pending_offer or runner._in_ad() or _live_reward_card(page)):
            runner.say("继续处理上次广告留下的奖励弹窗")
            earning = earnings.start(APP, runner.task, None, task_key=args.task, serial=adb.serial)
            page = runner.watch_ad()
            if args.task == "checkin":
                page, status = runner.run("checkin", page)
            else:
                status = "complete"
        else:
            if (not (args.task == "reserve" and (_reserve_page(page) or _reserve_popup(page)))
                    and not (args.task == "chest" and _chest_video(page) is not None)
                    and not (args.task == "checkin" and _signin_video(page) is not None)):
                page = runner.top(page)
            earning = earnings.start(APP, runner.task, _coins(page), task_key=args.task, serial=adb.serial)
            page, status = runner.run(args.task, page)
        after = runner.settled_coins(page, status)
    except (TaskError, AdbError, ValueError, OSError, subprocess.SubprocessError) as error:
        runner.say(str(error), level="warn")
        status = "unconfirmed"
        # 尚未进入任务时没有待结算的收益，避免因置顶失败再次执行整段导航。
        if earning is not None:
            try:
                if args.task in {"chest", "ad"}:
                    page = runner._capture()
                else:
                    page = runner._reach_task_page(runner._capture_or_reopen())
                if _task_page(page) and not (_offer_title(page) or _ad_receipt(page) or _chest_reward(page)):
                    after = _coins(runner.top(page))
            except (TaskError, AdbError, ValueError, OSError, subprocess.SubprocessError):
                pass
    finally:
        if args.task != "full":
            if earning is None:
                earning = earnings.start(APP, runner.task, None, task_key=args.task, serial=adb.serial)
            earning.finish(after, status)
        logger.close(status=status, exit_code=int(status == "unconfirmed"))
    return int(status == "unconfirmed")
