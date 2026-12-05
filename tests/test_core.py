import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from droidfleet import alerts, earnings, exits, human, log, log_storage, ollama, progress, rules, tasklist, window_layout

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('arguments, expected', [
    (['scripts/soda.py', 'tasks'], 'check-in'),
    (['scripts/douyin_rewards.py', '--help'], '连续看视频'),
    (['scripts/kuaishou_rewards.py', '--help'], '搜索看广告'),
    (['-m', 'droidfleet.rules', 'validate'], '规则校验通过'),
])
def test_cli_entry_points_without_a_device(arguments, expected, tmp_path):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8',
           'DROIDFLEET_LOG_FILE': str(tmp_path / 'command.jsonl'),
           'DROIDFLEET_RULES_DIR': str(ROOT / 'rules')}
    result = subprocess.run([sys.executable, *arguments], cwd=ROOT, env=env, capture_output=True,
                            text=True, encoding='utf-8', timeout=20)
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows launchers')
@pytest.mark.parametrize('script', ['soda', 'douyin', 'kuaishou'])
def test_batch_cli_launchers_honor_configured_interpreter(script, tmp_path):
    env = {**os.environ, 'DROIDFLEET_PYTHON': str(tmp_path / 'missing.exe'),
           'DROIDFLEET_LOG_FILE': str(tmp_path / 'command.jsonl')}
    args = ['cmd.exe', '/d', '/c', f'scripts\\{script}.cmd', '--help']
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, timeout=15)
    assert result.returncode != 0
    env['DROIDFLEET_PYTHON'] = sys.executable
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr.decode('utf-8', 'replace')


def test_douyin_import_does_not_need_optional_time_zone_data():
    result = subprocess.run([sys.executable, '-S', '-c', 'from droidfleet.apps import douyin; douyin._timestamp()'],
                            cwd=ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode(errors='replace')


@pytest.mark.parametrize('app', [None, 'soda_music', 'douyin', 'kuaishou'])
def test_repository_rules_are_valid(app):
    assert rules.load_rules(app, ROOT / 'rules', reload=True).validate() == []


def test_rule_validation_rejects_overrides_without_repeating_schema(tmp_path, monkeypatch):
    monkeypatch.setenv('DROIDFLEET_RULES_DIR', str(tmp_path))
    base = {'priority': 1, 'values': {'interval': 3}, 'schema': {'interval': {'type': 'integer', 'min': 1}}}
    (tmp_path / 'base.json').write_text(json.dumps(base), encoding='utf-8')
    args = SimpleNamespace(file='override.json', key='interval', value='false')
    with pytest.raises(rules.RuleError, match='需要整数'):
        rules._cmd_set(args)
    assert not (tmp_path / args.file).exists()
    args.value = '10'
    assert rules._cmd_set(args) == 0
    assert rules.load_rules().get('interval') == 10


def test_earnings_parallel_writers_and_idempotent_settlement(monkeypatch, tmp_path):
    database = tmp_path / 'new-folder' / '测试 #1.sqlite3'
    monkeypatch.setenv('DROIDFLEET_EARNINGS_DB', str(database))
    monkeypatch.setattr(progress, 'emit', lambda *args, **kwargs: None)
    monkeypatch.setattr(progress, 'coin_event', lambda *args, **kwargs: None)

    def write(index):
        run = earnings.start('soda', '签到', 100, task_key='check-in', serial=f'test-{index % 2}')
        assert run.finish(100 + index, 'complete') == index
        assert run.finish(1000, 'duplicate') == index

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(24)))
    records = earnings.daily_earnings(database, date.today())
    assert sorted(item.delta for item in records) == list(range(24))
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('SELECT COUNT(DISTINCT device_serial), COUNT(DISTINCT status) FROM task_earnings').fetchone() == (2, 1)


def test_earnings_local_day_boundaries_and_missing_balances(tmp_path, monkeypatch):
    database = tmp_path / 'earnings.sqlite3'
    monkeypatch.setenv('DROIDFLEET_EARNINGS_DB', str(database))
    monkeypatch.setattr(progress, 'emit', lambda *args, **kwargs: None)
    day = date(2026, 12, 2)
    start = datetime.combine(day, time.min).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min).astimezone(timezone.utc)
    for timestamp, after in ((start - timedelta(seconds=1), 10), (start, 15),
                             (end - timedelta(seconds=1), None), (end, 30)):
        monkeypatch.setattr(earnings, '_iso_now', timestamp.isoformat)
        earnings.start('soda', '听歌', 10).finish(after, 'complete')
    earnings.start('soda', '还在运行', 10)
    records = earnings.daily_earnings(database, day)
    assert [item.delta for item in records] == [None, 5]
    assert all(item.finished_at.date() == day for item in records)


def test_log_retention_preserves_recent_files_and_database(tmp_path, monkeypatch):
    now = 1_800_000_000
    cutoff = now - 7 * 24 * 60 * 60
    monkeypatch.setattr(log_storage, 'time', SimpleNamespace(time=lambda: now))
    log_dir = tmp_path / 'logs'
    (log_dir / 'old-screens').mkdir(parents=True)
    files = {'older.jsonl': cutoff - 1, 'exact.log': cutoff, 'newer.log': cutoff + 1,
             'earnings.sqlite3': cutoff - 100, 'protected.log': cutoff - 100,
             'old-screens/frame.png': cutoff - 100, 'external.png': cutoff - 100}
    for name, timestamp in files.items():
        path = log_dir / name
        path.write_bytes(b'abc')
        os.utime(path, (timestamp, timestamp))
    assert log_storage.inspect_logs(log_dir).size == 21
    result = log_storage.inspect_logs(log_dir, prune=True, protected=((log_dir / 'protected.log').resolve(),))
    assert result == log_storage.LogStorage(size=15, removed=2, reclaimed=6, errors=0)
    assert not (log_dir / 'old-screens').exists()
    assert {path.name for path in log_dir.iterdir()} == set(files) - {'older.jsonl', 'old-screens/frame.png'}


def test_log_retention_missing_directory_and_disk_root(tmp_path):
    assert log_storage.inspect_logs(tmp_path / 'missing', prune=True).removed == 0
    with pytest.raises(ValueError, match='磁盘根目录'):
        log_storage.inspect_logs(Path(tmp_path.anchor), prune=True)


def test_log_retention_does_not_follow_links(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    old = outside / 'old.jsonl'
    old.write_text('keep me', encoding='utf-8')
    os.utime(old, (1, 1))
    try:
        (log_dir / 'linked-folder').symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f'symlinks unavailable for this user ({error.winerror if sys.platform == "win32" else error.errno})')
    assert log_storage.inspect_logs(log_dir, prune=True) == log_storage.LogStorage(0, 0, 0, 0)
    assert old.read_text(encoding='utf-8') == 'keep me'


def test_structured_run_logs_and_opt_in_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv('DROIDFLEET_LOG_FILE', str(tmp_path / 'run.jsonl'))
    monkeypatch.setattr(log, '_config', lambda: {'save_screens': True, 'ocr_lines': True})
    run = log.RunLog('example', ['tasks'])
    image = run.save_screen(b'frame', 'synthetic')
    run.event('test', value=10)
    run.close(status='ok')
    assert Path(image).read_bytes() == b'frame'
    contents = [json.loads(line) for line in run.path.read_text(encoding='utf-8').splitlines()]
    assert [record['event'] for record in contents] == ['run.start', 'test', 'run.end']
    assert contents[1]['data']['value'] == 10


def test_corrupted_logging_threshold_does_not_block_startup(tmp_path, monkeypatch):
    monkeypatch.setenv('DROIDFLEET_LOG_FILE', str(tmp_path / 'run.jsonl'))
    monkeypatch.setattr(log, '_config', lambda: {'adb_slow_ms': 'invalid'})
    run = log.RunLog('example')
    try:
        assert run.adb_slow_ms == 1500
        assert run.enabled
    finally:
        run.close()


def test_rewind_does_not_accept_missing_or_moving_top_evidence():
    first = SimpleNamespace(marker=True, position={'同一个提示': .36})
    second = SimpleNamespace(marker=False, position={'同一个提示': .36})
    assert tasklist.rewind(first, read=lambda: second, scroll_up=lambda page: None,
                           is_list=lambda page: True, at_top=lambda page: page.marker,
                           position=lambda page: page.position, max_swipes=1) is None
    second.marker = True
    second.position['同一个提示'] = .55
    assert tasklist.rewind(first, read=lambda: second, scroll_up=lambda page: None,
                           is_list=lambda page: True, at_top=lambda page: page.marker,
                           position=lambda page: page.position, max_swipes=1) is None


def test_ai_exit_candidate_still_needs_safe_controls():
    assert exits.is_exit_text('返回')
    assert not exits.is_exit_text('返回填写银行\u200b卡')
    decision = ollama.ExitDecision('tap', '返回', 120, 120, 'visible')
    assert exits.match_decision([SimpleNamespace(text='去支付', x=.12, y=.12)], decision) is None


def test_alert_and_countdown_protocols(monkeypatch, capsys):
    monkeypatch.setenv(alerts.GUI_EVENTS, '1')
    monkeypatch.setattr(log, 'message', lambda *args, **kwargs: None)
    alerts.emit(' 连接异常 ', ' 设备离线 ')
    text = capsys.readouterr().out
    assert text.startswith(alerts.PREFIX)
    assert alerts.read(text.removeprefix(alerts.PREFIX)) == alerts.Alert('连接异常', '设备离线')
    for invalid in ('null', '[]', '{"title": 1}', 'bad-json'):
        assert alerts.read(invalid) is None
    assert progress.pixel_position(17, 31) == '横向 17 像素，纵向 31 像素'
    assert '剩余 25s' in progress.format_line('测试应用', '测试任务', '广告倒计时', remaining=25)


def test_layout_scales_and_clamps_off_screen_saved_bounds():
    display = window_layout.Display(window_layout.Bounds(-1280, 30, 1280, 720), 144)
    saved = window_layout.Placement(window_layout.Bounds(2000, -500, 1024, 1024), dpi=96)
    bounds = window_layout.initial_bounds(display, (16, 38), saved)
    assert bounds == display.work
    assert window_layout.Placement.read(saved.settings()) == saved
    assert window_layout.Placement.read({**saved.settings(), 'width': False}) is None


def test_console_restores_user_resized_window_and_fits_the_display():
    display = window_layout.Display(window_layout.Bounds(0, 0, 1440, 852))
    old = window_layout.Placement(window_layout.Bounds(20, 0, 745, 665), 96, maximized=True)
    assert window_layout.initial_bounds(display, (16, 39), old) == old.bounds


def test_projection_layout_preserves_different_phone_sizes_and_rotation():
    samsung = (1080, 2400)
    nokia = (1080, 2280)
    assert window_layout.projection_size(samsung, (500, 800)) == (360, 800)
    assert window_layout.projection_size((2400, 1080), (500, 800)) == (500, 225)
    portrait = window_layout.projection_layout((samsung, nokia), (900, 600), gap=6, caption=25)
    assert portrait == [window_layout.Bounds(0, 0, 258, 600), window_layout.Bounds(264, 0, 272, 600)]
    landscape = window_layout.projection_layout(((2400, 1080), nokia), (900, 600), gap=6, caption=25)
    assert landscape[0].width > landscape[1].width * 4
    assert landscape[1].x + landscape[1].width <= 900
    for cell, (w, h) in zip(landscape, ((2400, 1080), nokia)):
        assert abs(cell.width - (cell.height - 25) * w / h) < 1
    next_row = window_layout.projection_layout((samsung, nokia, nokia), (430, 500), gap=5, caption=25)
    assert next_row[2].y == next_row[0].height + 5
    assert next_row[2].y + next_row[2].height <= 500


def test_control_confirmation_respects_outer_task_deadline(monkeypatch):
    clock = {'now': 0}

    def advance(seconds):
        clock['now'] += seconds

    def slow_capture():
        advance(5)
        return 'same button'

    monkeypatch.setattr(human, 'time', SimpleNamespace(monotonic=lambda: clock['now'], sleep=advance))
    profile = SimpleNamespace(stable_delay=lambda: .5, rules=SimpleNamespace(num=lambda key: 2))
    assert human.confirm_stable(profile, 'same button', slow_capture, lambda value: value, deadline=2) is None


def test_rules_cli_rejects_paths_outside_configured_directory(tmp_path):
    root = tmp_path / 'rules'
    root.mkdir()
    with pytest.raises(rules.RuleError, match='必须位于'):
        rules._file_for('../outside.json', root)


def test_ollama_ocr_maps_crop_to_full_screen(monkeypatch, tmp_path):
    from PIL import Image

    from droidfleet import ocr

    path = tmp_path / 'synthetic.png'
    Image.new('RGB', (100, 200)).save(path)
    payload = {'lines': [{'text': '领 取', 'box': [250, 250, 750, 750]},
                         {'text': 'invalid', 'box': [-1, 0, 500, 500]}]}
    monkeypatch.setattr(ocr, 'image_chat', lambda *a, **kw: b'{}')
    monkeypatch.setattr(ocr, 'read_structured', lambda _: payload)
    data = json.loads(ocr._model_output(['crop', str(path), '40', '50', '40', '80'], ('test', ''), 15))
    assert ocr.image_size(data) == (100, 200)
    assert len(data['lines']) == 1
    text, bounds = ocr.text_boxes(data)[0]
    assert text == '领取' and bounds == pytest.approx((.5, .35, .2, .2))
