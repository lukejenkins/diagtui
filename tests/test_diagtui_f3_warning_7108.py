"""Live breakdown warns when F3 floods a preset that did not ask for it.

The F3 mask is sticky on the modem. If an earlier tool left it on, a Signalling
capture (which passes --no-ext-msg-f3, so it neither arms nor restores F3) fills
with debug text anyway: 93% of the bytes on one modem. The breakdown says so.
"""
from __future__ import annotations

import struct
from types import SimpleNamespace

from diaggrok import capture_stats as ds
from diagtui import logging_ as lg
from diagtui import ui


def _log(code: int) -> bytes:
    body = b"\x00" * 20
    n = 12 + len(body)
    return struct.pack("<BBHHHQ", 0x10, 0, n, n, code, 1) + body


def _f3_terse() -> bytes:          # a 0x99 QSR4-terse F3 frame, about the same size
    return bytes([0x99]) + b"\x01" * 31


def _wrap(inner: bytes) -> bytes:  # 0x98 multi-radio envelope (every LM960 frame)
    return bytes([0x98, 1, 0, 0, 1, 0, 0, 0]) + inner


def _stats(n_log: int, n_f3: int, wrapped: bool = False) -> ds.Stats:
    st = ds.Stats()
    w = _wrap if wrapped else (lambda p: p)
    blob = b"".join(ds.encode_frame(w(_log(0xB0C0))) for _ in range(n_log))
    blob += b"".join(ds.encode_frame(w(_f3_terse())) for _ in range(n_f3))
    st.add_buffer(blob, now=100.0)
    return st


def test_presets_that_ask_for_f3():
    assert not lg.asks_for_f3("signalling")
    assert lg.asks_for_f3("signalling_f3")
    assert lg.asks_for_f3("debug")
    assert lg.asks_for_f3("everything")
    assert lg.asks_for_f3("no-such-preset")    # unknown: never warn


def test_f3_share_counts_inside_the_multi_radio_envelope():
    st = _stats(n_log=1, n_f3=9, wrapped=True)
    assert 0.85 < st.f3_share(10, 100.0) < 0.95


def test_f3_share_is_none_with_no_traffic():
    assert ds.Stats().f3_share(10, 100.0) is None


def test_signalling_flooded_with_f3_warns():
    rows = ui.f3_warning(_stats(n_log=1, n_f3=9, wrapped=True), "signalling", 100.0)
    assert rows and "F3" in rows[0].label and "does not turn them on" in rows[0].label


def test_signalling_with_little_f3_is_quiet():
    assert ui.f3_warning(_stats(n_log=9, n_f3=1), "signalling", 100.0) == []


def test_a_preset_that_asked_for_f3_is_quiet():
    assert ui.f3_warning(_stats(n_log=1, n_f3=9), "signalling_f3", 100.0) == []


def test_status_carries_the_preset(tmp_path):
    from diagtui.store import Session
    s = Session(tmp_path)
    cap = tmp_path / "diag-x-signalling.hdlc"
    cap.write_bytes(b"")
    import json
    lg._state_path(s).write_text(json.dumps(
        {"pid": 0, "preset": "signalling", "label": "Signalling", "file": str(cap)}))
    st, _ = lg.status(s)
    assert st.preset == "signalling"


def test_live_breakdown_shows_the_warning_for_a_flooded_capture(tmp_path):
    # End to end: a capture file on disk, read by the live view as the app does.
    from types import SimpleNamespace
    cap = tmp_path / "diag-x-signalling.hdlc"
    cap.write_bytes(b"".join(ds.encode_frame(_wrap(_log(0xB0C0))) for _ in range(2))
                    + b"".join(ds.encode_frame(_wrap(_f3_terse())) for _ in range(30)))
    md, m = SimpleNamespace(tails={}), SimpleNamespace(key="k")
    flooded = [r.label for r in ui.live_breakdown(md, m, cap, True, "signalling")]
    assert any("Debug messages (F3)" in x for x in flooded), flooded
    md2 = SimpleNamespace(tails={})
    asked = [r.label for r in ui.live_breakdown(md2, m, cap, True, "signalling_f3")]
    assert not any("Debug messages (F3)" in x for x in asked)


def test_the_logging_page_hands_the_preset_to_the_warning(tmp_path, monkeypatch):
    # The page itself: a running Signalling capture flooded with F3 shows the warning.
    import json
    import subprocess
    import sys
    from diagmunge import ports
    from diagtui import store
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    m = ports.Modem(key="usb:1", bus="USB", vendor="Telit", product="", vid_pid="1bc7:1040",
                     serial="x1", model="LM960A18", firmware="FW1", imei="990000000000001")
    m.ports = [ports.Port("tty", "/dev/ttyDIAG", "00", "ff/ff/ff", "x", "DIAG", "probe")]
    s = store.new_session(m)
    cap = s.folder / "diag-x-signalling.hdlc"
    cap.write_bytes(b"".join(ds.encode_frame(_wrap(_log(0xB0C0))) for _ in range(2))
                    + b"".join(ds.encode_frame(_wrap(_f3_terse())) for _ in range(30)))
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)", "diaggulp"])
    try:
        lg._state_path(s).write_text(json.dumps(
            {"pid": p.pid, "preset": "signalling", "label": "Signalling", "file": str(cap)}))
        md = SimpleNamespace(tails={}, rates={})
        labels = [r.label for r in ui.rows_logging(md, m)]
    finally:
        p.kill()
        p.wait()
    assert any("Debug messages (F3)" in x for x in labels), labels
