import io
import subprocess
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from droidfleet import device, log, ocr, progress, screen_power
from droidfleet.apps import douyin, kuaishou, soda_music as soda, toutiao


def png_frame(width=100, height=200):
    buffer = io.BytesIO()
    Image.new('RGB', (width, height), 'white').save(buffer, format='PNG')
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def unlocked_test_phone(monkeypatch):
    # Screen replays must not query a physical phone. Power checks have separate integration tests.
    monkeypatch.setattr(screen_power, "prepare_task", lambda shell, report: None)


@pytest.fixture(autouse=True)
def use_temporary_log(monkeypatch, tmp_path):
    monkeypatch.setenv('DROIDFLEET_LOG_FILE', str(tmp_path / 'run.jsonl'))
    monkeypatch.setattr(log, '_CURRENT', None)
    yield
    log.close()


@pytest.fixture
def recorded_countdowns(monkeypatch):
    seconds = []

    @contextmanager
    def countdown(*args):
        yield seconds.append

    monkeypatch.setattr(progress, 'ad_countdown', countdown)
    return seconds


def toutiao_page(*labels, png=b''):
    return ocr.Screen(png, 1080, 2400, [ocr.Line(text, x, y, .14, .018) for text, x, y in labels])


def test_toutiao_first_signin_uses_video_and_acknowledges_before_chest(monkeypatch, recorded_countdowns):
    board = [('现金收益〉', .17, .12), ('赚钱', .50, .93), ('开宝箱得金币', .85, .85),
             ('看广告赚钱', .21, .69), ('领福利', .80, .70)]
    title = ('今日签到得49金币', .37, .26)
    video = ('看视频领59金币', .63, .61)
    popup = toutiao_page(*board, title, ('直接领取', .28, .61), video, ('金币0', .17, .19))
    done = toutiao_page(*board, ('签到奖励领取成功', .37, .26), ('好的', .50, .61))
    end = toutiao_page(*board, ('金币67', .17, .19))
    assert toutiao._checkin_video(toutiao_page(video)) is None
    assert toutiao._checkin_video(toutiao_page(title, video, video)) is None
    assert toutiao._checkin_video(toutiao_page(title, ('直接领取', .28, .61))) is None
    assert toutiao._checkin_ok(toutiao_page(('好的', .5, .61))) is None
    for panel in (popup, done):
        assert not toutiao._ad_entry(panel) and not toutiao._chest_entry(panel)
    assert toutiao._chest_entry(end)
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.CHECKIN_LABEL)
    frames = iter([toutiao_page(('25秒后可领取奖励', .80, .07)), done, end])
    taps = []
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.run('check-in', popup) == (end, 'complete')
    assert taps == ['看视频领59金币', '好的']
    assert recorded_countdowns == [25]


def test_toutiao_checkin_row_requires_the_same_line_sign_button():
    board = ('做任务领金币', .50, .06)
    ready = toutiao_page(board, ('签到领金币', .21, .49), ('连续签到，奖励更高', .24, .51), ('去签到', .80, .50))
    done = toutiao_page(board, ('签到领金币', .21, .49), ('明日再来', .80, .50))
    other = toutiao_page(board, ('签到领金币', .21, .49), ('去领取', .80, .40), ('去签到', .80, .70))
    popup = toutiao_page(('恭喜获得签到奖励', .50, .29), ('18金币', .50, .35), ('看视频领100金币', .50, .59))
    assert toutiao._checkin_entry(ready).text == '去签到'
    assert toutiao._checkin_row_done(done)
    assert toutiao._checkin_entry(other) is None
    assert toutiao._signin_video(popup).text == '看视频领100金币'
    assert toutiao._signin_video(toutiao_page(('看视频领100金币', .50, .59))) is None


def test_toutiao_checkin_watches_videos_until_the_row_says_come_back_tomorrow(monkeypatch):
    board = ('做任务领金币', .50, .06)
    ready = toutiao_page(board, ('签到领金币', .21, .49), ('去签到', .80, .50), ('金币100', .17, .19))
    popup = toutiao_page(('恭喜获得签到奖励', .50, .29), ('看视频领100金币', .50, .59))
    again = toutiao_page(('恭喜获得签到奖励', .50, .29), ('看视频领80金币', .50, .59))
    end = toutiao_page(board, ('签到领金币', .21, .49), ('明日再来', .80, .50), ('金币268', .17, .19))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['checkin'])
    taps, watches = [], []
    frames = iter((popup, end))
    monkeypatch.setattr(app, '_find_checkin', lambda page: page if page is ready else end)
    monkeypatch.setattr(app, 'wait_for', lambda ready_fn, error, timeout=15: popup)
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, 'watch_ad', lambda **kwargs: watches.append(True) or (again if len(watches) == 1 else end))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.run('checkin', ready) == (end, 'complete')
    assert taps == ['去签到', '看视频领100金币', '看视频领80金币']
    assert watches == [True, True]


def test_toutiao_checkin_skips_when_the_row_already_says_come_back_tomorrow(monkeypatch):
    done = toutiao_page(('做任务领金币', .50, .06), ('签到领金币', .21, .49), ('明日再来', .80, .50))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['checkin'])
    monkeypatch.setattr(app, '_find_checkin', lambda page: page)
    monkeypatch.setattr(app, '_tap', lambda *_: pytest.fail('今日已签到时不能再点'))
    monkeypatch.setattr(app, 'say', lambda *args, ** kwargs: None)
    assert app.run('checkin', done) == (done, 'skipped')


def test_toutiao_reserve_claims_yesterday_and_books_without_calendar(monkeypatch):
    board = ('做任务领金币', .50, .06)
    title = ('天天预约领金币', .50, .13)
    popup = toutiao_page(board, ('昨日已预约，今日可领奖', .50, .56), ('立即领460金币', .50, .52),
                         ('去领取', .50, .62), ('开宝箱得金币', .85, .85))
    row = toutiao_page(board, ('一键领预约金币', .25, .50), ('24点前可一键领取', .25, .52), ('去领取', .80, .51))
    assert toutiao._reserve_claim(row).text == '去领取'
    assert not toutiao._reserve_claim(toutiao_page(board, ('去领取', .8, .51)))
    assert not toutiao._chest_entry(popup)
    video = toutiao_page(title, ('看视频领460金币', .5, .61), ('直接领450金币', .5, .68))
    receipt = toutiao_page(title, ('恭喜获得预约奖励', .5, .23), ('看视频再领18金币', .5, .69),
                           ('×', .5, .80), ('继续预约', .5, .61))
    assert not toutiao._reserve_now(receipt)
    book = toutiao_page(title, ('继续预约', .5, .61))
    booked = toutiao_page(title, ('已预约，建议开启日历提醒', .5, .61), ('预约成功', .5, .42),
                          ('开启日历提醒', .5, .52))
    end = toutiao_page(board, ('已预约，14：09：57后可一键领取', .3, .52))
    app = toutiao.Toutiao(SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/Main',
                                         key=lambda _: None), toutiao.TASKS['reserve'])
    frames = iter([video, book, booked, end])
    taps = []
    monkeypatch.setattr(app, '_capture', frames.__next__)
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, 'watch_ad', lambda **kw: receipt)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.run('reserve', popup) == (end, 'complete')
    assert taps == ['去领取', '看视频领460金币', '×', '继续预约']
    assert app.run('reserve', end) == (end, 'skipped')


@pytest.mark.parametrize('amount', [99, 100])
def test_toutiao_reserve_bonus_uses_current_video_amount(amount):
    receipt = toutiao_page(('恭喜获得预约奖励', .50, .23), ('460金币', .50, .30),
                           (f'看视频再领{amount}金币', .50, .69), ('×', .50, .80))
    assert bool(toutiao._reserve_bonus(receipt)) == (amount >= 100)
    assert bool(toutiao._reserve_close(receipt)) == (amount < 100)


def test_toutiao_full_auto_detects_checkin_after_opening_money_tab(monkeypatch):
    home = toutiao_page(('首页', .1, .93), ('赚钱', .5, .93))
    popup = toutiao_page(('今日签到得49金币', .37, .26), ('看视频领59金币', .63, .61))
    app = toutiao.Toutiao(SimpleNamespace(), '全自动')
    taps = []
    monkeypatch.setattr(app, 'read', lambda: popup)
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    assert app._reach_task_page(home) is popup
    assert taps == ['赚钱']


def test_toutiao_full_auto_order_gaps_and_individual_earnings(monkeypatch):
    board = [('做任务领金币', .50, .06), ('开宝箱得金币', .85, .85),
             ('看广告赚钱', .21, .69), ('领福利', .80, .70),
             ('限时预约领金币', .32, .40), ('今日预约，明日额外获得900金币', .28, .44), ('去预约', .84, .41)]
    pages = [toutiao_page(*board, (f'金币{n}', .17, .19)) for n in range(6)]
    pages[0].lines += toutiao_page(('今日签到得49金币', .37, .26), ('看视频领59金币', .63, .61)).lines
    phone = SimpleNamespace(serial='test', connect=lambda: None)
    app = toutiao.Toutiao(phone, '全自动')
    runs, records, waits, wakes = [], [], [], []
    def run(key, page):
        runs.append(key)
        return pages[len(runs)], 'complete'
    def wait(name, task, message, seconds):
        waits.append(seconds)
        if len(waits) == 5:
            raise KeyboardInterrupt
    monkeypatch.setattr(app, 'run', run)
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, 'read', iter(pages).__next__)
    monkeypatch.setattr(app, 'settled_coins', lambda page, status: toutiao._coins(page))
    monkeypatch.setattr(toutiao, 'Adb', lambda _: phone)
    monkeypatch.setattr(toutiao, 'Toutiao', lambda *_: app)
    monkeypatch.setattr(toutiao.screen_power, 'prepare_task', lambda *_: wakes.append(True))
    monkeypatch.setattr(toutiao.log, 'init_run', lambda *_: SimpleNamespace(close=lambda **kw: None))
    monkeypatch.setattr(toutiao.earnings, 'start', lambda name, task, before, **kw: SimpleNamespace(
        finish=lambda after, status: records.append((kw['task_key'], before, after, status))))
    monkeypatch.setattr(progress, 'wait', wait)
    with pytest.raises(KeyboardInterrupt):
        toutiao.main(['--task', 'full'])
    assert runs == ['check-in', 'chest', 'ad', 'reserve', 'chest']
    assert records == [(key, n, n + 1, 'complete') for n, key in enumerate(runs)]
    assert waits == [31] * 5 and len(wakes) == 5


def test_toutiao_full_auto_waits_on_cooldowns_skips_booked_and_never_records_polling(monkeypatch):
    page = toutiao_page(('做任务领金币', .50, .06), ('金币527', .17, .19), ('04:30', .85, .85),
                        ('看广告赚钱', .21, .69), ('01:30', .80, .70), ('已预约，14：09：57后可一键领取', .3, .52))
    app = toutiao.Toutiao(SimpleNamespace(), '全自动')
    checks, waits = [], []
    def wait(name, task, message, seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise KeyboardInterrupt
    monkeypatch.setattr(app, 'read', lambda: page)
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, '_find_reserve', lambda p: checks.append(1) or p)
    monkeypatch.setattr(app, '_auto_item', lambda *_: pytest.fail('冷却或已完成时不能启动任务'))
    monkeypatch.setattr(progress, 'wait', wait)
    with pytest.raises(KeyboardInterrupt):
        app.run_full_auto()
    assert len(checks) == 1 and waits == [31, 31]


def test_toutiao_full_auto_marks_interrupted_task_unconfirmed(monkeypatch):
    app = toutiao.Toutiao(SimpleNamespace(serial='test'), '全自动')
    records = []
    def fail(*args):
        raise toutiao.TaskError('页面未确认')
    monkeypatch.setattr(app, 'run', fail)
    monkeypatch.setattr(toutiao.earnings, 'start', lambda *a, **kw: SimpleNamespace(
        finish=lambda after, status: records.append((after, status))))
    with pytest.raises(toutiao.TaskError, match='页面未确认'):
        app._auto_item('check-in', toutiao_page(), 0)
    assert records == [(None, 'unconfirmed')] and app.task == '全自动'


def test_toutiao_closes_shortcut_popup_without_clicking_the_add_button(monkeypatch):
    board = toutiao_page(('做任务领金币', .50, .06), ('添加赚钱助手到桌面', .25, .42), ('去添加', .83, .43))
    popup = toutiao_page(('添加赚钱助手到桌面领1350金币', .50, .35), ('立即添加', .50, .59), ('×', .50, .73))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['ad'])
    frames = iter((popup, board))
    actions = []
    monkeypatch.setattr(app, '_capture', lambda: next(frames))
    monkeypatch.setattr(app, '_tap', lambda page, locate: actions.append(locate(page).text))
    assert app.read() is board
    assert actions == ['×']
    assert toutiao._shortcut_popup(board) is None


def test_toutiao_search_entry_reads_the_daily_count():
    board = ('做任务领金币', .50, .06)
    ready = toutiao_page(board, ('搜索得金币0最高2200金币', .32, .40),
                         ('完成1/30，每日最高2200', .24, .43), ('去搜索', .84, .41))
    misplaced = toutiao_page(board, ('搜索得金币0最高2200金币', .32, .40), ('去搜索', .84, .80))
    done = toutiao_page(board, ('搜索得金币', .32, .40), ('完成30/30，每日最高2200', .24, .43))
    prices = toutiao_page(('15秒', .90, .82), ('浏览15秒获得', .72, .81), ('0120', .48, .53), ('0', .88, .90))
    assert toutiao._search_entry(ready).text == '去搜索'
    assert toutiao._search_entry(misplaced) is None
    assert toutiao._search_count(ready) == (1, '完成1/30,每日最高2200')
    assert toutiao._search_count(done) == (30, '完成30/30,每日最高2200')
    assert toutiao._search_countdown(prices) == 15
    assert toutiao._search_countdown(toutiao_page(('0', .88, .82))) is None


def test_toutiao_search_scrolls_until_the_countdown_ends_and_stops_at_thirty(monkeypatch):
    board = ('做任务领金币', .50, .06)
    start = toutiao_page(board, ('搜索得金币0最高2200金币', .32, .40),
                         ('完成29/30，每日最高2200', .24, .43), ('去搜索', .84, .41))
    ticking = toutiao_page(('综合', .12, .08), ('15秒', .90, .82), ('浏览15秒获得', .72, .81))
    quiet = toutiao_page(('综合', .12, .08))
    end = toutiao_page(board, ('搜索得金币', .32, .40), ('完成30/30，每日最高2200', .24, .43))
    frames = iter((ticking, quiet, quiet, end))
    taps = []
    keys = []
    clock = {'now': 0.0, 'captures': 0}
    app = toutiao.Toutiao(SimpleNamespace(
        foreground=lambda: toutiao.PACKAGE + '/Search',
        key=keys.append,
        swipe=lambda *args: None,
    ), toutiao.TASKS['search'])

    def capture():
        clock['captures'] += 1
        if clock['captures'] >= 3:
            clock['now'] = 20
        return next(frames)

    monkeypatch.setattr(app, '_capture', capture)
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: clock['now'], sleep=lambda *_args: None))
    page, status = app.run('search', start)
    assert status == 'complete'
    assert taps == ['去搜索']
    assert keys == ['KEYCODE_BACK']
    assert toutiao._search_count(page)[0] == 30


def test_toutiao_search_keeps_browsing_when_the_countdown_blinks_out(monkeypatch):
    ticking = toutiao_page(('10秒', .90, .82))
    quiet = toutiao_page(('综合', .12, .08))
    frames = iter((quiet, quiet, quiet, quiet))
    scrolls = []
    clock = {'now': 0.0}
    app = toutiao.Toutiao(SimpleNamespace(
        foreground=lambda: toutiao.PACKAGE + '/Search',
        swipe=lambda *args: scrolls.append(clock['now']),
    ), toutiao.TASKS['search'])
    monkeypatch.setattr(app, '_capture', lambda: next(frames))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)

    def sleep(seconds):
        clock['now'] += 6 if clock['now'] < 10 else seconds

    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: clock['now'], sleep=sleep))
    assert app._browse_search(ticking) is quiet
    assert scrolls == [0.0, 6.0]
    assert clock['now'] >= 10


def test_toutiao_search_comes_back_when_the_foreground_blips(monkeypatch):
    ticking = toutiao_page(('10秒', .90, .82))
    quiet = toutiao_page(('综合', .12, .08))
    frames = iter((quiet, quiet, quiet, quiet))
    seen = {'n': 0}
    keys = []

    def foreground():
        seen['n'] += 1
        if seen['n'] == 1:
            return 'com.android.launcher/Home'
        return toutiao.PACKAGE + '/Search'

    clock = {'now': 0.0}
    app = toutiao.Toutiao(SimpleNamespace(
        foreground=foreground,
        key=keys.append,
        swipe=lambda *args: None,
    ), toutiao.TASKS['search'])
    monkeypatch.setattr(app, '_capture', lambda: next(frames))
    monkeypatch.setattr(app, 'open', lambda: (_ for _ in ()).throw(AssertionError('reopened the app')))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)

    def sleep(seconds):
        clock['now'] += 12

    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: clock['now'], sleep=sleep))
    assert app._browse_search(ticking) is quiet
    assert keys == ['KEYCODE_BACK']
    assert clock['now'] >= 10


def test_toutiao_search_moves_the_row_when_the_button_is_covered(monkeypatch):
    board = ('做任务领金币', .50, .06)
    covered = toutiao_page(board, ('搜索得金币0最高2200金币', .32, .79), ('去搜索', .84, .81),
                           ('完成8/30,每日最高2200', .24, .82), ('开宝箱得金币', .85, .85))
    clear = toutiao_page(board, ('搜索得金币0最高2200金币', .32, .40),
                         ('完成8/30,每日最高2200', .24, .43), ('去搜索', .84, .41))
    scrolls = []
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['search'])
    monkeypatch.setattr(app, 'read', lambda: clear)
    monkeypatch.setattr(app, '_scroll', lambda *args, **kwargs: scrolls.append(True))
    found = app._find_search(covered)
    assert scrolls
    assert toutiao._search_entry(found).text == '去搜索'


def test_toutiao_search_rechecks_the_button_with_separate_ocr_columns(monkeypatch):
    board = ('做任务领金币', .50, .06)
    merged = toutiao_page(board, ('搜索得金币0最高2200金币去搜索', .47, .40),
                          ('完成8/30,每日最高2200', .24, .43), png=b'frame')
    focused = toutiao_page(board, ('搜索得金币0最高2200金币', .32, .40),
                           ('完成8/30,每日最高2200', .24, .43), ('去搜索', .84, .41))
    monkeypatch.setattr(toutiao.tasklist, 'focused_ocr', lambda screen: focused if screen is merged else None)
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['search'])
    monkeypatch.setattr(app, '_scroll', lambda *_a, **_kw: pytest.fail('忽略了分区 OCR 找到的入口'))
    assert app._find_search(merged) is focused
    assert toutiao._visible_search_entry(merged).text == '去搜索'


@pytest.mark.parametrize('status_line', [('完成30/30，每日最高2200', .24, .43), ('已完成', .84, .41)])
def test_toutiao_search_stops_when_thirty_are_already_done(monkeypatch, status_line):
    page = toutiao_page(('做任务领金币', .50, .06), ('搜索得金币', .32, .40),
                        status_line)
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['search'])
    monkeypatch.setattr(app, '_tap', lambda *_args: pytest.fail('tapped a finished search task'))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    assert app.run('search', page)[1] == 'complete'


@pytest.mark.parametrize('footer_visible', [False, True])
def test_toutiao_search_skips_an_absent_task_only_at_the_confirmed_bottom(monkeypatch, footer_visible):
    board = ('做任务领金币', .50, .06)
    top = toutiao_page(board, ('添加搜索到桌面0500金币', .32, .41), ('去添加', .84, .42),
                       ('看短剧赚金币', .29, .53), ('看小说赚钱', .29, .64))
    footer = [('如有疑问请参考活动规则意见反馈', .49, .797)] if footer_visible else []
    bottom = toutiao_page(board, ('车主天天领金币', .32, .382), ('签到领金币', .18, .478), *footer)
    frames = iter((top, bottom, bottom, bottom))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['search'])
    scrolls = []
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_scroll', lambda page, **kwargs: scrolls.append(page))
    monkeypatch.setattr(app, '_tap', lambda *_args: pytest.fail('点击了无关任务'))
    if footer_visible:
        assert app.run('search', top) == (bottom, 'skipped')
    else:
        with pytest.raises(toutiao.TaskError, match='未确认搜索任务列表已扫描到底'):
            app.run('search', top)
    assert scrolls == [top, top, bottom, bottom]


def test_toutiao_search_does_not_skip_when_focused_ocr_only_finds_the_button(monkeypatch):
    labels = (('做任务领金币', .50, .06), ('车主天天领金币', .32, .382), ('签到领金币', .18, .478),
              ('如有疑问请参考活动规则意见反馈', .49, .797))
    bottom = toutiao_page(*labels, png=b'frame')
    cropped = toutiao_page(*labels, ('去搜索', .84, .32))
    monkeypatch.setattr(toutiao.tasklist, 'focused_ocr', lambda page: cropped)
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['search'])
    monkeypatch.setattr(app, 'read', lambda: bottom)
    monkeypatch.setattr(app, '_scroll', lambda *_a, **_kw: None)
    with pytest.raises(toutiao.TaskError, match='未能核对同一行'):
        app.run('search', bottom)


def test_toutiao_search_rescans_when_last_row_disappears_after_settlement(monkeypatch):
    board = ('做任务领金币', .50, .06)
    previous = toutiao_page(board, ('搜索得金币', .32, .40), ('完成29/30，每日最高2200', .24, .43),
                            ('去搜索', .84, .41))
    results = toutiao_page(('综合', .12, .08), ('15秒', .90, .82))
    bottom = toutiao_page(board, ('如有疑问请参考活动规则', .49, .797))
    returned = iter((previous, bottom))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['search'])
    taps, messages = [], []
    monkeypatch.setattr(app, 'read', lambda: bottom)
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, '_wait', lambda *_args, **_kwargs: results)
    monkeypatch.setattr(app, '_browse_search', lambda page: page)
    monkeypatch.setattr(app, '_return_to_search_task', lambda page: next(returned))
    monkeypatch.setattr(app, 'say', lambda message, **kwargs: messages.append(message))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(sleep=lambda _: None))
    assert app.run('search', previous) == (bottom, 'skipped')
    assert taps == ['去搜索']
    assert any('最后确认进度 29/30' in message for message in messages)

@pytest.mark.parametrize('footer, partial', [(True, False), (False, False), (True, True)])
def test_toutiao_read_only_skips_when_absent_at_confirmed_bottom(monkeypatch, footer, partial):
    labels = [('做任务领金币', .50, .06), ('看小说赚钱', .20, .37), ('看短剧赚金币', .20, .56)]
    if footer:
        labels.append(('如有疑问，请参考活动规则', .50, .80))
    if partial:
        labels.append(('看头条赚金币', .20, .26))
    page = toutiao_page(*labels)
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['read'])
    monkeypatch.setattr(app, 'read', lambda: page)
    monkeypatch.setattr(app, '_scroll', lambda *a, **kw: None)
    monkeypatch.setattr(app, '_tap', lambda *_: pytest.fail('不能点击其他任务'))
    if footer and not partial:
        assert app.run('read', page) == (page, 'skipped')
        with pytest.raises(toutiao.TaskError, match='未再看到'):
            app._find_read(page, allow_done=True)
    else:
        with pytest.raises(toutiao.TaskError, match='去阅读' if partial else '未确认阅读任务列表'):
            app.run('read', page)


def test_toutiao_read_entry_uses_the_task_row_and_records_progress():
    board = ('做任务领金币', .50, .06)
    misplaced = toutiao_page(board, ('看头条赚金币', .20, .51), ('去阅读', .84, .80))
    ready = toutiao_page(board, ('看头条赚金币', .20, .51), ('翻倍中', .38, .51),
                         ('已攒2金币,再看30秒可领', .26, .54), ('去阅读', .84, .53),
                         ('3分钟', .27, .64))
    assert toutiao._read_entry(misplaced) is None
    assert toutiao._read_entry(ready).text == '去阅读'
    assert toutiao._read_progress(ready) == '已攒2金币,再看30秒可领'


@pytest.mark.parametrize('entry', ['去阅读', '去翻倍'])
def test_toutiao_read_checks_progress_after_browsing(monkeypatch, entry):
    board = ('做任务领金币', .50, .06)
    before = toutiao_page(board, ('现金收益>', .15, .12), ('看头条赚金币', .20, .51),
                          ('已攒2金币,再看30秒可领', .26, .54), (entry, .84, .53))
    boost = toutiao_page(board, ('看文章或视频金币翻倍', .50, .242), ('翻倍奖励仅限本周有效', .50, .291),
                         ('去阅读', .50, .558))
    feed = toutiao_page(('0', .08, .06), ('首页', .10, .93), ('赚钱', .50, .93), ('推荐', .08, .11))
    after = toutiao_page(board, ('现金收益>', .15, .12), ('看头条赚金币', .20, .51),
                         ('已攒6金币,再看20秒可领', .26, .54), ('去阅读', .84, .53))
    frames = iter((boost, feed, after) if entry == '去翻倍' else (feed, after))
    notes = []
    taps = []
    app = toutiao.Toutiao(SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/Main'), toutiao.TASKS['read'])
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, '_capture', frames.__next__)
    monkeypatch.setattr(app, 'say', lambda message, **kwargs: notes.append(message))
    monkeypatch.setattr(app, '_read_for', lambda page, **_kwargs: page)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.run('read', before) == (after, 'complete')
    assert taps == (['去翻倍', '去阅读', '赚钱'] if entry == '去翻倍' else ['去阅读', '赚钱'])
    assert notes == ['开始前进度：已攒2金币,再看30秒可领', '已看到左上角圆形任务进度',
                     '回到赚钱任务页顶部', '结束后进度：已攒6金币,再看20秒可领']


def test_toutiao_read_boost_rechecks_the_central_action_and_ignores_a_background_button(monkeypatch):
    labels = (('做任务领金币', .50, .06), ('看头条赚金币', .20, .40), ('去翻倍', .84, .41),
              ('看文章或视频金币翻倍', .50, .242), ('翻倍奖励仅限本周有效', .50, .291))
    boost = toutiao_page(*labels, png=b'frame')
    read = ocr.Line('去阅读', .50, .558, .14, .02)
    monkeypatch.setattr(ocr, 'read_crop', lambda screen, bounds: [read])
    assert toutiao._read_boost_button(boost) is read
    assert toutiao._visible_read_entry(boost) is None
    unrelated = toutiao_page(('去阅读', .50, .558), ('看文章或视频金币翻倍', .50, .242))
    assert toutiao._read_boost_button(unrelated) is None


def test_toutiao_read_closes_an_existing_boost_popup_before_reading_task_progress(monkeypatch):
    board = ('做任务领金币', .50, .06)
    popup = toutiao_page(board, ('看文章或视频金币翻倍', .50, .242), ('翻倍奖励仅限本周有效', .50, .291),
                         ('去阅读', .50, .558), ('×', .50, .692))
    task_page = toutiao_page(board, ('看头条赚金币', .20, .389), ('已攒0金币,再看1分钟可领', .25, .419),
                             ('去翻倍', .84, .401))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['read'])
    actions = []
    monkeypatch.setattr(app, '_capture', iter((popup, task_page)).__next__)
    monkeypatch.setattr(app, '_tap', lambda page, locate: actions.append(locate(page).text))
    assert app.read() is task_page
    assert actions == ['×']


def test_toutiao_read_ignores_article_candidates_next_to_an_ad_label():
    page = toutiao_page(('好网络，就用中国移动', .24, .228), ('中国移动广告1小时前', .20, .492),
                        ('查看详情', .82, .492), ('城市公共交通的新规划', .30, .57))
    page.lines.append(ocr.Line('海上从容远航的君', .20, .65, .23, .0125))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['read'])
    assert [line.text for line in toutiao._article_targets(page, app.profile.rules)] == ['城市公共交通的新规划']


def test_toutiao_read_backs_out_of_a_confirmed_download_popup(monkeypatch):
    popup = toutiao_page(('立即下载', .50, .586), ('放弃下载', .50, .638))
    article = toutiao_page(('普通新闻页面', .33, .32))
    keys = []
    phone = SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/AppInfoDialogActivity', key=keys.append)
    app = toutiao.Toutiao(phone, toutiao.TASKS['reserve'])
    monkeypatch.setattr(app, '_capture', lambda: article)
    monkeypatch.setattr(app, '_tap', lambda *_args: pytest.fail('不能点击下载窗口里的按钮'))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(sleep=lambda _: None))
    assert app._look(popup) is article
    assert keys == ['KEYCODE_BACK']

def test_toutiao_reserve_books_once_and_skips_when_the_countdown_is_showing(monkeypatch):
    board = ('做任务领金币', .50, .06)
    ready = toutiao_page(board, ('限时预约领金币1604金币', .32, .40),
                         ('今日预约,明日额外获得900金币', .28, .44), ('去预约', .84, .41))
    booked = toutiao_page(('天天预约领金币', .50, .08), ('立即预约', .50, .62))
    done = toutiao_page(('天天预约领金币', .50, .08), ('已预约,08:30:00后可一键领取', .48, .55))
    later = toutiao_page(board, ('限时预约领金币', .32, .40),
                         ('已预约,08:30:00后可一键领取', .34, .44), ('赚钱', .50, .93))
    assert toutiao._reserve_ready(ready)[1] == '今日预约,明日额外获得900金币'
    assert toutiao._reserve_ready(later) is None
    assert toutiao._reserve_now(booked).text == '立即预约'
    assert toutiao._reserve_now(done) is None

    frames = iter((booked, done, later))
    taps = []
    app = toutiao.Toutiao(SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/Main',
                                          key=lambda name: None), toutiao.TASKS['reserve'])
    monkeypatch.setattr(app, '_capture', lambda: next(frames))
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda *_: None))
    page, status = app.run('reserve', ready)
    assert status == 'complete'
    assert taps == ['去预约', '立即预约']
    assert page is later

    skipped = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['reserve'])
    monkeypatch.setattr(skipped, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(skipped, '_tap', lambda *args: pytest.fail('already reserved'))
    assert skipped.run('reserve', later) == (later, 'skipped')


def test_toutiao_read_restores_the_app_when_an_opened_item_changes_foreground(monkeypatch):
    feed = toutiao_page(('首页', .10, .93), ('赚钱', .50, .93), ('城市公共交通的新规划', .30, .33))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['read'])
    actions = []

    def interrupted():
        raise toutiao.ForegroundChanged('打开内容后切换前台')

    monkeypatch.setattr(app, '_tap', lambda page, locate: actions.append(locate(page).text))
    monkeypatch.setattr(app, '_capture', interrupted)
    monkeypatch.setattr(app, '_capture_or_reopen', lambda: actions.append('恢复应用') or feed)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(sleep=lambda _: None))
    app._open_article(feed)
    assert actions == ['城市公共交通的新规划', '恢复应用']


def test_toutiao_read_duration_uses_the_minutes_under_the_task():
    assert toutiao._read_duration('已攒12金币,再看4分钟可领') == 240
    assert toutiao._read_duration('已攒2金币,再看30秒可领') == 30
    assert toutiao._read_duration('已攒2金币') is None


def test_toutiao_read_backs_out_of_an_article_and_keeps_browsing(monkeypatch):
    article = toutiao_page(('豆包工作多方模型写方案', .40, .52))
    feed = toutiao_page(('0', .08, .06), ('首页', .10, .93), ('赚钱', .50, .93))
    now = {'t': 0.0}
    keys = []
    swipes = []

    def sleep(seconds):
        now['t'] += seconds

    app = toutiao.Toutiao(SimpleNamespace(
        foreground=lambda: toutiao.PACKAGE + '/Article',
        key=keys.append,
        swipe=lambda *args: swipes.append(args),
    ), toutiao.TASKS['read'])
    monkeypatch.setattr(app, '_capture', lambda: feed)
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: now['t'], sleep=sleep))
    assert app._read_for(article, progress='已攒2金币,再看30秒可领') is feed
    assert keys == ['KEYCODE_BACK']
    assert swipes


def test_toutiao_read_runs_once_for_the_remembered_minutes(monkeypatch):
    board = ('做任务领金币', .50, .06)
    same = toutiao_page(board, ('现金收益>', .15, .12), ('看头条赚金币', .20, .51),
                        ('已攒0金币,再看7分钟可领', .26, .54), ('去阅读', .84, .53))
    feed = toutiao_page(('0', .08, .06), ('首页', .10, .93), ('赚钱', .50, .93))
    planned = []
    frames = iter((feed, same))
    clock = [0.0]
    app = toutiao.Toutiao(SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/Main'), toutiao.TASKS['read'])
    monkeypatch.setattr(app, '_tap', lambda page, locate: None)
    monkeypatch.setattr(app, '_capture', lambda: next(frames, same))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(app, '_read_for', lambda page, **kwargs: planned.append(kwargs.get('progress')) or page)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                                                      sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    assert app.run('read', same) == (same, 'unconfirmed')
    assert planned == ['已攒0金币,再看7分钟可领']
    assert clock[0] == 45


def test_toutiao_read_confirms_delayed_progress_without_starting_another_read(monkeypatch):
    labels = (('做任务领金币', .50, .06), ('看头条赚金币', .20, .389), ('去阅读', .84, .401))
    initial = toutiao_page(*labels, ('已攒0金币,再看1分钟可领', .25, .419))
    refreshed = toutiao_page(*labels, ('已攒0金币,再看2分钟可领', .25, .419))
    frames = iter((*([initial] * 7), refreshed))
    clock = [0.0]
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['read'])
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', lambda *_args: pytest.fail('等待刷新时重复点击了任务'))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                                                      sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    assert app._settle_read_progress(initial, '已攒0金币,再看1分钟可领') == (refreshed, '已攒0金币,再看2分钟可领')
    assert clock[0] == 40


def test_toutiao_backs_until_the_money_tab_is_visible(monkeypatch):
    article = toutiao_page(('生，2020年辞世，2021年安', .31, .36))
    home = toutiao_page(('首页', .10, .93), ('赚钱', .50, .93))
    board = toutiao_page(('做任务领金币', .50, .06), ('现金收益>', .15, .12),
                         ('看头条赚金币', .20, .51), ('已攒12金币,再看3分钟可领', .26, .54),
                         ('去阅读', .84, .53))
    keys = []
    taps = []
    app = toutiao.Toutiao(SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/Article',
                                          key=keys.append), toutiao.TASKS['reserve'])
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, '_capture', iter((home, board)).__next__)
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app._reach_task_page(article) is board
    assert keys == ['KEYCODE_BACK']
    assert taps == ['赚钱']


def test_toutiao_reopens_the_app_after_backing_to_the_home_screen(monkeypatch):
    article = toutiao_page(('生，2020年辞世，2021年安', .31, .36))
    home = toutiao_page(('首页', .10, .93), ('赚钱', .50, .93))
    board = toutiao_page(('做任务领金币', .50, .06), ('现金收益>', .15, .12),
                         ('看头条赚金币', .20, .51), ('已攒16金币,再看2分钟可领', .26, .54),
                         ('去阅读', .84, .53))
    state = {'foreground': 'com.sec.android.app.launcher/Home'}
    opened = []
    taps = []
    app = toutiao.Toutiao(SimpleNamespace(foreground=lambda: state['foreground'],
                                          key=lambda name: None), toutiao.TASKS['reserve'])

    def reopen():
        opened.append(True)
        state['foreground'] = toutiao.PACKAGE + '/Main'

    monkeypatch.setattr(app, 'open', reopen)
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, '_capture', iter((home, board)).__next__)
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app._reach_task_page(article) is board
    assert opened == [True]
    assert taps == ['赚钱']


def test_toutiao_read_surprise_starts_the_video_instead_of_closing_it(monkeypatch):
    popup = toutiao_page(('恭喜获得惊喜奖励', .50, .33), ('限时福利', .50, .46),
                         ('看视频再领18金币', .50, .61))
    taps = []
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['read'])
    monkeypatch.setattr(app, '_tap', lambda page, locate: taps.append(locate(page).text))
    monkeypatch.setattr(app, 'watch_ad', lambda **kwargs: taps.append(getattr(kwargs.get('source'), '__func__', None)) or popup)
    assert app._look(popup) is popup
    assert taps == ['看视频再领18金币', toutiao.Toutiao._capture]


def test_toutiao_uses_verified_visual_cross_when_ocr_misses_it():
    png = io.BytesIO()
    image = Image.new('RGB', (1080, 2400), '#202020')
    strokes = ImageDraw.Draw(image)
    strokes.line((524, 1748, 556, 1780), fill='white', width=4)
    strokes.line((524, 1780, 556, 1748), fill='white', width=4)
    image.save(png, format='PNG')
    page = toutiao_page(('恭号犭犬得惊喜奖励', .50, .332), ('限时福利', .50, .463),
                        ('看视频再领18金币', .50, .604), png=png.getvalue())
    cross = toutiao._popup_close(page)
    assert cross.text == '关闭弹窗'
    assert .72 < cross.y < .75


@pytest.mark.parametrize('key, controls', [('chest', ['开宝箱得金币', '看视频再领18金币']), ('ad', ['领福利'])])
def test_toutiao_both_tasks_watch_the_countdown_and_confirm_settlement(monkeypatch, recorded_countdowns, key, controls):
    board = ('做任务领金币', .50, .06)
    start = toutiao_page(board, ('开宝箱得金币', .85, .85), ('看广告赚钱010金币', .26, .70), ('领福利', .83, .71))
    chest = toutiao_page(('恭喜获得宝箱奖励', .50, .33), ('看视频再领18金币', .50, .61))
    timer_1 = toutiao_page(('10秒后可领取奖励', .81, .065))
    timer_2 = toutiao_page(('3秒后可领取奖励', .81, .065))
    success = toutiao_page(('领取成功×', .765, .039), png=b'frame')
    cropped = toutiao_page(('领取成功×', .848, .050))
    end = toutiao_page(board, ('金币458', .15, .19))
    captured = iter((chest, timer_1, timer_2, success, end) if key == 'chest' else (timer_1, timer_2, success, end))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS[key])
    actions = []
    monkeypatch.setattr(app, 'read', lambda: next(captured))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)

    def tap(page, locate):
        target = locate(page)
        if page is success:
            assert target.x > .90 and target.y == .050
            assert locate(toutiao_page(('领取成功×', .76, .04), png=b'frame')) == target
        actions.append(target.text)

    monkeypatch.setattr(app, '_tap', tap)
    monkeypatch.setattr(ocr, 'read_crop', lambda page, bounds: cropped.lines if page.png else [])
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.run(key, start) == (end, 'complete')
    assert actions == [*controls, '关闭广告']
    assert recorded_countdowns == [10, 3]
    assert toutiao._coins(end) == 458


def test_toutiao_chest_video_button_stays_stable_when_the_amount_width_changes():
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])
    short = (220.0, 1000.0, 500.0, 1032.0)
    wide = (196.0, 1001.0, 524.0, 1033.0)
    moved = (220.0, 1048.0, 500.0, 1080.0)
    assert app._same_video_button(short, wide)
    assert not app._same_video_button(short, moved)
    assert not app.profile.same_bounds(short, wide)


def test_toutiao_chest_resumes_open_reward_and_retries_unstable_video_button(monkeypatch):
    chest = toutiao_page(('恭喜获得宝箱奖励', .50, .33), ('看视频再领500金币', .50, .61))
    end = toutiao_page(('做任务领金币', .50, .06), ('金币458', .15, .19))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])
    actions = []

    def tap(page, locate):
        actions.append(locate(page).text)
        if len(actions) == 1:
            raise toutiao.UnstableTarget('「看视频再领500金币」位置未确认，保留当前画面')

    monkeypatch.setattr(app, 'read', lambda: chest)
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(app, '_tap', tap)
    monkeypatch.setattr(app, 'watch_ad', lambda: end)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.run('chest', chest) == (end, 'complete')
    assert actions == ['看视频再领500金币', '看视频再领500金币']


def test_toutiao_chest_restarts_on_open_reward_without_returning_to_top(monkeypatch):
    phone = SimpleNamespace(serial='test', connect=lambda: None)
    app = toutiao.Toutiao(phone, toutiao.TASKS['chest'])
    reward = toutiao_page(('恭喜获得宝箱奖励', .50, .33), ('看视频再领500金币', .50, .61))
    end = toutiao_page(('做任务领金币', .5, .06), ('金币1234', .14, .18))
    records = []
    monkeypatch.setattr(toutiao, 'Adb', lambda _: phone)
    monkeypatch.setattr(toutiao, 'Toutiao', lambda *_: app)
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, 'read', lambda: reward)
    monkeypatch.setattr(app, 'top', lambda *_: pytest.fail('宝箱奖励弹窗上不能返回任务列表'))
    monkeypatch.setattr(app, 'run', lambda key, page: (end, 'complete') if key == 'chest' and page is reward
                        else pytest.fail('应直接接续宝箱奖励'))
    monkeypatch.setattr(app, 'settled_coins', lambda screen, status: toutiao._coins(screen))
    monkeypatch.setattr(toutiao.log, 'init_run', lambda *_: SimpleNamespace(close=lambda **kw: None))
    monkeypatch.setattr(toutiao.earnings, 'start', lambda name, task, before, **kw: SimpleNamespace(
        finish=lambda after, status: records.append((before, after, status))))
    assert toutiao.main(['--task', 'chest']) == 0
    assert records == [(None, 1234, 'complete')]


def test_toutiao_full_auto_resumes_open_chest_reward(monkeypatch):
    reward = toutiao_page(('恭喜获得宝箱奖励', .50, .33), ('看视频再领500金币', .50, .61))
    app = toutiao.Toutiao(SimpleNamespace(serial='test'), '全自动')
    seen = []
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, 'read', lambda: reward)
    monkeypatch.setattr(app, 'top', lambda *_: pytest.fail('宝箱奖励弹窗上不能回到任务页顶部'))
    monkeypatch.setattr(app, '_reach_task_page', lambda *_: pytest.fail('宝箱奖励弹窗上不能重新找任务页'))

    def auto_item(key, page, before):
        seen.append((key, page is reward, before))
        raise KeyboardInterrupt

    monkeypatch.setattr(app, '_auto_item', auto_item)
    with pytest.raises(KeyboardInterrupt):
        app.run_full_auto()
    assert seen == [('chest', True, None)]


@pytest.mark.parametrize('receipt_persists', [False, True])
def test_toutiao_finishes_settlement_when_close_location_is_unstable(monkeypatch, recorded_countdowns, receipt_persists):
    receipt = toutiao_page(png=b'frame')
    cropped = toutiao_page(('领取成功×', .85, .05))
    timer = toutiao_page(('3秒后可领取奖励', .81, .065))
    board = toutiao_page(('做任务领金币', .50, .06), ('金币458', .15, .19))
    frames = iter((receipt, timer, receipt, board) if receipt_persists else (receipt, board))
    actions = []
    phone = SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/Ad', key=actions.append)
    app = toutiao.Toutiao(phone, toutiao.TASKS['chest'])
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(ocr, 'read_crop', lambda page, bounds: cropped.lines if page is receipt else [])
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(toutiao, 'confirm_stable', lambda *args, **kwargs: None)
    assert app.watch_ad() is board
    assert actions == (['KEYCODE_BACK'] if receipt_persists else [])
    assert recorded_countdowns == ([3] if receipt_persists else [])


def toutiao_offer(amount):
    return toutiao_page(('领取成功×', .85, .052), ('再看一个视频额外获得', .5, .438),
                        (amount, .5, .501), ('领取奖励', .5, .593), ('坚持退出', .5, .663),
                        ('免费下载', .5, .82), ('下载获得10000金币', .5, .73))


def toutiao_video_offer(amount):
    return toutiao_page(('领取成功《凶', .851, .051), ('喜已获得', .525, .418),
                        (amount, .503, .477), (f'看视频再得{amount}', .501, .570),
                        ('坚持退出', .499, .627), ('立即下载', .500, .946))


@pytest.mark.parametrize('key, price', [('ad', '100金币'), ('chest', '1,000金币')])
def test_toutiao_continues_each_offer_once_then_settles(monkeypatch, recorded_countdowns, key, price):
    offer = toutiao_offer(price)
    low = toutiao_offer('99金币')
    timer = toutiao_page(('50秒后可领取奖励', .85, .05))
    success = toutiao_page(('领取成功×', .85, .05))
    receipt = toutiao_page(('恭喜累计获得奖励', .5, .4), ('评价并收下金币', .5, .58))
    end = toutiao_page(('做任务领金币', .5, .06), ('金币2000', .15, .18))
    frames = iter((offer, offer, success, timer, success, low, low, receipt, receipt, end))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS[key])
    actions = []
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', lambda screen, locate: actions.append(locate(screen).text))
    monkeypatch.setattr(app, '_close_ad', lambda *_: actions.append('关闭广告'))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.watch_ad() is end
    assert actions == ['领取奖励', '关闭广告', '坚持退出', '评价并收下金币']
    assert recorded_countdowns == [50]


def test_toutiao_continues_the_video_again_offer_when_it_quotes_500(monkeypatch, recorded_countdowns):
    offer = toutiao_video_offer('500金币')
    low = toutiao_video_offer('51金币')
    timer = toutiao_page(('50秒后可领取奖励', .85, .05))
    success = toutiao_page(('领取成功×', .85, .05))
    receipt = toutiao_page(('恭喜累计获得奖励', .5, .4), ('评价并收下金币', .5, .58))
    end = toutiao_page(('做任务领金币', .5, .06), ('金币2000', .15, .18))
    frames = iter((offer, offer, success, timer, success, low, low, receipt, receipt, end))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])
    actions = []
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', lambda screen, locate: actions.append(locate(screen).text))
    monkeypatch.setattr(app, '_close_ad', lambda *_: actions.append('关闭广告'))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.watch_ad() is end
    assert actions == ['看视频再得500金币', '关闭广告', '坚持退出', '评价并收下金币']
    assert recorded_countdowns == [50]


def test_toutiao_closes_a_live_room_then_settles_the_ad(monkeypatch, recorded_countdowns):
    live = toutiao_page(('说点什么', .13, .913), png=b'frame')
    success = toutiao_page(('领取成功×', .765, .039), png=b'frame')
    cropped = toutiao_page(('领取成功×', .848, .050))
    end = toutiao_page(('做任务领金币', .5, .06), ('金币2200', .15, .18))
    frames = iter((live, success, end))
    live_open = {'value': True}
    phone = SimpleNamespace(foreground=lambda: toutiao.PACKAGE + (
        '/com.bytedance.android.openlive.plugin.LivePlayerActivity' if live_open['value'] else '/MainActivity'))
    app = toutiao.Toutiao(phone, toutiao.TASKS['chest'])
    actions = []

    def tap(page, locate):
        target = locate(page)
        actions.append(target.text)
        if target.text == '×':
            live_open['value'] = False

    monkeypatch.setattr(toutiao, '_ad_live_icon', lambda screen: ocr.Line('×', .94, .06, .03, .02) if screen is live else None)
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', tap)
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(ocr, 'read_crop', lambda page, bounds: cropped.lines if page is success else [])
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.watch_ad() is end
    assert actions == ['×', '关闭广告']


def test_toutiao_closes_live_reward_card_when_success_text_is_unread(monkeypatch):
    card = toutiao_page(('点击进入直播间', .50, .77), ('直播间观看时长计入奖励时长', .50, .83),
                        ('进入直播', .81, .93), png=b'frame')
    playing = toutiao_page(('进入直播', .81, .93), ('22秒后可领奖励×', .78, .05))
    assert not toutiao._live_reward_card(playing)
    end = toutiao_page(('做任务领金币', .5, .06), ('金币2200', .15, .18))
    frames = iter((card, end))
    phone = SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/com.ss.android.excitingvideo.ExcitingVideoActivity')
    app = toutiao.Toutiao(phone, toutiao.TASKS['chest'])
    actions = []
    monkeypatch.setattr(toutiao, '_ad_live_icon', lambda screen: ocr.Line('×', .915, .05, .02, .01) if screen is card else None)
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', lambda page, locate: actions.append(locate(page).text))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.watch_ad() is end
    assert actions == ['关闭广告']
    assert toutiao._offer_action(card, 200) is None


def test_toutiao_resumes_an_unfinished_ad_instead_of_closing_it(monkeypatch, recorded_countdowns):
    playing = toutiao_page(('22秒后可领奖励×', .78, .05))
    dialog = toutiao_page(('22秒后可领奖励×', .78, .05), ('再看22秒可领奖励', .50, .38),
                          ('720金币', .50, .44), ('继续观看', .50, .53), ('坚持退出', .50, .66))
    success = toutiao_page(('领取成功×', .765, .039), png=b'frame')
    cropped = toutiao_page(('领取成功×', .848, .050))
    end = toutiao_page(('做任务领金币', .5, .06), ('金币2200', .15, .18))
    frames = iter((playing, dialog, success, end))
    app = toutiao.Toutiao(SimpleNamespace(foreground=lambda: toutiao.PACKAGE + '/Ad'), toutiao.TASKS['chest'])
    actions = []
    monkeypatch.setattr(toutiao, '_ad_live_icon', lambda screen: ocr.Line('×', .92, .05, .02, .01))
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', lambda page, locate: actions.append(locate(page).text))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(ocr, 'read_crop', lambda page, bounds: cropped.lines if page is success else [])
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.watch_ad() is end
    assert actions == ['继续观看', '关闭广告']
    assert recorded_countdowns == [22]


def test_toutiao_chest_restarts_on_ad_activity_without_returning_to_top(monkeypatch):
    phone = SimpleNamespace(serial='test', connect=lambda: None,
                            foreground=lambda: toutiao.PACKAGE + '/com.ss.android.excitingvideo.ExcitingVideoActivity')
    app = toutiao.Toutiao(phone, toutiao.TASKS['chest'])
    card = toutiao_page(('点击进入直播间', .50, .77), ('进入直播', .81, .93))
    end = toutiao_page(('做任务领金币', .5, .06), ('金币1234', .14, .18))
    records = []
    monkeypatch.setattr(toutiao, 'Adb', lambda _: phone)
    monkeypatch.setattr(toutiao, 'Toutiao', lambda *_: app)
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, 'read', lambda: card)
    monkeypatch.setattr(app, 'top', lambda *_: pytest.fail('广告页里不能返回任务列表'))
    monkeypatch.setattr(app, 'watch_ad', lambda: end)
    monkeypatch.setattr(app, 'settled_coins', lambda screen, status: toutiao._coins(screen))
    monkeypatch.setattr(toutiao.log, 'init_run', lambda *_: SimpleNamespace(close=lambda **kw: None))
    monkeypatch.setattr(toutiao.earnings, 'start', lambda name, task, before, **kw: SimpleNamespace(
        finish=lambda after, status: records.append((before, after, status))))
    assert toutiao.main(['--task', 'chest']) == 0
    assert records == [(None, 1234, 'complete')]


def test_toutiao_chest_restarts_on_live_room_without_returning_to_top(monkeypatch):
    phone = SimpleNamespace(serial='test', connect=lambda: None,
                            foreground=lambda: toutiao.PACKAGE + '/com.bytedance.android.openlive.plugin.LivePlayerActivity')
    app = toutiao.Toutiao(phone, toutiao.TASKS['chest'])
    live = toutiao_page(('说点什么', .13, .913))
    end = toutiao_page(('做任务领金币', .5, .06), ('金币1234', .14, .18))
    records = []
    monkeypatch.setattr(toutiao, 'Adb', lambda _: phone)
    monkeypatch.setattr(toutiao, 'Toutiao', lambda *_: app)
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, 'read', lambda: live)
    monkeypatch.setattr(app, 'top', lambda *_: pytest.fail('直播间里不能返回任务列表'))
    monkeypatch.setattr(app, 'watch_ad', lambda: end)
    monkeypatch.setattr(app, 'settled_coins', lambda screen, status: toutiao._coins(screen))
    monkeypatch.setattr(toutiao.log, 'init_run', lambda *_: SimpleNamespace(close=lambda **kw: None))
    monkeypatch.setattr(toutiao.earnings, 'start', lambda name, task, before, **kw: SimpleNamespace(
        finish=lambda after, status: records.append((before, after, status))))
    assert toutiao.main(['--task', 'chest']) == 0
    assert records == [(None, 1234, 'complete')]


def test_toutiao_unverified_or_changed_offer_never_uses_background_amount():
    assert toutiao._offer_amount(toutiao_offer('金币')) is None
    assert toutiao._offer_action(toutiao_offer('99金币'), 1000) is None
    mixed = toutiao_offer('1000金币')
    mixed.lines.append(ocr.Line('99金币', .5, .50, .1, .02))
    assert toutiao._offer_amount(mixed) is None


def test_toutiao_reads_the_video_again_offer_and_garbled_success_close():
    high = toutiao_video_offer('500金币')
    low = toutiao_video_offer('51金币')
    mixed = toutiao_video_offer('500金币')
    mixed.lines[3] = ocr.Line('看视频再得200金币', .501, .570, .14, .018)
    low_button = toutiao_video_offer('500金币')
    low_button.lines[3] = ocr.Line('看视频再得51金币', .501, .570, .14, .018)
    assert toutiao._offer_amount(high) == 500
    assert toutiao._offer_action(high, 500).text == '看视频再得500金币'
    assert toutiao._offer_action(low, 51).text == '坚持退出'
    assert toutiao._offer_amount(mixed) == 200
    assert toutiao._offer_action(mixed, 200).text == '看视频再得200金币'
    assert toutiao._offer_amount(low_button) == 51
    assert toutiao._offer_action(low_button, 51).text == '坚持退出'
    close = toutiao._ad_close(high)
    assert close is not None and close.text == '关闭广告' and close.x > .90


def test_toutiao_refreshes_unstable_offer_before_choosing_action(monkeypatch, recorded_countdowns):
    end = toutiao_page(('做任务领金币', .5, .06), ('金币320', .14, .19))
    frames = iter((toutiao_offer('1000金币'), toutiao_offer('80金币'), end))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])
    targets = []

    def tap(page, locate):
        targets.append(locate(page).text)
        if len(targets) == 1:
            raise toutiao.UnstableTarget('金额仍在滚动')

    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_tap', tap)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert app.watch_ad() is end
    assert targets == ['领取奖励', '坚持退出']


@pytest.mark.parametrize('key', ['chest', 'ad'])
def test_toutiao_restarts_on_pending_offer_without_reopening_task(monkeypatch, key):
    phone = SimpleNamespace(serial='test', connect=lambda: None)
    app = toutiao.Toutiao(phone, toutiao.TASKS[key])
    end = toutiao_page(('做任务领金币', .5, .06), ('金币1234', .14, .18))
    records = []
    monkeypatch.setattr(toutiao, 'Adb', lambda _: phone)
    monkeypatch.setattr(toutiao, 'Toutiao', lambda *_: app)
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, 'read', lambda: toutiao_offer('1000金币'))
    monkeypatch.setattr(app, 'top', lambda *_: pytest.fail('续看时不能返回任务列表'))
    monkeypatch.setattr(app, 'watch_ad', lambda: end)
    monkeypatch.setattr(app, 'settled_coins', lambda screen, status: toutiao._coins(screen))
    monkeypatch.setattr(toutiao.log, 'init_run', lambda *_: SimpleNamespace(close=lambda **kw: None))
    monkeypatch.setattr(toutiao.earnings, 'start', lambda name, task, before, **kw: SimpleNamespace(
        finish=lambda after, status: records.append((before, after, status))))
    assert toutiao.main(['--task', key]) == 0
    assert records == [(None, 1234, 'complete')]


def test_toutiao_stale_offer_times_out_without_duplicate_click(monkeypatch, recorded_countdowns):
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])
    times, actions = [], []
    monkeypatch.setattr(app, 'read', lambda: toutiao_offer('1000金币'))
    monkeypatch.setattr(app, '_tap', lambda screen, locate: actions.append(locate(screen).text))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: sum(times), sleep=lambda _: times.append(10)))
    with pytest.raises(toutiao.TaskError, match='未确认新广告倒计时'):
        app.watch_ad()
    assert actions == ['领取奖励']


def test_toutiao_can_locate_a_separate_close_glyph_only_after_the_countdown():
    text = ocr.Line('领取成功', .81, .05, .11, .012)
    cross = ocr.Line('×', .91, .05, .021, .010)
    page = ocr.Screen(b'', 1080, 2400, [text, cross])
    assert toutiao._ad_close(page) == ocr.Line('关闭广告', cross.x, cross.y, cross.w, cross.h)
    timer = ocr.Line('3秒后可领取奖励', .77, .05, .18, .012)
    assert toutiao._ad_close(ocr.Screen(b'', 1080, 2400, [timer, cross])) is None
    garbled = ocr.Line('领取成功《凶', .851, .051, .163, .014)
    found = toutiao._ad_close(ocr.Screen(b'', 720, 1600, [garbled]))
    assert found is not None and found.text == '关闭广告' and found.x > garbled.x


def test_toutiao_ad_row_does_not_use_another_rows_claim_button(monkeypatch):
    page = toutiao_page(('做任务领金币', .50, .06), ('看广告赚钱010金币', .26, .71), ('06：22', .83, .72),
                        ('领福利', .83, .51), ('添加赚钱助手到桌面', .24, .49))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['ad'])
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(app, '_scroll', lambda *args, **kwargs: pytest.fail('task cooldown was ignored'))
    assert app.ad_entry(page) is None


def ad_board(y=.717, done=0, balance=139, button='领福利'):
    return toutiao_page(('做任务领金币', .5, .06), (f'金币{balance}', .17, .188),
                        ('看广告赚钱0168金币', .30, y), (f'每天可完成10次，已完成{done}／10次', .33, y+.028),
                        (button, .80, y+.013), ('领福利', .8, .55), ('已完成8/10次', .3, .566))


@pytest.fixture
def ad_trial(monkeypatch, recorded_countdowns):
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['ad'])
    frames, events, waits = [], [], []
    monkeypatch.setattr(app, 'read', lambda: frames.pop(0))
    monkeypatch.setattr(app, '_tap', lambda page, locate: events.append((locate(page).text, locate(page).y)))
    monkeypatch.setattr(app, '_scroll', lambda page, down, distance: events.append(('滚动', down)))
    monkeypatch.setattr(app, '_close_ad', lambda *_: events.append(('关闭广告', None)))
    monkeypatch.setattr(app, 'say', lambda *args, **kwargs: None)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(monotonic=lambda: sum(waits),
                                                       sleep=lambda _: waits.append(3)))
    return app, frames, events, waits


def test_toutiao_stalled_entry_scrolls_once_and_verifies_new_button(ad_trial, recorded_countdowns):
    app, frames, events, waits = ad_trial
    original, moved = ad_board(), ad_board(.388)
    end = ad_board(.388, 1, 307, '09：57')
    assert toutiao._ad_progress(original) == (0, 10)
    assert toutiao._ad_progress(end) == (1, 10)
    frames.extend([original]*3 + [moved, toutiao_page(('．26秒后可领奖励×', .78, .05)),
                                  toutiao_page(('领取成功×', .85, .05)), end])
    assert app.run('ad', original) == (end, 'complete')
    assert events == [('领福利', .73), ('滚动', True), ('领福利', .401), ('关闭广告', None)]
    assert recorded_countdowns == [26]
    assert sum(waits) < 30


def test_toutiao_two_failed_entries_skip_without_claiming_a_reward(ad_trial):
    app, frames, events, waits = ad_trial
    original, moved = ad_board(), ad_board(.39)
    frames.extend([original]*3 + [moved]*4)
    assert app.run('ad', original) == (moved, 'skipped')
    assert [event[0] for event in events] == ['领福利', '滚动', '领福利']
    assert sum(waits) < 30


def test_toutiao_late_ad_while_relocating_uses_first_timer_without_retry(ad_trial, recorded_countdowns):
    app, frames, events, _ = ad_trial
    original = ad_board()
    end = ad_board(.39, 1, 307, '09：59')
    frames.extend([original]*3 + [toutiao_page(('3秒后可领奖励×', .78, .05)),
                                  toutiao_page(('领取成功×', .85, .05)), end])
    assert app.run('ad', original) == (end, 'complete')
    assert [event[0] for event in events] == ['领福利', '滚动', '关闭广告']
    assert recorded_countdowns == [3]


def test_toutiao_retry_rechecks_progress_at_tap_time(ad_trial, monkeypatch, recorded_countdowns):
    app, frames, events, _ = ad_trial
    original, moved = ad_board(), ad_board(.39)
    end = ad_board(.39, 1, 307, '09：59')
    frames.extend([original]*3 + [moved, end, end])

    def tap(page, locate):
        if page is moved:
            assert locate(page).text == '领福利'
            assert locate(end) is None
            raise toutiao.UnstableTarget('任务行已更新')
        events.append((locate(page).text, locate(page).y))

    monkeypatch.setattr(app, '_tap', tap)
    assert app.run('ad', original) == (end, 'complete')
    assert [event[0] for event in events] == ['领福利', '滚动']


def test_toutiao_retry_never_replays_uncertain_input(ad_trial, monkeypatch):
    app, frames, events, _ = ad_trial
    original, moved = ad_board(), ad_board(.39)
    frames.extend([original]*3 + [moved])

    def tap(page, locate):
        events.append((locate(page).text, locate(page).y))
        if page is moved:
            raise device.AdbTransportError('error: closed')

    monkeypatch.setattr(app, '_tap', tap)
    with pytest.raises(device.AdbTransportError):
        app.run('ad', original)
    assert [event[0] for event in events] == ['领福利', '滚动', '领福利']


def test_toutiao_does_not_use_previous_ad_progress_for_an_extra_offer(ad_trial):
    app, frames, events, _ = ad_trial
    original = ad_board()
    frames.extend([toutiao_offer('120金币')] + [ad_board(.39, 1, 307, '09：59')]*5)
    with pytest.raises(toutiao.TaskError, match='不重复点击'):
        app.run('ad', original)
    assert [event[0] for event in events] == ['领福利', '领取奖励']


def test_toutiao_ad_progress_confirms_missed_receipt_without_another_tap(ad_trial):
    app, frames, events, _ = ad_trial
    original, end = ad_board(), ad_board(.39, 1, 307, '09：59')
    frames.extend([toutiao_page(('2秒后可领奖励', .78, .05)), original, end, end])
    assert app.run('ad', original) == (end, 'complete')
    assert events == [('领福利', .73)]


@pytest.mark.parametrize('change', ['timer', 'unknown', 'balance', 'transient', 'cooldown', 'unrelated', 'total'])
def test_toutiao_ad_does_not_retry_after_ambiguous_return(ad_trial, change):
    app, frames, events, waits = ad_trial
    original = ad_board()
    back = ad_board()
    if change == 'timer':
        frames.append(toutiao_page(('3秒后可领奖励', .78, .05)))
    elif change == 'unknown':
        frames.append(toutiao_page())
    elif change == 'balance':
        back = ad_board(balance=300)
    elif change == 'transient':
        frames.append(ad_board(balance=300))
    elif change == 'cooldown':
        back = ad_board(button='09：50')
    elif change == 'total':
        back = ad_board(done=1)
        back.lines[3].text = '已完成1/20次'
    else:
        back.lines[3].text = '广告任务暂不可用'
    frames.extend([back]*5)
    with pytest.raises(toutiao.TaskError, match='不重复点击'):
        app.run('ad', original)
    assert events == [('领福利', .73)]
    assert sum(waits) < 30


@pytest.mark.parametrize('suffix', ['', '>', '›', '〉', '》', '＞'])
def test_toutiao_task_page_accepts_the_cash_header(suffix):
    page = toutiao_page(('现金收益' + suffix, .18, .12), ('金币114', .16, .18),
                        ('首页', .10, .93), ('赚钱', .50, .93))
    assert toutiao._task_page(page)
    assert toutiao._coins(page) == 114
    assert toutiao._top_summary(toutiao_page(('现金收益' + suffix, .15, .118), ('赚钱', .5, .93)))
    scrolled = toutiao_page(('搜索得金币', .28, .42), ('听书赚金币', .22, .58),
                            ('首页', .10, .93), ('赚钱', .50, .93))
    assert toutiao._task_page(scrolled)
    assert not toutiao._task_page(toutiao_page(('首页', .10, .93), ('赚钱', .50, .93)))


@pytest.mark.parametrize('key', ['ad', 'chest'])
def test_toutiao_top_recognizes_balance_when_header_is_missing(monkeypatch, key):
    page = toutiao_page(('做任务领金币', .5, .058), ('．金币28', .138, .188),
                        ('开宝箱得金币', .849, .852), ('看广告赚钱', .85, .31))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS[key])
    monkeypatch.setattr(app, '_scroll', lambda *a, **kw: pytest.fail('已在顶部'))
    assert toutiao._coins(app.top(page)) == 28


def test_toutiao_top_recovers_header_and_balance_from_crop(monkeypatch):
    page = toutiao_page(('做任务领金币', .5, .058), ('开宝箱得金币', .849, .852), png=b'frame')
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])

    def crop(screen, bounds):
        assert screen is page and bounds[2] < .45 * page.width and bounds[3] < .25 * page.height
        return [ocr.Line('现金收益〉', .15, .12, .14, .01), ocr.Line('金币1,200', .14, .19, .12, .01)]

    monkeypatch.setattr(ocr, 'read_crop', crop)
    result = app.top(page)
    assert toutiao._coins(result) == 1200
    assert toutiao._chest_entry(result).text == '开宝箱得金币'
    assert toutiao._coins(page) is None


def test_toutiao_top_uses_stationary_shortcut_row_only_with_reading_task(monkeypatch):
    row = [('做任务领金币', .5, .058), ('走路赚金币', .15, .313), ('吃饭赚金币', .38, .313),
           ('睡觉赚金币', .62, .314)]
    assert not toutiao._top_shortcuts(toutiao_page(*row))
    page = toutiao_page(*row, ('看头条赚金币', .20, .39))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['ad'])
    swipes = []
    monkeypatch.setattr(app, 'read', lambda: page)
    monkeypatch.setattr(app, '_scroll', lambda screen, down: swipes.append(down))
    assert app.top(page) is page
    assert swipes == [False]
    assert toutiao._coins(page) is None


def test_toutiao_top_rechecks_transient_loss_and_the_last_swipe(monkeypatch):
    header = ('做任务领金币', .5, .06)
    first = toutiao_page(header, ('搜索得金币', .24, .35))
    last = toutiao_page(header, ('现金收益〉', .15, .12), ('金币0', .14, .19))
    frames = iter([toutiao_page(), *([first] * 9), last])
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['ad'])
    swipes = []
    monkeypatch.setattr(app, 'read', frames.__next__)
    monkeypatch.setattr(app, '_scroll', lambda page, down: swipes.append(down))
    assert app.top(first) is last
    assert swipes == [False] * 10


def test_toutiao_does_not_repeat_failed_top_or_start_task_on_stalled_list(monkeypatch):
    page = toutiao_page(('做任务领金币', .5, .06), ('开宝箱得金币', .85, .85),
                        ('看广告赚钱', .23, .34), ('最高得300金币', .23, .37), ('领福利', .84, .35))
    phone = SimpleNamespace(serial='test', connect=lambda: None)
    app = toutiao.Toutiao(phone, toutiao.TASKS['ad'])
    swipes, records = [], []
    monkeypatch.setattr(toutiao, 'Adb', lambda _: phone)
    monkeypatch.setattr(toutiao, 'Toutiao', lambda *_: app)
    monkeypatch.setattr(app, 'read', lambda: page)
    monkeypatch.setattr(app, 'open', lambda: None)
    monkeypatch.setattr(app, '_scroll', lambda screen, down: swipes.append(down))
    monkeypatch.setattr(app, 'run', lambda *_: pytest.fail('顶部未确认，不应启动任务'))
    monkeypatch.setattr(app, '_capture_or_reopen', lambda: pytest.fail('置顶失败后不应重复导航'))
    monkeypatch.setattr(toutiao.log, 'init_run', lambda *_: SimpleNamespace(close=lambda **kw: None))
    monkeypatch.setattr(toutiao.earnings, 'start', lambda *a, **kw: SimpleNamespace(
        finish=lambda after, status: records.append((after, status))))
    assert toutiao.main(['--task', 'ad']) == 1
    assert swipes == [False, False]
    assert records == [(None, 'unconfirmed')]


def test_toutiao_recognizes_floating_chest_near_bottom_and_crops_on_missed_text(monkeypatch):
    header = ('做任务领金币', .503, .058)
    ready = toutiao_page(header, ('去添加', .834, .797), ('开宝箱得金币', .851, .9044))
    assert toutiao._chest_entry(ready).text == '开宝箱得金币'
    missed = toutiao_page(header, ('去添加', .834, .797), png=b'frame')

    def read_crop(page, bounds):
        assert page is missed and bounds[1] < .9044 * page.height < bounds[3]
        return [ocr.Line('开宝箱得金市', .851, .9044, .174, .014)]

    monkeypatch.setattr(ocr, 'read_crop', read_crop)
    assert toutiao._chest_entry(missed).text == '开宝箱得金市'


def test_toutiao_handles_cooldown_at_floating_chest_position_without_tapping(monkeypatch):
    page = toutiao_page(('做任务领金币', .503, .058), ('1分50秒', .85, .9044), ('开宝箱得金币', .85, .71))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])
    monkeypatch.setattr(app, '_tap', lambda *args: pytest.fail('cooling chest was tapped'))
    assert app.run('chest', page) == (page, 'skipped')


def test_toutiao_waits_for_delayed_coin_balance_after_success(monkeypatch):
    board = ('做任务领金币', .50, .06)
    old = toutiao_page(board, ('金币510', .15, .19))
    updated = toutiao_page(board, ('金币528', .15, .19))
    app = toutiao.Toutiao(SimpleNamespace(), toutiao.TASKS['chest'])
    monkeypatch.setattr(app, 'read', iter((old, updated, updated, updated)).__next__)
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(sleep=lambda _: None))
    assert app.settled_coins(old, 'complete') == 528


def test_toutiao_uses_desktop_icon_only_when_app_is_not_open(monkeypatch):
    launcher = 'example.launcher'
    states = iter(('other.app/Activity', launcher + '/Home', toutiao.PACKAGE + '/Main'))
    actions = []
    phone = SimpleNamespace(foreground=lambda: next(states), key=actions.append,
                            run=lambda *args, **kwargs: b'package:app.apk' if 'path' in args else b'example.launcher/.Home',
                            open_app=lambda pkg: pytest.fail('launcher icon should have been used'))
    app = toutiao.Toutiao(phone, toutiao.TASKS['chest'])
    desktop = toutiao_page(('今日头条', .50, .62))
    monkeypatch.setattr(app, '_capture', lambda package: desktop)
    monkeypatch.setattr(app, '_tap', lambda page, locate, *, package: actions.append((package, locate(page).text)))
    monkeypatch.setattr(toutiao, 'time', SimpleNamespace(sleep=lambda _: None))
    app.open()
    assert actions == ['KEYCODE_HOME', (launcher, '今日头条')]
    phone.foreground = lambda: toutiao.PACKAGE + '/Main'
    actions.clear()
    app.open()
    assert not actions


@pytest.mark.parametrize('amount', [67, 99, 100, 185])
def test_soda_recognizes_amount_from_active_offer(amount):
    line = ocr.Line
    screen = ocr.Screen(b'', 100, 200, [line('再看1个视频', .5, .36, .20, .04),
                        line(f'{amount}金币', .5, .43, .20, .04),
                        line('继续观看', .50, .52, .15, .04), line('坚持退出', .50, .61, .15, .04)])
    offer = soda._ad_offer(screen)
    assert offer is not None and offer.coins == amount
    assert offer.resume.text == '继续观看' and offer.exit.text == '坚持退出'


def test_soda_listen_ad_button_ignores_task_card_and_split_ocr():
    offer = ocr.Line('看广告再领120金币', .50, .58, .28, .03)
    card = ocr.Line('看视频赚金币', .40, .70, .22, .02)
    fragment = ocr.Line('看广告再领', .50, .55, .18, .02)
    assert soda._select_reward_ad([offer, card]).text == offer.text
    assert soda._select_reward_ad([fragment, offer]).text == offer.text
    assert soda.TASKS['video'].name == '连续刷视频赚金币'


def test_soda_end_card_close_stays_on_the_icon():
    screen = ocr.Screen(b'', 1080, 2400, [
        ocr.Line('广告', .166, .039, .063, .015),
        ocr.Line('继续观看×', .917, .061, .156, .016),
    ])
    close = soda._ad_close_control(screen)
    assert close is not None and close.text == '×'
    assert 0.89 <= close.x <= 0.93
    assert close.max_x <= 0.93


def test_soda_merged_end_card_uses_focused_close_bounds(monkeypatch):
    screen = ocr.Screen(b'image', 1080, 2400, [
        ocr.Line('广告', .16, .05, .06, .02),
        ocr.Line('反馈 继续观看 ×', .775, .051, .302, .014),
    ])
    focused = ocr.Line('继续观看×', .849, .050, .156, .013)
    crops = []

    def read_crop(page, bounds):
        assert page is screen
        crops.append(bounds)
        return [focused]

    monkeypatch.setattr(ocr, 'read_crop', read_crop)
    close = soda._ad_close_control(screen)
    assert crops == [(788, 58, 1048, 187)]
    assert close is not None and close.text == '×'
    assert close.y == focused.y
    assert 0.90 < close.min_x < close.max_x < 0.93


def test_soda_retries_the_end_card_close_until_the_offer_appears(monkeypatch):
    end = toutiao_page(('广告', .16, .04), ('反馈', .72, .05), ('继续观看×', .917, .061))
    offer = toutiao_page(('再看一个视频额外获得', .50, .384), ('+50金币', .50, .442),
                         ('领取奖励', .50, .528), ('坚持退出', .499, .593))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .4), ('开心收下', .50, .58))
    frames = iter((end, offer, receipt))
    actions = []
    app = SimpleNamespace(adb=SimpleNamespace(key=lambda name: actions.append((name, None))),
                          capture_in_app=frames.__next__,
                          tap_line=lambda line, page: actions.append((line.text, page)),
                          check_foreground=lambda: None)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert soda._wait_for_coin_ad(app, end, feed=False, budget=150, awaiting_new=False,
                                 observe_time=lambda _: None, return_to_reward=True) is True
    assert [item[0] for item in actions] == ['×', '×', '坚持退出']


def test_soda_merged_end_card_tries_back_once_after_two_closes(monkeypatch):
    end = ocr.Screen(b'', 1080, 2400, [
        ocr.Line('广告', .16, .05, .06, .02),
        ocr.Line('反馈继续观看×', .775, .051, .302, .014),
    ])
    counting = ocr.Screen(b'', end.width, end.height, [
        *end.lines, ocr.Line('5秒后可领奖励', .30, .05, .18, .02),
    ])
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .4), ('开心收下', .50, .58))
    frames = iter((end, end, end, receipt))
    actions = []
    app = SimpleNamespace(adb=SimpleNamespace(key=actions.append), capture_in_app=frames.__next__,
                          tap_line=lambda line, _page: actions.append(line.text), check_foreground=lambda: None)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(progress, 'wait_observed_ad', lambda *_: None)
    assert soda._wait_for_coin_ad(app, counting, feed=False, budget=150, awaiting_new=False,
                                 observe_time=lambda seconds: actions.append(seconds), return_to_reward=True)
    assert actions == [5, '×', '×', 'KEYCODE_BACK']


def test_soda_live_icon_accepts_the_header_cross_and_skips_a_square():
    from io import BytesIO

    from PIL import Image

    image = Image.new("RGB", (720, 1600), (8, 8, 8))
    pixels = image.load()
    for y in range(87, 109):
        for x in range(667, 689):
            dx, dy = (x - 667) / 21, (y - 87) / 21
            if abs(dx - dy) <= 0.28 or abs(dx + dy - 1) <= 0.28:
                pixels[x, y] = (245, 245, 245)
    for y in range(90, 112):
        for x in range(500, 522):
            pixels[x, y] = (245, 245, 245)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    screen = ocr.Screen(buffer.getvalue(), 720, 1600, [])
    icon = soda._ad_live_icon(screen)
    assert icon is not None and icon.text == "×"
    assert abs(icon.x - 678 / 720) < 0.02
    assert abs(icon.y - 98 / 1600) < 0.01


def test_soda_close_reads_a_garbled_continue_badge():
    for label in ("反馈警续观看×", "反馈，续观看×"):
        screen = toutiao_page(("广告", .16, .04), (label, .80, .055))
        close = soda._ad_close_control(screen)
        assert close is not None and close.text == "×"


def test_soda_unread_watch_page_asks_for_a_return_to_the_task(monkeypatch):
    blank = toutiao_page(("加载中", .50, .50))
    board = toutiao_page(("看视频赚金币", .30, .42), ("去完成", .82, .42))
    monkeypatch.setattr(soda, "_watch_page", lambda screen: "board" if any(
        line.text == "看视频赚金币" for line in screen.lines) else None)
    monkeypatch.setattr(soda, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda *_args: None))
    shown = {"screen": blank}
    app = SimpleNamespace(capture_in_app=lambda: shown["screen"])
    with pytest.raises(soda.UnknownWatchPage):
        soda._wait_watch_page(app, blank, failure="点击去完成后未确认进入视频页或出现奖励")
    shown["screen"] = board
    with pytest.raises(soda.UnconfirmedAd) as rejected:
        soda._wait_watch_page(app, board, accept=lambda state, _screen: state != "board",
                              failure="点击去完成后未确认进入视频页或出现奖励")
    assert type(rejected.value) is soda.UnconfirmedAd


def test_soda_watch_returns_to_the_task_page_when_the_opened_page_is_unreadable(monkeypatch):
    board = toutiao_page(("看视频赚金币", .30, .42))
    button = ocr.Line("去完成", .82, .42, .12, .03)
    anchor = ocr.Line("看视频赚金币", .30, .42, .20, .03)
    row = soda.FortuneRow(board, anchor, None, button)
    waits = {"n": 0}
    backs = []

    def wait(_session, _screen, **_kwargs):
        waits["n"] += 1
        if waits["n"] == 1:
            return "board", board
        raise soda.UnknownWatchPage("点击去完成后未确认进入视频页或出现奖励，保留当前页面")

    monkeypatch.setattr(soda, "_wait_watch_page", wait)
    monkeypatch.setattr(soda, "_back_to_watch_page", lambda _session, _failure: backs.append("back") or ("board", board))
    monkeypatch.setattr(soda, "_fortune_row", lambda _screen, _key: row)
    monkeypatch.setattr(soda, "_watch_claim_target", lambda _row: None)
    monkeypatch.setattr(soda, "_watch_remaining", lambda _row: 12)
    monkeypatch.setattr(soda, "report", lambda *_args, **_kwargs: None)
    taps = []
    app = SimpleNamespace(capture_in_app=lambda: board, tap_line=lambda line, _page: taps.append(line.text))
    with pytest.raises(soda.UnconfirmedAd, match="点击去完成后未确认进入视频页或出现奖励"):
        soda._task_watch(app, initial=board)
    assert taps == ["去完成", "去完成"]
    assert backs == ["back", "back"]


def test_soda_watch_ad_closes_a_live_room_before_any_countdown(monkeypatch):
    from io import BytesIO

    from PIL import Image

    image = Image.new("RGB", (720, 1600), (8, 8, 8))
    pixels = image.load()
    for y in range(87, 109):
        for x in range(667, 689):
            dx, dy = (x - 667) / 21, (y - 87) / 21
            if abs(dx - dy) <= 0.28 or abs(dx + dy - 1) <= 0.28:
                pixels[x, y] = (245, 245, 245)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    live = ocr.Screen(buffer.getvalue(), 720, 1600, [ocr.Line("说点什么", .20, .92, .12, .02)])
    reward = toutiao_page(("恭喜看视频获得奖励", .50, .40), ("开心收下", .50, .58))
    frames = iter((live, reward))
    taps = []
    elapsed = []
    app = SimpleNamespace(
        capture_in_app=lambda: next(frames),
        check_foreground=lambda: None,
        adb=SimpleNamespace(foreground=lambda: "com.luna.music/com.luna.biz.live.plugin.LunaDefaultLivePlayerActivity",
                            key=lambda name: None),
        tap_line=lambda line, page: taps.append(line.text),
    )
    monkeypatch.setattr(soda, "time", SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    assert soda._wait_for_coin_ad(app, live, feed=False, budget=30, awaiting_new=False,
                                  observe_time=lambda _seconds: None, return_to_reward=True)
    assert taps == ["×"]


def test_soda_watch_page_settles_a_live_room_before_browsing(monkeypatch):
    live = toutiao_page(("说点什么", .20, .92))
    board = toutiao_page(("看视频赚金币", .30, .40), ("去完成", .80, .40))
    frames = iter((board,))
    watched = []
    still_live = {"value": True}
    session = SimpleNamespace(capture_in_app=frames.__next__)

    def player(_session):
        return still_live["value"]

    def watch(*_args, **kwargs):
        watched.append(kwargs)
        still_live["value"] = False

    monkeypatch.setattr(soda, "_soda_live_player", player)
    monkeypatch.setattr(soda, "_ad_live_icon", lambda screen: ocr.Line("×", .94, .06, .03, .02) if screen is live else None)
    monkeypatch.setattr(soda, "_watch_ad", watch)
    monkeypatch.setattr(soda, "_watch_page", lambda screen: "board" if screen is board else None)
    page, screen = soda._wait_watch_page(session, live, failure="未确认看视频任务的起始页面")
    assert page == "board" and screen is board
    assert watched == [{"initial": live, "return_to_reward": True, "return_to_watch": True}]


def test_soda_listen_resumes_a_live_player_before_leaving(monkeypatch):
    live = toutiao_page(('说点什么', .20, .92))
    board = toutiao_page(('听歌赚金币', .30, .40))
    frames = iter((live, board))
    watched = []
    session = SimpleNamespace(capture_in_app=frames.__next__)
    monkeypatch.setattr(soda, '_soda_live_player', lambda _session: True)
    monkeypatch.setattr(soda, '_watch_ad', lambda *_args, **kwargs: watched.append(kwargs))
    monkeypatch.setattr(soda, '_listen_board', lambda screen: screen is board)
    monkeypatch.setattr(soda, '_pending_listen_tiers', lambda _screen: [])
    monkeypatch.setattr(soda, '_scroll_listen_tiers', lambda *_args, **_kwargs: (board, False))
    monkeypatch.setattr(soda, '_ensure_fortune', lambda *_args, **_kwargs: pytest.fail('直播间未结算就回福利'))
    assert soda._task_listen(session) == '没有识别到「待领取」听歌档位'
    assert watched == [{'initial': live, 'return_to_reward': True}]


def test_soda_listen_settles_a_stuck_ad_before_opening_welfare(monkeypatch):
    end = toutiao_page(('广告', .16, .04), ('继续观看×', .92, .06))
    board = toutiao_page(('听歌赚金币', .30, .40))
    frames = iter((end, board))
    watched = []
    session = SimpleNamespace(capture_in_app=frames.__next__)
    monkeypatch.setattr(soda, '_watch_ad', lambda *_args, **kwargs: watched.append(kwargs))
    monkeypatch.setattr(soda, '_listen_board', lambda screen: screen is board)
    monkeypatch.setattr(soda, '_pending_listen_tiers', lambda _screen: [])
    monkeypatch.setattr(soda, '_scroll_listen_tiers', lambda *_args, **_kwargs: (board, False))
    monkeypatch.setattr(soda, '_ensure_fortune', lambda *_args, **_kwargs: pytest.fail('广告未结算就回福利'))
    assert soda._task_listen(session) == '没有识别到「待领取」听歌档位'
    assert watched == [{'initial': end, 'return_to_reward': True}]


def test_soda_auto_listen_keeps_a_stuck_ad_for_the_task(monkeypatch):
    end = toutiao_page(('广告', .16, .04), ('继续观看×', .92, .06))
    started = []
    session = SimpleNamespace(capture_in_app=lambda: end, adb=SimpleNamespace(serial='test'),
                              coins=lambda: None)
    monkeypatch.setattr(soda, '_start_fortune_task', lambda *_args, **_kwargs: started.append('fortune'))
    monkeypatch.setitem(soda.AUTO_TASKS, 'listen', lambda *_args, **_kwargs: '已接着结算卡住的广告')
    monkeypatch.setattr(soda.earnings, 'start', lambda *_args, **_kwargs: SimpleNamespace(finish=lambda *_a, **_k: None))
    monkeypatch.setattr(soda, 'coins_on', lambda *_args, **_kwargs: None)
    assert soda.auto_run(session, 'listen') == 0
    assert started == []


def test_soda_listen_reward_watches_the_dialog_button(monkeypatch):
    dialog = ocr.Screen(b'', 1080, 2400, [
        ocr.Line('恭喜听歌获得奖励', .50, .40, .30, .03),
        ocr.Line('看广告再领120金币', .50, .58, .28, .03),
        ocr.Line('看视频赚金币', .40, .70, .22, .02),
    ])
    board = ocr.Screen(b'', 1080, 2400, [ocr.Line('听歌赚金币', .30, .40, .20, .03)])
    frames = iter((dialog, board))
    taps = []
    session = SimpleNamespace(
        tap_line=lambda line, page: taps.append(line.text),
        capture_in_app=frames.__next__,
    )
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _seconds: None))
    monkeypatch.setattr(soda, '_watch_ad', lambda *args, **kwargs: None)
    assert soda._finish_listen_reward(session, dialog) == (board, None)
    assert taps == ['看广告再领120金币']


def soda_split_assets(*extra):
    return toutiao_page(
        ('福利中心', .29, .056), ('金币收益O', .25, .160), ('现金收益', .75, .160),
        ('去提现》', .25, .233), ('2590', .75, .192), ('做任务赚金币', .20, .291),
        ('听歌贝兼金币', .26, .338), ('逛街贝兼金币', .27, .534), *extra,
    )


def test_soda_rewind_confirms_split_assets_before_full_auto_scan():
    page = soda_split_assets(('8140', .25, .192), ('去逛街', .85, .547))
    swipes = []
    app = SimpleNamespace(capture_in_app=lambda: page, scroll=lambda **kw: swipes.append(kw['down']))
    top = soda._start_fortune_task(app)
    assert swipes == [False]
    assert soda.coins_on(top, retry_numbers=True) == 8140
    state, entry = soda._scan_full_auto_task(app, 'shop', top)
    assert entry is not None and state.button.text == '去逛街'


def test_soda_split_assets_partial_ocr_and_ambiguous_amounts(monkeypatch):
    page = soda_split_assets()
    focused = soda_split_assets(('8,140', .25, .192))
    monkeypatch.setattr(ocr, 'read_crop', lambda *_: focused.lines)
    assert soda.coins_on(page) is None
    assert soda.coins_on(page, retry_numbers=True) == 8140
    incomplete = toutiao_page(('福利中心', .29, .056), ('听歌赚金币', .25, .338))
    assert soda._fortune_list_top(incomplete)
    assert soda.coins_on(incomplete, retry_numbers=True) == 8140
    ambiguous = soda_split_assets(('80', .23, .192), ('90', .28, .192))
    assert soda.coins_on(ambiguous, retry_numbers=True) is None


def test_soda_split_assets_accepts_acceleration_banner_when_control_is_missing():
    page = toutiao_page(('福利中心', .29, .056), ('金币1.2倍加速中', .35, .113),
                        ('金币收益0', .25, .160), ('现金收益', .75, .160), ('8140', .25, .192))
    assert soda._fortune_list_top(page)
    assert soda.coins_on(page) == 8140


def test_soda_rewind_rejects_stationary_collapsed_header_and_reward_overlay():
    collapsed = toutiao_page(('福利中心', .29, .056), ('金币收益8140', .25, .105),
                             ('现金收益', .75, .105), ('翻卡赢金币', .25, .45), ('看视频赚金币', .25, .65))
    app = SimpleNamespace(capture_in_app=lambda: collapsed, scroll=lambda **kw: None)
    with pytest.raises(soda.UnconfirmedAd, match='初始位置'):
        soda._rewind_fortune(app, collapsed)
    assert soda.coins_on(collapsed) == 8140
    assert not soda._task_list_open(soda_split_assets(('恭喜累计获得奖励', .5, .4)))


def test_soda_watch_popup_compact_balance_needs_unique_adjacent_digits():
    labels = [('福利中心', .29, .056), ('金币收益', .105, .103), ('丶22271', .21, .101)]
    cash = ('现金收益25．90', .46, .103)
    assert soda.coins_on(toutiao_page(*labels, cash)) == 22271
    assert soda.coins_on(toutiao_page(*labels)) is None
    assert soda.coins_on(toutiao_page(*labels, cash, ('126', .32, .103))) is None
    assert soda.coins_on(toutiao_page(*labels[:2], cash, ('126', .31, .101))) is None


def test_soda_original_asset_card_still_reads_amount_above_label():
    page = toutiao_page(('福利中心', .29, .056), ('我的资产', .18, .13),
                        ('金币收益', .15, .207), ('9243', .15, .177), ('现金收益', .51, .207))
    assert soda._fortune_list_top(page)
    assert soda.coins_on(page) == 9243


def soda_listen_board(balance, *tiles, pending_coins=1704):
    labels = [('福利中心', .29, .056), ('金币收益', .15, .207), (str(balance), .15, .177),
              ('听歌赚金币', .28, .314), (f'还有{pending_coins}金币待领取，今日有效', .28, .344)]
    for x, amount in tiles:
        labels.extend((('待领取', x, .390), (str(amount), x, .440)))
    return toutiao_page(*labels)


def test_soda_listen_accepts_next_card_filling_the_same_position(monkeypatch):
    before = soda_listen_board(9243, (.24, 120), (.39, 216))
    after = soda_listen_board(9365, (.24, 216), (.39, 108))
    tile = soda._pending_listen_tiers(before)[0]
    session = SimpleNamespace(capture_in_app=lambda: pytest.fail('后续卡片已经换到原位置'))
    assert soda._confirm_listen_tier(session, after, before, tile, before=9243, receipt_amount=None) == (
        after, 9365, False)


@pytest.mark.parametrize('evidence', ['balance', 'receipt', 'pending_total', None])
def test_soda_listen_rechecks_credit_when_the_visible_card_stays_unchanged(monkeypatch, evidence):
    first = soda_listen_board(9243, (.24, 120), (.39, 216))
    balance = 9365 if evidence == 'balance' else 9243
    remaining = 1584 if evidence == 'pending_total' else 1704
    stale = soda_listen_board(balance, (.24, 120), (.39, 216), pending_coins=remaining)
    session = SimpleNamespace(capture_in_app=lambda: stale)
    tile = soda._pending_listen_tiers(first)[0]
    receipt = 122 if evidence == 'receipt' else None
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    if evidence is None:
        with pytest.raises(soda.UnresolvedScreen, match='档位的状态未更新'):
            soda._confirm_listen_tier(session, stale, first, tile, before=9243, receipt_amount=receipt)
    else:
        assert soda._confirm_listen_tier(session, stale, first, tile, before=9243, receipt_amount=receipt) == (
            stale, balance, True)


def test_soda_listen_full_auto_claims_one_tier_then_stops(monkeypatch):
    first = soda_listen_board(9243, (.24, 120), (.39, 216))
    after = soda_listen_board(9365, (.39, 216))
    frames = iter((first, after, after, after, after))
    taps = []
    app = SimpleNamespace(capture_in_app=frames.__next__, tap_line=lambda line, page: taps.append(line.x))
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(soda, '_finish_listen_reward', lambda *_args, **_kwargs: (after, 120))
    assert soda._task_listen(app, one_tier=True) == '已领取 1 个听歌档位，交接下一项任务'
    assert taps == [.24]


def test_soda_full_auto_hands_off_when_last_listen_tier_moves_after_credit(monkeypatch):
    first = soda_listen_board(10210, (.85, 720))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .40), ('开心收下', .50, .57))
    top = soda_split_assets(('11080', .25, .192), ('看视频赚金币', .28, .70), ('待领取', .85, .78))
    top.lines = [line for line in top.lines if not line.text.startswith('听歌')]
    frames = iter([first, receipt, top, top])
    clicks, credits, outcomes = [], [], []
    app = SimpleNamespace(adb=SimpleNamespace(serial='test'), capture_in_app=frames.__next__,
                          tap_line=lambda line, page: clicks.append(line.text), coins=lambda: 11080)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(soda.earnings, 'start', lambda *args, **kw: SimpleNamespace(
        finish=lambda after, status: outcomes.append((after, status))))
    monkeypatch.setattr(progress, 'coin_event', lambda task, amount: credits.append(amount))
    button = ocr.Line('领金币', .85, .32, .10, .02)
    assert soda.auto_run(app, 'listen', prepared=(first, (first, button)), one_tier=True) == 0
    assert clicks == ['待领取', '开心收下']
    assert credits == [870]
    assert outcomes == [(11080, 'complete')]


def test_soda_listen_relocates_daily_done_row_if_balance_is_unavailable(monkeypatch):
    first = soda_listen_board(10210, (.85, 720))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .40), ('开心收下', .50, .57))
    top = toutiao_page(('福利中心', .29, .056), ('逛街赚金币', .27, .34))
    done = toutiao_page(('福利中心', .29, .056), ('金币收益11080', .14, .103),
                        ('听歌贝兼金币最高1848', .267, .593), ('明日再来', .116, .623),
                        ('已领取', .852, .606), ('签到得金币', .216, .684))
    frames = iter([first, receipt, top, top])
    clicks, searches = [], []
    app = SimpleNamespace(capture_in_app=frames.__next__, tap_line=lambda line, page: clicks.append(line.text))

    def locate(session, key, *, row_only):
        searches.append((key, row_only))
        return done, soda._entry_anchor(done, key)

    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(soda, '_locate_entry', locate)
    assert soda._task_listen(app) == '共领取 1 个听歌档位'
    assert searches == [('listen', True)]
    assert clicks == ['待领取', '开心收下']


def test_soda_listen_single_task_relocates_the_remaining_pending_tier(monkeypatch):
    first = soda_listen_board(10210, (.85, 720))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .40), ('开心收下', .50, .57))
    top = toutiao_page(('福利中心', .29, .056), ('金币收益11080', .14, .103),
                       ('看视频赚金币', .28, .34), ('待领取', .24, .415))
    remaining = soda_listen_board(11080, (.39, 216), pending_coins=216)
    done = soda_listen_board(11296, pending_coins=0)
    frames = iter([first, receipt, top, top, receipt, done])
    clicks = []
    app = SimpleNamespace(capture_in_app=frames.__next__, tap_line=lambda line, page: clicks.append(line.x))
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(soda, '_locate_entry', lambda *args, **kw: (remaining, soda._entry_anchor(remaining, 'listen')))
    assert soda._task_listen(app) == '共领取 2 个听歌档位'
    assert clicks == [.85, .50, .39, .50]


@pytest.mark.parametrize('state', ['unchanged', 'ad', 'popup', 'unknown'])
def test_soda_listen_missing_row_requires_credit_or_a_verified_task_row(monkeypatch, state):
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .40), ('开心收下', .50, .57))
    page = toutiao_page(('福利中心', .29, .056), ('金币收益10210', .14, .103))
    if state == 'ad':
        page = toutiao_page(('广告', .15, .05), ('福利中心', .29, .056),
                            ('金币收益11080', .14, .103), ('听歌赚金币', .28, .34))
    elif state == 'popup':
        page = receipt
    elif state == 'unknown':
        page = toutiao_page(('金币收益11080', .14, .103))
    clicks, searches = [], []
    app = SimpleNamespace(capture_in_app=lambda: page, tap_line=lambda line, page: clicks.append(line.text))
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(soda, '_locate_entry', lambda session, key, **kwargs: searches.append(key))
    with pytest.raises(soda.UnresolvedScreen, match='未确认返回档位'):
        soda._finish_listen_reward(app, receipt, 10210)
    assert searches == (['listen'] if state == 'unchanged' else [])
    assert clicks == ['开心收下']


def test_soda_listen_full_auto_skips_when_no_tier_is_ready(monkeypatch):
    board = soda_listen_board(9243)
    app = SimpleNamespace(capture_in_app=lambda: board, tap_line=lambda *_args: None)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    with pytest.raises(soda.TierNotReady, match='没有识别到'):
        soda._task_listen(app, one_tier=True)


def test_soda_listen_skips_a_stale_credited_card_and_claims_the_other_pending_card(monkeypatch):
    first = soda_listen_board(9243, (.24, 120), (.39, 216))
    stale = soda_listen_board(9365, (.24, 120), (.39, 216))
    last = soda_listen_board(9581, (.24, 120))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .40), ('开心收下', .50, .59))
    rewards = iter((stale, last))
    frames = [first]
    taps = []

    def tap(line, screen):
        taps.append(line.x)
        frames.append(receipt)

    app = SimpleNamespace(capture_in_app=lambda: frames.pop(0) if frames else stale, tap_line=tap)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(soda, '_finish_listen_reward', lambda *_: (next(rewards), None))
    assert '共领取 2 个听歌档位' in soda._task_listen(app)
    assert taps == [.24, .39]


def test_soda_listen_rechecks_remaining_cards_after_the_pending_total_refreshes(monkeypatch):
    first = soda_listen_board(9243, (.24, 120), pending_coins=240)
    stale = soda_listen_board(9365, (.24, 120), pending_coins=240)
    inconsistent = soda_listen_board(9365, (.24, 120), pending_coins=116)
    refreshed = soda_listen_board(9365, (.24, 120), pending_coins=120)
    done = soda_listen_board(9487, pending_coins=0)
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .40), ('开心收下', .50, .59))
    frames = iter((first, receipt, *([stale] * 4), inconsistent, refreshed, receipt))
    rewards = iter((stale, done))
    taps = []
    app = SimpleNamespace(capture_in_app=frames.__next__, tap_line=lambda line, page: taps.append(page))
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(soda, '_finish_listen_reward', lambda *_: (next(rewards), None))
    assert soda._task_listen(app) == '共领取 2 个听歌档位'
    assert taps == [first, refreshed]


@pytest.mark.parametrize(('amount', 'full_hint', 'action'), [(50, True, '坚持退出'), (100, False, '领取奖励')])
def test_soda_watch_recovers_ad_offer_when_full_screen_ocr_misses_controls(monkeypatch, amount, full_hint, action):
    closed_ad = toutiao_page(('广告', .1, .05), ('继续观看 ×', .85, .05))
    labels = [('看一个视频额外获得', .472, .385), (str(amount), .442, .446), ('领取励', .512, .527)]
    missed = toutiao_page(*(labels if full_hint else []), ('点击购买', .50, .95), png=b'ad')
    correct = toutiao_page(('再看一个视频额外获得', .50, .384), (f'+{amount}金币', .50, .442),
                           ('领取奖励', .50, .528), ('坚持退出', .499, .593))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .4), ('开心收下', .50, .58))
    frames = iter((missed, receipt))
    actions = []
    app = SimpleNamespace(adb=object(), capture_in_app=frames.__next__,
                          tap_line=lambda line, page: actions.append((line.text, page)))

    def crop(screen, bounds):
        assert screen is missed
        left, top, right, bottom = bounds
        assert all(left < line.x * screen.width < right and top < line.y * screen.height < bottom
                   for line in correct.lines)
        return correct.lines

    monkeypatch.setattr(ocr, 'read_crop', crop)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    assert soda._ad_session_screen(missed) is full_hint
    assert soda._wait_for_coin_ad(app, closed_ad, feed=False, budget=150, awaiting_new=False,
                                 observe_time=lambda _: None, return_to_watch=True,
                                 return_to_reward=True) is (amount < 100)
    assert actions == [('×', closed_ad), (action, missed)]


def test_soda_keeps_unconfirmed_offer_on_screen_when_crop_cannot_read_exit(monkeypatch):
    missed = toutiao_page(('看一个视频额外获得', .47, .385), ('50', .44, .446), png=b'ad')
    incomplete = toutiao_page(('再看一个视频额外获得', .50, .384), ('+50金币', .50, .442),
                              ('领取奖励', .50, .528))
    app = SimpleNamespace(adb=object(), capture_in_app=lambda: missed,
                          tap_line=lambda *_: pytest.fail('未确认对应按钮时点击了弹窗'))
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(ocr, 'read_crop', lambda *_: incomplete.lines)
    with pytest.raises(soda.UnconfirmedAd, match='续看金币或对应按钮未能核实'):
        soda._wait_for_coin_ad(app, missed, feed=False, budget=150, awaiting_new=False,
                              observe_time=lambda _: None, return_to_watch=True)
    assert now < 10


@pytest.mark.parametrize('texts, seconds', [
    (['1秒', '1秒', '1秒'], 1),
    (['1 秒 1 秒 1 秒'], 1),
    (['6秒', '1秒'], None),
    (['1秒2秒1秒'], None),
])
def test_soda_shop_ocr_retries_an_isolated_timer_as_a_strip(monkeypatch, texts, seconds):
    image = Image.new('RGB', (1080, 2400), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((889, 1817, 935, 1860), fill=(248, 255, 163))
    draw.rectangle((936, 1817, 983, 1860), fill=(251, 251, 137))
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    page = toutiao_page(('来自斗音', .865, .628), png=buffer.getvalue())
    widths = []

    def recognize(mask, scale, *, border):
        widths.append(mask.width)
        return [] if len(widths) == 1 else [{'text': text} for text in texts]

    monkeypatch.setattr(soda, '_zoomed_ocr', recognize)
    assert soda._shop_frame(page) == soda.ShopFrame(seconds, badge_visible=True)
    assert widths == [94, 282]


def test_soda_shop_resume_requires_a_verified_floating_timer(monkeypatch):
    assert not soda._shop_resume_screen(toutiao_page(('剩余 1 秒', .5, .4)))
    assert not soda._shop_resume_screen(toutiao_page(('来自斗音', .865, .628)))
    assert not soda._shop_resume_screen(toutiao_page(('广告', .14, .05), ('1秒', .86, .76)))
    assert not soda._shop_resume_screen(toutiao_page(('福利中心', .29, .056),
                                                    ('金币收益17024', .2, .1), ('1秒', .86, .76)))
    monkeypatch.setattr(soda, '_shop_badge', lambda _: soda.ShopFrame(badge_visible=True, daily_done=True))
    assert not soda._shop_resume_screen(toutiao_page(('来自抖音', .86, .63)))


def soda_watch_popup(y, amount=176, title='恭喜看18个视频获得'):
    return toutiao_page(('福利中心', .29, .056), ('金币收益', .105, .103), ('丶22271', .21, .101),
                        ('现金收益25．90', .46, .103), (title, .50, .383), ('+126金币', .50, .479),
                        (f'看广告膨胀领{amount}金币', .50, y))


def test_soda_full_auto_resumes_watch_reward_after_button_slides_down(monkeypatch, recorded_countdowns):
    moving = soda_watch_popup(.505)
    stable = soda_watch_popup(.575)
    assert soda._reward_task(stable) == 'watch' and not soda._task_list_open(stable)
    ad = toutiao_page(('广告', .16, .04), ('18秒后可领奖励', .30, .05))
    end = toutiao_page(('广告', .16, .04), ('反馈', .72, .05), ('继续观看×', .917, .061))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .4), ('开心收下', .50, .58))
    board = soda_split_assets(('22447', .25, .192))
    frames = iter((moving, moving, stable, stable, ad, end, receipt, receipt, board))
    elapsed, taps, outcomes, scans = [], [], [], []
    app = object.__new__(soda.Session)
    app.adb = SimpleNamespace(serial='test')
    app.shop_done_on = None
    app.capture_in_app = lambda: next(frames, board)
    app.profile = SimpleNamespace(pre_tap=lambda: 0, stable_delay=lambda: 0,
                                  rules=SimpleNamespace(num=lambda _: 3), same_bounds=lambda a, b: a == b)
    app.tap_line = lambda line, page: taps.append((line.text, page))

    def start(app, name, before, *, task_key, serial):
        return SimpleNamespace(finish=lambda after, status: outcomes.append(
            (task_key, before, after, status, sum(elapsed))))

    def scan(_app, key, top):
        assert top is board
        scans.append((key, sum(elapsed)))
        return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None

    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(progress, 'wait', lambda *args: elapsed.append(args[-1]))
    monkeypatch.setattr(progress, 'wait_observed_ad', lambda *args: elapsed.append(args[-1]))
    monkeypatch.setattr(soda.earnings, 'start', start)
    monkeypatch.setattr(soda, '_start_fortune_task', lambda _: board)
    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    assert soda.run_full_auto(app) == 0
    assert taps == [('看广告膨胀领176金币', stable), ('×', end), ('开心收下', receipt)]
    assert recorded_countdowns == [18]
    assert len(outcomes) == 1 and outcomes[0][:4] == ('watch', 22271, 22447, 'complete')
    assert scans[0][0] == 'check-in' and scans[0][1] >= outcomes[0][-1] + soda.FULL_AUTO_TASK_GAP


@pytest.mark.parametrize('change', ['unstable', 'other_task', 'price_drop'])
def test_soda_watch_does_not_tap_expired_expansion(monkeypatch, change):
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    initial = soda_watch_popup(.505)
    fresh = soda_watch_popup(.575, 99) if change == 'price_drop' else soda_watch_popup(.575, title='恭喜听歌获得')
    target = None if change == 'unstable' else (fresh.lines[-1], fresh)
    app = SimpleNamespace(stable_target=lambda *args: target,
                          tap_line=lambda *_: pytest.fail('不应点击失效的膨胀按钮'))
    if change == 'price_drop':
        fresh.lines.append(ocr.Line('直接领取', .50, .64, .14, .018))
        board = soda_split_assets(('22397', .25, .192))
        taps = []
        app.tap_line = lambda line, page: taps.append((line.text, page))
        app.capture_in_app = lambda: board
        assert soda._settle_modals(app, initial=initial, watch_reward=True) is board
        assert taps == [('直接领取', fresh)]
    else:
        with pytest.raises(soda.UnconfirmedAd, match='未稳定|弹窗已变化'):
            soda._settle_modals(app, initial=initial, watch_reward=True)


def test_soda_full_auto_ad_opens_shop_and_rechecks_ad_after_settlement(monkeypatch, recorded_countdowns):
    board = soda_split_assets(('21428', .25, .192), ('看广告赚金币', .21, .625), ('去完成', .85, .637))
    button = soda._fortune_row(board, 'ad').button
    shopping = toutiao_page(('逛街得金币', .49, .124), ('浏览30秒可领50金币', .5, .189),
                            ('26秒', .866, .767), ('立即购买', .8, .89))
    reward = toutiao_page(('恭喜获得奖励', .50, .4), ('开心收下', .50, .57))
    settled = soda_split_assets(('21478', .25, .192))
    current = board
    elapsed, taps, swipes, results, scans = [], [], [], [], []

    def capture():
        nonlocal current
        if current is None:
            current = shopping
            return toutiao_page(('加载中', .5, .5))
        return current

    def tap(line, page):
        nonlocal current
        assert page is current
        taps.append(line.text)
        current = None if line is button else settled

    def swipe(*args):
        nonlocal current
        assert current is shopping
        swipes.append(sum(elapsed))
        current = reward

    def scan(_session, key, top):
        if key == 'ad':
            scans.append((top, sum(elapsed)))
            if top is board:
                return soda.TaskAvailability(button=button), (board, button)
        if key == 'shop' and top is board:
            return soda.TaskAvailability(cooldown=1), None
        return soda.TaskAvailability(daily_done=True, done_text='已完成'), None

    def start(app, name, before, *, task_key, serial):
        return SimpleNamespace(finish=lambda after, status: results.append(
            (task_key, before, after, status, sum(elapsed))))

    app = SimpleNamespace(shop_done_on=None, capture_in_app=capture, coins=lambda: soda.coins_on(current),
                          adb=SimpleNamespace(serial='test', swipe=swipe), check_foreground=lambda: None,
                          profile=SimpleNamespace(swipe=lambda *args, **kw: (1, 2, 3, 4, 5)), tap_line=tap)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(progress, 'wait', lambda *args: elapsed.append(args[-1]))
    monkeypatch.setattr(soda.earnings, 'start', start)
    monkeypatch.setattr(soda, '_start_fortune_task', lambda _: current)
    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    assert soda.run_full_auto(app) == 0
    assert taps == ['去完成', '开心收下']
    assert len(swipes) == 1 and swipes[0] >= 5 and set(recorded_countdowns) == {26}
    assert [row[:4] for row in results] == [
        ('ad', 21428, None, 'skipped'), ('shop', 21428, 21478, 'complete')]
    assert [top for top, _ in scans] == [board, settled]
    assert scans[1][1] >= results[-1][-1] + soda.FULL_AUTO_TASK_GAP


@pytest.mark.parametrize('labels', [
    [('立即购买', .8, .89), ('26秒', .866, .767)],
    [('逛街得金币', .49, .124), ('剩余26秒', .5, .4)],
    [('逛街得金币', .49, .124), ('26秒', .866, .767), ('广告', .14, .05)],
])
def test_soda_ad_does_not_scroll_on_ambiguous_shopping_page(monkeypatch, labels):
    page = toutiao_page(*labels)
    elapsed = []
    app = SimpleNamespace(adb=None, capture_in_app=lambda: page)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    with pytest.raises(soda.UnconfirmedAd, match='未确认有可播放|等待广告或视频结算超时'):
        soda._wait_for_coin_ad(app, page, feed=False, budget=15, awaiting_new=False,
                               observe_time=lambda _: None, allow_shop=True)


def test_soda_ad_does_not_switch_to_shop_after_continuation(monkeypatch):
    page = toutiao_page(('逛街得金币', .49, .124), ('26秒', .866, .767))
    elapsed = []
    app = SimpleNamespace(adb=None, capture_in_app=lambda: page)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    with pytest.raises(soda.UnconfirmedAd, match='续看后未确认'):
        soda._wait_for_coin_ad(app, page, feed=False, budget=15, awaiting_new=True,
                               observe_time=lambda _: None, allow_shop=True)


def test_soda_shop_declines_a_small_followup_offer_after_claim(monkeypatch):
    reward = toutiao_page(('恭喜获取奖励', .5, .40), ('开心收下', .5, .59))
    offer = toutiao_page(('再看．1秒可获得奖励', .50, .28), ('50金币', .50, .44),
                         ('继续观看', .50, .53), ('坚持退出', .50, .61))
    board = soda_split_assets(('1400', .25, .192))
    frames = iter((offer, board))
    taps = []
    app = SimpleNamespace(
        capture_in_app=lambda: next(frames),
        check_foreground=lambda: None,
        adb=SimpleNamespace(key=lambda name: None),
        tap_line=lambda line, page: taps.append(line.text),
    )
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda *_: None))
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    assert soda._ad_offer(offer).coins == 50
    assert soda._browse_shop(app, reward, None) == '已收下逛街奖励并返回福利中心'
    assert taps == ['开心收下', '坚持退出']


def test_soda_shop_returns_from_the_product_page_after_claim(monkeypatch):
    reward = toutiao_page(('恭喜获取奖励', .5, .40), ('开心收下', .5, .59))
    product = toutiao_page(('HBN官方旗舰店', .29, .04), ('79人观看', .23, .06), ('去观看', .53, .70))
    board = soda_split_assets(('1400', .25, .192))
    frames = iter((product, board))
    keys = []
    app = SimpleNamespace(
        capture_in_app=lambda: next(frames),
        check_foreground=lambda: None,
        adb=SimpleNamespace(key=keys.append),
        tap_line=lambda line, page: None,
    )
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda *_: None))
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    assert soda._browse_shop(app, reward, None) == '已收下逛街奖励并返回福利中心'
    assert keys == ['KEYCODE_BACK']


def test_soda_full_auto_resumes_stalled_last_second_without_reopening_shop(monkeypatch, recorded_countdowns):
    shopping = toutiao_page(('1秒', .865, .766), ('去观看', .50, .70), ('点击领券', .76, .18))
    reward = toutiao_page(('恭喜获取奖励', .5, .40), ('开心收下', .5, .59))
    board = soda_split_assets(('17024', .25, .192))
    current = shopping
    elapsed, swipes, taps, outcomes, scans = [], [], [], [], []

    def swipe(*args):
        nonlocal current
        swipes.append(sum(elapsed))
        current = reward

    def tap(line, page):
        nonlocal current
        taps.append(line.text)
        current = board

    def scan(session, key, top):
        assert top is board
        scans.append((key, sum(elapsed)))
        return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None

    app = SimpleNamespace(shop_done_on=None, capture_in_app=lambda: current, coins=lambda: soda.coins_on(current),
                          adb=SimpleNamespace(serial='test', swipe=swipe), check_foreground=lambda: None,
                          profile=SimpleNamespace(swipe=lambda *args, **kwargs: (1, 2, 3, 4, 5)), tap_line=tap)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(progress, 'wait', lambda *args: elapsed.append(args[-1]))
    monkeypatch.setattr(soda.earnings, 'start', lambda *args, **kw: SimpleNamespace(
        finish=lambda after, status: outcomes.append((after, status, sum(elapsed)))))
    monkeypatch.setattr(soda, '_start_fortune_task', lambda _: current)
    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    assert soda.run_full_auto(app) == 0
    assert swipes == [5.0]
    assert set(recorded_countdowns) == {1}
    assert taps == ['开心收下']
    assert len(outcomes) == 1 and outcomes[0][:2] == (17024, 'complete')
    assert scans[0][0] == 'check-in' and scans[0][1] - outcomes[0][2] >= soda.FULL_AUTO_TASK_GAP


@pytest.mark.parametrize('subtitle, count, done', [
    ('可获得72金币', None, False),
    ('已完成14/15次', 14, False),
    ('已完成15/15次', 15, True),
    ('逛街购好物，明日再领海量金币', None, True),
])
def test_soda_task_list_availability_uses_status_not_listed_coins(subtitle, count, done):
    anchor = ocr.Line('逛街赚金币', .30, .40, .16, .025)
    control = ocr.Line('去逛街', .82, .42, .08, .025)
    screen = ocr.Screen(b'', 100, 200, [anchor, ocr.Line(subtitle, .32, .435, .30, .02), control])
    state = soda._full_auto_availability(soda.FortuneRow(screen, anchor, None, control), 'shop')
    assert state.daily_done is done
    assert state.shop_count == count
    if not done:
        assert state.button is control


@pytest.mark.parametrize('amount, expected', [(99, '坚持退出'), (100, '领取奖励')])
def test_douyin_ad_state_machine_obeys_threshold_and_confirms_return(monkeypatch, recorded_countdowns,
                                                                  amount, expected):
    def screen(*labels):
        result = object.__new__(douyin.Screen)
        result.width, result.height, result.png = 100, 200, b''
        result.lines = [douyin.ScreenText(text, (x - .05, y - .01, .10, .02)) for text, x, y in labels]
        return result

    start = screen(('12秒后可领奖励', .82, .07))
    finished = screen(('领取成功', .84, .07))
    offer = screen(('再看一个视频额外获得', .50, .35), (f'{amount}金币', .50, .46),
                   ('领取奖励', .50, .55), ('坚持退出', .50, .64))
    settled = screen(('恭喜累计获得奖励', .50, .42))
    board = screen(('赚钱任务', .50, .06))
    frames = iter([finished, offer, settled])
    clicks = []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda t: None))
    monkeypatch.setattr(douyin.task_log, 'write', lambda *args, **kwargs: None)
    monkeypatch.setattr(douyin, 'tap_text', lambda button, page: clicks.append(button.text))
    monkeypatch.setattr(douyin, 'capture', lambda: next(frames))
    monkeypatch.setattr(douyin, '_receive_accumulated_reward', lambda screen: board)
    monkeypatch.setattr(douyin, '_task_list_open', lambda page: page is board)
    assert douyin._watch_ad_rewards(start) is board
    assert clicks == ['领取成功', expected]
    assert recorded_countdowns == [12]


def douyin_split_ad_offer(*, two_digits=False):
    page = douyin_chest_frame(('领取成功×', .85, .05, .16), ('再看一个视频额外获得', .50, .40, .425),
                              ('0', .55, .463, .022), ('金币', .624, .47, .055),
                              ('领取奖励', .50, .541, .16), ('坚持退出', .50, .601, .13), popup=True)
    page.width, page.height = 720, 1600
    image = Image.new('RGB', (720, 1600), 'white')
    draw = ImageDraw.Draw(image)
    for left in ((303, 353) if two_digits else (284, 332, 377)):
        draw.rectangle((left, 697, left + 26, 758), fill='#ff3050')
    for left in (251, 430, 452):
        draw.rectangle((left, 738, left + 16, 760), fill='#ff3050')
    draw.rectangle((184, 821, 533, 911), fill='#ff3050')
    data = io.BytesIO()
    image.save(data, format='PNG')
    page.png = data.getvalue()
    return page


@pytest.mark.parametrize('readings, expected', [
    (['118', '118'], 118), (['118', '178'], None), (['18'], None), (['0'], None),
])
def test_douyin_ad_offer_checks_digit_count_and_two_scales(monkeypatch, readings, expected):
    page = douyin_split_ad_offer()
    samples = iter(readings)
    heights = []

    def recognize(args):
        with Image.open(args[1]) as strip:
            heights.append(strip.height)
        return {'lines': [dict(text=next(samples), x=.1, y=.1, w=.8, h=.8)]}

    monkeypatch.setattr(ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, '_ocr_helper', recognize)
    assert douyin._ad_followup_coins(page) == expected
    assert heights == [68, 80][:len(readings)]


@pytest.mark.parametrize('samples, expected', [
    ([('ocr', ''), ('num', '78'), ('ocr', '78')], 78),
    ([('ocr', ''), ('num', '78'), ('ocr', ''), ('num', '78')], 78),
    ([('ocr', '78'), ('ocr', ''), ('num', '18')], None),
    ([('ocr', ''), ('num', '178')], None),
    ([('ocr', ''), ('num', '')], None),
])
def test_douyin_short_offer_rechecks_blank_scales_only(monkeypatch, samples, expected):
    page = douyin_split_ad_offer(two_digits=True)
    calls = []

    def recognize(args):
        mode, text = samples[len(calls)]
        assert args[0] == mode
        if mode == 'num':
            with Image.open(args[1]) as strip:
                assert args[2:] == ['0', '0', str(strip.width), str(strip.height)]
        calls.append(mode)
        return {'lines': [dict(text=text, x=.1, y=.1, w=.8, h=.8)] if text else []}

    monkeypatch.setattr(ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, '_ocr_helper', recognize)
    assert douyin._ad_followup_coins(page) == expected
    assert len(calls) == len(samples)


def test_douyin_ad_offer_rejects_unrelated_red_digits_and_conflicting_prices(monkeypatch):
    page = douyin_split_ad_offer()
    monkeypatch.setattr(ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, '_ocr_helper', lambda *_: pytest.fail('不应猜测报价'))
    button = page.lines.pop(4)
    assert douyin._ad_followup_coins(page) is None
    page.lines.append(button)
    page.lines.extend([douyin.ScreenText(text, (.4, .45, .2, .02)) for text in ('99金币', '118金币')])
    assert douyin._ad_followup_coins(page) is None


def test_douyin_unconfirmed_ad_price_never_replays_success_or_guesses_exit(monkeypatch, recorded_countdowns):
    page = douyin_split_ad_offer()
    elapsed = []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(douyin, 'capture', lambda: page)
    monkeypatch.setattr(douyin, '_ad_followup_coins', lambda _: None)
    monkeypatch.setattr(douyin, 'diagnose_screen', lambda *args, **kw: None)
    monkeypatch.setattr(douyin, 'tap_text', lambda *_: pytest.fail('报价不明，不应点击'))
    with pytest.raises(douyin.UnresolvedScreen, match='已识别续看弹窗'):
        douyin._watch_ad_rewards(page)


def test_douyin_ad_resumes_pending_offer_with_no_second_entry(monkeypatch, recorded_countdowns):
    offer = douyin_split_ad_offer()
    playing = douyin_chest_frame(('35秒后可领奖励', .83, .065, .23))
    success = douyin_chest_frame(('领取成功', .83, .065, .16))
    small = douyin_chest_frame(('再看一个视频额外获得', .50, .40, .4), ('50金币', .5, .46, .14),
                               ('领取奖励', .50, .54, .16), ('坚持退出', .5, .60, .12), popup=True)
    receipt = douyin_chest_frame(('恭喜累计获得奖励', .50, .4, .35), ('开心收下', .5, .58, .15), popup=True)
    board = douyin_chest_frame(task_page=True)
    board.balance = lambda: 2200
    frames = iter((offer, playing, success, small, receipt, board))
    taps, earnings = [], []
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, '_ad_red_digits', lambda page: 118 if page is offer else None)
    monkeypatch.setattr(ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, 'tap_text', lambda line, page: taps.append(line.text))
    monkeypatch.setattr(douyin, 'start_task_earning', lambda key, before: SimpleNamespace(
        finish=lambda after, status: earnings.append((key, before, after, status))))
    assert douyin.run_task('ad')
    assert taps == ['领取奖励', '领取成功', '坚持退出', '开心收下']
    assert recorded_countdowns == [35]
    assert earnings == [('ad', None, 2200, 'complete')]


def test_douyin_ad_slip_notice_returns_to_balance_page(monkeypatch, recorded_countdowns):
    def screen(*labels):
        result = object.__new__(douyin.Screen)
        result.width, result.height, result.png = 1080, 2400, b''
        result.lines = [douyin.ScreenText(text, (x - .05, y - .01, .10, .02)) for text, x, y in labels]
        return result

    slipped = screen(('金币溜走了', .50, .48))
    board = screen(('赚钱任务', .50, .06))
    notes = []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda _seconds: None))
    monkeypatch.setattr(douyin, 'capture', lambda: slipped)
    monkeypatch.setattr(douyin, 'reach_task_page', lambda **_kwargs: board)
    monkeypatch.setattr(douyin.task_log, 'write', lambda message, **_kwargs: notes.append(message))
    monkeypatch.setattr(douyin, 'tap_text', lambda *_args: pytest.fail('金币溜走提示页被点击'))

    assert slipped.reward_rejected()
    returned = douyin._watch_ad_rewards(slipped)
    assert returned is board and returned._reward_unconfirmed
    assert notes == ['抖音提示金币溜走了，返回赚钱任务核对余额']
    assert recorded_countdowns == []


def test_douyin_ad_copy_mentioning_slipped_coins_is_not_a_settlement(monkeypatch, recorded_countdowns):
    def screen(*labels):
        result = object.__new__(douyin.Screen)
        result.width, result.height, result.png = 1080, 2400, b''
        result.lines = [douyin.ScreenText(text, (x - .12, y - .01, .24, .02)) for text, x, y in labels]
        return result

    playing = screen(('12秒后可领奖励', .82, .07), ('限时优惠看完这段视频否则金币溜走了赶快下单', .50, .55))
    assert playing.ad_seconds() == 12 and not playing.reward_rejected()
    finished = screen(('领取成功', .84, .07))
    offer = screen(('再看一个视频额外获得', .50, .35), ('80金币', .50, .46),
                   ('领取奖励', .50, .55), ('坚持退出', .50, .64))
    settled = screen(('恭喜累计获得奖励', .50, .42))
    board = screen(('赚钱任务', .50, .06))
    frames = iter([finished, offer, settled])
    clicks = []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda _seconds: None))
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin.task_log, 'write', lambda *args, **kwargs: None)
    monkeypatch.setattr(douyin, 'tap_text', lambda button, page: clicks.append(button.text))
    monkeypatch.setattr(douyin, '_receive_accumulated_reward', lambda screen: board)
    monkeypatch.setattr(douyin, '_task_list_open', lambda page: page is board)
    monkeypatch.setattr(douyin, 'reach_task_page', lambda **_kwargs: pytest.fail('广告正文被当成金币溜走'))
    assert douyin._watch_ad_rewards(playing) is board
    assert clicks == ['领取成功', '坚持退出']
    assert recorded_countdowns == [12]


@pytest.mark.parametrize(('before', 'after', 'status'), [
    (9725, 9725, 'unconfirmed'),
    (9725, None, 'unconfirmed'),
    (9725, 11225, 'complete'),
])
def test_douyin_slipped_ad_uses_balance_before_marking_credit(before, after, status):
    assert douyin._confirm_ad_credit('complete', slipped=True, before=before, after=after) == status
    assert douyin._confirm_ad_credit('interrupted', slipped=True, before=before, after=after) == 'interrupted'


def douyin_shopping_frame(*labels):
    screen = object.__new__(douyin.Screen)
    screen.width, screen.height, screen.png = 1080, 2400, b''
    screen.lines = [douyin.ScreenText(text, (x - .045, y - .01, .09, .02)) for text, x, y in labels]
    return screen


def test_douyin_shopping_keeps_swiping_when_an_ad_mentions_sign_in(monkeypatch, recorded_countdowns):
    card = ('豆包工作多方模型0.1折，每日签到领200', .48, .613)
    paused = douyin_shopping_frame(card, ('登录使用', .50, .728), ('71秒', .865, .768))
    running = douyin_shopping_frame(card, ('62秒', .865, .768))
    receipt = douyin_shopping_frame(('恭喜累计获得奖励', .50, .42), ('开心收下', .50, .68))
    board = douyin_shopping_frame(('赚钱任务', .50, .06), ('金币收益9755', .19, .12))
    swipes, claims = [], []
    clock = [0.0]

    def capture():
        if not swipes:
            return paused
        return running if len(swipes) == 1 else receipt

    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                                                      sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(douyin, 'capture', capture)
    monkeypatch.setattr(douyin, 'swipe', lambda screen, **kwargs: swipes.append(screen))
    monkeypatch.setattr(douyin, 'tap_text', lambda *_: pytest.fail('逛街广告文案或登录按钮被点击'))
    monkeypatch.setattr(douyin, '_receive_accumulated_reward', lambda page: claims.append(page) or board)
    assert paused.popup_suspected() and not paused.shopping_popup_suspected()
    assert douyin._settle_shopping_visit(paused, before=None, balance=9725) is board
    assert swipes == [paused, running] and claims == [receipt]
    assert 71 in recorded_countdowns and 62 in recorded_countdowns


@pytest.mark.parametrize('popup', [False, True])
def test_douyin_shopping_limits_wait_for_a_frozen_timer(monkeypatch, recorded_countdowns, popup):
    labels = [('71秒', .865, .768)]
    if popup:
        labels += [('签到领200金币', .50, .35), ('稍后再说', .50, .73)]
    screen = douyin_shopping_frame(*labels)
    swipes = []
    clock = [0.0]
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                                                      sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(douyin, 'capture', lambda: screen)
    monkeypatch.setattr(douyin, 'swipe', lambda page, *, down, **kwargs: swipes.append(down))
    monkeypatch.setattr(douyin, 'tap_text', lambda *_: pytest.fail('倒计时未结束时点击了页面'))
    reason = '页面仍有弹窗' if popup else '滑动后仍未恢复'
    with pytest.raises(douyin.UnresolvedScreen, match=f'倒计时停在 71 秒，{reason}'):
        douyin._settle_shopping_visit(screen, before=None, balance=9725)
    assert clock[0] < 31
    assert swipes == [] if popup else set(swipes) == {True, False}


@pytest.mark.parametrize('persistent_error', [False, True])
def test_douyin_shopping_rechecks_an_interruption_at_settlement(monkeypatch, recorded_countdowns, persistent_error):
    pending = douyin_shopping_frame(('0秒', .865, .768), ('网络错误', .50, .47))
    interruption = douyin_shopping_frame(('网络错误', .50, .47))
    interruption.shopping_badge_text = lambda: None
    receipt = douyin_shopping_frame(('恭喜累计获得奖励', .50, .42), ('开心收下', .50, .68))
    board = douyin_shopping_frame(('赚钱任务', .50, .06))
    frames = iter((interruption, interruption if persistent_error else receipt))
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, '_receive_accumulated_reward', lambda page: board)
    monkeypatch.setattr(douyin, 'swipe', lambda *_args, **_kwargs: pytest.fail('计时归零后仍然滑动'))
    if persistent_error:
        with pytest.raises(douyin.UnresolvedScreen, match='连续两次确认逛街页面提示任务中断'):
            douyin._settle_shopping_visit(pending, before=None, balance=9725)
    else:
        assert douyin._settle_shopping_visit(pending, before=None, balance=9725) is board
    assert recorded_countdowns == [0]


def shop_zero_panel(*extra, detail='再看0秒可领600金币', y=.617):
    return douyin_shopping_frame(('嘰任务面板', .487, .523), ('逛街得奖励', .175, .604),
                                 (detail, .223, .632), ('去浏览', .828, y), *extra)


def test_douyin_zero_panel_matches_only_its_own_control():
    panel = shop_zero_panel(('已完成', .83, .76), ('去浏览', .83, .81))
    assert not panel.shopping_done_panel()
    assert panel.shopping_zero_button().y == pytest.approx(.617)
    assert shop_zero_panel(y=.76).shopping_zero_button() is None
    assert shop_zero_panel(detail='再看10秒可领600金币').shopping_zero_button() is None
    assert shop_zero_panel(('去浏览', .86, .62)).shopping_zero_button() is None
    assert shop_zero_panel(('已完成', .83, .62)).shopping_zero_button() is None
    assert shop_zero_panel(('恭喜累计获得奖励', .49, .31)).shopping_zero_button() is None
    assert shop_zero_panel(('领取成功×', .86, .05)).shopping_zero_button() is None
    assert shop_zero_panel(('网络错误，请检查并重新进入页面', .5, .49)).shopping_zero_button() is None
    assert shop_zero_panel(('再看2秒可领600金币', .24, .634)).shopping_zero_button() is None
    assert not douyin_shopping_frame(('去浏览', .83, .62), ('再看0秒可领600金币', .22, .63)).shopping_zero_button()


def test_douyin_shopping_zero_panel_after_badge_waits_for_receipt(monkeypatch, recorded_countdowns):
    zero = douyin_shopping_frame(('0秒', .865, .768))
    panel = shop_zero_panel()
    receipt = douyin_shopping_frame(('恭喜累计获得奖励', .5, .31), ('600金币', .5, .39),
                                    ('评价并收下金币', .5, .65))
    board = douyin_shopping_frame(('赚钱任务', .50, .06), ('金币收益1172', .19, .12))
    steps, waits = [], []
    frames = iter((panel, panel, receipt, board))

    def tap(target, screen, *, quick, locate):
        assert locate(panel) == target and locate(shop_zero_panel(detail='再看5秒可领600金币')) is None
        steps.append(target.text)

    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    monkeypatch.setattr(douyin, 'capture', lambda: next(frames) if steps else zero)
    monkeypatch.setattr(douyin, 'tap', tap)
    monkeypatch.setattr(douyin, 'tap_text', lambda line, screen: steps.append(line.text))
    monkeypatch.setattr(douyin, 'swipe', lambda *a, **kw: pytest.fail('不应滑动任务面板'))
    assert douyin._settle_shopping_visit(zero, before=0, balance=572) is board
    assert steps == ['0秒', '去浏览', '评价并收下金币']
    assert board.balance() == 1172


def test_douyin_zero_panel_disappears_during_verification(monkeypatch, recorded_countdowns):
    receipt = douyin_shopping_frame(('恭喜累计获得奖励', .5, .31), ('开心收下', .5, .65))
    board = douyin_shopping_frame(('赚钱任务', .50, .06), ('金币收益1172', .19, .12))
    taps = []

    def changed(*args, **kwargs):
        raise douyin.UnresolvedScreen('定位时已出现结算弹窗')

    monkeypatch.setattr(douyin, 'capture', iter((receipt, board)).__next__)
    monkeypatch.setattr(douyin, 'tap', changed)
    monkeypatch.setattr(douyin, 'tap_text', lambda line, screen: taps.append(line.text))
    assert douyin.finish_shopping(shop_zero_panel()) is board
    assert taps == ['开心收下']


@pytest.mark.parametrize('after', [572, 1172])
def test_douyin_stale_zero_panel_rechecks_balance_after_one_tap(monkeypatch, recorded_countdowns, after):
    panel = shop_zero_panel()
    board = douyin_shopping_frame(('赚钱任务', .50, .06), ('金币收益572', .19, .12))
    refreshed = douyin_shopping_frame(('赚钱任务', .50, .06), (f'金币收益{after}', .19, .12))
    taps, keys, waits = [], [], []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    monkeypatch.setattr(douyin, 'capture', lambda: refreshed if keys else panel)
    monkeypatch.setattr(douyin, 'tap', lambda button, *a, **kw: taps.append(button.text))
    monkeypatch.setattr(douyin, 'input_cmd', lambda *args: keys.append(args))
    monkeypatch.setattr(douyin, 'reach_task_page', lambda **kw: board)
    result = douyin._settle_shopping_visit(panel, before=0, balance=572)
    assert result.balance() == after
    assert getattr(result, '_reward_unconfirmed', False) == (after == 572)
    assert taps == ['去浏览'] and keys == [('keyevent', 'KEYCODE_BACK')]
    assert 10 <= sum(waits) < 15


@pytest.mark.parametrize('full', [True, False])
def test_douyin_resumes_zero_panel_before_scanning_for_new_tasks(monkeypatch, recorded_countdowns, full):
    panel = shop_zero_panel()
    receipt = douyin_shopping_frame(('恭喜累计获得奖励', .5, .31), ('开心收下', .5, .65))
    board = douyin_shopping_frame(('赚钱任务', .5, .06), ('金币收益1172', .19, .12))
    steps, records = [], []

    def wait(*args):
        assert 30 < args[-1] <= 31
        raise KeyboardInterrupt

    def start(key, before):
        assert key == 'shop' and before is None
        return SimpleNamespace(finish=lambda after, status: records.append((after, status)))

    monkeypatch.setattr(douyin, 'capture', iter((panel, receipt, board)).__next__)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'tap', lambda button, *a, **kw: steps.append(button.text))
    monkeypatch.setattr(douyin, 'tap_text', lambda button, screen: steps.append(button.text))
    monkeypatch.setattr(douyin, 'start_task_earning', start)
    monkeypatch.setattr(douyin, '_top_task_list', lambda page: pytest.fail('未结算前不应开始巡检'))
    monkeypatch.setattr(progress, 'wait', wait)
    if full:
        with pytest.raises(KeyboardInterrupt):
            douyin.run_full_auto()
    else:
        assert douyin.run_task('shop')
    assert records == [(1172, 'complete')]
    assert steps == ['去浏览', '开心收下']


def test_douyin_shopping_opens_zero_badge_and_confirms_completed_panel(monkeypatch, recorded_countdowns):
    pending = douyin_shopping_frame(('0秒', .865, .768), ('查看详情', .50, .728))
    panel = douyin_shopping_frame(('任务面板', .50, .52), ('逛街得奖励', .18, .60), ('已完成', .83, .62))
    board = douyin_shopping_frame(('赚钱任务', .50, .06), ('金币收益9725', .19, .12))
    swipes, taps, keys = [], [], []
    clock = [0.0]
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                                                      sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(douyin, 'capture', lambda: panel if taps else pending)
    monkeypatch.setattr(douyin, 'swipe', lambda *_args, **_kwargs: swipes.append(True))
    monkeypatch.setattr(douyin, 'tap_text', lambda control, page: taps.append((control.text, page)))
    monkeypatch.setattr(douyin, 'input_cmd', lambda *args: keys.append(args))
    monkeypatch.setattr(douyin, 'reach_task_page', lambda **_kwargs: board)
    assert douyin._settle_shopping_visit(pending, before=None, balance=9725) is board
    assert taps == [('0秒', pending)] and not swipes
    assert keys == [('keyevent', 'KEYCODE_BACK')]
    assert set(recorded_countdowns) == {0}


@pytest.mark.parametrize('balance_after', [9725, 11183])
def test_douyin_shopping_checks_balance_after_app_reports_network_error(monkeypatch, recorded_countdowns, balance_after):
    pending = douyin_shopping_frame(('0秒', .865, .768), ('网络错误，请检查并重新进入页面', .50, .49))
    panel = douyin_shopping_frame(('任务面板', .50, .52), ('逛街得奖励', .18, .60), ('已完成', .83, .62))
    board = douyin_shopping_frame(('赚钱任务', .50, .06), ('金币收益9725', .19, .12))
    refreshed = douyin_shopping_frame(('赚钱任务', .50, .06), (f'金币收益{balance_after}', .19, .12))
    frames = iter((panel, refreshed, refreshed, refreshed))
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'input_cmd', lambda *args: None)
    monkeypatch.setattr(douyin, 'reach_task_page', lambda **_kwargs: board)
    result = douyin._settle_shopping_visit(pending, before=None, balance=9725)
    if balance_after == 9725:
        assert result._reward_unconfirmed and result.balance() == 9725
    else:
        assert result is refreshed and not getattr(result, '_reward_unconfirmed', False)


@pytest.mark.parametrize('title, y, expected', [
    ('逛街得金币', .16, True),
    ('逛街得金市', .16, True),
    ('逛街贝兼金币', .16, True),
    ('逛街得金币', .50, False),
])
def test_douyin_shopping_header_accepts_top_ocr_variants(title, y, expected):
    assert douyin_shopping_frame((title, .50, y)).shopping_header() is expected


def test_douyin_shopping_reenters_once_when_the_page_asks(monkeypatch, recorded_countdowns):
    pending = douyin_shopping_frame(('0秒', .865, .768), ('网络错误，请检查并重新进入页面', .50, .49))
    resumed = douyin_shopping_frame(('12秒', .865, .768))
    receipt = douyin_shopping_frame(('恭喜累计获得奖励', .50, .42), ('开心收下', .50, .68))
    board = douyin_shopping_frame(('赚钱任务', .50, .06), ('金币收益11183', .19, .12))
    calls = []

    def reenter():
        calls.append(True)
        return resumed, True

    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'capture', iter((receipt,)).__next__)
    monkeypatch.setattr(douyin, '_receive_accumulated_reward', lambda page: board)
    monkeypatch.setattr(douyin, 'swipe', lambda *_args, **_kwargs: pytest.fail('重新进入前不应继续滑动'))
    assert douyin._settle_shopping_visit(pending, before=None, balance=9725, reenter=reenter) is board
    assert calls == [True]
    assert recorded_countdowns == [12]


def douyin_chest_frame(*labels, task_page=False, popup=False):
    result = object.__new__(douyin.Screen)
    result.width, result.height, result.png = 1080, 2400, b''
    result.task_page = lambda: task_page
    result.popup_suspected = lambda: popup
    result.lines = [douyin.ScreenText(text, (x - width / 2, y - .01, width, .02))
                    for text, x, y, width in labels]
    return result


@pytest.mark.parametrize('badge', ['开至葙得金币', '11分51耖后领', None])
def test_douyin_full_auto_checks_chest_then_ad_and_shop(monkeypatch, badge):
    checks = []
    monkeypatch.setattr(screen_power, 'prepare_task', lambda *_: checks.append(sum(waits)))
    labels = [(badge, .837, .866, .20)] if badge else []
    top = douyin_chest_frame(*labels, task_page=True)
    top.balance = lambda: 1884
    board = douyin_chest_frame(task_page=True)
    board.balance = lambda: 2047
    entries = iter((top, top, top))
    starts, waits, taps, records = [], [], [], []

    def reach(**kwargs):
        assert checks.pop() == sum(waits)
        page = next(entries, None)
        if page is None:
            raise KeyboardInterrupt
        return page

    def locate(page, kind, *, quiet):
        assert page is top and quiet
        assert kind in (douyin.TaskKind.ad, douyin.TaskKind.shop)
        return page, douyin.ScreenText(kind.buttons[0], (.8, .5, .12, .02))

    def start(key, before):
        starts.append((key, sum(waits)))
        return SimpleNamespace(finish=lambda after, status: records.append((key, before, after, status)))

    monkeypatch.setattr(douyin, 'reach_task_page', reach)
    monkeypatch.setattr(douyin, '_top_task_list', lambda page: page)
    monkeypatch.setattr(douyin, '_search_reward_entry', locate)
    monkeypatch.setattr(douyin, 'start_task_earning', start)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: sum(waits)))
    monkeypatch.setattr(progress, 'wait', lambda *args: waits.append(args[-1]))
    monkeypatch.setattr(douyin, 'tap', lambda line, page, **kw: taps.append(line.text))
    monkeypatch.setattr(douyin, 'capture', lambda: board)
    monkeypatch.setattr(douyin, '_settle_chest', lambda page: page)
    monkeypatch.setattr(douyin, '_run_ad', lambda page, entry_page: board)
    monkeypatch.setattr(douyin, 'finish_shopping', lambda page, entry_page: board)
    assert douyin._run_cli(['--task', 'full']) == 130
    if badge == '开至葙得金币':
        assert starts == [('chest', 0), ('ad', 31), ('shop', 62)]
        assert taps == ['开宝箱得金币']
        assert records[0] == ('chest', 1884, 2047, 'complete')
    else:
        assert starts == [('ad', 0), ('shop', 31)]
        assert not taps and all(record[0] != 'chest' for record in records)


def test_douyin_full_auto_settles_pending_offer_before_chest(monkeypatch, recorded_countdowns):
    offer = douyin_split_ad_offer(two_digits=True)
    receipt = douyin_chest_frame(('恭喜累计获得奖励', .50, .4, .35),
                                 ('评价并收下金币', .50, .56, .22), popup=True)
    board = douyin_chest_frame(('开宝箱得金币', .837, .866, .20), task_page=True)
    board.balance = lambda: 5126
    frames = iter((offer, receipt, board, board))
    taps, waits, records = [], [], []

    def chest(page):
        assert page is board and waits == [31]
        raise KeyboardInterrupt

    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: sum(waits), sleep=lambda _: None))
    monkeypatch.setattr(progress, 'wait', lambda *args: waits.append(args[-1]))
    monkeypatch.setattr(douyin, '_top_task_list', lambda page: page)
    monkeypatch.setattr(douyin, '_chest_badge', chest)
    monkeypatch.setattr(douyin, '_ad_red_digits', lambda page: 78 if page is offer else None)
    monkeypatch.setattr(ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, 'tap_text', lambda line, page: taps.append(line.text))
    monkeypatch.setattr(douyin, 'start_task_earning', lambda key, before: SimpleNamespace(
        finish=lambda after, status: records.append((key, before, after, status))))
    with pytest.raises(KeyboardInterrupt):
        douyin.run_full_auto()
    assert taps == ['坚持退出', '评价并收下金币']
    assert records == [('ad', None, 5126, 'complete')]
    assert waits == [31]


def test_douyin_full_auto_rechecks_chest_after_idle_round(monkeypatch):
    cooling = douyin_chest_frame(('10分58秒后领', .837, .866, .20), task_page=True)
    ready = douyin_chest_frame(('开宝箱得金币', .837, .866, .20), task_page=True)
    pages = iter((cooling, cooling, cooling, ready))
    waits, tasks = [], []
    monkeypatch.setattr(douyin, 'reach_task_page', lambda **kw: next(pages))
    monkeypatch.setattr(douyin, '_top_task_list', lambda page: page)
    monkeypatch.setattr(douyin, '_search_reward_entry', lambda page, *a, **kw: (page, None))
    monkeypatch.setattr(progress, 'wait', lambda *args: waits.append(args[-1]))
    monkeypatch.setattr(douyin, 'run_task', lambda key, prepared: tasks.append((key, prepared)) or False)
    assert not douyin.run_full_auto()
    assert waits == [31]
    assert tasks == [('chest', (ready, ready, douyin._chest_badge(ready)))]


def test_douyin_chest_keeps_same_target_across_ocr_variants(monkeypatch):
    first = douyin_chest_frame(('开至葙得金币', .837, .866, .20), task_page=True)
    fresh = douyin_chest_frame(('开宝箱得金币', .837, .866, .20), task_page=True)
    first.width, first.height = fresh.width, fresh.height = 720, 1600
    frames = iter([fresh, douyin_chest_frame(popup=True)])
    taps = []
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'tap_bounds', lambda bounds, on, text, **kw: taps.append((bounds, on, text)))
    monkeypatch.setattr(douyin, '_settle_chest', lambda page: page)
    assert douyin.run_chest(first).popup_suspected()
    assert taps == [(fresh.lines[0].pixel_bounds(720, 1600), fresh, '开宝箱得金币')]


def test_douyin_chest_uses_small_label_crop_when_list_ocr_misses(monkeypatch):
    page = douyin_chest_frame(('去领取', .87, .754, .10), task_page=True)
    page.width, page.height, page.png = 720, 1600, b'board'
    page._focused_list = None
    crops = []

    def read_crop(frame, bounds):
        crops.append(bounds)
        return [ocr.Line('开宝箱得金币）', .853, .867, .23, .028)]

    monkeypatch.setattr(ocr, 'read_crop', read_crop)
    found = douyin._chest_badge(page)
    assert found.text == '开宝箱得金币' and found.y == pytest.approx(.867)
    assert douyin._chest_badge(page) == found
    assert crops == [(497, 1344, 713, 1432)]


@pytest.mark.parametrize('label, x, y, popup', [
    ('开至葙得金币', .30, .866, False),
    ('开至葙得金币', .84, .50, False),
    ('开至葙得金币', .84, .866, True),
    ('开宝箱得金币明日再来', .84, .866, False),
    ('去领取', .84, .866, False),
])
def test_douyin_chest_requires_uncovered_specific_label(label, x, y, popup):
    page = douyin_chest_frame((label, x, y, .20), task_page=True, popup=popup)
    assert douyin._chest_badge(page) is None


@pytest.mark.parametrize('timer', ['11分51耖后领', '11分51秒后领', '51秒后领取'])
def test_douyin_chest_cooldown_skips_without_input(monkeypatch, timer):
    page = douyin_chest_frame((timer, .838, .866, .196), task_page=True)
    monkeypatch.setattr(douyin, 'tap', lambda *a, **kw: pytest.fail('不能点击冷却中的宝箱'))
    monkeypatch.setattr(douyin, 'tap_named_control', lambda *a, **kw: pytest.fail('冷却时不应查找其他入口'))
    with pytest.raises(douyin.DailyTaskSkipped, match='宝箱冷却中，.*51秒后领'):
        douyin.run_chest(page)


def test_douyin_misread_chest_still_protects_underlying_task_button():
    page = douyin_chest_frame(('看广告赚金币', .27, .815, .23), ('去领取', .87, .837, .10),
                              ('开至葙得金币', .837, .866, .20), task_page=True)
    assert page.button_for(douyin.TaskKind.ad) is None
    page.lines.pop()
    assert page.button_for(douyin.TaskKind.ad) is page.lines[1]


def test_douyin_chest_waits_for_digits_and_keeps_watching_all_offers(monkeypatch, recorded_countdowns):
    reward = ('获得开宝箱奖励 +12金币', .50, .39, .32)
    chest = ('开宝箱得金币', .87, .84, .13)
    boost = ('看广告再赚', .44, .63, .14)
    claim = ('领取奖励', .50, .63, .13)
    initial = douyin_chest_frame(chest, task_page=True)
    rolling = [douyin_chest_frame(reward, boost, (str(amount), .56, .63, .05), popup=True)
               for amount in (12, 780, 780, 328)]
    mixed = douyin_chest_frame(reward, boost, ('328', .56, .63, .05), ('328金币', .51, .71, .12), popup=True)
    def countdown(seconds):
        return douyin_chest_frame((f'{seconds}秒后可领奖励', .83, .065, .23))

    finished = douyin_chest_frame(('领取成功', .83, .065, .16))
    bare_offer = douyin_chest_frame(claim, task_page=True, popup=True)
    small_offer = douyin_chest_frame(('再看一个视频额外获得', .50, .38, .32), ('5金币', .50, .46, .1), claim, popup=True)
    receipt = douyin_chest_frame(('恭喜累计获得奖励', .50, .43, .24), ('开心收下', .50, .70, .14), popup=True)
    board = douyin_chest_frame(task_page=True)
    frames = iter([*rolling, mixed, mixed, countdown(28), finished, bare_offer, bare_offer, countdown(18), finished,
                   small_offer, countdown(9), finished, receipt, board, board])
    clicks = []
    clock = [0.0]
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                                                      sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(douyin, 'capture', lambda: next(frames))
    monkeypatch.setattr(douyin.task_log, 'write', lambda *args, **kwargs: None)
    monkeypatch.setattr(douyin, 'tap', lambda target, page, **kwargs: clicks.append((target.text, page)))
    monkeypatch.setattr(douyin, 'tap_text', lambda target, page: clicks.append((target.text, page)))
    assert douyin.run_chest(initial) is board
    assert [text for text, _ in clicks] == ['开宝箱得金币', '看广告再赚', '领取成功', '领取奖励', '领取成功',
                                           '领取奖励', '领取成功', '开心收下']
    assert clicks[1][1] is mixed
    assert recorded_countdowns == [28, 18, 9]


@pytest.mark.parametrize('overlay_first', [True, False])
def test_douyin_chest_closes_extra_page_then_reads_success_and_balance(monkeypatch, recorded_countdowns,
                                                                      overlay_first):
    start = douyin_chest_frame(('28秒后可领奖励', .83, .05, .23))
    overlay = douyin_chest_frame(('更多直播', .84, .135, .16), ('256人观看×', .86, .056, .20),
                                  ('立即购买', .8, .87, .16))
    success = douyin_chest_frame(('领取成功×', .85, .05, .18), ('更多直播', .85, .13, .16))
    board = douyin_chest_frame(('金币收益', .15, .135, .18), ('5249', .16, .176, .1), task_page=True)
    frames = iter([*([] if overlay_first else [success]), overlay, overlay, success, success, board])
    actions = []

    def tap_close(bounds, page, label, **kwargs):
        left, top, right, bottom = bounds
        assert page is overlay and .91 <= left / page.width < right / page.width <= .97
        assert top / page.height < .056 < bottom / page.height
        actions.append('关闭直播')

    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'tap_bounds', tap_close)
    monkeypatch.setattr(douyin, 'tap_text', lambda button, page: actions.append(button.text))
    monkeypatch.setattr(douyin, 'input_cmd', lambda *a: pytest.fail('不应盲按返回'))
    result = douyin._watch_ad_rewards(start, return_to_chest=True)
    assert result is board and result.balance() == 5249
    assert actions == ([] if overlay_first else ['领取成功旁的×']) + ['关闭直播', '领取成功旁的×']
    assert recorded_countdowns == [28]


def test_douyin_chest_rechecks_live_hint_and_cropped_timer_before_success(monkeypatch, recorded_countdowns):
    start = douyin_chest_frame(('28秒后可领奖励', .83, .05, .23))
    unknown = douyin_chest_frame(('商品讲解', .50, .73, .2))
    live = douyin_chest_frame(('×', .945, .054, .034))
    timer = douyin_chest_frame(('广告', .11, .05, .10), ('×', .94, .05, .03))
    success = douyin_chest_frame(('广告', .11, .05, .10), ('×', .94, .05, .03))
    timer.png, success.png = b'timer', b'success'
    board = douyin_chest_frame(task_page=True)
    frames = iter([unknown, live, live, timer, success, board])
    clicks, clock = [], [0]

    def crop(frame, bounds):
        assert bounds[0] >= frame.width * .5 and bounds[3] < frame.height * .2
        label = '5秒后可领取奖励' if frame.png == b'timer' else '领取 成功×'
        return [ocr.Line(label, .84, .05, .18, .02)]

    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda _: clock.__setitem__(0, clock[0] + (15 if not clock[0] else 1))))
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'diagnose_screen', lambda *a, **kw: SimpleNamespace(
        reason='界面为直播带货场景', action='manual', x=0, y=0))
    monkeypatch.setattr(ocr, 'read_crop', crop)
    monkeypatch.setattr(douyin, 'tap_bounds', lambda bounds, page, *a, **kw: clicks.append(page))
    monkeypatch.setattr(douyin, 'tap_text', lambda button, page: clicks.append(button.text))
    assert douyin._watch_ad_rewards(start, return_to_chest=True) is board
    assert clicks == [live, '领取成功旁的×']
    assert recorded_countdowns == [28, 5]


def test_douyin_ad_overlay_requires_context_and_stable_close(monkeypatch, recorded_countdowns):
    cross = ('×', .94, .05, .03)
    marker = ('广告详情', .45, .055, .16)
    assert douyin._ad_overlay_close(douyin_chest_frame(cross)) is None
    assert douyin._ad_overlay_close(douyin_chest_frame(marker, cross, task_page=True)) is None
    assert douyin._ad_overlay_close(douyin_chest_frame(marker, cross, ('领取成功', .82, .05, .16))) is None
    assert douyin._ad_overlay_close(douyin_chest_frame(marker, cross, ('再看一个视频额外获得', .5, .4, .4))) is None
    first = douyin_chest_frame(marker, cross)
    moved = douyin_chest_frame(marker, ('×', .94, .096, .03))
    assert douyin._ad_overlay_close(first) is not None
    board = douyin_chest_frame(task_page=True)
    frames = iter([first, moved, douyin_chest_frame(('领取成功', .83, .05, .16)), board])
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'tap_bounds', lambda *a, **kw: pytest.fail('不应点击移动中的关闭键'))
    monkeypatch.setattr(douyin, 'tap_text', lambda button, page: None)
    start = douyin_chest_frame(('28秒后可领奖励', .83, .05, .23))
    assert douyin._watch_ad_rewards(start, return_to_chest=True) is board


def test_douyin_chest_rechecks_late_ad_before_accepting_returned_board(monkeypatch, recorded_countdowns):
    reward = douyin_chest_frame(('获得开宝箱奖励 +12金币', .50, .39, .32),
                                ('看广告再赚118金币', .5, .63, .32), popup=True)
    timer = douyin_chest_frame(('28秒后可领奖励', .83, .05, .23))
    success = douyin_chest_frame(('领取成功×', .85, .05, .18))
    board = douyin_chest_frame(task_page=True)
    live = douyin_chest_frame(('直播带货', .25, .06, .18), ('×', .94, .05, .03))
    frames = iter([reward, reward, timer, success, board, live, live, success, board, board])
    clock, clicks = [0.0], []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'tap_bounds', lambda *a, **kw: clicks.append('关闭直播'))
    monkeypatch.setattr(douyin, 'tap_text', lambda button, page: clicks.append(button.text))
    assert douyin._settle_chest(reward) is board
    assert clicks == ['看广告再赚118金币', '领取成功旁的×', '关闭直播', '领取成功旁的×']


def test_douyin_chest_closes_merged_live_and_reward_crosses_at_different_positions(monkeypatch, recorded_countdowns):
    live = douyin_chest_frame(('团购带货榜人气榜', .21, .105, .28), ('说点什么', .15, .91, .2))
    live.width, live.height = 720, 1600
    # 分区与整屏 OCR 都把头像、人数和关闭键合成一行，文字框比关闭键大。
    live.lines += [douyin.ScreenText('00．14×', (405/720, 74/1600, 284/720, 52/1600)),
                   douyin.ScreenText('00．14×', (406/720, 74/1600, 284/720, 49/1600))]
    ad = douyin_chest_frame(('点击进入直播间', .5, .65, .3))
    ad.width, ad.height = 720, 1600
    ad.lines.append(douyin.ScreenText('领取成功×', (554/720, 71/1600, 113/720, 20/1600)))
    receipt = douyin_chest_frame(('恭喜累计获得奖励', .50, .39, .42), ('评价并收下金币', .50, .56, .25),
                                 task_page=True, popup=True)
    board = douyin_chest_frame(('金币收益', .16, .14, .18), ('6375', .18, .176, .15), task_page=True)
    timer = douyin_chest_frame(('25秒后可领奖励', .83, .05, .23))
    frames = iter([live, live, ad, receipt, board])
    taps = []
    monkeypatch.setattr(douyin, 'capture', frames.__next__)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'tap_bounds', lambda bounds, page, label, **kw: taps.append((label, bounds)))
    monkeypatch.setattr(douyin, 'input_cmd', lambda *args: pytest.fail('不能盲按返回'))
    result = douyin._watch_ad_rewards(timer, return_to_chest=True)
    assert result is board and result.balance() == 6375
    assert [label for label, _ in taps] == ['广告或直播页右上角关闭', '领取成功旁的×', '评价并收下金币']
    for (_, (left, top, right, bottom)), (x, y) in zip(taps, [(678, 98), (659, 79)]):
        assert left < x < right and top < y < bottom
        assert right - left <= 24 and bottom - top <= 24
    assert recorded_countdowns == [25]


def test_douyin_garbled_audience_needs_visual_cross_at_end_of_line(monkeypatch):
    live = douyin_chest_frame(('人气榜', .2, .11, .13), ('OO·14×', .76, .062, .394))
    live.png = b'live'

    def visual(near, page):
        assert [line.text for line in page.lines] == ['人气榜']
        return .941, .061

    monkeypatch.setattr(douyin, 'close_icon', visual)
    assert douyin._ad_overlay_close(live).x == pytest.approx(.941)
    assert len(live.lines) == 2
    monkeypatch.setattr(douyin, 'close_icon', lambda *_: None)
    assert douyin._ad_overlay_close(live) is None
    monkeypatch.setattr(douyin, 'close_icon', lambda *_: (.941, .077))
    assert douyin._ad_overlay_close(live) is None


@pytest.fixture
def douyin_live_with_merged_avatars():
    live = douyin_chest_frame(('人气榜', .2, .11, .13), ('周02万×', .77, .061, .375),
                              ('唧周0，万×', .763, .061, .388))
    live.width, live.height, live.png = 720, 1600, b'live'

    def gray(patch, size):
        # 模拟右上角的真实交叉笔画，保留图标定位和文字遮挡检查。
        if abs(patch[1] + patch[3] / 2 - .064) > .001:
            return None
        return [255 if abs(x - 22) == abs(y - 20) <= 7 else 0
                for y in range(size) for x in range(size)]

    live.gray = gray
    return live


def test_douyin_ad_closes_live_after_two_frames_and_settles_low_offer(
        monkeypatch, recorded_countdowns, douyin_live_with_merged_avatars):
    live = douyin_live_with_merged_avatars
    timer = douyin_chest_frame(('7秒后可领奖励', .83, .05, .23))
    success = douyin_chest_frame(('领取成功×', .848, .052, .157))
    offer = douyin_chest_frame(('再看一个视频额外获得', .5, .36, .5), ('38金币', .5, .43, .2),
                               ('坚持退出', .5, .605, .2), popup=True)
    receipt = douyin_chest_frame(('恭喜累计获得奖励', .5, .39, .42), ('评价并收下金币', .5, .56, .25),
                                 task_page=True, popup=True)
    board = douyin_chest_frame(('金币收益', .16, .14, .18), ('1347', .18, .176, .15), task_page=True)
    taps = []

    def frames():
        yield live
        assert not taps
        yield live
        yield success
        yield offer
        yield receipt
        yield board

    monkeypatch.setattr(douyin.ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, 'capture', frames().__next__)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'tap_bounds', lambda bounds, page, label, **kw: taps.append((label, bounds)))
    monkeypatch.setattr(douyin, 'input_cmd', lambda *args: pytest.fail('不应盲按返回'))
    assert douyin._watch_ad_rewards(timer) is board
    assert [label for label, _ in taps] == ['广告或直播页右上角关闭', '领取成功旁的×', '坚持退出', '评价并收下金币']
    left, top, right, bottom = taps[0][1]
    assert left < 678 < right and top < 98 < bottom
    assert recorded_countdowns == [7]


def test_douyin_merged_avatars_require_live_evidence_and_unobstructed_cross(douyin_live_with_merged_avatars):
    live = douyin_live_with_merged_avatars
    assert douyin._ad_overlay_close(live) is not None
    assert len(live.lines) == 3
    live.lines.append(douyin.ScreenText('关注', (.91, .05, .06, .023)))
    assert douyin._ad_overlay_close(live) is None
    live.lines.pop()
    marker = live.lines.pop(0)
    assert douyin._ad_overlay_close(live, live_hint=True) is None
    live.lines.append(marker)
    live.gray = lambda patch, size: [0] * (size * size)
    assert douyin._ad_overlay_close(live) is None


def test_douyin_ad_confirms_garbled_live_header_at_recovery_deadline(
        monkeypatch, recorded_countdowns, douyin_live_with_merged_avatars):
    timer = douyin_chest_frame(('29秒后可领取奖励', .83, .05, .23))
    unknown = douyin_chest_frame(('商品讲解', .5, .75, .2))
    live = douyin_live_with_merged_avatars
    live.lines[1:] = [douyin.ScreenText('资艮×', (.785, .054, .174, .016))]
    wide = douyin_chest_frame(('说点什么', .15, .91, .2))
    wide.width, wide.height, wide.png, wide.gray = live.width, live.height, live.png, live.gray
    wide.lines.append(douyin.ScreenText('阝学0一×', (.0375, .0425, .9208, .0419)))
    success = douyin_chest_frame(('领取成功×', .848, .052, .157))
    board = douyin_chest_frame(('金币收益', .16, .14, .18), ('3263', .18, .176, .15), task_page=True)
    clicks, clock, diagnoses = [], [0], []

    def frames():
        clock[0] = 15
        yield unknown
        clock[0] = 30  # 恰在第二次异常检查时才识别到关闭键。
        yield live
        assert not clicks
        yield wide
        yield success
        yield board

    def diagnose(*args, **kwargs):
        diagnoses.append(clock[0])
        return SimpleNamespace(reason='界面为直播带货场景，无弹窗或倒计时，无需等待或手动操作')

    monkeypatch.setattr(douyin.ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, 'capture', frames().__next__)
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'diagnose_screen', diagnose)
    monkeypatch.setattr(douyin, 'input_cmd', lambda *_: pytest.fail('未确认控件不能按返回'))
    monkeypatch.setattr(douyin, 'tap_bounds', lambda bounds, page, label, **kw: clicks.append((label, bounds)))
    assert douyin._watch_ad_rewards(timer) is board
    assert diagnoses == [15] and recorded_countdowns == [29]
    assert [label for label, _ in clicks] == ['广告或直播页右上角关闭', '领取成功旁的×']
    left, top, right, bottom = clicks[0][1]
    assert left < 678 < right and top < 98 < bottom and right - left < 24


@pytest.mark.parametrize('text', ['关注×', '还剩8秒×', '立即购买×', '领取奖励×', '资0的'])
def test_douyin_live_header_keeps_other_controls_blocked(douyin_live_with_merged_avatars, text):
    live = douyin_live_with_merged_avatars
    live.lines[1:] = [douyin.ScreenText(text, (.785, .054, .174, .016))]
    assert douyin._ad_overlay_close(live, live_hint=True) is None


def test_douyin_success_cross_requires_finished_badge_and_no_offer():
    separate = douyin_chest_frame(('领取成功', .82, .05, .12), ('×', .92, .05, .02))
    button = douyin._ad_success_control(separate)
    assert button.text == '领取成功旁的×' and button.x == pytest.approx(.92)
    plain = douyin_chest_frame(('领取成功', .82, .05, .12))
    assert douyin._ad_success_control(plain).text == '领取成功'
    running = douyin_chest_frame(('5秒后可领取奖励×', .83, .05, .22))
    assert douyin._ad_success_control(running) is None
    assert douyin._ad_success_control(douyin_split_ad_offer()) is None


def test_douyin_chest_caps_repeated_overlay_closes_per_ad(monkeypatch, recorded_countdowns):
    timer = douyin_chest_frame(('18秒后可领奖励', .83, .05, .23))
    overlay = douyin_chest_frame(('更多直播', .8, .11, .17), ('×', .945, .05, .03))
    clock, clicks = [0], []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda _: clock.__setitem__(0, clock[0] + 1)))
    monkeypatch.setattr(douyin, 'capture', lambda: overlay)
    monkeypatch.setattr(douyin, 'tap_bounds', lambda *a, **kw: clicks.append(clock[0]))
    monkeypatch.setattr(douyin, 'diagnose_screen', lambda *a, **kw: None)
    monkeypatch.setattr(douyin, 'input_cmd', lambda *a: pytest.fail('未确认返回，不应继续按键'))
    with pytest.raises(douyin.UnresolvedScreen, match='未确认广告'):
        douyin._watch_ad_rewards(timer, return_to_chest=True)
    assert len(clicks) == 2 and clicks[1] - clicks[0] >= 5


def test_douyin_chest_rewinds_returned_board_to_verify_balance(monkeypatch):
    start = douyin_chest_frame(('金币收益', .15, .135, .18), ('5126', .16, .176, .1), task_page=True)
    scrolled = douyin_chest_frame(('返回顶部', .9, .06, .12), task_page=True)
    end = douyin_chest_frame(('金币收益', .15, .135, .18), ('5249', .16, .176, .1), task_page=True)
    records, rewinds = [], []
    monkeypatch.setattr(douyin, 'run_chest', lambda _: scrolled)
    monkeypatch.setattr(douyin, '_top_task_list', lambda page: rewinds.append(page) or end)
    monkeypatch.setattr(douyin, 'start_task_earning', lambda key, before: SimpleNamespace(
        finish=lambda after, status: records.append((key, before, after, status))))
    assert douyin.run_task('chest', prepared=(start, start, douyin.ScreenText('开宝箱得金币', (.8, .8, .1, .02))))
    assert rewinds == [scrolled]
    assert records == [('chest', 5126, 5249, 'complete')]


def test_douyin_chest_does_not_click_when_reward_never_stabilizes(monkeypatch):
    reward = ('获得开宝箱奖励 +12金币', .50, .39, .32)
    frames = [douyin_chest_frame(reward, (f'看广告再赚{amount}金币', .50, .62, .32), popup=True)
              for amount in (32, 226, 32, 226)]
    moment = [0.0]
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: moment[0],
                                                      sleep=lambda seconds: moment.__setitem__(0, moment[0] + 5)))
    monkeypatch.setattr(douyin, 'capture', iter(frames).__next__)
    monkeypatch.setattr(douyin, 'tap_text', lambda *args: pytest.fail('unstable amount was clicked'))
    monkeypatch.setattr(douyin, 'unknown', lambda page, stage: douyin.UnresolvedScreen(stage))
    with pytest.raises(douyin.UnresolvedScreen, match='滚动金币'):
        douyin._settle_chest(frames[0])


def test_kuaishou_search_runs_countdown_receipt_back_offer_and_list(monkeypatch, recorded_countdowns):
    line = kuaishou.Line
    initial = [line('推荐热词', 95, 780, 160, 24), line('游戏', 240, 950, 100, 26),
               line('去搜索', 900, 1005, 95, 36)]
    assert kuaishou._search_page(initial)
    assert [word for word, _ in kuaishou._search_keywords(initial)] == ['游戏']
    timer = [line('24秒后可领取20金币', 115, 135, 250, 35)]
    finished = [line('已成功领取20金币', 115, 135, 250, 35)]
    offer = [line('再看1个最高领20000金币', 360, 920, 350, 42), line('领取奖励', 440, 1180, 165, 48)]
    frames = iter([(timer, finished), (finished, offer), (initial,)])
    clicked, backed = [], []
    app = object.__new__(kuaishou.KuaishouRewards)
    app._search_frames = lambda budget: iter(next(frames))
    app._search_back = lambda: backed.append(True)
    app.tap_target = lambda bounds, text, **kwargs: clicked.append(text)
    monkeypatch.setattr(kuaishou, 'report_progress', lambda *args, **kwargs: None)
    receipt = app._watch_search_ad(None)
    assert receipt.amount == 20
    assert app._after_search_ad(receipt.amount) is None
    assert app._after_search_ad(receipt.amount) is initial
    assert recorded_countdowns == [24]
    assert clicked == ['领取奖励'] and backed == [True]


def test_kuaishou_waits_for_a_new_receipt_before_emitting_credit(monkeypatch, recorded_countdowns):
    line = kuaishou.Line
    previous = kuaishou.SearchAdReceipt(20, frozenset())
    same = [line('已成功领取20金币', 115, 135, 250, 35)]
    app = object.__new__(kuaishou.KuaishouRewards)
    app._search_frames = lambda budget: iter([same, same])
    app.adb = SimpleNamespace(active_time=iter([5, 12]).__next__)
    credits = []
    monkeypatch.setattr(progress, 'coin_event', lambda *args, **kwargs: credits.append(args))
    assert app._watch_search_ad(previous) == previous
    assert credits == []


def test_kuaishou_search_reads_top_left_receipt_with_missing_ocr_character():
    line = kuaishou.Line
    assert kuaishou._search_ad_badge([line('丷已成功领取20币×', 71, 142, 398, 34)]) == (None, 20)
    assert kuaishou._search_ad_badge([line('已成功领取20币', 71, 142, 398, 34)]) is None
    assert kuaishou._search_ad_badge([line('已成功领取20币×', 71, 442, 398, 34)]) is None


def test_kuaishou_search_isolates_reward_text_from_bright_ad(monkeypatch):
    image = Image.new('RGB', (1080, 2400), '#e8fa3b')
    draw = ImageDraw.Draw(image)
    draw.rectangle((55, 135, 83, 170), fill='#f42158')
    draw.rectangle((133, 143, 146, 161), fill='#f8f8f8')
    png = io.BytesIO()
    image.save(png, format='PNG')

    def read(screen, bounds):
        with Image.open(io.BytesIO(screen.png)) as mask:
            assert mask.getpixel((0, 0)) == 255
            assert mask.getpixel((50, 50)) == 0
        return [ocr.Line('已成功领取20金币', .5, .5, .9, .6)]

    monkeypatch.setattr(ocr, 'read_crop', read)
    assert kuaishou._search_ad_badge(kuaishou._search_bright_badge(png.getvalue())) == (None, 20)


@pytest.mark.parametrize('amount, prompt', [(8, '下载并体验20秒额外多得金币'), (5, '点击并体验额外多得金币')])
def test_kuaishou_search_closes_experience_offer_with_visible_x(monkeypatch, amount, prompt):
    line = kuaishou.Line
    popup = [line(f'本次有额外{amount}金币', 330, 1018, 420, 52), line(prompt, 315, 1124, 450, 44),
             line('领取额外金币', 455, 1296, 171, 44)]
    receipt = [line('已成功领取20金币', 115, 135, 250, 35)]
    board = [line('推荐热词', 95, 780, 160, 24)]
    image = Image.new('RGB', (1080, 2400), '#fff3f6')
    draw = ImageDraw.Draw(image)
    for points in ((843, 849, 865, 872), (843, 872, 865, 849)):
        draw.line(points, fill='#898586', width=5)
    png = io.BytesIO()
    image.save(png, format='PNG')
    app = object.__new__(kuaishou.KuaishouRewards)
    app.adb = SimpleNamespace(screenshot=png.getvalue)
    app._search_frames = lambda timeout: iter([receipt, popup, popup, board])
    actions = []
    app._search_back = lambda: actions.append('返回')

    def tap(bounds, text, *, locate_line, focus_search):
        assert focus_search
        assert locate_line(receipt) is None
        assert locate_line(popup).bounds == bounds
        assert 835 < bounds[0] < bounds[2] < 875
        actions.append(text)

    app.tap_target = tap
    monkeypatch.setattr(kuaishou, 'report_progress', lambda *args, **kwargs: None)
    assert app._after_search_ad(20) is board
    assert actions == ['返回', '关闭额外金币弹窗']
    assert not kuaishou._search_experience_bonus(popup[1:])


def test_kuaishou_search_leaves_unverified_download_dialog_untouched():
    line = kuaishou.Line
    popup = [line('本次有额外8金币', 330, 1018, 420, 52), line('下载并体验20秒额外多得金币', 315, 1124, 450, 44),
             line('领取额外金币', 455, 1296, 171, 44)]
    app = object.__new__(kuaishou.KuaishouRewards)
    image = png_frame(1080, 2400)
    app.adb = SimpleNamespace(screenshot=lambda: image)
    app._search_frames = lambda timeout: iter([popup])
    app.tap_target = lambda *args, **kwargs: pytest.fail('unverified prompt was clicked')
    with pytest.raises(kuaishou.UnresolvedScreen, match='未确认续看弹窗或返回推荐热词'):
        app._after_search_ad(20)


@pytest.mark.parametrize('previous', [None, kuaishou.SearchAdReceipt(20, frozenset())])
def test_kuaishou_search_returns_from_live_to_offer_then_settles(monkeypatch, recorded_countdowns, previous):
    line = kuaishou.Line
    live = [line('1，1万观看丿×', 816, 108, 222, 56)]
    coupon = live + [line('主播新人券', 255, 732, 290, 50), line('领取后自动关注', 419, 1454, 243, 33)]
    offer = watch_ad_offer(20000)
    countdown = [line('19秒后可领取20金币', 115, 135, 250, 35)]
    receipt = [line('已成功领取20金币', 115, 135, 250, 35)]
    board = [line('推荐热词', 95, 780, 160, 24)]
    frames = iter(((coupon, coupon, coupon, live, offer), (offer,), (countdown, receipt), (receipt, board)))
    app = object.__new__(kuaishou.KuaishouRewards)
    app.adb = SimpleNamespace(active_time=iter((0, 29, 30, 33)).__next__,
                              foreground=lambda: 'kuaishou/PhotoDetailActivity')
    app._search_frames = lambda budget: iter(next(frames))
    actions, credits = [], []
    app._search_back = lambda: actions.append('返回')

    def tap(bounds, text, *, locate_line, focus_search):
        assert focus_search
        if text == '关闭直播间':
            assert bounds == (996, 108, 1038, 164)
            assert locate_line(offer) is None
            assert locate_line(coupon) is None
        actions.append(text)

    app.tap_target = tap
    monkeypatch.setattr(progress, 'coin_event', lambda task, amount: credits.append(amount))
    monkeypatch.setattr(kuaishou, 'report_progress', lambda *args, **kwargs: None)
    assert app._finish_search_keyword(previous) is board
    assert actions == ['返回', '关闭直播间', '领取奖励', '返回']
    assert recorded_countdowns == [19]
    assert credits == [20]


def test_kuaishou_search_accepts_direct_return_after_a_confirmed_credit(monkeypatch, recorded_countdowns):
    board = [kuaishou.Line('推荐热词', 95, 780, 160, 24)]
    app = object.__new__(kuaishou.KuaishouRewards)
    app._search_frames = lambda budget: iter((board,))
    monkeypatch.setattr(progress, 'coin_event', lambda *args: pytest.fail('duplicate credit'))
    assert app._finish_search_keyword(kuaishou.SearchAdReceipt(20, frozenset())) is board


def test_kuaishou_search_uses_livestream_channel_to_confirm_short_audience_label():
    line = kuaishou.Line
    counter = line('34 ×', 910, 109, 128, 40)
    channel = line('山卖货频道〉', 845, 215, 200, 31)
    assert kuaishou._search_live_close([counter]) is None
    assert kuaishou._search_live_close([counter, channel]).bounds == (998, 109, 1038, 149)


def test_kuaishou_search_confirms_live_close_icon_when_ocr_misses_audience_label():
    channel = kuaishou.Line('卖货频道', 845, 215, 200, 31)
    image = Image.new('RGB', (1080, 2400), '#343b45')
    draw = ImageDraw.Draw(image)
    draw.line((1002, 112, 1034, 145), fill='#dcdcdc', width=6)
    draw.line((1002, 145, 1034, 112), fill='#dcdcdc', width=6)
    png = io.BytesIO()
    image.save(png, format='PNG')
    assert kuaishou._search_live_close([], png.getvalue) is None
    assert kuaishou._search_live_close([channel], png.getvalue).bounds == (1000, 111, 1037, 148)


def test_kuaishou_search_recrops_missing_title_and_rechecks_an_unstable_row(monkeypatch):
    line = kuaishou.Line
    button = line('去搜索', 884, 1132, 101, 33)
    header = line('推荐热词', 95, 980, 160, 32)
    end = line('暂无更多热词', 400, 1650, 200, 30)
    corrected = line('软件', 243, 1100, 84, 36)
    app = object.__new__(kuaishou.KuaishouRewards)
    app.adb = SimpleNamespace(recovery_seconds=0)
    app.deadline = 60
    app.rules = kuaishou.load_rules('kuaishou')
    regions = []

    def ocr_region(png, bounds):
        regions.append(bounds)
        return [corrected]

    app._ocr_region = ocr_region
    fresh = app._focus_search_page(b'', [header, button, end])
    assert kuaishou._search_keywords(fresh) == [('软件', button)]
    assert regions == [(230, 1083, 480, 1155)]
    app._wait_search_page = lambda: fresh
    app._finish_search_keyword = lambda: fresh
    app._leave_search_page = lambda: None
    markers = []

    def tap(bounds, label, *, locate_line, **kwargs):
        marker = locate_line(fresh)
        markers.append(marker)
        if marker is None:
            raise kuaishou.ScreenNotRecognized('位置未稳定')

    app.tap_target = tap
    monkeypatch.setattr(kuaishou, 'time', SimpleNamespace(time=lambda: 0))
    monkeypatch.setattr(kuaishou, 'report_progress', lambda *args, **kwargs: None)
    initial = [header, line('车件', corrected.x, corrected.y, corrected.w, corrected.h), button, end]
    assert app._run_search(initial) == 'done:已处理 1 个推荐热词'
    assert markers == [None, button]


def watch_ad_offer(amount):
    line = kuaishou.Line
    return [line('再看1个', 420, 1005, 240, 45), line(f'最高领{amount}金币', 350, 1105, 380, 48),
            line('领取奖励', 455, 1311, 169, 41)]


def test_kuaishou_search_rechecks_unstable_offer_without_assuming_tap():
    app = object.__new__(kuaishou.KuaishouRewards)
    offer = watch_ad_offer(20000)
    receipt = [kuaishou.Line('已成功领取20金币', 115, 135, 250, 35)]
    app._search_frames = lambda timeout: iter((receipt, offer, receipt, offer))
    app._search_back = lambda: None
    attempts = []

    def tap(bounds, text, **kwargs):
        attempts.append(text)
        if len(attempts) == 1:
            raise kuaishou.ScreenNotRecognized('位置未稳定')

    app.tap_target = tap
    assert app._after_search_ad(20) is None
    assert attempts == ['领取奖励', '领取奖励']


@pytest.mark.parametrize('maximum, offer_progress, closes', [
    (99, kuaishou.SearchOfferProgress(), True),
    (20000, kuaishou.SearchOfferProgress(20000, 2), True),
    (20000, kuaishou.SearchOfferProgress(20000, 1), False),
    (19999, kuaishou.SearchOfferProgress(20000, 2), False),
])
def test_kuaishou_search_skips_low_and_repeated_low_settlements(maximum, offer_progress, closes):
    line = kuaishou.Line
    offer = watch_ad_offer(maximum) + [line('坚持退出', 465, 1450, 150, 36)]
    board = [line('推荐热词', 95, 780, 160, 24)]
    app = object.__new__(kuaishou.KuaishouRewards)
    app._search_frames = lambda timeout: iter((offer, board))
    clicked = []
    app.tap_target = lambda bounds, text, **kwargs: clicked.append(kwargs['locate_line'](offer).text)
    assert app._after_search_ad(20, offer_progress) is (board if closes else None)
    assert clicked == ['坚持退出' if closes else '领取奖励']


def watch_ad_fixture(monkeypatch, frames):
    app = object.__new__(kuaishou.KuaishouRewards)
    app.adb = SimpleNamespace(active_time=lambda: clock['now'])
    actions = []
    clock = {'now': 0.0}

    def observe(timeout):
        for timestamp, activity, lines in frames:
            clock['now'] = timestamp
            yield f'{kuaishou.PKG}/example.{activity}', lines

    app._reward_ad_frames = observe
    app.tap_target = lambda bounds, text, **kwargs: actions.append(text)
    app._search_back = lambda: actions.append('返回')
    monkeypatch.setattr(kuaishou, 'report_progress', lambda *args, **kwargs: None)
    row = kuaishou.TaskRow(kuaishou.WATCH_AD_TASK, '领福利', (900, 1658, 990, 1688), y=1622)
    return app, row, actions


@pytest.mark.parametrize('amount', [99, 100, 3000])
def test_kuaishou_watch_ad_follows_live_offer_and_reward(monkeypatch, recorded_countdowns, amount):
    line = kuaishou.Line
    board = [line('任务中心', 100, 95, 180, 32)]
    live = [line('山更多直播〉', 840, 208, 202, 42), line('免费预约', 270, 1470, 150, 40)]
    offer = watch_ad_offer(amount)
    offer.append(line('坚持退出', 450, 1500, 180, 45))
    frames = [(0, 'HomeActivity', board), (2, 'PhotoDetailActivity', live),
              (18, 'PhotoDetailActivity', live), (33, 'PhotoDetailActivity', live),
              (35, 'PhotoDetailActivity', offer)]
    if amount >= 100:
        frames.extend([
            (42, 'PhotoDetailActivity', [line('24秒后可领取120金币', 115, 135, 270, 35)]),
            (69, 'PhotoDetailActivity', [line('已成功领取120金币', 115, 135, 260, 35)]),
        ])
    frames.append((72, 'HomeActivity', board))
    app, row, actions = watch_ad_fixture(monkeypatch, frames)

    if amount >= 100:
        assert app._run_watch_ad(row) == 'receipt'
        assert actions == ['领福利', '返回', '领取奖励', '返回']
        assert recorded_countdowns == [24]
    else:
        assert app._run_watch_ad(row) == 'declined'
        assert actions == ['领福利', '返回', '坚持退出']


def test_kuaishou_watch_ad_stops_if_same_offer_reappears_without_new_ad(monkeypatch, recorded_countdowns):
    offer = watch_ad_offer(3000)
    live = [kuaishou.Line('更多直播', 850, 208, 188, 42)]
    app, row, actions = watch_ad_fixture(monkeypatch, [
        (2, 'PhotoDetailActivity', offer), (4, 'PhotoDetailActivity', offer),
        (8, 'PhotoDetailActivity', live), (41, 'PhotoDetailActivity', live),
        (45, 'PhotoDetailActivity', offer),
    ])
    with pytest.raises(kuaishou.UnresolvedScreen, match='未确认新广告或到账'):
        app._run_watch_ad(row)
    assert actions == ['领福利', '领取奖励', '返回']


def test_kuaishou_watch_ad_records_verified_balance_delta(monkeypatch):
    app, row, actions = watch_ad_fixture(monkeypatch, [])
    app.scroll_top = lambda: []
    app._locate = lambda *args, **kwargs: row
    app.deny_reason = lambda row: None
    app.adb.serial = 'test-device'
    balances = iter([351, 351, 471])
    app.adb.pause = lambda seconds: None
    app.read_center_coins = balances.__next__
    app._run_watch_ad = lambda watched: actions.append(watched.title) or 'returned'
    ledger = []

    def start(key, title, before, *, serial):
        ledger.append((key, title, before, serial))
        return SimpleNamespace(finish=lambda after, status: ledger.append((after, status)))

    monkeypatch.setattr(kuaishou.earnings, 'start', start)
    assert app.open_task(kuaishou.WATCH_AD_TASK) == 0
    assert actions == [kuaishou.WATCH_AD_TASK]
    assert ledger == [('kuaishou', kuaishou.WATCH_AD_TASK, 351, 'test-device'), (471, 'done')]


def test_kuaishou_ocr_ignores_malformed_and_offscreen_boxes(monkeypatch):
    source = b'inf\t0\t10\t10\tbad\n0\t0\t10000\t10\toffscreen\n10\t20\t20\t10\tvalid\n'
    monkeypatch.setattr(ocr, 'helper_output', lambda *args, **kwargs: source)
    assert kuaishou.Ocr().read(png_frame()) == [kuaishou.Line('valid', 10, 20, 20, 10)]


@pytest.mark.parametrize('arguments', [('--minutes', 'nan'), ('--minutes', '-1'), ('--rounds', '0'), ('--only', '[')])
def test_kuaishou_rejects_invalid_cli_before_any_device_action(arguments):
    with pytest.raises(SystemExit) as error:
        kuaishou._run_cli(arguments)
    assert error.value.code == 2


def test_soda_reconnects_queries_within_current_device_only(monkeypatch):
    sleeps, commands = [], []
    frame = png_frame()
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))
    monkeypatch.setattr(progress, 'pause_countdown', nullcontext)
    monkeypatch.setattr(progress, 'emit', lambda *args, **kwargs: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)

    def run(self, *args, **kwargs):
        commands.append(args)
        if len(commands) == 1:
            raise device.AdbTransportError('device offline')
        if args == ('get-state',):
            return b'offline'
        return frame if args[0] == 'exec-out' else b''

    monkeypatch.setattr(device.Adb, 'run', run)
    target = '192.0.2.2:4321'
    adb = soda.FullAutoAdb(target)
    assert adb.screencap() == frame
    assert ('disconnect', target) in commands and ('connect', target) in commands
    assert sleeps == [5] and adb.recovery_time == 5


@pytest.mark.parametrize('with_end_marker', [False, True])
def test_adb_rejects_truncated_png_even_when_screencap_exits_successfully(monkeypatch, with_end_marker):
    frame = png_frame()
    partial = frame[:len(frame) // 2]
    if with_end_marker:
        partial += frame[-12:]
    monkeypatch.setattr(device.subprocess, 'run', lambda *args, **kwargs:
                        subprocess.CompletedProcess(args, 0, partial, b''))
    with pytest.raises(device.AdbScreenshotError, match='截图'):
        device.Adb('device').screencap()


@pytest.mark.parametrize('recovers', [True, False])
def test_soda_discards_truncated_capture_and_sends_only_recovered_frame_to_ocr(monkeypatch, recovers):
    frame = png_frame()
    partial = frame[:len(frame) // 2]
    sleeps, commands, ocr_inputs = [], [], []
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))
    monkeypatch.setattr(progress, 'pause_countdown', nullcontext)
    monkeypatch.setattr(progress, 'emit', lambda *args, **kwargs: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)

    def run(command, **kwargs):
        args = tuple(command[3:])
        commands.append(args)
        if args == device.SCREENSHOT_COMMAND:
            output = frame if recovers and ('connect', target) in commands else partial
        else:
            output = b'offline' if args == ('get-state',) else b''
        return subprocess.CompletedProcess(command, 0, output, b'')

    def recognize(args, **kwargs):
        ocr_inputs.append(Path(args[1]).read_bytes())
        return b'{"width":100,"height":200,"lines":[]}'

    monkeypatch.setattr(device.subprocess, 'run', run)
    monkeypatch.setattr(ocr, 'helper_output', recognize)
    target = '192.0.2.2:4321'
    adb = soda.FullAutoAdb(target)
    if not recovers:
        with pytest.raises(soda.FullAutoConnectionLost, match='60 秒未恢复'):
            ocr.capture(adb)
        assert not ocr_inputs
        assert sleeps == [5] * 12
        return
    assert ocr.capture(adb).png == frame
    assert ocr_inputs == [frame]
    assert commands == [device.SCREENSHOT_COMMAND, ('get-state',), ('disconnect', target),
                        ('connect', target), device.SCREENSHOT_COMMAND]
    assert sleeps == [5]


def test_soda_reconnects_a_dropped_tap_without_sending_it_again(monkeypatch):
    sleeps, commands = [], []
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))
    monkeypatch.setattr(progress, 'pause_countdown', nullcontext)
    monkeypatch.setattr(progress, 'emit', lambda *args, **kwargs: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)

    def run(self, *args, **kwargs):
        commands.append(args)
        if args[:2] == ('shell', 'input'):
            raise device.AdbTransportError('adb shell input tap 561 1300 失败：error: closed')
        if args == ('get-state',):
            return b'device'
        if args[:3] == ('shell', 'dumpsys', 'window'):
            return b'mCurrentFocus=Window{u0 com.luna.music/Main}'
        return b''

    monkeypatch.setattr(device.Adb, 'run', run)
    adb = soda.FullAutoAdb('192.0.2.2:43217')
    with pytest.raises(soda.InputUnconfirmed, match='未确认送达'):
        adb.tap(561, 1300)
    taps = [args for args in commands if args[:2] == ('shell', 'input')]
    assert taps == [('shell', 'input', 'tap', '561', '1300')]
    assert sleeps == [5]


def test_soda_flip_rereads_the_same_card_after_an_undelivered_tap(monkeypatch):
    board = flip_board()
    tens = ocr.Screen(b'', 1080, 2400, [ocr.Line('看广告翻十位卡', .50, .60, .24, .02)])
    panels = iter([
        ocr.Screen(b'', 1080, 2400, [ocr.Line('看广告翻百位卡', .50, .60, .24, .02)]),
        ocr.Screen(b'', 1080, 2400, [ocr.Line('看广告翻千位卡', .50, .60, .24, .02)]),
        ocr.Screen(b'', 1080, 2400, [ocr.Line('恭喜累计翻出198金币', .50, .44, .32, .03),
                                     ocr.Line('开心收下', .50, .60, .16, .02)]),
    ])
    captures = iter([tens, board])
    taps = []

    def tap(line, page, **kwargs):
        taps.append(line.text)
        if taps.count('看广告翻十位卡') == 1:
            raise soda.InputUnconfirmed('点击或滑动未确认送达')

    session = SimpleNamespace(capture_in_app=lambda: next(captures), tap_line=tap)
    monkeypatch.setattr(soda, '_open_flip_panel', lambda *args, **kwargs: tens)
    monkeypatch.setattr(soda, '_flip_panel', lambda *args, **kwargs: next(panels))
    monkeypatch.setattr(soda, '_watch_ad', lambda *args, **kwargs: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    button = soda._fortune_row(board, 'flip-card').button
    assert soda._task_flip(session, entry=(board, button)) == '已翻开 4/4 张，本次观看 3 个广告'
    assert taps == ['看广告翻十位卡', '看广告翻十位卡', '看广告翻百位卡', '看广告翻千位卡', '开心收下']


def test_soda_flip_resumes_an_open_panel_without_returning_to_welfare(monkeypatch):
    panel = ocr.Screen(b'', 1080, 2400, [ocr.Line('看广告翻百位卡', .50, .60, .24, .02)])
    calls = []
    monkeypatch.setattr(soda, '_start_fortune_task', lambda session: calls.append('welfare') or panel)
    monkeypatch.setitem(soda.AUTO_TASKS, 'flip-card', lambda session: calls.append('flip') or '已翻开 4/4 张，本次观看 2 个广告')
    monkeypatch.setattr(soda, 'coins_on', lambda *args, **kwargs: 14566)
    monkeypatch.setattr(soda, 'set_task', lambda key: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    monkeypatch.setattr(soda.earnings, 'start', lambda *args, **kwargs: SimpleNamespace(finish=lambda *a: None))
    session = SimpleNamespace(capture_in_app=lambda: panel, adb=SimpleNamespace(serial='test-device'),
                              coins=lambda: 14566)
    assert soda.auto_run(session, 'flip-card') == 0
    assert calls == ['flip']


def test_soda_full_auto_defers_flip_when_the_tap_stays_unconfirmed(monkeypatch):
    page = ocr.Screen(b'', 1080, 2400, [])
    button = ocr.Line('去翻卡', .85, .47, .10, .02)
    def unavailable(session, **kwargs):
        raise soda.InputUnconfirmed('点击或滑动未确认送达')

    monkeypatch.setitem(soda.AUTO_TASKS, 'flip-card', unavailable)
    monkeypatch.setattr(soda, 'coins_on', lambda *args, **kwargs: 14566)
    monkeypatch.setattr(soda, 'set_task', lambda key: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    monkeypatch.setattr(soda.earnings, 'start', lambda *args, **kwargs: SimpleNamespace(finish=lambda *a: None))
    session = SimpleNamespace(adb=SimpleNamespace(serial='test-device'), coins=lambda: 14566)
    assert soda.auto_run(session, 'flip-card', prepared=(page, (page, button))) == soda.AUTO_RETRY_LATER


def test_soda_single_task_uses_reconnect_and_exits_cleanly_if_it_expires(monkeypatch):
    recover_modes = []
    adb = SimpleNamespace(foreground=lambda: 'com.luna.music/Activity')
    rules = SimpleNamespace(get=lambda key, default: default)

    def create_session(*, recover_adb):
        recover_modes.append(recover_adb)
        return SimpleNamespace(adb=adb, rules=rules, audit=True)

    def auto_run(*args, **kwargs):
        raise soda.FullAutoConnectionLost('读取手机截图失败后，ADB 连续 60 秒未恢复')

    messages = []
    monkeypatch.setattr(soda, 'Session', create_session)
    monkeypatch.setattr(soda, 'auto_run', auto_run)
    monkeypatch.setattr(soda, 'report', lambda event, message, **kwargs: messages.append((message, kwargs['task'])))
    assert soda._run_cli(['auto', 'listen']) == 1
    assert recover_modes == [True]
    assert messages == [('读取手机截图失败后，ADB 连续 60 秒未恢复', 'listen')]


def test_search_reconnect_does_not_replay_a_touch(monkeypatch):
    sleeps, calls = [], []
    monkeypatch.setattr(kuaishou, 'time', SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))
    monkeypatch.setattr(progress, 'pause_countdown', nullcontext)
    monkeypatch.setattr(progress, 'emit', lambda *args, **kwargs: None)
    monkeypatch.setattr(kuaishou, 'report_progress', lambda *args, **kwargs: None)

    def run(self, args, **kwargs):
        calls.append(args)
        if len(args) > 1 and args[1].startswith('input '):
            return subprocess.CompletedProcess(args, 1, '', 'error: closed')
        return subprocess.CompletedProcess(args, 0, 'device', '')

    monkeypatch.setattr(kuaishou.Adb, '_run', run)
    adb = kuaishou.SearchAdb('test-usb', SimpleNamespace())
    command = ('shell', 'input tap 100 200')
    with pytest.raises(kuaishou.SearchActionUnconfirmed):
        adb._run(command)
    assert calls == [command, ('get-state',), adb.FOREGROUND]
    assert adb.recovery_seconds == 5


def test_soda_check_in_runs_only_from_the_daily_sign_in_button():
    anchor = ocr.Line('签到得金币', .28, .40, .18, .025)
    ready = ocr.Screen(b'', 100, 200, [
        anchor, ocr.Line('已签到3天', .24, .43, .16, .02), ocr.Line('去签到', .84, .40, .08, .025),
    ])
    done = ocr.Screen(b'', 100, 200, [
        anchor, ocr.Line('已连签18天，明天继续签到', .30, .43, .28, .02),
    ])
    plain = ocr.Screen(b'', 100, 200, [anchor, ocr.Line('去签到', .84, .40, .08, .025)])
    ready_state = soda._full_auto_availability(soda._fortune_row(ready, 'check-in'), 'check-in')
    done_state = soda._full_auto_availability(soda._fortune_row(done, 'check-in'), 'check-in')
    plain_state = soda._full_auto_availability(soda._fortune_row(plain, 'check-in'), 'check-in')
    assert ready_state.button is not None and ready_state.button.text == '去签到'
    assert ready_state.daily_done is False
    assert done_state.daily_done is True
    assert done_state.button is None
    assert plain_state.button is None
    assert plain_state.daily_done is False


def test_soda_auto_run_passes_the_located_check_in_page(monkeypatch):
    page = ocr.Screen(b'', 1080, 2400, [ocr.Line('福利中心', .30, .06, .2, .02)])
    located = ocr.Screen(b'', 1080, 2400, [ocr.Line('签到得金币', .28, .40, .2, .02)])
    calls = []
    monkeypatch.setitem(soda.AUTO_TASKS, 'check-in', lambda session, **kwargs: calls.append(kwargs) or '已领取签到奖励')
    monkeypatch.setattr(soda, 'coins_on', lambda *args, **kwargs: 30)
    monkeypatch.setattr(soda, 'set_task', lambda key: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    monkeypatch.setattr(soda.earnings, 'start', lambda *args, **kwargs: SimpleNamespace(finish=lambda *a: None))
    session = SimpleNamespace(adb=SimpleNamespace(serial='test-device'), coins=lambda: 30)
    assert soda.auto_run(session, 'check-in', prepared=(page, (located, ocr.Line('去签到', .84, .40, .08, .02)))) == 0
    assert calls == [{'initial': located}]


def test_soda_full_auto_runs_check_in_once_then_skips_it(monkeypatch):
    page = ocr.Screen(b'', 100, 200, [])
    button = ocr.Line('去签到', .84, .40, .08, .02)
    scans = []
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(soda, '_start_fortune_task', lambda session: page)
    monkeypatch.setattr(soda, 'set_task', lambda key: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    monkeypatch.setattr(progress, 'wait', lambda *args: None)

    def scan(session, key, top):
        scans.append(key)
        if key == 'check-in':
            return soda.TaskAvailability(button=button), (page, button)
        return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None

    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    monkeypatch.setattr(soda, 'auto_run', lambda session, key, *, prepared, one_tier=False: 0)
    blank = ocr.Screen(b'', 100, 200, [])
    assert soda.run_full_auto(SimpleNamespace(shop_done_on=None, capture_in_app=lambda: blank)) == 0
    assert scans.count('check-in') == 1


def test_soda_full_auto_keeps_task_order_gap_and_daily_stop(monkeypatch):
    waits, starts = [], []
    checks = []
    monkeypatch.setattr(screen_power, 'prepare_task', lambda *_: checks.append(sum(waits)))
    page = ocr.Screen(b'', 100, 200, [])
    button = ocr.Line('开始', .8, .4, .08, .02)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(waits)))
    monkeypatch.setattr(soda, '_start_fortune_task', lambda session: page)
    monkeypatch.setattr(soda, 'set_task', lambda key: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    monkeypatch.setattr(progress, 'wait', lambda *args: waits.append(args[-1]))

    def scan(session, key, top):
        if any(task == key for task, _ in starts):
            return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None
        return soda.TaskAvailability(button=button), (page, button)

    def execute(session, key, *, prepared, one_tier=False):
        assert checks.pop() == sum(waits)
        assert prepared == (page, (page, button))
        assert one_tier is (key in {'listen', 'watch'})
        starts.append((key, sum(waits)))
        assert len(starts) <= 7
        return 0

    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    monkeypatch.setattr(soda, 'auto_run', execute)
    blank = ocr.Screen(b'', 100, 200, [])
    assert soda.run_full_auto(SimpleNamespace(shop_done_on=None, capture_in_app=lambda: blank)) == 0
    assert [key for key, _ in starts] == [
        'check-in', 'chest', 'shop', 'listen', 'flip-card', 'watch', 'ad',
    ]
    assert all(current - previous >= 30 for (_, previous), (_, current) in zip(starts, starts[1:]))


@pytest.mark.parametrize('label', ['反馈继续观看×', '14秒后可领奖励'])
def test_soda_full_auto_settles_pending_ad_before_scanning(monkeypatch, label):
    end = toutiao_page(('广告', .16, .04), (label, .80, .055))
    board = ocr.Screen(b'', 1080, 2400, [])
    steps, waits = [], []
    session = SimpleNamespace(shop_done_on=None, capture_in_app=lambda: end)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(waits)))
    monkeypatch.setattr(progress, 'wait', lambda *args: waits.append(args[-1]))
    monkeypatch.setattr(soda, 'report', lambda *_args, **_kwargs: None)

    def settle(_session, *, initial):
        assert initial is end
        steps.append('settle')
        return board

    def scan(_session, key, top):
        assert top is board
        assert sum(waits) >= soda.FULL_AUTO_TASK_GAP
        steps.append(key)
        return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None

    monkeypatch.setattr(soda, '_settle_modals', settle)
    monkeypatch.setattr(soda, '_start_fortune_task', lambda _session: board)
    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    assert soda.run_full_auto(session) == 0
    assert steps[:3] == ['settle', 'check-in', 'chest']


def test_soda_full_auto_settles_ad_between_flip_and_watch_without_replaying_flip(monkeypatch):
    board = soda_split_assets(('12889', .25, .192))
    transition = toutiao_page(('正在加载', .5, .5))
    ad = toutiao_page(('广告', .16, .04), ('14秒后可领奖励', .80, .05))
    end = toutiao_page(('广告', .16, .04), ('反馈继续观看×', .80, .055))
    offer = toutiao_page(('再看一个视频额外获得', .50, .38), ('+50金币', .50, .44),
                         ('领取奖励', .50, .53), ('坚持退出', .50, .59))
    receipt = toutiao_page(('恭喜累计获得奖励', .50, .40), ('开心收下', .50, .57))
    frames = iter(())
    actions, starts, gaps, elapsed = [], [], [], []
    button = ocr.Line('去翻卡', .85, .42, .10, .02)
    app = SimpleNamespace(adb=SimpleNamespace(), shop_done_on=None, capture_in_app=lambda: next(frames, board),
                          tap_line=lambda line, page: actions.append(line.text))

    def scan(session, key, top):
        assert top is board
        if key in ('flip-card', 'watch') and key not in starts:
            return soda.TaskAvailability(button=button), (board, button)
        return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None

    def execute(session, key, **kwargs):
        nonlocal frames
        starts.append(key)
        if key == 'flip-card':
            frames = iter((transition, ad, ad, end, offer, receipt, receipt, board))
        if key == 'watch':
            assert gaps == [soda.FULL_AUTO_TASK_GAP, soda.FULL_AUTO_TASK_GAP]
        return 0

    def wait(*args):
        gaps.append(args[-1])
        elapsed.append(args[-1])

    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(soda, '_rewind_fortune', lambda session, page: page)
    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    monkeypatch.setattr(soda, 'auto_run', execute)
    monkeypatch.setattr(progress, 'ad_countdown', lambda *_: nullcontext(lambda seconds: actions.append(seconds)))
    monkeypatch.setattr(progress, 'wait_observed_ad', lambda *args: elapsed.append(args[-1]))
    monkeypatch.setattr(progress, 'wait', wait)
    assert soda.run_full_auto(app) == 0
    assert starts == ['flip-card', 'watch']
    assert actions == [14, '×', '坚持退出', '开心收下']


@pytest.mark.parametrize('verified', [True, False])
def test_soda_between_tasks_auto_closed_ad_needs_two_verified_board_frames(monkeypatch, verified):
    board = soda_split_assets(('12889', .25, .192))
    ad = toutiao_page(('广告', .16, .04), ('14秒后可领奖励', .8, .05))
    frames = iter((board, board, board if verified else ad))
    session = SimpleNamespace(adb=SimpleNamespace(), capture_in_app=frames.__next__)
    elapsed = []
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(progress, 'ad_countdown', lambda *_: nullcontext(lambda _: None))
    monkeypatch.setattr(progress, 'wait_observed_ad', lambda *args: elapsed.append(args[-1]))
    if verified:
        assert soda._settle_between_tasks(session, ad) is board
    else:
        with pytest.raises(soda.UnconfirmedAd, match='未确认本次广告'):
            soda._settle_between_tasks(session, ad)


def test_soda_full_auto_recovers_receipt_but_preserves_unknown_screen(monkeypatch):
    board = soda_split_assets(('12889', .25, .192))
    receipt = toutiao_page(('恭喜累计获得奖励', .5, .40), ('开心收下', .5, .57))
    unknown = toutiao_page(('点击进入直播间', .5, .5))
    clicks = []
    frames = iter([receipt, receipt, receipt, toutiao_page(), board, board])
    app = SimpleNamespace(capture_in_app=frames.__next__, tap_line=lambda line, page: clicks.append(line.text))
    monkeypatch.setattr(soda, '_rewind_fortune', lambda session, page: page)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(progress, 'wait', lambda *_: None)
    assert soda._start_full_auto_task(app) is board
    app.capture_in_app = iter((receipt, receipt, unknown)).__next__
    with pytest.raises(soda.UnconfirmedAd):
        soda._start_full_auto_task(app)
    assert clicks == ['开心收下']


def test_soda_handoff_rechecks_transient_ad_without_replaying_inputs(monkeypatch):
    board = soda_split_assets(('12889', .25, .192))
    ad = toutiao_page(('广告', .16, .04), ('14秒后可领奖励', .8, .05))
    frames = iter((toutiao_page(), ad, board, board))
    app = SimpleNamespace(capture_in_app=frames.__next__)
    monkeypatch.setattr(soda, '_rewind_fortune', lambda session, page: page)
    assert soda._start_full_auto_task(app) is board


def flip_board():
    line = ocr.Line
    return ocr.Screen(b'', 1080, 2400, [
        line('福利中心', .287, .056, .19, .02),
        line('金币收益23683', .165, .103, .22, .02),
        line('翻卡赢金币最高9999', .269, .461, .38, .02),
        line('已得8金币，翻十位卡最高得98', .269, .490, .40, .02),
        line('去翻卡', .852, .474, .10, .02),
        line('查额成功领大奖', .284, .695, .35, .02),
        line('去领取', .852, .707, .10, .02),
    ])


def test_soda_flip_defers_only_after_stable_unchanged_welfare(monkeypatch):
    board = flip_board()
    clicks, outcomes = [], []
    session = SimpleNamespace(adb=SimpleNamespace(serial='test-device'), capture_in_app=lambda: board,
                              tap_line=lambda line, page, **kwargs: clicks.append(line.text), coins=lambda: 23683)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(soda.earnings, 'start', lambda *args, **kwargs: SimpleNamespace(
        finish=lambda after, status: outcomes.append((after, status))))
    button = soda._fortune_row(board, 'flip-card').button
    assert button is not None
    assert soda.auto_run(session, 'flip-card', prepared=(board, (board, button))) == soda.AUTO_RETRY_LATER
    assert clicks == ['去翻卡']
    assert outcomes == [(23683, 'unconfirmed')]


@pytest.mark.parametrize('state', ['unknown', 'ad', 'changed-rank'])
def test_soda_flip_preserves_unconfirmed_or_active_page(monkeypatch, state):
    board = flip_board()
    invalid = ocr.Screen(b'', 1080, 2400, [])
    if state == 'ad':
        invalid.lines = [ocr.Line('24秒后可领奖励', .82, .07, .20, .02)]
    if state == 'changed-rank':
        invalid = flip_board()
        invalid.lines[3].text = '已得28金币，翻百位卡最高得998'
    frames = iter([board, invalid, board, invalid])
    clicks = []
    session = SimpleNamespace(capture_in_app=lambda: next(frames),
                              tap_line=lambda line, page, **kwargs: clicks.append(line.text))
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda seconds: None))
    button = soda._fortune_row(board, 'flip-card').button
    assert button is not None
    with pytest.raises(soda.UnconfirmedAd) as error:
        soda._task_flip(session, entry=(board, button))
    assert type(error.value) is soda.UnconfirmedAd
    assert clicks == ['去翻卡']


@pytest.mark.parametrize('resume_panel', [False, True])
def test_soda_full_auto_defers_unstarted_card_ad_and_checks_other_tasks(monkeypatch, resume_panel):
    board = flip_board()
    panel = toutiao_page(('看广告翻十位卡', .5, .55))
    button = soda._fortune_row(board, 'flip-card').button
    current = panel if resume_panel else board
    elapsed, taps, results, scans = [], [], [], []

    def tap(line, _page, **kwargs):
        nonlocal current
        taps.append(line.text)
        current = panel if line.text == '去翻卡' else board

    def scan(_session, key, top):
        scans.append((key, sum(elapsed)))
        if key == 'flip-card' and not results:
            return soda.TaskAvailability(button=button), (board, button)
        return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None

    def finish(after, status):
        results.append((after, status, sum(elapsed)))

    session = SimpleNamespace(adb=SimpleNamespace(serial='test'), shop_done_on=None,
                              capture_in_app=lambda: current, tap_line=tap, coins=lambda: 23683)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(progress, 'ad_countdown', lambda *_: nullcontext(lambda _: None))
    monkeypatch.setattr(progress, 'wait', lambda *args: elapsed.append(args[-1]))
    monkeypatch.setattr(soda.earnings, 'start', lambda *args, **kw: SimpleNamespace(finish=finish))
    monkeypatch.setattr(soda, '_start_fortune_task', lambda _: current)
    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    assert soda.run_full_auto(session) == 0
    assert taps == (['看广告翻十位卡'] if resume_panel else ['去翻卡', '看广告翻十位卡'])
    assert len(results) == 1 and results[0][:2] == (23683, 'unconfirmed')
    end = results[0][2]
    assert end >= 12
    assert any(key == 'watch' and 30 <= when - end < 120 for key, when in scans)
    assert scans[-1][0] == 'flip-card'
    assert scans[-1][1] - end >= soda.FULL_AUTO_FLIP_RETRY


@pytest.mark.parametrize('state', ['changed', 'hidden', 'ad', 'unknown'])
def test_soda_flip_does_not_defer_when_recheck_cannot_confirm_same_card(monkeypatch, state):
    board = flip_board()
    other = flip_board()
    if state == 'changed':
        other.lines[3].text = '已得28金币，翻百位卡最高得998'
    elif state == 'hidden':
        other.lines.pop(4)
    elif state == 'ad':
        other = toutiao_page(('广告', .1, .05), ('24秒后可领奖励', .8, .05))
    else:
        other.lines.clear()
    panel = toutiao_page(('看广告翻十位卡', .5, .55))
    frames = iter((panel, other))
    app = SimpleNamespace(capture_in_app=frames.__next__, tap_line=lambda *_: None)

    def failed_ad(*args, **kwargs):
        raise soda.AdNotStarted(board)

    monkeypatch.setattr(soda, '_watch_ad', failed_ad)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda _: None))
    with pytest.raises(soda.AdNotStarted):
        soda._task_flip(app)


def test_soda_ad_with_countdown_and_no_receipt_is_not_an_unstarted_ad(monkeypatch):
    board = flip_board()
    ad = toutiao_page(('广告', .1, .05), ('15秒后可领奖励', .8, .05))
    app = SimpleNamespace(adb=SimpleNamespace(), capture_in_app=lambda: board)
    elapsed = []
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append))
    monkeypatch.setattr(progress, 'wait_observed_ad', lambda *args: elapsed.append(args[-1]))
    with pytest.raises(soda.UnconfirmedAd) as failure:
        soda._wait_for_coin_ad(app, ad, feed=False, budget=150, awaiting_new=False,
                               observe_time=lambda _: None, return_to_reward=True)
    assert type(failure.value) is soda.UnconfirmedAd


def test_soda_flip_resumes_from_tens_and_watches_three_card_ads(monkeypatch):
    board = flip_board()
    panels = [ocr.Screen(b'', 1080, 2400, [ocr.Line(f'看广告翻{rank}位卡', .50, .60, .24, .02)])
              for rank in '十百千']
    reward = ocr.Screen(b'', 1080, 2400, [ocr.Line('恭喜累计翻出198金币', .50, .44, .32, .03),
                                        ocr.Line('开心收下', .50, .60, .16, .02)])
    frames = iter([*panels, reward, board])
    clicks, ads = [], []
    session = SimpleNamespace(capture_in_app=lambda: next(frames),
                              tap_line=lambda line, page, **kwargs: clicks.append(line.text))
    monkeypatch.setattr(soda, '_watch_ad', lambda session, *, return_to_reward: ads.append(return_to_reward))
    button = soda._fortune_row(board, 'flip-card').button
    assert button is not None
    assert soda._task_flip(session, entry=(board, button)) == '已翻开 4/4 张，本次观看 3 个广告'
    assert clicks == ['去翻卡', '看广告翻十位卡', '看广告翻百位卡', '看广告翻千位卡', '开心收下']
    assert ads == [True] * 3


def test_soda_service_busy_toast_prevents_clicking_the_inline_card(monkeypatch):
    board = flip_board()
    clicks = []

    def tap(line, page, *, after_input):
        clicks.append(line.text)
        after_input()

    session = SimpleNamespace(adb=SimpleNamespace(screencap=lambda: b'early frame'), tap_line=tap,
                              capture_in_app=lambda: board)
    toast = ocr.Line('系统繁忙，请稍后重试', .50, .77, .35, .02)
    monkeypatch.setattr(ocr, 'read_crop', lambda frame, bounds: [toast])
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda seconds: None))
    button = soda._fortune_row(board, 'flip-card').button
    with pytest.raises(soda.FlipEntryNotOpened, match='系统繁忙'):
        soda._open_flip_panel(session, board, button)
    assert clicks == ['去翻卡']


def test_soda_taps_only_the_confirmed_highlighted_next_card(monkeypatch):
    board = flip_board()
    card = ocr.Line('十位卡', .607, .608, .08, .02)
    board.lines.append(card)
    image = Image.new('RGB', (board.width, board.height), 'black')
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    board.png = buffer.getvalue()
    assert soda._inline_flip_card(board, 1) is None
    image.paste((255, 185, 92), (596, 1240, 716, 1301))
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    board.png = buffer.getvalue()
    assert soda._inline_flip_card(board, 1) is card

    reward = ocr.Screen(b'', 1080, 2400, [ocr.Line('看广告翻十位卡', .50, .60, .24, .02)])
    screens = iter([board] * 4 + [reward])
    clicks = []
    session = SimpleNamespace(capture_in_app=lambda: next(screens),
                              tap_line=lambda line, page, **kwargs: clicks.append(line.text))
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda seconds: None))
    button = soda._fortune_row(board, 'flip-card').button
    assert soda._open_flip_panel(session, board, button) is reward
    assert clicks == ['去翻卡', '十位卡']


def test_soda_direct_inline_ad_is_watched_before_next_card_and_final_claim(monkeypatch):
    board = flip_board()
    active_ad = ocr.Screen(b'', 1080, 2400, [ocr.Line('广告', .11, .06, .05, .02),
                                           ocr.Line('24秒后可领奖励', .82, .07, .20, .02)])
    next_card = ocr.Screen(b'', 1080, 2400, [ocr.Line('看广告翻百位卡', .50, .60, .24, .02)])
    last_card = ocr.Screen(b'', 1080, 2400, [ocr.Line('看1个广告翻千位卡', .50, .60, .24, .02)])
    reward = ocr.Screen(b'', 1080, 2400, [ocr.Line('恭喜累计翻出', .50, .40, .28, .02),
                                        ocr.Line('1168金币', .50, .49, .18, .02),
                                        ocr.Line('直接领取', .50, .60, .16, .02)])
    frames = iter([board] * 4 + [active_ad, next_card, last_card, reward, board])
    card = ocr.Line('十位卡', .61, .62, .08, .02)
    monkeypatch.setattr(soda, '_inline_flip_card', lambda page, rank: card if rank == 1 else None)
    monkeypatch.setattr(soda, 'time', SimpleNamespace(sleep=lambda seconds: None))
    actions = []

    def watch(session, *, return_to_reward, initial=None):
        assert return_to_reward
        actions.append('直接打开的广告' if initial is active_ad else '弹窗按钮打开的广告')

    monkeypatch.setattr(soda, '_watch_ad', watch)
    session = SimpleNamespace(capture_in_app=lambda: next(frames),
                              tap_line=lambda line, page, **kwargs: actions.append(line.text))
    button = soda._fortune_row(board, 'flip-card').button
    assert soda._task_flip(session, entry=(board, button)) == '已翻开 4/4 张，本次观看 3 个广告'
    assert actions == ['去翻卡', '十位卡', '直接打开的广告', '看广告翻百位卡', '弹窗按钮打开的广告',
                       '看1个广告翻千位卡', '弹窗按钮打开的广告', '直接领取']


@pytest.mark.parametrize('retry_outcome', [0, soda.AUTO_RETRY_LATER, 1])
def test_soda_full_auto_checks_other_tasks_and_retries_flip_after_cooldown(monkeypatch, retry_outcome):
    board = flip_board()
    button = soda._fortune_row(board, 'flip-card').button
    waits, checks, starts = [], [], []
    monkeypatch.setattr(soda, 'time', SimpleNamespace(monotonic=lambda: sum(waits)))
    monkeypatch.setattr(soda, '_start_fortune_task', lambda session: board)
    monkeypatch.setattr(soda, 'set_task', lambda key: None)
    monkeypatch.setattr(soda, 'report', lambda *args, **kwargs: None)
    monkeypatch.setattr(progress, 'wait', lambda *args: waits.append(args[-1]))

    def scan(session, key, top):
        checks.append((key, sum(waits)))
        if key == 'flip-card':
            return soda.TaskAvailability(button=button), (board, button)
        return soda.TaskAvailability(daily_done=True, done_text='明日再来'), None

    def execute(session, key, *, prepared, one_tier=False):
        assert key == 'flip-card'
        assert one_tier is False
        starts.append(sum(waits))
        assert len(starts) <= 2
        return soda.AUTO_RETRY_LATER if len(starts) == 1 else retry_outcome

    monkeypatch.setattr(soda, '_scan_full_auto_task', scan)
    monkeypatch.setattr(soda, 'auto_run', execute)
    blank = ocr.Screen(b'', 100, 200, [])
    result = soda.run_full_auto(SimpleNamespace(shop_done_on=None, capture_in_app=lambda: blank))
    assert result == (1 if retry_outcome == 1 else 0)
    assert starts == [0, soda.FULL_AUTO_FLIP_RETRY]
    assert {'listen', 'watch'} <= {key for key, t in checks if t < starts[1]}


def test_douyin_reads_unlocking_tier_instead_of_the_first_card():
    screen = douyin_chest_frame(('连续看视频30天赚65元', .29, .28, .49),
                               ('188/188', .12, .37, .12), ('228', .28, .37, .06),
                               ('40/288', .452, .37, .12), ('解锁中', .452, .395, .075),
                               ('328', .62, .37, .06), task_page=True)
    assert screen.video_progress() == (40, 288)


def test_douyin_recrops_the_active_card_when_the_ocr_merges_adjacent_digits(monkeypatch):
    screen = douyin_chest_frame(('连续看视频30天赚65元', .29, .28, .49), ('已领', .12, .395, .06),
                               ('40/2888994', .469, .37, .23), ('解锁中', .452, .395, .075), task_page=True)
    screen.path = 'screen.png'
    crops = []

    def numeric_ocr(args):
        crops.append(args)
        return {'lines': [{'text': '40/288', 'x': .391, 'y': .359, 'w': .123, 'h': .016}]}

    monkeypatch.setattr(douyin, '_ocr_helper', numeric_ocr)
    assert screen.video_progress() == (40, 288)
    mode, _, left, top, width, height = crops[0]
    assert mode == 'num'
    assert .36 < float(left) / screen.width < .39
    assert float(left) + float(width) < .55 * screen.width
    assert float(top) + float(height) < .40 * screen.height


def test_douyin_falls_back_to_task_card_ocr_when_no_fraction_is_in_the_full_image(monkeypatch):
    screen = douyin_chest_frame(('连续看视频30天赚65元', .29, .28, .49), ('去看视频', .85, .28, .12),
                               ('188', .12, .37, .06), task_page=True)
    crops = []

    def read_crop(frame, bounds):
        crops.append(bounds)
        return [ocr.Line('38／328', .62, .37, .13, .016), ocr.Line('解锁中', .62, .395, .075, .012)]

    monkeypatch.setattr(ocr, 'read_crop', read_crop)
    assert screen.video_progress() == (38, 328)
    assert len(crops) == 1


def test_douyin_feed_recognizes_merged_bottom_tabs_only_in_navigation():
    assert douyin_chest_frame(('首页朋友', .201, .916, .28)).on_video_feed()
    assert not douyin_chest_frame(('首页朋友', .201, .72, .28)).on_video_feed()
    assert not douyin_chest_frame(('首页朋友', .75, .916, .28)).on_video_feed()


def test_douyin_feed_verifies_earning_icon_twice_without_other_tabs(monkeypatch):
    first, fresh = douyin_chest_frame(), douyin_chest_frame()
    first.png = fresh.png = b'feed'
    reads, taps = [], []

    def icon(page):
        reads.append(page)
        return douyin.ScreenText('赚钱', (.442, .88, .114, .053))

    monkeypatch.setattr(douyin, '_read_earning_icon', icon)
    monkeypatch.setattr(ocr, 'read_crop', lambda *_: [])
    monkeypatch.setattr(douyin, 'capture', lambda: fresh)
    monkeypatch.setattr(douyin, 'tap_text', lambda target, page: taps.append((target.text, page)))
    assert first.on_video_feed()
    assert douyin.tap_earning_tab(first)
    assert reads == [first, fresh] and taps == [('赚钱', fresh)]
    covered = douyin_chest_frame(popup=True)
    covered.png = b'covered'
    assert not covered.on_video_feed()


def test_douyin_feed_reads_gold_digits_above_red_packet(monkeypatch):
    page = douyin_chest_frame(('首页朋友', .201, .916, .28), ('527', .92, .517, .05))
    page.width, page.height = 720, 1600
    image = Image.new('RGB', (720, 1600), 'navy')
    draw = ImageDraw.Draw(image)
    draw.rectangle((615, 428, 673, 485), fill='#ff3050')
    draw.text((630, 407), '46', fill='#ffe3ae', font_size=21)
    data = io.BytesIO()
    image.save(data, format='PNG')
    page.png = data.getvalue()

    def recognize(args):
        assert args[0] == 'ocr'
        with Image.open(args[1]) as mask:
            assert mask.height == 108 and mask.getextrema() == (0, 255)
        return {'lines': [dict(text='46', x=.3, y=.2, w=.4, h=.5)]}

    monkeypatch.setattr(douyin, '_ocr_helper', recognize)
    assert page.feed_progress() == 46
    page.png = png_frame(720, 1600)
    page.lines.append(douyin.ScreenText('30', (.88, .17, .03, .02)))
    assert page.feed_progress() == 30


def test_douyin_feed_return_waits_for_earning_tab_without_pressing_back(monkeypatch):
    feed = douyin_chest_frame(('首页朋友', .201, .916, .28))
    hint = douyin_chest_frame(('再按一次退出', .5, .80, .22))
    board = douyin_chest_frame(task_page=True)
    board.balance = lambda: 4847
    pages = iter([douyin_chest_frame(), feed, hint, douyin_chest_frame(), feed, board])
    attempts = []
    monkeypatch.setattr(douyin, 'capture', pages.__next__)
    monkeypatch.setattr(douyin, 'tap_earning_tab', lambda page: attempts.append(page) or len(attempts) == 2)
    monkeypatch.setattr(douyin, 'input_cmd', lambda *_: pytest.fail('视频页不应按返回键'))
    monkeypatch.setattr(douyin, 'pause', lambda *_: None)
    assert douyin.reach_task_page(prepare_task=True, returning_from_feed=True) is board
    assert attempts == [feed, feed]


def test_douyin_unverified_feed_return_stops_without_back_or_guessing(monkeypatch):
    pages = []
    monkeypatch.setattr(douyin, 'capture', lambda: pages.append(1) or douyin_chest_frame())
    monkeypatch.setattr(douyin, 'input_cmd', lambda *_: pytest.fail('页面不明时不应连按返回'))
    monkeypatch.setattr(douyin, 'pause', lambda *_: None)
    monkeypatch.setattr(douyin, 'recover_page', lambda *args, **kw: None)
    with pytest.raises(douyin.UnresolvedScreen, match='返回赚钱任务页'):
        douyin.reach_task_page(prepare_task=True, returning_from_feed=True)
    assert len(pages) == 4


@pytest.mark.parametrize('retry_progress', [False, True])
def test_douyin_finishes_the_initial_video_tier_without_excess_swipes(monkeypatch, retry_progress):
    board = SimpleNamespace(video_progress=lambda: (187, 188))
    button = SimpleNamespace(text='去看视频')
    feed = SimpleNamespace(rest_reminder=lambda: False, task_page=lambda: False, video_reward=lambda: False,
                           on_video_feed=lambda: True, popup_suspected=lambda: False, feed_progress=lambda: 188,
                           lines=[])
    current = SimpleNamespace(video_progress=lambda: (188, 188))
    first = SimpleNamespace(video_progress=lambda: None) if retry_progress else board
    pages = iter([(first, button), (current, button)])
    swipes = []
    monkeypatch.setattr(douyin, '_search_task_list', lambda *args, **kwargs: next(pages))
    monkeypatch.setattr(douyin, 'enter_task', lambda *args, **kwargs: feed)
    monkeypatch.setattr(douyin, '_task_list_open', lambda page: False)
    monkeypatch.setattr(douyin, 'reach_task_page', lambda **kwargs: current)
    monkeypatch.setattr(douyin, 'capture', lambda: board)
    monkeypatch.setattr(douyin, '_read_task_entry', lambda page, match: (page, button))
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None))
    monkeypatch.setattr(douyin, 'swipe', lambda *args, **kwargs: swipes.append(args))
    monkeypatch.setattr(douyin.task_log, 'write', lambda *args, **kwargs: None)
    monkeypatch.setattr(douyin.task_log, 'set_progress', lambda *args, **kwargs: None)
    assert douyin.finish_video(board, until_complete=True) == (current, True)
    assert not swipes


@pytest.mark.parametrize('completed, expected', [((), [947.5, 1537.5]), (('游戏',), [1537.5])])
def test_search_clicks_each_safe_keyword_and_skips_protected_categories(monkeypatch, completed, expected):
    line = kuaishou.Line
    lines = [line('推荐热词', 120, 630, 110, 30), line('暂无更多热词', 360, 2050, 180, 40)]
    for title, y in [('游戏', 880), ('银 行 卡', 1170), ('旅行', 1470), ('金融', 1730)]:
        lines.extend([line(title, 250, y, 150, 30), line('去搜索', 900, y + 45, 110, 45)])
    app = object.__new__(kuaishou.KuaishouRewards)
    app.rules = kuaishou.load_rules('kuaishou')
    app.deadline = 60
    app.adb = SimpleNamespace(recovery_seconds=0)
    app._watch_search_ad = lambda previous: kuaishou.SearchAdReceipt(20, frozenset())
    app._after_search_ad = lambda amount, offer_progress: lines
    clicked, closed = [], []
    app.tap_target = lambda bounds, text, **kwargs: clicked.append(kwargs['locate_line'](lines).cy)
    app._leave_search_page = lambda: closed.append(True)
    monkeypatch.setattr(kuaishou, 'time', SimpleNamespace(time=lambda: 0))
    monkeypatch.setattr(kuaishou, 'report_progress', lambda *args, **kwargs: None)
    assert app._run_search(lines, completed_words=completed) == 'done:已处理 2 个推荐热词'
    assert clicked == expected and closed == [True]
