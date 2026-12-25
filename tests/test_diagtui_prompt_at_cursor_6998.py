"""No prompt away from the cursor, none that blocks the screen.

- The Start-logging chooser opens next to the row the cursor is on, not in the
  middle of the screen.
- Quitting while a capture runs asks no Y/N: the first Q says on the status line
  that the capture keeps running, a second Q quits, any other key carries on.
"""
from __future__ import annotations

import pytest

from diagmunge import ports

from diagtui import ui


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _model(n=3):
    mods = []
    for i in range(n):
        m = ports.Modem(key=f"usb:{i}", bus="USB", vendor="Sierra Wireless", product="",
                        vid_pid="1199:9091", serial=f"SN{i:04d}", model=f"EM{7000 + i}",
                        firmware="FW1", imei="990000000000001")
        m.ports = [ports.Port("tty", f"/dev/ttyX{i}{r}", "00", "ff/ff/ff", "x", r, "probe")
                   for r in ("AT", "DIAG")]
        mods.append(m)
    md = ui.Model(scan=lambda: mods, probe_fn=lambda m: None, threads=False)
    md.rescan()
    return md


def _draw(md, w=140, h=45):
    cv = ui.TextCanvas(w, h)
    ui.draw(md, cv)
    return cv.dump().splitlines()


def _box(lines, title):
    """(row, column) of the chooser's top-left corner."""
    title_row = next(i for i, ln in enumerate(lines) if title in ln)
    top = title_row - 1
    return top, lines[top].index("╔")


def _cursor(lines):
    """(row, column) of the focused row's ► marker in the items column."""
    for i, ln in enumerate(lines):
        j = ln.find("►Logging")
        if j >= 0:
            return i, j
    raise AssertionError("no focused Logging row")


def _open_chooser(md):
    md.key("RIGHT"), md.key("DOWN")
    assert md.item == "Logging" and md.col == 1
    md.key("S")
    assert md.prompt and md.prompt.kind == "pick"


def test_chooser_opens_under_the_focused_row():
    md = _model()
    _open_chooser(md)
    before = _draw(md)
    cy, cx = _cursor(before)
    top, left = _box(before, "Log what from")
    assert top == cy + 1                    # the line under the cursor
    assert left == cx                       # lined up with the cursor's column
    # the focused row itself stays visible
    assert "►Logging" in before[cy]


def test_chooser_opens_above_when_there_is_no_room_below():
    md = _model(12)
    for _ in range(10):                     # cursor far down the modems column
        md.key("DOWN")
    md.key("S")
    assert md.prompt and md.prompt.kind == "pick"
    lines = _draw(md, 140, 24)
    cy = next(i for i, ln in enumerate(lines) if "║►Sierra EM7010" in ln)
    top, left = _box(lines, "Log what from")
    bottom = next(i for i in range(top + 1, len(lines)) if lines[i][left] == "╚")
    assert bottom == cy - 1                 # ends on the line above the cursor
    assert left == lines[cy].index("►")     # lined up with the cursor's column


def test_chooser_never_runs_off_the_right_edge():
    md = _model()
    _open_chooser(md)
    md.prompt.text = "Log what from " + "a modem with a very long name " * 3
    lines = _draw(md, 100, 30)
    top, left = _box(lines, "Log what from")
    right = lines[top].find("╗", left)
    assert left >= 0 and 0 < right < 100     # both corners on screen
    assert lines[top + 1][right] == "║"      # the title row is closed, not cut


def test_chooser_in_the_pager_still_opens_centred():
    md = _model()
    md.pager = ui.Pager("Help", ["line"] * 5)
    md.prompt = ui.Prompt("pick", "Pick one", lambda v: None, options=[("A", 1), ("B", 2)])
    lines = _draw(md, 100, 30)
    top, left = _box(lines, "Pick one")
    width = lines[top].index("╗", left) - left + 1
    assert abs(left - (100 - width) // 2) <= 1


def test_quit_while_logging_asks_nothing_and_needs_a_second_q(monkeypatch):
    monkeypatch.setattr(ui, "logging_running", lambda m: True)
    md = _model()
    md.key("Q")
    assert md.prompt is None and not md.quit
    assert "keeps running" in md.message and "Q again" in md.message
    md.key("Q")
    assert md.quit


def test_any_other_key_after_q_carries_on_as_normal(monkeypatch):
    monkeypatch.setattr(ui, "logging_running", lambda m: True)
    md = _model()
    md.key("Q")
    md.key("DOWN")                          # navigation is not swallowed
    assert md.modem.model == "EM7001" and not md.quit
    md.key("Q")                             # the first Q again, not a quit
    assert not md.quit
    md.key("Q")
    assert md.quit


def test_quit_with_nothing_running_is_immediate(monkeypatch):
    monkeypatch.setattr(ui, "logging_running", lambda m: False)
    md = _model()
    md.key("Q")
    assert md.quit


def test_quitting_asks_no_y_n():
    # The one Y/N in the UI (the radio action) is asked on the row the
    # cursor is on and gives the keyboard back on any other key; that is pinned in
    # test_diagtui_radio_cycle_8657.py. Nothing in Model.key asks one.
    import inspect
    assert '"confirm"' not in inspect.getsource(ui.Model.key)
