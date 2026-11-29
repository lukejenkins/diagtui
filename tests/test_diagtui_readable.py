"""An AT command the firmware does not have reads as "not supported", not as a bare
ERROR, on the Details screen. The wording itself is diagmunge.at's (and
tested there); this checks the screen shows it.

On the EM7511 (LTE-only, X16) the Details column showed
``5G registration   ERROR``. ``AT+C5GREG?`` does not exist in that firmware, so
the line should say so; ``AT!GVER?`` there answers ``NOT IMPLEMENTED``.
"""
from __future__ import annotations

from diagtui import store, ui
from diagtui.store import write_json

from test_diagtui_screen import _model, _modem, isolated  # noqa: F401  (autouse fixture)

LTE_ONLY_ROWS = [
    {"label": "LTE registration", "cmd": "AT+CEREG?", "ok": True, "value": "2,1"},
    {"label": "5G registration", "cmd": "AT+C5GREG?", "ok": False, "value": "ERROR"},
]




def test_details_column_shows_the_reason_with_the_raw_error_dimmed_after_it():
    md = _model()
    m = md.modems[0]                                    # the EM7511
    s = store.open_session(m)
    write_json(s.folder / "info.json", {
        "read_at": "2026-11-05T17:00:00+00:00", "port": "/dev/ttyAT", "rows": LTE_ONLY_ROWS,
        "raw": {"AT+CEREG?": {"ok": True, "lines": ["+CEREG: 2,1"]},
                "AT+C5GREG?": {"ok": False, "lines": ["ERROR"]}}})
    rows = {r.label: r for r in ui.rows_details(md, m) if r.label}
    assert rows["5G registration"].value == "no 5G on this modem (LTE-only)"
    assert rows["5G registration"].note == "[ERROR]"
