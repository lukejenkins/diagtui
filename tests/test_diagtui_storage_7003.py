"""Storage by vendor / model / firmware / unit, and one qdb per firmware build.

    <home>/<Vendor>/<Model>/<Firmware>/qdb/                      one copy per build
    <home>/<Vendor>/<Model>/<Firmware>/<serial or IMEI>/<date-time>/     a session

Earlier builds kept ``<home>/<Vendor>_<Model>_<serial or IMEI>/<date-time>/`` with
the qdb inside each session; ``store.migrate()`` moves those. Every modem, serial,
IMEI, firmware name and file here is made up, and everything is under ``tmp_path``.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from diagmunge import ports

from diagtui import logging_ as lg, qdb, store, ui

NOW = datetime(2026, 11, 15, 12, 0, 0)          # the app's clock in every test here
TODAY = NOW.strftime("%Y%m%d")
YESTERDAY = (NOW - timedelta(days=1)).strftime("%Y%m%d")
GUID = "43424140-4544-4746-4849-4a4b4c4d4e4f"
LIVE = 424242                                   # the pid of a capture that is "running"


class Clock(datetime):
    """The app's clock, stopped: a test never straddles midnight."""
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(NOW.timestamp(), tz)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(lg, "alive", lambda pid: pid == LIVE)
    monkeypatch.setattr(store, "datetime", Clock)


@pytest.fixture
def home(tmp_path) -> Path:
    return tmp_path / "home"


def _modem(serial="SER0001", firmware="FW1", imei="990000000000001", key="usb:1",
           vendor="Test", model="FAKE-1"):
    m = ports.Modem(key=key, bus="USB", vendor=vendor, product="", vid_pid="0000:0001",
                    serial=serial, model=model, firmware=firmware, imei=imei)
    m.ports = [ports.Port("tty", f"/dev/tty{r}{key[-1]}", "00", "ff/ff/ff", "x", r, "probe")
               for r in ("AT", "DIAG")]
    return m


def _model(*mods):
    md = ui.Model(scan=lambda: list(mods), probe_fn=lambda m: None, threads=False)
    md.rescan()
    return md


def _text(rows) -> str:
    return "\n".join(f"{r.label}  {r.value or ''}  {r.note}" for r in rows)


def _capture(folder: Path, pid: int = LIVE, port: str = "/dev/ttyDIAG1") -> Path:
    cap = folder / "diag-20261101-090000-signalling.hdlc"
    cap.write_bytes(b"\x7e" * 64)
    (folder / "capture.json").write_text(json.dumps(
        {"pid": pid, "file": str(cap), "log": str(cap.with_suffix(".log")), "port": port,
         "preset": "signalling", "label": "Signalling"}))
    return cap


def _stop(folder: Path, when: datetime = NOW) -> None:
    """What a Stop leaves in the capture's record: no process, and when."""
    rec = json.loads((folder / "capture.json").read_text())
    (folder / "capture.json").write_text(json.dumps({
        **rec, "pid": 1,
        "stopped_at": when.astimezone(timezone.utc).isoformat(timespec="seconds")}))


def _sessions(home: Path) -> list[str]:
    return sorted(p.relative_to(home).as_posix() for p in home.rglob("*")
                  if p.is_dir() and store._STAMP.fullmatch(p.name))


def _link(at: Path, to, **kw) -> None:
    try:
        at.symlink_to(to, **kw)
    except OSError:
        pytest.skip("links cannot be made here")


def _tree(root: Path) -> dict[str, bytes]:
    """Every file under ``root`` with its bytes, links not followed."""
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()}


# ── the layout ───────────────────────────────────────────────────────────────

def test_a_session_is_filed_by_vendor_model_firmware_and_unit(home):
    s = store.open_session(_modem())
    assert s.folder.parent == home / "Test" / "FAKE-1" / "FW1" / "SER0001"
    assert s.folder.name.startswith(TODAY)
    assert s.meta()["modem"]["firmware"] == "FW1"


def test_two_units_of_one_model_on_different_firmware_get_separate_branches(home):
    a, b = _modem("SER0001", "FW1"), _modem("SER0002", "FW2", key="usb:2")
    assert store.open_session(a).folder.parent == home / "Test" / "FAKE-1" / "FW1" / "SER0001"
    assert store.open_session(b).folder.parent == home / "Test" / "FAKE-1" / "FW2" / "SER0002"
    assert store.qdb_dir(a) != store.qdb_dir(b)


def test_two_units_on_one_firmware_share_one_qdb_folder(home):
    a, b = _modem("SER0001"), _modem("SER0002", key="usb:2")
    assert store.modem_dir(a) != store.modem_dir(b)
    assert store.qdb_dir(a) == store.qdb_dir(b) == home / "Test" / "FAKE-1" / "FW1" / "qdb"
    assert store.firmware_dir(a) == home / "Test" / "FAKE-1" / "FW1"


def test_unknown_firmware_has_a_fixed_folder_and_no_shared_qdb(home):
    # Nothing says two units with no firmware answer run the same build.
    a, b = _modem("SER0001", ""), _modem("SER0002", "", key="usb:2")
    base = home / "Test" / "FAKE-1" / "unknown-firmware"
    assert store.modem_dir(a) == base / "SER0001"
    assert store.qdb_dir(a) == base / "SER0001" / "qdb"
    assert store.qdb_dir(b) == base / "SER0002" / "qdb"
    store.qdb_dir(a).mkdir(parents=True)
    assert store.find_session(a) is None              # the qdb folder is not a session


def test_placeholder_serial_falls_back_to_the_imei():
    m = _modem("0123456789ABCDEF", vendor="SIMCom", model="SIMCOM_SIM8202G-M2")
    assert store.unit_tag(m) == "990000000000001"
    assert store.modem_dir(m).parts[-4:] == ("SIMCom", "SIM8202G-M2", "FW1", "990000000000001")


@pytest.mark.parametrize("vendor, model, firmware", [
    ("..", "..", ".."), ("../..", "/etc", "../../x"), (".", "", "."), ("a/b", "c\\d", "~")])
def test_what_a_modem_reports_can_never_name_a_folder_outside_the_home(home, vendor, model,
                                                                      firmware):
    d = store.modem_dir(_modem(vendor=vendor, model=model, firmware=firmware))
    assert d.relative_to(home).parts == Path(os.path.normpath(d)).relative_to(home).parts
    assert len(d.relative_to(home).parts) == 4
    assert not any(p in (".", "..") or p.startswith(".") for p in d.relative_to(home).parts)


# ── which session is the modem's ─────────────────────────────────────────────

def test_the_same_firmware_the_same_day_reuses_the_session():
    m = _modem()
    assert store.open_session(m).folder == store.open_session(m).folder


def test_a_firmware_update_starts_a_new_branch_the_same_day(home):
    m = _modem(firmware="FW1")
    old = store.open_session(m)
    old.note("before the update")
    m.firmware = "FW2"
    assert store.find_session(m) is None              # nothing in the new branch yet
    new = store.open_session(m)
    assert new.folder.parent == home / "Test" / "FAKE-1" / "FW2" / "SER0001"
    assert new.notes() == [] and store.find_session(m).folder == new.folder
    assert old.meta()["modem"]["firmware"] == "FW1"   # the old session's record stands
    m.firmware = "FW1"                                # and going back finds the old one
    assert store.open_session(m).folder == old.folder


def test_a_capture_still_running_in_another_firmware_branch_stays_stoppable():
    m = _modem(firmware="FW1")
    s = store.open_session(m)
    _capture(s.folder)
    m.firmware = ""                 # this time the AT port did not answer
    assert store.find_session(m).folder == s.folder
    assert ui.logging_running(m)
    assert ui.lg_busy_ports() == {"/dev/ttyDIAG1"}
    # Work goes on in the running capture's session, and its record is not rewritten.
    assert store.open_session(m).folder == s.folder
    assert s.meta()["modem"]["firmware"] == "FW1"
    _stop(s.folder)
    # Stopped, it is still the unit's session of today: with the firmware not
    # known there is no other branch to start.
    assert not ui.logging_running(m)
    assert store.find_session(m).folder == s.folder == store.open_session(m).folder
    assert s.meta()["modem"]["firmware"] == "FW1"


@pytest.mark.parametrize("then, now", [("FW1", "FW2"), ("", "FW1")])
def test_a_capture_running_in_another_branch_is_found_when_the_firmware_is_known(
        home, monkeypatch, then, now):
    # The modem names its firmware now, and it is not the branch the capture runs
    # in: an update, or a firmware read that failed when the capture was started.
    m = _modem(firmware=then)
    s = store.open_session(m)
    _capture(s.folder)
    m.firmware = now
    assert s.folder.parent != store.modem_dir(m)
    assert store.find_session(m).folder == s.folder
    assert ui.logging_running(m)
    assert ui.lg_busy_ports() == {"/dev/ttyDIAG1"}
    # Work goes on in the running capture's session, and its record is not rewritten.
    assert store.open_session(m).folder == s.folder
    assert s.meta()["modem"]["firmware"] == then
    assert _sessions(home) == [s.folder.relative_to(home).as_posix()]
    # Stop reaches it. Where the stop's own lines are filed is not pinned here.
    _stub_stop(monkeypatch)
    ui.cmd_stop(_model(m), m)
    assert "stopped_at" in json.loads((s.folder / "capture.json").read_text())
    assert not ui.logging_running(m)


def test_one_failed_firmware_read_does_not_start_a_second_home_for_the_day(home):
    m = _modem(firmware="FW1")
    s = store.open_session(m)
    s.note("before")
    m.firmware = ""                 # this time the AT port did not answer
    assert store.find_session(m).folder == s.folder
    store.open_session(m).note("after")
    assert [n["text"] for n in s.notes()] == ["before", "after"]
    assert s.meta()["modem"]["firmware"] == "FW1" and _sessions(home) == [
        s.folder.relative_to(home).as_posix()]
    # A modem that never said what it runs is filed under the fixed name.
    other = _modem("SER0002", "", key="usb:2")
    assert store.open_session(other).folder.parent.parent.name == "unknown-firmware"


def _flat_names():
    """The two flat folder names earlier builds gave one modem."""
    m = _modem("0123456789ABCDEF", vendor="SIMCom", model="SIMCOM_SIM8202G-M2")
    return m, ["SIMCom_SIM8202G-M2_990000000000001",
               "SIMCom_SIMCOM-SIM8202G-M2_0123456789ABCDEF"]


@pytest.mark.parametrize("which", [0, 1])
def test_a_capture_running_in_either_flat_folder_is_still_found(home, which):
    m, names = _flat_names()
    assert [d.name for d in store.legacy_dirs(m)] == names
    flat = home / names[which] / f"{YESTERDAY}-235000"     # started before midnight
    flat.mkdir(parents=True)
    _capture(flat)
    assert store.find_session(m).folder == flat
    assert ui.logging_running(m)
    assert ui.lg_busy_ports() == {"/dev/ttyDIAG1"}
    assert store.open_session(m).folder == flat       # notes go where the capture is
    assert store.history(m) == [(flat, "")]
    assert "not yet moved to its firmware folder" in _text(ui.rows_folder(_model(m), m))


def test_a_capture_running_since_yesterday_keeps_its_session():
    m = _modem()
    old = store.modem_dir(m) / f"{YESTERDAY}-235000"
    old.mkdir(parents=True)
    _capture(old)
    assert store.find_session(m).folder == old and ui.logging_running(m)
    _stop(old)                      # stopped today: its check and report are still to do
    assert store.find_session(m).folder == old and not ui.logging_running(m)
    assert store.open_session(m).folder == old
    _stop(old, NOW - timedelta(days=1))
    assert store.find_session(m) is None              # stopped yesterday: history


def test_a_capture_that_ended_by_itself_today_keeps_its_session():
    m = _modem()
    old = store.modem_dir(m) / f"{YESTERDAY}-235000"
    old.mkdir(parents=True)
    cap = _capture(old, pid=1)                        # no Stop: the process is just gone
    os.utime(cap, (NOW.timestamp(), NOW.timestamp()))                 # its last data
    assert store.find_session(m).folder == old
    assert "The capture ended by itself" in _text(ui.rows_logging(_model(m), m))
    late = (NOW - timedelta(days=1)).timestamp()
    os.utime(cap, (late, late))
    assert store.find_session(m) is None


def test_a_firmware_update_after_a_stopped_capture_still_starts_a_new_branch(home):
    m = _modem(firmware="FW1")
    old = store.open_session(m)
    _capture(old.folder)
    _stop(old.folder)
    m.firmware = "FW2"
    assert store.find_session(m) is None
    assert store.open_session(m).folder.parent == home / "Test" / "FAKE-1" / "FW2" / "SER0001"


def _stub_stop(monkeypatch):
    def stop(s, on_line=None):
        _stop(s.folder)
        on_line("Log mask: verified")
        return {"stopped": True, "killed": False, "report": None}
    monkeypatch.setattr(lg, "stop", stop)


@pytest.mark.parametrize("case", ["other branch", "flat, since yesterday",
                                  "this branch, since yesterday"])
def test_stop_ends_the_capture_in_its_own_session(home, monkeypatch, case):
    # The Stop command itself: every line it logs goes to the session the capture
    # ran in, no session is made to hold them, and the capture stays on the page.
    m = _modem()
    if case == "other branch":
        folder = store.open_session(m).folder
        m.firmware = ""             # this time the AT port did not answer
    elif case == "flat, since yesterday":
        folder = home / "Test_FAKE-1_SER0001" / f"{YESTERDAY}-235000"
    else:
        folder = store.modem_dir(m) / f"{YESTERDAY}-235000"
    folder.mkdir(parents=True, exist_ok=True)
    cap = _capture(folder)
    md = _model(m)
    _stub_stop(monkeypatch)
    before = _sessions(home)
    ui.cmd_stop(md, m)
    assert _sessions(home) == before
    log = (folder / "activity.log").read_text()
    assert "Log mask: verified" in log and "Logging stopped" in log
    text = _text(ui.rows_logging(md, m))
    assert "STOPPED" in text and cap.name in text and not ui.logging_running(m)


def test_work_waits_until_the_modem_has_been_identified(home):
    # Until the port check ends, a modem has no firmware and often no model yet:
    # anything filed then would sit in the wrong branch for good.
    m = _modem()
    md = _model(m)
    md.ready.clear()                # F5: checking again
    md.col, md.sel[1] = 2, ui.ITEMS.index("Ports")
    md.sel[2] = next(i for i, r in enumerate(ui.rows_ports(md, m)) if r.opens)
    md.key("ENTER")                 # a port's tools
    assert md.prompt is None and "Still checking" in md.message
    md.say("a line about this modem", m)
    assert not home.exists()        # no session was made to hold it
    md.ready.add(m.key)
    md.say("a line about this modem", m)
    assert _sessions(home) and "a line about" in store.find_session(m).activity_lines()[-1]


def test_a_note_waits_until_the_modem_has_been_identified():
    # Before the port check ends the firmware is not known yet, so the note
    # would be filed in the wrong branch.
    m = _modem()
    md = _model(m)
    md.ready.clear()
    md.key("n")
    assert md.prompt is None and "Still checking" in md.message
    assert store.find_session(m) is None


# ── one qdb per firmware build ───────────────────────────────────────────────

def _pull(m, names=(GUID,), body=b"qdb bytes"):
    """Pull through qdb.pull_all with the file server library stubbed."""
    def fake(client, out, on_progress):
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        items = []
        for n in names:
            (out / f"{n}.qdb").write_bytes(body)
            items.append(SimpleNamespace(file=SimpleNamespace(guid_file=n, size=len(body)),
                                         path=out / f"{n}.qdb", error=None))
        return items
    s = store.open_session(m)
    real, qdb._pull_all = qdb._pull_all, fake
    try:
        rc = qdb.pull_all(m, s, on_line=lambda x: None,
                          opener=lambda m: SimpleNamespace(close=lambda: None))
    finally:
        qdb._pull_all = real
    return rc, s


def test_the_qdb_is_pulled_into_the_firmware_folder_and_says_which_unit_pulled_it(home):
    m = _modem()
    rc, s = _pull(m)
    got = home / "Test" / "FAKE-1" / "FW1" / "qdb" / f"{GUID}.qdb"
    assert rc == 0 and got.read_bytes() == b"qdb bytes"
    assert not (s.folder / "qdb").exists()            # no copy inside the session
    src = store.qdb_source(got)
    assert src["unit"] == "SER0001" and src["firmware"] == "FW1"
    assert datetime.fromisoformat(src["at"]).strftime("%Y%m%d") == TODAY
    # The session still records its pull, as paths from the session folder.
    meta = s.meta()["qdb"]
    assert meta["rc"] == 0 and len(meta["files"]) == 1
    assert (s.folder / meta["files"][0]).resolve() == got.resolve()


def test_the_tick_and_badge_show_for_a_unit_that_did_not_pull_it():
    a, b, c = (_modem("SER0001"), _modem("SER0002", key="usb:2"),
               _modem("SER0003", "FW2", key="usb:3"))
    md = _model(a, b, c)
    _pull(a)
    assert store.find_session(b) is None              # b did nothing today
    assert md.item_badge(a, "qdb files") == md.item_badge(b, "qdb files") == ("1", ui.NORMAL)
    for m, who in ((a, "from this modem"), (b, "from another modem (SER0001)")):
        text = _text(ui.rows_qdb(md, m))
        assert "✓ On file for firmware FW1" in text and "qdb 43424140…" in text
        assert who in text and "None on file" not in text
    # Another build has nothing on file, whatever its siblings hold.
    assert md.item_badge(c, "qdb files") == ("", ui.NORMAL)
    text = _text(ui.rows_qdb(md, c))
    assert "None on file" in text and "✓" not in text


def test_a_second_pull_by_another_unit_keeps_one_copy_and_names_the_last_puller():
    a, b = _modem("SER0001"), _modem("SER0002", key="usb:2")
    _pull(a)
    _pull(b)
    assert [p.name for p in store.qdb_files(a)] == [f"{GUID}.qdb"]
    assert store.qdb_source(store.qdb_files(a)[0])["unit"] == "SER0002"


def test_a_failed_pull_records_nothing_as_on_file():
    m = _modem()
    rc, s = _pull(m, names=())
    assert rc == 1 and store.qdb_files(m) == [] and s.meta()["qdb"]["files"] == []
    assert _model(m).item_badge(m, "qdb files") == ("", ui.NORMAL)


def test_a_failed_pull_leaves_the_file_on_file_and_its_record_alone():
    a, b = _modem("SER0001"), _modem("SER0002", key="usb:2")
    _pull(a)
    was = store.qdb_source(store.qdb_files(a)[0])

    def failed(client, out, on_progress):
        return [SimpleNamespace(file=SimpleNamespace(guid_file=GUID, size=9), path=None,
                                error="incomplete")]
    s = store.open_session(b)
    real, qdb._pull_all = qdb._pull_all, failed
    try:
        rc = qdb.pull_all(b, s, on_line=lambda x: None,
                          opener=lambda m: SimpleNamespace(close=lambda: None))
    finally:
        qdb._pull_all = real
    assert rc == 1 and s.meta()["qdb"]["files"] == []     # this pull saved nothing
    assert was["unit"] == "SER0001"
    assert store.qdb_source(store.qdb_files(b)[0]) == was  # not b's: it pulled nothing


def test_a_qdb_file_with_no_record_beside_it_is_still_listed():
    m = _modem()
    store.qdb_dir(m).mkdir(parents=True)
    (store.qdb_dir(m) / f"{GUID}.qdb").write_bytes(b"x" * 2000)
    assert store.qdb_source(store.qdb_files(m)[0]) == {}
    text = _text(ui.rows_qdb(_model(m), m))
    assert "qdb 43424140…  2.0 kB" in text and "downloaded" not in text


def test_the_qdb_page_says_when_the_firmware_is_not_known():
    m = _modem(firmware="")
    _pull(m)
    text = _text(ui.rows_qdb(_model(m), m))
    assert "✓ On file for this modem (its firmware is not known)" in text


# ── the Folder page: a unit's history across builds ──────────────────────────

def test_the_folder_page_lists_the_units_sessions_across_firmware_branches(home):
    m, other = _modem(firmware="FW2"), _modem("SER0002", "FW1", key="usb:2")
    old = home / "Test" / "FAKE-1" / "FW1" / "SER0001" / "20261101-090000"
    older = home / "Test" / "FAKE-1" / "unknown-firmware" / "SER0001" / "20261020-070000"
    old.mkdir(parents=True), older.mkdir(parents=True)
    store.open_session(other)                         # another unit: not this one's history
    md = _model(m, other)
    assert [(p.name, fw) for p, fw in store.history(m)] == [
        ("20261101-090000", "FW1"), ("20261020-070000", "unknown-firmware")]
    text = _text(ui.rows_folder(md, m))
    assert "Nothing saved yet for this modem today." in text
    s = store.open_session(m)
    s.note("x")
    rows = ui.rows_folder(md, m)
    text = _text(rows)
    assert rows[0].label == str(s.folder) and "notes.jsonl" in text
    lines = text.splitlines()
    at = next(i for i, ln in enumerate(lines) if "This modem's sessions" in ln)
    assert [ln.split()[:3] for ln in lines[at + 1:]] == [
        [s.folder.name, "firmware", "FW2"], ["20261101-090000", "firmware", "FW1"],
        ["20261020-070000", "firmware", "not"]]
    assert "this session" in lines[at + 1] and "this session" not in lines[at + 2]
    assert len(store.history(other)) == 1


def test_the_session_list_is_readable_in_the_smallest_window():
    m = _modem(firmware="RM520NGLAAR01A08M4G")
    s = store.open_session(m)
    md = _model(m)
    md.col, md.sel[1] = 1, ui.ITEMS.index("Folder")
    cv = ui.TextCanvas(80, 20)
    ui.draw(md, cv)
    listed = cv.dump().split("newest first")[1]
    assert s.folder.name in listed                    # the whole date-time, not cut


def test_the_help_names_the_new_layout():
    assert "~/diagtui/<Vendor>/<Model>/<Firmware>/<serial or IMEI>/<date-time>/" in ui.HELP
    assert "<Vendor>_<Model>" not in ui.HELP


# ── the one-time migration of the flat folders ───────────────────────────────

def _flat(home: Path, name: str, stamp: str, *, firmware="FW1", serial="SER0001",
          imei="990000000000001", vendor="Test", model="FAKE-1", qdbs=None,
          meta=True) -> Path:
    """A session as an earlier build left it: flat, its qdb inside."""
    d = home / name / stamp
    d.mkdir(parents=True)
    if meta:
        (d / "session.json").write_text(json.dumps({"modem": {
            "vendor": vendor, "model": model, "product": "", "firmware": firmware,
            "imei": imei, "serial": serial}, "qdb": {"at": "2026-11-01T09:05:00"}}))
    (d / "notes.jsonl").write_text(json.dumps({"text": f"note in {stamp}"}) + "\n")
    (d / f"diag-{stamp}-signalling.hdlc").write_bytes(stamp.encode() * 10)
    for fname, body in (qdbs or {}).items():
        (d / "qdb").mkdir(exist_ok=True)
        (d / "qdb" / fname).write_bytes(body)
    return d


def test_the_migration_moves_each_flat_session_into_its_firmware_branch(home):
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", firmware="FW1")
    _flat(home, "Test_FAKE-1_SER0001", "20261110-090000", firmware="FW2")
    before = _tree(home)
    said = store.migrate()
    unit = home / "Test" / "FAKE-1"
    a = unit / "FW1" / "SER0001" / "20261101-090000"
    b = unit / "FW2" / "SER0001" / "20261110-090000"
    assert a.is_dir() and b.is_dir()
    assert not (home / "Test_FAKE-1_SER0001").exists()         # emptied, so removed
    after = _tree(home)
    after.pop("moved.log")
    assert sorted(after.values()) == sorted(before.values())   # every byte, once
    assert json.loads((a / "notes.jsonl").read_text())["text"] == "note in 20261101-090000"
    assert said == "2 session(s) moved into the folders by firmware"
    log = (home / "moved.log").read_text()
    assert "Test_FAKE-1_SER0001/20261101-090000 -> Test/FAKE-1/FW1/SER0001/20261101-090000" in log


def test_the_migration_hoists_each_qdb_into_its_firmware_folder_once(home):
    one = {f"{GUID}.qdb": b"the qdb", "pull.log": b"pulled by SER0001"}
    two = {f"{GUID}.qdb": b"the qdb", "pull.log": b"pulled by SER0002"}
    first = _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", qdbs=one)
    _flat(home, "Test_FAKE-1_SER0002", "20261102-090000", serial="SER0002", qdbs=two)
    pulled = datetime(2026, 11, 1, 9, 5, 0)
    os.utime(first / "qdb" / f"{GUID}.qdb", (pulled.timestamp(), pulled.timestamp()))
    store.migrate()
    fw = home / "Test" / "FAKE-1" / "FW1"
    assert [p.name for p in sorted((fw / "qdb").iterdir())] == [f"{GUID}.qdb",
                                                              f"{GUID}.qdb.json"]
    assert (fw / "qdb" / f"{GUID}.qdb").read_bytes() == b"the qdb"
    assert store.qdb_source(fw / "qdb" / f"{GUID}.qdb") == {
        "unit": "SER0001", "firmware": "FW1", "at": "2026-11-01T09:05:00"}
    # A pull's own log is that session's; it stays with it.
    for unit, stamp in (("SER0001", "20261101-090000"), ("SER0002", "20261102-090000")):
        left = sorted(p.name for p in (fw / unit / stamp / "qdb").iterdir())
        assert left == ["pull.log"]
    assert len(list(home.rglob("*.qdb"))) == 1
    # Both units now see it as on file.
    for m in (_modem("SER0001"), _modem("SER0002", key="usb:2")):
        assert [p.name for p in store.qdb_files(m)] == [f"{GUID}.qdb"]


def test_a_qdb_that_differs_from_the_one_on_file_stays_with_its_session(home):
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", qdbs={f"{GUID}.qdb": b"whole"})
    _flat(home, "Test_FAKE-1_SER0002", "20261102-090000", serial="SER0002",
          qdbs={f"{GUID}.qdb": b"cut sho"})
    said = store.migrate()
    fw = home / "Test" / "FAKE-1" / "FW1"
    assert (fw / "qdb" / f"{GUID}.qdb").read_bytes() == b"whole"          # not overwritten
    kept = fw / "SER0002" / "20261102-090000" / "qdb" / f"{GUID}.qdb"
    assert kept.read_bytes() == b"cut sho"
    assert said == ("1 item(s) could not be placed: see moved.log in the diagtui folder; "
                    "2 session(s) moved into the folders by firmware")
    assert "a different file of that name" in (home / "moved.log").read_text()


def test_a_session_whose_capture_is_running_is_left_until_it_stops(home):
    m = _modem()
    live = _flat(home, "Test_FAKE-1_SER0001", f"{TODAY}-080000", qdbs={f"{GUID}.qdb": b"q"})
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    cap = _capture(live)
    before = _tree(live)
    said = store.migrate()
    assert said == ("1 session(s) moved into the folders by firmware; 1 session(s) stay "
                    "in place until the capture stops")
    assert _tree(live) == before                                # untouched, qdb included
    assert (f"left  Test_FAKE-1_SER0001/{TODAY}-080000: its capture is still running"
            in (home / "moved.log").read_text())
    assert store.find_session(m).folder == live and ui.logging_running(m)
    assert store.migrate() == "1 session(s) stay in place until the capture stops"
    _capture(live, pid=1)                                       # it stopped
    # Until the next start it is still the session on screen (its check, its report).
    assert store.find_session(m).folder == live and not ui.logging_running(m)
    assert store.open_session(m).folder == live
    assert store.migrate() == "1 session(s) moved into the folders by firmware"
    new = store.modem_dir(m) / live.name
    assert store.find_session(m).folder == new and not live.exists()
    # The capture record follows the session, so the Logging page still finds the file.
    rec = lg.current(store.Session(new))
    assert rec["file"] == str(new / cap.name) and Path(rec["file"]).is_file()
    assert rec["log"] == str(new / cap.with_suffix(".log").name)
    assert [p.name for p in store.qdb_files(m)] == [f"{GUID}.qdb"]


def test_the_migration_is_safe_to_run_twice(home):
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", qdbs={f"{GUID}.qdb": b"q"})
    _flat(home, "SIMCom_SIMCOM-SIM8202G-M2_0123456789ABCDEF", "20261103-090000",
          vendor="SIMCom", model="SIMCOM_SIM8202G-M2", serial="0123456789ABCDEF")
    assert store.migrate()
    once = _tree(home)
    assert store.migrate() == ""
    assert _tree(home) == once
    # The placeholder serial of the old folder name gave way to the IMEI.
    assert (home / "SIMCom" / "SIM8202G-M2" / "FW1" / "990000000000001"
            / "20261103-090000").is_dir()


def test_the_migration_never_overwrites_a_session_that_is_already_there(home):
    old = _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    there = home / "Test" / "FAKE-1" / "FW1" / "SER0001" / "20261101-090000"
    there.mkdir(parents=True)
    (there / "notes.jsonl").write_text("already here\n")
    before = _tree(home)
    said = store.migrate()
    after = _tree(home)
    log = after.pop("moved.log").decode()
    assert after == before and old.is_dir()
    assert said == "1 item(s) could not be placed: see moved.log in the diagtui folder"
    assert "Test/FAKE-1/FW1/SER0001/20261101-090000 already exists" in log


class Killed(BaseException):
    """The process dying in the middle of a move."""


def _payload(tree: dict[str, bytes]) -> list[bytes]:
    """The user's own files: not the move log, not the notes beside a hoisted qdb."""
    return sorted(v for k, v in tree.items() if k != "moved.log" and not k.endswith(".qdb.json"))


@pytest.mark.parametrize("die_at", [1, 2, 3, 4])
def test_an_interrupted_migration_loses_nothing_and_the_next_run_finishes_it(
        home, monkeypatch, die_at):
    # Two sessions of one build, the same qdb in both: four renames in all.
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000",
          qdbs={f"{GUID}.qdb": b"the qdb", "aaaa.qdb": b"another"})
    _flat(home, "Test_FAKE-1_SER0001", "20261102-090000", qdbs={f"{GUID}.qdb": b"the qdb"})
    before = _payload(_tree(home))
    want = list(before)
    want.remove(b"the qdb")                             # held twice, kept once
    real, n = os.rename, [0]

    def rename(src, dst, **kw):
        n[0] += 1
        if n[0] == die_at:
            raise Killed
        return real(src, dst, **kw)
    monkeypatch.setattr(os, "rename", rename)
    with pytest.raises(Killed):
        store.migrate()
    monkeypatch.setattr(os, "rename", real)
    assert set(_payload(_tree(home))) == set(want)      # nothing lost half way
    assert store.migrate()
    assert _payload(_tree(home)) == want                # and nothing twice at the end
    assert not (home / "Test_FAKE-1_SER0001").exists()
    assert store.migrate() == ""


@pytest.mark.parametrize("step", ["the qdb's record", "the duplicate qdb",
                                  "the capture's record"])
def test_a_migration_cut_short_between_two_renames_is_finished_too(home, monkeypatch, step):
    # Not every step is a rename: the note beside a hoisted qdb, the removal of
    # a second copy, the capture record's new paths. Dying at each loses nothing.
    m = _modem()
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", qdbs={f"{GUID}.qdb": b"the qdb"})
    late = _flat(home, "Test_FAKE-1_SER0001", f"{TODAY}-080000",
                 qdbs={f"{GUID}.qdb": b"the qdb"})
    cap = _capture(late, pid=1)

    def payload() -> list[bytes]:                       # the capture's record is rewritten
        return _payload({k: v for k, v in _tree(home).items() if "capture.json" not in k})
    want = payload()
    want.remove(b"the qdb")                             # held twice, kept once
    real, name = store.write_json, ("capture.json" if step == "the capture's record"
                                    else f"{GUID}.qdb.json")

    def die(*a, **kw):
        raise Killed

    def write_json(path, data):
        return die() if path.name == name else real(path, data)
    with monkeypatch.context() as mp:
        if step == "the duplicate qdb":
            mp.setattr(Path, "unlink", die)
        else:
            mp.setattr(store, "write_json", write_json)
        with pytest.raises(Killed):
            store.migrate()
    store.migrate()
    assert payload() == want and store.migrate() == ""
    assert not list(home.glob("Test_FAKE-1_SER0001/*"))             # nothing left behind
    shared = home / "Test" / "FAKE-1" / "FW1" / "qdb" / f"{GUID}.qdb"
    assert store.qdb_source(shared)["unit"] == "SER0001"
    # Today's session shows its capture, whatever its record still says on disk.
    new = store.modem_dir(m) / late.name
    assert store.find_session(m).folder == new
    rec = lg.current(store.Session(new))
    assert rec["file"] == str(new / cap.name) and Path(rec["file"]).is_file()
    assert rec["log"] == str(new / cap.with_suffix(".log").name)


def test_a_session_with_no_record_is_placed_from_its_folder_name(home):
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", meta=False,
          qdbs={f"{GUID}.qdb": b"q"})
    _flat(home, "Test_FAKE-1_SER0001", "20261102-090000", firmware="")
    store.migrate()
    unit = home / "Test" / "FAKE-1" / "unknown-firmware" / "SER0001"
    assert (unit / "20261101-090000").is_dir() and (unit / "20261102-090000").is_dir()
    assert (unit / "qdb" / f"{GUID}.qdb").is_file()     # kept per unit: build not known


def test_the_migration_leaves_what_is_not_a_flat_session_alone(home):
    (home / "my_own_notes").mkdir(parents=True)
    (home / "my_own_notes" / "todo.txt").write_text("mine")
    (home / "a_b_c.txt").write_text("a file, not a folder")
    (home / "an_empty_folder").mkdir()                  # the user's: not removed
    (home / "Test_FAKE-1_SER0001" / "scratch").mkdir(parents=True)
    (home / "Test_FAKE-1_SER0001" / "scratch" / "x").write_text("not a session")
    # Not flat names: no "_" at all, or more than the two a flat name has.
    for name in ("backups", "a_b_c_d"):
        (home / name / "20261101-090000").mkdir(parents=True)
        (home / name / "20261101-090000" / "x").write_text("mine")
    before = _tree(home)
    assert store.migrate() == ""
    assert _tree(home) == before and not (home / "moved.log").exists()
    assert (home / "an_empty_folder").is_dir()


def test_what_else_a_flat_folder_holds_stays_and_the_log_says_so(home):
    flat = home / "Test_FAKE-1_SER0001"
    _flat(home, flat.name, "20261101-090000")
    (flat / "my-notes.txt").write_text("mine")
    said = store.migrate()
    assert (flat / "my-notes.txt").read_text() == "mine"
    assert said == ("1 item(s) could not be placed: see moved.log in the diagtui folder; "
                    "1 session(s) moved into the folders by firmware")
    log = (home / "moved.log").read_text()
    assert "left  Test_FAKE-1_SER0001: it still holds what is not a session: my-notes.txt" in log
    assert store.migrate() == ""                        # said once
    assert (home / "moved.log").read_text() == log


def test_no_home_folder_means_nothing_to_do_and_none_is_made(home):
    assert store.migrate() == ""
    assert not home.exists()


def test_the_migration_does_not_follow_a_link_out_of_the_home(home, tmp_path):
    outside = tmp_path / "elsewhere" / "Test_FAKE-1_SER0009"
    _flat(outside.parent, outside.name, "20261101-090000", serial="SER0009")
    home.mkdir()
    _link(home / "Test_FAKE-1_SER0009", outside, target_is_directory=True)
    before = _tree(outside)
    said = store.migrate()
    assert _tree(outside) == before
    assert (home / "Test_FAKE-1_SER0009").is_symlink() and not (home / "Test").exists()
    assert said == "1 item(s) could not be placed: see moved.log in the diagtui folder"


def test_a_session_folder_that_is_a_link_is_not_moved(home, tmp_path):
    real = _flat(tmp_path / "elsewhere", "kept", "20261101-090000")
    (home / "Test_FAKE-1_SER0001").mkdir(parents=True)
    _link(home / "Test_FAKE-1_SER0001" / "20261101-090000", real, target_is_directory=True)
    before = _tree(real)
    said = store.migrate()
    assert (home / "Test_FAKE-1_SER0001" / "20261101-090000").is_symlink()
    assert _tree(real) == before and not (home / "Test").exists()
    assert "could not be placed" in said


def test_a_linked_qdb_file_is_not_hoisted(home, tmp_path):
    old = _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    target = tmp_path / "elsewhere.qdb"
    target.write_bytes(b"kept elsewhere")
    (old / "qdb").mkdir()
    _link(old / "qdb" / f"{GUID}.qdb", target)
    assert store.migrate() == "1 session(s) moved into the folders by firmware"
    fw = home / "Test" / "FAKE-1" / "FW1"
    assert not (fw / "qdb").exists()                    # nothing was put on file
    moved = fw / "SER0001" / "20261101-090000" / "qdb" / f"{GUID}.qdb"
    assert moved.is_symlink() and moved.read_bytes() == b"kept elsewhere"


def test_a_qdb_is_not_hoisted_through_a_linked_shared_folder(home, tmp_path):
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", qdbs={f"{GUID}.qdb": b"q"})
    away = tmp_path / "elsewhere"
    away.mkdir()
    fw = home / "Test" / "FAKE-1" / "FW1"
    fw.mkdir(parents=True)
    _link(fw / "qdb", away, target_is_directory=True)
    said = store.migrate()
    assert list(away.iterdir()) == []                   # nothing went out of the home
    assert (fw / "SER0001" / "20261101-090000" / "qdb" / f"{GUID}.qdb").read_bytes() == b"q"
    assert said.startswith("1 item(s) could not be placed") and "1 session(s) moved" in said


@pytest.mark.parametrize("kind", ["a link", "a folder"])
def test_a_qdb_is_never_taken_for_the_same_as_a_link_or_a_folder_on_file(home, tmp_path, kind):
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000", qdbs={f"{GUID}.qdb": b"q"})
    shared = home / "Test" / "FAKE-1" / "FW1" / "qdb"
    shared.mkdir(parents=True)
    outside = tmp_path / "outside.qdb"
    outside.write_bytes(b"q")                           # the same bytes, but not ours
    if kind == "a link":
        _link(shared / f"{GUID}.qdb", outside)
    else:
        (shared / f"{GUID}.qdb").mkdir()
    said = store.migrate()
    kept = home / "Test" / "FAKE-1" / "FW1" / "SER0001" / "20261101-090000" / "qdb"
    assert (kept / f"{GUID}.qdb").read_bytes() == b"q" and outside.read_bytes() == b"q"
    assert said.startswith("1 item(s) could not be placed")


def test_the_migration_does_not_move_a_session_through_a_linked_folder(home, tmp_path):
    old = _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    away = tmp_path / "elsewhere"
    away.mkdir()
    _link(home / "Test", away, target_is_directory=True)           # the vendor folder
    said = store.migrate()
    assert old.is_dir() and list(away.iterdir()) == []
    assert "could not be placed" in said


def test_a_session_holding_a_relative_link_out_of_itself_is_not_moved(home):
    old = _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    (home / "shared.txt").write_text("shared")
    _link(old / "shared.txt", Path("..") / ".." / "shared.txt")
    said = store.migrate()
    assert old.is_dir() and (old / "shared.txt").read_text() == "shared"   # still works
    assert "could not be placed" in said


def test_a_session_holding_an_absolute_link_into_itself_is_not_moved(home):
    old = _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    _link(old / "latest.jsonl", old / "notes.jsonl")                # by its full path
    said = store.migrate()
    assert old.is_dir() and (old / "latest.jsonl").read_text() == (old / "notes.jsonl").read_text()
    assert said == "1 item(s) could not be placed: see moved.log in the diagtui folder"
    assert "a link that a move would break" in (home / "moved.log").read_text()


def test_links_that_survive_a_move_go_with_the_session(home, tmp_path):
    old = _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    target = tmp_path / "abs.txt"
    target.write_text("absolute")
    _link(old / "abs.txt", target)                                 # absolute
    _link(old / "inside.jsonl", "notes.jsonl")                     # relative, inside
    assert store.migrate() == "1 session(s) moved into the folders by firmware"
    new = home / "Test" / "FAKE-1" / "FW1" / "SER0001" / "20261101-090000"
    assert (new / "abs.txt").read_text() == "absolute" and target.is_file()
    assert (new / "inside.jsonl").read_text() == (new / "notes.jsonl").read_text()


# ── telling the user, once, at start ─────────────────────────────────────────

def test_the_first_scan_ends_on_what_the_migration_did_then_goes_back_to_normal():
    m = _modem()
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=False)
    md.notice = "2 session(s) moved into the folders by firmware"
    md.rescan()
    assert md.message == "2 session(s) moved into the folders by firmware"
    md.rescan()
    assert md.message == "1 modem(s) ready."
    none = ui.Model(scan=lambda: [], probe_fn=lambda m: None, threads=False)
    none.notice = "x moved"
    none.rescan()
    assert none.message == "x moved"
    none.rescan()
    assert none.message.startswith("No modem found")


def test_f5_during_the_first_port_check_does_not_lose_the_line():
    m = _modem()
    waiting = []
    md = ui.Model(scan=lambda: [_modem()], probe_fn=lambda m: None, threads=False)
    md.bg = waiting.append                      # port checks wait, as on their threads
    md.notice = "2 session(s) moved into the folders by firmware"
    md.rescan()                                 # the first scan, still checking ports
    md.rescan()                                 # F5
    waiting.pop(0)()                            # the first scan's check ends: not news
    assert md.ready == set() and "checking their ports" in md.message
    waiting.pop(0)()
    assert md.ready == {m.key}
    assert md.message == "2 session(s) moved into the folders by firmware"


def test_the_line_says_first_what_needs_the_user_and_fits_the_smallest_window(home):
    _flat(home, "Test_FAKE-1_SER0001", "20261101-090000")
    _flat(home, "Test_FAKE-1_SER0001", "20261102-090000", qdbs={f"{GUID}.qdb": b"one"})
    _flat(home, "Test_FAKE-1_SER0002", "20261103-090000", serial="SER0002",
          qdbs={f"{GUID}.qdb": b"another"})
    _capture(_flat(home, "Test_FAKE-1_SER0003", "20261104-090000", serial="SER0003"))
    md = ui.Model(scan=lambda: [], probe_fn=lambda m: None, threads=False)
    md.notice = store.migrate()
    md.rescan()
    assert md.message == (
        "1 item(s) could not be placed: see moved.log in the diagtui folder; "
        "3 session(s) moved into the folders by firmware; "
        "1 session(s) stay in place until the capture stops")
    cv = ui.TextCanvas(80, 20)
    ui.draw(md, cv)
    assert "1 item(s) could not be placed: see moved.log in the diagtui folder" in cv.dump()


def test_the_app_migrates_before_the_first_scan(monkeypatch):
    from diagtui import app
    order = []

    class FakeModel:
        quit, notice = True, ""
        def rescan(self): order.append(("scan", self.notice))
        def disk_guard(self): pass

    class Scr:
        def timeout(self, ms): pass
        def bkgd(self, *a): pass

    monkeypatch.setattr(app.store, "migrate", lambda: order.append("migrate") or "it moved")
    monkeypatch.setattr(app.ui, "Model", FakeModel)
    monkeypatch.setattr(app, "_colours", lambda: None)
    monkeypatch.setattr(app.curses, "curs_set", lambda n: None)
    monkeypatch.setattr(app.curses, "mousemask", lambda n: None)
    monkeypatch.setattr(app.curses, "color_pair", lambda n: 0)
    monkeypatch.setattr(app.signal, "signal", lambda *a: None)
    app.run(Scr(), False)
    assert order == ["migrate", ("scan", "it moved")]
