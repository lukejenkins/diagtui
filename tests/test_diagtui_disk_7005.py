"""Disk outlook while logging, and a clean stop at the floor.

An EM7511 "Everything" capture ran 6.27 MB/s (2.46 GB in 374 s, ~22 GB/h).
diaggulp's own disk check is a preflight only, so diagtui watches the disk for
every running capture and stops one cleanly (SIGTERM, so diaggulp disarms the
modem) when free space reaches the floor.
"""
from __future__ import annotations

import json
import subprocess
import sys
from collections import namedtuple

import pytest

from diagmunge import ports

from diagtui import store, ui
from diagtui import logging_ as lg

GiB = 2**30
Usage = namedtuple("Usage", "total used free")
RATE = 6.27e6     # the EM7511 Everything rate


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("DIAGTUI_DISK_FLOOR_GB", raising=False)


def _free(monkeypatch, free):
    monkeypatch.setattr(lg.shutil, "disk_usage", lambda p: Usage(1000 * GiB, 0, free))


@pytest.mark.parametrize("free_gib, level", [
    (100, "ok"),      # ~4.5 h left at 6.27 MB/s
    (20, "warn"),     # (20-5) GiB / 6.27 MB/s = ~43 min
    (8, "bad"),       # ~8.6 min
    (5, "floor"),
    (1, "floor"),
])
def test_outlook_levels_at_the_em7511_rate(monkeypatch, tmp_path, free_gib, level):
    _free(monkeypatch, free_gib * GiB)
    assert lg.disk_outlook(tmp_path / "x.hdlc", RATE).level == level


def test_seconds_left_counts_down_to_the_floor_not_to_zero(monkeypatch, tmp_path):
    _free(monkeypatch, 15 * GiB)
    o = lg.disk_outlook(tmp_path / "x.hdlc", 1 * GiB)   # 1 GiB/s
    assert o.seconds_left == pytest.approx(10.0)


def test_no_rate_yet_is_not_an_alarm(monkeypatch, tmp_path):
    _free(monkeypatch, 6 * GiB)
    o = lg.disk_outlook(tmp_path / "x.hdlc", None)
    assert (o.level, o.seconds_left) == ("ok", None)


def test_floor_is_configurable(monkeypatch, tmp_path):
    _free(monkeypatch, 3 * GiB)
    monkeypatch.setenv("DIAGTUI_DISK_FLOOR_GB", "2")
    assert lg.disk_outlook(tmp_path / "x.hdlc", None).level == "ok"


def test_unreadable_filesystem_gives_none(monkeypatch, tmp_path):
    def boom(p):
        raise OSError("gone")
    monkeypatch.setattr(lg.shutil, "disk_usage", boom)
    assert lg.disk_outlook(tmp_path / "x.hdlc", RATE) is None


def _status(tmp_path, rate):
    return lg.Status(True, "LOGGING", 0, rate, 0.0, "x", str(tmp_path / "x.hdlc"))


def test_disk_row_text_and_colour(monkeypatch, tmp_path):
    _free(monkeypatch, 20 * GiB)
    [row] = ui.disk_rows(_status(tmp_path, RATE))
    assert row.label == "Disk" and "20.0 GB free · full in ~43 min" in row.value
    assert row.style == ui.WARN
    _free(monkeypatch, 8 * GiB)
    assert ui.disk_rows(_status(tmp_path, RATE))[0].style == ui.BAD
    _free(monkeypatch, 100 * GiB)
    assert ui.disk_rows(_status(tmp_path, RATE))[0].style == ui.NORMAL


def _logging_modem(tmp_path):
    m = ports.Modem(key="usb:1", bus="USB", vendor="Sierra Wireless", product="",
                     vid_pid="1199:9091", serial="s1", model="EM7511", firmware="FW1",
                     imei="990000000000001")
    m.ports = [ports.Port("tty", "/dev/ttyDIAG", "00", "ff/ff/ff", "x", "DIAG", "probe")]
    s = store.new_session(m)
    cap = s.folder / "diag-x-everything.hdlc"
    cap.write_bytes(b"")
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "diaggulp"])
    lg._state_path(s).write_text(json.dumps(
        {"pid": p.pid, "preset": "everything", "label": "Everything", "file": str(cap)}))
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=False)
    md.rescan()
    return md, m, p


def test_guard_stops_a_capture_at_the_floor(monkeypatch, tmp_path):
    md, m, p = _logging_modem(tmp_path)
    try:
        _free(monkeypatch, 4 * GiB)
        assert md.disk_guard(now=100.0) == [m.key]
        assert p.wait(timeout=5) is not None          # SIGTERM reached the capture
        assert "Stopped for low disk" in md.jobs[m.key].done
        assert "Disk nearly full" in "\n".join(store.find_session(m).activity_lines())
    finally:
        p.kill()
        p.wait()


def test_guard_leaves_a_capture_with_room_alone(monkeypatch, tmp_path):
    md, m, p = _logging_modem(tmp_path)
    try:
        _free(monkeypatch, 50 * GiB)
        assert md.disk_guard(now=100.0) == []
        assert p.poll() is None
    finally:
        p.kill()
        p.wait()


def test_guard_is_throttled(monkeypatch, tmp_path):
    md, m, p = _logging_modem(tmp_path)
    try:
        _free(monkeypatch, 50 * GiB)
        md.disk_guard(now=100.0)
        _free(monkeypatch, 1 * GiB)
        assert md.disk_guard(now=101.0) == []          # within 2 s: not re-checked
        assert md.disk_guard(now=102.5) == [m.key]
    finally:
        p.kill()
        p.wait()


def test_the_app_loop_runs_the_guard(monkeypatch):
    # The guard only protects anything if the main loop calls it, every pass,
    # whatever is on screen. Curses is stubbed; the loop quits after 3 keys.
    import curses
    from diagtui import app
    calls = []

    class FakeModel:
        quit = False
        def rescan(self): pass
        def disk_guard(self): calls.append(1)
        def key(self, k): pass

    class Scr:
        n = 0
        def timeout(self, ms): pass
        def bkgd(self, *a): pass
        def erase(self): pass
        def refresh(self): pass
        def get_wch(self):
            Scr.n += 1
            if Scr.n >= 3:
                model.quit = True
            raise curses.error

    model = FakeModel()
    monkeypatch.setattr(app.ui, "Model", lambda: model)
    monkeypatch.setattr(app.ui, "draw", lambda md, cv: None)
    monkeypatch.setattr(app, "CursesCanvas", lambda scr: None)
    monkeypatch.setattr(app, "_colours", lambda: None)
    monkeypatch.setattr(app.curses, "curs_set", lambda n: None)
    monkeypatch.setattr(app.curses, "mousemask", lambda n: None)
    monkeypatch.setattr(app.curses, "color_pair", lambda n: 0)
    monkeypatch.setattr(app.signal, "signal", lambda *a: None)
    app.run(Scr(), False)
    assert len(calls) == 3


def test_the_logging_page_shows_the_disk_row(monkeypatch, tmp_path):
    md, m, p = _logging_modem(tmp_path)
    try:
        _free(monkeypatch, 50 * GiB)
        rows = ui.rows_logging(md, m)
        assert [r.value for r in rows if r.label == "Disk"] == ["50.0 GB free"]
    finally:
        p.kill()
        p.wait()
