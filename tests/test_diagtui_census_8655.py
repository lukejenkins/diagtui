"""Formats the decoder doesn't know yet: the notice after a capture, the
counts-only report to share, the optional QCSuper / tshark run, and the
single-code capture.

The capture is synthetic diaggulp-style HDLC: LTE RRC (0xB0C0) records at a
version diaggrok refuses (``VER``, picked from the registry at import time: the
first fixed choice, 0x06, was taught to diaggrok later by its own census
report). Its cell identities are made up.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import struct

import pytest

from diaggrok import census as dc
from diaggrok import registry
from diaggrok.dlf import iter_log_records
from diagmunge import ports

from diagtui import census, check, logging_ as lg, store, ui

PCI, EARFCN = 7, 100
#: An 0xB0C0 wire version diaggrok does not declare, so every record is refused.
VER = next(v for v in range(3, 0x100) if v not in registry.declared_versions(0xB0C0))
VHEX = f"0x{VER:02x}"
REPORT = f"census-0xB0C0-v{VER:02X}.txt"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


# ── a synthetic capture ──────────────────────────────────────────────────────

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
    esc = body.replace(b"\x7d", b"\x7d\x5d").replace(b"\x7e", b"\x7d\x5e")
    return esc + b"\x7e"


def _b0c0(version: int, ct: int, pdu: bytes, earfcn: int = EARFCN) -> bytes:
    """The 19-byte 'wide' header shape: version, RRC release/version, bearer,
    PCI u16@4, EARFCN u32@6, SFN u16@10, channel byte @12, length u16@17."""
    return (bytes([version, 0x0E, 0x30, 0x01]) + struct.pack("<HIH", PCI, earfcn, 0x0123)
            + bytes([ct]) + b"\x00" * 4 + struct.pack("<H", len(pdu)) + pdu)


N_RECORDS = 43


def _capture(folder, name="diag-20261205-120000-signalling.hdlc", earfcn=EARFCN):
    folder.mkdir(parents=True, exist_ok=True)
    out = bytearray(b"\x7e")
    for i in range(N_RECORDS):
        out += _frame(0xB0C0, 1000 + i,
                      _b0c0(VER, 2 + i % 3, bytes([0x40, i, 0x02, 0x11]), earfcn))
    cap = folder / name
    cap.write_bytes(bytes(out))
    return cap


def test_diaggrok_refuses_the_test_version_the_premise():
    assert VER not in registry.declared_versions(0xB0C0)
    assert registry.parse(0xB0C0, 0, _b0c0(VER, 2, b"\x40\x00\x02\x11")) is None


# ── the notice ───────────────────────────────────────────────────────────────

def test_the_capture_check_flags_the_refused_version_in_plain_words(tmp_path):
    cap = _capture(tmp_path)
    us = census.unknown_versions(check.run(cap))
    assert us == [census.Unknown(0xB0C0, VER, N_RECORDS)]
    assert us[0].line == (f"LTE RRC messages (0xB0C0): {N_RECORDS:,} records in a format "
                          f"the decoder doesn't know yet (version {VHEX})")
    assert us[0].report_name == REPORT


def test_only_refused_pairs_of_byte0_versioned_codes_are_flagged(monkeypatch):
    # The public diaggrok ships no parser versioned at an offset, so make one
    # up rather than look for it: this test must mean the same thing against
    # 's diaggrok and the PyPI release.
    u8_at, u32 = 0x7FF0, 0x7FF1
    real = registry.parser_info
    fake = {u8_at: type("E", (), {"version_field": "u8@3"})(),
            u32: type("E", (), {"version_field": "u32le"})()}
    monkeypatch.setattr(registry, "parser_info", lambda c: fake.get(c) or real(c))
    assert registry.parser_info(0xB0C0).version_field == "u8"
    res = {"parsers": [
        {"code": "0xB0C0", "version": 6, "status": census.NOT_DECODED, "count": 5},
        {"code": "0xB0C0", "version": 15, "status": "parsed", "count": 9},
        {"code": "0x1234", "version": 1, "status": "no parser", "count": 9,
         "version_assumed": True},
        # census groups by byte 0: a code versioned elsewhere cannot be reported on
        {"code": f"0x{u8_at:04X}", "version": 2, "status": census.NOT_DECODED, "count": 9},
        {"code": f"0x{u32:04X}", "version": 3, "status": census.NOT_DECODED, "count": 9},
    ]}
    assert census.unknown_versions(res) == [census.Unknown(0xB0C0, 6, 5)]


# ── the report ───────────────────────────────────────────────────────────────

def test_the_report_is_exactly_what_the_diagcensus_cli_prints(tmp_path, capsys):
    cap = _capture(tmp_path)
    reps = census.make_reports(cap, [census.Unknown(0xB0C0, VER, N_RECORDS)], tmp_path)
    assert [r.path.name for r in reps] == [REPORT]
    assert reps[0].path.parent == tmp_path and reps[0].extras == []
    dc.main([str(cap), "--code", "0xB0C0", "--version", VHEX, "--self-check"])
    assert reps[0].path.read_text() == capsys.readouterr().out
    assert f"## v={VHEX} n=43" in reps[0].path.read_text()


def test_the_report_holds_no_identity_value(tmp_path):
    cap = _capture(tmp_path)
    text, _w = census.report_text(cap, 0xB0C0, VER)
    # shares, offsets and header lengths are structural, as in census's own check
    counted = re.sub(r"pct=\d+(?:\.\d+)?|@\d+|hdr=\d+", " ", text)
    nums = {int(x) for x in re.findall(r"(?<![0-9A-Za-z])\d+(?![0-9A-Za-z])", counted)}
    assert EARFCN not in nums                # PCI 7 is under the gate's 10 floor
    assert not re.search(r"[0-9A-Fa-f]{6,}", text)
    assert text.rstrip().endswith("# identity gate: clean")


def test_the_self_check_is_always_on(tmp_path, capsys):
    """A count equal to an identity value is withheld: here the EARFCN is 43,
    the number of records, so every n=43 line must go."""
    cap = _capture(tmp_path, earfcn=N_RECORDS)
    r = census.make_reports(cap, [census.Unknown(0xB0C0, VER, N_RECORDS)], tmp_path)[0]
    text = r.path.read_text()
    assert r.withheld > 0 and "n=43" not in text
    assert text.rstrip().endswith(f"# identity gate: {r.withheld} line(s) withheld")
    assert any("held back" in ln for ln in census.share_lines(r.path))
    dc.main([str(cap), "--code", "0xB0C0", "--version", VHEX, "--self-check"])
    assert text == capsys.readouterr().out


def test_the_report_screen_says_what_to_paste_and_what_never_to_share(tmp_path):
    cap = _capture(tmp_path)
    r = census.make_reports(cap, [census.Unknown(0xB0C0, VER, N_RECORDS)], tmp_path)[0]
    lines = census.share_lines(r.path, cap.name)
    head = "\n".join(lines[:8])
    assert str(r.path) in head and f"Do not share {cap.name}" in head
    assert lines[-1] == "# identity gate: clean"


def test_long_report_lines_wrap_and_are_never_cut():
    line = "  ct=0x04 lte-rrc.bcch.dl.sch clean:n=40 malformed:n=3  " + "Paging:n=12 " * 8
    out = census.wrap([line], 60)
    assert all(len(x) <= 60 for x in out)
    assert " ".join(x.strip() for x in out).split() == line.split()


# ── the optional oracles ─────────────────────────────────────────────────────

_PCAP_HDR = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)


def _stub_qcsuper(bindir, seen):
    """A stand-in qcsuper on PATH: keeps the flat DLF it was handed, writes an
    empty pcap. (QCSuper itself is an output-only oracle; it is never read.)"""
    bindir.mkdir(exist_ok=True)
    (bindir / "empty.pcap").write_bytes(_PCAP_HDR)
    exe = bindir / "qcsuper"
    cp = shutil.which("cp")                 # the test empties PATH
    exe.write_text(f'#!/bin/sh\n{cp} "$2" "{seen}"\n{cp} "{bindir / "empty.pcap"}" "$4"\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)


def test_fuller_report_converts_hdlc_to_flat_dlf_for_qcsuper(tmp_path, monkeypatch):
    cap = _capture(tmp_path / "s")
    seen = tmp_path / "handed.dlf"
    _stub_qcsuper(tmp_path / "bin", seen)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))       # no tshark here
    assert census.oracles() == {"qcsuper": str(tmp_path / "bin" / "qcsuper"), "tshark": None}
    r = census.make_reports(cap, [census.Unknown(0xB0C0, VER, N_RECORDS)], cap.parent,
                            fuller=True)[0]
    flat = list(iter_log_records(seen.read_bytes()))
    assert len(flat) == N_RECORDS and {c for c, _t, _p in flat} == {0xB0C0}
    assert r.extras == ["QCSuper"] and r.skipped == []
    text = r.path.read_text()
    assert "oracle join (GSMTAP LTE RRC frames n=0):" in text
    assert "tshark" not in text
    # the converted file and the pcap went with the temporary folder
    assert sorted(p.name for p in cap.parent.iterdir()) == sorted(
        [cap.name, REPORT] + [p.name for p in cap.parent.glob("*.check*")])


def test_with_no_oracle_installed_the_base_report_still_runs(tmp_path, monkeypatch):
    cap = _capture(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    r = census.make_reports(cap, [census.Unknown(0xB0C0, VER, N_RECORDS)], tmp_path,
                            fuller=True)[0]
    assert r.extras == [] and "oracle join" not in r.path.read_text()


def test_a_fuller_batch_of_reports_counts_both_of_its_steps(tmp_path, monkeypatch):
    # Each report says which one it is, on the slow extra step too. The
    # tool is faked as installed, whatever this machine has.
    monkeypatch.setattr(census, "report_text", lambda *a: ("report\n", False))
    monkeypatch.setattr(census, "oracles", lambda: {"qcsuper": "x", "tshark": None})
    monkeypatch.setattr(census, "qcsuper_pcap", lambda cap, code, work, exe: work / "x.pcap")
    us = [census.Unknown(0xB0C0, 6, 5), census.Unknown(0xB0C0, 7, 9)]
    lines: list[str] = []
    census.make_reports(tmp_path / "cap.hdlc", us, tmp_path, fuller=True, on_line=lines.append)
    assert [ln.split(":")[0] for ln in lines] == ["report 1 of 2"] * 2 + ["report 2 of 2"] * 2
    assert [ln.split(": ")[1].split()[0] for ln in lines] == ["QCSuper", "counting"] * 2


# ── the single-code capture ──────────────────────────────────────────────────

def _modem():
    m = ports.Modem(key="usb:1", bus="USB", vendor="Sierra Wireless", product="",
                    vid_pid="1199:9091", serial="SER1", model="EM7305", firmware="FW1",
                    imei="990000000000001")
    m.ports = [ports.Port("tty", f"/dev/tty{r}", "00", "ff/ff/ff", "x", r, "probe")
               for r in ("AT", "DIAG")]
    return m


def test_single_code_capture_arms_only_that_code(tmp_path, monkeypatch):
    got = {}

    def fake_start(port, out, **kw):
        got.update(kw, out=out)
        return type("C", (), {"record": {"label": kw["meta"]["label"]}})()
    monkeypatch.setattr(lg.diaggulp, "start_capture", fake_start)
    s = store.Session(tmp_path)
    lg.start(_modem(), s, None, log_code=0xB0C0)
    assert got["preset"] is None
    a = got["args"]
    assert a[a.index("--log-code") + 1] == "0xB0C0" and a.count("--log-code") == 1
    for flag in ("--no-ext-msg-f3", "--no-qsh-trace", "--no-qsh-enable", "--no-events-enable"):
        assert flag in a
    assert lg.SKIP_UNSUPPORTED not in a
    assert got["meta"]["one_code"] == "0xB0C0" and got["out"].name.endswith("-0xB0C0.hdlc")


def test_the_flags_are_ones_diaggulp_accepts():
    import diaggulp
    ap_help = diaggulp.build_parser().format_help() if hasattr(diaggulp, "build_parser") \
        else open(diaggulp.__file__).read()
    for flag in lg.one_code_args(0xB0C0):
        if flag.startswith("--"):
            assert flag.replace("--no-", "--") in ap_help or flag in ap_help, flag


# ── on screen ────────────────────────────────────────────────────────────────

def _model_with_checked_capture():
    m = _modem()
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=False)
    md.rescan()
    s = store.open_session(m)
    cap = _capture(s.folder)
    check.run(cap)
    return md, m, s, cap


def _logging_text(md, m):
    return "\n".join(ln.left + (" " + ln.right if ln.right else "")
                     for ln in ui.layout_rows(ui.rows_logging(md, m), 22, 200))


def test_logging_page_shows_the_notice_and_the_report_action():
    md, m, s, _cap = _model_with_checked_capture()
    text = _logging_text(md, m)
    assert "LTE RRC messages (0xB0C0): 43 records in a format the decoder doesn't know yet " \
           f"(version {VHEX})" in text
    assert "▸ Make a report to share" in text
    assert "▸ Capture only LTE RRC messages for a report…" in text
    assert not re.search(r"#\d", text)                   # no issue numbers on screen


def test_make_a_report_saves_it_and_opens_the_report_screen():
    md, m, s, _cap = _model_with_checked_capture()
    row = next(r for r in ui.rows_logging(md, m) if r.label == "Make a report to share")
    row.action()
    assert (s.folder / REPORT).is_file()
    assert md.pager and md.pager.title == f"Report to share · {REPORT}"
    out = ui.TextCanvas(100, 40)
    ui.draw(md, out)
    screen = out.dump()
    assert "Do not share" in screen and "# diagcensus code=0xB0C0" in screen
    assert "…" not in screen                             # wrapped, never cut off
    assert REPORT in _logging_text(md, m)


def test_start_picker_offers_the_single_code_capture():
    md, m, _s, _cap = _model_with_checked_capture()
    ui.cmd_start(md, m)
    labels = [lbl for lbl, _v in md.prompt.options]
    assert "Only LTE RRC messages (0xB0C0), for a report" in labels


def test_a_running_single_code_capture_shows_the_radio_cycle_hint(tmp_path, monkeypatch):
    md, m, s, cap = _model_with_checked_capture()
    (s.folder / "capture.json").write_text(json.dumps({
        "pid": os.getpid(), "file": str(cap), "log": str(cap.with_suffix(".log")),
        "label": "Only LTE RRC messages (0xB0C0)", "one_code": "0xB0C0", "preset": None,
        "started_at": "2026-12-05T12:00:00+00:00"}))
    monkeypatch.setattr(lg, "alive", lambda pid: True)
    text = _logging_text(md, m)
    assert "turn the radio off and on once" in text and "AT+CFUN=4" in text


def test_stop_checks_the_capture_and_says_so(monkeypatch):
    md, m, s, cap = _model_with_checked_capture()
    for p in s.folder.glob("*.check*"):
        p.unlink()
    (s.folder / "capture.json").write_text(json.dumps({"pid": 1, "file": str(cap)}))
    monkeypatch.setattr(ui, "logging_running", lambda m: True)
    monkeypatch.setattr(lg, "stop", lambda s, on_line=None: {"report": {
        "logs": {"log": {"verdict": "verified"}, "events": {"verdict": "verified"}},
        "f3": {"verdict": "verified"}}})
    ui.cmd_stop(md, m)
    done = md.jobs[m.key].done
    assert done.startswith("Logging stopped; the modem's logging is off; 1 kind(s) of record "
                           "in a format the decoder doesn't know yet")
    assert cap.with_suffix(".check.json").is_file()
