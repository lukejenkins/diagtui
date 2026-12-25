"""The DOS-style screen: keys → model, model → text grid. No terminal, no modem."""
from __future__ import annotations

import pytest

from diagmunge import ports

from diagtui import store, ui


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _modem(key, vendor, model, roles, serial=None):
    m = ports.Modem(key=key, bus="USB", vendor=vendor, product="", vid_pid="1199:9091",
                     serial=serial or key.replace(":", ""), model=model, firmware="FW1",
                     imei="990000000000001")
    m.ports = [ports.Port("tty", f"/dev/tty{r}", "00", "ff/ff/ff", "x", r, "probe")
               for r in roles]
    return m


def _model():
    mods = [_modem("usb:1", "Sierra Wireless", "EM7511", ["AT", "DIAG"]),
            _modem("usb:2", "Sierra Wireless", "EM9291", ["AT"]),
            _modem("usb:3", "SIMCom", "SIMCOM_SIM8202G-M2", ["AT", "DIAG", "NMEA"],
                   serial="0123456789ABCDEF")]
    md = ui.Model(scan=lambda: mods, probe_fn=lambda m: None, threads=False)
    md.rescan()
    return md


def _screen(md, w=120, h=35):
    cv = ui.TextCanvas(w, h)
    ui.draw(md, cv)
    return cv.dump()


def test_arrows_walk_the_three_columns():
    md = _model()
    md.key("DOWN")
    assert md.modem.model == "EM9291"
    md.key("UP"), md.key("RIGHT")
    assert md.col == 1
    md.key("DOWN")
    assert md.item == "Logging"
    md.key("RIGHT")
    assert md.col == 2
    md.key("LEFT"), md.key("LEFT"), md.key("LEFT")
    assert md.col == 0


def test_focused_row_has_a_marker_visible_without_colour():
    md = _model()
    out = _screen(md)
    assert "║►Sierra EM7511" in out


def test_screen_is_plain_text_with_a_key_legend():
    out = _screen(_model())
    assert "╔" in out and "╩" in out and "Modems" in out
    assert "SIMCom SIM8202G-M2" in out                 # vendor prefix dropped, not cut off
    last = out.splitlines()[-1]
    for k in ("F1 Help", "R Read details", "S Start log", "D Get qdb", "Q Quit"):
        assert k in last


def test_hints_are_action_rows_enter_runs_them(monkeypatch):
    md = _model()
    md.sel[1] = ui.ITEMS.index("qdb files")
    out = _screen(md)
    assert "▸ Download every file the modem serves  [D]" in out
    called = []
    monkeypatch.setattr(ui, "cmd_qdb", lambda md_, m: called.append(m.model))
    md.col = 2
    md.key("ENTER")
    assert called == ["EM7511"]


def test_cursor_walks_every_drawn_line_and_the_column_scrolls():
    md = _model()
    m = md.modem
    s = store.open_session(m)
    for i in range(80):
        s.activity(f"line {i} " + "word " * 30)       # long lines continue on extra rows
    md.sel[1] = ui.ITEMS.index("Activity")
    _screen(md)
    md.col = 2
    n = len(md.lines())
    assert n > 160
    for _ in range(n + 5):
        md.key("DOWN")
    assert md.sel[2] == n - 1
    out = _screen(md)
    assert "▲" in out and "more" in out
    md.key("PGUP")
    assert md.sel[2] == n - 1 - md.view[2]


def test_progress_shows_while_a_job_runs():
    md = _model()
    m = md.modem
    md.threads = True
    import threading
    gate = threading.Event()
    md.run_job(m, "Downloading the qdb", lambda job: (setattr(job, "last", "chunk 3 of 9"),
                                                       gate.wait(5), "qdb downloaded")[-1])
    import time
    time.sleep(0.05)
    out = _screen(md)
    assert "IN PROGRESS: Downloading the qdb" in out and "chunk 3 of 9" in out
    assert "0:0" in out                                 # elapsed clock in the modem list
    gate.set()
    time.sleep(0.1)
    out = _screen(md)
    assert "✓ qdb downloaded  (took" in out
    assert "qdb downloaded" in "\n".join(store.find_session(m).activity_lines())


def test_note_is_typed_on_the_status_line_and_saved():
    md = _model()
    md.key("n")
    for ch in "drop here":
        md.key(ch)
    assert "Note: drop here_" in _screen(md)
    md.key("ENTER")
    assert [n["text"] for n in store.find_session(md.modem).notes()] == ["drop here"]


def test_start_logging_asks_what_to_log_in_a_pick_box():
    md = _model()
    md.key("s")
    assert md.prompt.kind == "pick"
    assert "Signalling: LTE/NR RRC + NAS" in _screen(md)
    md.key("ESC")
    assert md.prompt is None and md.message == "Cancelled."


def test_resume_reopens_the_modem_item_and_line():
    md = _model()
    md.key("DOWN"), md.key("RIGHT"), md.key("DOWN"), md.key("DOWN")
    ui.save_place(md)
    md2 = _model()
    ui.restore_place(md2)
    assert (md2.modem.model, md2.item, md2.col) == ("EM9291", "qdb files", 1)


def test_placeholder_serial_falls_back_to_imei_for_the_folder():
    md = _model()
    simcom = md.modems[2]
    assert store.modem_dir(simcom).parts[-4:] == ("SIMCom", "SIM8202G-M2", "FW1",
                                                  "990000000000001")




def test_long_values_continue_under_the_value_column_never_cut():
    rows = [ui.Row("Status", "Current Time: 3362 Temperature: 25 Reset Counter: 4 Mode: "
                   "ONLINE System mode: LTE PS state: Attached")]
    out = ui.layout_rows(rows, 22, 60)
    assert len(out) > 1 and out[0].left == "Status" and all(ln.left == "" for ln in out[1:])
    assert all(len(ln.right) <= 60 - 22 - 1 for ln in out)
    assert " ".join(ln.right for ln in out).split() == rows[0].value.split()


def test_a_tab_separated_reply_is_one_row_per_field():
    d = {"raw": {"AT!GSTATUS?": {"lines": ["!GSTATUS:", "Current Time:  3362\t\tTemperature: 25",
                                            "Mode:         ONLINE"]}}}
    r = {"cmd": "AT!GSTATUS?", "ok": True, "value": "x"}
    assert ui.reply_parts(d, r) == ["Current Time: 3362", "Temperature: 25", "Mode: ONLINE"]
