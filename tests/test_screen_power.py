import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from droidfleet import screen_power as power
from droidfleet.apps import douyin, kuaishou, soda_music as soda, toutiao
from droidfleet.device import AdbError


@pytest.fixture
def clock(monkeypatch):
    waits = []
    monkeypatch.setattr(power, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    return waits


@pytest.mark.parametrize("output, expected", [
    ("mWakefulness=Awake", True),
    (b"mWakefulness=Dozing", False),
    ("mWakefulness=Asleep", False),
    ("Display Power: state=OFF", False),
    ("Display Power: state=ON", True),
    ("mScreenState=DOZE_SUSPEND", False),
    ("mScreenState=DOZE", False),
    ("mScreenState=ON", True),
])
def test_android_display_states(output, expected):
    assert power.is_awake(lambda _: output) is expected


def test_awake_phone_never_receives_a_power_key():
    data = {power.POWER: "unknown", power.DISPLAY: "mScreenState=ON",
            power.POLICY: "showing=false\nshowingAndNotOccluded=true"}
    power.prepare_task(data.__getitem__, pytest.fail)


def test_unknown_power_does_not_toggle_or_start():
    calls = []
    with pytest.raises(AdbError, match="未识别"):
        power.prepare_task(lambda cmd: calls.append(cmd) or "", pytest.fail)
    assert calls == [power.POWER, power.DISPLAY]


def test_wake_waits_for_display_and_manual_unlock(clock):
    shell = Mock(side_effect=["mWakefulness=Dozing", "", "mWakefulness=Asleep", "mWakefulness=Awake",
                              "  showing=true", "  showing=false", "mWakefulness=Awake"])
    messages = []
    power.prepare_task(shell, messages.append)
    assert [call.args[0] for call in shell.call_args_list] == [
        power.POWER, power.WAKE, power.POWER, power.POWER, power.POLICY, power.POLICY, power.POWER]
    assert "手动解锁" in messages[-2]


def test_lock_timeout_never_sends_gestures(clock):
    data = {power.POWER: "mWakefulness=Awake", power.POLICY: "mIsShowing=true"}
    with pytest.raises(AdbError, match="未解锁"):
        power.prepare_task(data.__getitem__, lambda _: None)
    assert sum(clock) == 30


@pytest.mark.parametrize("awake", [False, True])
def test_failed_screen_transition_never_toggles_or_repeats_key(clock, awake):
    calls = []
    unchanged = "mWakefulness=Asleep" if awake else "mWakefulness=Awake"
    with pytest.raises(AdbError, match="未确认"):
        power.set_awake(lambda cmd: calls.append(cmd) or unchanged, awake)
    assert [cmd for cmd in calls if cmd != power.POWER] == [power.WAKE if awake else power.SLEEP]
    assert 5 <= sum(clock) < 6


@pytest.mark.parametrize("platform", ["soda", "douyin", "kuaishou", "toutiao"])
def test_app_wakes_before_opening_or_reading_app(monkeypatch, clock, platform):
    commands = []
    replies = iter([b"mWakefulness=Asleep", b"", b"mWakefulness=Awake", b"showing=false"])

    def run(*args, **kwargs):
        assert args[0] == "shell"
        commands.append(args[1])
        return next(replies)

    def entered(*args, **kwargs):
        assert commands == [power.POWER, power.WAKE, power.POWER, power.POLICY]
        raise KeyboardInterrupt

    phone = SimpleNamespace(run=run, serial="target", connect=lambda: None, foreground=entered)
    with pytest.raises(KeyboardInterrupt):
        if platform == "soda":
            monkeypatch.setattr(soda, "report", lambda *a, **kw: None)
            session = SimpleNamespace(adb=phone, rules={})
            soda._dispatch(session, SimpleNamespace(cmd="auto", task="listen"))
        elif platform == "douyin":
            monkeypatch.setattr(douyin, "adb", run)
            monkeypatch.setattr(douyin, "reach_task_page", entered)
            monkeypatch.setattr(douyin.task_log, "write", lambda *a, **kw: None)
            monkeypatch.setattr(douyin, "start_task_earning", lambda *a: Mock())
            douyin.run_task("chest")
        elif platform == "kuaishou":
            adb = kuaishou.Adb("target", None)
            monkeypatch.setattr(adb, "_run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="device"))
            monkeypatch.setattr(adb, "sh", lambda cmd, **kw: run("shell", cmd))
            monkeypatch.setattr(kuaishou, "report_progress", lambda *a, **kw: None)
            adb.ensure()
            entered()
        else:
            monkeypatch.setattr(toutiao, "Adb", lambda _: phone)
            monkeypatch.setattr(toutiao, "Toutiao", lambda *a: SimpleNamespace(
                open=entered, task="测试", say=lambda _: None))
            monkeypatch.setattr(toutiao.log, "init_run", lambda *a: Mock())
            monkeypatch.setattr(toutiao.earnings, "start", lambda *a, **kw: Mock())
            toutiao.main(["--task", "chest"])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console")
@pytest.mark.parametrize("awake", [True, False])
def test_console_power_is_scoped_to_selected_device(monkeypatch, clock, awake):
    from scripts import droidfleet_gui as gui

    app = object.__new__(gui.App)
    app.device_var = SimpleNamespace(get=lambda: "selected")
    app.online_devices = ["other", "selected"]
    app._changing_power = set()
    app.append_log = Mock()
    app.set_status = Mock()
    app._post_ui = lambda fn, *args: fn(*args)
    calls = []

    def run(args, serial, timeout):
        calls.append((serial, args))
        return SimpleNamespace(returncode=0, stdout="mWakefulness=Awake" if awake else "mWakefulness=Dozing")

    monkeypatch.setattr(gui, "adb_run", run)
    monkeypatch.setattr(gui.threading, "Thread", lambda target, daemon: SimpleNamespace(start=target))
    app.set_screen_awake(awake)
    assert calls == [("selected", ["shell", power.WAKE if awake else power.SLEEP]),
                     ("selected", ["shell", power.POWER])]
    assert not app._changing_power
    assert app.append_log.call_args.kwargs == {"device": "selected"}
    app.online_devices = ["other"]
    app.set_screen_awake(awake)
    assert len(calls) == 2
