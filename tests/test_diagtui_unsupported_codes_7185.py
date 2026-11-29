"""Signalling presets on an LTE-only modem, and a capture that ends by itself.

On a Quectel EG25-G the Signalling preset's NR5G code 0xB821 is outside the
modem's advertised log range, so diaggulp refused the capture within a second and
the Logging page showed only STOPPED, 0 kB. Presets with a code list now ask
diaggulp to skip codes the modem does not have, and a capture that ends without a
Stop shows diaggulp's last error line.
"""
from __future__ import annotations

import sys
import time

from diagtui import logging_ as lg
from diagmunge.ports import Modem, Port
from diagtui.store import Session

EG25_LOG_TAIL = """\
diaggulp: discarded 4000 stale frame(s) at open
Traceback (most recent call last):
  File "/x/diaggulp.py", line 726, in _narrow_mask_bytes
    raise ValueError(
ValueError: log code 0xB821: item 0x821 is out of range for log type 0xB (modem advertises 513 codes there)
"""


def _modem() -> Modem:
    return Modem(key="usb:1-1", bus="USB", vendor="Test", product="fake",
                 ports=[Port("tty", "/dev/null", "02", role="DIAG")])


def _session(path) -> Session:
    path.mkdir(parents=True, exist_ok=True)
    return Session(path)


def _fake(monkeypatch, code: str) -> None:
    monkeypatch.setattr(lg, "diaggulp_cmd", lambda: [sys.executable, "-c", code])


def _wait_dead(pid: int) -> None:
    end = time.monotonic() + 5.0
    while time.monotonic() < end and lg.alive(pid):
        time.sleep(0.05)


def test_presets_with_log_codes_skip_unsupported(tmp_path, monkeypatch):
    _fake(monkeypatch, "pass")
    for preset in ("signalling", "signalling_f3", "gnss"):
        argv = lg.start(_modem(), _session(tmp_path / preset), preset)["argv"]
        assert "--skip-unsupported-log-codes" in argv, preset


def test_presets_without_log_codes_do_not_pass_it(tmp_path, monkeypatch):
    _fake(monkeypatch, "pass")
    for preset in ("everything", "debug"):
        argv = lg.start(_modem(), _session(tmp_path / preset), preset)["argv"]
        assert "--skip-unsupported-log-codes" not in argv, preset


def test_failure_line_is_the_exception():
    assert lg.failure_line(EG25_LOG_TAIL) == (
        "ValueError: log code 0xB821: item 0x821 is out of range for log type 0xB "
        "(modem advertises 513 codes there)")


def test_failure_line_finds_error_and_refused_lines():
    assert lg.failure_line("ok\nerror: invalid --log-code value (x)\n") == \
        "error: invalid --log-code value (x)"
    assert lg.failure_line("REFUSED: port busy\nmore\n") == "REFUSED: port busy"


def test_failure_line_empty_on_a_clean_log():
    assert lg.failure_line("diaggulp: 190505 bytes in 5.00s (0.04 MB/s)\n") == ""


def test_status_says_a_capture_ended_by_itself(tmp_path, monkeypatch):
    code = ("import sys; sys.stderr.write(" + repr(EG25_LOG_TAIL) + "); sys.exit(1)")
    _fake(monkeypatch, code)
    s = Session(tmp_path)
    rec = lg.start(_modem(), s, "signalling")
    _wait_dead(rec["pid"])
    st, _ = lg.status(s)
    assert st.state == "STOPPED"
    assert st.ended_alone.startswith("ValueError: log code 0xB821")


def test_a_capture_we_stopped_did_not_end_by_itself(tmp_path, monkeypatch):
    # the marker puts "diaggulp" in the cmdline, which is what _alive() looks for
    _fake(monkeypatch, "import time; time.sleep(30)  # diaggulp")
    s = Session(tmp_path)
    rec = lg.start(_modem(), s, "signalling")
    assert lg.stop(s)["stopped"]
    _wait_dead(rec["pid"])
    st, _ = lg.status(s)
    assert st.state == "STOPPED" and st.ended_alone == ""


def test_failure_line_is_the_last_one_not_an_earlier_retry():
    log = ("error: log mask handshake failed (attempt 1/3), retrying\n"
           "ValueError: none of the requested log codes are advertised by this modem\n")
    assert lg.failure_line(log).startswith("ValueError: none of the requested")
