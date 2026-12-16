import queue
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

if sys.platform != "win32":
    pytest.skip("Windows desktop console", allow_module_level=True)

from scripts import droidfleet_gui as gui


def test_switch_logs_bounded_callbacks_and_history(monkeypatch):
    app = object.__new__(gui.App)
    root = gui.tk.Tk()
    root.withdraw()
    try:
        monkeypatch.setattr(gui, "LOG_LINE_LIMIT", 50)
        app.root = root
        app.log_scroll = gui.ttk.Scrollbar(root)
        app.log_frame = gui.ttk.Frame(root)
        app.log_device_var = gui.tk.StringVar(root)
        app._heading_font = app._log_font = "TkDefaultFont"
        app.log_views = {}
        app.log = app._log_view("a")
        app._refresh_log_choices = app._update_stop_button = lambda: None
        app.log_queue = queue.Queue()
        app._show_log_device("b")
        commands = len(root.tk.call("info", "commands"))
        for n in range(100):
            app._show_log_device("ab"[n % 2])
            app.log_queue.put(gui.JobOutput("a", 1, str(n)))
        app.log_queue.put(gui.JobOutput("b", 2, "other"))
        app.log_queue.put(gui.JobOutput("a", 1, gui.LogHeading("任务")))
        app._drain_log(102)
        assert len(root.tk.call("info", "commands")) == commands
        lines = app.log_views["a"].get("1.0", "end-1c").splitlines()
        assert len(lines) == 50 and lines[0] == "51" and lines[-1] == "━━  任务  ━━"
        assert app.log_views["a"].tag_ranges("task")
        assert app.log_views["b"].get("1.0", "end-1c") == "other\n"
        app.clear_log()
        assert app.log_views["a"].get("1.0", "end-1c").splitlines() == lines
    finally:
        root.destroy()


def test_full_log_queue_does_not_block_ui_failure_callback():
    app = object.__new__(gui.App)
    app.log_queue = queue.Queue(maxsize=1)
    app.log_queue.put("busy")
    app.root = SimpleNamespace(after_idle=Mock())
    callback = Mock()
    app._post_ui(callback, "retry")
    app.root.after_idle.assert_called_once_with(callback, "retry")


def test_fresh_polling_frames_do_not_prevent_stream_recovery(monkeypatch):
    app = object.__new__(gui.App)
    app.serial, app.online_devices, app._mirror_gen = "usb", ["usb"], 7
    app._embed_fails, app._last_reconnect = 0, 0
    app.set_status = app.append_log = Mock()
    app.reconnect = Mock()
    clock = [1000]
    monkeypatch.setattr(gui, "SCRCPY", "scrcpy")
    monkeypatch.setattr(gui, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    app.mirror = gui.ScrcpyMirror(app, 0, "usb", pytest.fail)
    poll = object.__new__(gui.PollMirror)
    app._start_poll = lambda *_: setattr(app, "mirror", poll)
    app._on_embed_fail("usb", 6, "stale")
    assert app._embed_fails == 0
    for interval in (5, 15, 45, 120, 300, 300):
        app._on_embed_fail("usb", 7, "scrcpy 已退出（code 1）")
        clock[0] += interval - 1
        poll.last_frame = clock[0]
        app._guard_once()
        app.reconnect.assert_not_called()
        clock[0] += 1
        app._guard_once()
        app.reconnect.assert_called_once_with(retry=True)
        app.reconnect.reset_mock()
        app.mirror = gui.ScrcpyMirror(app, 0, "usb", pytest.fail)
    app.mirror.attached_at = clock[0] - 120
    app._on_embed_fail("usb", 7, "disconnect")
    assert app._retry_embed_at == clock[0] + 5
    app.online_devices = []
    clock[0] += 10
    app._guard_once()
    app.reconnect.assert_not_called()


def test_embedded_child_ends_when_job_closes():
    mirror = gui.ScrcpyMirror(None, 0, "usb", pytest.fail)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                          creationflags=gui.CREATE_NO_WINDOW) as proc:
        try:
            mirror.proc = proc
            mirror._job_handle = gui._bind_mirror_lifetime(proc)
            assert mirror._job_handle and proc.poll() is None
            mirror.stop()
            mirror.stop()
            assert proc.wait(timeout=3) is not None
            assert mirror._job_handle is None
        finally:
            if proc.poll() is None:
                proc.terminate()
