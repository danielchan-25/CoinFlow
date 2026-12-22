import gc
import io
import json
import queue
import random
import subprocess
import sys
from collections import deque
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from droidfleet import device, log, ocr, ollama, rules, safety, session, tasklist
from droidfleet.apps import douyin, soda_music, toutiao

if sys.platform == 'win32':
    from scripts import douyin_ocr, droidfleet_gui as gui

windows_only = pytest.mark.skipif(sys.platform != 'win32', reason='Windows console')


@windows_only
def test_douyin_chest_button_runs_the_chest_task():
    task = next(task for task in gui.DOUYIN_TASKS if task.label == '开宝箱得金币')
    commands = []
    console = SimpleNamespace(run_cmd=lambda argv, title, **kwargs: commands.append((argv, title)))
    gui.App._select_task(console, 'douyin', '抖音极速版', task)
    assert commands == [(('douyin_rewards.py', '--task', 'chest'), '抖音极速版·开宝箱得金币')]


@windows_only
def test_douyin_full_auto_button_shows_and_dispatches_chest_first():
    task, sequence = gui.AUTOMATION_TASKS['douyin']
    labels = [douyin.DOUYIN_TASKS[key][0] for key in douyin.FULL_AUTO_ORDER]
    assert ' → '.join(labels) in task.detail
    assert sequence == '开宝箱 → 看广告 → 逛街'
    commands = []
    console = SimpleNamespace(run_cmd=lambda argv, title, **kwargs: commands.append((argv, title)))
    gui.App._select_task(console, 'douyin', '抖音极速版', task)
    assert commands == [(('douyin_rewards.py', '--task', 'full'), '抖音极速版·全自动')]


@windows_only
def test_toutiao_full_auto_dispatch_and_sequence():
    task, sequence = gui.AUTOMATION_TASKS['toutiao']
    assert sequence == '签到弹窗 → 开宝箱 → 看广告 → 限时预约'
    assert ' → '.join(toutiao.TASKS[key] for key in toutiao.FULL_AUTO_ORDER) in task.detail
    commands = []
    console = SimpleNamespace(run_cmd=lambda argv, title, **kw: commands.append((argv, title)))
    gui.App._select_task(console, 'toutiao', '今日头条', task)
    assert commands == [(('toutiao_rewards.py', '--task', 'full'), '今日头条·全自动')]


@windows_only
def test_toutiao_console_buttons_dispatch_distinct_tasks():
    commands = []
    console = SimpleNamespace(run_cmd=lambda argv, title, **kwargs: commands.append((argv, title)))
    for task in gui.TOUTIAO_TASKS:
        gui.App._select_task(console, 'toutiao', '今日头条', task)
    assert commands == [(('toutiao_rewards.py', '--task', 'checkin'), '今日头条·签到领金币'),
                        (('toutiao_rewards.py', '--task', 'chest'), '今日头条·开宝箱得金币'),
                        (('toutiao_rewards.py', '--task', 'ad'), '今日头条·看广告赚钱'),
                        (('toutiao_rewards.py', '--task', 'read'), '今日头条·看头条赚金币'),
                        (('toutiao_rewards.py', '--task', 'reserve'), '今日头条·限时预约领金币'),
                        (('toutiao_rewards.py', '--task', 'search'), '今日头条·搜索得金币')]
    assert gui.SCRIPT_APPS['toutiao_rewards.py'] == 'toutiao'


@windows_only
def test_console_groups_only_verified_device_aliases_and_preserves_active_transport():
    usb, wifi, other, unknown = 'usb-unit', '192.0.2.1:5000', '192.0.2.2:5000', '192.0.2.3:5000'
    online = [wifi, other, usb, unknown]
    hardware = {usb: 'physical-a', wifi: 'physical-a', other: 'physical-b'}
    choose = gui.preferred_device_transports
    assert choose(online, hardware, set(), None) == {wifi: usb, usb: usb, other: other, unknown: unknown}
    assert choose(online, hardware, {wifi}, usb)[usb] == wifi
    assert choose(online, hardware, set(), wifi)[usb] == wifi


@windows_only
def test_console_requires_confirmation_for_an_active_job_on_an_offline_alias(monkeypatch):
    old_serial = 'usb-unit'
    new_serial = '192.0.2.1:5000'
    job = gui.DeviceJob(SimpleNamespace(poll=lambda: None), 'soda', hardware_id='physical-a')
    app = SimpleNamespace(device_var=SimpleNamespace(get=lambda: new_serial), online_devices=[new_serial],
                          device_hardware={new_serial: 'physical-a'}, jobs={old_serial: job}, root=None)
    prompts = []
    monkeypatch.setattr(gui.messagebox, 'askyesno', lambda *args, **kwargs: prompts.append(args) or False)
    monkeypatch.setattr(gui.subprocess, 'Popen', lambda *args, **kwargs: pytest.fail('started duplicate job'))
    gui.App.run_cmd(app, ('soda.py', 'inspect'), task_label='识别页面')
    assert len(prompts) == 1
    assert app.jobs == {old_serial: job}


def test_legacy_session_is_never_read_as_executable_data(tmp_path, monkeypatch):
    monkeypatch.setattr(session, 'STATE_DIR', tmp_path)
    monkeypatch.setattr(session, 'STATE', tmp_path / 'human_session.json')
    legacy = tmp_path / 'soda_human_state.pkl'
    legacy.write_bytes(b'legacy session data')
    monkeypatch.setattr(session, 'LEGACY', legacy, raising=False)
    monkeypatch.delenv('ADB_SERIAL', raising=False)
    monkeypatch.delenv('ANDROID_SERIAL', raising=False)
    original = Path.open
    opened = []

    def open_path(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', open_path)
    assert isinstance(session.load('soda_music').rng, random.Random)
    assert legacy not in opened


@pytest.mark.parametrize('content', ['[]', '{"started":1}', '{"seed":1,"started":1,"rng":[3,[],null]}'])
def test_invalid_session_falls_back_to_new_profile(tmp_path, monkeypatch, content):
    path = tmp_path / 'human_session.json'
    path.write_text(content, encoding='utf-8')
    monkeypatch.setattr(session, '_state_path', lambda: path)
    assert isinstance(session.load('soda_music').rng, random.Random)


def test_session_roundtrip_is_json_and_keeps_rng(tmp_path, monkeypatch):
    monkeypatch.setattr(session, 'STATE_DIR', tmp_path)
    monkeypatch.setenv('ADB_SERIAL', 'test-device-1')
    profile = session.load('soda_music')
    profile._liked_last = True
    session.save(profile)
    document = json.loads(session._state_path().read_text(encoding='utf-8'))
    assert document['version'] == 1
    restored = session.load('soda_music')
    assert restored.rng.getstate() == profile.rng.getstate()
    assert restored.started == profile.started
    assert restored._liked_last is True
    monkeypatch.setenv('ADB_SERIAL', 'test-device-2')
    assert not session._state_path().exists()


def test_douyin_releases_each_frame_after_use(tmp_path, monkeypatch):
    monkeypatch.setattr(douyin.tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(douyin, '_TEMP_DIR', None, raising=False)
    monkeypatch.setattr(douyin, '_ocr_helper', lambda args: {'width': 40, 'height': 80, 'lines': []})
    for _ in range(4):
        screen = douyin.Screen(b'frame')
        path = Path(screen.path)
        assert path.read_bytes() == b'frame'
        del screen
        gc.collect()
        assert not path.exists()


def test_douyin_releases_frame_when_ocr_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(douyin.tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(douyin, '_TEMP_DIR', None, raising=False)

    def fail(args):
        raise douyin.RunError('OCR failed')

    monkeypatch.setattr(douyin, '_ocr_helper', fail)
    with pytest.raises(douyin.RunError):
        douyin.Screen(b'frame')
    assert not list(tmp_path.rglob('*.png'))


@pytest.mark.parametrize('url', ['https://example.com/api/chat', 'http://127.0.0.1:no/api/chat',
                                 'http://127.0.0.1:65536/api/chat', 'http://127.0.0.1/{one,two}',
                                 'http://127.0.0.1/api/\tchat'])
def test_ollama_rejects_invalid_endpoints_before_process_start(monkeypatch, url):
    monkeypatch.setattr(ollama.subprocess, 'run', lambda *args, **kwargs: pytest.fail('curl started'))
    with pytest.raises(ollama.OllamaFailure):
        ollama.ollama_http_response(b'{}', url)


def test_ollama_disables_user_curl_settings_and_bounds_subprocess(monkeypatch):
    def run(argv, **kwargs):
        assert argv[1] == '--disable'
        assert '--globoff' in argv
        assert '--max-filesize' in argv
        assert '--location' not in argv
        assert kwargs['timeout'] <= 10
        return subprocess.CompletedProcess(argv, 0, b'{}\n200', b'')

    monkeypatch.setattr(ollama.subprocess, 'run', run)
    assert ollama.ollama_http_response(b'{}', 'http://127.0.0.1:11434/api/chat', timeout=5) == b'{}'


def test_ocr_rejects_impossible_geometry_and_reports_recognition_failure(monkeypatch):
    fake_adb = SimpleNamespace(screencap=lambda: b'frame')
    result = {'width': 100, 'height': 200, 'lines': [
        {'text': '去完成', 'x': 0.8, 'y': 0.8, 'w': float('nan'), 'h': 0.05},
    ]}
    monkeypatch.setattr(ocr, 'helper_output', lambda *a, **k: json.dumps(result).encode())
    with pytest.raises(ocr.OcrError, match='无效数据') as failure:
        ocr.capture(fake_adb)
    assert failure.value.png == b'frame'


@pytest.mark.parametrize('detail', ['error: more than one device/emulator',
                                    'error: device unauthorized.'])
def test_adb_does_not_retry_selection_or_authorization_errors(detail):
    assert not device.is_adb_transport_failure(detail)


def test_invalid_rule_update_leaves_original_file_intact(tmp_path, monkeypatch):
    source = tmp_path / 'rules.json'
    source.write_text(json.dumps({'values': {'rate': 3},
                                 'schema': {'rate': {'type': 'integer', 'min': 1}}}), encoding='utf-8')
    monkeypatch.setenv('DROIDFLEET_RULES_DIR', str(tmp_path))
    old = source.read_bytes()
    args = SimpleNamespace(file=source.name, key='rate', value='0')
    with pytest.raises(rules.RuleError, match='小于下限'):
        rules._cmd_set(args)
    assert source.read_bytes() == old


def test_screenshots_and_ocr_text_are_opt_in(tmp_path, monkeypatch):
    monkeypatch.setattr(log, 'ROOT', tmp_path)
    monkeypatch.setattr(log, '_config', lambda: {})
    monkeypatch.delenv('DROIDFLEET_LOG_FILE', raising=False)
    run = log.RunLog('audit')
    try:
        assert run.save_screen(b'test-only', 'test') is None
        assert run.ocr_lines is False
    finally:
        run.close()


@windows_only
def test_gui_uses_same_interpreter_in_source_mode(monkeypatch):
    monkeypatch.delenv('DROIDFLEET_PYTHON', raising=False)
    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    monkeypatch.setattr(sys, 'executable', 'test-venv/python.exe')
    assert gui.find_python() == 'test-venv/python.exe'


@windows_only
def test_gui_worker_enqueues_callback_without_using_tk():
    called = []
    app = object.__new__(gui.App)
    app.log_queue = queue.Queue()
    app._post_ui(called.append, 'updated')
    assert not called
    app._drain_log(1)
    assert called == ['updated']


@windows_only
def test_gui_duplicate_scrcpy_failures_apply_once():
    mirror = gui.ScrcpyMirror(SimpleNamespace(), 0, 'test', lambda cause: seen.append(cause))
    other = gui.ScrcpyMirror(SimpleNamespace(), 0, 'test', lambda cause: seen.append(cause))
    assert mirror.title != other.title
    seen = []
    mirror._report_fail('attach failed')
    mirror._report_fail('process quit')
    assert seen == ['attach failed']


def test_missing_earnings_schema_during_first_write_is_empty(tmp_path):
    import sqlite3
    from datetime import date

    from droidfleet import earnings

    path = tmp_path / 'initial.sqlite3'
    sqlite3.connect(path).close()
    assert earnings.daily_earnings(path, date.today()) == []


@pytest.mark.parametrize('label', ['信 用 卡', '银\u200b行卡', '临时\u3000验 证 码', '开ＳＶＩＰ'])
def test_safety_recognizes_spaced_and_fullwidth_text(label):
    assert safety.check(label) is not None


def test_rewind_confirms_sparse_ocr_with_top_header_on_both_frames():
    first = SimpleNamespace(fingerprint={'逛街赚金币': 0.40}, top=True)
    second = SimpleNamespace(fingerprint={'逛街赚金币': 0.405}, top=True)
    swipes = []
    assert tasklist.rewind(first, read=lambda: second, scroll_up=swipes.append,
                           is_list=lambda p: True, at_top=lambda p: p.top,
                           position=lambda p: p.fingerprint, max_swipes=1) is second
    assert swipes == [first]


def test_focused_ocr_preserves_raw_tasks_missing_from_partial_crop(monkeypatch):
    title = ocr.Line('搜索看广告', .30, .41, .18, .03)
    other = ocr.Line('逛街赚金币', .24, .62, .17, .03)
    refined = ocr.Line('逛街赚金币', .242, .625, .15, .03)
    page = ocr.Screen(b'test', 100, 200, [title, other])
    monkeypatch.setattr(ocr, 'read_crop', lambda screen, bounds: [refined] if bounds[0] < 30 else [])
    focused = tasklist.focused_ocr(page)
    assert focused is not None
    assert focused.lines == [title, refined]


@windows_only
def test_console_can_stop_job_when_taskkill_times_out(monkeypatch):
    stopped = []
    process = SimpleNamespace(pid=123, poll=lambda: 0 if stopped else None,
                              kill=lambda: stopped.append(True), wait=lambda **kwargs: 0)
    app = object.__new__(gui.App)
    app.jobs = {'device-a': gui.DeviceJob(process, 'soda')}
    app.append_log = lambda *args, **kwargs: None
    app._update_stop_button = lambda: None

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('taskkill', 4)

    monkeypatch.setattr(gui.subprocess, 'run', timeout)
    assert app._stop_job('device-a')
    assert stopped == [True]
    assert app.jobs['device-a'].stop_requested


@windows_only
def test_console_can_still_report_a_later_failure_after_an_unsuccessful_stop(monkeypatch):
    def wait(**kwargs):
        raise subprocess.TimeoutExpired('task', 2)

    process = SimpleNamespace(pid=123, poll=lambda: None, wait=wait)
    app = object.__new__(gui.App)
    job = gui.DeviceJob(process, 'soda')
    app.jobs = {'device-a': job}
    app.append_log = lambda *args, **kwargs: None
    monkeypatch.setattr(gui.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(returncode=0))

    assert not app._stop_job('device-a')
    assert not job.stop_requested


def test_soda_round_keeps_previous_ledger_when_replace_fails(tmp_path, monkeypatch):
    path = tmp_path / 'round.json'
    path.write_text('{"id":"original"}', encoding='utf-8')
    monkeypatch.setattr(soda_music, 'ledger_path', lambda: path)

    def locked(*args, **kwargs):
        raise PermissionError('file is locked')

    monkeypatch.setattr(Path, 'replace', locked)
    with pytest.raises(PermissionError):
        soda_music.save_round({'id': 'new'})
    assert json.loads(path.read_text(encoding='utf-8')) == {'id': 'original'}
    assert list(tmp_path.iterdir()) == [path]


def test_soda_round_reports_corruption_instead_of_resetting_ledger(tmp_path, monkeypatch):
    path = tmp_path / 'round.json'
    path.write_text('{', encoding='utf-8')
    monkeypatch.setattr(soda_music, 'ledger_path', lambda: path)
    with pytest.raises(soda_music.LedgerError, match='账本'):
        soda_music.load_round()
    assert path.read_text(encoding='utf-8') == '{'


def test_soda_manual_ledgers_use_different_paths_per_device(tmp_path, monkeypatch):
    monkeypatch.setattr(soda_music, 'ROOT', tmp_path)
    monkeypatch.setenv('ADB_SERIAL', 'device-a')
    path_a = soda_music.ledger_path()
    monkeypatch.setenv('ADB_SERIAL', 'device-b')
    path_b = soda_music.ledger_path()
    assert path_a != path_b
    assert 'device-a' not in str(path_a)


@pytest.fixture
def douyin_adb_clock(monkeypatch):
    sleeps = []
    monkeypatch.setattr(douyin, 'time', SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))
    monkeypatch.setattr(douyin, 'local_argv', lambda exe, args: list(args))
    for name in ('countdown', 'pause_countdown'):
        monkeypatch.setattr(douyin.progress, name, lambda *args: nullcontext())
    monkeypatch.setattr(douyin.progress, 'emit', lambda *args, **kwargs: None)
    monkeypatch.setattr(log, 'adb_result', lambda **kwargs: None)
    monkeypatch.setenv('ADB_SERIAL', '192.0.2.1:4321')
    return sleeps


def test_douyin_recovers_a_read_after_wireless_disconnect(monkeypatch, douyin_adb_clock):
    calls = []

    def run(argv, **options):
        calls.append(argv[3:])
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 1, b'', b'error: closed')
        return subprocess.CompletedProcess(argv, 0, b'result', b'')

    monkeypatch.setattr(douyin.subprocess, 'run', run)
    arguments = ('shell', 'dumpsys', 'window', 'displays')
    assert douyin.adb(*arguments) == b'result'
    assert calls[0] == calls[-1] == list(arguments)
    assert ['connect', '192.0.2.1:4321'] in calls
    assert douyin_adb_clock == [5]


def test_douyin_read_recovery_stops_at_sixty_seconds(monkeypatch, douyin_adb_clock):
    def run(argv, **options):
        return subprocess.CompletedProcess(argv, 1, b'', b'error: device offline')

    monkeypatch.setattr(douyin.subprocess, 'run', run)
    with pytest.raises(douyin.RunError, match='60 秒'):
        douyin.adb('exec-out', 'screencap', '-p')
    assert sum(douyin_adb_clock) == 60


def test_douyin_does_not_replay_a_touch_or_retry_unauthorized_read(monkeypatch, douyin_adb_clock):
    calls = []

    def run(argv, **options):
        calls.append(argv)
        detail = b'error: closed' if 'input' in argv else b'error: device unauthorized.'
        return subprocess.CompletedProcess(argv, 1, b'', detail)

    monkeypatch.setattr(douyin.subprocess, 'run', run)
    with pytest.raises(douyin.CommandFailure, match='closed'):
        douyin.adb('shell', 'input', 'tap', '20', '30')
    with pytest.raises(douyin.CommandFailure, match='unauthorized'):
        douyin.adb('shell', 'dumpsys', 'window', 'displays')
    assert len(calls) == 2
    assert not douyin_adb_clock


@windows_only
@pytest.mark.parametrize('when', [None, 'not-a-date', '2026-12-02T01:00:00'])
def test_console_rejects_earnings_events_without_a_valid_timezone(when):
    assert gui.read_earning(json.dumps({'task': '逛街', 'scope': 'task', 'delta': 5, 'at': when})) is None


@windows_only
def test_console_earnings_event_preserves_reported_time():
    event = json.dumps({'task': '逛街', 'scope': 'task', 'delta': 5, 'at': '2026-12-02T12:34:00+08:00'})
    settled = gui.read_earning(event)
    assert settled is not None and settled.delta == 5
    assert settled.at.timestamp() == 1796186040


@windows_only
def test_windows_ocr_recognizes_synthetic_image_with_installed_binding(tmp_path):
    import os

    from PIL import Image, ImageDraw, ImageFont

    try:
        douyin_ocr._windows_engine()
    except (ModuleNotFoundError, RuntimeError) as error:
        pytest.skip(str(error))
    font_path = Path(os.environ['WINDIR']) / 'Fonts' / 'arial.ttf'
    if not font_path.is_file():
        pytest.skip('Arial fixture font unavailable')
    font = ImageFont.truetype(str(font_path), 54)
    frame = Image.new('RGB', (520, 220), 'white')
    ImageDraw.Draw(frame).text((38, 35), 'Account 12345', fill='black', font=font)
    path = tmp_path / 'code.png'
    frame.save(path)
    width, height, lines = douyin_ocr._windows_lines(path, None, False)
    assert (width, height) == frame.size
    assert any('12345' in line['text'] for line in lines)


@windows_only
@pytest.mark.parametrize('address, port', [('192.0.2.256', '1000'), ('192.0.2.1', '0'),
                                          ('192.0.2.1', '65536'), ('192.0.2.1', '×111')])
def test_console_rejects_invalid_wireless_fields(address, port):
    with pytest.raises(ValueError):
        gui.wireless_endpoint(address, port)


@windows_only
def test_wireless_connection_requires_device_online_not_just_connect_response(monkeypatch):
    endpoint = gui.wireless_endpoint('192.0.2.1', '38569')
    reports = iter([[(endpoint, 'offline')], [(endpoint, 'unauthorized')]])
    requests = []
    monkeypatch.setattr(gui, 'device_report', lambda: next(reports))

    def adb(args, **kwargs):
        requests.append(args)
        return subprocess.CompletedProcess(args, 0, 'connected to test endpoint', '')

    monkeypatch.setattr(gui, 'adb_run', adb)
    connected, detail = gui.connect_wireless_device(endpoint)
    assert connected is False and '尚未授权' in detail
    assert requests == [['disconnect', endpoint], ['connect', endpoint]]


@windows_only
def test_console_tracks_each_device_without_accepting_stale_job_updates():
    app = object.__new__(gui.App)
    app.jobs = {'device-a': gui.DeviceJob(SimpleNamespace(pid=123), 'soda'),
                'device-b': gui.DeviceJob(SimpleNamespace(pid=456), 'soda')}
    app.live_coins = {}
    app.append_log = lambda *args, **kwargs: None
    app._update_stop_button = lambda: None
    app._show_device_earnings = lambda: None
    event_time = datetime.now().astimezone()
    first = gui.CoinUpdate('逛街', event_time, 'credit', 13)
    second = gui.CoinUpdate('翻卡', event_time, 'task', 33)
    app._record_job_update(gui.JobOutput('device-a', 123, first))
    assert app._record_job_update(gui.JobOutput('device-b', 456, second))
    assert app.live_coins['device-a', 'soda'].received == 13
    assert app.live_coins['device-b', 'soda'].delta == 33
    old_job = gui.DeviceJob(SimpleNamespace(pid=555), 'soda')
    assert not app._record_job_update(gui.JobOutput('device-b', 555, gui.JobExit(old_job, 0)))
    assert set(app.jobs) == {'device-a', 'device-b'}


@windows_only
@pytest.mark.parametrize('code, stopped, should_warn', [
    (2, False, True), (0, False, False), (1, True, False), (130, False, False), (0xC000013A, False, False),
])
def test_console_prompts_for_abnormal_process_exit(monkeypatch, code, stopped, should_warn):
    visible_alerts, callbacks, logs = [], [], []
    app = object.__new__(gui.App)
    app.root = SimpleNamespace(after_idle=callbacks.append, state=lambda: 'normal')
    app.log_queue = queue.Queue()
    app._alerts = deque()
    app._alert_scheduled = False
    app.live_coins = {('test-device', 'soda'): gui.LiveCoins('翻卡', datetime.now().date())}
    app.append_log = lambda text, **kwargs: logs.append(text)
    app._update_stop_button = app._show_device_earnings = lambda: None
    monkeypatch.setattr(gui.messagebox, 'showwarning', lambda *args, **kwargs: visible_alerts.append(args))
    child = SimpleNamespace(pid=123, stdout=io.StringIO('任务日志\n'), wait=lambda: code)
    job = gui.DeviceJob(child, 'soda', '翻卡', stop_requested=stopped)
    app.jobs = {'test-device': job}

    app._pump(job, 'test-device')
    app._drain_log(10)
    for callback in callbacks:
        callback()

    assert logs[:2] == ['任务日志', f'[退出码 {code}]']
    assert app.jobs == {}
    assert not app.live_coins['test-device', 'soda'].running
    if should_warn:
        [(title, body)] = visible_alerts
        assert '任务异常退出' in title
        assert all(text in body for text in ('汽水音乐', '翻卡', 'test-device', f'退出码 {code}'))
    else:
        assert not visible_alerts


@windows_only
def test_abnormal_exit_report_retains_previous_tasks_identity():
    warned = []
    app = object.__new__(gui.App)
    previous = gui.DeviceJob(SimpleNamespace(pid=123), 'soda', '翻卡')
    current = gui.DeviceJob(SimpleNamespace(pid=456), 'soda', '逛街')
    app.jobs = {'test-device': current}
    app.append_log = lambda *args, **kwargs: None
    app.notify_alert = lambda alert, **kwargs: warned.append((alert, kwargs))

    app._record_job_update(gui.JobOutput('test-device', 123, gui.JobExit(previous, 1)))

    [(alert, context)] = warned
    assert '翻卡' in alert.message
    assert context == {'device': 'test-device', 'app': 'soda'}
    assert app.jobs['test-device'] is current
