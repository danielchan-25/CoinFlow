import io
import queue
import struct
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from droidfleet import paste

if sys.platform == "win32":
    from scripts import droidfleet_gui as gui

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows console")


def test_paste_uses_utf8_byte_length_and_android_paste():
    value = "中文👍 & %s ' \"\r\nnext"
    data = value.replace("\r\n", "\n").encode("utf-8")
    assert paste._message(value) == struct.pack(">BQBI", 9, 1, 1, len(data)) + data


@pytest.mark.parametrize("value", ["", "a\0b", "字" * 90000])
def test_invalid_clipboard_rejected_before_starting_adb(value):
    with pytest.raises(paste.PasteError):
        paste._message(value)


@pytest.mark.parametrize("scenario", ["ok", "switched", "lost_ack", "startup_failure"])
def test_one_shot_paste_is_device_scoped_and_cleans_up(tmp_path, monkeypatch, scenario):
    (tmp_path / "scrcpy-server").touch()
    calls = []
    value = "只允许出现在数据包里 & echo 123"

    def run(args, **kwargs):
        calls.append(args)
        if args[-1] == "--version":
            return SimpleNamespace(stdout=b"scrcpy 5.0.1 <test>")
        return SimpleNamespace(stdout=b"1234\n")

    def launch(args, **kwargs):
        calls.append(args)
        if scenario == "startup_failure":
            raise OSError("offline")
        return MagicMock()

    sock = MagicMock()
    sock.__enter__.return_value = sock
    ack = b"" if scenario == "lost_ack" else struct.pack(">BQ", 1, 1)
    sock.makefile.return_value = io.BytesIO(ack)
    monkeypatch.setattr(paste.subprocess, "run", run)
    monkeypatch.setattr(paste.subprocess, "Popen", launch)
    monkeypatch.setattr(paste, "_connect", lambda port, proc: sock)
    active = iter([True, scenario != "switched"])

    def send():
        paste.paste_text("second", value, adb="adb", scrcpy=str(tmp_path / "scrcpy"),
                         env={}, active=lambda: next(active))

    if scenario == "ok":
        send()
    else:
        with pytest.raises(OSError if scenario == "startup_failure" else paste.PasteError):
            send()
    if scenario in ("lost_ack", "ok"):
        sock.sendall.assert_called_once_with(paste._message(value))
    else:
        sock.sendall.assert_not_called()
    assert all(tuple(args[:3]) == ("adb", "-s", "second") for args in calls[1:])
    assert all(value not in " ".join(args) for args in calls)
    assert calls[-2][3:] == ("forward", "--remove", "tcp:1234")
    assert calls[-1][3:] == ("shell", "rm", "-f", calls[1][-1])


@windows_only
def test_shortcut_targets_focused_tile_and_leaves_local_inputs_alone(monkeypatch):
    app = object.__new__(gui.App)
    app.root = SimpleNamespace(clipboard_get=lambda: "临时内容")
    app.stage, app.canvas, app.paste_button = object(), object(), object()
    app.mirror = SimpleNamespace(serial="main", active=lambda: True)
    other = SimpleNamespace(serial="second", canvas=object(), active=lambda: True)
    app.extras = {"second": (None, other, None)}
    app.online_devices = ["main", "second"]
    app._pasting = set()
    app.log_queue = queue.Queue()
    statuses = []
    app.set_status = statuses.append
    sent = []
    monkeypatch.setattr(gui, "ADB", "adb")
    monkeypatch.setattr(gui, "SCRCPY", "scrcpy")
    monkeypatch.setattr(gui.threading, "Thread", lambda target, daemon: SimpleNamespace(start=target))
    monkeypatch.setattr(paste, "paste_text", lambda serial, text, **kw: sent.append((serial, text)))
    assert app._paste_shortcut(SimpleNamespace(widget=object())) is None
    assert app._paste_shortcut(SimpleNamespace(widget=app.root)) is None
    assert not sent
    assert app._paste_shortcut(SimpleNamespace(widget=other.canvas)) == "break"
    app._paste_shortcut(SimpleNamespace(widget=other.canvas))
    app.paste_phone()
    assert sent == [("second", "临时内容"), ("main", "临时内容")]
    app._drain_log(2)
    assert not app._pasting
    app.online_devices = []
    app.paste_phone()
    assert len(sent) == 2
    assert all("临时内容" not in status for status in statuses)


@windows_only
def test_embedded_scrcpy_binds_both_control_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "SCRCPY", "scrcpy")
    monkeypatch.setattr(gui, "log_directory", lambda: tmp_path)
    monkeypatch.setattr(gui.threading, "Thread", MagicMock())
    launch = MagicMock()
    monkeypatch.setattr(gui.subprocess, "Popen", launch)
    mirror = gui.ScrcpyMirror(None, 0, "first", pytest.fail)
    try:
        mirror.start()
        assert "--shortcut-mod=lctrl,rctrl,lalt,lsuper" in launch.call_args.args[0]
    finally:
        mirror.stop()
