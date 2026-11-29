"""A capture that exits is reaped: no ``[diaggulp] <defunct>`` under the app.

``logging_.start`` launched diaggulp with ``Popen(..., start_new_session=True)`` and
never waited on it, so after a stop the exited process stayed a zombie whose
parent was the running ``python -m diagtui`` (``ps`` showed ``Zs
[diaggulp] <defunct>``). diaggulp's ``start_capture()`` now reaps it in the
background; this checks it through the app's own start path.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from diagtui import logging_ as lg
from diagmunge.ports import Modem, Port
from diagtui.store import Session


def _modem() -> Modem:
    return Modem(key="usb:1-1", bus="USB", vendor="Test", product="fake",
                 ports=[Port("tty", "/dev/null", "02", role="DIAG")])


def _proc_state(pid: int) -> str | None:
    """The process state letter from /proc/<pid>/stat ('Z' = zombie), or None once
    the pid is gone (reaped)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rsplit(")", 1)[1].split()[0]


def test_a_capture_that_exits_is_reaped_not_left_a_zombie(tmp_path, monkeypatch):
    # The fake child is still running when start() returns (so the Popen object is
    # dropped with the child alive, exactly as with a real multi-minute capture) and
    # exits shortly after. Nobody else in this process waits on children.
    monkeypatch.setattr(lg, "diaggulp_cmd",
                        lambda: [sys.executable, "-c", "import time; time.sleep(0.3)"])
    rec = lg.start(_modem(), Session(tmp_path), "debug")
    pid = rec["pid"]
    end = time.monotonic() + 5.0
    while time.monotonic() < end and _proc_state(pid) is not None:
        time.sleep(0.05)
    assert _proc_state(pid) is None, \
        f"pid {pid} is still in /proc in state {_proc_state(pid)!r}: never reaped (zombie)"


# The liveness tests (a capture this app did not start, right after Popen, a
# zombie) moved to diaggulp with the code: tools/tests/test_diaggulp_capture_handle_8203.py.


def test_stop_shows_each_disarm_verdict_from_diaggulps_report():
    # Capture.stop() returns diaggulp's --report-json; the screen shows one line
    # per disarm, so "not verified" is visible without reading the log.
    rep = {"logs": {"log": {"verdict": "verified"}, "events": {"verdict": "unverified"}},
           "qsh": {"trace": "verified", "metrics": "not-armed"},
           "f3": {"verdict": "not-verified"}}
    assert lg.report_lines(rep) == [
        "Log mask: verified", "Event reporting: unverified",
        "QSH trace: verified", "QSH metrics: not-armed", "F3 level: not-verified"]
    assert lg.report_lines(None) == []
