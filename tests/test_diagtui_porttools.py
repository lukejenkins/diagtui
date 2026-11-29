"""Port tools: the parts that need no modem."""
from diagtui import porttools as pt


def test_clac_list_becomes_at_commands():
    lines = ["+CGMI", "+CGMM", "!GSTATUS", "&F", "Z", "+CFUN", "+CFUN", "OK"]
    assert pt.parse_clac(lines) == ["AT+CGMI", "AT+CGMM", "AT!GSTATUS", "AT&F", "ATZ", "AT+CFUN"]


def test_risky_names_are_never_queried():
    for cmd in ("AT!RESET", "AT+QPOWD", "AT+CPOF", "AT&F", "AT&W", "ATZ", "AT!BOOTHOLD",
                "AT+QFLASH", "AT#REBOOT", "AT!ENTERCND"[:0] or "AT!FWUPD"):
        assert pt.RISKY.search(cmd[2:]), cmd
    for cmd in ("AT+CGMI", "AT+CFUN", "AT!GSTATUS", "AT+COPS", "AT+CEREG"):
        assert not pt.RISKY.search(cmd[2:]), cmd


def test_diag_version_reply_decodes():
    body = b"Nov 11 202210:03:52Jul 08 202009:00:00C" + b"\x00" * 8
    rows = dict(pt.decode_verno(b"\x00" + body))
    assert rows["Compiled"] == "Nov 11 2022 10:03:52"
    assert rows["Released"] == "Jul 08 2020 09:00:00"


def test_capture_check_never_calls_a_capture_clean_while_qsh_metrics_stayed_on():
    from diagtui import check
    log = ["diaggulp: subscribed to all 12037 log codes",
           "diaggulp: enabled all F3 ext-msg runtime levels",
           "diaggulp: armed QSH trace (0x9001 maskset SET, status 0)",
           "diaggulp: enabled QSH metrics (0x9002 global enable, status 0)",
           "diaggulp: enabled DIAG event reporting (0x60)",
           "diaggulp: restored the pre-arm F3 runtime mask, VERIFIED by readback",
           "diaggulp: disarmed QSH trace (0x9001 count=0), VERIFIED on the stream",
           "diaggulp: disarmed log mask (LOG_CONFIG op 0: ok), VERIFIED on the stream",
           "diaggulp: disarmed event reporting (0x60 00: ok), VERIFIED on the stream"]
    st = check.planes_state({"all": log})
    assert st["QSH metrics"]["armed"] and not st["QSH metrics"]["off"]
    res = {"capture": "x.hdlc", "bytes": 1, "frames": 1, "bad_crc": 0, "dropped_bytes": 0,
           "categories": [], "parsers": [], "diaggulp": {"all": log, "summary": ""}}
    text = "\n".join(t for t, _ in check.report_lines(res))
    assert "NOT fully turned off: QSH metrics stayed on" in text
    assert "everything it turned on was turned back off" not in text


def test_every_at_port_gets_ordinal_names():
    """A Telit LM960A18 has three AT ports; two used to both read 'AT (2nd)'."""
    from diagtui import ui
    assert [ui.port_role_name(r) for r in ("AT", "AT2", "AT3", "AT4", "AT11", "DIAG")] == \
        ["AT", "AT (2nd)", "AT (3rd)", "AT (4th)", "AT (11th)", "DIAG"]


def _md():
    from types import SimpleNamespace
    return SimpleNamespace(prompt=None, pager=None, say=lambda *a, **k: None)


def test_a_third_at_port_opens_the_at_tools():
    from diagmunge.ports import Modem, Port
    md = _md()
    pt.open_for(md, Modem(key="k", bus="USB", vendor="Telit", product="x"),
                Port("tty", "/dev/ttyFAKE", "06", role="AT3"))
    assert md.prompt is not None
    assert [label for label, _ in md.prompt.options][0] == "Quick modem ID"


def test_a_hid_port_gets_the_info_page_never_the_serial_tries():
    """An Inseego hotspot's HID function is its USB mode-switch channel."""
    from diagmunge.ports import Modem, Port
    md = _md()
    pt.open_for(md, Modem(key="k", bus="USB", vendor="Novatel Wireless", product="x"),
                Port("hid", "/dev/hiddev0", "05", "03/00/00", "usbhid", role="HID"))
    assert md.prompt is None and md.pager is not None


# ── capture check: a plane the preset never asked for is not a failure ───────

SIGNALLING_LOG = [
    "diaggulp: narrow mask — subscribed to 8 log code(s) across 2 group(s)",
    "diaggulp: --restore-f3-mask-on-exit was requested but the pre-arm F3 runtime mask "
    "was never read (no arm happened, or the readback failed) — nothing to restore",
    "diaggulp: disarmed log mask (LOG_CONFIG op 0: ok), VERIFIED on the stream",
    "diaggulp: disarmed event reporting (0x60 00: ok), VERIFIED on the stream",
]


def _signalling_report(categories):
    from diagtui import check
    log = list(SIGNALLING_LOG)
    g = {"all": log, "summary": "", "problems": [ln for ln in log if "failed" in ln]}
    res = {"capture": "x.hdlc", "bytes": 1, "frames": 1, "bad_crc": 0, "dropped_bytes": 0,
           "categories": categories, "parsers": [], "diaggulp": g}
    return [t for t, _ in check.report_lines(res)]


def test_planes_a_signalling_capture_never_asked_for_are_not_failures():
    text = _signalling_report([{"name": "LOG", "count": 9, "bytes": 9},
                               {"name": "event report", "count": 1, "bytes": 1}])
    assert "  ✓ log packets" in text and "  ✓ events" in text
    assert "  – debug messages (F3): not asked for" in text
    assert "  – QSH trace: not asked for" in text
    assert not any(t.startswith("  ✗") for t in text)


def test_a_requested_plane_that_delivered_nothing_is_still_a_failure():
    text = _signalling_report([{"name": "event report", "count": 1, "bytes": 1}])
    assert "  ✗ log packets" in text


def test_nothing_to_restore_is_not_a_warning_when_f3_was_never_armed():
    text = _signalling_report([{"name": "LOG", "count": 9, "bytes": 9}])
    assert not any("nothing to restore" in t for t in text)
