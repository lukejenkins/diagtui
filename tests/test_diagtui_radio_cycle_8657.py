"""Turn the radio off and on from the Logging page of a one-code capture.

The action is the first one in diagtui that changes modem state over AT, so
these tests are mostly about what it must not do: appear for a modem it was not
tested on, send anything before a Y, touch the capture, or leave the radio off
without saying so.

The AT port is a test double with a radio in it. Every identifier is made up.
"""
from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

import pytest

from diagmunge import at, ports

from diagtui import app, logging_ as lg, store, ui

ROW = "▸ Turn the radio off and on now"
ASKING = "▸ Radio off and on?  Y / N"                # the same row while the question is up
CYCLE = ["AT+CFUN?", "AT+CFUN=4", "AT+CFUN=1", "AT+CFUN?"]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


class RadioPort:
    """An AT port with a radio behind it: ``AT+CFUN?`` reads it, ``AT+CFUN=n`` sets it.

    ``stays_off``: ``AT+CFUN=1`` answers ERROR and changes nothing.
    """

    def __init__(self, cfun: str = "1", stays_off: bool = False):
        self.cfun, self.stays_off = cfun, stays_off
        self.sent: list[str] = []
        self.out, self.closed = b"", 0

    def reset_input_buffer(self):
        self.out = b""

    def write(self, b: bytes):
        cmd = b.decode().strip()
        self.sent.append(cmd)
        if cmd == "AT+CFUN?":
            reply = f"+CFUN: {self.cfun}\r\nOK"
        elif cmd == "AT+CFUN=1" and self.stays_off:
            reply = "ERROR"
        elif cmd.startswith("AT+CFUN="):
            self.cfun, reply = cmd[len("AT+CFUN="):], "OK"
        else:
            reply = "ERROR"
        self.out = f"{cmd}\r\n{reply}\r\n".encode()

    def read(self, n: int) -> bytes:
        chunk, self.out = self.out[:n], self.out[n:]
        return chunk


def _modem(model="FX2000-3", vendor="Novatel Wireless", product="FX2000", vid_pid="05c6:90b6",
           roles=("AT", "DIAG")):
    m = ports.Modem(key="usb:1", bus="USB", vendor=vendor, product=product, vid_pid=vid_pid,
                    serial="a1b2c3", model=model, firmware="FW1", imei="990000000000001")
    m.ports = [ports.Port("tty", f"/dev/tty{r}", "00", "ff/ff/ff", "x", r, "probe")
               for r in roles]
    return m


def _rig(monkeypatch, m=None, port=None, one_code="0xB0C0", running=True, threads=False):
    """A model with one modem and a capture, and the AT port swapped for ``port``."""
    m, port = m or _modem(), port or RadioPort()
    opened, waits, during, touched, live = [], [], [], [], [running]
    monkeypatch.setattr(ports, "open_port", lambda node, *a, **k: (opened.append(node), port)[1])
    monkeypatch.setattr(ports, "close",
                        lambda ser: setattr(ser, "closed", ser.closed + 1) or "plain")
    real = at.radio_cycle

    def no_wait(seconds):                           # ``during``: what a test looks at meanwhile
        waits.append(seconds)
        for look in during:
            look()
    monkeypatch.setattr(at, "radio_cycle",          # the real thing, minus the real wait
                        lambda ser, *a, **k: real(ser, *a, **{**k, "sleep": no_wait}))
    monkeypatch.setattr(lg, "alive", lambda pid: live[0])
    for name in ("start", "stop"):                  # ``touched``: the action never calls these
        monkeypatch.setattr(lg, name, lambda *a, _name=name, **k: touched.append(_name))
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=threads)
    md.rescan()
    for _ in range(500):                            # threads: the port check is on one
        if m.key in md.ready:
            break
        threading.Event().wait(0.01)
    s = store.open_session(m)
    cap = s.folder / "diag-20261205-120000-0xB0C0.hdlc"
    cap.write_bytes(b"")
    rec = {"pid": os.getpid(), "file": str(cap), "log": str(cap.with_suffix(".log")),
           "port": "/dev/ttyDIAG", "label": "Only LTE RRC messages (0xB0C0)", "preset": None,
           "started_at": "2026-12-05T12:00:00+00:00"}
    if one_code:
        rec["one_code"] = one_code
    (s.folder / "capture.json").write_text(json.dumps(rec))
    return SimpleNamespace(md=md, m=m, s=s, port=port, opened=opened, waits=waits,
                           during=during, touched=touched, live=live)


def _text(r) -> str:
    """The Logging page's rows, with a job's progress or result line on top."""
    return "\n".join(ln.left + (" " + ln.right if ln.right else "")
                     for ln in ui.layout_rows(r.md.rows(r.m, "Logging"), 22, 200))


def _screen(r, w=140, h=45) -> str:
    cv = ui.TextCanvas(w, h)
    ui.draw(r.md, cv)
    return cv.dump()


def _enter_on_the_row(r) -> None:
    md = r.md
    md.col, md.sel[1] = 2, ui.ITEMS.index("Logging")
    md.sel[2] = next(i for i, ln in enumerate(md.lines()) if ln.left.startswith(ROW))
    md.key("ENTER")


def _log(r) -> str:
    return "\n".join(r.s.activity_lines())


# ── who is offered the action ────────────────────────────────────────────────

def test_a_tested_modem_with_an_at_port_gets_the_action(monkeypatch):
    r = _rig(monkeypatch)
    text = _text(r)
    assert ROW in text
    assert "turn the radio off and on once" in text       # the reminder of when stays
    assert "Logging keeps running" in text


def test_the_action_is_only_on_a_running_one_code_capture(monkeypatch):
    assert ROW not in _text(_rig(monkeypatch, one_code=""))
    assert ROW not in _text(_rig(monkeypatch, running=False))


def test_no_at_port_no_action_and_the_typed_hint_stays(monkeypatch):
    r = _rig(monkeypatch, m=_modem(roles=("DIAG",)))
    text = _text(r)
    assert ROW not in text
    assert "turn the radio off and on once" in text and "AT+CFUN=4" in text


@pytest.mark.parametrize("vendor,model,vid_pid", [
    ("Novatel", "M2100", "1410:b023"),          # battery hotspots: any AT+CFUN set form
    ("Novatel", "M2000B", "1410:b023"),         # drops them into a charge-only state
    ("Novatel", "MIFI8800L", "1410:b023"),
    ("Netgear", "AC791L", "0846:68e1"),         # CFUN 4 then 1 can leave its stack parked
    ("Sierra Wireless", "EM7455", "1199:9071"),
    ("Novatel", "", "1410:b023"),               # model never read: not known, not offered
])
def test_a_modem_that_is_not_on_the_tested_table_never_gets_the_action(
        monkeypatch, vendor, model, vid_pid):
    # The USB product string names the tested model here: it must not decide.
    assert at.radio_cycle_supported(vendor, "FX2000-3")
    r = _rig(monkeypatch, m=_modem(model=model, vendor=vendor, product="FX2000-3",
                                   vid_pid=vid_pid))
    text = _text(r)
    assert ROW not in text and "turn the radio off and on once" in text
    # and the command itself refuses, however it is reached
    ui.cmd_radio_cycle(r.md, r.m)
    assert r.md.prompt is None and r.opened == [] and r.port.sent == []
    assert "not been tested" in r.md.message


def test_the_model_the_modem_reports_decides_not_its_usb_strings(monkeypatch):
    # One gateway's USB product string names a different model than AT+CGMM does.
    r = _rig(monkeypatch, m=_modem(product="Novatel Wireless M2100"))
    assert ROW in _text(r)


# ── the question ─────────────────────────────────────────────────────────────

def test_enter_asks_first_and_sends_nothing(monkeypatch):
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    assert r.md.prompt and r.md.prompt.kind == "confirm"
    assert r.opened == [] and r.port.sent == []
    screen = _screen(r)
    assert f"Turn the radio off for {lg.RADIO_OFF_S} s and back on?" in screen
    assert screen.splitlines()[-1].startswith("Y Yes  N No")
    # Whole on the smallest screen too, and on the row the cursor is on, not only
    # on the status line.
    for w, h in ((140, 45), (80, 20)):
        _screen(r, w, h)                            # a draw sets the size; rows wrap by it
        r.md.sel[2] = next(i for i, ln in enumerate(r.md.lines()) if ln.left == ASKING)
        r.md._scroll_to_cursor()
        lines = _screen(r, w, h).splitlines()
        assert ui.RADIO_CYCLE_ASK in lines[-3]
        cursor = next(ln for ln in lines if "►▸" in ln)
        assert "►" + ASKING in cursor and "…" not in cursor


@pytest.mark.parametrize("key", ["N", "n", "ESC"])
def test_n_or_esc_sends_nothing(monkeypatch, key):
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    r.md.key(key)
    assert r.md.prompt is None and r.opened == [] and r.port.sent == []
    assert "nothing was sent" in r.md.message.lower()
    assert r.md.busy(r.m) is None and r.md.col == 2      # Esc left the question, not the page


def test_any_other_key_leaves_the_question_and_does_what_it_always_does(monkeypatch):
    # No prompt holds the keyboard: the screen must never look frozen.
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    before = r.md.sel[2]
    r.md.key("DOWN")
    assert r.md.prompt is None and r.md.sel[2] == before + 1
    assert r.opened == [] and r.port.sent == []
    r.md.key("Y")                                        # a late Y is not a yes
    assert r.opened == [] and r.port.sent == []


def test_enter_twice_asks_again_and_still_sends_nothing(monkeypatch):
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    r.md.key("ENTER")
    assert r.md.prompt and r.md.prompt.kind == "confirm" and r.port.sent == []


def test_no_question_while_the_modem_is_busy_or_still_being_checked(monkeypatch):
    r = _rig(monkeypatch)
    r.md.jobs[r.m.key] = ui.Job("Reading modem + SIM details")
    ui.cmd_radio_cycle(r.md, r.m)
    assert r.md.prompt is None and "Busy" in r.md.message
    r.md.jobs.clear()
    r.md.ready.clear()
    ui.cmd_radio_cycle(r.md, r.m)
    assert r.md.prompt is None and r.port.sent == []


def test_a_y_after_the_capture_ended_sends_nothing(monkeypatch):
    # The question does not hold the screen, so things can change while it is up.
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    r.live[0] = False
    assert ROW not in _text(r) and ASKING not in _text(r)
    r.md.key("Y")
    assert r.opened == [] and r.port.sent == [] and r.md.busy(r.m) is None
    assert "capture" in r.md.message and "nothing was sent" in r.md.message


def test_a_y_after_another_job_started_sends_nothing(monkeypatch):
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    other = r.md.jobs[r.m.key] = ui.Job("Disk nearly full: stopping logging")
    r.md.key("Y")
    assert r.opened == [] and r.port.sent == [] and r.md.jobs[r.m.key] is other
    assert "Busy" in r.md.message


def test_the_command_itself_needs_a_running_one_code_capture(monkeypatch):
    r = _rig(monkeypatch, one_code="")
    ui.cmd_radio_cycle(r.md, r.m)
    assert r.md.prompt is None and r.port.sent == []
    assert "nothing was sent" in r.md.message


# ── Y ────────────────────────────────────────────────────────────────────────

def test_y_turns_the_radio_off_waits_and_turns_it_back_on(monkeypatch):
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    r.md.key("Y")
    assert r.port.sent == CYCLE and not any("," in c for c in r.port.sent)
    assert r.opened == ["/dev/ttyAT"] and r.port.closed == 1
    assert sum(r.waits) == lg.RADIO_OFF_S == 10
    assert r.port.cfun == "1"
    done = r.md.jobs[r.m.key].done
    assert "back on" in done and "failed" not in done
    assert "✓" in _text(r)


def test_the_set_forms_get_their_longer_time_on_the_port(monkeypatch):
    # The action sends through its own runner, which logs each command. The time
    # a set form is given must reach the port: with a read's 3 s, a modem that
    # is slow to change state looks like one that did not answer.
    r = _rig(monkeypatch)
    real, given = at.command, {}

    def command(ser, cmd, timeout=3.0):
        given[cmd] = timeout
        return real(ser, cmd, timeout=timeout)
    monkeypatch.setattr(at, "command", command)
    _enter_on_the_row(r)
    r.md.key("Y")
    assert r.port.sent == CYCLE
    assert given["AT+CFUN=4"] == given["AT+CFUN=1"] == at.RADIO_SET_TIMEOUT_S
    assert given["AT+CFUN?"] < at.RADIO_SET_TIMEOUT_S


def test_activity_log_holds_every_command_and_reply(monkeypatch):
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    r.md.key("Y")
    lines = [ln[21:] for ln in r.s.activity_lines()]      # after the date and time
    assert [ln.strip() for ln in lines if ln.startswith("  AT+CFUN")] == [
        "AT+CFUN?: +CFUN: 1 | OK", "AT+CFUN=4: OK", "AT+CFUN=1: OK", "AT+CFUN?: +CFUN: 1 | OK"]
    assert any("Turning the radio off and on" in ln for ln in lines)
    assert any("back on" in ln for ln in lines)


def test_the_capture_keeps_running_and_is_not_touched(monkeypatch):
    r = _rig(monkeypatch)                # _rig notes a call to logging_.start / .stop
    before = (r.s.folder / "capture.json").read_bytes()
    _enter_on_the_row(r)
    r.md.key("Y")
    assert r.port.sent == CYCLE and r.touched == []
    assert "failed" not in r.md.jobs[r.m.key].done
    assert (r.s.folder / "capture.json").read_bytes() == before
    assert ui.logging_running(r.m) and r.opened == ["/dev/ttyAT"]     # never the DIAG port
    assert "▸ Stop logging" in _text(r)


def test_progress_is_shown_in_place_while_it_runs(monkeypatch):
    r = _rig(monkeypatch)
    seen = []
    r.during.append(lambda: seen.append(_text(r)))
    _enter_on_the_row(r)
    r.md.key("Y")
    assert len(seen) == lg.RADIO_OFF_S
    assert "IN PROGRESS: Turning the radio off and on" in seen[0]
    assert "back on in 10 s" in seen[0] and "back on in 1 s" in seen[-1]


def test_each_command_is_in_activity_log_before_it_is_sent(monkeypatch):
    # If diagtui is killed while the radio is off, the log still says what was sent.
    class Looking(RadioPort):
        def write(self, b):
            at_write.append((b.decode().strip(), _log(r)))
            super().write(b)
    at_write, in_wait = [], []
    r = _rig(monkeypatch, port=Looking())
    r.during.append(lambda: in_wait.append(_log(r)))
    _enter_on_the_row(r)
    r.md.key("Y")
    assert [c for c, _ in at_write] == CYCLE
    for i, (cmd, log) in enumerate(at_write):
        assert log.count(f"sending {cmd}") == CYCLE[:i + 1].count(cmd)
    assert "sending AT+CFUN=4" in in_wait[0] and "AT+CFUN=4: OK" in in_wait[0]
    assert "AT+CFUN=1" not in in_wait[0]


def test_a_log_that_cannot_be_written_does_not_stop_the_put_back(monkeypatch):
    r = _rig(monkeypatch)
    _enter_on_the_row(r)
    real = r.md.log

    def broken(m, text):
        if "AT+CFUN" in text:
            raise RuntimeError("disk went away")
        real(m, text)
    monkeypatch.setattr(r.md, "log", broken)
    r.md.key("Y")
    assert r.port.sent == CYCLE and r.port.cfun == "1"
    assert "back on" in r.md.jobs[r.m.key].done and "failed" not in r.md.jobs[r.m.key].done


def test_q_does_not_quit_while_the_radio_is_off(monkeypatch):
    # A real thread: quitting under it would leave the radio off with nothing said.
    r = _rig(monkeypatch, threads=True)
    in_wait, go_on, before = threading.Event(), threading.Event(), set(threading.enumerate())
    r.during += [in_wait.set, lambda: go_on.wait(20)]
    job = []
    _enter_on_the_row(r)
    r.md.key("Y")
    try:
        job += [t for t in threading.enumerate() if t not in before]
        assert in_wait.wait(20)
        assert r.port.sent == CYCLE[:2] and r.port.cfun == "4"
        for _ in range(2):
            r.md.key("Q")
            assert not r.md.quit and "Q works once that is done" in r.md.message
        assert "Turning the radio off and on" in r.md.message
        # Whatever else ends the app (a signal, an error), the interpreter waits
        # for a thread that is not a daemon, so the put-back still runs.
        assert len(job) == 1 and not job[0].daemon
    finally:
        go_on.set()
        for t in job:
            t.join(20)
    assert not job[0].is_alive() and r.port.sent == CYCLE and r.port.cfun == "1"
    r.md.key("Q")
    r.md.key("Q")                                   # the capture runs: Q twice, as always
    assert r.md.quit


def test_other_jobs_still_run_on_daemon_threads(monkeypatch):
    r = _rig(monkeypatch, threads=True)
    go_on, before = threading.Event(), set(threading.enumerate())
    r.md.run_job(r.m, "Reading modem + SIM details", lambda job: go_on.wait(20) and "read")
    job = [t for t in threading.enumerate() if t not in before]
    try:
        assert len(job) == 1 and job[0].daemon and r.md.held() is None
        r.md.key("Q")
        r.md.key("Q")
        assert r.md.quit                            # only the radio job holds a quit
    finally:
        go_on.set()
        for t in job:
            t.join(20)


def test_f5_waits_while_the_radio_is_off(monkeypatch):
    # A rescan asks the same AT port who it is, and would take the cycle's replies.
    r = _rig(monkeypatch)
    probed, seen = [], []
    r.md.probe_fn = lambda m: probed.append(m.key)

    def f5():
        r.md.key("F5")
        seen.append((r.md.scans, r.md.message, r.m.key in r.md.ready))
    r.during.append(f5)
    scans = r.md.scans
    _enter_on_the_row(r)
    r.md.key("Y")
    assert len(seen) == lg.RADIO_OFF_S and probed == [] and r.port.sent == CYCLE
    assert all(n == scans and ready and "F5 works once that is done" in msg
               for n, msg, ready in seen)
    r.md.key("F5")                                  # and once it is done, F5 is F5 again
    assert r.md.scans == scans + 1 and probed == [r.m.key]


def test_exiting_says_it_waits_for_a_job_that_puts_the_modem_back(monkeypatch, capsys):
    monkeypatch.setenv("ESCDELAY", "25")
    monkeypatch.setattr(app.curses, "wrapper", lambda fn, *a: None)
    assert app.main([]) == 0
    assert capsys.readouterr().out == ""            # nothing running: nothing said
    go_on = threading.Event()
    job = threading.Thread(target=lambda: go_on.wait(20))       # not a daemon
    job.start()
    try:
        assert app.main([]) == 0
    finally:
        go_on.set()
        job.join(20)
    assert "diagtui exits when it is done" in capsys.readouterr().out


@pytest.mark.skipif(not hasattr(app.signal, "SIGHUP"), reason="this platform has no SIGHUP")
def test_a_closed_terminal_ends_the_loop_as_a_stop_signal_does(monkeypatch):
    # SIGHUP's own action would kill diagtui at once, radio off or not.
    handlers = {}

    class Scr:
        def timeout(self, ms): pass
        def bkgd(self, *a): pass
        def erase(self): pass
        def refresh(self): pass

        def get_wch(self):
            handlers[app.signal.SIGHUP]()           # the terminal goes away
            raise app.curses.error

    md = ui.Model(scan=lambda: [], threads=False)
    monkeypatch.setattr(app.ui, "Model", lambda: md)
    monkeypatch.setattr(app.ui, "draw", lambda md, cv: None)
    monkeypatch.setattr(app, "CursesCanvas", lambda scr: None)
    monkeypatch.setattr(app, "_colours", lambda: None)
    monkeypatch.setattr(app.curses, "curs_set", lambda n: None)
    monkeypatch.setattr(app.curses, "mousemask", lambda n: None)
    monkeypatch.setattr(app.curses, "color_pair", lambda n: 0)
    monkeypatch.setattr(app.signal, "signal", lambda sig, fn: handlers.update({sig: fn}))
    app.run(Scr(), False)                           # returns: the loop saw the signal
    assert set(handlers) == {app.signal.SIGTERM, app.signal.SIGHUP} and not md.quit


# ── when it does not go to plan ──────────────────────────────────────────────

def test_a_radio_that_was_not_on_is_left_as_it_was(monkeypatch):
    r = _rig(monkeypatch, port=RadioPort(cfun="4"))
    _enter_on_the_row(r)
    r.md.key("Y")
    assert r.port.sent == ["AT+CFUN?"] and r.port.cfun == "4" and r.waits == []
    done = r.md.jobs[r.m.key].done
    assert "nothing was changed" in done and "failed" in done
    assert "AT+CFUN?: +CFUN: 4 | OK" in _log(r)


def test_a_failed_restore_is_said_plainly_with_the_command_to_type(monkeypatch):
    r = _rig(monkeypatch, port=RadioPort(stays_off=True))
    _enter_on_the_row(r)
    r.md.key("Y")
    assert r.port.cfun == "4" and r.port.closed == 1
    said = ("The radio was not turned back on: type AT+CFUN=1 on the AT port to turn it on "
            "(the modem says +CFUN: 4)")
    assert said in r.md.jobs[r.m.key].done and "failed" in r.md.jobs[r.m.key].done
    assert "✗" in _text(r) and said in _text(r)
    # the command to type is on the status line even on the narrowest screen
    assert "type AT+CFUN=1" in _screen(r, 80, 30).splitlines()[-3]
    log = _log(r)
    assert said in log and "AT+CFUN=1: ERROR" in log
    # It stays on the Logging page after the result line has gone.
    r.md.jobs.clear()
    r.md.message = ""
    text = _text(r)
    assert "⚠" in text and said in text and "Interactive AT terminal" in text


def test_only_a_cycle_that_ends_with_the_radio_on_takes_the_warning_away(monkeypatch):
    port = RadioPort(stays_off=True)
    r = _rig(monkeypatch, port=port)
    _enter_on_the_row(r)
    r.md.key("Y")
    r.md.jobs.clear()
    n = len(port.sent)
    _enter_on_the_row(r)                            # again, with the radio still off:
    r.md.key("Y")                                   # nothing is changed, and it still warns
    assert port.sent[n:] == ["AT+CFUN?"] and port.cfun == "4"
    r.md.jobs.clear()
    assert "not turned back on: type AT+CFUN=1" in _text(r)
    port.stays_off, port.cfun = False, "1"          # the user typed AT+CFUN=1
    r.md.jobs.clear()
    _enter_on_the_row(r)
    r.md.key("Y")
    r.md.jobs.clear()
    assert "not turned back on" not in _text(r) and ROW in _text(r)


def test_the_warning_stays_with_its_capture_and_goes_with_the_next(monkeypatch):
    r = _rig(monkeypatch, port=RadioPort(stays_off=True))
    _enter_on_the_row(r)
    r.md.key("Y")
    r.md.jobs.clear()
    r.live[0] = False                               # that capture stops: still said
    assert "not turned back on: type AT+CFUN=1" in _text(r) and ROW not in _text(r)
    cap = r.s.folder / "diag-20261205-130000-0xB0C0.hdlc"
    cap.write_bytes(b"")                            # another capture: the line goes
    rec = json.loads((r.s.folder / "capture.json").read_text())
    (r.s.folder / "capture.json").write_text(json.dumps({**rec, "file": str(cap)}))
    r.live[0] = True
    assert "not turned back on" not in _text(r) and ROW in _text(r)


def test_a_port_that_fails_after_the_off_command_is_logged_and_said(monkeypatch):
    class Unplugged(RadioPort):
        def write(self, b):
            if "AT+CFUN=4" in self.sent:
                self.sent.append(b.decode().strip())
                raise OSError("device disconnected")
            super().write(b)
    r = _rig(monkeypatch, port=Unplugged())
    _enter_on_the_row(r)
    r.md.key("Y")
    done, log = r.md.jobs[r.m.key].done, _log(r)
    assert "failed" in done and "type AT+CFUN=1" in done and r.port.closed == 1
    assert "AT+CFUN=1: (port error: device disconnected)" in log
    assert "type AT+CFUN=1" in log


def test_a_port_that_will_not_open_sends_nothing_and_says_so(monkeypatch):
    r = _rig(monkeypatch)

    def busy(node, *a, **k):
        raise OSError(16, f"{node} is locked by another program")
    monkeypatch.setattr(ports, "open_port", busy)
    _enter_on_the_row(r)
    r.md.key("Y")
    done = r.md.jobs[r.m.key].done
    assert r.port.sent == [] and "failed" in done
    assert "locked by another program" in done and "Nothing was sent to the modem" in done


# ── help ─────────────────────────────────────────────────────────────────────

def test_f1_help_names_the_action():
    assert "Turn the radio off and on now" in ui.HELP
    assert len(ui.HELP.splitlines()) <= 32          # still one page on a 36-line screen
