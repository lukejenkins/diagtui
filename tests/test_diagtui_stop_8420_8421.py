"""A user Stop is not "ended by itself"; the headline is no stronger than
the teardown report; diagtui owns the disk floor."""
from __future__ import annotations

import json
import shutil
from collections import namedtuple

import pytest

from diagtui import logging_ as lg
from diagmunge.ports import Modem, Port
from diagtui.store import Session

_DEAD_PID = 2 ** 22 + 4242


def _capture(tmp_path, **extra):
    (tmp_path / "cap.hdlc").write_bytes(b"x")
    rec = {"pid": _DEAD_PID, "file": str(tmp_path / "cap.hdlc"),
           "log": str(tmp_path / "cap.log"), **extra}
    (tmp_path / "capture.json").write_text(json.dumps(rec))
    return Session(tmp_path)


def test_a_stop_in_flight_is_not_a_capture_that_ended_by_itself(tmp_path):
    st, _ = lg.status(_capture(tmp_path, stopping_at="2026-12-01T00:00:00+00:00"))
    assert not st.running and st.ended_alone == ""


def test_a_capture_that_died_with_no_stop_still_says_so(tmp_path):
    st, _ = lg.status(_capture(tmp_path))
    assert st.ended_alone                # the control: no stop recorded


def _rep(log="verified", events="verified", f3="verified"):
    return {"logs": {"log": {"verdict": log}, "events": {"verdict": events}},
            "f3": {"verdict": f3}}


@pytest.mark.parametrize("res, want", [
    ({"killed": True}, "Logging stopped, but the modem may still be logging (forced stop)"),
    ({"report": _rep()}, "Logging stopped; the modem's logging is off"),
    ({"report": _rep(f3="nothing-to-restore")}, "Logging stopped; the modem's logging is off"),
    ({"report": _rep(log="unverified", events="unverified")},
     "Logging stopped; the modem's logging was turned off (not verifiable: the modem was idle)"),
    ({"report": _rep(events="still-flowing")},
     "Logging stopped, but the modem may still be logging (events not turned off)"),
    ({"report": _rep(f3="not-verified")},
     "Logging stopped, but the modem may still be logging (f3 not turned off)"),
    ({"report": {"logs": {"error": "boom"}, "f3": {"verdict": "verified"}}},
     "Logging stopped, but the modem may still be logging (log not turned off)"),
    ({"report": None},
     "Logging stopped; no teardown report, so the modem's logging is not confirmed off"),
])
def test_stop_headline_follows_the_report(res, want):
    assert lg.stop_headline(res) == want


def test_low_disk_stop_uses_the_same_rule():
    assert lg.stop_headline({"report": _rep(log="unverified")}, "Stopped for low disk") \
        .startswith("Stopped for low disk; the modem's logging was turned off (not verifiable")


def _modem():
    return Modem(key="usb:1-1", bus="USB", vendor="Test", product="fake",
                 ports=[Port("tty", "/dev/null", "02", role="DIAG")])


_U = namedtuple("_U", "total used free")


def test_start_turns_diaggulps_percentage_floor_off(tmp_path, monkeypatch):
    got = {}

    def fake_start(port, out, **kw):
        got.update(kw)
        return type("C", (), {"record": {"label": "x"}})()
    monkeypatch.setattr(lg.diaggulp, "start_capture", fake_start)
    # a 460 GB volume with 20 GB free: 4.3 %, yet four times the 5 GB floor
    monkeypatch.setattr(shutil, "disk_usage", lambda p: _U(460 * 2**30, 440 * 2**30, 20 * 2**30))
    lg.start(_modem(), Session(tmp_path), "debug")
    args = got["args"]
    assert args[args.index("--min-free-pct") + 1] == "0"


def test_start_refuses_below_diagtuis_own_floor(tmp_path, monkeypatch):
    monkeypatch.setattr(lg.diaggulp, "start_capture",
                        lambda *a, **k: pytest.fail("started below the floor"))
    monkeypatch.setattr(shutil, "disk_usage", lambda p: _U(460 * 2**30, 456 * 2**30, 4 * 2**30))
    with pytest.raises(lg.LoggingError, match="below the 5.0 GB floor"):
        lg.start(_modem(), Session(tmp_path), "debug")
