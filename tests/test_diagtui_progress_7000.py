"""Slow jobs say how far along they are, in numbers a person can check.

The capture check shows a percentage and MB of the file for both of its passes,
reading the modem's details counts its commands, a batch of reports counts its
reports, and a stop says how long it can take. The capture is made up.
"""
from __future__ import annotations

import re
import struct

import pytest

from diagmunge import ports

from diagtui import census, check, logging_ as lg, store, ui


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _crc(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def _frame(code: int, ts: int, payload: bytes) -> bytes:
    n = 12 + len(payload)
    body = bytes([0x10, 0]) + struct.pack("<HHHQ", n, n, code, ts) + payload
    body += struct.pack("<H", _crc(body))
    return body.replace(b"\x7d", b"\x7d\x5d").replace(b"\x7e", b"\x7d\x5e") + b"\x7e"


def _capture(folder, frames=400):
    """About 20 kB of one made-up log code (0x1FF0), so nothing decodes it."""
    cap = folder / "diag-20261205-120000-signalling.hdlc"
    cap.write_bytes(b"\x7e" + b"".join(_frame(0x1FF0, 1000 + i, bytes([1, i & 0xFF]) * 16)
                                       for i in range(frames)))
    return cap


def _modem():
    m = ports.Modem(key="usb:1", bus="USB", vendor="Test", product="", vid_pid="0000:0001",
                    serial="SER1", model="FAKE-1", firmware="FW1", imei="990000000000001")
    m.ports = [ports.Port("tty", f"/dev/tty{r}", "00", "ff/ff/ff", "x", r, "probe")
               for r in ("AT", "DIAG")]
    return m


def _model(m):
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=False)
    md.rescan()
    return md


def test_counting_frames_shows_percent_and_mb_of_the_file(tmp_path, monkeypatch):
    cap = _capture(tmp_path)
    scan = check.capture_stats.scan_file
    # Read 4 kB at a time, so this small capture takes several steps like a big one.
    monkeypatch.setattr(check.capture_stats, "scan_file",
                        lambda path, **kw: scan(path, chunk=4096, **kw))
    lines: list[str] = []
    res = check.run(cap, on_line=lines.append)
    assert res["frames"] == 400
    counting = [ln for ln in lines if ln.startswith("counting frames: ")]
    assert len(counting) >= 3
    for ln in counting:
        assert re.fullmatch(r"counting frames: \d+% \(\d+\.\d of \d+\.\d MB\)", ln), ln
    pct = [int(re.search(r"(\d+)%", ln).group(1)) for ln in counting]
    assert pct == sorted(pct) and pct[0] < 50 and pct[-1] == 100
    # The decoder pass reads the same file and says the same kind of thing.
    assert re.fullmatch(r"checking decoders: 100% \(\d+\.\d of \d+\.\d MB\)", lines[-1])


def test_the_progress_line_names_real_megabytes():
    lines: list[str] = []
    check.progress("counting frames", lines.append)(12_000_000, 28_100_000, "ignored")
    assert lines == ["counting frames: 42% (12.0 of 28.1 MB)"]
    check.progress("counting frames", lines.append)(0, 0, "an empty capture")
    assert lines[-1] == "counting frames: 0% (0.0 of 0.0 MB)"


def test_reading_details_counts_its_commands(monkeypatch):
    m = _modem()
    md = _model(m)
    seen: list[str] = []

    def read_info(m_, s, on_progress=None):
        for i, line in enumerate(("Model: FAKE-1", "Firmware: FW1"), 1):
            on_progress(i, 2, line)
            seen.append(md.jobs[m.key].last)
    monkeypatch.setattr(store, "read_info", read_info)
    ui.cmd_read(md, m)
    assert seen == ["1 of 2: Model: FAKE-1", "2 of 2: Firmware: FW1"]


def test_a_batch_of_reports_counts_them(tmp_path, monkeypatch):
    monkeypatch.setattr(census, "report_text", lambda *a: ("report\n", False))
    us = [census.Unknown(0xB0C0, 6, 5), census.Unknown(0xB0C0, 7, 9)]
    lines: list[str] = []
    census.make_reports(tmp_path / "cap.hdlc", us, tmp_path, on_line=lines.append)
    assert [ln.split(":")[0] for ln in lines] == ["report 1 of 2", "report 2 of 2"]
    assert lines[1].endswith(", version 0x07")
    one: list[str] = []
    census.make_reports(tmp_path / "cap.hdlc", us[:1], tmp_path, on_line=one.append)
    assert len(one) == 1 and one[0].startswith("counting ")      # "1 of 1" says nothing


def test_a_stop_says_how_long_it_can_take(tmp_path, monkeypatch):
    class Cap:
        def alive(self):
            return True

        def stop(self, timeout, on_progress=None):
            on_progress(0, 30, "Stopping: turning the modem's logging back off…")
            on_progress(0, 30, "diaggulp stopped")              # it stopped within a second
            return {"stopped": True, "killed": False, "report": None}
    monkeypatch.setattr(lg.diaggulp.Capture, "load", classmethod(lambda cls, path: Cap()))
    lines: list[str] = []
    lg.stop(store.Session(tmp_path), on_line=lines.append)
    assert lines == ["Stopping: turning the modem's logging back off… (can take up to 30 s)",
                     "diaggulp stopped"]
